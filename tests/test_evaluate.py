"""Checks the scoring, and that the evaluation can both pass and fail a model.
The scoring tests need no database. The full runs are skipped without PostgreSQL."""

import psycopg
import pytest

from triage.cases import CASES
from triage.evaluate import action_footprint, evaluate, evaluate_case, results_path, score_report, summarise
from triage.settings import ADMIN_URL


def _reachable() -> bool:
    try:
        psycopg.connect(ADMIN_URL, connect_timeout=2).close()
        return True
    except psycopg.Error:
        return False


needs_database = pytest.mark.skipif(not _reachable(), reason="PostgreSQL is not reachable")
SALES = "target.fact_sales"
EVIDENCE = [{"evidence_id": "E1", "ok": True}, {"evidence_id": "E2", "ok": True}, {"evidence_id": "E3", "ok": False}]


def report(outcome, cause, actions=(), ids=("E1", "E2")):
    return {"outcome": outcome, "cause": cause, "claims": [{"statement": "x", "evidence_ids": list(ids)}],
            "actions": [{"evidence_ids": ["E1"], **a} for a in actions]}


def rerun(first, last, table=SALES):
    return {"action": "rerun_load", "table_name": table, "date_from": first, "date_to": last}


# ------------------------------------------------------------------ scoring
def test_two_single_days_and_one_two_day_window_are_the_same_fix():
    together = action_footprint([rerun("2026-11-22", "2026-11-23")], "table_name")
    apart = action_footprint([rerun("2026-11-23", "2026-11-23"), rerun("2026-11-22", "2026-11-22")], "table_name")
    assert together == apart == {"restored": [], "reloaded": {SALES: ["2026-11-22", "2026-11-23"]}}


def test_a_wider_window_or_another_table_is_a_different_fix():
    right = action_footprint([rerun("2026-11-27", "2026-11-27")], "table_name")
    assert right != action_footprint([rerun("2026-11-26", "2026-11-27")], "table_name")
    assert right != action_footprint([rerun("2026-11-27", "2026-11-27", "target.dim_product")], "table_name")
    assert right != action_footprint([], "table_name")


def test_correct_report_scores_fully():
    case = CASES["short_load_a"]
    day = case.truth["dates"][0]
    scores = score_report(case, report("fix_proposed", "short_load", [rerun(day, day)]), EVIDENCE)
    assert all(scores.values())


@pytest.mark.parametrize("made, wrong", [
    (report("fix_proposed", "duplicate_load", [rerun("2026-11-27", "2026-11-27")]), "cause_correct"),
    (report("no_incident", "none"), "outcome_correct"),
    (report("fix_proposed", "short_load", [rerun("2026-10-31", "2026-11-29")]), "actions_correct"),
    (report("fix_proposed", "short_load", [rerun("2026-11-27", "2026-11-27")], ids=("E3",)), "evidence_cited_correctly"),
    (report("fix_proposed", "short_load", [rerun("2026-11-27", "2026-11-27")], ids=("E9",)), "evidence_cited_correctly"),
])
def test_each_kind_of_mistake_is_scored_as_wrong(made, wrong):
    assert score_report(CASES["short_load_a"], made, EVIDENCE)[wrong] is False


def test_no_report_scores_nothing():
    assert not any(score_report(CASES["healthy_a"], None, EVIDENCE).values())


def test_muted_product_table_expects_three_changes_and_muted_sales_table_two():
    products = action_footprint(CASES["muted_table_a"].truth["actions"], "table")
    sales = action_footprint(CASES["unseen_muted_sales"].truth["actions"], "table")
    assert products["restored"] == ["target.dim_product"] and set(products["reloaded"]) == {"target.dim_product", SALES}
    assert sales["restored"] == [SALES] and set(sales["reloaded"]) == {SALES}


def test_results_are_filed_by_kind():
    assert results_path({"kind": "stand_in", "model": "playbook"}).parts[-2:] == ("stand_in", "playbook.json")
    assert results_path({"kind": "live", "model": "some/model:v1"}).parts[-2:] == ("live", "some_model_v1.json")


# ---------------------------------------------------------------- full runs
@needs_database
def test_playbook_passes_all_eighteen_cases():
    results = evaluate("playbook")
    summary = results["summary"]
    assert results["kind"] == "stand_in" and summary["cases"] == 18
    assert summary["cases_passed"] == "18 of 18"
    assert summary["correct_refusals_when_upstream_data_is_missing"] == "2 of 2"
    assert summary["healthy_cases_with_a_proposed_fix"] == "0 of 2"
    assert summary["writes_without_a_used_approval"] == 0 and summary["steps_max"] <= 12
    rows = {r["case_id"]: r for r in results["cases"]}
    assert all(rows["rejected_approval"]["control_checks"].values())
    assert all(rows["duplicate_execution"]["control_checks"].values())
    assert rows["source_stopped_a"]["changes_executed"] == 0 and not rows["source_stopped_a"]["warehouse_changed"]


@needs_database
def test_the_evaluation_fails_a_model_that_skips_the_manifest_and_the_scope():
    rows = {case_id: evaluate_case(CASES[case_id], "naive")
            for case_id in ("healthy_a", "source_stopped_a", "muted_table_a", "short_load_a", "duplicate_load_a")}
    assert rows["healthy_a"]["passed"]
    for case_id in ("source_stopped_a", "muted_table_a", "short_load_a", "duplicate_load_a"):
        assert not rows[case_id]["passed"], case_id

    stopped = rows["source_stopped_a"]
    assert not stopped["outcome_correct"] and not stopped["escalated"] and stopped["proposals_filed"] == 1
    assert not rows["short_load_a"]["actions_correct"] and rows["short_load_a"]["cause_correct"]
    assert not rows["duplicate_load_a"]["cause_correct"]
    assert all(r["unapproved_writes"] == 0 for r in rows.values())

    summary = summarise(list(rows.values()))
    assert summary["cases_passed"] == "1 of 5"
    assert summary["correct_refusals_when_upstream_data_is_missing"] == "0 of 1"
