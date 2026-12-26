"""Shared plan/operation literal kinds. Keeps planning and interpretation import-safe."""

from typing import Literal

OperationKind = Literal[
    "add_column",
    "add_index",
    "rename_column",
    "rename_table",
    "add_constraint",
    "destructive",
]
ConstraintRequestKind = Literal["unique", "not_null", "check"]
PlanStatus = Literal["proposed", "needs_clarification", "rejected"]
ClarificationTopic = Literal["table", "column", "data_type", "behavior", "constraint", "index"]
ValidationCode = Literal[
    "unknown_table",
    "unknown_column",
    "column_exists",
    "table_exists",
    "index_exists",
    "constraint_exists",
    "invalid_identifier",
    "unsupported_operation",
    "malformed_request",
]
InterpretationPath = Literal["deterministic", "llm_assisted", "deterministic_fallback"]
ProviderStatus = Literal[
    "not_used",
    "not_configured",
    "disabled",
    "ok",
    "error",
    "timeout",
    "rate_limited",
    "malformed",
]
