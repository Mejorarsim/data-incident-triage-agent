"""Seed one case and take it through the whole flow.

    python -m triage.run muted_table_a                  # investigate and file proposals
    python -m triage.run muted_table_a --decide         # then ask you to approve or reject each one
    python -m triage.run muted_table_a --model openai   # needs OPENAI_API_KEY and TRIAGE_MODEL
"""

import argparse
import json

from triage.cases import CASES
from triage.flow import run_flow
from triage.seed import seed


def build_model(kind: str):
    if kind == "playbook":
        from triage.playbook import PlaybookModel
        return PlaybookModel()
    from triage.model import OpenAIResponsesModel
    return OpenAIResponsesModel()


def ask_person(proposal: dict) -> tuple[str, str, str]:
    window = f"\n  Window:   {proposal['date_from']} to {proposal['date_to']}" if proposal["date_from"] else ""
    print(f"\nProposal {proposal['sequence']}  ({proposal['proposal_id']})"
          f"\n  Action:   {proposal['action']} on {proposal['table_name']}{window}"
          f"\n  Reason:   {proposal['reason']}"
          f"\n  Evidence: {', '.join(proposal['evidence_ids'])}"
          f"\n  Effect:   {proposal['expected_effect']}"
          f"\n  Risk:     {proposal['risk']}"
          f"\n  Undo:     {proposal['undo']}")
    choice = ""
    while choice not in ("approve", "reject", "skip"):
        choice = input("  approve, reject or skip? ").strip().lower()
    if choice == "skip":
        return choice, "", ""
    return choice, input("  Your name: "), input("  Reason: ")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one incident through the flow.")
    parser.add_argument("case_id", choices=sorted(CASES))
    parser.add_argument("--model", choices=["playbook", "openai"], default="playbook")
    parser.add_argument("--decide", action="store_true", help="ask for a decision on each proposal")
    args = parser.parse_args()

    case = CASES[args.case_id]
    seed(case.case_id)
    result = run_flow(build_model(args.model), case.symptom, ask_person if args.decide else None)
    run = result.run

    print(f"\nRun:      {run.run_id}")
    print(f"Symptom:  {run.symptom}")
    print(f"Model:    {run.model} (prompt {run.prompt_version})")
    print(f"Ended:    {run.stop_reason} after {run.steps} steps, {run.rejected_reports} rejected reports")
    print(json.dumps(run.report, indent=2) if run.report else "No report was accepted.")
    if result.escalation_id:
        print(f"Escalation filed: {result.escalation_id}. No change was proposed.")
    for proposal in result.proposals:
        print(f"Proposal filed: {proposal['proposal_id']}  {proposal['action']} on {proposal['table_name']}")
    for decision in result.decisions:
        print(json.dumps(decision, indent=2, default=str))
    print(f"\nTimeline:  python -m triage.reconstruct {run.run_id}")


if __name__ == "__main__":
    main()
