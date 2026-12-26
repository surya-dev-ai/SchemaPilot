import { useEffect, useState } from "react";
import {
  approvalUiAllowed,
  formatApiError,
  getAudit,
  getAuthSession,
  getWorkflow,
  getWorkflowPackage,
  rollbackLabel,
  setCsrfToken,
  submitReviewDecision,
  type ReviewDecisionPayload,
  type ReviewDecisionResponse,
} from "../api/client";
import type {
  AuditEventSummary,
  AuthSession,
  WorkflowDetail,
  WorkflowPackage,
} from "../api/types";
import { ErrorBanner } from "../components/ErrorBanner";

type Props = { workflowId: string; onBack: () => void };
type ReviewAction = (payload: ReviewDecisionPayload) => Promise<ReviewDecisionResponse>;
type LoadState =
  | { kind: "loading" }
  | {
      kind: "ready";
      detail: WorkflowDetail;
      events: AuditEventSummary[];
      packageData: WorkflowPackage | null;
      packageError: string | null;
      auth: AuthSession | null;
    }
  | { kind: "error"; message: string };

export function WorkflowDetailView({ workflowId, onBack }: Props) {
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const [reload, setReload] = useState(0);
  const [decisionError, setDecisionError] = useState<string | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const [detail, audit] = await Promise.all([
          getWorkflow(workflowId, controller.signal),
          getAudit(workflowId, controller.signal),
        ]);
        const [packageResult, authResult] = await Promise.allSettled([
          getWorkflowPackage(workflowId, controller.signal),
          getAuthSession(controller.signal),
        ]);
        const packageData = packageResult.status === "fulfilled" ? packageResult.value : null;
        const packageError = packageResult.status === "rejected" ? formatApiError(packageResult.reason) : null;
        const auth = authResult.status === "fulfilled" ? authResult.value : null;
        if (auth) setCsrfToken(auth.csrf_token);
        if (!controller.signal.aborted) {
          setState({ kind: "ready", detail, events: audit.events, packageData, packageError, auth });
        }
      } catch (error) {
        if (!controller.signal.aborted) setState({ kind: "error", message: formatApiError(error) });
      }
    }
    void load();
    return () => controller.abort();
  }, [workflowId, reload]);

  if (state.kind === "loading") return <div className="loading-card" role="status">Loading workflow details and saved package…</div>;
  if (state.kind === "error") return <div className="stack"><button type="button" onClick={onBack}>Back to history</button><ErrorBanner message={state.message} /><button type="button" onClick={() => { setState({ kind: "loading" }); setReload((value) => value + 1); }}>Try again</button></div>;

  const { detail, events, packageData, packageError, auth } = state;
  const onDecision: ReviewAction = async (payload) => {
    const result = await submitReviewDecision(workflowId, payload);
    setDecisionError(null);
    setReload((value) => value + 1);
    return result;
  };
  return (
    <div className="page-stack">
      <button type="button" className="back-button" onClick={onBack}>← Back to history</button>
      <div className="page-heading"><div><p className="eyebrow">Workflow details</p><h2>{detail.migration_id}</h2><p className="page-description">Review the saved migration package and recorded safety evidence.</p></div><span className="status-pill">{detail.state.replaceAll("_", " ")}</span></div>
      {decisionError ? <ErrorBanner message={decisionError} /> : null}
      <WorkflowPackageReviewPanel
        workflowId={workflowId}
        detail={detail}
        package={packageData}
        packageError={packageError}
        auth={auth}
        events={events}
        onDecision={onDecision}
      />
    </div>
  );
}

type PackagePanelProps = {
  workflowId: string;
  detail: WorkflowDetail;
  package: WorkflowPackage | null;
  packageError?: string | null;
  auth: AuthSession | null;
  events: AuditEventSummary[];
  onDecision?: ReviewAction;
};

export function WorkflowPackageReviewPanel({
  workflowId,
  detail,
  package: savedPackage,
  packageError = null,
  auth,
  events,
  onDecision,
}: PackagePanelProps) {
  const [pending, setPending] = useState<"approved" | "rejected" | null>(null);
  const [reason, setReason] = useState("");
  const [formError, setFormError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [decisionResult, setDecisionResult] = useState<ReviewDecisionResponse | null>(null);
  const report = detail.report;
  const packageMatches = Boolean(
    savedPackage?.artifact_verified === true
      && savedPackage.workflow_id === workflowId
      && savedPackage.migration_id === detail.migration_id
      && savedPackage.artifact_id === detail.migration_id
      && savedPackage.artifact_checksum === detail.artifact_checksum
      && savedPackage.report_checksum === detail.report_checksum,
  );
  const existingDecision = events.find((event) => event.event_type === "review_approved" || event.event_type === "review_rejected");
  const gate = report ? approvalUiAllowed(detail, auth, packageMatches, Boolean(existingDecision)) : {
    allowed: false,
    reason: "Workflow evidence is unavailable.",
  };

  async function confirmDecision() {
    if (!pending || !onDecision) return;
    const trimmedReason = reason.trim();
    if (pending === "rejected" && !trimmedReason) {
      setFormError("Enter a non-empty reason before rejecting this package.");
      return;
    }
    setSubmitting(true);
    setFormError(null);
    try {
      const result = await onDecision({
        decision: pending,
        confirm: true,
        artifact_checksum: detail.artifact_checksum,
        report_checksum: detail.report_checksum,
        evidence_fingerprint: detail.evidence_fingerprint,
        ...(pending === "rejected" ? { reason: trimmedReason } : {}),
      });
      setDecisionResult(result);
      setPending(null);
    } catch (error) {
      setFormError(formatApiError(error));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <>
      <aside className="banner banner-warn evidence-freshness" role="note">
        Evidence verification reflects the saved workflow and persisted validation records. It is not a live database recheck. External database changes that have not been recorded in this workflow may not be detected.
      </aside>

      <dl className="facts">
        <div><dt>Workflow ID</dt><dd className="mono">{detail.id}</dd></div>
        <div><dt>Migration ID</dt><dd className="mono">{detail.migration_id}</dd></div>
        <div><dt>Workflow state</dt><dd>{detail.state.replaceAll("_", " ")}</dd></div>
        <div><dt>Review readiness</dt><dd>{detail.eligible_for_review ? "Eligible in saved report" : "Blocked in saved report"}</dd></div>
        <div><dt>Evidence freshness</dt><dd>{detail.report_stale ? "Marked stale" : "Persisted evidence current"}</dd></div>
      </dl>

      <article className="panel"><h3>Migration summary and request</h3>
        <p>{report?.request ?? "Request text is not available."}</p>
        <p className="muted">{report?.interpreted_intent ?? "No interpreted intent was saved."}</p>
        <p><strong>{savedPackage?.summary ?? report?.interpreted_intent ?? "No migration summary recorded."}</strong></p>
        {report?.operations?.length ? <ul className="operation-list">{report.operations.map((operation) => <li key={operation.id}><span className="operation-kind">{operation.kind.replaceAll("_", " ")}</span><span>{operation.summary}</span></li>)}</ul> : <p className="muted">No structured operations are available.</p>}
      </article>

      <article className="panel"><h3>Artifact integrity and package binding</h3>
        <p>Artifact verification: <strong>{packageMatches ? "Verified saved artifact" : "Not verified"}</strong></p>
        <dl className="inline-facts"><div><dt>Artifact ID</dt><dd className="mono">{savedPackage?.artifact_id ?? detail.migration_id}</dd></div><div><dt>Artifact checksum</dt><dd className="mono">{savedPackage?.artifact_checksum ?? detail.artifact_checksum}</dd></div><div><dt>Report checksum</dt><dd className="mono">{savedPackage?.report_checksum ?? detail.report_checksum}</dd></div></dl>
        {!packageMatches ? <p className="banner banner-warn">{packageError ?? "Package identifiers or checksums do not match this workflow. Review decisions are disabled."}</p> : <p className="muted">This exact saved package is bound to the review decision request.</p>}
      </article>

      {savedPackage && packageMatches ? <>
        <article className="panel"><h3>Exact saved upgrade SQL</h3><details open><summary>Show or hide full upgrade SQL</summary><pre className="code-block sql-package">{savedPackage.upgrade_sql}</pre></details><p className="muted">Generated for review only. SchemaPilot does not provide an execute or apply action here.</p></article>
        <article className="panel"><h3>Exact saved downgrade SQL</h3><details open><summary>Show or hide full downgrade SQL</summary><pre className="code-block sql-package">{savedPackage.downgrade_sql}</pre></details>
          <p>Recorded reversibility: {savedPackage.reversibility.replaceAll("_", " ")}</p>
          {savedPackage.operation_reversibility.map((item) => <div className="finding-card" key={item.operation_id}><strong>{item.kind.replaceAll("_", " ")} · {item.reversibility.replaceAll("_", " ")}</strong><p>{item.downgrade_effect}</p>{item.data_loss_on_downgrade ? <p className="banner banner-warn">This downgrade may lose data; recreating a dropped column does not restore its previous values.</p> : null}</div>)}
        </article>
        <article className="panel"><h3>Alembic migration source</h3><details><summary>Show verified migration module</summary><pre className="code-block sql-package">{savedPackage.alembic_source}</pre></details></article>
      </> : <article className="panel"><h3>Saved migration package</h3><p role="alert">{packageError ?? "The package is unavailable or failed integrity verification. SQL is withheld and decisions are disabled."}</p></article>}

      <article className="panel"><h3>Risk assessment and policy findings</h3>
        <p>Risk findings are persisted per operation; the report does not provide a separate aggregate risk label.</p>
        {report?.risk_findings?.length ? <div className="finding-list">{report.risk_findings.map((finding) => <div className="finding-card" key={finding.id}><strong>{finding.disposition.replaceAll("_", " ")} · {finding.severity}</strong><p>{finding.explanation}</p>{finding.mitigation ? <p>Safer option: {finding.mitigation}</p> : null}<p className="muted">Evidence: {finding.evidence.join("; ") || "None recorded"}</p></div>)}</div> : <p>No risk findings recorded.</p>}
        {report?.blocking_reasons?.length ? <><h4>Blocking findings</h4><ul>{report.blocking_reasons.map((reason) => <li key={reason}>{reason}</li>)}</ul></> : <p>No blocking findings recorded.</p>}
        {report?.missing_evidence?.length ? <><h4>Required evidence gaps</h4><ul>{report.missing_evidence.map((item) => <li key={item}>{item}</li>)}</ul></> : <p>No missing evidence recorded.</p>}
      </article>

      <article className="panel"><h3>Recorded sandbox validation</h3>
        {report?.sandbox ? <><p>Status: <strong>{report.sandbox.result}</strong> · Artifact: <span className="mono">{report.sandbox.migration_id}</span> · Checkpoint: <span className="mono">{report.sandbox.snapshot_session_id ?? "not recorded"}</span></p><p>Upgrade result: {String(report.sandbox.upgrade_applied)} · Sandbox restored after validation: {String(report.sandbox.restored)}</p><ul>{report.sandbox.checks.map((check) => <li key={check.name}><strong>{check.name}</strong> · {check.status} — {check.detail}</li>)}</ul>{report.sandbox.error ? <p role="alert">{report.sandbox.error}</p> : null}</> : <p>No sandbox validation evidence was persisted.</p>}
        <p className="muted">This is recorded sandbox simulation evidence. It is not execution against a target database.</p>
      </article>

      <article className="panel"><h3>Migration downgrade evidence</h3><p>Downgrade operation executed: {String(report?.downgrade_executed ?? false)}</p><p>Recorded result: {rollbackLabel(detail.rollback_status)} · Fully reversible: {String(detail.fully_reversible)}</p>{report?.data_loss_limitations?.length ? <ul>{report.data_loss_limitations.map((item) => <li key={item}>{item}</li>)}</ul> : <p>No downgrade data-loss caveat recorded in this report.</p>}</article>

      <article className="panel"><h3>Snapshot and recovery evidence</h3>
        {report?.snapshot_recovery ? <><p>Checkpoint: <span className="mono">{report.snapshot_recovery.checkpoint_id ?? "not recorded"}</span></p><p>Backup: {report.snapshot_recovery.backup_status} · Restore: {report.snapshot_recovery.restore_status} · Retained: {String(report.snapshot_recovery.checkpoint_retained)}</p><p>Schema fingerprint: {report.snapshot_recovery.baseline_schema_fingerprint ?? "not recorded"} → {report.snapshot_recovery.restored_schema_fingerprint ?? "not recorded"}; match {String(report.snapshot_recovery.schema_match)}</p><p>Data fingerprint: {report.snapshot_recovery.baseline_data_fingerprint ?? "not recorded"} → {report.snapshot_recovery.restored_data_fingerprint ?? "not recorded"}; match {String(report.snapshot_recovery.data_match)}</p><ul>{report.snapshot_recovery.verification_checks.map((check) => <li key={check.name}>{check.name} · {check.status}: {check.detail}</li>)}</ul>{report.snapshot_recovery.error ? <p role="alert">{report.snapshot_recovery.error}</p> : null}</> : <p>No snapshot recovery evidence was persisted.</p>}
        <p className="muted">Sandbox checkpoint recovery is not an independent production backup or disaster recovery system.</p>
      </article>

      <article className="panel"><h3>Review decision and audit history</h3>
        {decisionResult ? <p role="status">Decision recorded: {decisionResult.decision} by {decisionResult.reviewer_identity} at {new Date(decisionResult.created_at).toLocaleString()}{decisionResult.reason ? ` — ${decisionResult.reason}` : ""}</p> : null}
        {existingDecision ? <div className="finding-card"><strong>{existingDecision.event_type.replace("review_", "").replaceAll("_", " ")}</strong><p>Reviewer: {String(existingDecision.detail.reviewer_identity ?? "Not recorded")}</p><p>Decision time: {new Date(existingDecision.created_at).toLocaleString()}</p>{typeof existingDecision.detail.reason === "string" ? <p>Reason: {existingDecision.detail.reason}</p> : null}<p>Artifact checksum: {String(existingDecision.detail.artifact_checksum ?? "Not recorded")} · Report checksum: {String(existingDecision.detail.report_checksum ?? "Not recorded")}</p></div> : <p>No Phase 7 review decision is recorded.</p>}
        {detail.approvals.length ? <details className="technical-details"><summary>Legacy target-specific approval records</summary><ul>{detail.approvals.map((approval) => <li key={approval.id}>{approval.decision} for {approval.target_identity} · {approval.approver_identity ?? "No authenticated reviewer"}</li>)}</ul></details> : null}
        <details className="technical-details"><summary>Audit events ({events.length})</summary>{events.length ? <div className="audit-list">{events.map((event) => <details className="audit-event" key={event.id}><summary>{event.event_type.replaceAll("_", " ")} · {new Date(event.created_at).toLocaleString()}</summary><pre className="code-block">{JSON.stringify(event.detail, null, 2)}</pre></details>)}</div> : <p>No audit events recorded.</p>}</details>
      </article>

      <article className="panel"><h3>Human package review</h3>
        <p>Approval means this exact package may proceed to dedicated target setup. It does not create a target, authorise SQL execution, or apply a migration.</p>
        {!auth?.enabled || !auth.authenticated ? <p className="banner banner-warn">A configured authenticated Approver session is required. Authentication is currently unavailable or no authenticated session is active.</p> : auth.user?.roles.some((role) => ["approver", "admin"].includes(role.toLowerCase())) ? null : <p className="banner banner-warn">Your authenticated account does not have the Approver role.</p>}
        {!gate.allowed ? <p className="banner banner-warn">{gate.reason}</p> : null}
        {gate.allowed && !pending ? <div className="review-actions"><button type="button" onClick={() => { setPending("approved"); setFormError(null); }}>Approve package</button><label htmlFor="review-rejection-reason">Rejection reason</label><textarea id="review-rejection-reason" value={reason} onChange={(event) => setReason(event.target.value)} rows={3} /><button type="button" className="button-secondary" onClick={() => { if (!reason.trim()) { setFormError("Enter a non-empty reason before rejecting this package."); return; } setPending("rejected"); setFormError(null); }}>Reject package</button></div> : null}
        {pending ? <div className="confirm-panel" role="group" aria-label="Confirm review decision"><p>Confirm {pending} for workflow <span className="mono">{workflowId}</span>, migration <span className="mono">{detail.migration_id}</span>, artifact <span className="mono">{detail.artifact_checksum}</span>?</p>{pending === "rejected" ? <p>Reason: {reason.trim()}</p> : null}<button type="button" disabled={submitting} onClick={() => void confirmDecision()}>Confirm {pending}</button><button type="button" className="button-secondary" disabled={submitting} onClick={() => setPending(null)}>Cancel</button></div> : null}
        {formError ? <p className="banner banner-warn" role="alert">{formError}</p> : null}
        {decisionResult ? <p className="banner banner-success" role="status">The backend recorded {decisionResult.decision}; workflow detail and history are refreshing.</p> : null}
      </article>
    </>
  );
}
