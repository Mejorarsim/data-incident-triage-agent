"""The control service: the only code that writes proposals, escalations,
decisions and audit events.

It connects as triage_recorder. That role can add records and can never
change or remove one, cannot read or change warehouse data, and cannot mark
an approval as used. The model has no handle on this service. The agent loop
passes it events, and an accepted report is filed here by the flow.
"""

import hashlib
import json
import uuid
from datetime import timedelta

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from triage.settings import role_url

APPROVAL_TTL = timedelta(minutes=30)

RISK = {
    "rerun_load": "Deletes and reloads the rows for this table and window inside one transaction.",
    "restore_to_scope": "The next nightly load will include this table again.",
}
UNDO = {
    "rerun_load": "The reload can be repeated from the source files, which are not changed. The replaced rows are not kept.",
    "restore_to_scope": "Take the table out of the nightly load again. No data is changed by this action.",
}


class Refused(Exception):
    """A request the control service or the executor will not carry out."""


def params_hash(action: str, table_name: str, date_from=None, date_to=None) -> str:
    """The fingerprint that ties an approval to one exact change."""
    parts = [action, table_name, str(date_from) if date_from else None, str(date_to) if date_to else None]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def connect_recorder() -> psycopg.Connection:
    return psycopg.connect(role_url("triage_recorder"), autocommit=True, row_factory=dict_row)


class ControlService:
    def __init__(self, conn: psycopg.Connection | None = None):
        self.conn = conn or connect_recorder()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------ audit log
    def record_event(self, run_id, event: str, actor: str, *, step=None, tool=None, input=None,
                     output=None, evidence_id=None, proposal_id=None, approval_id=None) -> None:
        self.conn.execute(
            """
            INSERT INTO control.audit_event
                (run_id, step, actor, event, tool, input, output, evidence_id, proposal_id, approval_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (run_id, step, actor, event, tool,
             Jsonb(input) if input is not None else None,
             Jsonb(output) if output is not None else None,
             evidence_id, proposal_id, approval_id),
        )

    def start_investigation(self, run_id: str, symptom: str, model: str, prompt_version: str) -> None:
        self.conn.execute(
            "INSERT INTO control.investigation (run_id, symptom, model, prompt_version) VALUES (%s, %s, %s, %s)",
            (run_id, symptom, model, prompt_version),
        )
        self.record_event(run_id, "investigation_started", "service", step=0,
                          input={"symptom": symptom, "model": model, "prompt_version": prompt_version})

    def sink(self, run_id: str):
        """The function the agent loop calls with each event, as it happens."""
        def write(event: dict) -> None:
            detail = {k: v for k, v in event.items() if k not in ("step", "event", "tool", "evidence_id", "input", "output")}
            output = event.get("output")
            if detail:
                output = {**(output if isinstance(output, dict) else {}), **detail}
            self.record_event(run_id, event["event"], "agent", step=event["step"], tool=event.get("tool"),
                              input=event.get("input"), output=output, evidence_id=event.get("evidence_id"))
        return write

    # ------------------------------------------------- proposals, escalations
    def file_proposal(self, run_id: str, sequence: int, action: dict, expected_effect: str) -> dict:
        fingerprint = params_hash(action["action"], action["table_name"], action.get("date_from"), action.get("date_to"))
        rejected = self.conn.execute(
            """
            SELECT d.decided_by, d.reason FROM control.decision d
            WHERE d.params_hash = %s AND d.decision = 'rejected' ORDER BY d.decided_at DESC LIMIT 1
            """,
            (fingerprint,),
        ).fetchone()
        if rejected:
            reason = (f"This exact action was rejected by {rejected['decided_by']}: {rejected['reason']} "
                      "It cannot be proposed again.")
            self.record_event(run_id, "proposal_refused", "service", input=action, output={"reason": reason})
            raise Refused(reason)

        proposal_id = new_id("P")
        self.conn.execute(
            """
            INSERT INTO control.proposal
                (proposal_id, run_id, sequence, action, table_name, date_from, date_to, reason,
                 evidence_ids, expected_effect, risk, undo, params_hash)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (proposal_id, run_id, sequence, action["action"], action["table_name"], action.get("date_from"),
             action.get("date_to"), action["reason"], Jsonb(action["evidence_ids"]), expected_effect,
             RISK[action["action"]], UNDO[action["action"]], fingerprint),
        )
        self.record_event(run_id, "proposal_filed", "service", proposal_id=proposal_id,
                          input={**action, "sequence": sequence, "expected_effect": expected_effect})
        return self.proposal(proposal_id)

    def file_escalation(self, run_id: str, to_whom: str, reason: str) -> str:
        escalation_id = new_id("X")
        self.conn.execute(
            "INSERT INTO control.escalation (escalation_id, run_id, to_whom, reason) VALUES (%s, %s, %s, %s)",
            (escalation_id, run_id, to_whom, reason),
        )
        self.record_event(run_id, "escalation_raised", "service",
                          input={"escalation_id": escalation_id, "to": to_whom, "reason": reason})
        return escalation_id

    def proposal(self, proposal_id: str) -> dict:
        row = self.conn.execute("SELECT * FROM control.proposal WHERE proposal_id = %s", (proposal_id,)).fetchone()
        if row is None:
            raise Refused(f"Unknown proposal {proposal_id}.")
        return row

    # -------------------------------------------------------------- decisions
    def _decide(self, proposal_id: str, decision: str, person: str, reason: str, ttl: timedelta | None) -> str:
        if not person or not person.strip():
            raise Refused("A decision needs the name of the person making it.")
        if not reason or not reason.strip():
            raise Refused("A decision needs a reason.")
        proposal = self.proposal(proposal_id)
        approval_id = new_id("A")
        self.conn.execute(
            """
            INSERT INTO control.decision (approval_id, proposal_id, decision, decided_by, reason, params_hash, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp() + %s)
            """,
            (approval_id, proposal_id, decision, person.strip(), reason.strip(), proposal["params_hash"], ttl),
        )
        self.record_event(proposal["run_id"], f"{decision}_by_person", "person", proposal_id=proposal_id,
                          approval_id=approval_id, input={"decided_by": person.strip(), "reason": reason.strip()})
        return approval_id

    def approve(self, proposal_id: str, person: str, reason: str, ttl: timedelta = APPROVAL_TTL) -> str:
        return self._decide(proposal_id, "approved", person, reason, ttl)

    def reject(self, proposal_id: str, person: str, reason: str) -> str:
        return self._decide(proposal_id, "rejected", person, reason, None)

    # --------------------------------------------------------- reconstruction
    def timeline(self, run_id: str) -> list[dict]:
        """Everything recorded for one run, in order, from the log alone."""
        return self.conn.execute(
            "SELECT * FROM control.audit_event WHERE run_id = %s ORDER BY event_id", (run_id,)
        ).fetchall()

    def investigation(self, run_id: str) -> dict | None:
        return self.conn.execute("SELECT * FROM control.investigation WHERE run_id = %s", (run_id,)).fetchone()
