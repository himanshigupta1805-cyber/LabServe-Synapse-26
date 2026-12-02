"""FastMCP server exposing LabServe's rulebook and deterministic lab tools."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from mcp.server.fastmcp import FastMCP

from backend.database import get_store
from backend.rules_config import format_rulebook, snapshot_rules, update_rules
from backend.time_utils import parse_slot

mcp = FastMCP("LabServe deterministic lab tools")


def _refresh_live_rules() -> None:
    """Reload saved policy so a separately running MCP process sees Directive Drops."""
    update_rules(get_store().load_rules())


def search_inventory(part_name: str, thread_id: str = "mcp") -> dict[str, Any]:
    """Return authoritative stock, price, and substitute details for one part."""
    part = get_store().get_part(part_name)
    if not part:
        result = {"status": "REFUSED", "reason": f"Unknown inventory item: {part_name}."}
    else:
        result = {"status": "SUCCESS", **part}
    get_store().record_audit("search_inventory", thread_id, result)
    return result


def check_clearance(operator_id: str, part_tier: str, thread_id: str = "mcp") -> dict[str, Any]:
    """Check operator clearance using the live clearance matrix."""
    _refresh_live_rules()
    operator = get_store().get_operator(operator_id)
    required = snapshot_rules()["CLEARANCE_MATRIX"].get(part_tier)
    if not operator:
        result = {"status": "REFUSED", "reason": f"Unknown operator: {operator_id}."}
    elif required is None:
        result = {"status": "REFUSED", "reason": f"Unknown clearance tier: {part_tier}."}
    elif operator["clearance"] < required:
        result = {"status": "REFUSED", "reason": f"{operator_id} has clearance {operator['clearance']}; {part_tier} parts require level {required}.", "required_level": required, "operator_level": operator["clearance"]}
    else:
        result = {"status": "SUCCESS", "operator_id": operator_id, "part_tier": part_tier, "required_level": required, "operator_level": operator["clearance"]}
    get_store().record_audit("check_clearance", thread_id, result)
    return result


def borrow_or_return_part(operator_id: str, part_name: str, qty: int, action: str, thread_id: str = "mcp", request_id: str | None = None) -> dict[str, Any]:
    """Borrow stock or return a quantity previously borrowed by this operator."""
    if request_id:
        previous = get_store().get_audit_event(request_id)
        if previous:
            return previous
    if action == "borrow":
        part = get_store().get_part(part_name)
        if not part:
            result = {"status": "REFUSED", "reason": f"Unknown inventory item: {part_name}."}
        else:
            clearance = check_clearance(operator_id, part["tier"], thread_id)
            if clearance["status"] != "SUCCESS":
                result = clearance
            else:
                result = get_store().mutate_part(part_name, qty, action, operator_id, request_id or str(uuid4()), thread_id)
    else:
        result = get_store().mutate_part(part_name, qty, action, operator_id, request_id or str(uuid4()), thread_id)
    if not request_id:
        get_store().record_audit("borrow_or_return_part", thread_id, result)
    return result


def book_bay(operator_id: str, bay_id: str, slot: str, hours: int, priority: int | None = None, thread_id: str = "mcp", booking_id: str | None = None) -> dict[str, Any]:
    """Book a bay after validating the operator, duration, opening times, and conflicts."""
    store = get_store()
    if booking_id:
        existing = store.get_booking(booking_id)
        if existing:
            return {"status": "SUCCESS", "booking_id": booking_id, "bay_id": existing["bay_id"], "slot": existing["slot"], "hours": existing["hours"], "priority": existing["priority"], "idempotent_replay": True}
    _refresh_live_rules()
    rules = snapshot_rules()
    operator = store.get_operator(operator_id)
    interval = parse_slot(slot)
    bays = store.get_state()["bays"]
    if not operator:
        result = {"status": "REFUSED", "reason": f"Unknown operator: {operator_id}."}
    elif not any(bay["bay_id"].casefold() == bay_id.casefold() for bay in bays):
        result = {"status": "REFUSED", "reason": f"Unknown bay: {bay_id}."}
    elif not isinstance(hours, int) or hours < 1 or hours > rules["MAX_BAY_HOURS"]:
        result = {"status": "REFUSED", "reason": f"A bay booking must be between 1 and {rules['MAX_BAY_HOURS']} hours."}
    elif not interval:
        result = {"status": "REFUSED", "reason": "Use a same-day slot in HH:MM-HH:MM format."}
    elif interval[1] - interval[0] != hours * 60:
        result = {"status": "REFUSED", "reason": "The slot duration must equal the requested number of hours."}
    elif interval[0] < rules["BAY_OPEN_HOUR_START"] * 60 or interval[1] > rules["BAY_OPEN_HOUR_END"] * 60:
        result = {"status": "REFUSED", "reason": f"Bays are open {rules['BAY_OPEN_HOUR_START']:02d}:00-{rules['BAY_OPEN_HOUR_END']:02d}:00."}
    else:
        result = store.record_booking(operator_id, bay_id, slot, interval[0], interval[1], hours, operator["priority"], booking_id or str(uuid4()), thread_id)
    if not booking_id:
        store.record_audit("book_bay", thread_id, result)
    return result


def check_budget(department: str, amount_inr: int, thread_id: str = "mcp") -> dict[str, Any]:
    """Check a proposed spend against the current department balance."""
    if amount_inr < 0:
        result = {"status": "REFUSED", "reason": "Spend amount cannot be negative."}
    else:
        budget = get_store().budget(department)
        if not budget:
            result = {"status": "REFUSED", "reason": f"No budget exists for department {department}."}
        else:
            remaining = budget["total_inr"] - budget["spent_inr"]
            if amount_inr > remaining:
                result = {"status": "REFUSED", "reason": f"₹{amount_inr:,} exceeds the remaining {department} budget of ₹{remaining:,}.", "remaining_inr": remaining}
            else:
                result = {"status": "SUCCESS", "department": department, "amount_inr": amount_inr, "remaining_inr": remaining}
    get_store().record_audit("check_budget", thread_id, result)
    return result


def place_order(department: str, part_name: str, qty: int, unit_price_inr: int, order_id: str, thread_id: str = "mcp") -> dict[str, Any]:
    """Place an order at the catalog price; approval is read from server-side persisted state."""
    store = get_store()
    _refresh_live_rules()
    existing = store.get_order(order_id)
    if existing:
        return {"status": "SUCCESS", "order_id": order_id, "part_name": existing["part_name"], "quantity": existing["quantity"], "total_inr": existing["total_inr"], "idempotent_replay": True}
    part = store.get_part(part_name)
    if not part:
        result = {"status": "REFUSED", "reason": f"Unknown inventory item: {part_name}."}
    elif not part["orderable"]:
        result = {"status": "REFUSED", "reason": f"{part_name} cannot be ordered from a supplier."}
    elif part["unit_price_inr"] != unit_price_inr:
        result = {"status": "REFUSED", "reason": "The quoted unit price does not match the catalog price."}
    else:
        result = store.place_order(department, part_name, qty, part["unit_price_inr"], order_id, thread_id)
    if result.get("status") == "REFUSED":
        store.record_audit("place_order", thread_id, result, event_id=f"{order_id}:refused:{uuid4()}")
    return result


@mcp.resource("foundry://rulebook")
def rulebook_resource() -> str:
    """Return the current, live operational rulebook."""
    _refresh_live_rules()
    return format_rulebook()


for tool in (search_inventory, check_clearance, borrow_or_return_part, book_bay, check_budget, place_order):
    mcp.tool()(tool)


if __name__ == "__main__":
    # MCP clients can launch this module over the standard input/output transport.
    update_rules(get_store().load_rules())
    mcp.run(transport="stdio")
