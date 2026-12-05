---
name: Phase 13 human review
overview: The portal keeps the review and investigation screens and proxies the actions. The adjudicator becomes the only writer of review tasks and adjudication events, so one pickup wins, a decision resumes the paused run, and the payer service sets APPROVED or DENIED.
todos:
  - id: second-reviewer
    content: Add REV-02 (reviewer2@example.test) to the seed and the sign-in demo list
    status: completed
  - id: pickup-lease
    content: Move atomic pickup and the 30-minute release into the adjudicator; portal proxies and stops updating review_tasks
    status: completed
  - id: resume-once
    content: Decision and investigation callbacks resume the graph once; investigation marks the task done; portal does not insert a second event
    status: completed
  - id: prove-done-when
    content: Test the lock, the expired lease, and APPROVED or DENIED through the portal callback
    status: completed
isProject: false
---

# Phase 13 — Human review and investigation

Done when: two reviewers cannot take the same task, a decision resumes the graph, and the claim reaches `APPROVED` or `DENIED`.

Out of scope: the golden path (phase 14), payment, letters, notifications, and service JWT (phase 15). No new port, schema, or SQL file. Policy, fraud, and medical necessity stay as they are. The fraud assistant on the case page stays as it is.

## Behavior

The screens already exist. [QueuePage.tsx](src/frontend/src/pages/review/QueuePage.tsx) lists `OPEN` tasks for `REVIEW` and `INVESTIGATION`, sorted by `risk_score`. [CasePage.tsx](src/frontend/src/pages/review/CasePage.tsx) picks a task up, shows the 30-minute lease, and posts a decision or an investigation outcome. The browser keeps calling the portal on 47110.

The graph already pauses. [investigation](src/backend/adjudicator/nodes/run.py) and [human_review](src/backend/adjudicator/nodes/run.py) insert an `OPEN` task, then `interrupt()`. [resume_review](src/backend/adjudicator/service.py) and [resume_investigation](src/backend/adjudicator/service.py) continue that thread. A second callback for a finished pause returns `ignored`. `decide` asks the payer service for `PENDING_REVIEW → APPROVED` or `DENIED` and emits one `AdjudicationDecided`. The payer service stays the only writer of `claims.*`.

What is wrong today is who writes the queue. [ui.py](src/backend/portal/app/ui.py) updates `adjudication.review_tasks` and inserts `adjudication.adjudication_event` for pickup, the decision, and the investigation result. The graph inserts `REVIEW_DECIDED` and `INVESTIGATION_RESULT` as well, so one human action becomes two audit rows. An investigation resume never marks its task `DONE` inside the graph. The lease update runs on list, read, and pickup, and a decision can still be accepted after the 30 minutes if nobody has listed the queue. There is one reviewer account, `REV-01`, so the lock cannot be shown with two people.

```mermaid
sequenceDiagram
    participant UI as PortalUI
    participant Portal as PortalAPI
    participant Adj as Adjudicator
    participant Payer as PayerService
    UI->>Portal: POST /review-tasks/{id}/claim
    Portal->>Adj: atomic pickup
    Adj-->>Portal: IN_REVIEW or 409
    UI->>Portal: POST decision or investigation
    Portal->>Adj: release expired leases, then resume
    Adj->>Payer: PENDING_REVIEW to APPROVED or DENIED
    Adj-->>Portal: resumed, task DONE
```

**Who writes what.** The portal reads the queue (it already joins `claims.claim`, `claims.member`, and `claims.provider` for the table) and proxies pickup, release, and resume over HTTP. It stops updating `review_tasks` and stops inserting `adjudication_event`. The adjudicator writes `adjudication.*` through [tasks.py](src/backend/adjudicator/tasks.py) and [events.py](src/backend/adjudicator/events.py). The payer service writes the claim status only when `decide` calls `POST /claims/{id}/transitions`.

**Pickup and lease.** Add `POST /review-tasks/{task_id}/claim` on the adjudicator (47113). Body is the signed-in person: `assignee` and `role`. A `REVIEW` task accepts `reviewer`. An `INVESTIGATION` task accepts `investigator`. The handler releases expired leases, then runs one update: `OPEN → IN_REVIEW`, `assignee`, `picked_at = now()`, and only where `status = 'OPEN'`. One row means that person has it and the adjudicator inserts `REVIEW_PICKED_UP` with the assignee in the payload. Zero rows is 409. Add `POST /review-tasks/release-expired` for the same 30-minute update the design already specifies. Each row it returns to `OPEN` inserts one `REVIEW_RELEASED`. The portal calls release before listing, before opening a case, before pickup, and before a decision or an investigation result. After a release, the old assignee no longer matches `IN_REVIEW`, so the decision is rejected and the task can be picked up again.

**Decision and investigation.** The portal routes stay `POST /review-tasks/{id}/decision` and `POST /review-tasks/{id}/investigation`. They release expired leases, require `IN_REVIEW` and the current assignee, then call the existing adjudicator callbacks. The review callback already carries `decision`, `allowed_amount`, `reviewer`, and `notes`. Add `investigator` to the investigation callback so the graph’s `INVESTIGATION_RESULT` payload names the person. After a real resume, `human_review` keeps marking the review task `DONE`. `investigation` marks the investigation task `DONE` the same way, before routing continues. `CONFIRMED` still goes to human review with a deny recommendation and does not set `DENIED`. `CLEARED` still follows the existing join rules. The recommendation on the summary stays a recommendation. `APPROVED` and `DENIED` happen only when the reviewer submits and `decide` asks the payer service.

Remove the portal’s second write: the `DONE` update, the summary patch, and the extra `REVIEW_DECIDED` / `INVESTIGATION_RESULT` insert. The graph’s `once=True` event is the audit row. The portal returns the adjudicator’s result and the same detail strings the case page already shows.

**Second reviewer.** Add `REV-02` / `reviewer2@example.test` in [db/seed.py](db/seed.py), with the same demo password, and a button on [LoginPage.tsx](src/frontend/src/pages/login/LoginPage.tsx). Re-seed is safe to run again. No new role.

The queue and case screens stay. Their portal paths stay. A 409 on pickup still surfaces as “Already taken”.

## Test from the UI

Postgres, RabbitMQ, portal, payer, and adjudicator are running. Vite is 47117. Re-run the seed so `reviewer2@example.test` exists. Use a claim the graph has already paused on a `REVIEW` task (a covered, clear, necessary claim from the phase 12 walk, or any open review task).

1. Sign in as `reviewer@example.test`. Open the work queue. The open task is listed with the higher risk first. Pick it up. The case shows the assignee and the lease time left.
2. Sign in as `reviewer2@example.test` in a second session. Open the same task. Pickup fails, and the task stays with `REV-01`.
3. As `reviewer@example.test`, submit **Approved** with an allowed amount. The notice says the adjudicator recorded the decision. The claim status becomes `APPROVED`. The task leaves the open queue.
4. On another paused review task, submit **Denied**. The claim status becomes `DENIED`. The claim was still `PENDING_REVIEW` until that submit.

## Checks

Pytest in `src/backend/tests/test_review_queue.py`. Build the paused run the same way [test_adjudicator_graph.py](src/backend/tests/test_adjudicator_graph.py) does (payer client stubbed, stand-in agents), then call the portal routes. Existing routing tests stay as they are.

- Two reviewers call pickup on one `OPEN` task. The first gets `IN_REVIEW`. The second gets 409. `assignee` is the first reviewer. One `REVIEW_PICKED_UP` row.
- The other reviewer, and a reviewer who never picked the task up, get 403 on the decision. The stub records no `APPROVED` or `DENIED`.
- The assignee’s `APPROVED` resumes the run. The stub records `PENDING_REVIEW → APPROVED`. One `AdjudicationDecided`. The task is `DONE`. A second submit does not add a second decision or a second `REVIEW_DECIDED`.
- The assignee’s `DENIED` records `PENDING_REVIEW → DENIED` and one outbox row.
- `picked_at` older than 30 minutes: release returns the task to `OPEN`, clears the assignee, and inserts one `REVIEW_RELEASED`. A decision from the old assignee is rejected.
- An investigator’s `CONFIRMED` resumes the run into a `REVIEW` task and does not request `DENIED`. The investigation task is `DONE`. One `INVESTIGATION_RESULT`.
