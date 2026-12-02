"""Rule-aware, cost-minimizing plan construction for the LabServe graph."""

from __future__ import annotations

from collections import deque
from typing import Any

from backend.database import LabStore
from backend.intent import extract_intent
from backend.mcp_server import check_budget, check_clearance, rulebook_resource, search_inventory
from backend.rules_config import snapshot_rules
from backend.time_utils import candidate_slots, parse_slot


def _part_candidates(requested_name: str, store: LabStore, allow_substitutes: bool) -> list[str]:
    queue: deque[str] = deque([requested_name])
    seen: set[str] = set()
    candidates: list[str] = []
    while queue:
        name = queue.popleft()
        if name.casefold() in seen:
            continue
        seen.add(name.casefold())
        part = store.get_part(name)
        if not part:
            continue
        candidates.append(part["name"])
        if allow_substitutes:
            queue.extend(part["substitutes"])
    return candidates


def _plan_part(index: int, request: dict[str, Any], operator: dict[str, Any], failed: set[str], store: LabStore, thread_id: str) -> tuple[list[dict[str, Any]] | None, int, str | None]:
    rules = snapshot_rules()
    if request["action"] == "return":
        held = next((row["quantity"] for row in store.get_state()["borrowings"] if row["operator_id"] == operator["operator_id"] and row["part_name"].casefold() == request["name"].casefold()), 0)
        if held < request["quantity"]:
            return None, 0, f"{operator['operator_id']} has borrowed only {held} {request['name']}; {request['quantity']} were requested for return."
        return ([{
            "action": "borrow_or_return_part",
            "action_key": f"part:{index}:return",
            "idempotency_key": f"part:{index}:{request['name'].casefold().replace(' ', '-')}:return",
            "operator_id": operator["operator_id"],
            "part_name": request["name"],
            "quantity": request["quantity"],
            "operation": "return",
        }], 0, None)

    options: list[tuple[int, int, int, list[dict[str, Any]], str]] = []
    failures: list[str] = []
    for candidate_rank, name in enumerate(_part_candidates(request["name"], store, rules["ALLOW_SUBSTITUTES"])):
        if name.casefold() in failed:
            failures.append(f"{name} was already refused during an earlier attempt.")
            continue
        inventory_result = search_inventory(name, thread_id)
        if inventory_result["status"] != "SUCCESS":
            failures.append(inventory_result["reason"])
            continue
        clearance = check_clearance(operator["operator_id"], inventory_result["tier"], thread_id)
        if clearance["status"] != "SUCCESS":
            failures.append(clearance["reason"])
            continue

        quantity = request["quantity"]
        base = {
            "action_key": f"part:{index}",
            "operator_id": operator["operator_id"],
            "part_name": name,
            "quantity": quantity,
            "department": operator["department"],
        }
        if not request["purchase"] and inventory_result["borrowable"] and inventory_result["stock"] >= quantity:
            step = {"action": "borrow_or_return_part", **base, "operation": "borrow"}
            options.append((0, 0, candidate_rank, [step], name))
            continue
        if request.get("borrow_only"):
            failures.append(f"{name} does not have enough borrowable stock for {quantity} units.")
            continue
        if not inventory_result["orderable"]:
            failures.append(f"{name} has insufficient borrowable stock and cannot be ordered.")
            continue
        amount = quantity * inventory_result["unit_price_inr"]
        budget = check_budget(operator["department"], amount, thread_id)
        if budget["status"] != "SUCCESS":
            failures.append(budget["reason"])
            continue
        step = {
            "action": "place_order",
            **base,
            "unit_price_inr": inventory_result["unit_price_inr"],
            "total_inr": amount,
        }
        options.append((amount, 1, candidate_rank, [step], name))

    if not options:
        explanation = "; ".join(failures) if failures else "No compatible catalog part is available."
        return None, 0, f"Cannot fulfill {request['quantity']} {request['name']}: {explanation}"
    _, _, _, steps, chosen = min(options, key=lambda option: (option[0], option[1], option[2]))
    for step in steps:
        step["selected_as"] = chosen
        step["requested_as"] = request["name"]
        operation = step.get("operation", "order")
        step["idempotency_key"] = f"part:{index}:{chosen.casefold().replace(' ', '-')}:" + operation
    cost = sum(step.get("total_inr", 0) for step in steps)
    return steps, cost, None


def _bay_step(intent: dict[str, Any], operator: dict[str, Any], store: LabStore) -> tuple[dict[str, Any] | None, str | None]:
    if not intent["needs_bay"]:
        return None, None
    rules = snapshot_rules()
    hours = int(intent["hours"])
    if hours < 1 or hours > rules["MAX_BAY_HOURS"]:
        return None, f"The request needs {hours} bay hours; the current maximum is {rules['MAX_BAY_HOURS']} hours."

    state = store.get_state()
    bays = state["bays"]
    if intent.get("bay_id") and not any(bay["bay_id"].casefold() == intent["bay_id"].casefold() for bay in bays):
        return None, f"Unknown fabrication bay: {intent['bay_id']}."
    ordered_bays = sorted(bays, key=lambda bay: (-bay["priority"], bay["bay_id"].casefold()))
    requested_bay = next((bay for bay in bays if bay["bay_id"].casefold() == (intent.get("bay_id") or "").casefold()), None)
    target_bays = [requested_bay] if requested_bay else ordered_bays

    if intent.get("slot"):
        interval = parse_slot(intent["slot"])
        if not interval:
            return None, "Use a same-day time range such as 14:00-16:00 for the bay booking."
        start, end = interval
        if end - start != hours * 60:
            return None, f"The requested slot lasts {(end - start) / 60:g} hours, but the request asks for {hours} hours."
        if start < rules["BAY_OPEN_HOUR_START"] * 60 or end > rules["BAY_OPEN_HOUR_END"] * 60:
            return None, f"The requested slot falls outside bay hours {rules['BAY_OPEN_HOUR_START']:02d}:00-{rules['BAY_OPEN_HOUR_END']:02d}:00."
        if requested_bay:
            conflicts = store.check_booking(requested_bay["bay_id"], intent["slot"], start, end)
            if conflicts:
                return None, f"{requested_bay['bay_id']} is already booked during {intent['slot']}, so it cannot be booked for that time. Please choose a different time or bay."
        if not requested_bay:
            available = [bay for bay in ordered_bays if not store.check_booking(bay["bay_id"], intent["slot"], start, end)]
            if available:
                target_bays = available
            else:
                target_bays = ordered_bays[:1]
        chosen_bay = target_bays[0]
        return ({
            "action": "book_bay",
            "action_key": "bay:booking",
            "operator_id": operator["operator_id"],
            "bay_id": chosen_bay["bay_id"],
            "slot": intent["slot"],
            "hours": hours,
            "priority": operator["priority"],
        }, None)

    slots = candidate_slots(hours, rules["BAY_OPEN_HOUR_START"], rules["BAY_OPEN_HOUR_END"])
    for bay in target_bays:
        for slot in slots:
            interval = parse_slot(slot)
            if interval and not store.check_booking(bay["bay_id"], slot, interval[0], interval[1]):
                return ({
                    "action": "book_bay",
                    "action_key": "bay:booking",
                    "operator_id": operator["operator_id"],
                    "bay_id": bay["bay_id"],
                    "slot": slot,
                    "hours": hours,
                    "priority": operator["priority"],
                }, None)
    # Keep the requested bay and first opening so the arbiter can report alternatives.
    if requested_bay and slots:
        return ({
            "action": "book_bay",
            "action_key": "bay:booking",
            "operator_id": operator["operator_id"],
            "bay_id": requested_bay["bay_id"],
            "slot": slots[0],
            "hours": hours,
            "priority": operator["priority"],
        }, None)
    return None, f"No bay has a free {hours}-hour opening during the current lab hours."


def create_plan(state: dict[str, Any], store: LabStore) -> dict[str, Any]:
    """Parse the request once and choose the cheapest currently valid action path."""
    thread_id = state["thread_id"]
    operator_id = state["operator_id"]
    log: list[dict[str, Any]] = []
    rulebook = rulebook_resource()
    rules = snapshot_rules()
    replan_count = int(state.get("replan_count", 0))
    if replan_count > rules["MAX_REPLANS"]:
        message = f"The request was refused after {rules['MAX_REPLANS']} recovery attempts. No further valid plan could be found."
        return {"status": "INFEASIBLE", "final_output": {"status": "INFEASIBLE", "message": message}, "execution_log": [{"type": "planner", "status": "INFEASIBLE", "message": message}]}

    operator = store.get_operator(operator_id)
    if not operator:
        message = f"Unknown operator ID: {operator_id}. The operator must exist in the live seed data."
        return {"status": "INFEASIBLE", "final_output": {"status": "INFEASIBLE", "message": message}, "execution_log": [{"type": "planner", "status": "INFEASIBLE", "message": message}]}

    if state.get("intent"):
        intent = state["intent"]
        parser_source = intent.get("parser_source", "saved request interpretation")
    else:
        parsed, parser_source = extract_intent(state["raw_request"], store.inventory(), store.get_state()["bays"])
        intent = parsed.model_dump()
        intent["parser_source"] = parser_source

    log.append({"type": "planner", "status": "READ_RULEBOOK", "message": "Read the live foundry://rulebook before selecting actions.", "rulebook": rulebook})
    if not intent["parts"] and not intent["needs_bay"]:
        message = "I could not identify a catalog part or bay booking in the request. Name an inventory item, a bay task, or both."
        return {"intent": intent, "status": "INFEASIBLE", "final_output": {"status": "INFEASIBLE", "message": message}, "execution_log": log + [{"type": "planner", "status": "INFEASIBLE", "message": message}]}

    plan: list[dict[str, Any]] = []
    total_cost = 0
    failed = {name.casefold() for name in state.get("failed_candidates", [])}
    previous_steps = {step.get("action_key"): step for step in state.get("plan", [])}
    completed = set(state.get("completed_actions", []))
    for index, part_request in enumerate(intent["parts"]):
        action_key = f"part:{index}" if part_request["action"] == "acquire" else f"part:{index}:return"
        if action_key in completed and action_key in previous_steps:
            steps = [previous_steps[action_key]]
            cost = int(steps[0].get("total_inr", 0))
            error = None
        else:
            steps, cost, error = _plan_part(index, part_request, operator, failed, store, thread_id)
        if error:
            message = f"No compliant plan is available. {error}"
            log.append({"type": "planner", "status": "INFEASIBLE", "message": message, "rulebook_read": True})
            return {"intent": intent, "plan": plan, "status": "INFEASIBLE", "final_output": {"status": "INFEASIBLE", "message": message}, "execution_log": log}
        plan.extend(steps or [])
        total_cost += cost

    bay, bay_error = _bay_step(intent, operator, store)
    if bay_error:
        message = f"No compliant plan is available. {bay_error}"
        return {"intent": intent, "plan": plan, "status": "INFEASIBLE", "final_output": {"status": "INFEASIBLE", "message": message}, "execution_log": log + [{"type": "planner", "status": "INFEASIBLE", "message": message}]}
    if bay:
        plan.append(bay)

    next_step = next((index for index, step in enumerate(plan) if step["action_key"] not in completed), len(plan))
    if next_step == len(plan):
        message = f"Plan is already complete. Estimated order spend: ₹{total_cost:,}."
        status = "COMPLETED"
    else:
        message = f"Selected the lowest-cost valid plan with {len(plan)} steps and estimated order spend ₹{total_cost:,}."
        status = "EXECUTING"
    log.append({"type": "planner", "status": "PLAN_READY", "message": message, "parser": parser_source, "step_count": len(plan), "estimated_cost_inr": total_cost, "selected_parts": [step.get("part_name") for step in plan if step.get("part_name")]})
    return {
        "intent": intent,
        "plan": plan,
        "current_step_idx": next_step,
        "status": status,
        "final_output": {"status": status, "message": message, "estimated_cost_inr": total_cost},
        "execution_log": log,
    }
