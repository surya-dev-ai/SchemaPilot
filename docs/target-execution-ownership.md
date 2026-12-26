# Target execution ownership (Phase 10K)

Phase 10H’s restricted `SECURITY DEFINER` function may alter eligible
`bookstore` tables only when those tables are owned by
`schemapilot_execution_owner` (the function compares `relowner` to
`current_user` while running as that role).

## Opt-in transfer script

`docker/target/10k_bookstore_execution_ownership_v1.sql` transfers the
`bookstore` schema plus its tables/partitions and sequences to
`schemapilot_execution_owner`.

Rules:

- **OPT-IN only.** The script is under `docker/target/`, not `init/`, and is
  never applied by target container bootstrap.
- **Disposable databases only.** The script refuses any database that is not
  named with the `schemapilot_phase10i` prefix, and separately refuses
  `schemapilot_target`.
- **Never** apply it to the persistent `schemapilot-target-db` / port 5436
  volume or any long-lived target.
- Keep `SCHEMAPILOT_TARGET_EXECUTION_ENABLED=false` unless a separate, explicit
  ownership and apply review is complete.

## Read-only readiness helper

`app.services.target_execution_ownership` provides:

- `required_bookstore_ownership()` — pure description of the expected owner
  surface
- `BOOKSTORE_OWNERSHIP_READINESS_SQL` — SELECT-only catalog query
- `evaluate_bookstore_ownership_readiness(row | None)` — pure structured
  status (`ready` / `not_ready` / `not_checked`)
- `inspect_bookstore_ownership_readiness(connection)` — SELECT-only inspect
- `assert_bookstore_owned_by_execution_owner(connection)` — fails closed when
  the schema or any `r`/`p`/`S` relation is not owned by
  `schemapilot_execution_owner`

The assertion is safe to run against any database, including the persistent
target; it never issues `ALTER OWNER`.

## Preflight wiring

- HTTP GET `target-execution-preflight` stays evidence-only and does **not**
  open a target connection. Ownership stays `not_checked` / informational
  there; `assert_target_execution_preconditions` does not require it.
- `assert_target_execution_allowed` (enabled execution only) fail-closes unless
  `bookstore_ownership_status == "ready"`.
- Controlled execution populates readiness via the disposable
  `execution_engine` (phase10i\* binding; persistent port 5436 is rejected by
  endpoint validation) before the allow gate.

## Relationship to backup/restore

Restore verification intentionally normalizes ownership to the restore role
and does not preserve source owners. See
[phase10i-backup-restore.md](phase10i-backup-restore.md). Ownership for
restricted execution is a separate, reviewed concern and must not be inferred
from a successful restore.
