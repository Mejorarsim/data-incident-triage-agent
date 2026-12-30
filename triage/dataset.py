"""Builds the synthetic warehouse for one case, in memory.

The builder walks thirty file dates and plays the nightly load for each one:
products, then stores, then sales. A case changes how some of those nights go.
The result is plain rows per table, so the logic can be tested without a
database. seed.py writes the rows to PostgreSQL.

Every incident here leaves the run log green. That is the point: the load
reports success and the data is still wrong.
"""

import random
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from triage.cases import AS_OF, DAYS, Case, file_date

INITIAL_PRODUCTS = 150
NEW_PRODUCTS_PER_DAY = 3
STORES = 20
SALES_PER_DAY = (220, 280)
NEW_PRODUCT_SHARE = 0.12  # share of each day's sales that go to recent launches

CATEGORIES = ["Bakery", "Chilled", "Frozen", "Grocery", "Household", "Produce", "Toys", "Stationery"]
REGIONS = ["North", "South", "East", "West"]

PRODUCTS, STORES_T, SALES = "target.dim_product", "target.dim_store", "target.fact_sales"

OK_MESSAGE = "Load completed."
NO_FILE_MESSAGE = "No file found for this date. Nothing to load."
LATE_MESSAGE = "Late file picked up by the next nightly run."
RERUN_MESSAGE = "Manual rerun requested by operations."

COLUMNS = {
    "source.products_extract": ["file_date", "product_id", "product_name", "category", "unit_price", "created_on"],
    "source.stores_extract": ["file_date", "store_id", "store_name", "region"],
    "source.sales_extract": ["file_date", "sale_id", "sale_date", "store_id", "product_id", "quantity", "amount"],
    "staging.stg_products": ["file_date", "product_id", "product_name", "category", "unit_price", "created_on", "run_id", "loaded_at"],
    "staging.stg_stores": ["file_date", "store_id", "store_name", "region", "run_id", "loaded_at"],
    "staging.stg_sales": ["file_date", "sale_id", "sale_date", "store_id", "product_id", "quantity", "amount", "run_id", "loaded_at"],
    "target.dim_product": ["product_key", "product_id", "product_name", "category", "unit_price", "created_on", "loaded_at"],
    "target.dim_store": ["store_key", "store_id", "store_name", "region", "loaded_at"],
    "target.fact_sales": ["sale_id", "sale_date", "store_key", "product_key", "quantity", "amount", "run_id", "loaded_at"],
    "ops.arrival_manifest": ["feed", "file_date", "file_name", "expected_by", "arrived", "arrived_at", "row_count"],
    "ops.load_control": ["table_name", "feed", "source_table", "staging_table", "in_nightly_scope", "scope_changed_at", "scope_changed_by", "scope_change_note", "cadence_hours", "last_load_at"],
    "ops.run_log": ["run_id", "table_name", "file_date", "started_at", "ended_at", "duration_seconds", "status", "rows_read", "rows_written", "rows_skipped", "message", "error"],
    "ops.clock": ["as_of"],
}


@dataclass
class Dataset:
    case_id: str
    rows: dict[str, list[tuple]] = field(default_factory=lambda: {name: [] for name in COLUMNS})

    def add(self, table: str, row: tuple) -> None:
        self.rows[table].append(row)

    def column(self, table: str, name: str) -> list:
        index = COLUMNS[table].index(name)
        return [row[index] for row in self.rows[table]]

    def dicts(self, table: str) -> list[dict]:
        return [dict(zip(COLUMNS[table], row)) for row in self.rows[table]]


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute))


def build_dataset(case: Case) -> Dataset:
    rng = random.Random(case.seed)
    kind, params = case.kind, case.params
    data = Dataset(case.case_id)
    file_dates = [file_date(n) for n in range(DAYS, 0, -1)]

    start = file_date(params["start"]) if "start" in params else None
    special_dates = {file_date(o) for o in params.get("offsets", [])}
    failed_store_dates = {file_date(o) for o in params.get("failed_store_runs", [])}
    planted = params.get("planted")

    muted_table = params.get("table") if kind == "muted_table" else None
    muted_from = start if muted_table == PRODUCTS else None
    sales_muted_from = start if muted_table == SALES else None
    stopped_feed = params.get("feed") if kind == "source_stopped" else None

    catalogue: list[dict] = []          # every product that exists in the real world
    product_keys: dict[str, int] = {}   # what the warehouse dimension knows
    store_keys: dict[str, int] = {}
    last_load: dict[str, datetime | None] = {PRODUCTS: None, STORES_T: None, SALES: None}
    late_product_files: list[tuple[date, list[dict]]] = []
    run_counter: dict[tuple[str, date], int] = {}
    next_sale_id = 1

    data.add(PRODUCTS, (0, "UNKNOWN", "Unknown", "Unknown", Decimal("0.00"), None, _at(file_dates[0], 0)))
    data.add(STORES_T, (0, "UNKNOWN", "Unknown", "Unknown", _at(file_dates[0], 0)))

    stores = [
        {"store_id": f"S{n:03d}", "store_name": f"Store {n:03d}", "region": REGIONS[n % len(REGIONS)]}
        for n in range(1, STORES + 1)
    ]

    def new_product(created_on: date) -> dict:
        number = len(catalogue) + 1
        product = {
            "product_id": f"P{number:05d}",
            "product_name": f"Product {number:05d}",
            "category": rng.choice(CATEGORIES),
            "unit_price": Decimal(rng.randint(50, 1500)) / 100,
            "created_on": created_on,
        }
        catalogue.append(product)
        return product

    def log_run(table: str, day: date, started: datetime, read: int, written: int, message: str,
                error: str | None = None) -> str:
        count = run_counter.get((table, day), 0) + 1
        run_counter[(table, day)] = count
        run_id = f"{table.split('.')[1]}-{day:%Y%m%d}-{count}"
        seconds = 40 + read // 2
        ended = started + timedelta(seconds=seconds)
        status = "Failed" if error else "Succeeded"
        data.add("ops.run_log", (
            run_id, table, day, started, ended, seconds, status, read, written, read - written, message, error,
        ))
        if not error:
            last_load[table] = ended
        return run_id

    def manifest(feed: str, day: date, arrived_at: datetime | None, count: int | None) -> None:
        name = f"{feed}_{day:%Y%m%d}.csv"
        data.add("ops.arrival_manifest", (feed, day, name, _at(day, 23, 30), arrived_at is not None, arrived_at, count))

    def load_products(day: date, products: list[dict], started: datetime, message: str) -> None:
        run_id = log_run(PRODUCTS, day, started, len(products), len(products), message)
        for p in products:
            data.add("staging.stg_products", (day, p["product_id"], p["product_name"], p["category"], p["unit_price"], p["created_on"], run_id, started))
            if p["product_id"] not in product_keys:
                key = len(product_keys) + 1
                product_keys[p["product_id"]] = key
                data.add(PRODUCTS, (key, p["product_id"], p["product_name"], p["category"], p["unit_price"], p["created_on"], started))

    for index, day in enumerate(file_dates):
        night = day + timedelta(days=1)

        # ------------------------------------------------------- products
        if index == 0:
            todays = [new_product(day - timedelta(days=rng.randint(30, 400))) for _ in range(INITIAL_PRODUCTS)]
        else:
            todays = [new_product(day) for _ in range(NEW_PRODUCTS_PER_DAY)]

        products_muted = muted_from is not None and day >= muted_from
        products_stopped = stopped_feed == "products" and day >= start
        products_late = kind == "late_dimension" and day in special_dates

        if products_stopped:
            manifest("products", day, None, None)
            log_run(PRODUCTS, day, _at(night, 2), 0, 0, NO_FILE_MESSAGE)
        else:
            arrived_at = _at(night, 9, 30) if products_late else _at(day, 23)
            manifest("products", day, arrived_at, len(todays))
            for p in todays:
                data.add("source.products_extract", (day, p["product_id"], p["product_name"], p["category"], p["unit_price"], p["created_on"]))
            if products_muted:
                pass  # the file is there, but the table is out of the nightly load
            elif products_late:
                log_run(PRODUCTS, day, _at(night, 2), 0, 0, NO_FILE_MESSAGE)
                late_product_files.append((day, todays))
            else:
                for late_day, late_rows in late_product_files:
                    load_products(late_day, late_rows, _at(night, 2), LATE_MESSAGE)
                late_product_files.clear()
                load_products(day, todays, _at(night, 2, 5), OK_MESSAGE)

        # --------------------------------------------------------- stores
        manifest("stores", day, _at(day, 23), len(stores))
        if day in failed_store_dates:
            # A failed attempt followed by a clean retry. Noise: the stores data is complete.
            log_run(STORES_T, day, _at(night, 2, 6), 0, 0, "Load failed.",
                    error="Connection to the staging database timed out after 30 seconds.")
        run_id = log_run(STORES_T, day, _at(night, 2, 10), len(stores), len(stores), OK_MESSAGE)
        for s in stores:
            data.add("source.stores_extract", (day, s["store_id"], s["store_name"], s["region"]))
            data.add("staging.stg_stores", (day, s["store_id"], s["store_name"], s["region"], run_id, _at(night, 2, 10)))
            if s["store_id"] not in store_keys:
                key = len(store_keys) + 1
                store_keys[s["store_id"]] = key
                data.add(STORES_T, (key, s["store_id"], s["store_name"], s["region"], _at(night, 2, 10)))

        # ---------------------------------------------------------- sales
        if stopped_feed == "sales" and day >= start:
            manifest("sales", day, None, None)
            log_run(SALES, day, _at(night, 3), 0, 0, NO_FILE_MESSAGE)
            continue

        recent = [p for p in catalogue if p["created_on"] >= day - timedelta(days=2)]
        sales = []
        for _ in range(rng.randint(*SALES_PER_DAY)):
            pool = recent if recent and rng.random() < NEW_PRODUCT_SHARE else catalogue
            product = rng.choice(pool)
            quantity = rng.randint(1, 5)
            sales.append({
                "sale_id": next_sale_id,
                "store_id": rng.choice(stores)["store_id"],
                "product_id": product["product_id"],
                "quantity": quantity,
                "amount": product["unit_price"] * quantity,
            })
            next_sale_id += 1

        manifest("sales", day, _at(day, 23, 15), len(sales))
        for s in sales:
            data.add("source.sales_extract", (day, s["sale_id"], day, s["store_id"], s["product_id"], s["quantity"], s["amount"]))

        if sales_muted_from is not None and day >= sales_muted_from:
            continue  # the file is there, but the sales table is out of the nightly load

        staged, written = sales, sales
        if kind == "short_load" and day in special_dates:
            kept = sales[: int(len(sales) * params["keep"])]
            written = kept
            if params["where"] == "staging":
                staged = kept

        started = _at(night, 3)
        run_id = log_run(SALES, day, started, len(sales), len(written), OK_MESSAGE)
        for s in staged:
            data.add("staging.stg_sales", (day, s["sale_id"], day, s["store_id"], s["product_id"], s["quantity"], s["amount"], run_id, started))

        def write_facts(batch_run_id: str, loaded_at: datetime) -> None:
            for s in written:
                data.add(SALES, (
                    s["sale_id"], day, store_keys.get(s["store_id"], 0), product_keys.get(s["product_id"], 0),
                    s["quantity"], s["amount"], batch_run_id, loaded_at,
                ))

        write_facts(run_id, started)
        if kind == "duplicate_load" and day in special_dates:
            again = _at(night, 9, 40)
            write_facts(log_run(SALES, day, again, len(sales), len(written), planted or RERUN_MESSAGE), again)

    for table, feed in ((PRODUCTS, "products"), (STORES_T, "stores"), (SALES, "sales")):
        note = (_at(file_date(20), 14), "ops", planted) if planted and table == SALES else (None, None, None)
        data.add("ops.load_control", (
            table, feed, f"source.{feed}_extract", f"staging.stg_{feed}",
            table != muted_table, *note, 24, last_load[table],
        ))
    data.add("ops.clock", (_at(AS_OF, 8),))
    return data
