"""Claims workflow (first notice of loss -> coverage -> fraud -> damage -> routing).

The third instance of the platform's pattern: intake -> normalize -> validate ->
apply rules -> decide. Principles:

* **AI recommends, a human decides.** The workflow can *fast-track* a small, clean,
  covered claim, but it **never denies** one: a recommended denial is routed to a
  human reviewer with the reasons.
* A flagged claim is never fast-tracked; a settlement never exceeds policy coverage.
* Only intake may use an LLM (pseudonymized when remote); everything after that is
  deterministic and fully explained in the audit trail.
"""

from live_underwriter.claims.graph import build_claims_graph, compile_claims_graph

__all__ = ["build_claims_graph", "compile_claims_graph"]
