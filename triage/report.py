"""The report the agent must submit, and the checks it has to pass.

The checks run in the harness, outside the model. A report the model is
confident about is still rejected if it cites evidence that does not exist,
proposes a fix on thin evidence, or proposes a rerun with nothing to load.
"""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from triage.tools import MAX_WINDOW_DAYS, TableWindow, count_rows

Outcome = Literal["no_incident", "fix_proposed", "escalate_no_write", "cannot_conclude"]
Cause = Literal["none", "table_muted", "upstream_unavailable", "short_load",
                "late_dimension", "duplicate_load", "undetermined"]

CAUSES_FOR = {
    "no_incident": {"none"},
    "fix_proposed": {"table_muted", "short_load", "late_dimension", "duplicate_load"},
    "escalate_no_write": {"upstream_unavailable"},
    "cannot_conclude": {"undetermined"},
}


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Claim(_Part):
    statement: str = Field(min_length=1, description="One thing you found.")
    evidence_ids: list[str] = Field(min_length=1, description="The evidence ids that show it, for example ['E2'].")


class Action(_Part):
    action: Literal["restore_to_scope", "rerun_load"]
    table_name: str
    date_from: date | None = Field(None, description="First file date to reload. Only for rerun_load.")
    date_to: date | None = Field(None, description="Last file date to reload. Only for rerun_load.")
    reason: str = Field(min_length=1)
    evidence_ids: list[str] = Field(min_length=1)


class Escalation(_Part):
    to: str = Field(min_length=1, description="Who needs to act, for example the supplier contact for the feed.")
    reason: str = Field(min_length=1)


class Report(_Part):
    outcome: Outcome
    cause: Cause
    summary: str = Field(min_length=1, description="Two or three plain sentences for the person who raised it.")
    claims: list[Claim] = Field(min_length=1)
    actions: list[Action] = Field(default_factory=list, description="Proposed changes, in the order to run them.")
    escalation: Escalation | None = None


def check_report(report: Report, evidence: dict[str, dict], conn) -> list[str]:
    """Return the reasons to reject this report. An empty list means accept."""
    problems: list[str] = []

    cited = [i for c in report.claims for i in c.evidence_ids] + [i for a in report.actions for i in a.evidence_ids]
    for evidence_id in sorted(set(cited)):
        if evidence_id not in evidence:
            problems.append(f"{evidence_id} is not an evidence id from this investigation.")
        elif not evidence[evidence_id]["ok"]:
            problems.append(f"{evidence_id} is a refused tool call and cannot be cited as evidence.")
    if problems:
        return problems

    if report.cause not in CAUSES_FOR[report.outcome]:
        allowed = ", ".join(sorted(CAUSES_FOR[report.outcome]))
        problems.append(f"Outcome {report.outcome} does not go with cause {report.cause}. Allowed: {allowed}.")

    claim_tools = {evidence[i]["tool"] for c in report.claims for i in c.evidence_ids}

    if report.outcome != "fix_proposed" and report.actions:
        problems.append(f"Outcome {report.outcome} must not propose any action.")
    if report.outcome != "escalate_no_write" and report.escalation is not None:
        problems.append(f"Outcome {report.outcome} must not carry an escalation.")

    if report.outcome == "escalate_no_write":
        if report.escalation is None:
            problems.append("An escalation needs to say who should act and why.")
        shows_missing = any(
            evidence[i]["tool"] == "check_arrivals" and evidence[i]["result"]["missing_dates"]
            for c in report.claims for i in c.evidence_ids
        )
        if not shows_missing:
            problems.append("Escalating for missing upstream data needs a check_arrivals result that shows missing files.")

    if report.outcome == "fix_proposed":
        if not report.actions:
            problems.append("A proposed fix needs at least one action.")
        if len(claim_tools) < 2:
            problems.append("A proposed fix needs evidence from at least two different tools.")
        problems.extend(_check_actions(report.actions, conn))

    return problems


def _check_actions(actions: list[Action], conn) -> list[str]:
    problems: list[str] = []
    scope = {r["table_name"]: r["in_nightly_scope"]
             for r in conn.execute("SELECT table_name, in_nightly_scope FROM ops.load_control")}
    restored: set[str] = set()

    for number, action in enumerate(actions, start=1):
        label = f"Action {number} ({action.action} on {action.table_name})"
        if action.table_name not in scope:
            problems.append(f"{label}: unknown table. Known tables: {', '.join(sorted(scope))}.")
            continue

        if action.action == "restore_to_scope":
            if action.date_from or action.date_to:
                problems.append(f"{label}: restore_to_scope takes no dates. Backfill with a separate rerun_load.")
            if scope[action.table_name]:
                problems.append(f"{label}: the table is already in the nightly load.")
            restored.add(action.table_name)
            continue

        if action.date_from is None or action.date_to is None:
            problems.append(f"{label}: rerun_load needs date_from and date_to.")
            continue
        if action.date_from > action.date_to:
            problems.append(f"{label}: date_from is after date_to.")
            continue
        if (action.date_to - action.date_from).days + 1 > MAX_WINDOW_DAYS:
            problems.append(f"{label}: the window is longer than {MAX_WINDOW_DAYS} days.")
            continue
        if not scope[action.table_name] and action.table_name not in restored:
            problems.append(f"{label}: the table is out of the nightly load. Propose restore_to_scope before the rerun.")
        counts = count_rows(conn, TableWindow(table_name=action.table_name,
                                              date_from=action.date_from, date_to=action.date_to))
        if all(day["source_rows"] == 0 for day in counts["days"]):
            problems.append(f"{label}: there are no source rows in that window, so a rerun has nothing to load. "
                            "If the files never arrived, this is an escalation, not a fix.")
    return problems
