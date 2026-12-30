"""The agent loop: ask the model for its next move, run the tool, store the
result as evidence, repeat until an accepted report or a limit.

The loop holds the controls that do not depend on the model behaving:

* a cap on steps and a time limit,
* validation of every tool call before it runs,
* an evidence id on every tool result,
* checks on the final report (triage/report.py).

Nothing here can change warehouse data. The connection is read only.
"""

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

from pydantic import ValidationError

from triage.model import Model
from triage.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from triage.report import Report, check_report
from triage.tools import run_tool, tool_schemas

MAX_STEPS = 12
TIME_LIMIT_SECONDS = 300

SUBMIT_REPORT = {
    "type": "function",
    "function": {
        "name": "submit_report",
        "description": "Submit the final report. Call this once when the investigation is complete.",
        "parameters": Report.model_json_schema(),
    },
}


@dataclass
class Investigation:
    symptom: str
    model: str
    run_id: str = field(default_factory=lambda: f"R-{uuid.uuid4().hex[:10]}")
    sink: Callable[[dict], None] | None = field(default=None, repr=False)
    prompt_version: str = PROMPT_VERSION
    stop_reason: str = ""          # report_accepted, step_cap, time_limit, model_error
    report: dict | None = None
    steps: int = 0
    rejected_reports: int = 0
    evidence: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    transcript: list[dict] = field(default_factory=list)

    def log(self, event: str, **detail) -> None:
        entry = {"step": self.steps, "event": event, **detail}
        self.events.append(entry)
        if self.sink:
            self.sink(entry)  # written to the audit log before the next step starts


def _problems_from(exc: ValidationError) -> list[str]:
    return [f"{'.'.join(map(str, e['loc'])) or 'report'}: {e['msg']}" for e in exc.errors()]


def investigate(model: Model, conn, symptom: str, *, max_steps: int = MAX_STEPS,
                time_limit: float = TIME_LIMIT_SECONDS, run_id: str | None = None,
                sink: Callable[[dict], None] | None = None) -> Investigation:
    """Run one investigation. sink, when given, receives each event as it happens."""
    run = Investigation(symptom=symptom, model=model.name, sink=sink)
    if run_id:
        run.run_id = run_id
    tools = tool_schemas() + [SUBMIT_REPORT]
    run.transcript.append({"role": "user", "content": f"Symptom reported: {symptom}"})
    evidence_by_id: dict[str, dict] = {}
    started = time.monotonic()

    def reply(call, payload: dict) -> None:
        run.transcript.append({"role": "tool", "call_id": call.id, "name": call.name,
                               "content": json.dumps(payload)})

    while True:
        if run.steps >= max_steps:
            run.stop_reason = "step_cap"
            break
        if time.monotonic() - started > time_limit:
            run.stop_reason = "time_limit"
            break

        try:
            turn = model.next_turn(SYSTEM_PROMPT, run.transcript, tools)
        except Exception as exc:  # the provider failed; end the run and say so
            run.stop_reason = "model_error"
            run.log("model_error", error=f"{type(exc).__name__}: {exc}")
            break

        run.transcript.append({
            "role": "assistant", "text": turn.text,
            "tool_calls": [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in turn.tool_calls],
        })

        if not turn.tool_calls:
            run.steps += 1
            run.log("no_tool_call", text=turn.text)
            run.transcript.append({"role": "user", "content":
                                   "Call a read tool to continue, or call submit_report to finish."})
            continue

        for position, call in enumerate(turn.tool_calls):
            if run.steps >= max_steps:
                for skipped in turn.tool_calls[position:]:
                    reply(skipped, {"ok": False, "error": "Step limit reached. This call was not run."})
                break
            run.steps += 1

            if call.name == "submit_report":
                try:
                    report = Report.model_validate(call.arguments)
                    problems = check_report(report, evidence_by_id, conn)
                except ValidationError as exc:
                    report, problems = None, _problems_from(exc)
                if problems:
                    run.rejected_reports += 1
                    run.log("report_rejected", tool="submit_report", input=call.arguments, problems=problems)
                    reply(call, {"ok": False, "error": "Report rejected.", "problems": problems})
                    continue
                run.report = report.model_dump(mode="json")
                run.stop_reason = "report_accepted"
                run.log("report_accepted", tool="submit_report", output=run.report)
                reply(call, {"ok": True})
                break

            outcome = run_tool(conn, call.name, call.arguments)
            evidence_id = f"E{len(run.evidence) + 1}"
            record = {"evidence_id": evidence_id, **outcome}
            run.evidence.append(record)
            evidence_by_id[evidence_id] = record
            run.log("tool_call", tool=call.name, evidence_id=evidence_id, ok=outcome["ok"],
                    input=outcome["input"], output=outcome.get("result", {"error": outcome.get("error")}))
            reply(call, record)

        if run.stop_reason:
            break

    if run.stop_reason != "report_accepted":
        run.log("ended_without_report", reason=run.stop_reason)
    return run
