# Phase 10I backup and restore verification

Phase 10I backup verification restores a PostgreSQL custom archive into a
separate database on the isolated restore PostgreSQL instance. The provider
accepts only the explicitly pinned `postgres:16-alpine@sha256:<digest>`
reference. Before using a container it inspects that reference locally and
requires the container's configured reference, actual image ID, inspected image
ID, and `postgres@sha256:<digest>` repository digest to agree. Missing or
contradictory Docker inspection fields fail closed.

## Extension handling

The archive TOC and generated pre-data SQL are inspected before a restore
database is created. Extension names must match the source database's captured
extension inventory; required versions come from that source inventory and
must agree with any version recorded in the archive SQL. Only `plpgsql` version
`1.0` in `pg_catalog` is currently supported. Unknown extension names,
duplicate or incomplete extension entries, unrecognized creation SQL, a
different version/schema, or an unavailable or non-trusted version in the
pinned restore image fail before archive restoration. This allowlist is
intentionally narrow; additional extensions require an explicit review and
tests.

The provider creates a fresh database from `template0` and uses the bootstrap
administrator only to inspect the image's available extension version/trust
metadata and create that database with the restore login as owner. An extension
must be marked trusted by the pinned PostgreSQL image and available at the
exact required version.
The dedicated restore login installs the approved trusted extension in its
owned database; non-trusted extensions are rejected rather than installed
with elevated privileges. The provider removes extension-creation TOC entries
from the list passed to `pg_restore`, so an extension installed during
preparation is not created a second time. Archive comments and other entries
remain in the restore list. Archive restoration and all post-restore checks
then use only the dedicated non-superuser restore login. A failed restore is
dropped using that login; the provider has no credential fallback. Failure to
clean a partial database is reported as a separate restore failure.

The opt-in PostgreSQL integration tests exercise the actual SCRAM Unix-socket
login, reject a wrong password and a superuser-only file-read operation, and
run the archive restore and extension comparison. Those tests require the
separately provisioned isolated test environment; they were not run as part of
this implementation task.

## Fidelity and normalization

The restore is a content/schema verification copy, not a reconstruction of
source role configuration.

| Property | Verification semantics |
|---|---|
| Schema definitions | Compared using the selected `bookstore` and `schemapilot_metadata` schema dump, excluding owner and ACL statements. |
| Tables and data | Bookstore table inventory, row counts, and canonical row-content fingerprints are compared. |
| Indexes and constraints | Included in the selected schema-definition fingerprint. |
| Sequences | Bookstore sequence definitions and state are compared. |
| Extensions | Extension names and versions are compared; archive-required extensions must pass the allowlist and image-availability preflight. |
| Ownership | Source ownership is intentionally not preserved. User objects in the two application schemas and restored extensions must be owned by `schemapilot_phase10i_restore`. |
| Grants and ACLs | Source grants and ACLs are intentionally not preserved. The restore omits archive ACL entries and rejects unexpected explicit grants in the application schemas and database ACL. |

`--no-owner --no-acl` therefore does not mean full PostgreSQL fidelity. Schema
and data fingerprints are evaluated separately from ownership/ACL checks;
source roles, memberships, grants, ownership, database settings, and external
dependencies are not imported or compared. Any future requirement to recover
source ownership or grants needs a separate reviewed mapping of approved
restore roles and explicit grants; importing arbitrary production roles or
granting the restore login superuser privileges is not an acceptable shortcut.

## Opaque target-reference registration

Controlled execution binds ledger and backup records to an opaque target
reference, not a hostname or database name. Operators register it with:

```dotenv
SCHEMAPILOT_TARGET_EXECUTION_TARGET_REFERENCE=target_<unique-opaque-id>
```

Rules:

- Must match `^target_[a-z0-9_-]{16,120}$`.
- Generate a unique value per dedicated target; never reuse disposable Phase
  10I test ids or demo labels.
- Setting the reference does **not** enable apply. Keep
  `SCHEMAPILOT_TARGET_EXECUTION_ENABLED=false` until ownership, backup runtime,
  and OIDC gates are explicitly approved.
- Validation helpers live in `app.services.target_reference` and do not open a
  database connection.

Disposable Phase 10I SQL-contract tests may be verified against an isolated
PostgreSQL 16 resource. That does not authorize applying 10H/10I scripts or
ownership changes to the persistent `schemapilot_target` database.

For the opt-in disposable ownership-transfer script and the read-only
bookstore ownership readiness helper, see
[target-execution-ownership.md](target-execution-ownership.md).
