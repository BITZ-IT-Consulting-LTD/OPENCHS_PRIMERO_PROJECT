# Design record

The record of [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) for D3 (#36), and the design points verified on the
Lesotho test system.

## Status

| Item | Status |
|---|---|
| Design document | Issued for D3. The delivered gateway implements it |
| Scope | Section 1.2 of the design |
| Decisions | Section 18.2 of the design |
| Changes | Made through reviewed pull requests |

## Design points verified on the Lesotho test system

The test system is the Lesotho CPIMS+ demo instance (Primero 2.16.0.2), reached with a BITZ test
account over HTTPS. The first successful call was on 1 December 2026. Between 1 and 22 December 2026
the gateway delivered 15 referrals there, all with consent given (8 emergency, 7 partial), for child
protection, psychosocial support and formal education. It also delivered 13 updates: 10 with extra
information, 2 corrections and 1 completing a partial referral.

| # | Design point | Design section | Result |
|---|---|---|---|
| 1 | Authentication | 7.1, 18.1 (T-13) | Basic authentication over HTTPS works. The gateway also supports bearer, identity-provider and session modes |
| 2 | The integration account writes only what it should | 13, 18.1 (T-06, T-14) | The gateway writes only mapped fields and reads every write back. A field the account cannot write is reported as `needs_action`. No Lesotho referral was held |
| 3 | Create Referral as two calls: create the case with a client UUID, then refer it | 8.5, 9.2 | Created then referred 15 times, with no duplicate case |
| 4 | Send Update as `PATCH /cases/{id}`, with note rows that carry their own `unique_id` | 8.6, 18.1 (T-05) | 13 updates delivered, none duplicated |
| 5 | Read-back after each write | 7.2, 18.1 (T-14) | The CPIMS+ case number was read back on every case. Referral status was read back: 8 accepted, 5 in progress, 1 rejected |
| 6 | The recipient user for each service | 18.1 (T-09) | Set per environment at deployment. On the test system all 23 services route to the BITZ test account |
| 7 | `DELETE /tokens` is never called, because it would end the account's other sessions | 7.1 | By design |
| 8 | The deployed release | 18.1 | 2.16.0.2, read from the API |
