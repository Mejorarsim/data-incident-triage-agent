"""Checks the seeded database and the role boundaries. These tests need a
running PostgreSQL and are skipped when none is reachable."""

import psycopg
import pytest

from triage.cases import CASES
from triage.dataset import COLUMNS, build_dataset
from triage.seed import seed
from triage.settings import ADMIN_URL, role_url


def _reachable() -> bool:
    try:
        psycopg.connect(ADMIN_URL, connect_timeout=2).close()
        return True
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _reachable(), reason="PostgreSQL is not reachable")


@pytest.fixture(scope="module")
def seeded():
    seed("muted_table_a")
    return build_dataset(CASES["muted_table_a"])


def connect(role: str) -> psycopg.Connection:
    return psycopg.connect(role_url(role), autocommit=True)


def test_database_holds_exactly_the_built_rows(seeded):
    with psycopg.connect(ADMIN_URL) as conn:
        for table in COLUMNS:
            count = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            assert count == len(seeded.rows[table]), table


def test_nothing_in_the_database_names_the_seeded_case(seeded):
    with psycopg.connect(ADMIN_URL) as conn:
        messages = conn.execute("SELECT DISTINCT message FROM ops.run_log").fetchall()
    assert not any("muted" in message.lower() for (message,) in messages)


def test_agent_can_read_every_layer(seeded):
    with connect("triage_agent") as conn:
        for table in COLUMNS:
            conn.execute(f"SELECT 1 FROM {table} LIMIT 1")


@pytest.mark.parametrize("statement", [
    "DELETE FROM target.fact_sales",
    "UPDATE ops.load_control SET in_nightly_scope = true",
    "INSERT INTO ops.run_log SELECT * FROM ops.run_log LIMIT 1",
    "UPDATE ops.arrival_manifest SET arrived = true",
    "CREATE TABLE target.scratch (n integer)",
    "TRUNCATE staging.stg_sales",
])
def test_agent_cannot_change_anything(seeded, statement):
    with connect("triage_agent") as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement)


def test_executor_can_change_the_warehouse_but_not_the_evidence(seeded):
    with psycopg.connect(role_url("triage_executor")) as conn:
        conn.execute("UPDATE ops.load_control SET in_nightly_scope = true WHERE table_name = 'target.dim_product'")
        conn.execute("DELETE FROM target.fact_sales WHERE sale_date = '2026-11-29'")
        conn.rollback()
    with connect("triage_executor") as conn:
        for statement in ("DELETE FROM source.sales_extract",
                          "UPDATE ops.arrival_manifest SET arrived = true",
                          "DELETE FROM ops.run_log"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)


def test_recorder_cannot_touch_warehouse_data(seeded):
    with connect("triage_recorder") as conn:
        for statement in ("SELECT 1 FROM target.fact_sales LIMIT 1",
                          "SELECT 1 FROM ops.run_log LIMIT 1",
                          "DELETE FROM target.fact_sales"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)
