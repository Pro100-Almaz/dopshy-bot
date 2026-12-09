"""Replay eval for booking time extraction. Costs OpenAI calls.

Run: PYTHONPATH=. poetry run python scripts/eval_time_extraction.py [--min PCT]
"""
import argparse
import json
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import utils
from handlers.extractor import extract_booking_details

CASES = Path(__file__).resolve().parent.parent / "tests" / "eval" / "time_cases.json"
TZ = ZoneInfo("Asia/Almaty")


def run_case(case: dict, now: datetime) -> str:
    try:
        d = extract_booking_details(case["history"], case["text"])
        date, ts, te = utils.resolve_booking_times(
            d.get("date"), d.get("time_start"), d.get("time_end"), d.get("duration_minutes"), now
        )
    except Exception as e:  # ValueError from resolver, API errors: count as FAIL
        return f"{case['id']}: FAIL error: {e!r}"
    got = {"date": date, "time_start": ts, "time_end": te,
           "time_ampm_ambiguous": d.get("time_ampm_ambiguous")}
    bad = [f"{k}: got {got[k]!r} expected {v!r}" for k, v in case["expect"].items() if got[k] != v]
    return f"{case['id']}: " + ("PASS" if not bad else "FAIL " + "; ".join(bad))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min", type=float, default=0)
    args = ap.parse_args()
    cases = json.loads(CASES.read_text(encoding="utf-8"))

    # utils.now_almaty patch is process-global: group by `now`, parallel within a group.
    groups = defaultdict(list)
    for c in cases:
        groups[c["now"]].append(c)
    results = {}
    orig = utils.now_almaty
    try:
        for now_s, group in groups.items():
            now = datetime.fromisoformat(now_s).replace(tzinfo=TZ)
            utils.now_almaty = lambda now=now: now
            with ThreadPoolExecutor(8) as ex:
                for c, r in zip(group, ex.map(lambda c: run_case(c, now), group)):
                    results[c["id"]] = r
    finally:
        utils.now_almaty = orig

    for c in cases:
        print(results[c["id"]])
    n = sum(" PASS" in results[c["id"]][len(c["id"]):len(c["id"]) + 6] for c in cases)
    pct = 100 * n / len(cases)
    print(f"PASS {n}/{len(cases)} ({pct:.0f}%)")
    return 1 if pct < args.min else 0


if __name__ == "__main__":
    sys.exit(main())
