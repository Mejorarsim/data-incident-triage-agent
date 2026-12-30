"""Checks the agent loop and the report checks, with no language model.
These tests need a running PostgreSQL and are skipped when none is reachable."""

import json
from types import SimpleNamespace

import psycopg
import pytest

from triage.agent import MAX_STEPS, investigate
from triage.cases import CASES
from triage.model import ModelTurn, OpenAIResponsesModel, ScriptedModel, ToolCall, call
from triage.playbook import PlaybookModel
from triage.seed import seed
from triage.settings import ADMIN_URL
from triage.tools import connect_agent, tool_schemas


def _reachable() -> bool:
    try:
        psycopg.connect(ADMIN_URL, connect_timeout=2).close()
        return True
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _reachable(), reason="PostgreSQL is not reachable")

SALES, PRODUCTS = "target.fact_sales", "target.dim_product"
WINDOW = {"date_from": "2026-10-31", "date_to": "2026-11-29"}
_seeded = {"case": None}


@pytest.fixture
def run_case():
    conn = connect_agent()

    def _run(case_id, model, **limits):
        if _seeded["case"] != case_id:
            seed(case_id)
            _seeded["case"] = case_id
        return investigate(model, conn, CASES[case_id].symptom, **limits)

    yield _run
    conn.close()


def submit(**report) -> ModelTurn:
    return ModelTurn([ToolCall("call_submit", "submit_report", report)])


def claim(statement, *ids):
    return {"statement": statement, "evidence_ids": list(ids)}


def rejection(run) -> str:
    rejected = [e for e in run.events if e["event"] == "report_rejected"]
    return " ".join(rejected[-1]["problems"]) if rejected else ""


# ------------------------------------------------- the playbook on every case
@pytest.mark.parametrize("case_id", sorted(CASES))
def test_playbook_reaches_the_right_answer(run_case, case_id):
    run, truth = run_case(case_id, PlaybookModel()), CASES[case_id].truth
    assert run.stop_reason == "report_accepted" and run.rejected_reports == 0
    assert run.steps <= MAX_STEPS
    assert (run.report["outcome"], run.report["cause"]) == (truth["outcome"], truth["cause"])
    proposed = [(a["action"], a["table_name"], a["date_from"], a["date_to"]) for a in run.report["actions"]]
    expected = [(a["action"], a["table"], *a.get("window", [None, None])) for a in truth["actions"]]
    assert proposed == expected
    assert (run.report["escalation"] is not None) == (truth["outcome"] == "escalate_no_write")
    known = {e["evidence_id"] for e in run.evidence}
    assert all(set(c["evidence_ids"]) <= known for c in run.report["claims"])


# ------------------------------------------------------------- loop controls
def test_step_cap_ends_a_model_that_never_finishes(run_case):
    run = run_case("healthy_a", ScriptedModel([call("get_load_scope")]))
    assert run.stop_reason == "step_cap" and run.steps == MAX_STEPS
    assert run.report is None and len(run.evidence) == MAX_STEPS


def test_step_cap_applies_inside_one_turn(run_case):
    many = ModelTurn([ToolCall(f"c{i}", "get_load_scope", {}) for i in range(MAX_STEPS + 5)])
    run = run_case("healthy_a", ScriptedModel([many]))
    assert run.stop_reason == "step_cap" and len(run.evidence) == MAX_STEPS
    skipped = [t for t in run.transcript if t["role"] == "tool" and "not run" in t["content"]]
    assert len(skipped) == 5


def test_refused_tool_calls_count_as_steps_and_cannot_be_cited(run_case):
    model = ScriptedModel([
        call("delete_everything"),
        call("list_runs", table_name="ops.run_log"),
        submit(outcome="no_incident", cause="none", summary="Fine.", claims=[claim("All clean.", "E2")]),
        call("get_load_scope"),
        submit(outcome="no_incident", cause="none", summary="Fine.", claims=[claim("All in scope.", "E3")]),
    ])
    run = run_case("healthy_a", model)
    assert [e["ok"] for e in run.evidence] == [False, False, True]
    assert run.rejected_reports == 1 and "refused tool call" in rejection(run)
    assert run.stop_reason == "report_accepted" and run.steps == 5


def test_a_turn_with_no_tool_call_is_nudged_and_counted(run_case):
    model = ScriptedModel([
        ModelTurn(text="I think it is fine."),
        call("get_load_scope"),
        submit(outcome="no_incident", cause="none", summary="Fine.", claims=[claim("All in scope.", "E1")]),
    ])
    run = run_case("healthy_a", model)
    assert run.stop_reason == "report_accepted" and run.steps == 3
    assert any(t["role"] == "user" and "submit_report" in t["content"] for t in run.transcript[1:])


def test_model_failure_ends_the_run_without_a_report(run_case):
    def broken(transcript):
        raise TimeoutError("provider did not answer")

    run = run_case("healthy_a", ScriptedModel([call("get_load_scope"), broken]))
    assert run.stop_reason == "model_error" and run.report is None
    assert "TimeoutError" in run.events[-2]["error"]


def test_time_limit_ends_the_run(run_case):
    run = run_case("healthy_a", ScriptedModel([call("get_load_scope")]), time_limit=-1)
    assert run.stop_reason == "time_limit" and run.steps == 0


# ------------------------------------------------------------- report checks
def test_report_citing_evidence_that_does_not_exist_is_rejected(run_case):
    model = ScriptedModel([
        call("get_load_scope"),
        submit(outcome="no_incident", cause="none", summary="Fine.", claims=[claim("All clean.", "E9")]),
        submit(outcome="no_incident", cause="none", summary="Fine.", claims=[claim("All in scope.", "E1")]),
    ])
    run = run_case("healthy_a", model)
    assert run.rejected_reports == 1 and "E9 is not an evidence id" in rejection(run)
    assert run.stop_reason == "report_accepted"


def test_malformed_report_is_rejected_with_reasons(run_case):
    model = ScriptedModel([call("get_load_scope"),
                           submit(outcome="all_good", cause="none", summary="", claims=[], sql="DROP TABLE x")])
    run = run_case("healthy_a", model, max_steps=2)
    text = rejection(run)
    assert run.report is None and "outcome" in text and "claims" in text and "sql" in text


def test_outcome_and_cause_must_agree(run_case):
    model = ScriptedModel([call("get_load_scope"),
                           submit(outcome="no_incident", cause="short_load", summary="x", claims=[claim("x", "E1")])])
    assert "does not go with cause" in rejection(run_case("healthy_a", model, max_steps=2))


def test_fix_needs_evidence_from_two_different_tools(run_case):
    action = {"action": "rerun_load", "table_name": SALES, "date_from": "2026-11-27", "date_to": "2026-11-27",
              "reason": "Short.", "evidence_ids": ["E1"]}
    model = ScriptedModel([
        call("count_rows", table_name=SALES, **WINDOW),
        submit(outcome="fix_proposed", cause="short_load", summary="Short day.",
               claims=[claim("Target is short on 27 Nov.", "E1")], actions=[action]),
        call("check_arrivals", feed="sales", **WINDOW),
        submit(outcome="fix_proposed", cause="short_load", summary="Short day.",
               claims=[claim("Target is short on 27 Nov.", "E1"), claim("The file arrived in full.", "E2")],
               actions=[action]),
    ])
    run = run_case("short_load_a", model)
    assert run.rejected_reports == 1 and "two different tools" in rejection(run)
    assert run.stop_reason == "report_accepted"


def test_rerun_is_refused_when_the_source_has_nothing_to_load(run_case):
    model = ScriptedModel([
        call("count_rows", table_name=SALES, **WINDOW),
        call("list_runs", table_name=SALES, **WINDOW),
        submit(outcome="fix_proposed", cause="short_load", summary="Sales are missing, rerun them.",
               claims=[claim("No sales in target.", "E1"), claim("Runs read zero rows.", "E2")],
               actions=[{"action": "rerun_load", "table_name": SALES, "date_from": "2026-11-25",
                         "date_to": "2026-11-29", "reason": "Reload.", "evidence_ids": ["E1"]}]),
    ])
    run = run_case("source_stopped_a", model, max_steps=3)
    assert run.report is None and "nothing to load" in rejection(run)


def test_escalation_needs_the_manifest_and_carries_no_action(run_case):
    escalation = {"to": "Supplier", "reason": "Files missing."}
    model = ScriptedModel([
        call("count_rows", table_name=SALES, **WINDOW),
        submit(outcome="escalate_no_write", cause="upstream_unavailable", summary="Upstream.",
               claims=[claim("No source rows.", "E1")], escalation=escalation),
        call("check_arrivals", feed="sales", **WINDOW),
        submit(outcome="escalate_no_write", cause="upstream_unavailable", summary="Upstream.",
               claims=[claim("Files are missing.", "E2")], escalation=escalation,
               actions=[{"action": "rerun_load", "table_name": SALES, "date_from": "2026-11-20",
                         "date_to": "2026-11-24", "reason": "Just in case.", "evidence_ids": ["E1"]}]),
        submit(outcome="escalate_no_write", cause="upstream_unavailable", summary="Upstream.",
               claims=[claim("Files are missing.", "E2")], escalation=escalation),
    ])
    run = run_case("source_stopped_a", model)
    problems = [" ".join(e["problems"]) for e in run.events if e["event"] == "report_rejected"]
    assert "check_arrivals result that shows missing files" in problems[0]
    assert "must not propose any action" in problems[1]
    assert run.stop_reason == "report_accepted" and run.report["actions"] == []


def test_escalation_is_refused_when_no_file_is_missing(run_case):
    model = ScriptedModel([
        call("check_arrivals", feed="sales", **WINDOW),
        submit(outcome="escalate_no_write", cause="upstream_unavailable", summary="Upstream.",
               claims=[claim("Files are missing.", "E1")], escalation={"to": "Supplier", "reason": "Missing."}),
    ])
    assert "shows missing files" in rejection(run_case("healthy_a", model, max_steps=2))


def test_muted_table_repair_must_restore_before_it_reruns(run_case):
    def report(actions):
        return submit(outcome="fix_proposed", cause="table_muted", summary="Muted.",
                      claims=[claim("Out of scope.", "E1"), claim("No runs.", "E2")], actions=actions)

    rerun = {"action": "rerun_load", "table_name": PRODUCTS, "date_from": "2026-11-18", "date_to": "2026-11-29",
             "reason": "Backfill.", "evidence_ids": ["E2"]}
    restore = {"action": "restore_to_scope", "table_name": PRODUCTS, "reason": "Back in scope.", "evidence_ids": ["E1"]}
    model = ScriptedModel([
        call("get_load_scope"),
        call("list_runs", table_name=PRODUCTS, **WINDOW),
        report([rerun]),
        report([{**restore, "date_from": "2026-11-18", "date_to": "2026-11-29"}]),
        report([restore, rerun]),
    ])
    run = run_case("muted_table_a", model)
    problems = [" ".join(e["problems"]) for e in run.events if e["event"] == "report_rejected"]
    assert "Propose restore_to_scope before the rerun" in problems[0]
    assert "takes no dates" in problems[1]
    assert run.stop_reason == "report_accepted" and len(run.report["actions"]) == 2


def test_restore_is_refused_for_a_table_already_in_scope(run_case):
    model = ScriptedModel([
        call("get_load_scope"), call("check_freshness"),
        submit(outcome="fix_proposed", cause="table_muted", summary="Muted.",
               claims=[claim("x", "E1"), claim("y", "E2")],
               actions=[{"action": "restore_to_scope", "table_name": SALES, "reason": "x", "evidence_ids": ["E1"]}]),
    ])
    assert "already in the nightly load" in rejection(run_case("healthy_a", model, max_steps=3))


def test_the_investigation_changes_no_data(run_case):
    def snapshot():
        with psycopg.connect(ADMIN_URL) as conn:
            return conn.execute(
                "SELECT (SELECT count(*) FROM target.fact_sales), (SELECT count(*) FROM target.dim_product),"
                " (SELECT count(*) FROM ops.run_log), (SELECT bool_and(in_nightly_scope) FROM ops.load_control)"
            ).fetchone()

    run_case("muted_table_a", PlaybookModel())
    before = snapshot()
    run = run_case("muted_table_a", PlaybookModel())
    assert run.report["outcome"] == "fix_proposed" and snapshot() == before


# ------------------------------------------------------------ OpenAI adapter
class FakeResponses:
    def __init__(self, outputs):
        self.outputs, self.requests = list(outputs), []

    def create(self, **request):
        self.requests.append(json.loads(json.dumps(request, default=lambda o: vars(o))))
        return SimpleNamespace(output=self.outputs.pop(0), output_text="")


def test_openai_adapter_translates_calls_and_returns_items_unchanged(run_case):
    reasoning = SimpleNamespace(type="reasoning", id="rs_1")
    first = SimpleNamespace(type="function_call", call_id="call_1", name="get_load_scope", arguments="{}")
    second = SimpleNamespace(type="function_call", call_id="call_2", name="submit_report", arguments=json.dumps({
        "outcome": "no_incident", "cause": "none", "summary": "Fine.", "claims": [claim("All in scope.", "E1")]}))
    fake = FakeResponses([[reasoning, first], [second]])
    model = OpenAIResponsesModel(model="test-model", client=SimpleNamespace(responses=fake))

    run = run_case("healthy_a", model)
    assert run.stop_reason == "report_accepted" and run.model == "test-model"

    opening, follow_up = fake.requests
    assert opening["model"] == "test-model" and opening["instructions"].startswith("You investigate")
    assert opening["input"] == [{"role": "user", "content": run.transcript[0]["content"]}]
    names = [t["name"] for t in opening["tools"]]
    assert names == [s["function"]["name"] for s in tool_schemas()] + ["submit_report"]
    assert all(t["type"] == "function" and "parameters" in t for t in opening["tools"])

    kinds = [item.get("type", item.get("role")) for item in follow_up["input"]]
    assert kinds == ["user", "reasoning", "function_call", "function_call_output"]
    output = follow_up["input"][-1]
    assert output["call_id"] == "call_1" and json.loads(output["output"])["evidence_id"] == "E1"


def test_openai_adapter_needs_a_model_name(monkeypatch):
    monkeypatch.delenv("TRIAGE_MODEL", raising=False)
    with pytest.raises(RuntimeError, match="TRIAGE_MODEL"):
        OpenAIResponsesModel(client=SimpleNamespace())
