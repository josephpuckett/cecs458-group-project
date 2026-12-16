"""30-query benchmark runner for deterministic SQLite filters, FastAPI contract, and optional live Gemini eval."""
import argparse
import json
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

import app as app_module
from db import ensure_db
from search import load_menu, search_menu

BENCHMARK_PATH = Path(__file__).parent / "benchmark_30.json"


def run_offline_filters(cases: list[dict]) -> dict:
    """Verify SQLite search_menu filter accuracy across all 30 benchmark cases."""
    ensure_db(force=True)
    passed = 0
    failures = []

    for case in cases:
        results = search_menu(**case["expected_filters"])
        actual_ids = [item["id"] for item in results]
        expected_ids = case["expected_item_ids"]
        ok = actual_ids == expected_ids
        if ok:
            passed += 1
        else:
            failures.append(
                {
                    "id": case["id"],
                    "query": case["query"],
                    "expected_ids": expected_ids,
                    "actual_ids": actual_ids,
                }
            )
    return {
        "total": len(cases),
        "passed": passed,
        "failed": len(failures),
        "failures": failures,
    }


def run_api_contract_checks() -> dict:
    """Verify FastAPI routes, validation, card payloads, and no-match/relaxed states without live Gemini calls."""
    ensure_db()
    checks = []

    original_client = app_module.client
    app_module.sessions.clear()

    class FakeChat:
        def __init__(self, behavior):
            self.behavior = behavior

        def send_message(self, message: str):
            if "strict-no-match" in message:
                search_menu(category="dessert", max_price=2.0)
                return SimpleNamespace(text="No desserts matched under $2.00.")
            if "relaxed-fallback" in message:
                first = search_menu(category="dessert", max_price=2.0)
                if not first:
                    search_menu(category="dessert", max_price=6.0)
                return SimpleNamespace(text="Nothing under $2.00, but here are desserts up to $6.00.")
            search_menu(vegan=True, max_price=12.0)
            return SimpleNamespace(text="Here are vegan options under $12.00.")

    class FakeClient:
        class chats:
            @staticmethod
            def create(model, config):
                return FakeChat(None)

    try:
        with TestClient(app_module.app) as test_client:
            # 1. Health endpoint
            r_health = test_client.get("/api/health")
            checks.append(
                (
                    "GET /api/health",
                    r_health.status_code == 200 and r_health.json()["menu_items"] == 30,
                )
            )

            # 2. Root HTML
            r_home = test_client.get("/")
            checks.append(
                (
                    "GET /",
                    r_home.status_code == 200 and "Menu Assistant" in r_home.text,
                )
            )

            # 3. Empty message validation
            app_module.client = FakeClient()
            r_empty = test_client.post("/api/chat", json={"message": "   "})
            checks.append(("POST /api/chat empty rejected", r_empty.status_code == 400))

            # 4. Card payload on match
            r_match = test_client.post("/api/chat", json={"message": "vegan under $12"})
            body_match = r_match.json()
            checks.append(
                (
                    "POST /api/chat returns structured cards",
                    r_match.status_code == 200
                    and len(body_match["items"]) == 13
                    and body_match["no_match"] is False
                    and body_match["relaxed_match"] is False
                    and "allergens" in body_match["items"][0]
                    and "prep_time" in body_match["items"][0]
                    and "ingredients" in body_match["items"][0],
                )
            )

            # 5. Strict no-match payload
            r_none = test_client.post(
                "/api/chat",
                json={"message": "strict-no-match", "session_id": body_match["session_id"]},
            )
            body_none = r_none.json()
            checks.append(
                (
                    "POST /api/chat no_match state",
                    r_none.status_code == 200
                    and body_none["items"] == []
                    and body_none["no_match"] is True
                    and body_none["session_id"] == body_match["session_id"],
                )
            )

            # 6. Relaxed fallback payload
            r_relaxed = test_client.post("/api/chat", json={"message": "relaxed-fallback"})
            body_relaxed = r_relaxed.json()
            checks.append(
                (
                    "POST /api/chat relaxed_match state",
                    r_relaxed.status_code == 200
                    and len(body_relaxed["items"]) > 0
                    and body_relaxed["no_match"] is False
                    and body_relaxed["relaxed_match"] is True,
                )
            )
    finally:
        app_module.client = original_client
        app_module.sessions.clear()

    passed = sum(1 for _, ok in checks if ok)
    return {
        "total": len(checks),
        "passed": passed,
        "failed": len(checks) - passed,
        "details": [{"check": name, "passed": ok} for name, ok in checks],
    }


def _post_with_retry(test_client: TestClient, query: str, max_retries: int = 3):
    for attempt in range(max_retries + 1):
        resp = test_client.post("/api/chat", json={"message": query})
        if resp.status_code == 200:
            return resp
        if resp.status_code == 502 and "429" in resp.text and attempt < max_retries:
            match = re.search(r"retry in (\d+(?:\.\d+)?)s", resp.text, re.IGNORECASE)
            wait_s = (float(match.group(1)) + 2.0) if match else 15.0
            print(f"  Rate-limited (429), waiting {wait_s:.1f}s before retry...", flush=True)
            time.sleep(wait_s)
            continue
        if resp.status_code == 502 and "503" in resp.text and attempt < max_retries:
            # Model overloaded (503 UNAVAILABLE); back off and retry instead of scoring it as a miss.
            wait_s = 10.0 * (attempt + 1)
            print(f"  Model overloaded (503), waiting {wait_s:.1f}s before retry...", flush=True)
            time.sleep(wait_s)
            continue
        return resp
    return resp


def run_live_gemini_eval(cases: list[dict], delay_seconds: float = 4.5) -> dict:
    """Evaluate Gemini query interpretation, tool usage, no-match handling, and answer fidelity."""
    if app_module.client is None:
        raise RuntimeError(
            "GEMINI_API_KEY is not configured. Copy .env.example to .env and add a valid key to run --mode live."
        )

    all_menu_names = [item["name"] for item in load_menu()]
    results = []
    exact_matches = 0
    tool_used_count = 0
    fidelity_ok_count = 0
    no_match_ok_count = 0
    no_match_total = sum(1 for c in cases if c["expect_no_match"])

    with TestClient(app_module.app) as test_client:
        for idx, case in enumerate(cases):
            if idx > 0 and delay_seconds > 0:
                time.sleep(delay_seconds)
            resp = _post_with_retry(test_client, case["query"])
            if resp.status_code != 200:
                print(f"  [{case['id']:02d}/30] ERROR HTTP {resp.status_code}", flush=True)
                results.append(
                    {
                        "id": case["id"],
                        "query": case["query"],
                        "error": f"HTTP {resp.status_code}: {resp.text}",
                    }
                )
                continue

            payload = resp.json()
            returned_ids = [item["id"] for item in payload["items"]]
            returned_names = {item["name"] for item in payload["items"]}
            searched = payload["searched"]
            if searched:
                tool_used_count += 1

            exact = returned_ids == case["expected_item_ids"]
            if exact:
                exact_matches += 1

            # Check answer fidelity: reply should not mention menu items outside tool results.
            reply_lower = payload["reply"].lower()
            hallucinated = [
                name
                for name in all_menu_names
                if name.lower() in reply_lower and name not in returned_names
            ]
            fidelity_ok = len(hallucinated) == 0
            if fidelity_ok:
                fidelity_ok_count += 1

            no_match_ok = None
            if case["expect_no_match"]:
                first_count = payload["tool_calls"][0]["match_count"] if payload["tool_calls"] else -1
                no_match_ok = first_count == 0 and fidelity_ok
                if no_match_ok:
                    no_match_ok_count += 1

            status = "EXACT" if exact else "DIFF"
            print(
                f"  [{case['id']:02d}/30] {status} | searched={searched} | {case['query']}",
                flush=True,
            )
            results.append(
                {
                    "id": case["id"],
                    "query": case["query"],
                    "reply": payload["reply"],
                    "searched": searched,
                    "tool_calls": payload["tool_calls"],
                    "expected_ids": case["expected_item_ids"],
                    "actual_ids": returned_ids,
                    "exact_match": exact,
                    "hallucinated_items": hallucinated,
                    "fidelity_ok": fidelity_ok,
                    "no_match_ok": no_match_ok,
                }
            )

    return {
        "total": len(cases),
        "model": app_module.MODEL,
        "tool_call_rate": f"{tool_used_count}/{len(cases)}",
        "exact_item_set_match": f"{exact_matches}/{len(cases)}",
        "answer_fidelity_ok": f"{fidelity_ok_count}/{len(cases)}",
        "no_match_handled": f"{no_match_ok_count}/{no_match_total}",
        "cases": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the 30-query menu assistant benchmark.")
    parser.add_argument(
        "--mode",
        choices=["offline", "live", "all"],
        default="offline",
        help="offline: deterministic SQLite filters + API contract; live: live Gemini API; all: both.",
    )
    parser.add_argument("--delay", type=float, default=4.5, help="Seconds to pause between live Gemini queries.")
    parser.add_argument("--out", type=Path, default=None, help="Optional path to write JSON report.")
    args = parser.parse_args()

    cases = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
    report: dict = {}

    if args.mode in ("offline", "all"):
        filter_summary = run_offline_filters(cases)
        api_summary = run_api_contract_checks()
        report["offline_filters"] = filter_summary
        report["api_contract"] = api_summary
        print(
            f"Offline SQLite filters: {filter_summary['passed']}/{filter_summary['total']} passed"
        )
        if filter_summary["failures"]:
            for fail in filter_summary["failures"]:
                print(f"  FAIL #{fail['id']}: {fail['query']} -> {fail['actual_ids']} != {fail['expected_ids']}")
        print(
            f"FastAPI contract checks: {api_summary['passed']}/{api_summary['total']} passed"
        )
        for detail in api_summary["details"]:
            mark = "PASS" if detail["passed"] else "FAIL"
            print(f"  [{mark}] {detail['check']}")

    if args.mode in ("live", "all"):
        live_summary = run_live_gemini_eval(cases, delay_seconds=args.delay)
        report["live_gemini"] = live_summary
        print(
            f"Live Gemini ({live_summary['model']}): "
            f"tool_calls={live_summary['tool_call_rate']}, "
            f"exact_match={live_summary['exact_item_set_match']}, "
            f"fidelity={live_summary['answer_fidelity_ok']}, "
            f"no_match={live_summary['no_match_handled']}"
        )

    if args.out:
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"Wrote benchmark report to {args.out}")

    has_offline_failure = (
        report.get("offline_filters", {}).get("failed", 0) > 0
        or report.get("api_contract", {}).get("failed", 0) > 0
    )
    if has_offline_failure:
        sys.exit(1)


if __name__ == "__main__":
    main()
