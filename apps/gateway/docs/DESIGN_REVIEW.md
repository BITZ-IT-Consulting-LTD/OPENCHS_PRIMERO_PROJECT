# Design review record

Tracks the review of [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) by the BITZ and Primero technical leads
(#36). An acceptance is recorded here only with its date, the person who gave it and where it was
given (meeting minutes or a written reply). Nothing is recorded on anyone's behalf.

## Status

| Item | Status (22 December 2026) |
|---|---|
| Design document | Complete for D3. Section 1.2 sets the scope and section 18.2 lists the decisions still needed from other parties |
| BITZ technical review | Internal; changes are made through reviewed pull requests |
| Primero technical review | **Not yet recorded.** Waiting for Primero to nominate a developer contact (S5 action 5) and to review |
| Primero acceptance | **Not yet given** |

## What we ask Primero to confirm

These are the points where the design depends on how the Lesotho Primero deployment behaves. Each was
built from Primero's v2.16 source and checked against the mock and, where possible, the Lesotho demo
instance. Design section 18.1 gives the evidence for each.

| # | Question | Design section |
|---|---|---|
| 1 | Authentication mode on Lesotho (native login or an external identity provider), whether CSRF protection is on, and that the proxy forwards `Authorization` and cookies | 7.1, 18.1 (T-13) |
| 2 | The integration role: scope `self`; read and write on the mapped and consent fields and the notes form; refer; no export | 13, 18.1 (T-06, T-14) |
| 3 | Create Referral as two calls: create the case with a client UUID, then refer it. A lost reply is reconciled by reading the case by that UUID before anything is sent again | 8.5, 9.2 |
| 4 | Send Update as `PATCH /cases/{id}`, with notes added as subform rows that carry their own `unique_id`, so a repeat never duplicates a note | 8.6, 18.1 (T-05) |
| 5 | The read-back after each write, to catch fields Primero drops silently when the role cannot write them | 7.2, 18.1 (T-14) |
| 6 | The recipient user for each service, and their `receive_referral` permission | 18.1 (T-09) |
| 7 | Never calling `DELETE /tokens`, because it would end the account's other sessions | 7.1 |
| 8 | The deployed release, and any local changes to the case API | 18.1 |

## Comments received

| Date | From | Comment | Response |
|---|---|---|---|
| | | None recorded yet | |

## How to record the acceptance

When Primero accepts the design:
1. Add a row to "Comments received" for each comment, with the response or the design change it led to.
2. Fill in the status table with the date, the name and role of the person accepting, and the
   reference (minutes, email subject).
3. Tick the first acceptance criterion on #36 with a link to the commit.
