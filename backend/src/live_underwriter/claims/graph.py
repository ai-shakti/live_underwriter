"""LangGraph state machine for the claims workflow."""

from __future__ import annotations

from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph

from live_underwriter.claims.agents import (
    claim_decision_node,
    claims_fraud_check_node,
    coverage_verify_node,
    damage_estimate_node,
    fnol_intake_node,
)
from live_underwriter.claims.state import ClaimsState


def build_claims_graph() -> StateGraph[ClaimsState]:
    graph = StateGraph(ClaimsState)
    graph.add_node("fnol_intake", fnol_intake_node)
    graph.add_node("coverage_verify", coverage_verify_node)
    graph.add_node("fraud_check", claims_fraud_check_node)
    graph.add_node("damage_estimate", damage_estimate_node)
    graph.add_node("claim_decision", claim_decision_node)

    graph.set_entry_point("fnol_intake")
    graph.add_edge("fnol_intake", "coverage_verify")
    # Policy gate: without a policy there is nothing to adjudicate (same as underwriting).
    graph.add_conditional_edges(
        "coverage_verify", _policy_gate, {"continue": "fraud_check", "stop": END}
    )
    graph.add_edge("fraud_check", "damage_estimate")
    graph.add_edge("damage_estimate", "claim_decision")
    graph.add_edge("claim_decision", END)
    return graph


def _policy_gate(state: ClaimsState) -> str:
    return "continue" if state.policy is not None else "stop"


def compile_claims_graph() -> CompiledStateGraph[ClaimsState]:
    return build_claims_graph().compile()
