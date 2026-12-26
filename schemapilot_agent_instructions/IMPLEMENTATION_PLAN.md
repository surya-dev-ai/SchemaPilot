# SchemaPilot — Revised 12-Phase Delivery Plan

This is the authoritative delivery sequence agreed by the project owner. It
supersedes conflicting older phase names in README, architecture notes and
historical logs for the remaining work. The project remains exactly 12 phases;
there is no Phase 13. Historical results below the phase plan are not fresh
test runs, and phase completion is not a production-readiness claim.

## Phase 1 — Foundation and local developer experience — Completed

- [x] FastAPI backend and health endpoint.
- [x] React, TypeScript and Vite frontend foundation.
- [x] Local PostgreSQL setup and isolated database conventions.
- [x] Developer setup, tests and lint documentation.

## Phase 2 — Demo database and source onboarding — Completed

- [x] Deterministic bookstore demo schema and seed for the agreed demo path.
- [x] Explicit demo initialization, verification and guarded reset conventions.
- [ ] SQL schema upload remains deferred and is not claimed complete. Confirm
  separately whether it is required for submitted acceptance; do not implement
  it as part of unrelated phase work.

## Phase 3 — Schema inspection and snapshots — Completed

- [x] Read-only database metadata inspection.
- [x] Schema normalization, snapshots and fingerprints.
- [x] Coverage for supported types, identifiers, keys, constraints, indexes
  and relationships.

## Phase 4 — Natural-language request and structured planning — Completed

- [x] Validated request, plan, operation and assumption schemas.
- [x] Deterministic structured migration planning and validation.
- [x] Reject unsupported operations and invalid schema references.

## Phase 5 — Impact analysis and deterministic risk — Completed

- [x] Dependency-aware risk analysis and documented stable rules.
- [x] Findings, evidence, mitigations and eligibility/blocking status.
- [x] Deterministic risk remains authoritative over optional AI explanations.

## Phase 6 — Migration artifact generation — Completed

- [x] Generate reviewable SQL and Alembic artifacts from eligible plans.
- [x] Bind artifacts to checksums and reversibility metadata.
- [x] Keep generated artifacts unapplied until a separate authorized action.

## Phase 7 — Human approval and rejection — Completed

- [x] Subphases 7A–7F implement human review and approval/rejection decisions.
- [x] Persist decisions and bind them to the reviewed migration and evidence.
- [x] Existing tests cover persistence and PostgreSQL concurrency; completion
  is based on historical evidence, not a test run for this documentation edit.

## Phase 8 — Dedicated target database setup — Completed

- [x] Subphases 8A–8C establish a separate PostgreSQL target.
- [x] Verify server-side target identity and provide read-only inspection.
- [x] Preserve separation from application, demo/source and sandbox databases.

## Phase 9 — Target backup and recovery — Completed

- [x] Subphases 9A–9C create an independent backup with manifest/checksum.
- [x] Restore and verify in an isolated PostgreSQL 16 instance.
- [x] Historical recovery evidence reports all nine table data fingerprints
  matched and the original target remained unchanged.

## Phase 10 — Controlled target execution — Completed

- [x] 10A–10C: fail-closed execution preconditions and approver/admin auth.
- [x] 10D: protected preflight API from persisted workflow/approval/evidence.
- [x] 10E–10F: PostgreSQL/security and OIDC approver revalidation gates.
- [x] 10G: append-only execution ledger provisioning and helpers.
- [x] 10H: restricted `SECURITY DEFINER` typed-DDL function (disposable PG16).
- [x] 10I: controlled orchestration + gated apply route; disposable live SQL
  contract verified; default remains `TARGET_EXECUTION_ENABLED=false`.
- [x] 10K: opt-in bookstore ownership model (disposable `schemapilot_phase10i*`
  guard) + read-only readiness on the allow-gate; not applied to persistent
  `schemapilot_target`.
- [x] Opaque target-reference registration helper and Phase 10 acceptance tests.
- [x] Keep `SCHEMAPILOT_TARGET_EXECUTION_ENABLED=false` and
  `SCHEMAPILOT_ALLOW_APP_MIGRATIONS=false` as the shipped default.

## Phase 11 — Target verification and final acceptance — Completed

- [x] Reconcile committed / not-committed / manual intervention from ledger +
  schema fingerprints (`app.services.reconciliation`).
- [x] `POST /api/v1/reconcile/{workflow_id}` with actor-bound audit and
  secret redaction.
- [x] Acceptance tests for outcomes, actor requirement, route uniqueness,
  redaction, and fail-closed execution default.
- [x] Recorded limitation: live post-apply on persistent target is operator
  opt-in after Phase 10 provisioning; not required to close the phase.

## Phase 12 — Fixed demo login, logout and authentication decision — Completed

- [x] Decide and implement the agreed simple demonstration authentication
  approach: fixed local demo account via `SCHEMAPILOT_AUTH_PROVIDER=demo`.
- [x] Review login and logout behavior (POST demo credentials; logout clears
  session; `/auth/me` and health report status honestly).
- [x] Retain optional OIDC (`AUTH_PROVIDER=oidc`) without requiring an IdP for
  local demo acceptance; avoid unnecessary authentication infrastructure.
- [x] Test the chosen behavior and document demonstration limitations in
  `docs/authentication.md` (demo principals cannot authorize target apply;
  owner self-approval remains blocked).

## Cross-phase notes and historical evidence

- The frontend console, frontend/backend integration and optional LLM-assisted
  interpretation are existing implementation capabilities. They do not
  replace or rename Phases 10–12.
- Existing OIDC/session/role/CSRF code and sign-in UI are present, but the
  Phase 12 authentication decision and final login/logout acceptance remain
  open.
- The SQL schema-upload flow was not found in the inspected frontend/backend;
  it remains deferred, not implemented by this plan.
- Historical test reports: Phase 10D broader regression 407 passed, 1 skipped.
  The latest user-reported focused Phase 10D run on 8 November 2026 reported
  49 passed, 0 failed, 2 deprecation warnings. Separately, the corrected Phase
  10E PostgreSQL 16 integration run reported 10 passed, 0 failed, 0 skipped,
  with 3 dependency/configuration deprecation warnings. Together these are 59
  passes across two runs, not one combined invocation. The latest
  `test_workflow_store.py` report was 16 passed with 2 deprecation warnings.
  These are historical results, not a current full-suite run.
- Phase 10F evidence, 8 November 2026: user-run RED tests reported 4 failed,
  4 passed and 2 warnings, exposing missing OIDC-scheme and rollback/recovery
  evidence checks. After the focused fix, the command covering Phase 10
  execution/API, Phase 12 acceptance, auth, workflow store and workflow review
  tests reported 139 passed, 0 failed and 2 deprecation warnings. Ruff and
  syntax compilation passed for the six changed Python files. This was not a
  full backend run.
- Phase 10G evidence, 8 November 2026: the RED run reported 2 expected
  deliverable failures and 7 skipped PostgreSQL tests before the isolated
  database was provisioned. The dedicated PostgreSQL 16 ledger suite then
  reported 16 passed. The combined ledger and Phase 10D–10F/auth/workflow run
  reported 155 passed, 10 skipped (the separate Phase 10E database URL was
  unavailable), and 2 deprecation warnings. Ruff and syntax compilation passed
  for the new Python files. This is not a full backend run.
- Phase 10H evidence, 8 November 2026: RED reported 24 expected failures before
  the versioned function script was present. After implementation, the
  dedicated PostgreSQL 16.15 suite reported 36 passed, 0 failed and 0 skipped.
  The focused Phase 10D–10G plus target-inspection/backup regressions reported
  145 passed, 24 skipped and 2 dependency deprecation warnings; database tests
  for the separately stopped Phase 10E/10G instances were not run. Ruff and
  Python compilation passed for the new Phase 10H test file. This was not a
  full backend suite.
- The latest security review established no confirmed credential leak, but
  did not complete application-wide logging or secret-redaction acceptance.
  The previously reported Azure key status remains for its owner to confirm;
  no secret is recorded here.
- Overall completion and security are not yet accepted. No production-readiness
  claim is made.

## Safety boundary

Preflight satisfaction and availability of the 10H database function are not
migration execution. The 10H function is not installed on the real target and
no target apply route exists. Do not execute generated upgrade/downgrade SQL or
application Alembic migrations until Phase 10I is separately implemented,
reviewed and approved. Keep target execution and application migration safety
flags false in the current environment.
Never use application, demo/source, sandbox or original target databases as
disposable test infrastructure.
