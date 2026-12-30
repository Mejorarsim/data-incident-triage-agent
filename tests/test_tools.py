"""Checks that the read tools show the evidence each case is built around.
These tests need a running PostgreSQL and are skipped when none is reachable."""

import json

import psycopg
import pytest

from triage.cases import CASES, LAST_FILE_DATE, file_date
from triage.seed import seed
from triage.settings import ADMIN_URL
from triage.tools import MAX_SAMPLE, TOOLS, connect_agent, run_tool, tool_schemas


def _reachable() -> bool:
    try:
        psycopg.connect(ADMIN_URL, connect_timeout=2).close()
        return True
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _reachable(), reason="PostgreSQL is not reachable")

PRODUCTS, SALES = "target.dim_product", "target.fact_sales"
FULL = {"date_from": file_date(30).isoformat(), "date_to": LAST_FILE_DATE.isoformat()}
_seeded = {"case": None}


@pytest.fixture
def call():
    """Returns call(case_id, tool, **arguments) -> result, seeding only when the case changes."""
    conn = connect_agent()

    def _call(case_id, tool, **arguments):
        if _seeded["case"] != case_id:
            seed(case_id)
            _seeded["case"] = case_id
        out = run_tool(conn, tool, arguments)
        assert out["ok"], out
        json.dumps(out)
        return out["result"]

    yield _call
    conn.close()


def iso(offsets):
    return [file_date(o).isoformat() for o in sorted(offsets, reverse=True)]


def days_from(offset):
    return iso(range(1, offset + 1))


# ----------------------------------------------------------------- healthy
@pytest.mark.parametrize("case_id", ["healthy_a", "healthy_b"])
def test_healthy_case_shows_nothing_wrong(call, case_id):
    assert call(case_id, "get_load_scope")["tables_out_of_nightly_scope"] == []
    assert all(not t["load_is_overdue"] and t["days_since_rows_arrived"] == 0
               for t in call(case_id, "check_freshness")["tables"])
    assert call(case_id, "sample_unknown_keys", **FULL)["unknown_sales_total"] == 0
    for feed in ("products", "stores", "sales"):
        arrivals = call(case_id, "check_arrivals", feed=feed, **FULL)
        assert arrivals["missing_dates"] == [] and arrivals["late_dates"] == []
    for table in (PRODUCTS, "target.dim_store", SALES):
        counts = call(case_id, "count_rows", table_name=table, **FULL)
        assert not counts["dates_where_staging_is_short"] and not counts["dates_where_target_is_short"]
        assert not counts["dates_with_duplicates_in_target"]
        runs = call(case_id, "list_runs", table_name=table, **FULL)
        assert runs["statuses"] == ["Succeeded"] and runs["run_count"] == 30
        assert not runs["dates_with_no_run"] and not runs["dates_with_more_than_one_run"]


# ------------------------------------------------------------- muted table
@pytest.mark.parametrize("case_id", ["muted_table_a", "muted_table_b"])
def test_muted_table_evidence(call, case_id):
    start = CASES[case_id].params["start"]
    missed = days_from(start)
    assert call(case_id, "get_load_scope")["tables_out_of_nightly_scope"] == [PRODUCTS]
    assert call(case_id, "list_runs", table_name=PRODUCTS, **FULL)["dates_with_no_run"] == missed
    fresh = {t["table_name"]: t for t in call(case_id, "check_freshness")["tables"]}
    assert fresh[PRODUCTS]["load_is_overdue"] and fresh[PRODUCTS]["days_since_rows_arrived"] == start
    assert not fresh[SALES]["load_is_overdue"]
    assert call(case_id, "check_arrivals", feed="products", **FULL)["missing_dates"] == []
    counts = call(case_id, "count_rows", table_name=PRODUCTS, **FULL)
    assert counts["dates_where_staging_is_short"] == missed and counts["dates_with_no_source_rows"] == []
    unknown = call(case_id, "sample_unknown_keys", **FULL)
    totals = unknown["products_behind_the_unknown_sales"]
    assert totals["products"] > 0
    assert totals["products_in_source_files"] == totals["products"] and totals["products_in_dimension_now"] == 0
    assert min(unknown["dates_with_unknown_sales"]) == file_date(start).isoformat()


# ---------------------------------------------------------- source stopped
def test_sales_source_stopped_evidence(call):
    case_id, missed = "source_stopped_a", days_from(5)
    assert call(case_id, "check_arrivals", feed="sales", **FULL)["missing_dates"] == missed
    counts = call(case_id, "count_rows", table_name=SALES, **FULL)
    assert counts["dates_with_no_source_rows"] == missed
    assert not counts["dates_where_target_is_short"] and not counts["dates_where_staging_is_short"]
    runs = call(case_id, "list_runs", table_name=SALES, **FULL)
    assert runs["statuses"] == ["Succeeded"] and runs["dates_with_zero_rows_read"] == missed
    sales = {t["table_name"]: t for t in call(case_id, "check_freshness")["tables"]}[SALES]
    assert not sales["load_is_overdue"] and sales["days_since_rows_arrived"] == 5
    assert call(case_id, "get_load_scope")["tables_out_of_nightly_scope"] == []


def test_products_source_stopped_evidence(call):
    case_id, missed = "source_stopped_b", days_from(9)
    assert call(case_id, "check_arrivals", feed="products", **FULL)["missing_dates"] == missed
    totals = call(case_id, "sample_unknown_keys", **FULL)["products_behind_the_unknown_sales"]
    assert totals["products"] > 0 and totals["products_in_source_files"] == 0
    assert totals["products_in_dimension_now"] == 0
    assert call(case_id, "get_load_scope")["tables_out_of_nightly_scope"] == []


# -------------------------------------------------------------- short load
@pytest.mark.parametrize("case_id", ["short_load_a", "short_load_b"])
def test_short_load_evidence(call, case_id):
    params = CASES[case_id].params
    day = iso(params["offsets"])
    counts = call(case_id, "count_rows", table_name=SALES, **FULL)
    assert counts["dates_where_target_is_short"] == day
    assert counts["dates_where_staging_is_short"] == (day if params["where"] == "staging" else [])
    runs = call(case_id, "list_runs", table_name=SALES, **FULL)
    assert runs["statuses"] == ["Succeeded"] and runs["dates_with_rows_skipped"] == day
    assert call(case_id, "check_arrivals", feed="sales", **FULL)["missing_dates"] == []


# ---------------------------------------------------------- late dimension
@pytest.mark.parametrize("case_id", ["late_dimension_a", "late_dimension_b"])
def test_late_dimension_evidence(call, case_id):
    days = iso(CASES[case_id].params["offsets"])
    arrivals = call(case_id, "check_arrivals", feed="products", **FULL)
    assert arrivals["late_dates"] == days and arrivals["missing_dates"] == []
    unknown = call(case_id, "sample_unknown_keys", **FULL)
    assert unknown["dates_with_unknown_sales"] == days
    totals = unknown["products_behind_the_unknown_sales"]
    assert totals["products_in_dimension_now"] == totals["products"] == totals["products_in_source_files"]
    for product in unknown["top_products"]:
        assert product["dimension_loaded_at"] > product["first_sale_loaded_at"]
    assert call(case_id, "get_load_scope")["tables_out_of_nightly_scope"] == []


# ---------------------------------------------------------- duplicate load
@pytest.mark.parametrize("case_id", ["duplicate_load_a", "duplicate_load_b"])
def test_duplicate_load_evidence(call, case_id):
    days = iso(CASES[case_id].params["offsets"])
    counts = call(case_id, "count_rows", table_name=SALES, **FULL)
    assert counts["dates_with_duplicates_in_target"] == days and not counts["dates_where_target_is_short"]
    for day in counts["days"]:
        if day["file_date"] in days:
            assert day["target_rows"] == 2 * day["source_rows"]
    assert call(case_id, "list_runs", table_name=SALES, **FULL)["dates_with_more_than_one_run"] == days


# ----------------------------------------------------------------- refusals
@pytest.fixture
def agent():
    if _seeded["case"] is None:
        seed("healthy_a")
        _seeded["case"] = "healthy_a"
    conn = connect_agent()
    yield conn
    conn.close()


@pytest.mark.parametrize("tool, arguments, expected", [
    ("drop_everything", {}, "Unknown tool"),
    ("list_runs", {"table_name": "target.fact_sales; DROP TABLE target.fact_sales"}, "Unknown table"),
    ("list_runs", {"table_name": "ops.run_log"}, "Unknown table"),
    ("list_runs", {}, "table_name"),
    ("count_rows", {"table_name": "target.fact_sales", "date_from": "2026-01-01", "date_to": "2026-11-29"}, "longer than"),
    ("count_rows", {"table_name": "target.fact_sales", "date_from": "2026-11-20", "date_to": "2026-11-10"}, "after date_to"),
    ("check_arrivals", {"feed": "payroll"}, "Invalid input"),
    ("check_arrivals", {"feed": "sales", "date_from": "yesterday"}, "Invalid input"),
    ("sample_unknown_keys", {"limit": MAX_SAMPLE + 1}, "Invalid input"),
    ("get_load_scope", {"sql": "SELECT 1"}, "Invalid input"),
])
def test_bad_calls_are_refused_with_a_reason(agent, tool, arguments, expected):
    out = run_tool(agent, tool, arguments)
    assert out["ok"] is False and expected in out["error"]


def test_tools_run_as_the_read_only_role(agent):
    assert agent.execute("SELECT current_user AS who").fetchone()["who"] == "triage_agent"
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        agent.execute("DELETE FROM target.fact_sales")


def test_window_defaults_to_the_last_fourteen_file_dates(agent):
    out = run_tool(agent, "check_arrivals", {"feed": "sales"})
    assert out["result"]["window"] == [file_date(14).isoformat(), LAST_FILE_DATE.isoformat()]
    assert out["result"]["files_expected"] == 14


def test_every_tool_has_a_schema_the_model_can_call():
    schemas = tool_schemas()
    assert [s["function"]["name"] for s in schemas] == list(TOOLS)
    assert len(schemas) == 6
    json.dumps(schemas)
