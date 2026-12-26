import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import * as workflowDetail from "./WorkflowDetailView";

type ReviewPanel = ComponentType<Record<string, unknown>>;

function reviewerPanel(): ReviewPanel {
  const candidate = (workflowDetail as unknown as Record<string, unknown>).WorkflowPackageReviewPanel;
  expect(candidate, "Reviewer package view is not implemented").toBeTypeOf("function");
  return candidate as ReviewPanel;
}

describe("reviewer migration package view", () => {
  it("renders exact SQL, evidence, and the saved-evidence freshness warning", () => {
    const Panel = reviewerPanel();
    const markup = renderToStaticMarkup(createElement(Panel, {
      workflowId: "wf-1",
      detail: { id: "wf-1", migration_id: "sp123", state: "report_ready", artifact_checksum: "sha256:artifact", report_checksum: "sha256:report", evidence_fingerprint: "sha256:evidence", approvals: [], eligible_for_review: true, report_stale: false, fully_reversible: false, rollback_status: "not_verified", report: { request: "add field", interpreted_intent: "add field", operations: [], risk_findings: [], blocking_reasons: [], missing_evidence: [], sandbox: null, downgrade_executed: false, data_loss_limitations: [], snapshot_recovery: null } },
      package: {
        workflow_id: "wf-1",
        migration_id: "sp123",
        artifact_id: "sp123",
        artifact_checksum: "sha256:artifact",
        report_checksum: "sha256:report",
        upgrade_sql: "ALTER TABLE users ADD COLUMN exact_text text;\n",
        downgrade_sql: "ALTER TABLE users DROP COLUMN exact_text;\n",
        artifact_verified: true,
        reversibility: "partially_reversible",
        operation_reversibility: [],
        alembic_source: "",
      },
      auth: { enabled: true, authenticated: true, user: { roles: ["approver"] } },
      events: [],
    }));
    expect(markup).toContain("ALTER TABLE users ADD COLUMN exact_text text;");
    expect(markup).toContain("ALTER TABLE users DROP COLUMN exact_text;");
    expect(markup).toContain("not a live database recheck");
    expect(markup).toContain("sha256:artifact");
  });

  it("shows decision controls only for an authenticated eligible approver without a terminal decision", () => {
    const Panel = reviewerPanel();
    const common = { workflowId: "wf-1", package: { workflow_id: "wf-1", migration_id: "sp123", artifact_id: "sp123", artifact_checksum: "sha256:artifact", report_checksum: "sha256:report", artifact_verified: true, reversibility: "fully_reversible", operation_reversibility: [], alembic_source: "", upgrade_sql: "", downgrade_sql: "" }, events: [] };
    const eligible = { id: "wf-1", migration_id: "sp123", state: "report_ready", artifact_checksum: "sha256:artifact", report_checksum: "sha256:report", evidence_fingerprint: "sha256:evidence", approvals: [], eligible_for_review: true, report_stale: false, fully_reversible: true, rollback_status: "exact_restoration", report: { request: "add field", interpreted_intent: "add field", operations: [], risk_findings: [], blocking_reasons: [], missing_evidence: [], sandbox: null, downgrade_executed: false, data_loss_limitations: [], snapshot_recovery: null } };
    const approver = { enabled: true, authenticated: true, user: { roles: ["approver"] } };
    const allowed = renderToStaticMarkup(createElement(Panel, { ...common, detail: eligible, auth: approver }));
    expect(allowed).toContain("Approve package");
    expect(allowed).toContain("Reject package");

    const terminal = renderToStaticMarkup(createElement(Panel, {
      ...common,
      detail: { ...eligible, state: "rejected" },
      auth: approver,
      events: [{ event_type: "review_rejected", detail: { reviewer_identity: "reviewer@example.test", reason: "Needs revision" }, created_at: "2026-11-04T00:00:00Z" }],
    }));
    expect(terminal).not.toContain("Approve package");
    expect(terminal).toContain("reviewer@example.test");
    expect(terminal).toContain("Needs revision");
  });

  it("explains unavailable review for unauthenticated users and package errors", () => {
    const Panel = reviewerPanel();
    const markup = renderToStaticMarkup(createElement(Panel, {
      workflowId: "wf-1",
      detail: { id: "wf-1", migration_id: "sp123", state: "report_ready", artifact_checksum: "sha256:artifact", report_checksum: "sha256:report", evidence_fingerprint: "sha256:evidence", approvals: [], eligible_for_review: false, report_stale: false, fully_reversible: false, rollback_status: "not_verified", report: { blocking_reasons: [], missing_evidence: [] } },
      package: null,
      packageError: "artifact_integrity_failed",
      auth: { enabled: false, authenticated: false, user: null },
      events: [],
    }));
    expect(markup).not.toContain("Approve package");
    expect(markup).toContain("authenticated Approver session is required");
    expect(markup).toContain("artifact_integrity_failed");
  });
});
