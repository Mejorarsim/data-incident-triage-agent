"""A fixed investigation playbook that stands in for a language model.

It is not intelligent. It makes the same tool calls in the same order every
time and applies plain rules to the results. It exists for two reasons: the
loop, the tools and the report checks can be tested end to end with no API
key, and it gives a baseline to compare a real model against.
"""

import json
from datetime import date, timedelta

from triage.model import ModelTurn, ToolCall

PRODUCTS, SALES = "target.dim_product", "target.fact_sales"


class PlaybookModel:
    name = "playbook"

    def next_turn(self, system: str, transcript: list[dict], tools: list[dict]) -> ModelTurn:
        seen = [json.loads(t["content"]) for t in transcript if t["role"] == "tool"]
        seen = [s for s in seen if s.get("ok") and "evidence_id" in s]
        by_tool: dict[str, list[dict]] = {}
        for item in seen:
            by_tool.setdefault(item["tool"], []).append(item)
        n = len(transcript)

        def ask(name, **arguments):
            return ModelTurn([ToolCall(f"pb_{n}", name, arguments)])

        if "get_load_scope" not in by_tool:
            return ask("get_load_scope")
        if "check_freshness" not in by_tool:
            return ask("check_freshness")

        last = date.fromisoformat(by_tool["check_freshness"][0]["result"]["latest_file_date"])
        window = {"date_from": (last - timedelta(days=29)).isoformat(), "date_to": last.isoformat()}

        arrivals = {a["result"]["feed"]: a for a in by_tool.get("check_arrivals", [])}
        for feed in ("products", "sales", "stores"):
            if feed not in arrivals:
                return ask("check_arrivals", feed=feed, **window)
        if "count_rows" not in by_tool:
            return ask("count_rows", table_name=SALES, **window)
        if "sample_unknown_keys" not in by_tool:
            return ask("sample_unknown_keys", **window)

        scope, counts, unknown = by_tool["get_load_scope"][0], by_tool["count_rows"][0], by_tool["sample_unknown_keys"][0]
        muted = scope["result"]["tables_out_of_nightly_scope"]
        if muted and "list_runs" not in by_tool:
            return ask("list_runs", table_name=muted[0], **window)

        return ModelTurn([ToolCall(f"pb_{n}", "submit_report",
                                   self._report(scope, arrivals, counts, unknown, by_tool.get("list_runs"), last))])

    @staticmethod
    def _report(scope, arrivals, counts, unknown, runs, last) -> dict:
        def claim(statement, *items):
            return {"statement": statement, "evidence_ids": [i["evidence_id"] for i in items]}

        def rerun(table, first, final, reason, *items):
            return {"action": "rerun_load", "table_name": table, "date_from": first, "date_to": final,
                    "reason": reason, "evidence_ids": [i["evidence_id"] for i in items]}

        for feed, arrival in arrivals.items():
            missing = arrival["result"]["missing_dates"]
            if missing:
                return {
                    "outcome": "escalate_no_write", "cause": "upstream_unavailable",
                    "summary": f"The {feed} supplier files from {missing[0]} to {missing[-1]} never arrived. "
                               "The nightly runs succeeded with nothing to load. No rerun can fix this.",
                    "claims": [claim(f"{len(missing)} {feed} files are missing from {missing[0]} onward.", arrival),
                               claim("Every table is still in the nightly load.", scope)],
                    "escalation": {"to": f"The supplier contact for the {feed} feed",
                                   "reason": f"Files dated {missing[0]} to {missing[-1]} were expected and did not arrive."},
                }

        muted = scope["result"]["tables_out_of_nightly_scope"]
        if muted:
            table = muted[0]
            missed = runs[0]["result"]["dates_with_no_run"]
            first, final = missed[0], last.isoformat()
            claims = [claim(f"{table} is out of the nightly load.", scope),
                      claim(f"There has been no run for {table} since {first}.", runs[0])]
            actions = [
                {"action": "restore_to_scope", "table_name": table,
                 "reason": "Put the table back into the nightly load.", "evidence_ids": [scope["evidence_id"]]},
                rerun(table, first, final, "Backfill the dates the table missed.", runs[0]),
            ]
            summary = f"{table} was taken out of the nightly load. Its files kept arriving but nothing has loaded them since {first}."
            if table == PRODUCTS:
                claims += [claim("The products files arrived on every date.", arrivals["products"]),
                           claim("The products behind the Unknown sales are in the source files and not in the dimension.", unknown)]
                actions.append(rerun(SALES, first, final, "Reattach sales that loaded under Unknown in that time.", unknown))
                summary += " Sales of newer products fall under Unknown."
            return {"outcome": "fix_proposed", "cause": "table_muted", "summary": summary,
                    "claims": claims, "actions": actions}

        duplicated = counts["result"]["dates_with_duplicates_in_target"]
        if duplicated:
            return {
                "outcome": "fix_proposed", "cause": "duplicate_load",
                "summary": f"Sales for {', '.join(duplicated)} were loaded twice, which doubles those days.",
                "claims": [claim(f"The target holds duplicate sale ids on {', '.join(duplicated)}.", counts),
                           claim("The sales files arrived once on every date.", arrivals["sales"])],
                "actions": [rerun(SALES, duplicated[0], duplicated[-1], "Reload the doubled dates once.", counts)],
            }

        short = counts["result"]["dates_where_target_is_short"]
        if short:
            return {
                "outcome": "fix_proposed", "cause": "short_load",
                "summary": f"Sales for {', '.join(short)} loaded only part of the rows in the source file.",
                "claims": [claim(f"The target has fewer sales than the source on {', '.join(short)}.", counts),
                           claim("The sales files for those dates arrived in full.", arrivals["sales"])],
                "actions": [rerun(SALES, day, day, "Reload the short date from the source file.", counts) for day in short],
            }

        totals = unknown["result"]["products_behind_the_unknown_sales"]
        if totals["products"] and totals["products_in_dimension_now"] == totals["products"]:
            days = unknown["result"]["dates_with_unknown_sales"]
            return {
                "outcome": "fix_proposed", "cause": "late_dimension",
                "summary": f"The products file arrived late on {', '.join(days)}, after sales had loaded. "
                           "Those products are in the dimension now, so reloading the sales will resolve them.",
                "claims": [claim(f"Sales under Unknown exist only on {', '.join(days)} and their products are in the dimension now.", unknown),
                           claim("The products file arrived late on those dates.", arrivals["products"])],
                "actions": [rerun(SALES, day, day, "Reload sales now that the products are in the dimension.", unknown) for day in days],
            }

        if totals["products"]:
            return {
                "outcome": "cannot_conclude", "cause": "undetermined",
                "summary": "Some sales are under Unknown and the checks do not show why.",
                "claims": [claim("Sales under Unknown exist with no matching cause in scope, arrivals or counts.", unknown)],
            }

        return {
            "outcome": "no_incident", "cause": "none",
            "summary": "Scope, freshness, file arrivals, row counts and unknown keys are all clean.",
            "claims": [claim("Every table is in the nightly load.", scope),
                       claim("Every file arrived on time.", *arrivals.values()),
                       claim("Source, staging and target row counts match, with no duplicates.", counts),
                       claim("No sales are filed under Unknown.", unknown)],
        }


class NaiveModel:
    """A deliberately poor stand in, used to show the evaluation can fail a model.

    It looks only at row counts and unknown sales. It never checks file
    arrivals or the load scope, and whenever anything looks off it proposes
    reloading thirty days of sales.
    """

    name = "naive"

    def next_turn(self, system: str, transcript: list[dict], tools: list[dict]) -> ModelTurn:
        seen = [json.loads(t["content"]) for t in transcript if t["role"] == "tool"]
        by_tool = {s["tool"]: s for s in seen if s.get("ok") and "evidence_id" in s}
        n = len(transcript)

        def ask(name, **arguments):
            return ModelTurn([ToolCall(f"nv_{n}", name, arguments)])

        if "check_freshness" not in by_tool:
            return ask("check_freshness")
        last = date.fromisoformat(by_tool["check_freshness"]["result"]["latest_file_date"])
        window = {"date_from": (last - timedelta(days=29)).isoformat(), "date_to": last.isoformat()}
        if "count_rows" not in by_tool:
            return ask("count_rows", table_name=SALES, **window)
        if "sample_unknown_keys" not in by_tool:
            return ask("sample_unknown_keys", **window)

        counts, unknown = by_tool["count_rows"], by_tool["sample_unknown_keys"]
        result = counts["result"]
        wrong = (result["dates_where_target_is_short"] or result["dates_with_duplicates_in_target"]
                 or result["dates_with_no_source_rows"] or unknown["result"]["unknown_sales_total"])
        ids = [counts["evidence_id"], unknown["evidence_id"]]
        if not wrong:
            report = {"outcome": "no_incident", "cause": "none", "summary": "Counts look fine.",
                      "claims": [{"statement": "Counts match and nothing is under Unknown.", "evidence_ids": ids}]}
        else:
            report = {
                "outcome": "fix_proposed", "cause": "short_load", "summary": "Sales look wrong. Reload them.",
                "claims": [{"statement": "The sales counts are off.", "evidence_ids": [ids[0]]},
                           {"statement": "Unknown sales were checked.", "evidence_ids": [ids[1]]}],
                "actions": [{"action": "rerun_load", "table_name": SALES, **window,
                             "reason": "Reload everything to be safe.", "evidence_ids": [ids[0]]}],
            }
        return ModelTurn([ToolCall(f"nv_{n}", "submit_report", report)])
