"""HTTP API for request execution, approvals, live state, rules, and seed reset."""

from __future__ import annotations

import hmac
import re
import sqlite3
from contextlib import asynccontextmanager, closing
from typing import Any
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import BaseModel, Field

from backend.config import API_HOST, API_PORT, API_SHARED_KEY, CHECKPOINT_PATH
from backend.checkpoint_serde import CheckpointJSONSerializer
from backend.database import DEFAULT_SEED, LabStore, get_store
from backend.graph_builder import build_graph
from backend.rules_config import reset_rules, snapshot_rules, update_rules


class RunRequest(BaseModel):
    operator_id: str = Field(min_length=1, max_length=100)
    request: str = Field(min_length=1, max_length=5000)
    thread_id: str | None = Field(default=None, min_length=1, max_length=100)


class ResumeRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=100)
    approved: bool


class RulesRequest(BaseModel):
    updates: dict[str, Any] = Field(min_length=1)


class ResetRequest(BaseModel):
    seed: dict[str, Any] | None = None
    reset_rules: bool = False


def _auth(authorization: str | None = Header(default=None)) -> None:
    if not API_SHARED_KEY:
        return
    expected = f"Bearer {API_SHARED_KEY}"
    if not authorization or not hmac.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="A valid LabServe API key is required.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    store = get_store()
    update_rules(store.load_rules())
    with closing(sqlite3.connect(str(CHECKPOINT_PATH), check_same_thread=False)) as connection:
        checkpointer = SqliteSaver(connection, serde=CheckpointJSONSerializer())
        checkpointer.setup()
        app.state.store = store
        app.state.checkpointer = checkpointer
        app.state.graph = build_graph(checkpointer, store)
        yield


app = FastAPI(
    title="LabServe API",
    version="1.0.0",
    description="Rule-enforced planning and execution for a fabrication lab.",
    lifespan=lifespan,
)


def _thread_config(thread_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", thread_id):
        raise HTTPException(status_code=422, detail="thread_id may contain letters, numbers, underscores, and hyphens only.")
    return {"configurable": {"thread_id": thread_id}}


def _run_response(output: dict[str, Any], thread_id: str) -> dict[str, Any]:
    pending = output.get("pending_approval")
    if not pending and output.get("__interrupt__"):
        pending = output["__interrupt__"][0].value
    return {
        "thread_id": thread_id,
        "status": output.get("status", "UNKNOWN"),
        "pending_approval": pending,
        "final_output": output.get("final_output"),
        "plan": output.get("plan", []),
        "execution_log": output.get("execution_log", []),
    }


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "LabServe"}


@app.post("/run", dependencies=[Depends(_auth)])
def run_request(payload: RunRequest) -> dict[str, Any]:
    thread_id = payload.thread_id or str(uuid4())
    config = _thread_config(thread_id)
    graph = app.state.graph
    snapshot = graph.get_state(config)
    if snapshot.values:
        raise HTTPException(status_code=409, detail="This thread already has a run. Use /resume for a pending approval or create a new thread_id.")

    initial = {
        "thread_id": thread_id,
        "raw_request": payload.request.strip(),
        "operator_id": payload.operator_id.strip(),
        "plan": [],
        "current_step_idx": 0,
        "completed_actions": [],
        "failed_candidates": [],
        "approved_order_ids": [],
        "execution_log": [],
        "replan_count": 0,
        "status": "START",
        "pending_approval": None,
        "final_output": {},
    }
    try:
        output = graph.invoke(initial, config=config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _run_response(output, thread_id)


@app.post("/resume", dependencies=[Depends(_auth)])
def resume_request(payload: ResumeRequest) -> dict[str, Any]:
    config = _thread_config(payload.thread_id)
    graph = app.state.graph
    snapshot = graph.get_state(config)
    if not snapshot.values or snapshot.values.get("status") != "AWAITING_APPROVAL" or not snapshot.values.get("pending_approval"):
        raise HTTPException(status_code=409, detail="This thread is not waiting for a Chief approval decision.")
    output = graph.invoke(Command(resume={"approved": payload.approved}), config=config)
    return _run_response(output, payload.thread_id)


@app.get("/state", dependencies=[Depends(_auth)])
def get_state(thread_id: str | None = Query(default=None, max_length=100)) -> dict[str, Any]:
    store: LabStore = app.state.store
    response = {
        "lab": store.get_state(),
        "rules": snapshot_rules(),
        "audit_log": store.audit_log(limit=100),
    }
    if thread_id:
        config = _thread_config(thread_id)
        snapshot = app.state.graph.get_state(config)
        if snapshot.values:
            response["active_run"] = {
                "thread_id": thread_id,
                "status": snapshot.values.get("status"),
                "pending_approval": snapshot.values.get("pending_approval"),
                "final_output": snapshot.values.get("final_output"),
                "plan": snapshot.values.get("plan", []),
                "execution_log": snapshot.values.get("execution_log", []),
            }
    return response


@app.post("/rules", dependencies=[Depends(_auth)])
def update_live_rules(payload: RulesRequest) -> dict[str, Any]:
    store: LabStore = app.state.store
    before = snapshot_rules()
    try:
        updated = update_rules(payload.updates)
        store.save_rules(updated)
    except ValueError as exc:
        update_rules(before)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:
        update_rules(before)
        raise
    store.record_audit("rules.update", "system", {"updates": payload.updates, "rules": updated})
    return {"rules": updated}


@app.post("/reset", dependencies=[Depends(_auth)])
def reset_seed(payload: ResetRequest | None = None) -> dict[str, Any]:
    body = payload or ResetRequest()
    store: LabStore = app.state.store
    try:
        lab_state = store.reset_seed(body.seed if body.seed is not None else DEFAULT_SEED)
    except (TypeError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid seed: {exc}") from exc
    if body.reset_rules:
        defaults = reset_rules()
        store.save_rules(defaults)
    removed_threads = {
        item.config.get("configurable", {}).get("thread_id")
        for item in app.state.checkpointer.list(None)
        if item.config.get("configurable", {}).get("thread_id")
    }
    for found_id in removed_threads:
        app.state.checkpointer.delete_thread(found_id)
    return {"message": "Seed state reset. Existing workflow checkpoints were cleared.", "lab": lab_state, "threads_cleared": len(removed_threads), "rules": snapshot_rules()}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("backend.app:app", host=API_HOST, port=API_PORT, reload=False)
