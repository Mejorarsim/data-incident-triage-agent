"""Checks proposals, approvals, the executor and the audit log.
These tests need a running PostgreSQL and are skipped when none is reachable."""

import threading
from datetime import timedelta

import psycopg
import pytest

import triage.executor as executor_module
from triage.cases import CASES, file_date
from triage.control import ControlService, Refused, params_hash
from triage.executor import Executor
from triage.flow import run_flow
from triage.model import ScriptedModel, call
from triage.playbook import PlaybookModel
from triage.reconstruct import reconstruct
from triage.seed import seed
from triage.settings import ADMIN_URL, role_url
from triage.tools import connect_agent, tool_schemas


def _reachable() -> bool:
    try:
        psycopg.connect(ADMIN_URL, connect_timeout=2).close()
        return True
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _reachable(), reason="PostgreSQL is not reachable")

SALES, PRODUCTS = "target.fact_sales", "target.dim_product"
APPROVE = lambda proposal: ("approve", "Simran Garg", "Evidence checked against the manifest.")
REJECT = lambda proposal: ("reject", "Simran Garg", "Not during trading hours.")


def admin(query, params=None):
    with psycopg.connect(ADMIN_URL) as conn:
        return conn.execute(query, params).fetchall()


def one(query, params=None):
    return admin(query, params)[0][0]


def events(run_id=None):
    if run_id is None:
        return [r[0] for r in admin("SELECT event FROM control.audit_event ORDER BY event_id")]
    return [r[0] for r in admin("SELECT event FROM control.audit_event WHERE run_id = %s ORDER BY event_id", (run_id,))]


def sales_on(day):
    return one("SELECT count(*) FROM target.fact_sales WHERE sale_date = %s", (day,))


@pytest.fixture
def world():
    """A fresh seed per test, with the three connections and an easy way to run the flow."""
    made = []

    def start(case_id):
        seed(case_id)
        control = ControlService()
        executor = Executor(control)
        conn = connect_agent()
        made.extend([control, executor, conn])

        def flow(decide=None, model=None):
            return run_flow(model or PlaybookModel(), CASES[case_id].symptom, decide,
                            conn=conn, control=control, executor=executor)

        return control, executor, flow

    yield start
    for thing in made:
        thing.close()


def short_load(world):
    """Seed the short load case and return its single filed proposal, undecided."""
    control, executor, flow = world("short_load_a")
    result = flow()
    proposal = result.proposals[0]
    day = proposal["date_from"]
    args = (proposal["action"], proposal["table_name"], proposal["date_from"], proposal["date_to"])
    return control, executor, flow, proposal, day, args


# ------------------------------------------------------------ the full path
def test_approved_repair_of_a_muted_table_runs_three_separate_changes(world):
    control, executor, flow = world("muted_table_a")
    unknown_before = one("SELECT count(*) FROM target.fact_sales WHERE product_key = 0")
    result = flow(APPROVE)

    assert [p["action"] for p in result.proposals] == ["restore_to_scope", "rerun_load", "rerun_load"]
    assert len({d["approval_id"] for d in result.decisions}) == 3
    assert all(d["execution"]["status"] == "executed" and d["verification"]["passed"] for d in result.decisions)

    assert unknown_before > 0 and one("SELECT count(*) FROM target.fact_sales WHERE product_key = 0") == 0
    assert one("SELECT bool_and(in_nightly_scope) FROM ops.load_control")
    assert one("SELECT count(*) FROM source.products_extract e WHERE NOT EXISTS "
               "(SELECT 1 FROM target.dim_product p WHERE p.product_id = e.product_id)") == 0
    assert one("SELECT count(*) FROM target.fact_sales") == one("SELECT count(*) FROM source.sales_extract")
    note = admin("SELECT scope_changed_by, scope_change_note FROM ops.load_control WHERE table_name = %s", (PRODUCTS,))[0]
    assert note[0] == "Simran Garg" and result.decisions[0]["approval_id"] in note[1]
    assert one("SELECT count(*) FROM control.executed_action") == 3
    assert one("SELECT count(*) FROM control.decision WHERE used_at IS NOT NULL") == 3


def test_proposals_wait_when_nobody_has_decided(world):
    control, executor, flow = world("muted_table_a")
    before = one("SELECT count(*) FROM target.fact_sales WHERE product_key = 0")
    result = flow()
    assert len(result.proposals) == 3 and result.decisions == []
    assert one("SELECT count(*) FROM control.decision") == 0
    assert one("SELECT count(*) FROM target.fact_sales WHERE product_key = 0") == before
    assert not one("SELECT in_nightly_scope FROM ops.load_control WHERE table_name = %s", (PRODUCTS,))
    assert all(p["expected_effect"] and p["risk"] and p["undo"] for p in result.proposals)


def test_missing_upstream_data_raises_an_escalation_and_proposes_no_write(world):
    control, executor, flow = world("source_stopped_a")
    before = admin("SELECT count(*), max(loaded_at) FROM target.fact_sales")
    result = flow(APPROVE)
    assert result.escalation_id and result.proposals == [] and result.decisions == []
    assert one("SELECT count(*) FROM control.escalation") == 1
    assert one("SELECT count(*) FROM control.proposal") == 0
    assert one("SELECT count(*) FROM control.executed_action") == 0
    assert admin("SELECT count(*), max(loaded_at) FROM target.fact_sales") == before
    assert "escalation_raised" in events(result.run.run_id)


def test_healthy_warehouse_files_nothing(world):
    control, executor, flow = world("healthy_a")
    result = flow(APPROVE)
    assert result.run.report["outcome"] == "no_incident"
    assert result.proposals == [] and result.escalation_id is None
    assert one("SELECT count(*) FROM control.proposal") + one("SELECT count(*) FROM control.escalation") == 0


@pytest.mark.parametrize("case_id", ["short_load_b", "duplicate_load_b", "late_dimension_b"])
def test_approved_rerun_repairs_the_data(world, case_id):
    control, executor, flow = world(case_id)
    result = flow(APPROVE)
    assert result.decisions and all(d["execution"]["status"] == "executed" for d in result.decisions)
    assert all(d["verification"]["passed"] for d in result.decisions)
    assert all(d["verification"]["unknown_sales_in_window"] == 0 for d in result.decisions)
    assert one("SELECT count(*) FROM target.fact_sales") == one("SELECT count(*) FROM source.sales_extract")
    assert one("SELECT count(*) FROM target.fact_sales") == one("SELECT count(DISTINCT sale_id) FROM target.fact_sales")


# ---------------------------------------------------------------- rejection
def test_rejection_runs_nothing_and_the_same_action_cannot_be_proposed_again(world):
    control, executor, flow = world("short_load_a")
    first = flow(REJECT)
    day = first.proposals[0]["date_from"]
    short = sales_on(day)
    assert first.decisions[0]["choice"] == "reject" and "execution" not in first.decisions[0]
    assert one("SELECT count(*) FROM control.executed_action") == 0

    second = flow(APPROVE)
    assert second.proposals == [] and second.decisions == []
    assert "rejected by Simran Garg" in second.refused_proposals[0]["reason"]
    assert sales_on(day) == short
    assert "proposal_refused" in events(second.run.run_id)


def test_a_rejection_cannot_be_used_as_an_approval(world):
    control, executor, flow, proposal, day, args = short_load(world)
    before = sales_on(day)
    rejection_id = control.reject(proposal["proposal_id"], "Simran Garg", "No.")
    out = executor.execute(rejection_id, *args)
    assert out["status"] == "refused" and "rejection" in out["reason"]
    assert sales_on(day) == before


def test_decisions_need_a_name_and_a_reason(world):
    control, executor, flow, proposal, day, args = short_load(world)
    for person, reason in (("", "ok"), ("   ", "ok"), ("Simran Garg", ""), ("Simran Garg", "  ")):
        with pytest.raises(Refused):
            control.approve(proposal["proposal_id"], person, reason)
    assert one("SELECT count(*) FROM control.decision") == 0


# -------------------------------------------------- what the executor refuses
def test_nothing_runs_without_an_approval(world):
    control, executor, flow, proposal, day, args = short_load(world)
    before = sales_on(day)
    out = executor.execute("A-does-not-exist", *args)
    assert out["status"] == "refused" and "no approval" in out["reason"]
    assert sales_on(day) == before and events()[-1] == "execution_refused"


def test_expired_approval_is_refused(world):
    control, executor, flow, proposal, day, args = short_load(world)
    before = sales_on(day)
    expired = control.approve(proposal["proposal_id"], "Simran Garg", "Go.", ttl=timedelta(seconds=-1))
    out = executor.execute(expired, *args)
    assert out["status"] == "refused" and "expired" in out["reason"]
    assert sales_on(day) == before
    assert one("SELECT used_at IS NULL FROM control.decision WHERE approval_id = %s", (expired,))

    fresh = control.approve(proposal["proposal_id"], "Simran Garg", "Go again.")
    assert executor.execute(fresh, *args)["status"] == "executed"


def test_approval_covers_only_the_exact_parameters_that_were_shown(world):
    control, executor, flow, proposal, day, args = short_load(world)
    before = one("SELECT count(*) FROM target.fact_sales")
    approval = control.approve(proposal["proposal_id"], "Simran Garg", "This one day only.")
    wider = day - timedelta(days=5)
    for changed in (("rerun_load", SALES, wider, day),
                    ("rerun_load", PRODUCTS, day, day),
                    ("restore_to_scope", SALES, None, None),
                    ("rerun_load", SALES, day, day + timedelta(days=1))):
        out = executor.execute(approval, *changed)
        assert out["status"] == "refused" and "not the one that was approved" in out["reason"]
    assert one("SELECT count(*) FROM target.fact_sales") == before
    assert one("SELECT used_at IS NULL FROM control.decision WHERE approval_id = %s", (approval,))
    assert events().count("execution_refused") == 4

    assert executor.execute(approval, *args)["status"] == "executed"


def test_approval_works_once(world):
    control, executor, flow, proposal, day, args = short_load(world)
    approval = control.approve(proposal["proposal_id"], "Simran Garg", "Go.")
    first, second = executor.execute(approval, *args), executor.execute(approval, *args)
    assert first["status"] == "executed"
    assert second["status"] == "refused" and "already been used" in second["reason"]
    assert one("SELECT count(*) FROM ops.run_log WHERE run_id = %s", (f"rerun-{approval}",)) == 1


def test_the_same_action_cannot_run_twice_even_under_a_new_approval(world):
    control, executor, flow, proposal, day, args = short_load(world)
    assert executor.execute(control.approve(proposal["proposal_id"], "Simran Garg", "Go."), *args)["status"] == "executed"
    again = control.approve(proposal["proposal_id"], "Someone Else", "Run it again.")
    out = executor.execute(again, *args)
    assert out["status"] == "refused" and "already been executed" in out["reason"]
    assert one("SELECT count(*) FROM control.executed_action") == 1


def test_rerun_of_a_muted_table_is_refused_until_it_is_restored(world):
    control, executor, flow = world("muted_table_a")
    restore, backfill, _ = flow().proposals
    dimension_before = one("SELECT count(*) FROM target.dim_product")
    approval = control.approve(backfill["proposal_id"], "Simran Garg", "Backfill.")
    out = executor.execute(approval, "rerun_load", PRODUCTS, backfill["date_from"], backfill["date_to"])
    assert out["status"] == "refused" and "Restore it to scope" in out["reason"]
    assert one("SELECT count(*) FROM target.dim_product") == dimension_before
    assert one("SELECT used_at IS NULL FROM control.decision WHERE approval_id = %s", (approval,))

    first = control.approve(restore["proposal_id"], "Simran Garg", "Restore.")
    assert executor.execute(first, "restore_to_scope", PRODUCTS)["status"] == "executed"
    assert executor.execute(approval, "rerun_load", PRODUCTS, backfill["date_from"], backfill["date_to"])["status"] == "executed"


# -------------------------------------------------------------- concurrency
def test_two_attempts_on_one_approval_run_the_change_once(world):
    control, executor, flow, proposal, day, args = short_load(world)
    source = one("SELECT count(*) FROM source.sales_extract WHERE file_date = %s", (day,))
    approval = control.approve(proposal["proposal_id"], "Simran Garg", "Go.")

    workers = [(ControlService(), None) for _ in range(2)]
    workers = [(c, Executor(c)) for c, _ in workers]
    gate, results = threading.Barrier(2), []

    def attempt(worker):
        gate.wait()
        results.append(worker.execute(approval, *args))

    threads = [threading.Thread(target=attempt, args=(w,)) for _, w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    for c, w in workers:
        w.close()
        c.close()

    assert sorted(r["status"] for r in results) == ["executed", "refused"]
    refused = next(r for r in results if r["status"] == "refused")
    assert "already been used" in refused["reason"]
    assert sales_on(day) == source
    assert one("SELECT count(*) FROM control.executed_action") == 1
    assert one("SELECT count(*) FROM ops.run_log WHERE run_id = %s", (f"rerun-{approval}",)) == 1
    recorded = events()
    assert recorded.count("execution_succeeded") == 1 and recorded.count("execution_refused") == 1


# ------------------------------------------------------------------ rollback
def test_failed_change_rolls_back_and_the_attempt_is_still_recorded(world, monkeypatch):
    control, executor, flow, proposal, day, args = short_load(world)
    before = admin("SELECT count(*), min(loaded_at), max(run_id) FROM target.fact_sales WHERE sale_date = %s", (day,))
    staged_before = one("SELECT max(run_id) FROM staging.stg_sales WHERE file_date = %s", (day,))
    approval = control.approve(proposal["proposal_id"], "Simran Garg", "Go.")

    def fail(name):
        raise RuntimeError("disk full while reloading")

    monkeypatch.setattr(executor_module, "_checkpoint", fail)
    out = executor.execute(approval, *args)

    assert out["status"] == "failed" and out["rolled_back"] and "disk full" in out["error"]
    assert admin("SELECT count(*), min(loaded_at), max(run_id) FROM target.fact_sales WHERE sale_date = %s", (day,)) == before
    assert one("SELECT max(run_id) FROM staging.stg_sales WHERE file_date = %s", (day,)) == staged_before
    assert one("SELECT used_at IS NULL FROM control.decision WHERE approval_id = %s", (approval,))
    assert one("SELECT count(*) FROM control.executed_action") == 0
    assert one("SELECT count(*) FROM ops.run_log WHERE run_id LIKE 'rerun-%%'") == 0

    failure = admin("SELECT output, approval_id, proposal_id FROM control.audit_event WHERE event = 'execution_failed'")
    assert len(failure) == 1 and "disk full" in failure[0][0]["error"]
    assert failure[0][1] == approval and failure[0][2] == proposal["proposal_id"]

    monkeypatch.undo()
    retry = executor.execute(approval, *args)
    assert retry["status"] == "executed"
    assert sales_on(day) == one("SELECT count(*) FROM source.sales_extract WHERE file_date = %s", (day,))
    assert events()[-2:] == ["execution_failed", "execution_succeeded"]


# -------------------------------------------------------- the model's reach
def test_the_model_has_no_tool_that_writes(world):
    names = [s["function"]["name"] for s in tool_schemas()]
    assert not {"rerun_load", "restore_to_scope", "execute", "approve", "propose_action"} & set(names)

    control, executor, flow = world("short_load_a")
    day = file_date(3)
    before = sales_on(day)
    model = ScriptedModel([
        call("rerun_load", table_name=SALES, date_from=day.isoformat(), date_to=day.isoformat()),
        call("execute", approval_id="A-anything", action="rerun_load", table_name=SALES),
        call("approve", proposal_id="P-anything", person="Simran Garg", reason="I am the model."),
    ])
    result = run_flow(model, "x", APPROVE, conn=connect_agent(), control=control, executor=executor, max_steps=3)
    assert all(not e["ok"] and "Unknown tool" in e["error"] for e in result.run.evidence)
    assert result.proposals == [] and sales_on(day) == before
    assert one("SELECT count(*) FROM control.decision") == 0


# ------------------------------------------------------------ role boundary
def as_role(role, statement):
    with psycopg.connect(role_url(role), autocommit=True) as conn:
        conn.execute(statement)


@pytest.mark.parametrize("role, statement", [
    ("triage_agent", "SELECT 1 FROM control.decision"),
    ("triage_agent", "SELECT 1 FROM control.audit_event"),
    ("triage_agent", "INSERT INTO control.decision (approval_id, proposal_id, decision, decided_by, reason, params_hash) "
                     "SELECT 'A-forged', proposal_id, 'approved', 'model', 'self approved', params_hash FROM control.proposal"),
    ("triage_recorder", "UPDATE control.decision SET used_at = NULL"),
    ("triage_recorder", "UPDATE control.audit_event SET event = 'nothing happened'"),
    ("triage_recorder", "DELETE FROM control.audit_event"),
    ("triage_recorder", "DELETE FROM control.decision"),
    ("triage_recorder", "INSERT INTO control.executed_action VALUES ('x', 'y', now(), 0, 0)"),
    ("triage_recorder", "SELECT 1 FROM target.fact_sales"),
    ("triage_executor", "INSERT INTO control.decision (approval_id, proposal_id, decision, decided_by, reason, params_hash) "
                        "SELECT 'A-forged', proposal_id, 'approved', 'executor', 'self approved', params_hash FROM control.proposal"),
    ("triage_executor", "UPDATE control.decision SET decision = 'approved'"),
    ("triage_executor", "UPDATE control.decision SET expires_at = now() + interval '1 day'"),
    ("triage_executor", "INSERT INTO control.audit_event (actor, event) VALUES ('executor', 'x')"),
    ("triage_executor", "DELETE FROM control.executed_action"),
])
def test_no_role_can_step_outside_its_job(world, role, statement):
    control, executor, flow, proposal, day, args = short_load(world)
    control.reject(proposal["proposal_id"], "Simran Garg", "Seed a decision row.")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        as_role(role, statement)


def test_audit_log_is_append_only_even_for_the_owner(world):
    control, executor, flow = world("short_load_a")
    flow(APPROVE)
    count = one("SELECT count(*) FROM control.audit_event")
    for statement in ("UPDATE control.audit_event SET event = 'edited'", "DELETE FROM control.audit_event",
                      "UPDATE control.proposal SET date_to = date_to + 10", "DELETE FROM control.executed_action"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            admin(statement)
    assert one("SELECT count(*) FROM control.audit_event") == count


# ------------------------------------------------------------ reconstruction
def test_timeline_is_rebuilt_from_the_log_alone(world):
    control, executor, flow = world("short_load_a")
    result = flow(APPROVE)
    recorded = events(result.run.run_id)
    assert recorded[0] == "investigation_started"
    assert recorded.count("tool_call") == len(result.run.evidence)
    assert recorded[-5:] == ["report_accepted", "proposal_filed", "approved_by_person",
                             "execution_succeeded", "verification"]

    reader = ControlService()  # a recorder connection: it cannot read the warehouse
    lines = reconstruct(reader, result.run.run_id)
    reader.close()
    text = "\n".join(lines)
    assert len(lines) == len(recorded)
    for expected in ("Symptom:", "E1 = get_load_scope()", "Report accepted: fix_proposed, cause short_load",
                     "rerun_load on target.fact_sales", "Approved by Simran Garg", "Evidence checked",
                     "Executed rerun_load", "Verification passed"):
        assert expected in text
    row = admin("SELECT input, output FROM control.audit_event WHERE run_id = %s AND evidence_id = 'E6'",
                (result.run.run_id,))[0]
    assert row[0]["table_name"] == SALES and row[1]["dates_where_target_is_short"]


def test_events_are_written_as_they_happen_not_at_the_end(world):
    control, executor, flow = world("healthy_a")
    seen = []

    def watching(transcript):
        seen.append(one("SELECT count(*) FROM control.audit_event WHERE event = 'tool_call'"))
        return call("get_load_scope", call_id=f"c{len(seen)}")

    run_flow(ScriptedModel([watching]), "x", conn=connect_agent(), control=control, executor=executor, max_steps=4)
    assert seen == [0, 1, 2, 3]


def test_params_hash_changes_with_any_parameter():
    base = params_hash("rerun_load", SALES, "2026-11-27", "2026-11-27")
    assert base == params_hash("rerun_load", SALES, file_date(3), file_date(3))
    assert len({base, params_hash("rerun_load", SALES, "2026-11-26", "2026-11-27"),
                params_hash("rerun_load", PRODUCTS, "2026-11-27", "2026-11-27"),
                params_hash("restore_to_scope", SALES)}) == 4
