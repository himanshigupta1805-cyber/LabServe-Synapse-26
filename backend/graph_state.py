"""Shared, checkpointable state carried by every graph node."""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


class LabState(TypedDict, total=False):
    thread_id: str
    raw_request: str
    operator_id: str
    intent: dict[str, Any]
    plan: list[dict[str, Any]]
    current_step_idx: int
    completed_actions: Annotated[list[str], operator.add]
    failed_candidates: Annotated[list[str], operator.add]
    approved_order_ids: Annotated[list[str], operator.add]
    execution_log: Annotated[list[dict[str, Any]], operator.add]
    replan_count: int
    failure_context: dict[str, Any]
    pending_approval: dict[str, Any] | None
    status: str
    final_output: dict[str, Any]
