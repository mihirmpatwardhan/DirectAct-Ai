"""
Live speed benchmark for BOTH execution environments, with the REAL AI model and real tools.

    cd backend
    python -m benchmarks.speed --label before --repeat 2              # all tasks
    python -m benchmarks.speed --label after --only B_FORM,D_FILE

Browser tasks run the real BrowserAgent in a separate, empty Chrome profile (headless) against the local sandbox
site from tests/sandbox_site.py, plus one read-only public page. Desktop tasks run the real Desktop-mode provider
on this PC, inside a scratch folder the benchmark creates on the Desktop and deletes afterwards.

Every task has an INDEPENDENT check (the harness looks at the sandbox server's state, the file system, the final
URL), so a run counts as passed only when the outcome is really there, whatever the agent claimed.
Per task it records wall-clock time and, from benchmarks/perf.py, how many model calls, page/UI inspections,
screenshots and actions were made and how long they took. Writes .directact/benchmarks/speed-<label>.json.

Nothing is sent to anyone: the only form submission goes to the local sandbox server; desktop tasks touch only
the scratch folder, Calculator and a new Chrome tab.
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)

from benchmarks.perf import Profiler, merge  # noqa: E402

REPO = os.path.dirname(BACKEND)
OUT_DIR = os.path.join(REPO, ".directact", "benchmarks")
SCRATCH = "DA Speed Test"


# ── tasks ────────────────────────────────────────────────────────────────────

def _attach_folder() -> str:
    return os.path.join(os.path.expanduser("~"), "OneDrive", "Desktop", SCRATCH) \
        if os.path.isdir(os.path.join(os.path.expanduser("~"), "OneDrive", "Desktop")) else \
        os.path.join(os.path.expanduser("~"), "Desktop", SCRATCH)


def _attach_setup() -> None:
    os.makedirs(_attach_folder(), exist_ok=True)
    _make_pdf(os.path.join(_attach_folder(), "Quarterly Sandbox Notes - Test Person.pdf"))


def _attach_cleanup() -> None:
    shutil.rmtree(_attach_folder(), ignore_errors=True)


def browser_tasks(base: str) -> dict:
    return {
        "B_SEARCH": dict(text=f"On {base}/shop search for 27-inch monitor and tell me which one is the cheapest and "
                              "its price", start=None,
                         check=lambda r, st, dl, page: ("239.5" in (r.summary or "")) and "Kestrel" in (r.summary or "")),
        "B_FORM": dict(text=f"Register me for the data workshop at {base}/register: name Sam Taylor, e-mail "
                            "sam.taylor@example.com, morning session on 20 December 2026, no vegetarian lunch",
                       start=None,
                       check=lambda r, st, dl, page: any("Sam Taylor" in str(x) for x in st.registrations)),
        "B_DOWNLOAD": dict(text=f"Download the annual report PDF from {base}/ and tell me how many pages it has",
                           start=None,
                           check=lambda r, st, dl, page: bool(glob.glob(os.path.join(dl, "**", "*.pdf"),
                                                                        recursive=True))),
        # Like a person: "email the file named … to …" — the file is on this PC (found by name, no path given), the
        # message goes in the body, and the request itself authorizes the one send (no confirmation question).
        "B_ATTACH": dict(text=f"On {base}/mail email the file named Quarterly Sandbox Notes - Test Person to "
                              "test.person@example.com with a short message",
                         start=None, setup=_attach_setup, cleanup=_attach_cleanup, no_questions=True,
                         check=lambda r, st, dl, page: any(
                             m.get("to", "").strip() == "test.person@example.com"
                             and m.get("attachment") == "Quarterly Sandbox Notes - Test Person.pdf"
                             and "\n" not in m.get("subject", "") for m in st.sent)),
        "B_WEB": dict(text="Open the Wikipedia article about artificial intelligence", start=None,
                      check=lambda r, st, dl, page: "wikipedia.org/wiki/artificial_intelligence" in
                      (page.url or "").lower()),
    }


def desktop_tasks(desktop: str) -> dict:
    d = os.path.join(desktop, SCRATCH)

    def content(name: str, *words: str):
        def ok(res) -> bool:
            p = os.path.join(d, name)
            if not os.path.isfile(p):
                return False
            text = open(p, encoding="utf-8", errors="replace").read().lower()
            return all(w.lower() in text for w in words)
        return ok

    return {
        "D_FOLDER": dict(text=f"Create a folder called {SCRATCH} on my Desktop", setup="none",
                         check=lambda res: os.path.isdir(d)),
        "D_FILE": dict(text=f"Create a text file speed.txt in the {SCRATCH} folder on my Desktop containing "
                            "Speed test ok", setup="folder", check=content("speed.txt", "speed test ok")),
        "D_RENAME": dict(text=f"Rename speed.txt in the {SCRATCH} folder on my Desktop to renamed.txt",
                         setup="file",
                         check=lambda res: os.path.isfile(os.path.join(d, "renamed.txt")) and
                         not os.path.exists(os.path.join(d, "speed.txt"))),
        "D_FIND_PDF": dict(text=f"Find the PDF in the {SCRATCH} folder on my Desktop", setup="pdf",
                           check=lambda res: "sample report" in (res.output or "").lower()),
        "D_MARATHI": dict(text=f"Desktop var {SCRATCH} folder madhe todo.txt file banav ani tyat 'doodh aan' lih",
                          setup="folder", check=content("todo.txt", "doodh aan")),
        "D_HINDI": dict(text=f"Desktop par {SCRATCH} folder mein notes.txt naam ki file banao aur usme likho "
                             "'kal meeting hai'", setup="folder", check=content("notes.txt", "kal meeting hai")),
        "D_CALC": dict(text="Open Calculator and calculate 25 times 4", setup="none",
                       check=lambda res: res.status == "completed" and res.verified),
        "D_CHROME": dict(text="Open Chrome and search for artificial intelligence", setup="none",
                         check=lambda res: res.status == "completed" and res.verified),
    }


# ── browser runner ───────────────────────────────────────────────────────────

async def run_browser(names: list[str], repeat: int, prof: Profiler) -> list[dict]:
    import tests.sandbox_site as sb
    from playwright.async_api import async_playwright
    from app.services.browser.actions import BrowserActionExecutor
    from app.services.browser.agent import BrowserAgent
    from app.services.browser import inspector
    from app.services.browser_session import ChromeLauncher
    from app.services.hitl_manager import HumanInterventionManager, TaskTerminated
    from app.services.llm_service import llm_service
    from app.services.task_lifecycle import TaskLifecycleManager, TaskState

    out = []
    srv, base, state = sb.start_sandbox()
    tasks = browser_tasks(base)
    t_launch = time.perf_counter()
    pw = await async_playwright().start()
    browser = await pw.chromium.launch(executable_path=ChromeLauncher().find_executable(), headless=True)
    launch_s = time.perf_counter() - t_launch
    try:
        for rep in range(repeat):
            for name in names:
                if name not in tasks:
                    continue
                spec = tasks[name]
                state.registrations.clear()
                state.sent.clear()
                if spec.get("setup"):
                    spec["setup"]()
                dl = tempfile.mkdtemp(prefix="da-speed-dl-")
                ctx = await browser.new_context(viewport={"width": 1366, "height": 900})
                page = await ctx.new_page()

                async def _noop(*_):
                    return None
                lifecycle = TaskLifecycleManager(emitter=_noop)
                hitl = HumanInterventionManager(lifecycle, timeout_seconds=60, emitter=_noop)
                task = lifecycle.create("speed", "u", spec["text"])
                await lifecycle.transition(task.task_id, TaskState.RUNNING)
                asked: list[str] = []

                async def answer():
                    seen = set()
                    while True:
                        await asyncio.sleep(0.1)
                        for req in hitl.pending_for_session("speed"):
                            if req.intervention_id in seen:
                                continue
                            seen.add(req.intervention_id)
                            # local sandbox only: approving the registration submits to 127.0.0.1
                            a = "Approve" if req.kind.value == "confirmation" else "Cancel"
                            asked.append(f"{req.kind.value}: {req.title} -> {a}")
                            hitl.submit_response(session_id="speed", user_id="u",
                                                 intervention_id=req.intervention_id, text=a)
                bot = asyncio.create_task(answer())
                agent = BrowserAgent(llm=llm_service, hitl=hitl, lifecycle=lifecycle, emitter=_noop,
                                     executor=BrowserActionExecutor(artifact_root=dl),
                                     inspect=inspector.inspect_page, max_steps=25, stream_screenshots=True)
                prof.reset()
                t0 = time.perf_counter()
                res, err = None, ""
                try:
                    res = await asyncio.wait_for(agent.run(task_id=task.task_id, session_id="speed",
                                                           instruction=spec["text"], page=page), 300)
                except TaskTerminated as stop:
                    err = f"stopped: {stop.user_message[:200]}"
                except Exception as exc:
                    err = f"{type(exc).__name__}: {exc}"[:300]
                dur = time.perf_counter() - t0
                bot.cancel()
                breakdown = prof.take()

                class _R:
                    summary = (res.summary if res else err)
                try:
                    ok = bool(res) and spec["check"](_R, state, dl, page) and not (spec.get("no_questions") and asked)
                except Exception:
                    ok = False
                rec = dict(id=name, env="browser", repeat=rep, passed=ok, seconds=round(dur, 2),
                           steps=(res.steps if res else None), outcome=(res.outcome if res else err),
                           claimed=bool(res and res.success), summary=(_R.summary or "")[:300], asked=asked,
                           final_url=page.url, profile=breakdown)
                out.append(rec)
                print(f"  {name:11} rep{rep} {'PASS' if ok else 'FAIL'} {dur:6.1f}s model={breakdown.get('model', {}).get('calls', 0)} "
                      f"({breakdown.get('model', {}).get('total_s', 0)}s) inspect={breakdown.get('browser_inspect', {}).get('calls', 0)} "
                      f"actions={breakdown.get('browser_action', {}).get('calls', 0)} | {(_R.summary or '')[:90]}",
                      flush=True)
                await ctx.close()
                shutil.rmtree(dl, ignore_errors=True)
                if spec.get("cleanup"):
                    spec["cleanup"]()
    finally:
        await browser.close()
        await pw.stop()
        srv.shutdown()
    for r in out:
        r["browser_launch_s"] = round(launch_s, 2)
    return out


# ── desktop runner ───────────────────────────────────────────────────────────

def _make_pdf(path: str) -> None:
    body = b"BT /F1 12 Tf 72 720 Td (Sample report) Tj ET"
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(body) + body + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    data, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(data))
        data += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(data)
    data += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offs)
    data += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)
    with open(path, "wb") as f:
        f.write(data)


async def run_desktop(names: list[str], repeat: int, prof: Profiler) -> list[dict]:
    from app.core import database
    from app.services.desktop import settings_store as store
    from app.services.desktop.files import known_folders
    from app.services.desktop_mode import run_desktop_task
    from app.services.hitl_manager import HumanInterventionManager
    from app.services.llm_service import llm_service
    from app.services.task_lifecycle import TaskLifecycleManager
    from benchmarks.desktop.harness import top_windows

    await database.init_db()
    uid, sid = "speed-bench", "speed-bench-s"
    await store.set_prefs(uid, enabled=True)
    desktop = known_folders().get("desktop")
    tasks = desktop_tasks(desktop)
    from app.services.desktop import runtime as d_runtime
    prefetch_s = None
    if hasattr(d_runtime, "prefetch"):
        # what the server does at start-up (in the background); timed separately, not inside a task
        t = time.perf_counter()
        await d_runtime.prefetch()
        prefetch_s = round(time.perf_counter() - t, 2)
        print(f"  (installed-app list read at start-up in {prefetch_s}s)")
    scratch = os.path.join(desktop, SCRATCH)
    out = []
    for rep in range(repeat):
        for name in names:
            if name not in tasks:
                continue
            spec = tasks[name]
            shutil.rmtree(scratch, ignore_errors=True)
            if spec["setup"] in ("folder", "file", "pdf"):
                os.makedirs(scratch, exist_ok=True)
            if spec["setup"] == "file":
                open(os.path.join(scratch, "speed.txt"), "w", encoding="utf-8").write("Speed test ok")
            if spec["setup"] == "pdf":
                _make_pdf(os.path.join(scratch, "sample report.pdf"))
            before = {w["handle"] for w in top_windows()}
            events, asked = [], []

            async def emit(_s, p):
                events.append(p)
            lc = TaskLifecycleManager(emitter=emit)
            hitl = HumanInterventionManager(lc, emitter=emit)

            async def drive():
                while True:
                    for r in hitl.pending_for_session(sid):
                        a = "Allow once" if "Allow" in r.title else "Cancel"
                        asked.append(f"{r.title} -> {a}")
                        hitl.submit_response(session_id=sid, user_id=uid, intervention_id=r.intervention_id, text=a)
                    await asyncio.sleep(0.1)
            d = asyncio.create_task(drive())
            prof.reset()
            t0 = time.perf_counter()
            res, err = None, ""
            try:
                res = await asyncio.wait_for(run_desktop_task(text=spec["text"], llm=llm_service, hitl=hitl,
                                                              lifecycle=lc, task_id=f"speed-{time.time_ns()}",
                                                              session_id=sid, user_id=uid, emitter=emit,
                                                              stream_screenshots=True), 300)
            except Exception as exc:
                err = f"{type(exc).__name__}: {exc}"[:300]
            dur = time.perf_counter() - t0
            d.cancel()
            breakdown = prof.take()
            try:
                ok = bool(res) and spec["check"](res)
            except Exception:
                ok = False
            phases = {}
            for e in events:
                if e.get("type") == "desktop_status":
                    phases.setdefault(e.get("phase"), round(time.perf_counter() - t0, 2))
            rec = dict(id=name, env="desktop", repeat=rep, passed=ok, seconds=round(dur, 2),
                       outcome=(res.status if res else err), verified=bool(res and res.verified),
                       output=((res.output if res else err) or "")[:300], asked=asked, profile=breakdown,
                       steps=(res.steps if res else None), plan=(res.plan if res else None),
                       actions=[(e.get("output_summary") or e.get("label") or "")[:140] for e in events
                                if e.get("type") == "task_step_completed"][:40])
            out.append(rec)
            print(f"  {name:11} rep{rep} {'PASS' if ok else 'FAIL'} {dur:6.1f}s model={breakdown.get('model', {}).get('calls', 0)} "
                  f"({breakdown.get('model', {}).get('total_s', 0)}s) snap={breakdown.get('desktop_snapshot', {}).get('calls', 0)} "
                  f"({breakdown.get('desktop_snapshot', {}).get('total_s', 0)}s) shots={breakdown.get('screenshot', {}).get('calls', 0)} "
                  f"actions={breakdown.get('desktop_action', {}).get('calls', 0)} | {rec['output'][:90]}", flush=True)
            _close_new_windows(before, keep_procs={"chrome.exe"})
    shutil.rmtree(scratch, ignore_errors=True)
    for r in out:
        r["startup_app_prefetch_s"] = prefetch_s
    return out


def _close_new_windows(before: set, keep_procs: set) -> None:
    """Close only windows that appeared during the task (the benchmark's own Calculator etc.)."""
    try:
        import win32con
        import win32gui
        from benchmarks.desktop.harness import top_windows
        for w in top_windows():
            if w["handle"] not in before and (w.get("proc") or "").lower() not in keep_procs:
                win32gui.PostMessage(w["handle"], win32con.WM_CLOSE, 0, 0)
    except Exception:
        pass


# ── summary ──────────────────────────────────────────────────────────────────

def summarize(records: list[dict]) -> dict:
    by: dict = {}
    for r in records:
        by.setdefault(r["id"], []).append(r)
    tasks = {}
    for k, rs in by.items():
        secs = [r["seconds"] for r in rs]
        tasks[k] = {"env": rs[0]["env"], "runs": len(rs), "passed": sum(r["passed"] for r in rs),
                    "median_s": round(statistics.median(secs), 2), "min_s": min(secs), "max_s": max(secs),
                    "profile_avg": merge([r["profile"] for r in rs])}
    env = {}
    for e in ("browser", "desktop"):
        rs = [r for r in records if r["env"] == e]
        if not rs:
            continue
        prof = merge([r["profile"] for r in rs])
        env[e] = {"runs": len(rs), "passed": sum(r["passed"] for r in rs),
                  "success_rate": round(sum(r["passed"] for r in rs) / len(rs), 3),
                  "mean_s": round(statistics.mean(r["seconds"] for r in rs), 2),
                  "median_s": round(statistics.median(r["seconds"] for r in rs), 2),
                  "profile_avg": prof}
    return {"by_task": tasks, "by_env": env}


async def main(label: str, only: set, repeat: int, envs: set) -> None:
    import psutil
    prof = Profiler().install()
    proc = psutil.Process()
    proc.cpu_percent(None)
    records = []
    b_names = [n for n in ("B_SEARCH", "B_FORM", "B_DOWNLOAD", "B_ATTACH", "B_WEB") if not only or n in only]
    d_names = [n for n in ("D_FOLDER", "D_FILE", "D_RENAME", "D_FIND_PDF", "D_MARATHI", "D_HINDI", "D_CALC",
                           "D_CHROME") if not only or n in only]
    t0 = time.time()
    if "browser" in envs and b_names:
        print("Browser tasks:")
        records += await run_browser(b_names, repeat, prof)
    if "desktop" in envs and d_names:
        print("Desktop tasks:")
        records += await run_desktop(d_names, repeat, prof)
    prof.uninstall()
    summary = summarize(records)
    summary["harness_process"] = {"cpu_percent_avg": proc.cpu_percent(None),
                                  "rss_mb": round(proc.memory_info().rss / 2**20, 1)}
    from app.services.llm_service import llm_service
    doc = {"label": label, "when": datetime.now(timezone.utc).isoformat(), "wall_s": round(time.time() - t0, 1),
           "model": getattr(getattr(llm_service, "_primary", None), "_model", None) or
           str(getattr(llm_service, "provider_name", "")), "summary": summary, "records": records}
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, f"speed-{label}.json")
    json.dump(doc, open(path, "w", encoding="utf-8"), indent=1, ensure_ascii=False, default=str)
    print("\nSummary by environment:")
    for e, s in summary["by_env"].items():
        p = s["profile_avg"]
        print(f"  {e:8} {s['passed']}/{s['runs']} passed, mean {s['mean_s']}s, median {s['median_s']}s, "
              f"model calls {p.get('model', {}).get('calls')} ({p.get('model', {}).get('total_s')}s)")
    for k, s in summary["by_task"].items():
        print(f"  {k:11} {s['passed']}/{s['runs']} median {s['median_s']}s")
    print("wrote", path)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--only", default="")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--env", default="browser,desktop")
    a = ap.parse_args()
    asyncio.run(main(a.label, {x for x in a.only.split(",") if x}, a.repeat, set(a.env.split(","))))
