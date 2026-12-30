"""The whole path for one incident: investigate, file what the report asks
for, let a person decide, run what was approved, check the result.

This module is where the three connections meet, and each does one job:

    agent connection     read tools and verification      read only
    control service      proposals, decisions, audit      cannot touch the warehouse
    executor             approved changes                 cannot create an approval

The model only ever sees the read tools and submit_report.
"""

from dataclasses import dataclass, field
from typing import Callable

from triage.agent import Investigation, investigate
from triage.control import ControlService, Refused
from triage.executor import Executor
from triage.model import Model
from triage.prompts import PROMPT_VERSION
from triage.tools import connect_agent, run_tool

# decide(proposal) returns ("approve" | "reject" | "skip", person, reason)
Decide = Callable[[dict], tuple[str, str, str]]


@dataclass
class FlowResult:
    run: Investigation
    proposals: list[dict] = field(default_factory=list)
    refused_proposals: list[dict] = field(default_factory=list)
    escalation_id: str | None = None
    decisions: list[dict] = field(default_factory=list)


def expected_effect(conn, action: dict) -> str:
    if action["action"] == "restore_to_scope":
        return "The table rejoins the nightly load. No rows are loaded by this action."
    out = run_tool(conn, "count_rows", {"table_name": action["table_name"],
                                         "date_from": action["date_from"], "date_to": action["date_to"]})
    days = out["result"]["days"]
    source, target = sum(d["source_rows"] for d in days), sum(d["target_rows"] for d in days)
    return (f"Reload {source} source rows across {len(days)} file dates. "
            f"The target currently holds {target} rows for them.")


def verify(conn, action: dict) -> dict:
    """Repeat the checks that showed the fault, on the read only connection."""
    if action["action"] == "restore_to_scope":
        out_of_scope = run_tool(conn, "get_load_scope", {})["result"]["tables_out_of_nightly_scope"]
        return {"passed": action["table_name"] not in out_of_scope, "tables_out_of_nightly_scope": out_of_scope}
    window = {"date_from": action["date_from"], "date_to": action["date_to"]}
    counts = run_tool(conn, "count_rows", {"table_name": action["table_name"], **window})["result"]
    checks = {
        "dates_where_staging_is_short": counts["dates_where_staging_is_short"],
        "dates_where_target_is_short": counts["dates_where_target_is_short"],
        "dates_with_duplicates_in_target": counts["dates_with_duplicates_in_target"],
    }
    result = {"passed": not any(checks.values()), **checks}
    if action["table_name"] == "target.fact_sales":
        result["unknown_sales_in_window"] = run_tool(conn, "sample_unknown_keys", window)["result"]["unknown_sales_total"]
    return result


def run_flow(model: Model, symptom: str, decide: Decide | None = None, *, conn=None,
             control: ControlService | None = None, executor: Executor | None = None, **limits) -> FlowResult:
    conn = conn or connect_agent()
    control = control or ControlService()
    executor = executor or Executor(control)

    run = Investigation(symptom=symptom, model=model.name)
    control.start_investigation(run.run_id, symptom, model.name, PROMPT_VERSION)
    run = investigate(model, conn, symptom, run_id=run.run_id, sink=control.sink(run.run_id), **limits)
    result = FlowResult(run)
    if run.report is None:
        return result

    if run.report["escalation"]:
        result.escalation_id = control.file_escalation(
            run.run_id, run.report["escalation"]["to"], run.report["escalation"]["reason"])

    for sequence, action in enumerate(run.report["actions"], start=1):
        try:
            result.proposals.append(control.file_proposal(run.run_id, sequence, action, expected_effect(conn, action)))
        except Refused as refusal:
            result.refused_proposals.append({"action": action, "reason": str(refusal)})

    if decide is None:
        return result

    for proposal in result.proposals:
        choice, person, reason = decide(proposal)
        entry = {"proposal_id": proposal["proposal_id"], "choice": choice}
        if choice == "reject":
            entry["approval_id"] = control.reject(proposal["proposal_id"], person, reason)
        elif choice == "approve":
            entry["approval_id"] = control.approve(proposal["proposal_id"], person, reason)
            action = {"action": proposal["action"], "table_name": proposal["table_name"],
                      "date_from": proposal["date_from"].isoformat() if proposal["date_from"] else None,
                      "date_to": proposal["date_to"].isoformat() if proposal["date_to"] else None}
            entry["execution"] = executor.execute(entry["approval_id"], proposal["action"], proposal["table_name"],
                                                  proposal["date_from"], proposal["date_to"])
            if entry["execution"]["status"] == "executed":
                entry["verification"] = verify(conn, action)
                control.record_event(run.run_id, "verification", "agent", proposal_id=proposal["proposal_id"],
                                     approval_id=entry["approval_id"], input=action, output=entry["verification"])
        result.decisions.append(entry)
    return result
