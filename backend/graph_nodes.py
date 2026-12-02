"""Planner, executor, bay arbitration, approval, and finalizer graph nodes."""

from __future__ import annotations

from typing import Any

from langgraph.types import interrupt

from backend.database import LabStore
from backend.mcp_server import book_bay, borrow_or_return_part, check_budget, place_order
from backend.planning import create_plan
from backend.rules_config import snapshot_rules
from backend.time_utils import candidate_slots, parse_slot


def planner_node(state: dict[str, Any], store: LabStore) -> dict[str, Any]:
    """Create a fresh lowest-cost plan against current seed data and live rules."""
    return create_plan(state, store)


def _current_step(state: dict[str, Any]) -> dict[str, Any] | None:
    index = int(state.get("current_step_idx", 0))
    plan = state.get("plan", [])
    return plan[index] if 0 <= index < len(plan) else None


def executor_node(state: dict[str, Any], store: LabStore) -> dict[str, Any]:
    """Run one validated action and route refusals without skipping the audit trail."""
    step = _current_step(state)
    if not step:
        return {"status": "COMPLETED", "pending_approval": None}

    thread_id = state["thread_id"]
    action_key = step["action_key"]
    index = int(state.get("current_step_idx", 0))
    result: dict[str, Any]
    if step["action"] == "borrow_or_return_part":
        result = borrow_or_return_part(
            step["operator_id"], step["part_name"], step["quantity"], step["operation"],
            thread_id, request_id=f"{thread_id}:{step.get('idempotency_key', action_key)}",
        )
    elif step["action"] == "book_bay":
        result = book_bay(
            step["operator_id"], step["bay_id"], step["slot"], step["hours"], step["priority"],
            thread_id, booking_id=f"{thread_id}:{action_key}",
        )
    elif step["action"] == "place_order":
        amount = int(step["total_inr"])
        order_id = f"{thread_id}:{step.get('idempotency_key', action_key)}"
        existing_order = store.get_order(order_id)
        if existing_order:
            result = {"status": "SUCCESS", "order_id": order_id, "part_name": existing_order["part_name"], "quantity": existing_order["quantity"], "total_inr": existing_order["total_inr"], "idempotent_replay": True}
        else:
            budget = check_budget(step["department"], amount, thread_id)
            if budget["status"] != "SUCCESS":
                result = budget
            else:
                approved_ids = set(state.get("approved_order_ids", []))
                threshold = snapshot_rules()["APPROVAL_THRESHOLD_INR"]
                if amount > threshold and order_id not in approved_ids:
                    payload = {
                        "order_id": order_id,
                        "part_name": step["part_name"],
                        "quantity": step["quantity"],
                        "unit_price_inr": step["unit_price_inr"],
                        "total_inr": amount,
                        "department": step["department"],
                        "threshold_inr": threshold,
                        "operator_id": step["operator_id"],
                    }
                    return {
                        "status": "AWAITING_APPROVAL",
                        "pending_approval": payload,
                        "execution_log": [{"type": "approval", "status": "AWAITING_APPROVAL", "message": f"₹{amount:,} requires Chief sign-off. No budget has been deducted.", **payload}],
                    }
                result = place_order(
                    step["department"], step["part_name"], step["quantity"],
                    step["unit_price_inr"], order_id, thread_id,
                )
    else:
        result = {"status": "REFUSED", "reason": f"Unknown plan action: {step['action']}."}

    log_entry = {
        "type": "tool",
        "tool": step["action"],
        "status": result.get("status", "REFUSED"),
        "action_key": action_key,
        "step": index + 1,
        "total_steps": len(state.get("plan", [])),
        "message": result.get("reason") or f"{step['action']} completed.",
        "input": {key: value for key, value in step.items() if key not in {"action_key"}},
        "result": result,
    }
    if result.get("status") == "SUCCESS":
        return {
            "status": "CONTINUE",
            "current_step_idx": index + 1,
            "completed_actions": [action_key],
            "pending_approval": None,
            "execution_log": [log_entry],
        }
    if result.get("status") == "CONTENTION":
        return {"status": "ARBITRATING", "failure_context": result, "execution_log": [log_entry]}
    if result.get("status") == "APPROVAL_REQUIRED":
        payload = {**step, "order_id": f"{thread_id}:{step.get('idempotency_key', action_key)}", "threshold_inr": result.get("threshold_inr")}
        return {"status": "AWAITING_APPROVAL", "pending_approval": payload, "execution_log": [log_entry]}

    failed_candidate = [step["part_name"]] if step.get("part_name") else []
    message = result.get("reason", "The tool refused the action.")
    return {
        "status": "REPLAN",
        "pending_approval": None,
        "replan_count": int(state.get("replan_count", 0)) + 1,
        "failed_candidates": failed_candidate,
        "failure_context": {"action_key": action_key, "reason": message, "tool_result": result},
        "execution_log": [log_entry],
    }


def bay_arbiter_node(state: dict[str, Any], store: LabStore) -> dict[str, Any]:
    """Resolve bay contention by priority, another bay, or an open time slot."""
    step = _current_step(state)
    if not step or step["action"] != "book_bay":
        return {"status": "INFEASIBLE", "final_output": {"status": "INFEASIBLE", "message": "The bay arbiter received no active booking step."}}

    rules = snapshot_rules()
    operator = store.get_operator(step["operator_id"])
    if not operator:
        return {"status": "INFEASIBLE", "final_output": {"status": "INFEASIBLE", "message": "The booking operator no longer exists in the live seed."}}
    thread_id = state["thread_id"]
    interval = parse_slot(step["slot"])
    if not interval:
        return {"status": "INFEASIBLE", "final_output": {"status": "INFEASIBLE", "message": "The requested bay time is invalid."}}

    conflict = state.get("failure_context", {})
    conflicts = conflict.get("conflicts", [])
    logs: list[dict[str, Any]] = [{
        "type": "bay_arbiter",
        "status": "ARBITRATING",
        "message": f"Resolving contention for {step['bay_id']} at {step['slot']} using operator priority {operator['priority']}.",
        "conflicts": conflicts,
    }]
    booking_id = f"{thread_id}:{step['action_key']}"

    # Higher-priority requests may move a lower-priority booking to an open slot.
    for booking in sorted(conflicts, key=lambda value: (value["priority"], value["start_minute"])):
        if operator["priority"] <= booking["priority"]:
            continue
        for alternative in candidate_slots(booking["hours"], rules["BAY_OPEN_HOUR_START"], rules["BAY_OPEN_HOUR_END"]):
            alternative_interval = parse_slot(alternative)
            if not alternative_interval or alternative == booking["slot"]:
                continue
            if alternative_interval[0] < interval[1] and alternative_interval[1] > interval[0]:
                continue
            if store.check_booking(booking["bay_id"], alternative, alternative_interval[0], alternative_interval[1], exclude_booking_id=booking["booking_id"]):
                continue
            moved = store.relocate_booking(booking["booking_id"], alternative, alternative_interval[0], alternative_interval[1])
            if moved["status"] == "SUCCESS":
                store.record_audit("bay_arbiter.relocate", thread_id, {"moved_booking": moved}, event_id=f"relocate:{booking['booking_id']}:{alternative}:{booking_id}")
                retry = book_bay(step["operator_id"], step["bay_id"], step["slot"], step["hours"], operator["priority"], thread_id, booking_id)
                if retry["status"] == "SUCCESS":
                    logs.append({"type": "bay_arbiter", "status": "SUCCESS", "message": f"Moved the lower-priority booking to {alternative}; the requested slot is now available.", "result": retry})
                    return _arbiter_success(state, step, retry, logs)
                break

    bay_state = store.get_state()["bays"]
    other_bays = sorted((bay for bay in bay_state if bay["bay_id"].casefold() != step["bay_id"].casefold()), key=lambda bay: (-bay["priority"], bay["bay_id"].casefold()))
    slot_candidates = candidate_slots(step["hours"], rules["BAY_OPEN_HOUR_START"], rules["BAY_OPEN_HOUR_END"])
    candidates: list[tuple[str, str]] = []
    candidates.extend((bay["bay_id"], step["slot"]) for bay in other_bays)
    candidates.extend((step["bay_id"], slot) for slot in slot_candidates if slot != step["slot"])
    candidates.extend((bay["bay_id"], slot) for bay in other_bays for slot in slot_candidates if slot != step["slot"])

    visited: set[tuple[str, str]] = set()
    for bay_id, slot in candidates:
        if (bay_id.casefold(), slot) in visited:
            continue
        visited.add((bay_id.casefold(), slot))
        result = book_bay(step["operator_id"], bay_id, slot, step["hours"], operator["priority"], thread_id, booking_id)
        if result["status"] == "SUCCESS":
            logs.append({"type": "bay_arbiter", "status": "SUCCESS", "message": f"Reserved {bay_id} at substitute slot {slot}.", "result": result})
            return _arbiter_success(state, {**step, "bay_id": bay_id, "slot": slot}, result, logs)

    message = "No valid bay or open time slot can resolve the conflict within current rules. Existing bookings were kept in place."
    logs.append({"type": "bay_arbiter", "status": "INFEASIBLE", "message": message})
    return {"status": "INFEASIBLE", "pending_approval": None, "final_output": {"status": "INFEASIBLE", "message": message}, "execution_log": logs}


def _arbiter_success(state: dict[str, Any], step: dict[str, Any], result: dict[str, Any], logs: list[dict[str, Any]]) -> dict[str, Any]:
    index = int(state.get("current_step_idx", 0))
    plan = list(state.get("plan", []))
    plan[index] = {**plan[index], "bay_id": result["bay_id"], "slot": result["slot"]}
    return {
        "plan": plan,
        "status": "CONTINUE",
        "current_step_idx": index + 1,
        "completed_actions": [step["action_key"]],
        "pending_approval": None,
        "execution_log": logs,
    }


def approval_node(state: dict[str, Any], store: LabStore) -> dict[str, Any]:
    """Pause in a checkpoint until an explicit workspace approval decision arrives."""
    payload = state.get("pending_approval")
    if not payload:
        return {"status": "INFEASIBLE", "final_output": {"status": "INFEASIBLE", "message": "There is no pending purchase to approve."}}
    decision = interrupt(payload)
    approved = bool(decision.get("approved")) if isinstance(decision, dict) else bool(decision)
    order_id = payload["order_id"]
    store.record_approval(order_id, approved, "chief-console", state["thread_id"])
    if approved:
        return {
            "approved_order_ids": [order_id],
            "pending_approval": None,
            "status": "EXECUTING",
            "execution_log": [{"type": "approval", "status": "APPROVED", "message": "Chief approved the purchase. The order can now be placed.", "order_id": order_id}],
        }
    message = "Chief rejected the purchase. No budget was deducted and the run was stopped."
    return {
        "pending_approval": None,
        "status": "REJECTED",
        "final_output": {"status": "REJECTED", "message": message, "total_cost_inr": 0},
        "execution_log": [{"type": "approval", "status": "REJECTED", "message": message, "order_id": order_id}],
    }


def finalizer_node(state: dict[str, Any], store: LabStore) -> dict[str, Any]:
    """Summarize the finished run, actual spend, and current lab state."""
    status = state.get("status", "COMPLETED")
    existing = state.get("final_output", {})
    if status not in {"INFEASIBLE", "REJECTED"}:
        status = "COMPLETED"
        total_cost = sum(
            int(entry.get("result", {}).get("total_inr", 0))
            for entry in state.get("execution_log", [])
            if entry.get("status") == "SUCCESS" and entry.get("tool") == "place_order"
        )
        final = {
            "status": status,
            "message": f"All {len(state.get('plan', []))} planned actions completed successfully.",
            "total_cost_inr": total_cost,
        }
    else:
        final = {**existing, "status": status}
    final["lab_state"] = store.get_state()
    return {
        "status": status,
        "pending_approval": None,
        "final_output": final,
        "execution_log": [{"type": "finalizer", "status": status, "message": final.get("message", "Run finished.")}],
    }

