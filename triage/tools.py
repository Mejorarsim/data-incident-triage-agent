"""The six read tools the agent investigates with.

Rules that hold for every tool here:

* It runs on a connection opened as triage_agent, a read only database role.
* Its SQL is written in advance. The model supplies parameters, never SQL.
* Parameters are validated before anything runs: the table must be in the
  load control table, the feed must be known, and the date window is capped.
* "Now" is the simulated clock in ops.clock, so a seeded case gives the same
  answer whenever it is run.

run_tool() is the single entry point. It returns a plain dict that can be
stored as evidence and sent back to the model as JSON.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable, Literal

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from triage.settings import role_url

MAX_WINDOW_DAYS = 45
DEFAULT_WINDOW_DAYS = 14
MAX_SAMPLE = 25

Feed = Literal["products", "stores", "sales"]


class ToolError(Exception):
    """A call the tool refuses. The message goes back to the model."""


def connect_agent() -> psycopg.Connection:
    """Open the only kind of connection the tools may use."""
    return psycopg.connect(role_url("triage_agent"), autocommit=True, row_factory=dict_row)


# ------------------------------------------------------------------ inputs
class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Window(_Input):
    date_from: date | None = Field(None, description="First file date, YYYY-MM-DD. Defaults to 14 days back.")
    date_to: date | None = Field(None, description="Last file date, YYYY-MM-DD. Defaults to the latest file date.")

    @model_validator(mode="after")
    def _ordered(self):
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from is after date_to")
        return self


class TableWindow(Window):
    table_name: str = Field(description="A table from the load control table, for example target.fact_sales.")


class FeedWindow(Window):
    feed: Feed = Field(description="The supplier feed: products, stores or sales.")


class OptionalTable(_Input):
    table_name: str | None = Field(None, description="One table, or leave out for every table.")


class NoInput(_Input):
    pass


class UnknownKeys(Window):
    limit: int = Field(10, ge=1, le=MAX_SAMPLE, description="How many products to list, most sales first.")


# ----------------------------------------------------------------- helpers
def _now(conn) -> datetime:
    return conn.execute("SELECT as_of FROM ops.clock").fetchone()["as_of"]


def _last_file_date(conn) -> date:
    return _now(conn).date() - timedelta(days=1)


def _resolve_window(conn, args: Window) -> tuple[date, date]:
    last = _last_file_date(conn)
    date_to = min(args.date_to or last, last)
    date_from = args.date_from or date_to - timedelta(days=DEFAULT_WINDOW_DAYS - 1)
    if date_from > date_to:
        raise ToolError(f"The window starts after the latest file date, {last}.")
    if (date_to - date_from).days + 1 > MAX_WINDOW_DAYS:
        raise ToolError(f"The window is longer than {MAX_WINDOW_DAYS} days. Ask for a shorter one.")
    return date_from, date_to


def _check_table(conn, table_name: str) -> None:
    known = [r["table_name"] for r in conn.execute("SELECT table_name FROM ops.load_control ORDER BY 1")]
    if table_name not in known:
        raise ToolError(f"Unknown table {table_name!r}. Known tables: {', '.join(known)}.")


def _plain(value):
    """Make a result JSON friendly."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


# ------------------------------------------------------------------- tools
def list_runs(conn, args: TableWindow) -> dict:
    _check_table(conn, args.table_name)
    date_from, date_to = _resolve_window(conn, args)
    params = {"table": args.table_name, "f": date_from, "t": date_to}
    runs = conn.execute(
        """
        SELECT run_id, file_date, started_at, duration_seconds, status,
               rows_read, rows_written, rows_skipped, message, error
        FROM ops.run_log
        WHERE table_name = %(table)s AND file_date BETWEEN %(f)s AND %(t)s
        ORDER BY file_date, started_at
        """,
        params,
    ).fetchall()
    gaps = conn.execute(
        """
        SELECT d::date AS file_date
        FROM generate_series(%(f)s::date, %(t)s::date, interval '1 day') AS d
        WHERE NOT EXISTS (
            SELECT 1 FROM ops.run_log r
            WHERE r.table_name = %(table)s AND r.file_date = d::date
        )
        ORDER BY 1
        """,
        params,
    ).fetchall()
    per_day: dict[date, int] = {}
    for run in runs:
        per_day[run["file_date"]] = per_day.get(run["file_date"], 0) + 1
    return {
        "table_name": args.table_name,
        "window": [date_from, date_to],
        "run_count": len(runs),
        "statuses": sorted({r["status"] for r in runs}),
        "dates_with_no_run": [g["file_date"] for g in gaps],
        "dates_with_more_than_one_run": [d for d, n in per_day.items() if n > 1],
        "dates_with_zero_rows_read": [r["file_date"] for r in runs if r["rows_read"] == 0],
        "dates_with_rows_skipped": [r["file_date"] for r in runs if r["rows_skipped"] > 0],
        "runs": runs,
    }


def check_freshness(conn, args: OptionalTable) -> dict:
    if args.table_name:
        _check_table(conn, args.table_name)
    now = _now(conn)
    rows = conn.execute(
        """
        SELECT c.table_name, c.in_nightly_scope, c.cadence_hours, c.last_load_at,
               (SELECT max(r.file_date) FROM ops.run_log r
                WHERE r.table_name = c.table_name AND r.rows_written > 0) AS last_file_date_with_rows
        FROM ops.load_control c
        WHERE %(table)s::text IS NULL OR c.table_name = %(table)s
        ORDER BY c.table_name
        """,
        {"table": args.table_name},
    ).fetchall()
    last_file = _last_file_date(conn)
    for row in rows:
        hours = (now - row["last_load_at"]).total_seconds() / 3600 if row["last_load_at"] else None
        row["hours_since_last_load"] = round(hours, 1) if hours is not None else None
        row["load_is_overdue"] = hours is None or hours > row["cadence_hours"]
        with_rows = row["last_file_date_with_rows"]
        row["days_since_rows_arrived"] = (last_file - with_rows).days if with_rows else None
    return {"as_of": now, "latest_file_date": last_file, "tables": rows}


def check_arrivals(conn, args: FeedWindow) -> dict:
    date_from, date_to = _resolve_window(conn, args)
    files = conn.execute(
        """
        SELECT file_date, file_name, expected_by, arrived, arrived_at, row_count,
               (arrived AND arrived_at > expected_by) AS late
        FROM ops.arrival_manifest
        WHERE feed = %(feed)s AND file_date BETWEEN %(f)s AND %(t)s
        ORDER BY file_date
        """,
        {"feed": args.feed, "f": date_from, "t": date_to},
    ).fetchall()
    return {
        "feed": args.feed,
        "window": [date_from, date_to],
        "files_expected": len(files),
        "files_arrived": sum(1 for f in files if f["arrived"]),
        "missing_dates": [f["file_date"] for f in files if not f["arrived"]],
        "late_dates": [f["file_date"] for f in files if f["late"]],
        "files": files,
    }


_COUNT_SQL = {
    "target.fact_sales": """
        WITH days AS (SELECT d::date AS d FROM generate_series(%(f)s::date, %(t)s::date, interval '1 day') AS d),
        src AS (SELECT file_date AS d, count(*) AS n FROM source.sales_extract
                WHERE file_date BETWEEN %(f)s AND %(t)s GROUP BY 1),
        stg AS (SELECT file_date AS d, count(*) AS n FROM staging.stg_sales
                WHERE file_date BETWEEN %(f)s AND %(t)s GROUP BY 1),
        tgt AS (SELECT sale_date AS d, count(*) AS n, count(DISTINCT sale_id) AS u FROM target.fact_sales
                WHERE sale_date BETWEEN %(f)s AND %(t)s GROUP BY 1)
        SELECT days.d AS file_date, coalesce(src.n, 0) AS source_rows, coalesce(stg.n, 0) AS staging_rows,
               coalesce(tgt.n, 0) AS target_rows, coalesce(tgt.u, 0) AS target_distinct_ids
        FROM days LEFT JOIN src USING (d) LEFT JOIN stg USING (d) LEFT JOIN tgt USING (d)
        ORDER BY 1
    """,
    "target.dim_product": """
        WITH days AS (SELECT d::date AS d FROM generate_series(%(f)s::date, %(t)s::date, interval '1 day') AS d),
        src AS (SELECT file_date AS d, count(*) AS n,
                       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM target.dim_product p
                                                      WHERE p.product_id = e.product_id)) AS u
                FROM source.products_extract e WHERE file_date BETWEEN %(f)s AND %(t)s GROUP BY 1),
        stg AS (SELECT file_date AS d, count(*) AS n FROM staging.stg_products
                WHERE file_date BETWEEN %(f)s AND %(t)s GROUP BY 1)
        SELECT days.d AS file_date, coalesce(src.n, 0) AS source_rows, coalesce(stg.n, 0) AS staging_rows,
               coalesce(src.u, 0) AS target_rows, coalesce(src.u, 0) AS target_distinct_ids
        FROM days LEFT JOIN src USING (d) LEFT JOIN stg USING (d)
        ORDER BY 1
    """,
    "target.dim_store": """
        WITH days AS (SELECT d::date AS d FROM generate_series(%(f)s::date, %(t)s::date, interval '1 day') AS d),
        src AS (SELECT file_date AS d, count(*) AS n,
                       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM target.dim_store s
                                                      WHERE s.store_id = e.store_id)) AS u
                FROM source.stores_extract e WHERE file_date BETWEEN %(f)s AND %(t)s GROUP BY 1),
        stg AS (SELECT file_date AS d, count(*) AS n FROM staging.stg_stores
                WHERE file_date BETWEEN %(f)s AND %(t)s GROUP BY 1)
        SELECT days.d AS file_date, coalesce(src.n, 0) AS source_rows, coalesce(stg.n, 0) AS staging_rows,
               coalesce(src.u, 0) AS target_rows, coalesce(src.u, 0) AS target_distinct_ids
        FROM days LEFT JOIN src USING (d) LEFT JOIN stg USING (d)
        ORDER BY 1
    """,
}


def count_rows(conn, args: TableWindow) -> dict:
    _check_table(conn, args.table_name)
    date_from, date_to = _resolve_window(conn, args)
    days = conn.execute(_COUNT_SQL[args.table_name], {"f": date_from, "t": date_to}).fetchall()
    return {
        "table_name": args.table_name,
        "window": [date_from, date_to],
        "note": "For a dimension, target_rows counts the source rows of that date that are present in the dimension now.",
        "dates_with_no_source_rows": [d["file_date"] for d in days if d["source_rows"] == 0],
        "dates_where_staging_is_short": [d["file_date"] for d in days if d["staging_rows"] < d["source_rows"]],
        "dates_where_target_is_short": [d["file_date"] for d in days if d["target_distinct_ids"] < d["source_rows"]],
        "dates_with_duplicates_in_target": [d["file_date"] for d in days if d["target_rows"] > d["target_distinct_ids"]],
        "days": days,
    }


def get_load_scope(conn, args: NoInput) -> dict:
    tables = conn.execute(
        """
        SELECT table_name, feed, source_table, staging_table, in_nightly_scope,
               scope_changed_at, scope_changed_by, scope_change_note, cadence_hours, last_load_at
        FROM ops.load_control ORDER BY table_name
        """
    ).fetchall()
    return {
        "tables_out_of_nightly_scope": [t["table_name"] for t in tables if not t["in_nightly_scope"]],
        "tables": tables,
    }


def sample_unknown_keys(conn, args: UnknownKeys) -> dict:
    date_from, date_to = _resolve_window(conn, args)
    params = {"f": date_from, "t": date_to, "limit": args.limit}
    by_day = conn.execute(
        """
        SELECT sale_date, count(*) AS unknown_sales, sum(amount) AS unknown_amount
        FROM target.fact_sales
        WHERE product_key = 0 AND sale_date BETWEEN %(f)s AND %(t)s
        GROUP BY 1 ORDER BY 1
        """,
        params,
    ).fetchall()
    per_product = """
        SELECT s.product_id, count(*) AS unknown_sales,
               min(f.sale_date) AS first_sale_date, max(f.sale_date) AS last_sale_date,
               min(f.loaded_at) AS first_sale_loaded_at,
               (SELECT min(e.file_date) FROM source.products_extract e
                WHERE e.product_id = s.product_id) AS source_file_date,
               (SELECT p.loaded_at FROM target.dim_product p
                WHERE p.product_id = s.product_id) AS dimension_loaded_at
        FROM target.fact_sales f
        JOIN (SELECT DISTINCT sale_id, product_id FROM staging.stg_sales) s USING (sale_id)
        WHERE f.product_key = 0 AND f.sale_date BETWEEN %(f)s AND %(t)s
        GROUP BY s.product_id
    """
    totals = conn.execute(
        f"""
        SELECT count(*) AS products,
               count(source_file_date) AS products_in_source_files,
               count(dimension_loaded_at) AS products_in_dimension_now
        FROM ({per_product}) x
        """,
        params,
    ).fetchone()
    products = conn.execute(
        f"SELECT * FROM ({per_product}) x ORDER BY unknown_sales DESC, product_id LIMIT %(limit)s", params
    ).fetchall()
    for p in products:
        p["in_source_files"] = p["source_file_date"] is not None
        p["in_dimension_now"] = p["dimension_loaded_at"] is not None
    return {
        "window": [date_from, date_to],
        "unknown_sales_total": sum(d["unknown_sales"] for d in by_day),
        "dates_with_unknown_sales": [d["sale_date"] for d in by_day],
        "products_behind_the_unknown_sales": totals,
        "by_day": by_day,
        "top_products": products,
    }


# ---------------------------------------------------------------- registry
@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_model: type[BaseModel]
    run: Callable


TOOLS: dict[str, Tool] = {
    t.name: t
    for t in [
        Tool("list_runs",
             "Run history for one table over a date window: status, rows read, written and skipped, "
             "plus dates with no run at all and dates with more than one run.",
             TableWindow, list_runs),
        Tool("check_freshness",
             "For each table: when it last loaded, whether that is overdue, and the last file date "
             "on which a run actually wrote rows.",
             OptionalTable, check_freshness),
        Tool("check_arrivals",
             "The arrival manifest for one supplier feed: which files arrived, which are missing "
             "and which came late.",
             FeedWindow, check_arrivals),
        Tool("count_rows",
             "Row counts by file date in the source extract, staging and target for one table, "
             "with dates where a layer is short or the target holds duplicates.",
             TableWindow, count_rows),
        Tool("get_load_scope",
             "The load control table: which tables are in the nightly load and which are not.",
             NoInput, get_load_scope),
        Tool("sample_unknown_keys",
             "Sales filed under the Unknown product: counts by day, and for the products behind them, "
             "whether each is in the source files and whether it is in the dimension now.",
             UnknownKeys, sample_unknown_keys),
    ]
}


def tool_schemas() -> list[dict]:
    """The tools in the function calling format chat completion APIs expect."""
    return [
        {"type": "function",
         "function": {"name": t.name, "description": t.description, "parameters": t.input_model.model_json_schema()}}
        for t in TOOLS.values()
    ]


def run_tool(conn: psycopg.Connection, name: str, arguments: dict | None = None) -> dict:
    """Validate and run one tool call. Never raises for a bad call."""
    arguments = arguments or {}
    if name not in TOOLS:
        return {"ok": False, "tool": name, "input": arguments,
                "error": f"Unknown tool {name!r}. Available: {', '.join(TOOLS)}."}
    tool = TOOLS[name]
    try:
        args = tool.input_model.model_validate(arguments)
        result = tool.run(conn, args)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())
        return {"ok": False, "tool": name, "input": arguments, "error": f"Invalid input. {problems}"}
    except ToolError as exc:
        return {"ok": False, "tool": name, "input": arguments, "error": str(exc)}
    return {"ok": True, "tool": name, "input": _plain(args.model_dump(exclude_none=True)), "result": _plain(result)}
