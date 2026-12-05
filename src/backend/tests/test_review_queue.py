"""Review queue lock, lease, and the portal decision that resumes the graph."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from adjudicator.db import adjudicator_engine
from adjudicator.errors import AdjudicationError
from adjudicator.service import resume_investigation, resume_review, start_run
from adjudicator.standin import clear_stand_in, set_stand_in
from adjudicator.tasks import pick_up, release_expired
from adjudicator.tools import payer
from portal.app.ui import InvestigationResult, ReviewDecision, claim_task, decide_task, investigate_task


def _result(verdict: str, confidence: float = 0.95, reasons=None) -> dict:
    return {
        "verdict": verdict,
        "confidence": confidence,
        "reasons": reasons or [verdict],
        "evidence": [],
        "error": None,
        "details": {},
    }


class Recorder:
    def __init__(self):
        self.transitions: list[dict] = []
        self.claims: dict[str, dict] = {}

    def get_claim(self, claim_id: str, attempt: int, correlation_id: str) -> dict:
        return self.claims[claim_id]

    def request_transition(self, claim_id, attempt, from_status, to_status, reason_code, reason, issues, correlation_id):
        self.transitions.append({"from_status": from_status, "to_status": to_status})
        return "applied"


def _claim(claim_id: str) -> dict:
    return {
        "claim_id": claim_id,
        "member_id": "M-100",
        "policy_id": "POL-1",
        "diagnosis_codes": ["M54.5"],
        "total_billed": "120.00",
        "lines": [{"line_no": 1, "cpt_code": "99213", "billed_amount": "120.00"}],
    }


def _request(user_id: str, role: str):
    user = {
        "user_id": user_id,
        "email": f"{user_id}@example.test",
        "display_name": user_id,
        "role": role,
        "actor_type": "user",
        "submitter_id": None,
    }
    return SimpleNamespace(headers={}, state=SimpleNamespace(auth_checked=True, auth_user=user))


def _local_adjudicator(path: str, payload: dict) -> dict:
    try:
        if path == "/review-tasks/release-expired":
            return {"released": len(release_expired())}
        if path.startswith("/review-tasks/") and path.endswith("/claim"):
            task_id = int(path.strip("/").split("/")[1])
            return pick_up(task_id, payload["assignee"], payload["role"])
        parts = path.strip("/").split("/")
        claim_id, attempt = parts[1], int(parts[2])
        if path.endswith("/review-decision"):
            return resume_review(
                claim_id,
                attempt,
                payload["decision"],
                float(payload["allowed_amount"]),
                payload["reviewer"],
                payload["notes"],
            )
        if path.endswith("/investigation-result"):
            return resume_investigation(
                claim_id,
                attempt,
                payload["outcome"],
                payload["notes"],
                payload.get("investigator") or "",
            )
    except AdjudicationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    raise AssertionError(path)


def _targets(recorder: Recorder) -> list[str]:
    return [row["to_status"] for row in recorder.transitions]


def _task(claim_id: str, task_type: str) -> dict:
    with adjudicator_engine().connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT task_id, status, assignee, task_type
                FROM adjudication.review_tasks
                WHERE claim_id = :claim_id AND task_type = :task_type
                ORDER BY task_id DESC
                LIMIT 1
                """
            ),
            {"claim_id": claim_id, "task_type": task_type},
        ).mappings().first()
    assert row is not None
    return dict(row)


def _events(claim_id: str, event_type: str) -> list[dict]:
    with adjudicator_engine().connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT payload
                FROM adjudication.adjudication_event
                WHERE claim_id = :claim_id AND event_type = :event_type
                ORDER BY event_id
                """
            ),
            {"claim_id": claim_id, "event_type": event_type},
        ).mappings()
        return [dict(row)["payload"] for row in rows]


def _outbox(claim_id: str) -> list[dict]:
    with adjudicator_engine().connect() as conn:
        rows = conn.execute(
            text("SELECT payload FROM adjudication.outbox WHERE claim_id = :claim_id ORDER BY id"),
            {"claim_id": claim_id},
        ).mappings()
        return [dict(row)["payload"] for row in rows]


@pytest.fixture
def recorder(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(payer, "get_claim", rec.get_claim)
    monkeypatch.setattr(payer, "request_transition", rec.request_transition)
    monkeypatch.setattr("portal.app.ui._notify_adjudicator", _local_adjudicator)
    yield rec
    clear_stand_in()


def _begin(recorder: Recorder) -> str:
    claim_id = f"CLM-REV-{uuid4().hex[:12]}"
    recorder.claims[claim_id] = _claim(claim_id)
    return claim_id


def _pause_for_review(recorder: Recorder) -> tuple[str, int]:
    claim_id = _begin(recorder)
    set_stand_in(claim_id, "policy_compliance", _result("COVERED"))
    set_stand_in(claim_id, "fraud_detection", _result("CLEAR"))
    set_stand_in(claim_id, "medical_necessity", _result("NECESSARY"))
    start_run(claim_id, 1, "sub", "corr")
    task = _task(claim_id, "REVIEW")
    assert task["status"] == "OPEN"
    return claim_id, int(task["task_id"])


def _pause_for_investigation(recorder: Recorder) -> tuple[str, int]:
    claim_id = _begin(recorder)
    set_stand_in(claim_id, "policy_compliance", _result("COVERED"))
    set_stand_in(claim_id, "fraud_detection", _result("FLAGGED", 0.91, ["Unusual units."]))
    start_run(claim_id, 1, "sub", "corr")
    task = _task(claim_id, "INVESTIGATION")
    assert task["status"] == "OPEN"
    return claim_id, int(task["task_id"])


def test_two_reviewers_cannot_take_the_same_task(recorder):
    claim_id, task_id = _pause_for_review(recorder)
    first = claim_task(task_id, _request("REV-01", "reviewer"))
    assert first["status"] == "IN_REVIEW"
    assert first["assignee"] == "REV-01"
    with pytest.raises(HTTPException) as caught:
        claim_task(task_id, _request("REV-02", "reviewer"))
    assert caught.value.status_code == 409
    task = _task(claim_id, "REVIEW")
    assert task["assignee"] == "REV-01"
    assert task["status"] == "IN_REVIEW"
    picked = _events(claim_id, "REVIEW_PICKED_UP")
    assert len(picked) == 1
    assert picked[0]["assignee"] == "REV-01"


def test_only_the_assignee_can_decide(recorder):
    claim_id, task_id = _pause_for_review(recorder)
    claim_task(task_id, _request("REV-01", "reviewer"))
    with pytest.raises(HTTPException) as caught:
        decide_task(task_id, ReviewDecision(decision="APPROVED", allowed_amount="80", notes="no"), _request("REV-02", "reviewer"))
    assert caught.value.status_code == 403
    assert "APPROVED" not in _targets(recorder)
    assert "DENIED" not in _targets(recorder)
    assert _outbox(claim_id) == []


def test_approval_resumes_once(recorder):
    claim_id, task_id = _pause_for_review(recorder)
    claim_task(task_id, _request("REV-01", "reviewer"))
    body = ReviewDecision(decision="APPROVED", allowed_amount="80", notes="ok")
    decided = decide_task(task_id, body, _request("REV-01", "reviewer"))
    assert decided["adjudicator"] == "resumed"
    assert decided["detail"] == "Approved. The adjudicator recorded the final decision."
    assert "APPROVED" in _targets(recorder)
    assert _outbox(claim_id)[0]["decision"] == "APPROVED"
    assert len(_outbox(claim_id)) == 1
    assert _task(claim_id, "REVIEW")["status"] == "DONE"
    assert len(_events(claim_id, "REVIEW_DECIDED")) == 1
    with pytest.raises(HTTPException) as caught:
        decide_task(task_id, body, _request("REV-01", "reviewer"))
    assert caught.value.status_code == 403
    assert len(_outbox(claim_id)) == 1
    assert len(_events(claim_id, "REVIEW_DECIDED")) == 1
    assert _targets(recorder).count("APPROVED") == 1


def test_denial_resumes_the_graph(recorder):
    claim_id, task_id = _pause_for_review(recorder)
    claim_task(task_id, _request("REV-01", "reviewer"))
    decided = decide_task(
        task_id,
        ReviewDecision(decision="DENIED", allowed_amount="0", notes="not necessary"),
        _request("REV-01", "reviewer"),
    )
    assert decided["detail"] == "Denied. The adjudicator recorded the final decision."
    assert "DENIED" in _targets(recorder)
    assert _targets(recorder).count("DENIED") == 1
    assert _outbox(claim_id)[0]["decision"] == "DENIED"
    assert len(_outbox(claim_id)) == 1
    assert _task(claim_id, "REVIEW")["status"] == "DONE"


def test_expired_lease_returns_the_task(recorder):
    claim_id, task_id = _pause_for_review(recorder)
    claim_task(task_id, _request("REV-01", "reviewer"))
    with adjudicator_engine().begin() as conn:
        conn.execute(
            text(
                """
                UPDATE adjudication.review_tasks
                SET picked_at = now() - interval '31 minutes'
                WHERE task_id = :task_id
                """
            ),
            {"task_id": task_id},
        )
    with pytest.raises(HTTPException) as caught:
        decide_task(
            task_id,
            ReviewDecision(decision="APPROVED", allowed_amount="80", notes="late"),
            _request("REV-01", "reviewer"),
        )
    assert caught.value.status_code == 403
    task = _task(claim_id, "REVIEW")
    assert task["status"] == "OPEN"
    assert task["assignee"] is None
    released = _events(claim_id, "REVIEW_RELEASED")
    assert len(released) == 1
    assert released[0]["assignee"] == "REV-01"
    assert "APPROVED" not in _targets(recorder)
    assert "DENIED" not in _targets(recorder)


def test_confirmed_investigation_waits_for_review(recorder):
    claim_id, task_id = _pause_for_investigation(recorder)
    claim_task(task_id, _request("INV-01", "investigator"))
    result = investigate_task(
        task_id,
        InvestigationResult(outcome="CONFIRMED", notes="pattern matches"),
        _request("INV-01", "investigator"),
    )
    assert result["adjudicator"] == "resumed"
    assert "DENIED" not in _targets(recorder)
    assert "PENDING_REVIEW" in _targets(recorder)
    assert _task(claim_id, "INVESTIGATION")["status"] == "DONE"
    assert _task(claim_id, "REVIEW")["status"] == "OPEN"
    recorded = _events(claim_id, "INVESTIGATION_RESULT")
    assert len(recorded) == 1
    assert recorded[0]["outcome"] == "CONFIRMED"
    assert recorded[0]["investigator"] == "INV-01"
    assert _outbox(claim_id) == []
