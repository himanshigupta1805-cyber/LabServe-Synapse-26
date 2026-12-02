"""LangGraph wiring and routing for one stateful LabServe workflow."""

from __future__ import annotations

from typing import Any, Literal

from langgraph.graph import END, START, StateGraph

from backend.database import LabStore, get_store
from backend.graph_nodes import approval_node, bay_arbiter_node, executor_node, finalizer_node, planner_node
from backend.graph_state import LabState


def _planner_route(state: LabState) -> Literal["executor", "finalizer"]:
    return "executor" if state.get("status") == "EXECUTING" else "finalizer"


def _executor_route(state: LabState) -> Literal["executor", "planner", "bay_arbiter", "approval", "finalizer"]:
    status = state.get("status")
    if status == "CONTINUE":
        return "executor" if int(state.get("current_step_idx", 0)) < len(state.get("plan", [])) else "finalizer"
    if status == "REPLAN":
        return "planner"
    if status == "ARBITRATING":
        return "bay_arbiter"
    if status == "AWAITING_APPROVAL":
        return "approval"
    return "finalizer"


def _arbiter_route(state: LabState) -> Literal["executor", "finalizer"]:
    return "executor" if state.get("status") == "CONTINUE" else "finalizer"


def _approval_route(state: LabState) -> Literal["executor", "finalizer"]:
    return "executor" if state.get("status") == "EXECUTING" else "finalizer"


def build_graph(checkpointer: Any, store: LabStore | None = None) -> Any:
    """Compile nodes and routes with a persistent checkpoint provider."""
    repository = store or get_store()
    graph = StateGraph(LabState)
    graph.add_node("planner", lambda state: planner_node(state, repository))
    graph.add_node("executor", lambda state: executor_node(state, repository))
    graph.add_node("bay_arbiter", lambda state: bay_arbiter_node(state, repository))
    graph.add_node("approval", lambda state: approval_node(state, repository))
    graph.add_node("finalizer", lambda state: finalizer_node(state, repository))
    graph.add_edge(START, "planner")
    graph.add_conditional_edges("planner", _planner_route, {"executor": "executor", "finalizer": "finalizer"})
    graph.add_conditional_edges(
        "executor",
        _executor_route,
        {"executor": "executor", "planner": "planner", "bay_arbiter": "bay_arbiter", "approval": "approval", "finalizer": "finalizer"},
    )
    graph.add_conditional_edges("bay_arbiter", _arbiter_route, {"executor": "executor", "finalizer": "finalizer"})
    graph.add_conditional_edges("approval", _approval_route, {"executor": "executor", "finalizer": "finalizer"})
    graph.add_edge("finalizer", END)
    return graph.compile(checkpointer=checkpointer)
