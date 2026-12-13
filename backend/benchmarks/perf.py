"""
Where the time goes in a real task: counts and wall-clock time of every model call, page/UI inspection, screenshot,
window listing, app discovery and executed action, measured by wrapping the real functions (nothing is stubbed).

    prof = Profiler(); prof.install()
    ... run a task ...
    report = prof.take()      # {"model": {"calls": 3, "total_s": 4.1, ...}, "inspect": {...}, ...}
    prof.uninstall()

Used by benchmarks/speed.py. The wrappers only time and count; they never change arguments or results.
"""
from __future__ import annotations

import functools
import inspect
import time
from collections import defaultdict
from typing import Any


class Profiler:
    def __init__(self) -> None:
        self._patches: list[tuple[Any, str, Any]] = []
        self.reset()

    def reset(self) -> None:
        self.stats: dict[str, dict] = defaultdict(lambda: {"calls": 0, "total_s": 0.0, "max_s": 0.0})
        self.events: list[tuple[float, str, float]] = []
        self.t0 = time.perf_counter()

    # ── wrapping ─────────────────────────────────────────────────────────────
    def _note(self, key: str, dt: float) -> None:
        s = self.stats[key]
        s["calls"] += 1
        s["total_s"] += dt
        s["max_s"] = max(s["max_s"], dt)
        self.events.append((time.perf_counter() - self.t0 - dt, key, dt))

    def wrap(self, owner: Any, attr: str, key: str) -> None:
        orig = getattr(owner, attr, None)
        if orig is None or getattr(orig, "_perf_wrapped", False):
            return
        prof = self
        if inspect.iscoroutinefunction(orig):
            @functools.wraps(orig)
            async def wrapper(*a, **kw):
                t = time.perf_counter()
                try:
                    return await orig(*a, **kw)
                finally:
                    prof._note(key, time.perf_counter() - t)
        else:
            @functools.wraps(orig)
            def wrapper(*a, **kw):
                t = time.perf_counter()
                try:
                    return orig(*a, **kw)
                finally:
                    prof._note(key, time.perf_counter() - t)
        wrapper._perf_wrapped = True          # type: ignore[attr-defined]
        self._patches.append((owner, attr, orig))
        setattr(owner, attr, wrapper)

    def install(self) -> "Profiler":
        import importlib
        llm_mod = importlib.import_module("app.services.llm_service")
        from app.services.browser import actions as b_actions
        from app.services.browser import agent as b_agent
        from app.services.browser import inspector as b_inspector
        from app.services.desktop import discovery, executor as d_exec, uia_windows
        svc = llm_mod.llm_service
        self.wrap(svc, "complete_json", "model")
        self.wrap(svc, "complete", "model_text")
        # browser
        self.wrap(b_inspector, "inspect_page", "browser_inspect")
        self.wrap(b_agent, "inspect_page", "browser_inspect")
        self.wrap(b_actions.BrowserActionExecutor, "execute", "browser_action")
        self.wrap(b_agent.BrowserAgent, "_screenshot", "screenshot")
        # desktop
        A = getattr(uia_windows, "WindowsUIAAdapter", None)
        if A is None:
            for name in dir(uia_windows):
                obj = getattr(uia_windows, name)
                if isinstance(obj, type) and hasattr(obj, "snapshot") and hasattr(obj, "capture_window"):
                    A = obj
                    break
        if A is not None:
            self.wrap(A, "snapshot", "desktop_snapshot")
            self.wrap(A, "capture_window", "screenshot")
            self.wrap(A, "list_windows", "list_windows")
            self.wrap(A, "document_text", "document_text")
            self.wrap(A, "focus_window", "focus_window")
        self.wrap(d_exec.DesktopExecutor, "execute", "desktop_action")
        self.wrap(discovery.CapabilityRegistry, "discover", "app_discovery")
        return self

    def uninstall(self) -> None:
        for owner, attr, orig in reversed(self._patches):
            setattr(owner, attr, orig)
        self._patches.clear()

    def take(self) -> dict:
        out = {k: {"calls": v["calls"], "total_s": round(v["total_s"], 3), "max_s": round(v["max_s"], 3),
                   "avg_s": round(v["total_s"] / v["calls"], 3) if v["calls"] else 0.0}
               for k, v in sorted(self.stats.items())}
        self.reset()
        return out


def merge(reports: list[dict]) -> dict:
    """Average several runs' profiler reports (per key: mean calls, mean total seconds)."""
    keys = {k for r in reports for k in r}
    n = len(reports) or 1
    return {k: {"calls": round(sum(r.get(k, {}).get("calls", 0) for r in reports) / n, 1),
                "total_s": round(sum(r.get(k, {}).get("total_s", 0.0) for r in reports) / n, 2)}
            for k in sorted(keys)}
