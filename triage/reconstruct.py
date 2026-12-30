"""Print the decision timeline of one run from the audit log alone.

    python -m triage.reconstruct R-1a2b3c4d5e

This is audit reconstruction. It shows what happened and in what order. It
does not run the model again, and it reads nothing from the warehouse: the
connection it uses has no access to warehouse data.
"""

import argparse

from triage.control import ControlService


def describe(event: dict) -> str:
    name, given, out = event["event"], event["input"] or {}, event["output"] or {}
    if name == "investigation_started":
        return f"Symptom: {given['symptom']}  (model {given['model']}, prompt {given['prompt_version']})"
    if name == "tool_call":
        state = "" if out.get("ok", True) else "  REFUSED: " + str(out.get("error"))
        return f"{event['evidence_id']} = {event['tool']}({', '.join(f'{k}={v}' for k, v in given.items())}){state}"
    if name == "report_rejected":
        return "Report rejected: " + " | ".join(out.get("problems", []))
    if name == "report_accepted":
        return f"Report accepted: {out['outcome']}, cause {out['cause']}. {out['summary']}"
    if name == "proposal_filed":
        window = f" {given['date_from']} to {given['date_to']}" if given.get("date_from") else ""
        return f"Proposal {event['proposal_id']}: {given['action']} on {given['table_name']}{window}. {given['reason']}"
    if name == "proposal_refused":
        return f"Proposal refused: {out['reason']}"
    if name == "escalation_raised":
        return f"Escalation to {given['to']}: {given['reason']}"
    if name in ("approved_by_person", "rejected_by_person"):
        verb = "Approved" if name.startswith("approved") else "Rejected"
        return f"{verb} by {given['decided_by']} ({event['approval_id']}): {given['reason']}"
    if name == "execution_succeeded":
        return (f"Executed {given['action']} on {given['table_name']} under {given['approval_id']}: "
                f"rows before {out['rows_before']}, after {out['rows_after']}")
    if name == "execution_refused":
        return f"Execution refused for {given['approval_id']}: {out['reason']}"
    if name == "execution_failed":
        return f"Execution failed and rolled back for {given['approval_id']}: {out['error']}"
    if name == "verification":
        return f"Verification {'passed' if out['passed'] else 'FAILED'}: {out}"
    return f"{name}: {out or given}"


def reconstruct(control: ControlService, run_id: str) -> list[str]:
    return [f"{e['at']:%H:%M:%S}  {e['actor']:<8} {describe(e)}" for e in control.timeline(run_id)]


def main() -> None:
    parser = argparse.ArgumentParser(description="Reconstruct one run from the audit log.")
    parser.add_argument("run_id")
    args = parser.parse_args()
    control = ControlService()
    lines = reconstruct(control, args.run_id)
    print("\n".join(lines) if lines else f"No events recorded for {args.run_id}.")


if __name__ == "__main__":
    main()
