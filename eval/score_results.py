"""Re-score a saved live Gemini benchmark run without calling Gemini again.

run_benchmark.py records, for each query, the search_menu arguments Gemini chose
and the item IDs shown as cards. This script replays those tool calls against
SQLite and reports metrics that the live runner does not:

- API errors are reported separately and left out of the model's denominators.
- Strict match: the FIRST search_menu call must return exactly the expected IDs.
  A first call that returns nothing, followed by a relaxed call, is the behavior
  the system prompt asks for on no-match queries, so it is not counted as a miss.
- Card precision / recall: what the guest actually sees in the UI, compared with
  the answer key (match cases only).
- Constraint accuracy: for every filter in the answer key, whether Gemini passed
  it with the right value, dropped it, or passed a wrong value.
- A breakdown by benchmark category_tag.

Usage:
    python eval/score_results.py eval/live_results.json
    python eval/score_results.py eval/live_results.json --out eval/live_scored.json
"""
import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from db import ensure_db
from search import _normalize_allergens, search_menu

BENCHMARK_PATH = Path(__file__).parent / "benchmark_30.json"


def _same_value(key: str, expected, actual) -> bool:
    if actual is None:
        return False
    if key == "exclude_allergens":
        #extra exclusions are allowed as long as every expected allergen is excluded
        return set(_normalize_allergens(expected)) <= set(_normalize_allergens(actual))
    if key in ("category", "keyword"):
        return str(expected).strip().lower() == str(actual).strip().lower()
    if isinstance(expected, bool):
        return bool(actual) == expected
    return float(actual) == float(expected)


def _constraint_check(expected_filters: dict, actual_args: dict) -> dict:
    """Compare the answer-key filters with the arguments Gemini sent on its first call."""
    correct, dropped, wrong = [], [], []
    for key, expected in expected_filters.items():
        if key not in actual_args:
            dropped.append(key)
        elif _same_value(key, expected, actual_args[key]):
            correct.append(key)
        else:
            wrong.append(key)
    extra = [key for key in actual_args if key not in expected_filters]
    return {"correct": correct, "dropped": dropped, "wrong": wrong, "extra": extra}


def _precision_recall(expected: list[int], shown: list[int]) -> tuple[float, float]:
    expected_set, shown_set = set(expected), set(shown)
    hits = len(expected_set & shown_set)
    precision = hits / len(shown_set) if shown_set else (1.0 if not expected_set else 0.0)
    recall = hits / len(expected_set) if expected_set else 1.0
    return precision, recall


def score(live: dict, cases: list[dict]) -> dict:
    ensure_db()
    by_id = {case["id"]: case for case in cases}

    scored = []
    for result in live["cases"]:
        case = by_id[result["id"]]
        row = {
            "id": case["id"],
            "category_tag": case["category_tag"],
            "query": case["query"],
            "expect_no_match": case["expect_no_match"],
            "expected_ids": case["expected_item_ids"],
        }
        if "error" in result:
            row["status"] = "api_error"
            row["error"] = result["error"].split(".")[0]
            scored.append(row)
            continue

        calls = result["tool_calls"]
        row["status"] = "ok"
        row["tool_called"] = bool(calls)
        row["num_calls"] = len(calls)
        row["shown_ids"] = result["actual_ids"]
        row["fidelity_ok"] = result["fidelity_ok"]

        if calls:
            first_args = calls[0]["args"]
            first_ids = [item["id"] for item in search_menu(**first_args)]
            row["first_call_args"] = first_args
            row["first_call_ids"] = first_ids
            row["strict_match"] = first_ids == case["expected_item_ids"]
            row["constraints"] = _constraint_check(case["expected_filters"], first_args)
        else:
            row["first_call_args"] = None
            row["first_call_ids"] = None
            row["strict_match"] = False
            row["constraints"] = {
                "correct": [], "dropped": list(case["expected_filters"]), "wrong": [], "extra": [],
            }

        if case["expect_no_match"]:
            row["no_match_ok"] = bool(calls) and row["first_call_ids"] == [] and result["fidelity_ok"]
            row["relaxed_fallback"] = len(calls) > 1 and len(result["actual_ids"]) > 0
        else:
            precision, recall = _precision_recall(case["expected_item_ids"], result["actual_ids"])
            row["card_precision"] = round(precision, 3)
            row["card_recall"] = round(recall, 3)
        scored.append(row)

    ok_rows = [row for row in scored if row["status"] == "ok"]
    match_rows = [row for row in ok_rows if not row["expect_no_match"]]
    no_match_rows = [row for row in ok_rows if row["expect_no_match"]]

    constraint_totals = defaultdict(lambda: {"expected": 0, "correct": 0, "dropped": 0, "wrong": 0})
    for row in ok_rows:
        for outcome in ("correct", "dropped", "wrong"):
            for key in row["constraints"][outcome]:
                constraint_totals[key]["expected"] += 1
                constraint_totals[key][outcome] += 1

    tag_totals = defaultdict(lambda: {"completed": 0, "strict_match": 0})
    for row in ok_rows:
        tag_totals[row["category_tag"]]["completed"] += 1
        tag_totals[row["category_tag"]]["strict_match"] += int(row["strict_match"])

    def frac(n: int, d: int) -> str:
        return f"{n}/{d} ({100 * n / d:.0f}%)" if d else "0/0"

    summary = {
        "model": live.get("model"),
        "total_cases": len(scored),
        "api_errors": len(scored) - len(ok_rows),
        "completed": len(ok_rows),
        "tool_called": frac(sum(row["tool_called"] for row in ok_rows), len(ok_rows)),
        "strict_match": frac(sum(row["strict_match"] for row in ok_rows), len(ok_rows)),
        "strict_match_match_cases": frac(sum(row["strict_match"] for row in match_rows), len(match_rows)),
        "no_match_handled": frac(sum(row["no_match_ok"] for row in no_match_rows), len(no_match_rows)),
        "mean_card_precision": round(sum(row["card_precision"] for row in match_rows) / len(match_rows), 3) if match_rows else None,
        "mean_card_recall": round(sum(row["card_recall"] for row in match_rows) / len(match_rows), 3) if match_rows else None,
        "fidelity_ok": frac(sum(row["fidelity_ok"] for row in ok_rows), len(ok_rows)),
        "constraint_accuracy": dict(sorted(constraint_totals.items())),
        "by_category_tag": dict(sorted(tag_totals.items())),
    }
    return {"summary": summary, "cases": scored}


def print_report(report: dict) -> None:
    s = report["summary"]
    print(f"Model: {s['model']}")
    print(f"Cases: {s['total_cases']} total, {s['completed']} completed, {s['api_errors']} API errors (excluded)")
    print(f"Tool called:            {s['tool_called']}")
    print(f"Strict match (all):     {s['strict_match']}")
    print(f"Strict match (match):   {s['strict_match_match_cases']}")
    print(f"No-match handled:       {s['no_match_handled']}")
    print(f"Card precision/recall:  {s['mean_card_precision']} / {s['mean_card_recall']}  (match cases, what the UI shows)")
    print(f"Answer fidelity:        {s['fidelity_ok']}")

    print("\nConstraint accuracy (first tool call vs answer key; no tool call counts as dropped):")
    print(f"  {'filter':<18}{'expected':>9}{'correct':>9}{'dropped':>9}{'wrong':>7}")
    for key, t in s["constraint_accuracy"].items():
        print(f"  {key:<18}{t['expected']:>9}{t['correct']:>9}{t['dropped']:>9}{t['wrong']:>7}")

    print("\nStrict match by category:")
    for tag, t in s["by_category_tag"].items():
        print(f"  {tag:<14}{t['strict_match']}/{t['completed']}")

    print("\nMisses:")
    for row in report["cases"]:
        if row["status"] == "api_error":
            print(f"  #{row['id']:02d} API ERROR   {row['query']}  ({row['error']})")
        elif not row["strict_match"]:
            c = row["constraints"]
            reason = "no tool call" if not row["tool_called"] else (
                f"dropped {c['dropped']}" if c["dropped"] else f"wrong {c['wrong']}" if c["wrong"] else "other"
            )
            print(f"  #{row['id']:02d} {reason:<28} {row['query']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-score a saved live Gemini benchmark run.")
    parser.add_argument("results", type=Path, help="JSON written by run_benchmark.py --mode live/all")
    parser.add_argument("--out", type=Path, default=None, help="Optional path for the scored JSON.")
    args = parser.parse_args()

    raw = json.loads(args.results.read_text(encoding="utf-8"))
    live = raw.get("live_gemini", raw)
    cases = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))

    report = score(live, cases)
    print_report(report)

    if args.out:
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nWrote scored report to {args.out}")


if __name__ == "__main__":
    main()
