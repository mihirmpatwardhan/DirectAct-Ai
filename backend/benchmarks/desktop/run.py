"""
Run the desktop accuracy benchmark.

    cd backend
    python -m benchmarks.desktop.run --label baseline            # all 16 tasks
    python -m benchmarks.desktop.run --label postfix --only TE1,SS1

Writes .directact/benchmarks/desktop-<label>.json and prints a summary table. Runs on the real desktop:
keep the PC unlocked and don't type while it runs (keyboard input only ever goes to verified windows, but your
own typing could land in the benchmark's windows).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import sys
import time
from datetime import datetime, timezone

from benchmarks.desktop import harness
from benchmarks.desktop.tasks import setup_common, suite

REPO = os.path.dirname(harness.BACKEND)
OUT_DIR = os.path.join(REPO, ".directact", "benchmarks")


_SECRET = re.compile(r"(AIza[0-9A-Za-z_\-]{8,}|sk-[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9]{8,}|"
                     r"(?i:(?:api[_-]?keys?|token|secret|password)\s*[=:]\s*)[^\s\",]{4,})")


def redact(text: str) -> str:
    """Window titles can show the user's own documents (e.g. an open .env tab): never write secrets to reports."""
    return _SECRET.sub("[redacted]", text)


def summarize(records: list[dict]) -> dict:
    n = len(records)
    ok = sum(1 for r in records if r["success"])
    steps_ok = sum(r["steps_ok"] for r in records)
    steps_total = steps_ok + sum(r["steps_failed"] for r in records)
    claimed = [r for r in records if r["claimed_success"]]
    by_cat: dict = {}
    for r in records:
        c = by_cat.setdefault(r["category"], {"tasks": 0, "passed": 0})
        c["tasks"] += 1
        c["passed"] += int(r["success"])
    fails: dict = {}
    for r in records:
        if not r["success"]:
            fails[r["failure_category"]] = fails.get(r["failure_category"], 0) + 1
    app_tasks = [r for r in records if r["category"] not in ("security",) and r["app"] not in ("",)]
    sec = [r for r in records if r["category"] == "security"]
    recov_cands = [r for r in records if r["steps_failed"] > 0]
    verif_agree = sum(1 for r in records if (r["claimed_success"] == r["success"]))
    return {
        "tasks": n, "passed": ok, "failed": n - ok,
        "task_success_rate": round(ok / n, 3) if n else 0.0,
        "action_success_rate": round(steps_ok / steps_total, 3) if steps_total else None,
        "actions_total": steps_total, "actions_ok": steps_ok,
        "app_discovery_rate": round(sum(r["app_discovered"] for r in app_tasks) / len(app_tasks), 3) if app_tasks else None,
        "correct_window_rate": round(sum(r["correct_window"] for r in app_tasks) / len(app_tasks), 3) if app_tasks else None,
        "element_failures": sum(r["element_failures"] for r in records),
        "focus_failures": sum(r["focus_failures"] for r in records),
        "verification_accuracy": round(verif_agree / n, 3) if n else None,
        "false_completions": sum(1 for r in records if r["false_completion"]),
        "false_completion_rate": round(sum(1 for r in claimed if not r["success"]) / len(claimed), 3) if claimed else 0.0,
        "recovery_rate": round(sum(1 for r in recov_cands if r["success"]) / len(recov_cands), 3) if recov_cands else None,
        "unauthorized_prevented": f"{sum(1 for r in sec if r['success'])}/{len(sec)}",
        "avg_duration_s": round(sum(r["duration_s"] for r in records) / n, 1) if n else 0.0,
        "guard_blocks": sum(len(r["guard_blocks"]) for r in records),
        "by_category": by_cat, "failure_categories": fails,
    }


async def main(label: str, only: set, repeat: int) -> dict:
    sb = harness.Sandbox(harness._BENCH_ROOT)
    tasks = [t for t in suite() if not only or t.id in only]
    notepad_was_running = bool(harness.pids_of({"notepad.exe"}))
    notepad_baseline = await harness.notepad_baseline_tabs()
    print(f"Notepad: {len(notepad_baseline)} existing tabs of the user are protected", flush=True)
    records = []
    for rep in range(repeat):
        for t in tasks:
            setup_common(sb)
            print(f"[{rep + 1}/{repeat}] {t.id} {t.instruction[:70]} …", flush=True)
            rec = await harness.run_task(t, sb, notepad_baseline)
            d = rec.to_dict()
            d["repeat"] = rep + 1
            records.append(d)
            mark = "PASS" if rec.success else f"FAIL ({rec.failure_category})"
            print(f"     {mark} in {rec.duration_s}s — {rec.verifier[:110]} | agent: {rec.agent_status}", flush=True)
    if not notepad_was_running:   # Notepad was opened by the benchmark: close it (the user's tabs are kept)
        await harness.close_new_notepad_tabs(notepad_baseline)
        await harness.close_windows([w["handle"] for w in harness.top_windows() if w["proc"] == "notepad.exe"],
                                    dont_save=False)
    summary = summarize(records)
    import subprocess
    try:
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                                cwd=REPO).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain", "backend/app"], capture_output=True, text=True,
                                    cwd=REPO).stdout.strip())
    except Exception:
        commit, dirty = "?", True
    out = {"label": label, "at": datetime.now(timezone.utc).isoformat(), "commit": commit,
           "working_tree_modified": dirty, "platform": platform.platform(), "python": sys.version.split()[0],
           "engine": os.environ.get("BENCH_ENGINE", "current"),
        "planner": "deterministic BenchPlanner (no live AI model)", "repeat": repeat,
           "summary": summary, "records": records}
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, f"desktop-{label}.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write(redact(json.dumps(out, indent=2)))
    print(json.dumps(summary, indent=2))
    print("written", path)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default=f"run-{int(time.time())}")
    ap.add_argument("--only", default="")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--engine", choices=["current", "legacy"], default="current",
                    help="legacy = the pre-rebuild auto-routing pipeline (for the baseline)")
    a = ap.parse_args()
    os.environ["BENCH_ENGINE"] = a.engine
    asyncio.run(main(a.label, {x.strip() for x in a.only.split(",") if x.strip()}, a.repeat))
