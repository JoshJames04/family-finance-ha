# System Architecture — Family Finance

**Status:** Proposed reference architecture — decisions tracked in
[ADRs](adr/). This document is the map; ADRs are the authority for each call.

## Local category suggestions

The optional payee classifier runs in the backend process. It creates an in-memory
word-frequency index for each account encountered in a categorisation pass. Up to
4,096 recent category-bearing audit events supply examples. Each transaction
contributes at most once, and only when the latest explicit choice matches its
current category. Archived categories, transfers, void rows and authored splits
are excluded. Existing history without a recorded user choice supplies no evidence.

A word needs two confirmations and a single consistent category to vote. The
winning category needs 90% of the votes to be suggested. This score measures
agreement among words and is not a calibrated probability. Rules and provider
mappings retain priority. Rebuilding the index on the next pass incorporates
corrections and refreshes existing classifier suggestions, including clearing a
prediction that became ambiguous. Suggestions from rules and providers retain
their provenance. Review shows eligible uncategorised rows even when the model abstains.
A user confirms or changes the category using the normal audited transaction edit.

The account-scoped `GET /api/v1/categorisation/classifier/quality?account_id=…`
returns total, suggested and correct counts for the newest fifth of confirmed
transactions, keeping whole dates together. Training excludes corrections made
on or after the holdout boundary. The response includes unfamiliar payees and
categories with fewer than two prior examples. Precision is correct/suggested
and coverage is suggested/total; a zero denominator means no measurement.

The reproducible synthetic benchmark runs from the backend directory with
`python -m pytest -qs tests/test_local_classifier_benchmark.py`. It reports
held-out coverage and correct suggestions by cohort, training and inference time,
and peak traced Python allocations. It reads no installation data.

On 1 December 2026 the isolated two-vCPU Home Assistant OS QA guest trained on
3,003 synthetic examples in 286.30 ms. Predictions averaged 262.02 microseconds
per row over 600 calls. Peak traced Python allocations were 159,224 bytes.
The six held-out rows yielded two correct suggestions from two familiar payees,
one correct suggestion from two unfamiliar payee strings, and abstentions on
the sparse and ambiguous examples. Precision on suggested rows was 3/3 and
coverage was 3/6. These model-only timings exclude database queries, process RSS
and other add-on work. The six labels cannot establish household precision.

Automatic application requires an account ID explicitly listed in
`local_category_auto_apply_accounts` and local suggestions enabled. The account
must produce at least 100 correct suggestions on unfamiliar held-out payees,
zero incorrect suggestions on that cohort and at least 10% coverage. The
predicted category needs at least 30 correct unfamiliar-payee predictions.
The backend measures these conditions again when training. The six-row fixture
alone cannot enable automatic application. Known account names and provider
aliases stay on the existing transfer path.

Each automatic category change records a `classifier_apply` transaction audit
event with the category and previous value. The regular transaction editor
can replace or clear the result. The classifier only auto-applies once per
transaction, so a subsequent user clear persists through later passes.
Reconciled and locked rows retain their existing edit restrictions.

## 1. Overview

```
┌──────────────────────── Home Assistant OS ────────────────────────┐
│                                                                   │
│  ┌────────────────── Family Finance app ──────────────────┐       │
│  │                                                        │       │
│  │   React + TypeScript SPA  ──►  FastAPI backend         │       │
│  │        (via HA Ingress)            │                   │       │
│  │                                    ▼                   │       │
│  │   ┌───────────┬───────────┬───────────┬────────────┐   │       │
│  │   │ Budgeting │ Payroll   │ Forecast  │ Import     │   │       │
│  │   │ engine    │ engine    │ engine    │ pipeline   │   │       │
│  │   └───────────┴───────────┴───────────┴────────────┘   │       │
│  │                        │              │                │       │
  │                 ┌────────▼───┐   ┌──────▼───────┐        │       │
│  │                 │ SQLite     │   │ Background   │        │       │
│  │                 │ (volume)   │   │ jobs         │        │       │
│  │                 └────────────┘   └──────────────┘        │       │
│  └────────────────────────────────────────────────────────┘       │
│                                                                   │
│  ┌── Family Finance custom integration ──┐   ┌─ HA Core ────────┐ │
│  │ sensors / services / diagnostics      │◄──│ Energy dashboard │ │
│  └───────────────┬───────────────────────┘   └──────────────────┘ │
└──────────────────┼────────────────────────────────────────────────┘
                   │ local HTTP/WebSocket API
        ┌──────────▼──────────┐
        │ Starling Bank API   │ (read-only, outbound only)
        └─────────────────────┘
```

## 2. Module boundaries

The backend is a modular monolith — clear internal boundaries now,
extractable later if ever needed.

| Module | Responsibility |
|---|---|
| `api` | FastAPI routers, request/response schemas, validation, authz middleware |
| `domain.money` | Money type, GBP arithmetic, rounding, formatting |
| `domain.accounts` | Accounts, transactions, transfers, categories, reconciliation |
| `domain.budgets` | Periods, original/revised/actual, variance, locking |
| `domain.payroll` | Salary history, overtime, UK tax engine, payslips |
| `domain.forecasting` | Schedules → dated cash-flow, safe-to-spend, scenarios |
| `domain.goals` | Savings goals, sinking funds, loans, repayments |
| `domain.seasonal` | Christmas/gifts and future seasonal modules |
| `domain.subscriptions` | Recurring detection, renewals, price changes |
| `integrations.starling` | Token vault, sync, matching (isolated adapter) |
| `integrations.ha_energy` | Tariffs, consumption → cost estimation |
| `import.statement` | Statement file → staging → validated import → reconciliation |
| `jobs` | Scheduler, sync jobs, notification jobs, maintenance |
| `notifications` | Rules engine → HA notify targets |
| `persistence` | SQLAlchemy/SQLModel models, Alembic migrations |
| `audit` | Append-only audit trail, provenance |

The frontend mirrors these domains as feature modules under a shared design
system.

## 3. Key decisions (see ADRs)

- **ADR-0001** Stack confirmed: React+TS / FastAPI / SQLite, with conditions.
- **ADR-0002** Delivery: HAOS app (add-on model) primary; HA Container
  secondary via published image — same app, different packaging.
- **ADR-0003** Money: integer minor units (pence) internally; `Decimal` at
  boundaries; GBP only; `dd/MM/yyyy`.
- **ADR-0004** Transfers are linked double-leg movements — never income or
  expense. Light double-entry semantics without full accounting UX.
- **ADR-0005** AuthN via Home Assistant, AuthZ at application level with
  household-scoped RBAC.
- **ADR-0006** Migration provenance: staged, read-only, idempotent,
  reconciled; imported data is tagged, typed and never silently corrected.
- **ADR-0007** Budget triple-value model: original / revised / actual +
  variance + accuracy, with locking.
- **ADR-0008** Starling: read-only least-privilege; token storage encrypted;
  app fully functional without it; no payment initiation, ever, without a
  new explicit requirement.

Bank-linked loan repayments count against a balance only while their payment
is live or has a single financially equivalent live correction. Voided and
ambiguous evidence remains in repayment history without reducing the balance.
One live payment supports one repayment across the household. Voiding or
reclassifying a linked payment as an internal transfer updates its loan
balance event in the same transaction, including provider reversals. If deleting
a repayment activates an existing claim on another loan, both balances are observed.

Simple interest stops on the first effective repayment date that covers the principal
and interest due that day. Once settled, the schedule comparison is capped at
the total debt paid. Reversing that evidence recalculates the settlement.

## 4. SQLite suitability assessment (ADR-0001 condition)

SQLite is sufficient **provided**:

- WAL mode + `busy_timeout` for concurrent reads during writes.
- Single-writer discipline via the backend (no direct DB access) —
  enforced *temporally* too: WAL still serialises writers, so unit
  boundaries commit promptly. Sync ingests commit per page and no
  write transaction may span provider or HA network I/O (issue #460
  — a flush-held-across-HTTP writer stalled every other writer).
- All blocking work stays off the uvicorn event loop: the scheduler
  tick runs in a worker thread, and per-request identity resolution
  (which can write — profile provisioning/display-name refresh)
  runs via `asyncio.to_thread` (#460 — an event-loop write blocked
  by a held writer froze every in-flight request → ingress 503s).
- Scheduled online backups (`VACUUM INTO` / `.backup`) — never file copies of
  a live DB.
- Alembic migrations tested upgrade **and** downgrade paths in CI.
- DB size stays modest (years of household transactions ≈ tens of MB).
- If write contention or corruption risk ever materialises, the persistence
  layer is isolated enough to swap to PostgreSQL.

HA entity history is **never** the financial store — integration publishes
read-model sensors only.

Monthly net-worth history begins with the first visible posting or loan. Active
loans extend the series to the server date, including months without postings.
Closed loans contribute their repayment dates. A partial month uses the same
date for ledger stock and loan balances. Historical windows retain opening
stock from before the oldest displayed month.

## 5. Background jobs

- Starling sync (scheduled + manual), notification rules, recurring-schedule
  materialisation, backup snapshots, retention/aggregation jobs.
- Jobs are idempotent, resumable and observable (last-run status surfaced in
  diagnostics and HA sensors where relevant).

## 6. API design

- REST under `/api/v1`; OpenAPI-generated client for the frontend.
- Versioned; breaking changes bump the version — the HA integration pins a
  supported version range.
- Problem-detail error responses; all mutations audited.

## 7. Security overview

See [SECURITY.md](SECURITY.md). In short: HA-authenticated ingress →
application-level identity → household-scoped RBAC → audit. Credentials in an
encrypted vault; never in the frontend, logs or exports.

## 8. Deployment models

| Model | Support |
|---|---|
| HAOS app (add-on + ingress) | Primary — see [HA-DEPLOYMENT](HA-DEPLOYMENT.md) |
| HA Container / standalone Docker | Secondary — same image, mounted volume, no ingress (direct port + own auth) |

## 9. Observability

- Structured JSON logs, health/readiness endpoints, diagnostics bundle for
  issue reports (sanitised), job status, sync status, migration reports.

## 10. Risks and trade-offs

| Risk | Mitigation |
|---|---|
| Starling API personal-access limitations | Spike early in M5; manual-first design keeps app viable |
| Single-developer bandwidth | Modular monolith, strong tests, phased roadmap |
| Excel data quality worse than expected | Reconciliation report + flagged-review workflow rather than silent fixes |
| HA upgrades breaking integration | Compatibility test matrix; pin HA version range; semver'd API |
| Scope creep | Roadmap phases; P3 features never gate v1.0 core |

### Historical provider category refresh

Incremental Starling sync only enriches old transactions when their references
are returned by the provider. An administrator can explicitly replay an older
window with `POST /api/v1/banking/connections/{id}/sync?historical_since=YYYY-MM-DD`.
The date cannot be in the future. Existing backoff still applies. Exact feed
references deduplicate replayed rows, update provider metadata when supplied and
retain the normal fresh watermark for subsequent incremental syncs. A provider
that does not return historical category metadata leaves it missing; the app does
not guess a category or claim that a map alone repaired history. This operation
is explicit and is not run automatically against existing installations.

Discovery commits pending changes before provider requests. Balance refresh
fetches every linked balance before applying reconciliation writes, so scheduled
and manual refreshes do not hold the SQLite writer during provider HTTP calls.
Partial occurrence payments retain their current bill/renewal head until the
remaining amount is paid. Active bill/subscription clashes are checked on create,
rename and bill reactivation as well as initial setup.

An explicit historical refresh during provider backoff returns HTTP 409 before
provider work starts. It is not queued because the incremental queue does not
persist a historical boundary; retry with the same `historical_since` after the
reported retry time. Feed sync persists its running cursor state before releasing
the writer so ORM refreshes of expired cursor fields cannot autoflush writes
immediately before the real provider adapter makes HTTP requests.

Unexpected provider parsing or ingest errors roll back the incomplete page,
preserve committed checkpoints, and persist a failed run/cursor and completion
event before propagating the error. Subscription settlement records the sum of
matched amounts; an oversized final transaction contributes only its linked
portion to the observed price.

### Employment forecast lifecycle

Employment paydays use salary and tax-code revisions effective on each payday,
clipped to the employment start/end dates. Estimates apply one period of tax
allowance, current NI/student-loan/pension settings and monthly (or weekly)
regular salary. They do not reuse a prior run's cumulative tax, overtime,
bonuses, leave or manual adjustments. Missing salary/tax/rule prerequisites
leave dates unestimated; gross-only employment does not need a tax code.
Piecework income requires logged work and generated runs. Salaried nightly rules do
not produce estimates: annual salary has no supported nightly calculation basis.

Generated payroll runs own their exact dates and supersede unmatched employment
estimates. Recorded actual net takes precedence, including zero actuals and
reopened runs; correction runs retain zero actual totals. Salary revision
create/edit/delete, tax-code creation, employment edits/replacement/deletion
refresh future estimates. Matched history and explicit salary dismissals survive
refreshes. Employment forecasts are repaired on startup and once per calendar
day by the scheduler to keep the year-long horizon rolling; this transaction
commits before any provider network request. No tax codes or future tax rules
are guessed for existing installations. Payday reminders and scenario payday
comparisons include employment projections as well as generated runs.

Employment rebuilds preserve the movement ID for the same employment, payday
and destination account, so saved scenario remove/shift operations survive
startup and daily horizon repair. Only obsolete unmatched, undismissed rows
are deleted. A changed date or destination clears scenario references to the
removed estimate; the saved operation becomes a no-op and cannot silently act
on an unrelated row if SQLite later reuses its ID.

Run supersession only adopts estimates and prior runs on the same destination
account; matched and dismissed rows on a previous destination retain their
ownership and scenario references.

### Dashboard data recovery

Monthly report figures and subscription totals have independent loading and error
boundaries. Budget spending is rendered only after actuals succeed; retrying a
budget widget retries its metadata and actuals together. An empty budget list
settles without waiting for a detail request that cannot run. Failed refreshes,
including previously empty lists, retain a visible error and Retry action.

Transaction pagination appends only a newly completed response for its requested
page and disables Load more during refresh. A recovered dashboard profile
replaces the temporary local layout and restores member save permissions.

Safe to spend and Balance forecast share a Dashboard-scoped account selection.
Its initial value is the signed-in member's unique active, accessible salary
payment account, derived only from currently active employments. Distinct salary
destinations or no eligible destination require an explicit selection; no first
account projection is fetched while identity or salary setup is unresolved.
All employment pages are read before deciding whether a destination is unique.
The forecast also exposes the shared selector, so hiding Safe to spend cannot
prevent an explicit account choice.
Ingress uses `/auth/me`, never a browser-stored profile ID. Temporary switching
affects both widgets for the visit, resets on member changes and is discarded if
its account becomes unavailable. Other projection callers retain their existing
account-selection behaviour.

The displayed balance and payday belong to that account. A missing payday prompts review of salary settings for that account,
including salary and tax-code prerequisites, rather than implying all household
employment is unconfigured. The forecast widget also names its account. Budget
expected movements request the selected budget ID so the server applies its
owner scope even when two budgets cover the same dates.

Active and future salaried employer details identify missing effective salary and
PAYE tax-code revisions, payday rules and active paid-into accounts. Dated tax
codes can be added from the employer card; salary and account/payday repair reuse
the existing editors. Gross-only employment does not require PAYE tax setup.
Piecework explains that recorded shifts/runs supply income rather than invented
future shifts. Failed prerequisite reads offer Retry instead of missing-setup claims.

A failed transaction page must be retried before pagination can advance. Retained
safe-to-spend and account balances display their refresh errors beside the last
known values, and payroll-run failures expose Retry instead of claiming no runs.


### Budget and reporting acceptance boundaries

`BudgetActuals` separates full-period per-line analysis from as-of expense flow.
Expense lines include negative effective legs and net explicitly linked refunds;
unrelated positive receipts never offset them. Income lines include positive
nonrefund legs. Variance drills carry `budget_side` to select the same records.
The headline includes non-void external outflows through the earlier of today and
the period end. Explicitly linked refunds offset expense flow; all other positive
entries are receipts, regardless of category, plan membership or account scope.
An unrelated debit in the same category cannot turn a receipt into a refund.
Linked transfers and effective category legs explicitly classified as
`Internal Transfers` do not contribute to economic flows, even before pairing.
Mixed splits retain their external fee legs. The ordinary `Transfer` category
remains external. This rule also applies to reports, monthly flow analytics and
spending forecasts; account balances and net worth retain all ledger legs.
Named report income, monthly income and income-percentage rules exclude linked
refunds. Expense reports, monthly spending and category forecasts net explicit
refunds against outflows without offsetting unrelated receipts. Anomaly detection
continues to examine gross external outflows, retaining mixed-split fee amounts.
Category anomaly comparisons use the current category's effective subtotal;
payee comparisons retain the full external transaction subtotal. Uncategorised
report drills send `uncategorised=true` so they cannot expand to all expenses.
Loan positions calculate outstanding, repaid, interest and drift through the same
date. Future-dated repayments appear in the history and count toward the
position on their repayment date. The Loans page offers a retry if a position
is unavailable and labels the last known balances after a failed refresh.
Monthly series derive fresh values from authorised raw ledger and loan records
without writing on GET or depending on a manual cache rebuild; the explicit
rebuild endpoint remains available for materialised-table compatibility.
Report internal outflow totals sum negative internal effective legs, including
manual transfer-rule confirmations on uncategorised or externally categorised
transactions. The matching portion counts once and any external remainder
continues to appear in the spending or income drill. Internal movement counts include each paired
transfer ID once and each unpaired internal transaction once; their drill covers
both directions, while the internal outflow drill selects negative legs.
A zero loan balance has zero projected months remaining. Savings goals place
their last required contribution on the target date and generate no new
contributions after that date. The Goals page marks unfunded deadlines due
today or overdue using the server date returned with the progress figures.
Opening transactions (`system`, `open:<account-id>`) remain balance stock and are
excluded from period flow. The returned itemised bridge uses effective split
amounts and preserves uncategorised status without writing classifications.

Shared Budget actuals, unpaid obligations and budget-scoped expected movements
use shared accounts (owner NULL); personal Budgets use the owner's accounts.
Accountless household obligations remain shared. The read-only combined Budget
endpoint selects one latest visible plan per owner
for the exact period, adds their plan lines, and computes actuals and unpaid bill
residuals over a union of authorised accounts. Shared and personal overlap cannot
multiply a transaction or expected obligation. Alternative plan versions for the
same owner/period do not multiply the plan. An owner view retains normal editing.
All includes every authorised account even when an account's owner has no plan
in the selected period; plan lines sum only the plans that actually exist.

Monthly, annual and comparative reports apply the caller's account and budget
visibility to both current and prior sections. Personal budget variances reuse the
Budget actuals calculation, including the owner scope and signed category refunds.
Shared Budget variance drills include `shared_only=true`; personal drills carry
the owner filter. Transaction drills retain non-void/opening/transfer exclusions. Account
balances and net worth continue to include opening stock.

**Post next** advances each recurring bill occurrence once. Where payment
evidence already exists for that date and account, it creates a pending ledger
transaction only for the outstanding amount and links that transaction to the
occurrence. Prepaid and written-off dates advance without another ledger entry.
A generated pending remainder is provisional. When a real payment is accepted
for the same occurrence, its allocation reduces the pending posting and the
linked amount together. Full settlement retires the provisional posting. A
**Post next** retry rebuilds or adjusts the posting if the replacement payment
later becomes void, preserving explicit user voids and locked periods. Ambiguous reconciliation proposals require confirmation.
A rescheduled bill retains its original occurrence identity during schedule regeneration and posts
the remaining amount on its revised due date once the posting horizon reaches it.

Expected movements retain their original scheduled amounts and expose
`outstanding_pence` from contribution matching plus `dismissed_at`. Budget salary
forecasts use the undismissed residual of employment/payroll-run movements within
the selected period and account scope. Forecast salary remains separate from
manual plan totals and received ledger income; fully matched salary adds no
remaining forecast income.

Account and scenario forecasts use the non-void ledger through the forecast start
as their opening balance. Later postings, including pending bills created by
**Post next**, enter both series on their transaction date. Scenario operations
can shift the outstanding part of a schedule while the posted part stays on its
ledger date.

Account projections and scenario baselines use that same matching status for
every expected movement, retaining its sign and flooring the remaining magnitude
at zero. Already received salary and already paid liabilities remain in ledger
balance only. Next payday and scenario payday comparison dates exclude satisfied
and dismissed salary movements. Scenario edits operate on the remaining amount;
their payday anchors still come from the baseline. These reads preserve stored
amounts, match rows, account visibility and the existing future-date bounds.
Matched amounts are loaded in one grouped read for each selected movement set,
including zeroes, rather than a query per movement. The shared evidence query
follows only relevant payment/correction families while allocating all claims on
those live payments consistently. Query-growth regressions count both SELECT
and WITH/recursive reads for projections and scenarios.
Reconciliation excludes allocated live payment aliases and fully satisfied or
foreign-household targets before scoring. A no-op settlement cannot create a
matched reconciliation or change transaction status. Stale allocation/scope
confirmation conflicts fail before writes; valid same-target evidence and the
existing absent-live-target historical snapshot review remain supported.

Deleting a budget template removes its copied-line source and clears optional
provenance pointers; previously applied budget lines are retained. Tariff deletion
removes the selected effective-dated rate and leaves readings intact. Both DELETE
routes are household scoped, audited, and reject viewer mutations.
Bank categorisation policies are applied after each ingest. Explicit rules may be
restricted by `account_id` and signed `amount_pence`; leave `auto_apply` false for
suggestions. A confirmed correction continues to teach suggestions only. An
exact, account-scoped rule may declare `transfer_account_id` to identify an owned
account alias without changing the bank counterparty name. Alias targets must be
a different account in the same household. Use an ordinary category rule for
person-to-person transfers; do not declare that counterparty as an owned account.
Merchant names shared by subscriptions and small purchases need separate amount
and account scopes. There is no global Apple amount rule.

Owned account-name movements receive Internal Transfers only when uncategorised.
Automatic pairing additionally requires unique reciprocal account names or
explicit reciprocal owned-account aliases, equal opposite amounts, the same date
and currency, and different accounts. Ambiguous or unrelated equal amounts stay
unpaired. Existing authored categories are retained. Historical links are not
silently rewritten by this migration.

Rules that include an account or owned destination are visible only when both
accounts are visible to the caller. Member-triggered apply, provider-map reapply,
transfer pairing and refund linking operate on that caller's authorized accounts.
Learned associations retain their originating account; old unscoped learned
payees with only inaccessible transaction history are withheld from other users.
Trusted scheduler passes continue to process the household internally.

Linked provider account labels are additional owned aliases only when the source
and destination mappings share both the connection and provider account UID, and
the label resolves uniquely. Proposed mappings, other connections, other account
UIDs and ambiguous labels confer no alias. Human names are never inferred from
UIDs; absent aliases require an explicit account-scoped rule before deployment.

Canonical HA family events use compact `app_meta` prior-state JSON and outbox rows
in the same mutation transaction. The scheduled evaluator compares per-budget
signed ledger flow, per-event gift totals, per-period energy estimates, and actual
payslip lifecycle states; it runs independently of notification-rule configuration.
First observation seeds existing financial state quietly. Expected payday lead
windows use employment/date occurrence deduplication, not summary count movement.
Financial and snapshot rollback is atomic. Shared automation/report energy budgets
and shared budget event flow exclude private plans/accounts before aggregation.
Automatic categorisation, suggestions, provider mapping, owned movement
classification, transfer pairing and refund-credit linking skip reconciled rows
and rows inside locked periods. Category-changing passes and transfer pairing
also skip parents with user-authored splits, including either leg of a proposed
automatic transfer pair, so a transfer link cannot remove authored split spending from reports
(#556). Bulk classification queries load split rows in batches rather than once
per transaction. Refund linking retains its existing eligibility: it can link a
positive split refund without changing its categories or child rows, so reports
net the refund against expenses instead of counting it as income.
Canonical expected-payment matching and explicit manual edits or links
retain their existing eligibility rules. No historical transfers are unlinked
automatically: a split transfer alone does not establish how its link was created.
A refund can still reference a reconciled purchase because the purchase is
unchanged. Canonical occurrence settlement
inherits its source category, then applies provider/rule fallbacks to that one
editable row, before reconciliation freezes it. Existing user categories and
protected historical rows remain unchanged.

## Personal pay-cycle Budget views

Budget records retain their nominal plan dates and lifecycle. Single-budget
detail/actuals accept `basis=pay_cycle`; the default remains calendar-based for
existing dashboard/report consumers. The personal Budget page opts in, while
Shared and All remain calendar views. A returned period object carries effective
dates, anchor employment and configuration warnings. All downstream actuals,
bills and expected-movement queries use that effective range.

`budget_periods` reuses payroll payday parsing and adjustment rules. Each monthly
boundary independently selects the employment applicable on that adjusted
payday, preserving continuity through job changes. Explicit per-member anchors
are validated and stored under scoped `budget_pay_cycle:<household>:<member>`
AppMeta keys. Ambiguous, stale or missing monthly sources produce a visible
calendar fallback. Weekly/nightly jobs cannot silently repeat a whole monthly
plan. Existing holiday-table coverage and payday policy remain authoritative.
Members can instead select a fixed monthly payday independently of employment;
this uses scoped `budget_pay_cycle_day:<household>:<member>` AppMeta state and
does not create a job or salary forecast. Manual and employment selections clear
one another, and Automatic clears both. Explicit employment selection applies
within that employment's date coverage; unique known former jobs retain their
historical payday rules.

`budget_funding` itemizes effective external receipts, including categories absent
from the plan. Verified personal/shared boundaries and confirmed contribution
matches provide signed shared contributions; shared-space movements do not.
Unidentified movement and inaccessible source attribution remain explicit.
Manual matches consume only same-direction effective split legs; confirmed
internal portions use the shared `confirmed_transfers` economic classifier across
Budget actuals, monthly reports, analytics and forecast history. Its SQL window
consumes already-internal legs first; unmatched external fees/receipts stay
economic flow. Funding attribution requests raw legs to explain the same confirmed
portions without changing ledger records. Forecast residuals remain
separate from actual income, preventing double counting after matching.

Received-income detail links each effective leg to its original transaction ID.
Category totals and income-plan versus outside-plan subtotals use integer pence
from the same economic receipt items as the headline; expense-only planned
categories do not count as income coverage. Split receipt legs remain distinct,
and contribution details do not reuse income-category subtotals.
In All, coverage joins each receipt's transaction/category key to its authorized
owner section and that section's income-plan categories. Another owner's plan
cannot cover the receipt, and missing plans cover none. A category can therefore
show mixed coverage while exact in-plan/outside-plan subtotals still reconcile.
Legacy combined replies without sections retain category-based coverage.

Synthetic browser evidence (generated only from routed synthetic API fixtures):
[All desktop](images/budget-reconciliation-all-desktop.png),
[All mobile](images/budget-reconciliation-all-mobile.png),
[personal income desktop](images/budget-reconciliation-income-desktop.png) and
[personal income mobile](images/budget-reconciliation-income-mobile.png).

The combined Budget response preserves `detail` and independent account-union
`actuals`, and adds `sections` with owner ID/name, optional plan detail and scoped
actuals. Shared appears once; private sections require visible plans or authorized
owned accounts. Every section uses the requested calendar bounds even when its
personal page uses payday cycles. A null detail means no plan, distinct from a
zero-valued plan; its account actuals remain included. Section details are marked
read-only without changing persisted plan locks or amounts. Section sums never
replace the All account-union calculation.
Section category rows combine plan lines with the signed as-of `spend_items`
and external `income_items`. Unplanned and uncategorised categories remain
visible even without a plan. Each category is separate for income and expense;
refunds reduce its spending and split legs contribute once. An absent planned
amount is shown as unplanned, distinct from zero. Per-side actual footers explain
the section headlines; full-period per-line actuals do not replace these as-of
legs. Shared contributions remain a separate funding measure.

Opening funds are balance stock across authorized scoped accounts, using every
nonvoid ledger leg before the period. Opening transactions are counted once;
account opening metadata is not added again. Future windows cap this snapshot
at today and expose `opening_as_of`. The stock is never included in received
income or silently added to approved spending. GETs derive all views without
rewriting historical plans, statuses or ledger data. Migration 0070 adds nullable
endpoint snapshots to expected movements. Deleting a scheduling rule preserves
its confirmed contribution history through those snapshots. Account edits freeze
the original endpoints before changing a rule. Endpoint changes return 409 when
future movements already have matches: a separate rule must represent the new
accounts, avoiding reinterpretation of a partly fulfilled obligation. Older deleted rules
without endpoints still provide internal-transfer evidence; their funding stays
unattributed rather than guessing a contributor.

## Weekly overtime sheets

The Overtime page derives Monday–Sunday groups from each entry's work date for
the selected employment. ISO week numbers use the ISO week-year, including
cross-year/week-53 history. The week header shows dates, hours, snapshotted pay
and status counts. There is no separate persisted week state or history rewrite.

Weekly submit processes drafts; weekly approve/reject processes submitted entries.
Other entries remain unchanged, and all individual actions remain available.
A confirmation captures the complete eligible set of IDs and opaque revisions.
Revisions include content, status and mutation timestamps, so edited drafts and
status cycles cannot silently reuse an earlier confirmation. Creation timestamps
retain microseconds to distinguish same-second deleted/recreated IDs; mutating
an entry strictly advances its timestamp. POST/PATCH refresh the persisted
representation before returning a revision, including legacy accepted precision.

The employment-scoped weekly endpoint uses the existing authorization boundary.
It reserves the SQLite writer before reading the eligible set, preserving every
employment field while preventing membership/content interleaving. Existing
individual mutating reads share that reservation. Conditional transitions and
per-entry audit events with week bounds share one transaction/savepoint. Stale
membership, revisions, repeat requests and concurrent changes return a refreshable
409 with no partial transitions or audit events. An API/input failure remains an
error; the UI does not show it as an empty week or silently retry a stale claim.

Grouping and status transitions preserve work dates, rate/multiplier snapshots,
payroll-cutoff attribution and already-generated payroll components. Approved-only
payroll behaviour is unchanged, including weeks crossing a cutoff or year. This
workflow records submission/approval in the app; it does not send manager emails.

### Bank sync ownership and balance repair (#490)

Manual and scheduled syncs take nonblocking native advisory locks keyed by the
SQLite database identity plus connection, then account/source. The account lock
also covers direct feed calls. A contending trigger preserves a queued refresh
without calling the provider or inventing a failed run. Linux uses `flock` and
Windows uses a byte-range lock. The kernel releases ownership on process exit;
a persisted `running` cursor can then resume from its committed checkpoint.
Hashed lock files under the service's private temporary directory contain no
financial data and must not be unlinked while the service is running. This
coordinates workers in one service host/container; distributed replicas sharing
SQLite are not supported. No SQLite write is held across provider HTTP.

Discovery-time balances are snapshots. Their refresh does not repair the opening
before ingestion. Only a completed feed with history predating its opening is
eligible for the existing opening-history repair, using a newly fetched balance;
Spaces reads explicitly invalidate the earlier discovery cache. Failed or partial
feeds retain committed checkpoints and do not trigger that repair. Other ledger
amounts/payees and reconciled historical movements remain unchanged. Ordinary
feeds without pre-opening history incur no extra balance read.

Transient feed/network failures persist a five-minute retry deadline. A positive
finite provider `Retry-After` takes precedence; invalid rate-limit hints fall back
to sixty seconds. Connection-wide provider429 cooldown remains distinct from
per-feed transient retries, so healthy feeds can continue. Malformed feed
listings fail without advancing a success watermark; an explicit empty list is
valid. A failed fresh Spaces balance remains degraded rather than clearing a
permission warning after feed-only success.

Settings exposes the actual `scheduler_enabled` state and omits an automatic
next-run time when the worker is disabled (including startup failure). Manual
refresh remains available and its retry timing is still shown. Synthetic tests
do not establish unattended live-provider acceptance for #416 or apply the
private live policy tracked by #475.

The provider feed and balance endpoints are separate reads, not an atomic bank
snapshot. A fresh balance prevents cache staleness but cannot establish atomic
agreement if bank activity arrives between those requests. Live acceptance must
check identifiable post-sync reconciliation under that provider timing limit;
the synthetic tests do not prove it away. Standalone balance refresh is
snapshot-only by default and cannot rewrite an opening without completed feed
history; the explicit opening-repair flag is used by the completed-feed path.

Retry deadlines use the same validator in connection-error callbacks and feed
handling. Finite hints too large for a datetime use the normal fallback rather
than raising an overflow or parking a feed at year9999.

### Manual retry when automatic work is disabled

A manual sync cannot promise queued work if the actual scheduler is disabled,
even when a positive tick interval remains configured. Connection/account
contention returns HTTP409 with instructions to retry after the active run.
Provider/per-feed backoff returns HTTP409 with its persisted retry deadline,
without provider calls, cursor advancement, a fabricated failed run, or a new
manual queue flag. This also applies when a provider embargo arrives partway
through a manual request. Existing provider-failure state is retained.

With a worker enabled, contending and backoff requests retain the existing queue
contract and due scheduled work drains it normally. The domain SyncBusy signal
itself makes no queue promise or write: its caller determines whether a consumer
exists. Manual clients already surface the problem response as an error rather
than showing a queued success; Settings regression tests cover both retry
messages. These changes do not enable scheduling on any installation.

Settings acknowledges an HTTP200 manual refresh as a processed request and
points to the refreshed account status, since a synchronous response may contain
completed or failed feed runs. It does not label every successful HTTP request
queued. Historical refresh flags show `Manual refresh needed` while the worker
is disabled, with no automatic run promise; enabled workers retain the queued
badge and next-run display.

Historical feed replay checks administrator permission before resolving a bank
connection or taking sync ownership, including unknown connection ids. The
normal historical date validation also precedes connection lookup.

A failed cursor with a persisted retry deadline becomes due when that deadline
expires, even if its last successful refresh was recent and no manual queue flag
exists. A restart preserves that eligibility. Settings reports the same retry
deadline instead of falling back to the four-hour successful-sync cadence;
completed cursors retain their normal cadence.

Opening repair also requires the immediately prior provider snapshot amount to
match the newly fetched amount. If the balance changed, the fresh provider
snapshot is still stored but the historical opening is retained until a
subsequent complete feed has stable bracket amounts. Quiescent initial-history
imports still establish their correct opening on the first completed run;
changing Spaces snapshots wait for a later stable run instead of treating a
stale discovery cache as proof.

This is conservative timing-risk reduction, not an atomicity guarantee. Equal
amounts can conceal offsetting activity across the reads: a captured debit and
an uncaptured later credit can leave the provider balance unchanged and still
make an opening adjustment unsafe. The provider endpoints supply no common
snapshot watermark. That acceptance limitation remains explicit under #416;
this guard does not establish unattended provider reconciliation or change the
private live-policy work in #475.

Starting an acquired feed attempt consumes existing refresh intent in the same
commit that records the running cursor/run, before provider I/O. Completion does
not clear that flag again: a new concurrent refresh requested during I/O remains
queued for its own later run. A successful manual attempt therefore satisfies an
older queued request without causing a redundant immediate scheduled pull.

Payroll automation (domain.payroll_automation) creates future salaried periods and
uses the guarded payroll rebuild for source-change, startup and daily refreshes.
Savepoints preserve valid source edits if calculation inputs are incomplete.
It never manufactures historical actuals or changes independent bank/payslip evidence.
The owner-scoped refresh POST supports opening Breakdown; GET remains read-only.


### Shared contribution approvals

Budget revisions produce a proposal per changed contribution and budget period.
A proposal stores its effective date and amount in its own household-scoped row.
Recent proposals can be replaced by a newer revision. Accepting an earlier
amount recalculates later pending proposals and leaves later accepted dates in
place. An accepted amount takes effect on its displayed date. Notifications
appear in the inbox for the configured approver.

### Bills account funding

Shared estimates the shortfall from the account balance and outstanding bills,
subscriptions and dependable scheduled transfers through the selected date. It
uses live match evidence to avoid counting settled amounts twice. By default the
window ends at the next standing top-up, with a 30-day fallback. Same-day bills
are evaluated before ordinary receipts, and the estimate shows the first date
the balance would fall below the chosen buffer.

A one-off top-up creates a dated forecast entry. For a provider bills space it
uses the mapped parent joint account. Changes to the standing amount follow the
funding joint account's approval policy and take effect from its next unpaid
occurrence. Member contribution status is calculated separately from the bills
account's funding estimate. Changing the approval policy retires pending
standing changes from that source and closes their notifications. An internal
leg derived from a linked provider transfer is excluded from standing edits
through Shared because it cannot be changed independently.

## Ad hoc double time (#704)

Each eligible overtime entry includes a read-only rate preview calculated by
the backend. The client confirms a single revision or every eligible revision
in a Monday–Sunday sheet. A change in membership, revision or payday rule
invalidates the confirmation. The payroll owner can apply or undo the change
through the employment-scoped overtime-rate endpoint. Rejected rows are
excluded in both directions. Return a rejected entry to draft to restore it.

During an upgrade, original_multiplier_bps stores the exact old multiplier.
The existing multiplier_bps field remains the effective value for pay runs,
payslip comparison, weekly totals and forecasts. The date, hourly rate and
deferral stay independent. A manual rate can coexist with a pay-month move.
Normal edits retain the override and still follow the normal reapproval flow.

The writer lock, protection checks, audit events and payroll refresh share
one transaction with the adjustment. Payroll consumes the deferred date when
present. Refresh starts with the affected forecast and rebuilds dependent
periods. For elapsed periods only an open, unmodified estimate matching its
previous net amount is eligible for the update. No settlement is created.

### Employer overtime rounding (#705, #716)

The employer selects the method for **editable** payroll. Each run records
`overtime_rounding` in its calculation inputs. Older snapshots imply
`per_entry`. This is a calculation choice for open periods, including the
current forecast, so a separate effective-date schedule would give the wrong
answer when correcting an open period after its cutoff. The change is audited.
Protected periods use their saved policy. Calculating pay never edits the
original hours, base rate or multiplier.

`overtime_pay.allocate` takes one earning window after pay-month moves.
For positive hours in hundredths, multiply by hourly pence and multiplier
basis points to get millionths of a penny. The default floors each product.
For `by_rate`, group on employment and the exact product of hourly pence
and multiplier, even if the base rates differ. Add the floors and round the
sum of residuals half up. Distribute these extra pennies by descending
remainder, then ascending work date and entry ID. This is equivalent to
rounding the entire group's pay once. Two one-hour entries at £12.35 × 1.5
earn £18.52 each by default. Grouping at £18.525 yields £37.05, allocated
as £18.53 and £18.52.

The ledger prices all approved peers in each period before week filtering.
Other entries are standalone estimates. The API supplies selected amounts
and a single peer delta per proposed action. Count that delta once, including
both source and destination when moving pay. Preview revisions include the
approved peer context when grouping can affect a result. A stale confirmation
requires a refresh. Weekly approval simulates the newly approved group.

Payroll and scenario generation use the same allocation. The resulting
gross goes through normal deductions and cumulative calculations. Forecast,
budget and Home Assistant consumers use payroll and expected movements.
Payslip comparison uses the saved grouping choice. Changing the setting
refreshes eligible forecasts and preserves protected evidence and settlements.
