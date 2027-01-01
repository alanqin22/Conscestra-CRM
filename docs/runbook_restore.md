# Runbook — Restore the production database

**Scope:** recovering `railway` (production PostgreSQL 18) from a dump.
**Owner:** Alan Y. Qin. **Last exercised:** 2026-08-05, successfully.

---

## 0. Facts you can rely on

These are measured, not estimated. Re-measure if the database grows materially.

| | Value | How it was obtained |
|---|---|---|
| **RPO** | 24 h, or the length of the last machine-off gap | daily task at 23:00 with catch-up enabled |
| **Restore into an EMPTY database** | **3.5 s** | nightly drill, many runs |
| **Restore OVER a populated database** | **6.8 s** | rehearsal 2026-08-05 — ~2× the empty case, and this is the case an incident has |
| **Re-grant after restore** | **0.9 s** | mandatory every time, see §4a |
| **Database recovery subtotal** | **7.7 s** | plus provisioning, app restart, verification |
| **Restore INTO Railway over the network** | **65.2 s** | rehearsed 2026-08-05 into a scratch database on the production instance — **18× the local figure** |
| Volume headroom during that restore | peak 235 MB of 1024 MB | measured; production untouched, 131 accounts intact after |
| Dump size / duration | 19.2 MB, ~208 s | 2026-08-05 run |
| Dumps retained | 14 (`BACKUP_KEEP`) | `backups\railway-*.dump` |
| **Omitted from every dump** | `public.auth_secrets` (`BACKUP_EXCLUDE_TABLES`) | the dump role may not read it by design; see §4b |

> **Use the 65 s figure, not the 3.5 s one.** The local numbers measure a dump
> being read off a local disk into a container on the same machine. A real
> restore pushes 18 MB across the internet into Railway, and that costs **65
> seconds, not 3.5** — the drill was measuring the fastest possible case and
> reporting it as the recovery time.
>
> Even 65 s is not "time to service". Add app restart, verification, and the
> mandatory re-grant in §4a — a step this runbook previously recorded as
> conditional when it is in fact required on every restore. Budget **5 minutes**
> for a clean recovery and treat anything faster as luck.

## 1. Prerequisites

- **Docker Desktop running.** The tooling runs `pgvector/pgvector:pg18` because
  the schema uses the `vector` type; a plain `postgres:18` image restores 223 of
  224 tables and reports success. Version-matched too: `pg_dump` refuses a
  server newer than itself.
- `RAILWAY_DB_URL` in `.env` (the `postgres` superuser, not `crm_app` — a
  restore recreates objects the app role may not own).
- Working directory `D:\a\crm_agent`.

## 2. Choose a dump

```powershell
Get-ChildItem D:\a\crm_agent\backups\railway-*.dump |
    Sort-Object LastWriteTime -Descending |
    Select-Object Name, @{n='MB';e={[math]::Round($_.Length/1MB,1)}}, LastWriteTime
```

Filenames are `railway-YYYYMMDD-HHMMSS.dump` in **UTC**. Cross-check
against `backups\backup.log`, which records what each run verified — a dump
whose log entry does not end in `verified: every checked table matches
production` was never confirmed good.

## 3. Verify the dump before trusting it (non-destructive, ~4 min)

Never restore a dump you have not just proved restorable.

```powershell
Start-ScheduledTask -TaskName 'CRM Railway Backup'
```

This starts the nightly job now. Once F02-A is applied it connects as `crm_backup`, with the login saved for your
Windows account, and the last line in `backups\backup.log` is `backup finished, exit 0`. Next to the dump it writes
`railway-<stamp>.receipt.json`: the login the database reported, the dump's SHA-256 and the comparison.

By hand, `python -m scripts.backup_railway` uses `RAILWAY_DB_URL`, and refuses to contact production unless
`BACKUP_SSLROOTCERT` names the server's certificate authority (`%LOCALAPPDATA%\Conscestra\railway_pg_root.crt`).
Exit 2 with a line that starts with `SECURITY:` means that the dump is good but the audit login can read password
verifiers again, which an older `readonly_role.sql` causes. Run `f02a_owner.ps1 -Mode restrict` to close it.

This takes a *fresh* dump, restores it into a throwaway container, and compares
row counts for **all 200 tables** against production. To validate an *older*
dump instead, restore it by hand:

```powershell
docker run -d --name pgrestore -e POSTGRES_PASSWORD=drill -p 55432:5432 pgvector/pgvector:pg18
# wait for two successful TCP connections a second apart, NOT pg_isready --
# initdb runs a temporary server that answers and then restarts.
docker exec pgrestore createdb -U postgres check_db          # check the exit code
docker cp D:\a\crm_agent\backups\railway-XXXX.dump pgrestore:/tmp/d.dump
docker exec pgrestore pg_restore -U postgres -d check_db --no-owner --no-acl -j 4 /tmp/d.dump
docker exec pgrestore psql -U postgres -d check_db -c "\
  SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace \
   WHERE n.nspname='public' AND c.relkind='r';"
```

Expect **145** public tables. Verified totals as of 2026-08-05, Railway
PostgreSQL 18.4:

| Schema | Tables | |
|---|---|---|
| `public` | 145 | the application |
| `n8n_legacy` | 59 | retired 2026-08-05, kept read-only pending deletion |
| `auth` / `storage` / `realtime` | 31 | platform schemas |
| **total** | **235** | |

A restore that produces 145 in `public` and loses `n8n_legacy` is acceptable.
One that produces fewer than 145 is not — find the missing table before going
any further.

`pg_restore` exits non-zero for *warnings* as well as errors — missing roles and
extensions it cannot create are normal. **Do not read exit code 0 as success or
non-zero as failure.** Count the tables; that is the signal.

```powershell
docker rm -f pgrestore
```

## 4. Restore into production — UNEXERCISED

> Destructive and untested. Everything above this line has been run many times;
> nothing below it has been run once. Read it as a plan to follow carefully,
> not a script to trust.

**Before touching production:**

1. Take a dump of the current broken state. A corrupted database is still
   evidence, and you will want it if the restore makes things worse.
2. Stop the application so nothing writes during the restore — in Railway,
   scale the app service to 0 replicas.
3. Decide explicitly what you are giving up: everything written since the dump.
   Check `backups\backup.log` for the dump's timestamp and state that window
   out loud before proceeding.

```powershell
# 1. Preserve the current state first, and wait for "backup finished, exit 0" in backups\backup.log.
#    The job removes the oldest dumps: copy the set you are going to restore to another folder before you start it.
Start-ScheduledTask -TaskName 'CRM Railway Backup'

# 2. Restore. --clean --if-exists drops each object before recreating it.
#    It asks for the postgres password. Never put the password in the command: a command line can be read by others.
docker run --rm -it -v D:\a\crm_agent\backups:/b:ro -v "$env:LOCALAPPDATA\Conscestra:/ca:ro" `
  -e PGSSLMODE=verify-full -e PGSSLROOTCERT=/ca/railway_pg_root.crt pgvector/pgvector:pg18 `
  pg_restore --no-owner --no-acl --clean --if-exists -j 4 `
  -h <host> -p <port> -U postgres -W -d railway /b/railway-XXXX.dump
```

**After the restore, before restarting the app:**

```powershell
python -m scripts.postdeploy_verify --target railway --app-url https://<app>/health
python -m scripts.verify_invariants
python -m app.core.dsar --coverage
```

### 4a. MANDATORY — rebuild the permissions before restarting the app

A dump is taken with `--no-owner --no-acl`, so a restore always leaves the application's login without any
permission, and the application is down at that point. Never answer that by pointing the application at `postgres`.

**Do not run a blanket `GRANT ... ON ALL TABLES` or `ON ALL FUNCTIONS`.** Earlier versions of this section did. It
ignores every restriction added since, and a rehearsal on 2026-12-31 showed that it reopens protected records.

Once the F02-A backup is installed, each backup is a set of four files that belong together:

| File | What it is |
|---|---|
| `railway-<stamp>.dump` | the data |
| `railway-<stamp>.permissions.json` | logins, owners and permissions of that moment, names only |
| `railway-<stamp>.permissions.sql` | rebuilds them, with every login closed; the nightly restore check has run it and compared the result |
| `railway-<stamp>.receipt.json` | digests of the other three, and what was verified |

Recover with the recovery kit (`recover_owner.ps1`, kept with the backups). It:

1. checks the four files against the receipt;
2. refuses production, a physical copy of production, and a server that holds anything else, because roles
   belong to the whole server;
3. restores, creates the secrets that no backup contains (section 4b), rebuilds the permissions and compares them;
4. ends every old sign-in, reset link and code;
5. **checks the security of the result, and keeps every application login closed until all rules hold.** A backup
   restores the permissions of the day it was taken. If a protection was added later, it is missing, and the kit
   says which one. Apply it with its approved tool as `postgres`, then run the kit with `-Mode check`;
6. opens only the logins that were open when the backup was made. A login that was disabled then stays disabled.

`railway-<stamp>.permissions.sql` creates every login except `postgres` with `NOLOGIN`, also when it is run by hand.
Do not open a login before the checks have passed. Older sets, whose file still contains `LOGIN`, are refused by the kit.

New logins have no password. Set one for each at a hidden prompt, then start the application.

**Which sets are kept.** Complete and incomplete sets are counted separately, on this computer and on the second drive.
The newest `BACKUP_KEEP` complete sets stay. At most three incomplete ones stay beside them, for diagnosis; on the second
drive they are in `incomplete\`. A failed night therefore never removes a complete set. A set is complete only when all four files
match the receipt and the restore check found no difference. Their contents are read each time: a file that was damaged without
changing its size does not count, and the log and the monitor name it.

**The second drive.** `BACKUP_MIRROR_DIR` names the folder and `BACKUP_MIRROR_VOLUME` the one designated drive, by the identity that
`mountvol` shows (`\\?\Volume{...}\`), because Windows can give its letter to another drive. Nothing is written unless that drive is
connected, encrypted with BitLocker and unlocked. The monitor reports a failure that says what to do when

- no drive is designated, or the designated one is not encrypted or is locked;
- it is connected and holds no complete backup;
- its newest complete copy is older than `BACKUP_MIRROR_MAX_AGE_HOURS` (24 unless set), also while it is away.

`BACKUP_MIRROR_PING_URL`, if set, sends that to a monitor of its own.

Sections 4b-1a and 4b-2 are the manual route for a dump without its permission files.

### 4b. MANDATORY — recreate `auth_secrets` and re-provision the OTP pepper

**The dump does not contain this table. Not its rows, and not its definition.**

The backup connected as `crm_readonly` (as `crm_backup` once F02-A is applied; it cannot read this
table either), and on 2026-10-05 the OTP trust boundary
revoked `pg_read_all_data` from that role precisely so the audit credential
could not read the pepper. A table the dump role cannot read cannot be dumped:
`pg_dump` issues a single `LOCK TABLE` covering its whole dump set before it
reads anything, so `--exclude-table-data` fails exactly as a plain dump does
(measured on PostgreSQL 18.6). Only `--exclude-table` removes the table from
that set, and it removes the definition along with the rows.

The two OTP functions restore without complaint, because PL/pgSQL bodies are
not resolved when the function is created. The failure appears at the first
call: `fn_otp_issue` raises on a missing relation, and every OTP-gated path —
order cancellation, support-line identity verification — is down with an error
that does not mention the restore.

Run this as `postgres`, before scaling the app back up:

```sql
CREATE TABLE IF NOT EXISTS auth_secrets (
    secret_key    text PRIMARY KEY,
    secret_value  text NOT NULL CHECK (btrim(secret_value) <> ''),
    created_at    timestamptz NOT NULL DEFAULT now(),
    rotated_at    timestamptz
);

-- The default ACL carries crm_app=arwd/postgres for new relations, so a table
-- created here is granted to the application automatically. All three REVOKEs
-- are load-bearing.
REVOKE ALL ON auth_secrets FROM PUBLIC;
REVOKE ALL ON auth_secrets FROM crm_app;
REVOKE ALL ON auth_secrets FROM crm_readonly;

INSERT INTO auth_secrets (secret_key, secret_value)
VALUES ('otp_pepper', encode(extensions.gen_random_bytes(32), 'hex'))
ON CONFLICT (secret_key) DO NOTHING;
```

`extensions.gen_random_bytes` must be schema-qualified. pgcrypto is installed in
the `extensions` schema, and an ad-hoc session's `search_path` is `"$user",
public`, so the unqualified call fails with 42883. The OTP functions work only
because the artifact pins `search_path` on each of them — that pin is a security
control, and ad-hoc statements qualify rather than lean on the ambient path.

The statement carries no secret: the value is generated inside PostgreSQL, so it
is safe in a terminal, a ticket or a shell history.

**This provisions a NEW pepper, which invalidates every challenge issued before
the incident.** That is correct, not a side effect to work around — the codes
live minutes, and the table comment records the property deliberately. Do not
try to recover the old pepper from a dump; no dump has it.

The full artifact is `governance/sql/auth_otp_trust_boundary.sql` if the
functions themselves also need rebuilding. Verify before moving on:

```sql
SELECT has_table_privilege('crm_app','public.auth_secrets','SELECT');       -- false
SELECT has_table_privilege('crm_readonly','public.auth_secrets','SELECT');  -- false
SELECT count(*) FROM auth_secrets WHERE secret_key = 'otp_pepper';          -- 1
BEGIN; SELECT fn_otp_issue(...); ROLLBACK;   -- must return status 'ok'
```

### 4b-1. Recreate the backup login (once F02-A is applied to production)

The dump carries no roles, so a new cluster has no `crm_backup`, and a restore gives `crm_readonly` whatever
`readonly_role.sql` grants, which includes the password verifiers. As `postgres`, run
`governance/sql/f02a_backup_principal.sql`, give the role a new password, then run
`governance/sql/f02a_readonly_without_verifiers.sql`. `python -m scripts.check_backup_scope --target railway` must report HELD.

### 4b-1a. MANDATORY — re-apply the permission files, in this order

A restore strips every permission, and `app_role.sql` then grants the application more than it may have. The files
below take that back. The order was measured on 2026-12-30 on a restore of a database that held the Stage 1 changes;
others fail (`definer_public_execute_boundary.sql` stops at a function that a later file closes). Skip a file whose
name was not in `schema_migrations` in the dump. Run each as `postgres`, with `ON_ERROR_STOP=1`:

1. `REVOKE EXECUTE ON FUNCTION public.fn_erasure_open(text, uuid), public.fn_erasure_close() FROM PUBLIC;`
   (`erasure_s2_object_creation.sql`, which holds this, must not run twice.)
2. `readonly_role`, `app_role`, `auth_otp_trust_boundary`
3. `cancellation_authority`, `cancellation_enforcement`, `cancellation_reversal`, `cancellation_independent_proof`.
   The last one makes a new key, because the old one is not in the backup, and codes sent before the restore stop working.
   On a new server it also creates the login `crm_cancel_verifier` without a password. Set one with the owner's tool
   (`cancel_owner.ps1`, mode `verifier`) and put it in `CANCEL_VERIFIER_PASSWORD`. Until then customers cannot cancel online
   or by phone, and `/health` shows `cancellation_codes_ready` false
4. `financial_approval_insert_boundary`, `b3b_approval_integrity_boundary`, `governance_policy_record_tax_evidence`
5. `b3a_auth_credentials_app_write_scope`, `b3a_f01_auth_owner_retire`
6. `app_definer_function_grants`, `zi_f3_convert_signup_lead_owner_only`, `definer_public_execute_boundary`
7. The two `f02a_` files, as described above

Then these must all succeed: `check_definer_boundary`, `check_approval_integrity`, `check_credential_write_scope` and
`check_backup_scope` (`python -m scripts.<name>`).

### 4b-2. MANDATORY — close the SECURITY DEFINER boundary before serving

**The dump is taken `--no-owner --no-acl`, so a restored database has no
function privileges at all and every SECURITY DEFINER function is born
executable by PUBLIC.** Measured on a database restored from the 2026-10-16
dump: 22 of 22 open, including credential functions reachable by any role that
can connect.

A SECURITY DEFINER function runs with its OWNER's privileges, so this is not a
cosmetic difference — it hands every principal whatever those functions can do
until it is corrected.

**The database event trigger does not save you here.** It closes functions at
`CREATE`/`ALTER` time, but it is itself just an object in the restore stream:
anything restored before it is never seen by it. Measured directly. That is why
this step exists and why it is before §4c.

```powershell
python -m scripts.check_definer_boundary
```

It reads `DEFINER_CHECK_DSN`, then `DATABASE_URL`, then `DB_DSN`, and prints
which one it used — so there is no doubt which database was checked.

| Exit | Meaning | Action |
|---|---|---|
| **0** | no SECURITY DEFINER function is executable by PUBLIC | proceed to §4c |
| **1** | at least one is, and each is named | **do not scale the app up.** Run `python -m scripts.migrate`: the chain carries `app_definer_function_grants.sql` and `definer_public_execute_boundary.sql`, which re-establish the named application grants and then close PUBLIC. They apply cleanly only after the steps in §4b-1a, and the check then returns 0. For a function named here that those two do not cover, re-apply the artifact that owns it -- never a blanket grant |
| **2** | the check could not run | **do not proceed.** A check that could not run is not a check that passed |

**Exit 0 is required before §4c.** Do not issue a blanket grant to clear a
failure: grant to the one named role that needs the function, or re-apply the
artifact that owns it.

**Scope.** `SECURITY INVOKER` functions are deliberately out of scope — they
run with the caller's own privileges and hundreds are PUBLIC-executable by
design. This step is about `prosecdef` functions only.

### 4c. Then bring the app back

Scale the app back up and confirm `/health` returns 200 with
`database.connected_as` = `crm_app`. **If it reports `postgres`, the separation
is off** — that is a security incident, not a successful recovery.

```powershell
python -m scripts.postdeploy_verify --target railway --app-url https://<app>/health
python -m scripts.verify_invariants
python -m app.core.dsar --coverage
python -m scripts.verify_runtime_ddl
```

## 5. What has actually gone wrong here

Every one of these was found by running the drill, not by reviewing it.

| Symptom | Cause | Now handled by |
|---|---|---|
| RTO printed for a restore that never happened | `createdb`/`pg_restore` exit codes unchecked; `pg_isready` answered by initdb's temporary server | return codes checked; two TCP probes a second apart |
| 223 of 224 tables restored, check passed | ten-table sample; `items` uses `vector`, absent from plain `postgres:18` | all tables compared; pgvector image pinned |
| Count mismatch with nothing wrong | counts read *after* a 208 s dump while indexing continued | counts taken **before** the dump, matching `pg_dump`'s snapshot |

## 6. If the restore fails

- **`pg_restore: error: could not execute query` on extensions** — usually
  benign. Confirm with the table count, not the exit code.
- **`type "vector" does not exist`** — wrong image. Use `pgvector/pgvector:pg18`.
- **`server version mismatch`** — `pg_dump` will not dump a newer server. The
  image major version must be ≥ Railway's (`SHOW server_version;`).
- **Restore completes, app still down** — the database is probably fine. Check
  `/health` for `connected_as` and the scheduler heartbeat before restoring
  again; a rolling-deploy leader race once looked exactly like a data problem
  and cost ten days.

## 7. Gaps in this runbook

Stated rather than left to be discovered mid-incident:

- **§4 has still never been executed against the LIVE database.** What is now
  rehearsed (2026-08-05):
  - `--clean --if-exists` over a populated PG18 database, same image and flags
    (`python -m scripts.rehearse_restore`)
  - the mandatory re-grant, verified by a real query as `crm_app`
  - a full restore **into Railway over the network**, into a scratch database
    on the production instance — 65.2 s, 200 tables, volume peak 235 MB of
    1024 MB, production untouched

  What remains unproven is the irreversible part: dropping and recreating the
  objects the live application is using. That cannot be rehearsed without doing
  it. Everything leading up to it now has measured evidence.

- **Volume headroom.** 1 GB volume, ~250 MB used. Free space is not observable
  from SQL — read it from the Railway dashboard (click `postgres-volume` →
  Metrics) before any restore that writes to that volume. This project has
  already had a volume fill and crash-loop recovery.

- **Point-in-time recovery is a PLAN UPGRADE, not a platform limitation.**
  An earlier version of this runbook and of `scripts/backup_railway.py` stated
  that Railway's managed Postgres cannot do PITR, reasoning from `archive_mode`
  being `context=postmaster`. That reasoning was about the wrong thing: Railway
  offers Backups and PITR **on the Pro plan** (Postgres service → Backups tab).
  Closing the 24-hour RPO is therefore a billing decision, not an engineering
  project. Correcting this here because the original claim would have sent
  someone to re-platform to solve a problem a plan change solves.
- **No point-in-time recovery.** Daily dumps only; anything between them is
  lost. WAL archiving would close this and is not configured.
- **Single copy.** `backups\` lives on one machine. A drive failure takes the
  dumps and the working tree together. Copying the folder to external or cloud
  storage is the cheapest remaining DR improvement and needs no code.
- **No automated restore alarm.** A daily run that stops running is currently
  noticed by a human reading the log.
