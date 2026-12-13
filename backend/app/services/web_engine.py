"""
Web Automation Engine — entry point for browser tasks
=====================================================
Runs a task with the AI Browser Agent (services/browser/agent.py) on the agent
tab of the persistent, user-authorized Chrome session (browser_session.py).

The engine NEVER closes the browser, its context or its tabs: a finished,
failed, cancelled or timed-out task leaves Chrome exactly as it is.
"""
import logging
from typing import Any

from app.services.browser.agent import BrowserAgent
from app.services.hitl_manager import hitl_manager, task_lifecycle
from app.services.llm_service import llm_service

logger = logging.getLogger(__name__)


class WebAutomationEngine:
    def __init__(self) -> None:
        self.agent = BrowserAgent(llm=llm_service, hitl=hitl_manager, lifecycle=task_lifecycle)

    async def run_task(
        self,
        task_query: str,
        url: str = "",
        session_id: str = "",
        task_id: str = "",
        page: Any = None,
        prior_context: list[str] | None = None,
        resume_answers: list[dict] | None = None,
        preapproved: dict | None = None,
    ) -> dict:
        from app.services.execution_mode import BROWSER, ModeViolation, require_mode
        try:
            require_mode(task_id, BROWSER, "browser task")   # a Desktop-mode task can never drive the browser
        except ModeViolation as exc:
            return {"success": False, "error": str(exc), "steps": 0, "mode_violation": True}
        if page is None:
            return {"success": False, "error": "No browser page is available for this task.", "steps": 0}
        result = await self.agent.run(
            task_id=task_id, session_id=session_id, instruction=task_query or url, page=page,
            start_url=url or None, prior_context=prior_context, resume_answers=resume_answers,
            preapproved=preapproved,
        )
        out = {"success": result.success, "output": result.summary, "steps": result.steps,
               "verified": result.verified, "verified_by": result.verified_by,
               "final_url": result.final_url, "extracted": result.extracted,
               "state": result.state, "brief": result.brief, "outcome": result.outcome}
        if not result.success:
            out["error"] = result.summary
        return out


web_engine = WebAutomationEngine()
