"""Persisted workflow and approval models. Target apply stays out of scope."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.report import SafetyReport
from app.schemas.rollback import RollbackStatus

WorkflowState = Literal[
    "report_ready",
    "approval_recorded",
    "approved_for_target_setup",
    "rejected",
    "blocked",
]
ApprovalDecision = Literal["approved", "rejected"]
LegacyApprovalDecision = Literal["recorded", "rejected"]
WorkflowVisibility = Literal["shared", "private"]


class WorkflowSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    source_id: str
    migration_id: str
    artifact_checksum: str
    schema_fingerprint: str
    visibility: WorkflowVisibility = "shared"
    state: WorkflowState
    eligible_for_review: bool
    report_stale: bool
    rollback_status: RollbackStatus
    created_at: str
    updated_at: str


class WorkflowListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflows: list[WorkflowSummary]


class ApprovalSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    migration_id: str
    artifact_checksum: str
    report_checksum: str
    target_identity: str
    decision: LegacyApprovalDecision
    authentication_available: bool
    approver_identity: str | None
    limitation: str
    created_at: str


class AuditEventSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    event_type: str
    detail: dict[str, object]
    created_at: str


class WorkflowDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    source_id: str
    migration_id: str
    artifact_checksum: str
    artifact_status: str
    artifact_applied: Literal[False] = False
    schema_fingerprint: str
    visibility: WorkflowVisibility = "shared"
    state: WorkflowState
    report_checksum: str
    evidence_fingerprint: str
    report_stale: bool
    eligible_for_review: bool
    fully_reversible: bool
    rollback_status: RollbackStatus
    report: SafetyReport
    approvals: list[ApprovalSummary]
    audit_events: list[AuditEventSummary]
    created_at: str
    updated_at: str


class WorkflowPersistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request: str = Field(min_length=1, max_length=2000)
    confirm: bool
    use_llm: bool = False
    visibility: WorkflowVisibility = "shared"
    snapshot_session_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")

    @field_validator("request")
    @classmethod
    def request_must_contain_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("request must not be blank")
        return stripped


class ApprovalCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_identity: str = Field(min_length=1, max_length=128)
    confirm: bool

    @field_validator("target_identity")
    @classmethod
    def target_identity_must_be_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("target_identity must not be blank")
        return stripped


class ReviewDecisionRequest(BaseModel):
    """Target-independent approval or rejection of a reviewed package."""

    model_config = ConfigDict(extra="forbid")

    decision: ApprovalDecision
    confirm: bool
    artifact_checksum: str = Field(min_length=1, max_length=80)
    report_checksum: str = Field(min_length=1, max_length=80)
    evidence_fingerprint: str = Field(min_length=1, max_length=80)
    reason: str | None = Field(default=None, max_length=2000)

    @field_validator("reason")
    @classmethod
    def trim_reason(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @model_validator(mode="after")
    def rejection_requires_reason(self) -> "ReviewDecisionRequest":
        if self.decision == "rejected" and not self.reason:
            raise ValueError("A non-empty reason is required to reject a workflow.")
        if self.decision == "approved" and self.reason is not None:
            raise ValueError("An approval must not include a rejection reason.")
        return self


class ReviewDecisionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    workflow_id: str
    migration_id: str
    decision: ApprovalDecision
    artifact_checksum: str
    report_checksum: str
    evidence_fingerprint: str
    reviewer_identity: str
    reason: str | None
    workflow_state: Literal["approved_for_target_setup", "rejected"]
    created_at: str


class TargetExecutionPreflightResponse(BaseModel):
    """A preflight result only; it never means target SQL was applied."""

    model_config = ConfigDict(extra="forbid")

    workflow_id: str
    preflight_status: Literal["satisfied", "blocked"]
    rejection_code: str | None
    blocked_categories: list[str]
    target_execution_enabled: bool
    migration_applied: Literal[False] = False
    execution_performed: Literal[False] = False


class TargetExecutionResponse(BaseModel):
    """Sanitised result of a controlled migration execution."""

    model_config = ConfigDict(extra="forbid")

    workflow_id: str
    migration_id: str
    status: Literal["succeeded"]
    changed_operations: int
    ledger_id: int
    backup_id: str
    migration_applied: Literal[True] = True
    execution_performed: Literal[True] = True


class WorkflowPackageResponse(BaseModel):
    """Checksum-verified artifact package bound to a saved workflow."""

    model_config = ConfigDict(extra="forbid")

    workflow_id: str
    migration_id: str
    artifact_id: str
    artifact_checksum: str
    report_checksum: str
    artifact_verified: Literal[True]
    summary: str
    upgrade_sql: str
    downgrade_sql: str
    alembic_source: str
    reversibility: str
    operation_reversibility: list[dict[str, object]]
