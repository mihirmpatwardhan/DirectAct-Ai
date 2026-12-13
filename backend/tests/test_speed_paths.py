"""Unit tests for the speed/accuracy paths: JSON repair and hedged model calls, multi-step plans (desktop and
browser), on-screen / on-page evidence checks, window-open waits, and opened-in-tab downloads."""
import asyncio
import time

import pytest

from app.services.browser.agent import _quotes_present, _rebind_refs
from app.services.browser.actions import _FetchedDownload, parse_action as b_parse
from app.services.browser.inspector import PageElement, PageSnapshot
from app.services.desktop.actions import split_follow_ups, parse_action as d_parse
from app.services.desktop.agent import DesktopAgent, _Ctx, shows_texts
from app.services.desktop.base import UIElement, UISnapshot, WindowInfo
from app.services.desktop.executor import DesktopExecutor, DesktopRunState
from app.services.desktop.files import FileAccessPolicy
from app.services.llm_service import LLMService, _extract_json, _repair_json


# ── model answers ────────────────────────────────────────────────────────────

def test_slightly_broken_json_is_repaired_without_touching_strings():
    assert _extract_json('{\n "a": [],\n    name: "",\n "b": 1}') == {"a": [], "name": "", "b": 1}
    t = '{"k": [],\n    - "extensions": [".pdf"],\n "x": "C:\\\\a - b: c, d",}'
    assert _extract_json(t) == {"k": [], "extensions": [".pdf"], "x": "C:\\a - b: c, d"}
    assert _repair_json('{"note": "key: value, - item"}') == '{"note": "key: value, - item"}'


class _Prov:
    def __init__(self, name, delay, result):
        self.provider_name, self.delay, self.result, self.calls = name, delay, result, 0

    async def complete_json(self, prompt):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return self.result


class _CB:
    is_available = True

    def __init__(self):
        self.ok = self.bad = 0


class _Rot:
    def __init__(self, provs):
        self.p = [(p, _CB()) for p in provs]

    def get_available(self, exclude=None):
        for prov, cb in self.p:
            if prov is not exclude:
                return prov, cb
        return None

    def mark_success(self, cb):
        cb.ok += 1

    def mark_failure(self, cb, is_quota=False):
        cb.bad += 1


def _svc(*provs):
    s = LLMService.__new__(LLMService)
    s._rotation_manager = _Rot(list(provs))
    return s


def test_a_hung_model_call_is_hedged_through_another_key():
    slow, fast = _Prov("slow", 5.0, {"a": 1}), _Prov("fast", 0.01, {"b": 2})
    svc = _svc(slow, fast)
    t = time.perf_counter()
    res = asyncio.run(svc._hedged_json(slow, "p", timeout=10, hedge_after=0.05))
    assert res == {"b": 2} and time.perf_counter() - t < 2


def test_an_unusable_answer_is_asked_again_not_returned_as_nothing():
    empty, good = _Prov("a", 0, {}), _Prov("b", 0, {"ok": True})
    assert asyncio.run(_svc(empty, good).complete_json("p")) == {"ok": True}
    both_empty = asyncio.run(_svc(_Prov("a", 0, {}), _Prov("b", 0, {})).complete_json("p"))
    assert both_empty.get("_error")


# ── desktop multi-step plans ─────────────────────────────────────────────────

def _snap(sid="s1", handle=1, els=(), dialogs=()):
    return UISnapshot(snapshot_id=sid, window=WindowInfo(handle=handle, title="Calculator", process_name="calc.exe",
                                                         process_id=1),
                      elements=list(els), dialogs=list(dialogs))


def _ctx():
    from app.services.desktop.agent import DesktopTaskSpec
    return _Ctx(task_id="t", session_id="s", user_id="u", spec=DesktopTaskSpec(goal="g"),
                state=DesktopRunState(), files=FileAccessPolicy([]))


def test_follow_ups_are_split_from_the_first_action():
    first, rest = split_follow_ups({"action": "click_element", "target": {"name": "Two"},
                                    "then": [{"action": "click_element", "target": {"name": "Plus"}}, "junk"]})
    assert first == {"action": "click_element", "target": {"name": "Two"}}
    assert rest == [{"action": "click_element", "target": {"name": "Plus"}}]
    assert d_parse(first).action == "click_element"


def test_planned_steps_run_only_while_nothing_unexpected_happens():
    agent = DesktopAgent.__new__(DesktopAgent)
    ctx = _ctx()
    base = _snap(els=[UIElement(ref="d1", role="Button", name="Plus")])
    ctx.queue, ctx.queue_snap = [{"action": "click_element", "target": {"name": "Plus"}},
                                 {"action": "click_element", "target": {"name": "Three"}}], base
    a = agent._next_planned(ctx, _snap(sid="s2", els=base.elements))
    assert a is not None and a.action == "click_element" and len(ctx.queue) == 1
    ctx.last_ok = False                                    # the step failed → the model decides again
    assert agent._next_planned(ctx, base) is None and ctx.queue == []
    ctx.queue, ctx.last_ok = [{"action": "press_key", "key": "enter"}], True
    assert agent._next_planned(ctx, _snap(handle=2)) is None      # another window in front
    ctx.queue = [{"action": "press_key", "key": "enter"}]
    dlg = WindowInfo(handle=9, title="Save", process_name="calc.exe", process_id=1)
    assert agent._next_planned(ctx, _snap(dialogs=[dlg])) is None  # a dialog appeared


def test_done_evidence_must_really_be_on_screen():
    snap = _snap(els=[UIElement(ref="d1", role="Text", name="Display is 100"),
                      UIElement(ref="d2", role="Edit", name="Notes", value="typed 999")])
    assert shows_texts(snap, ["Display is 100"]) == ["Display is 100"]
    assert shows_texts(snap, ["Display is 100", "Display is 7"]) == []
    assert shows_texts(snap, ["typed 999"]) == []               # text the agent typed is not proof
    assert shows_texts(snap, []) == []


def test_window_open_wait_follows_ui_conventions_not_app_names():
    short = DesktopExecutor.open_wait(UIElement(ref="d1", role="Button", name="Seven"))
    long_ = DesktopExecutor.open_wait(UIElement(ref="d2", role="Button", name="Save as..."))
    menu = DesktopExecutor.open_wait(UIElement(ref="d3", role="MenuItem", name="Zoom"))
    assert short < long_ and menu == long_


# ── browser ──────────────────────────────────────────────────────────────────

def _page(url, els, text=""):
    return PageSnapshot(url=url, title="t", text=text, headings=[], elements=els, signals={}, scroll={})


def test_planned_browser_refs_are_rebound_to_the_same_elements():
    old = _page("http://x/form", [PageElement("e1", "input", "textbox", "Full name", {"field": "fullname"}),
                                  PageElement("e2", "button", "button", "Complete registration", {})])
    new = _page("http://x/form", [PageElement("e1", "a", "link", "Home", {}),
                                  PageElement("e2", "input", "textbox", "Full name", {"field": "fullname"}),
                                  PageElement("e3", "button", "button", "Complete registration", {})])
    raw, why = _rebind_refs({"action": "click", "ref": "e2"}, old, new)
    assert not why and raw["ref"] == "e3" and b_parse(raw).ref == "e3"
    raw, why = _rebind_refs({"action": "fill_form", "fields": [{"ref": "e1", "value": "Sam"}]}, old, new)
    assert not why and raw["fields"][0]["ref"] == "e2"
    gone = _page("http://x/form", [PageElement("e1", "a", "link", "Home", {})])
    assert _rebind_refs({"action": "click", "ref": "e2"}, old, gone)[1]


def test_page_quotes_are_checked_against_the_page():
    sources = ["Kestrel 27-inch monitor $239.50   Vistra 27-inch monitor $289.00"]
    assert _quotes_present(["Kestrel 27-inch monitor $239.50"], sources)
    assert not _quotes_present(["Kestrel 27-inch monitor $199.00"], sources)
    assert not _quotes_present([], sources)


def test_a_file_opened_in_the_tab_gets_a_proper_name():
    assert _FetchedDownload("http://h/report.pdf", b"x", "application/pdf").suggested_filename == "report.pdf"
    assert _FetchedDownload("http://h/get?id=1", b"x", "application/pdf",
                            'attachment; filename="Annual Report.pdf"').suggested_filename == "Annual Report.pdf"
    assert _FetchedDownload("http://h/file", b"x", "application/pdf").suggested_filename == "file.pdf"


@pytest.mark.parametrize("raw", [{"action": "done", "summary": "ok", "evidence_text": "Display is 100"}])
def test_done_accepts_evidence_text(raw):
    assert d_parse(raw).evidence_text == ["Display is 100"]
    assert b_parse(raw).evidence_text == ["Display is 100"]
