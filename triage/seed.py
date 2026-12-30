"""Rebuilds the synthetic warehouse in PostgreSQL for one case.

    python -m triage.seed --list
    python -m triage.seed healthy_a
    python -m triage.seed muted_table_a

Connects as the database owner. This is the only code that does. The agent,
the executor and the control service each use their own restricted role.
"""

import argparse
from pathlib import Path

import psycopg
from psycopg import sql

from triage.cases import CASES
from triage.dataset import COLUMNS, Dataset, build_dataset
from triage.settings import ADMIN_URL, ROLE_PASSWORDS

DB_DIR = Path(__file__).resolve().parent.parent / "db"


def write_dataset(conn: psycopg.Connection, data: Dataset) -> dict[str, int]:
    counts = {}
    with conn.cursor() as cur:
        cur.execute((DB_DIR / "schema.sql").read_text())
        for table, columns in COLUMNS.items():
            schema, name = table.split(".")
            statement = sql.SQL("COPY {} ({}) FROM STDIN").format(
                sql.Identifier(schema, name),
                sql.SQL(", ").join(map(sql.Identifier, columns)),
            )
            with cur.copy(statement) as copy:
                for row in data.rows[table]:
                    copy.write_row(row)
            counts[table] = len(data.rows[table])
        cur.execute((DB_DIR / "control.sql").read_text())
        cur.execute((DB_DIR / "roles.sql").read_text())
        for role, password in ROLE_PASSWORDS.items():
            cur.execute(
                sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password))
            )
    conn.commit()
    return counts


def seed(case_id: str, admin_url: str = ADMIN_URL) -> dict[str, int]:
    data = build_dataset(CASES[case_id])
    with psycopg.connect(admin_url) as conn:
        return write_dataset(conn, data)


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the synthetic warehouse with one case.")
    parser.add_argument("case_id", nargs="?", help="case to seed")
    parser.add_argument("--list", action="store_true", help="list the cases and exit")
    args = parser.parse_args()

    if args.list or not args.case_id:
        for case in CASES.values():
            print(f"{case.case_id:20} {case.symptom}")
        return
    if args.case_id not in CASES:
        parser.error(f"unknown case {args.case_id!r}. Use --list to see the cases.")

    counts = seed(args.case_id)
    print(f"Seeded {args.case_id}")
    for table, count in counts.items():
        print(f"  {table:26} {count:>6}")


if __name__ == "__main__":
    main()
