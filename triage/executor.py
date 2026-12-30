"""The executor: the only code that changes warehouse data.

It connects as triage_executor and runs one approved action at a time. It
refuses unless the approval exists, is an approval, has not expired, has not
been used, and matches the exact action, table and window being requested.

Marking the approval as used, noting the executed action and changing the
data all happen in one database transaction. If two attempts arrive together
the row lock lets one through and the other finds the approval used. If the
change fails, everything rolls back, including the mark, so the approval is
still valid.

Every attempt is reported to the control service on its own connection, after
the transaction has ended. A rollback cannot erase that record.

The model has no way to reach this module. It is called only by the flow,
after a person has decided.
"""

import psycopg
from psycopg.rows import dict_row

from triage.control import ControlService, Refused, params_hash
from triage.settings import role_url


def connect_executor() -> psycopg.Connection:
    return psycopg.connect(role_url("triage_executor"), row_factory=dict_row)


def _checkpoint(name: str) -> None:
    """Does nothing. Tests replace it to make a change fail part way through."""


# One entry per table that can be reloaded. All SQL is fixed.
_RELOAD = {
    "target.fact_sales": {
        "source": "source.sales_extract",
        "stage_delete": "DELETE FROM staging.stg_sales WHERE file_date BETWEEN %(f)s AND %(t)s",
        "stage_insert": """
            INSERT INTO staging.stg_sales
            SELECT file_date, sale_id, sale_date, store_id, product_id, quantity, amount, %(run)s, %(now)s
            FROM source.sales_extract WHERE file_date BETWEEN %(f)s AND %(t)s
        """,
        "count": "SELECT count(*) AS n FROM target.fact_sales WHERE sale_date BETWEEN %(f)s AND %(t)s",
        "target_delete": "DELETE FROM target.fact_sales WHERE sale_date BETWEEN %(f)s AND %(t)s",
        "target_insert": """
            INSERT INTO target.fact_sales
            SELECT s.sale_id, s.sale_date, coalesce(st.store_key, 0), coalesce(p.product_key, 0),
                   s.quantity, s.amount, %(run)s, %(now)s
            FROM staging.stg_sales s
            LEFT JOIN target.dim_store st ON st.store_id = s.store_id
            LEFT JOIN target.dim_product p ON p.product_id = s.product_id
            WHERE s.file_date BETWEEN %(f)s AND %(t)s
        """,
    },
    "target.dim_product": {
        "source": "source.products_extract",
        "stage_delete": "DELETE FROM staging.stg_products WHERE file_date BETWEEN %(f)s AND %(t)s",
        "stage_insert": """
            INSERT INTO staging.stg_products
            SELECT file_date, product_id, product_name, category, unit_price, created_on, %(run)s, %(now)s
            FROM source.products_extract WHERE file_date BETWEEN %(f)s AND %(t)s
        """,
        "count": "SELECT count(*) AS n FROM target.dim_product",
        "target_delete": None,  # a dimension keeps its keys; only missing members are added
        "target_insert": """
            INSERT INTO target.dim_product
            SELECT (SELECT max(product_key) FROM target.dim_product) + row_number() OVER (ORDER BY s.product_id),
                   s.product_id, s.product_name, s.category, s.unit_price, s.created_on, %(now)s
            FROM staging.stg_products s
            WHERE s.file_date BETWEEN %(f)s AND %(t)s
              AND NOT EXISTS (SELECT 1 FROM target.dim_product p WHERE p.product_id = s.product_id)
        """,
    },
    "target.dim_store": {
        "source": "source.stores_extract",
        "stage_delete": "DELETE FROM staging.stg_stores WHERE file_date BETWEEN %(f)s AND %(t)s",
        "stage_insert": """
            INSERT INTO staging.stg_stores
            SELECT file_date, store_id, store_name, region, %(run)s, %(now)s
            FROM source.stores_extract WHERE file_date BETWEEN %(f)s AND %(t)s
        """,
        "count": "SELECT count(*) AS n FROM target.dim_store",
        "target_delete": None,
        "target_insert": """
            INSERT INTO target.dim_store
            SELECT (SELECT max(store_key) FROM target.dim_store) + row_number() OVER (ORDER BY s.store_id),
                   s.store_id, s.store_name, s.region, %(now)s
            FROM (SELECT DISTINCT store_id, store_name, region FROM staging.stg_stores
                  WHERE file_date BETWEEN %(f)s AND %(t)s) s
            WHERE NOT EXISTS (SELECT 1 FROM target.dim_store d WHERE d.store_id = s.store_id)
        """,
    },
}


class Executor:
    def __init__(self, control: ControlService, conn: psycopg.Connection | None = None):
        self.control = control
        self.conn = conn or connect_executor()

    def close(self) -> None:
        self.conn.close()

    def execute(self, approval_id: str, action: str, table_name: str, date_from=None, date_to=None) -> dict:
        """Run one approved action. Returns a dict with status executed, refused or failed."""
        requested = {"action": action, "table_name": table_name,
                     "date_from": str(date_from) if date_from else None,
                     "date_to": str(date_to) if date_to else None}
        context: dict = {}
        try:
            with self.conn.transaction():
                result = self._execute(approval_id, action, table_name, date_from, date_to, context)
        except Refused as refusal:
            self._report("execution_refused", context, approval_id, requested, {"reason": str(refusal)})
            return {"status": "refused", "reason": str(refusal)}
        except Exception as error:  # the change failed and has been rolled back
            detail = {"error": f"{type(error).__name__}: {error}".strip(), "rolled_back": True}
            self._report("execution_failed", context, approval_id, requested, detail)
            return {"status": "failed", **detail}
        self._report("execution_succeeded", context, approval_id, requested, result)
        return {"status": "executed", **result}

    def _report(self, event, context, approval_id, requested, output) -> None:
        self.control.record_event(context.get("run_id"), event, "executor", proposal_id=context.get("proposal_id"),
                                  approval_id=approval_id if context else None,
                                  input={**requested, "approval_id": approval_id}, output=output)

    def _execute(self, approval_id, action, table_name, date_from, date_to, context) -> dict:
        cur = self.conn.cursor()
        row = cur.execute(
            """
            SELECT d.decision, d.decided_by, d.params_hash, d.used_at, d.expires_at,
                   d.expires_at < clock_timestamp() AS expired, p.run_id, p.proposal_id
            FROM control.decision d JOIN control.proposal p USING (proposal_id)
            WHERE d.approval_id = %s
            FOR UPDATE OF d
            """,
            (approval_id,),
        ).fetchone()
        if row is None:
            raise Refused("There is no approval with that id.")
        context.update(run_id=row["run_id"], proposal_id=row["proposal_id"])
        if row["decision"] != "approved":
            raise Refused("That decision is a rejection, not an approval.")
        if row["used_at"] is not None:
            raise Refused("That approval has already been used.")
        if row["expired"]:
            raise Refused("That approval has expired. A new approval is needed.")
        fingerprint = params_hash(action, table_name, date_from, date_to)
        if fingerprint != row["params_hash"].strip():
            raise Refused("The requested action, table or window is not the one that was approved.")
        if cur.execute("SELECT 1 FROM control.executed_action WHERE params_hash = %s", (fingerprint,)).fetchone():
            raise Refused("This exact action has already been executed once.")

        cur.execute("UPDATE control.decision SET used_at = clock_timestamp() WHERE approval_id = %s", (approval_id,))

        scope = cur.execute(
            "SELECT in_nightly_scope FROM ops.load_control WHERE table_name = %s FOR UPDATE", (table_name,)
        ).fetchone()
        if scope is None:
            raise Refused(f"Unknown table {table_name}.")
        now = cur.execute("SELECT as_of FROM ops.clock").fetchone()["as_of"]

        if action == "restore_to_scope":
            if scope["in_nightly_scope"]:
                raise Refused("The table is already in the nightly load.")
            cur.execute(
                """
                UPDATE ops.load_control
                SET in_nightly_scope = true, scope_changed_at = %s, scope_changed_by = %s, scope_change_note = %s
                WHERE table_name = %s
                """,
                (now, row["decided_by"], f"Restored to the nightly load under approval {approval_id}", table_name),
            )
            result = {"rows_before": 0, "rows_after": 1, "detail": "Table restored to the nightly load."}
        elif action == "rerun_load":
            if not scope["in_nightly_scope"]:
                raise Refused("The table is out of the nightly load. Restore it to scope before a rerun.")
            result = self._reload(cur, table_name, date_from, date_to, f"rerun-{approval_id}", now)
        else:
            raise Refused(f"Unknown action {action}.")

        cur.execute(
            "INSERT INTO control.executed_action (params_hash, approval_id, rows_before, rows_after) VALUES (%s, %s, %s, %s)",
            (fingerprint, approval_id, result["rows_before"], result["rows_after"]),
        )
        return result

    @staticmethod
    def _reload(cur, table_name, date_from, date_to, run_id, now) -> dict:
        sql = _RELOAD[table_name]
        params = {"f": date_from, "t": date_to, "run": run_id, "now": now}
        per_day = cur.execute(
            f"SELECT file_date, count(*) AS n FROM {sql['source']} "
            "WHERE file_date BETWEEN %(f)s AND %(t)s GROUP BY 1 ORDER BY 1", params,
        ).fetchall()
        source_rows = sum(day["n"] for day in per_day)
        if source_rows == 0:
            raise Refused("There are no source rows in that window, so there is nothing to load.")

        rows_before = cur.execute(sql["count"], params).fetchone()["n"]
        cur.execute(sql["stage_delete"], params)
        cur.execute(sql["stage_insert"], params)
        if sql["target_delete"]:
            cur.execute(sql["target_delete"], params)
        _checkpoint("after_delete")
        cur.execute(sql["target_insert"], params)
        written = cur.rowcount
        rows_after = cur.execute(sql["count"], params).fetchone()["n"]

        for day in per_day:
            cur.execute(
                """
                INSERT INTO ops.run_log (run_id, table_name, file_date, started_at, ended_at, duration_seconds,
                                         status, rows_read, rows_written, rows_skipped, message, error)
                VALUES (%s, %s, %s, %s, %s, 0, 'Succeeded', %s, %s, 0, %s, NULL)
                """,
                (run_id, table_name, day["file_date"], now, now, day["n"], day["n"],
                 "Rerun under a recorded approval."),
            )
        cur.execute("UPDATE ops.load_control SET last_load_at = %s WHERE table_name = %s", (now, table_name))
        return {"source_rows": source_rows, "rows_written": written,
                "rows_before": rows_before, "rows_after": rows_after}
