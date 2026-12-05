"""Review and investigation tasks. Publishing a task is an insert."""

from __future__ import annotations

import json

from sqlalchemy import text

from adjudicator.db import adjudicator_engine
from adjudicator.errors import AdjudicationError
from adjudicator.events import record_event


def thread_id(claim_id: str, attempt: int) -> str:
    return f"{claim_id}:{attempt}"


def ensure_task(claim_id: str, attempt: int, task_type: str, summary: dict, risk: float) -> None:
    body = {**summary, "thread_id": thread_id(claim_id, attempt), "adjudication_attempt": attempt}
    with adjudicator_engine().begin() as conn:
        found = conn.execute(
            text(
                """
                SELECT 1 FROM adjudication.review_tasks
                WHERE claim_id = :claim_id
                  AND task_type = :task_type
                  AND summary->>'thread_id' = :thread_id
                """
            ),
            {"claim_id": claim_id, "task_type": task_type, "thread_id": thread_id(claim_id, attempt)},
        ).first()
        if found:
            return
        conn.execute(
            text(
                """
                INSERT INTO adjudication.review_tasks (claim_id, summary, risk_score, status, task_type)
                VALUES (:claim_id, CAST(:summary AS jsonb), :risk, 'OPEN', :task_type)
                """
            ),
            {
                "claim_id": claim_id,
                "summary": json.dumps(body),
                "risk": risk,
                "task_type": task_type,
            },
        )


def mark_done(claim_id: str, attempt: int, task_type: str) -> None:
    with adjudicator_engine().begin() as conn:
        conn.execute(
            text(
                """
                UPDATE adjudication.review_tasks
                SET status = 'DONE'
                WHERE claim_id = :claim_id
                  AND task_type = :task_type
                  AND summary->>'thread_id' = :thread_id
                  AND status <> 'DONE'
                """
            ),
            {"claim_id": claim_id, "task_type": task_type, "thread_id": thread_id(claim_id, attempt)},
        )


def _attempt_of(summary) -> int:
    if isinstance(summary, str):
        summary = json.loads(summary)
    attempt = summary.get("adjudication_attempt") if isinstance(summary, dict) else None
    try:
        return max(int(attempt), 1)
    except (TypeError, ValueError):
        return 1


def release_expired() -> list[dict]:
    with adjudicator_engine().begin() as conn:
        rows = conn.execute(
            text(
                """
                WITH expired AS (
                    SELECT task_id, claim_id, assignee, summary
                    FROM adjudication.review_tasks
                    WHERE status = 'IN_REVIEW'
                      AND picked_at < now() - interval '30 minutes'
                    FOR UPDATE
                )
                UPDATE adjudication.review_tasks AS task
                SET status = 'OPEN', assignee = NULL, picked_at = NULL
                FROM expired
                WHERE task.task_id = expired.task_id
                RETURNING expired.task_id, expired.claim_id, expired.assignee, expired.summary
                """
            )
        ).mappings()
        released = [dict(row) for row in rows]
    for row in released:
        record_event(
            row["claim_id"],
            _attempt_of(row["summary"]),
            "",
            "REVIEW_RELEASED",
            {"assignee": row["assignee"], "task_id": row["task_id"]},
        )
    return released


def pick_up(task_id: int, assignee: str, role: str) -> dict:
    release_expired()
    with adjudicator_engine().begin() as conn:
        current = conn.execute(
            text(
                """
                SELECT claim_id, summary, task_type
                FROM adjudication.review_tasks
                WHERE task_id = :task_id
                """
            ),
            {"task_id": task_id},
        ).mappings().first()
        if current is None:
            raise AdjudicationError(404, "Task not found")
        owner = "reviewer" if current["task_type"] == "REVIEW" else "investigator"
        if role != owner:
            raise AdjudicationError(403, "This queue belongs to someone else")
        updated = conn.execute(
            text(
                """
                UPDATE adjudication.review_tasks
                SET status = 'IN_REVIEW', assignee = :assignee, picked_at = now()
                WHERE task_id = :task_id AND status = 'OPEN'
                RETURNING claim_id
                """
            ),
            {"task_id": task_id, "assignee": assignee},
        ).mappings().first()
        if updated is None:
            raise AdjudicationError(409, "Someone else already took this task")
        claim_id = updated["claim_id"]
        summary = current["summary"]
    record_event(
        claim_id,
        _attempt_of(summary),
        "",
        "REVIEW_PICKED_UP",
        {"assignee": assignee, "task_id": task_id},
    )
    return {"task_id": task_id, "assignee": assignee, "status": "IN_REVIEW"}
