"""Minimal single-screen operator and Chief console."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import requests
import streamlit as st
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[1]
load_dotenv(ROOT_DIR / ".env")
API_URL = os.getenv("LABSERVE_API_URL", "http://127.0.0.1:8000").rstrip("/")
API_KEY = os.getenv("LABSERVE_API_KEY", "")
HEADERS = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}

st.set_page_config(page_title="LabServe", page_icon="⌂", layout="wide", initial_sidebar_state="expanded")
st.markdown(
    """
    <style>
    .block-container {max-width: 1440px; padding-top: 1.5rem; padding-bottom: 2rem;}
    [data-testid="stSidebar"] {border-right: 1px solid rgba(128,128,128,.18);}
    .muted {color: #78808c; font-size: .9rem;}
    div[data-testid="stMetric"] {background: rgba(128,128,128,.07); padding: .8rem; border-radius: .7rem;}
    </style>
    """,
    unsafe_allow_html=True,
)


def api(method: str, path: str, **kwargs: Any) -> Any:
    """Send an HTTP request to the local LabServe API."""
    try:
        response = requests.request(method, f"{API_URL}{path}", headers=HEADERS, timeout=20, **kwargs)
        response.raise_for_status()
        return response.json()
    except requests.HTTPError as exc:
        detail = exc.response.json().get("detail", exc.response.text) if exc.response is not None else str(exc)
        st.error(f"The API rejected the request: {detail}")
    except requests.RequestException as exc:
        st.error(f"Cannot reach the LabServe API at {API_URL}. Start the backend first. ({exc})")
    return None


@st.cache_data(ttl=2, show_spinner=False)
def fetch_state(thread_id: str | None = None) -> dict[str, Any] | None:
    """Read live lab and workflow state."""
    suffix = f"?thread_id={thread_id}" if thread_id else ""
    try:
        response = requests.get(f"{API_URL}/state{suffix}", headers=HEADERS, timeout=10)
        response.raise_for_status()
        return response.json()
    except requests.RequestException:
        return None


state_payload = fetch_state(st.session_state.get("thread_id"))

st.title("LabServe")
st.caption("Plan, coordinate, and audit fabrication work with live rules.")

with st.sidebar:
    st.subheader("Live lab")
    if state_payload is None:
        st.warning("Start the backend to load lab state.")
    else:
        lab = state_payload["lab"]
        budgets = lab["budgets"]
        columns = st.columns(2)
        columns[0].metric("Parts", len(lab["parts"]))
        columns[1].metric("Bays", len(lab["bays"]))
        for budget in budgets:
            remaining = budget["total_inr"] - budget["spent_inr"]
            st.caption(f"{budget['department'].title()} budget")
            st.progress(remaining / budget["total_inr"] if budget["total_inr"] else 0.0, text=f"₹{remaining:,} remaining")
        with st.expander("Inventory", expanded=False):
            for part in lab["parts"]:
                st.write(f"**{part['name']}** · {part['stock']} in stock · ₹{part['unit_price_inr']:,}")
                if part["substitutes"]:
                    st.caption("Substitutes: " + ", ".join(part["substitutes"]))
        with st.expander("Bay schedule", expanded=False):
            for bay in lab["bays"]:
                st.write(f"**{bay['bay_id']}**")
                if bay["bookings"]:
                    for booking in bay["bookings"]:
                        st.caption(f"{booking['slot']} · {booking['operator_id']} · priority {booking['priority']}")
                else:
                    st.caption("No bookings")

    st.divider()
    st.subheader("Rule inspector")
    if state_payload:
        rules = state_payload["rules"]
        with st.form("rule_updates"):
            approval_threshold = st.number_input("Approval threshold (₹)", min_value=0, step=100, value=int(rules["APPROVAL_THRESHOLD_INR"]))
            max_bay_hours = st.number_input("Maximum bay hours", min_value=1, max_value=12, step=1, value=int(rules["MAX_BAY_HOURS"]))
            open_hour = st.number_input("Bay opening hour", min_value=0, max_value=22, step=1, value=int(rules["BAY_OPEN_HOUR_START"]))
            close_hour = st.number_input("Bay closing hour", min_value=1, max_value=23, step=1, value=int(rules["BAY_OPEN_HOUR_END"]))
            max_replans = st.number_input("Maximum recovery attempts", min_value=0, max_value=10, step=1, value=int(rules["MAX_REPLANS"]))
            allow_substitutes = st.checkbox("Allow compatible substitutes", value=bool(rules["ALLOW_SUBSTITUTES"]))
            clearance = rules["CLEARANCE_MATRIX"]
            basic_level = st.number_input("Basic clearance level", min_value=1, max_value=10, step=1, value=int(clearance["basic"]))
            supervised_level = st.number_input("Supervised clearance level", min_value=1, max_value=10, step=1, value=int(clearance["supervised"]))
            restricted_level = st.number_input("Restricted clearance level", min_value=1, max_value=10, step=1, value=int(clearance["restricted"]))
            update_submitted = st.form_submit_button("Apply live rules", use_container_width=True)
        if update_submitted:
            response = api("POST", "/rules", json={"updates": {
                "APPROVAL_THRESHOLD_INR": int(approval_threshold),
                "MAX_BAY_HOURS": int(max_bay_hours),
                "BAY_OPEN_HOUR_START": int(open_hour),
                "BAY_OPEN_HOUR_END": int(close_hour),
                "MAX_REPLANS": int(max_replans),
                "ALLOW_SUBSTITUTES": allow_substitutes,
                "CLEARANCE_MATRIX": {
                    "basic": int(basic_level),
                    "supervised": int(supervised_level),
                    "restricted": int(restricted_level),
                },
            }})
            if response:
                st.cache_data.clear()
                st.success("Rules updated and saved.")
                st.rerun()

    st.divider()
    st.subheader("Reset seed")
    seed_json = st.text_area("Optional custom seed JSON", height=110, placeholder='{"operators": [...], "parts": [...], "bays": [...], "budgets": [...]}')
    reset_rules_choice = st.checkbox("Also restore default rules", value=False)
    if st.button("Reset lab data", type="secondary", use_container_width=True):
        custom_seed = None
        if seed_json.strip():
            try:
                custom_seed = json.loads(seed_json)
            except json.JSONDecodeError as exc:
                st.error(f"Seed JSON is invalid: {exc}")
                custom_seed = "invalid"
        if custom_seed != "invalid":
            body: dict[str, Any] = {"reset_rules": reset_rules_choice}
            if custom_seed is not None:
                body["seed"] = custom_seed
            response = api("POST", "/reset", json=body)
            if response:
                st.session_state.pop("thread_id", None)
                st.session_state.pop("run_data", None)
                st.session_state.pop("operator_selection", None)
                st.cache_data.clear()
                st.success(response["message"])
                st.rerun()

if state_payload is None:
    st.info("Run `uvicorn backend.app:app --reload` in a terminal, then refresh this page.")
    st.stop()

lab = state_payload["lab"]
operators = lab["operators"]
left, right = st.columns([1.35, 1])
with left:
    st.subheader("Operator workspace")
    if not operators:
        st.error("The live seed has no operators. Reset the seed or provide a valid custom seed.")
        st.stop()
    operator_options = {f"{operator['operator_id']} · {operator['name']} · level {operator['clearance']}": operator["operator_id"] for operator in operators}
    operator_label = st.selectbox("Operator", list(operator_options), key="operator_selection")
    with st.form("request_form", clear_on_submit=False):
        request_text = st.text_area(
            "Work request",
            height=135,
            placeholder="Example: Borrow 2 acrylic sheets and book BAY-A from 14:00 to 16:00 for 2 hours.",
            help="Use catalog part names and, for a timed booking, a 24-hour slot such as 14:00-16:00.",
        )
        submitted = st.form_submit_button("Plan and execute", type="primary", use_container_width=True)
    if submitted:
        if not request_text.strip():
            st.warning("Enter a work request first.")
        else:
            with st.spinner("Checking rules, inventory, and schedules…"):
                response = api("POST", "/run", json={"operator_id": operator_options[operator_label], "request": request_text})
            if response:
                st.session_state["thread_id"] = response["thread_id"]
                st.session_state["run_data"] = response
                st.cache_data.clear()
                st.rerun()

    current_thread = st.session_state.get("thread_id")
    run_data = st.session_state.get("run_data")
    if current_thread:
        active = fetch_state(current_thread)
        current = active.get("active_run") if active else None
        if current:
            run_data = current
            st.session_state["run_data"] = current
    if run_data:
        status = run_data.get("status", "UNKNOWN")
        st.divider()
        st.subheader("Run status")
        st.caption(f"Thread `{run_data.get('thread_id', current_thread)}` · {status.replace('_', ' ').title()}")
        if status == "AWAITING_APPROVAL" and run_data.get("pending_approval"):
            approval = run_data["pending_approval"]
            st.warning(f"Chief sign-off required for {approval['quantity']} × {approval['part_name']} · ₹{approval['total_inr']:,}")
            st.caption("No budget is deducted until approval is recorded.")
            approve_col, reject_col = st.columns(2)
            if approve_col.button("Approve purchase", type="primary", use_container_width=True):
                response = api("POST", "/resume", json={"thread_id": current_thread, "approved": True})
                if response:
                    st.session_state["run_data"] = response
                    st.cache_data.clear()
                    st.rerun()
            if reject_col.button("Reject purchase", use_container_width=True):
                response = api("POST", "/resume", json={"thread_id": current_thread, "approved": False})
                if response:
                    st.session_state["run_data"] = response
                    st.cache_data.clear()
                    st.rerun()
        final = run_data.get("final_output") or {}
        if final.get("message"):
            if final.get("status") == "INFEASIBLE":
                if "already booked during" in final["message"]:
                    st.warning(final["message"])
                else:
                    st.error(final["message"])
            elif final.get("status") == "REJECTED":
                st.warning(final["message"])
            elif final.get("status") == "COMPLETED":
                st.success(final["message"])
                st.metric("Actual purchase spend", f"₹{final.get('total_cost_inr', 0):,}")
        logs = run_data.get("execution_log", [])
        with st.expander(f"Execution trace ({len(logs)} events)", expanded=True):
            for entry in logs:
                title = f"{entry.get('type', 'event').replace('_', ' ').title()} · {entry.get('status', '')}"
                with st.container(border=True):
                    st.markdown(f"**{title}**")
                    st.write(entry.get("message", ""))
                    if entry.get("result") and entry["result"].get("status") not in {"SUCCESS"}:
                        st.json(entry["result"])
        with st.expander("Selected plan", expanded=False):
            st.json(run_data.get("plan", []))

with right:
    st.subheader("Recent audit trail")
    audit = list(reversed(state_payload.get("audit_log", [])))
    if not audit:
        st.caption("Tool calls and policy changes will appear here.")
    for entry in audit[:30]:
        event = entry["event"]
        st.markdown(f"**{event.get('tool', 'event').replace('_', ' ').title()}** · {entry['created_at']}")
        status = event.get("status")
        if status:
            st.caption(f"{status} · thread {entry['thread_id']}")
        if event.get("reason"):
            st.caption(event["reason"])
        st.divider()
