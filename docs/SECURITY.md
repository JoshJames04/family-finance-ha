# Security & Data Protection — Family Finance

**Status:** Requirements — implementation tracked under `area:security`
issues (Epic 2 and cross-cutting tasks).

## 1. Threat context

Self-hosted app holding highly sensitive household financial data (salaries,
balances, debts, transactions, bank tokens). Adversaries include: anything on
the LAN, malicious/compromised HA integrations, browser attacks via ingress,
credential theft from backups, and accidental self-exposure (logs, exports,
mobile lock screens).

## 2. Authentication & authorisation

- **AuthN:** trust HA's authenticated session at the ingress layer; in
  standalone mode, app-managed auth. Never trust a header without verifying
  HA actually injected it.
- **Ingress trust boundary (spike #27):** `X-Remote-User-*` headers are
  trustworthy only because the Supervisor strips client copies and
  re-injects its own. Header trust therefore reduces to *source trust* —
  the backend accepts them only from `172.30.32.2`, and any deployment
  exposing the app outside the supervisor network must disable
  header-based auth entirely. The middleware treats remote-user headers
  on a non-supervisor socket as spoof attempts, not missing auth.
- **Identity key:** `X-Remote-User-Id` (UUID) is the stable profile key;
  username/display-name are refreshed decoration, never lookup keys.
  Under ingress `X-Profile-Id` is ignored server-side (#341) and the UI
  presents no member switcher — identity comes only from the HA user.
  Standalone/dev mode keeps `X-Profile-Id` as the explicit non-ingress
  path.
- **Standalone sessions:** Secure + HttpOnly + SameSite=Strict cookies,
  server-side session store, rotation on privilege change, absolute
  expiry; logout invalidates server-side.
- **AuthZ:** application-level RBAC — `admin` / `member` / `viewer` —
  enforced in the API on every request. HA dashboard visibility is **not**
  a security boundary.
- **Data scoping:** shared household data vs `private(owner)` data scoped in
  queries, not UI hiding.

### 2.1 Ingress trust audit (#364, 2026-11-09)

Verified on `develop` — `TestIngressTrust` + `TestIngressTrustMatrix` in
`backend/tests/test_auth.py`:

- Remote-user headers from **any** non-`172.30.32.2` peer → 401 before
  routing, in **both** ingress and standalone modes — including partial
  header sets (uid absent) and requests that also carry a valid session.
- The trust decision reads the transport peer (`request.client`), never
  `X-Forwarded-For` — an XFF claim of the supervisor IP cannot launder an
  untrusted peer. Uvicorn is not run with `--proxy-headers` trusts beyond
  its localhost-only default.
- Under ingress: `X-Profile-Id` resolves nobody, headerless requests are
  anonymous, and the first supervisor identity bootstraps household+admin
  — subsequent identities provision as `member`.
- Add-on publishes no host port by default (`8099/tcp: null`); if an
  operator publishes it, the supervisor-IP allowlist remains the barrier
  and standalone session auth still applies.
- Household scoping + deny-by-default route coverage:
  `test_cross_scope_on_every_scoped_route`,
  `test_every_route_has_authz_or_is_public`.

## 3. Data protection

Statement, payslip and backup restore requests have a total body limit
before multipart parsing. File limits are 2 MiB for statements, 10 MiB for
payslips and 512 MiB by default for restores. Restore files are copied to
the pending directory in bounded chunks before verification.

Configure the Home Assistant integration with the final API URL. The
client rejects redirects so its service credential stays at the configured
origin. Use HTTPS for a direct API URL on a network shared with other hosts.

- Credentials & bank tokens in an encrypted vault (key from HA secrets /
  local keyring), never in tables, options, logs, exports or the frontend.
- TLS terminated by HA/proxy; app never binds a public port.
- Backups encrypted at rest via HA backup protection; app snapshots obey the
  same policy.
- Audit trail (append-only) on all financial mutations and auth events:
  SQLite triggers `audit_event_no_update`/`audit_event_no_delete` abort
  UPDATE/DELETE at the database layer, and amount-like payload keys are
  stored as sha256 digests so the log never carries raw figures.
- No real financial data in dev, CI, tests, issues or docs — synthetic
  fixtures only (see `tests/fixtures/README.md`).

## 4. API & supply chain

- Input validation on every endpoint (pydantic schemas); parameterised
  queries only.
- CSRF-safe mutation patterns; rate limiting on auth-adjacent endpoints.
- Secret scanning (CI) + dependency vulnerability scanning (Dependabot/CI);
  pinned dependencies with review policy.
- Least-privilege Starling scopes; read-only; no payment initiation.
- `SECURITY.md` at repo root defines the disclosure policy.

### 4.1 Standing verification (CI gates)

Security is verified continuously, not once:

- `backend/tests/test_security.py` runs in the normal suite and asserts
  the current guarantees: `X-Household-Id` header spoofing is rejected
  (unknown/non-integer IDs), cross-household access on every scoped
  route returns 404/409, the audit log has no mutation routes and an
  append-only model (no `updated_at`), and hostile inputs (injection
  strings, oversized payloads, invalid pagination) are rejected or
  stored safely.
- `backend/tests/test_audit_integrity.py` verifies the append-only
  triggers reject UPDATE/DELETE at the DB layer, statically walks every
  `/api/v1` route to prove each mutation handler emits an audit event,
  and asserts amount-like payload fields are sha256 digests.
- Dependabot covers pip, npm and GitHub Actions ecosystems.
- The `tests` workflow fails on `pip-audit` (OSV) or `npm audit
  --audit-level=high` findings — new critical/high vulnerabilities
  block merges.
- `repo-hygiene` fails on forbidden files (workbooks, secrets, DBs)
  and runs gitleaks.

## 5. Privacy UX

- Notification content suppresses amounts/payees on lock-screen-visible
  surfaces (configurable).
- HA sensors opt-in; sensitive entities disabled by default.

## 6. Non-requirements

- No telemetry, no external analytics, no outbound calls except configured
  integrations (Starling) and update checks (opt-in).

## 7. Import threat notes

- Statement uploads are size-capped and parsed in memory; each import is
  staged as a `statement_import` preview — nothing reaches the ledger
  until a member commits the reviewed rows.
- Statement import history follows the account's visibility and write permissions.
  Rollback deletes eligible pending or cleared rows and retains the batch and
  audit event. Reconciled and void rows remain. Locked periods, splits and
  financial references prevent rollback of the affected batch.
- Source financial files (workbooks, exports) are forbidden in the
  repository (`.gitignore` + CI gate); only synthetic fixtures are used
  in tests.

### Forecast and budget scope

Expected movement lists, contribution status, outstanding obligations and
per-account requirements enforce the viewer's account visibility. Accountless
household plans remain visible; legacy salary rows without a destination are
withheld because their account permission boundary is unknown. Selecting a
personal budget also restricts forecast rows and actuals (including splits) to
that budget owner's accounts. Shared budget actuals and bill totals retain their
household accounting meaning; individual forecast rows additionally respect
viewer permissions and can therefore omit another member's private account.
Runtime diagnostics record a fixed scheduler error code rather than exception
messages, which can contain financial or personal details.

Household-wide forecast rematerialisation requires an administrator when a
profile is resolved. Member auto-matching is limited to writable visible
accounts; viewers cannot create even accountless plans or run matching. Legacy
standalone anonymous write compatibility follows the application's existing
RBAC contract.


Report documents (monthly, annual and year-on-year), including prior figures and
budget names/variances, use the same authorised account and budget sets as direct
reads. Budget headlines and the All view apply account visibility before financial
aggregation; the itemised reconciliation bridge cannot expose another member's
private ledger. Shared plans do not grant access to private account rows.
Combined Budget sections apply the same visible budget and authorized account
sets before owner labels, plan details or actuals are returned. A missing personal
plan does not widen account visibility; its section includes only already
authorized owned accounts and retains calendar bounds.
Profile creation uses the same administrator gate as profile management once an
active administrator exists. Credential reference listing, storage and deletion
require administrator access. Notification mutations reject viewers and missing
ingress identities; notification service names must be a single notify service
identifier. Notification overspend checks use the budget's authoritative scoped,
split-aware actuals and respect an explicit zero revision.

Banking overlap review uses the underlying account's existing scope. Its pending
candidate list excludes another member's private accounts and foreign-household
rows. Resolution requires a visible writable account; viewers cannot resolve
shared candidates, and a candidate cannot redirect a write to a transaction on a
different account. Rejected requests leave the proposal and ledger unchanged.
Hidden-candidate errors do not reveal their account identifiers. Account merging
moves valid overlap history alongside its transactions so pending proposals stay
reviewable under the target account's scope; malformed cross-account links remain hidden.

Integration outbox events apply ownership visibility before returning either safe
or detailed payloads. Detailed mode does not bypass another member's private
account visibility; safe mode also omits monetary settlement remainders. Filtered
rows still advance the drain cursor. Deleted and unknown entity references are
withheld. Exception logs export the exception class rather than exception text,
which may contain secrets or financial information, and redact the complete JSON
payload including nested extras.

Ingress requires a trusted active member identity on protected API routes. The
anonymous household/profile bootstrap window ends when the first profile exists;
version, login/logout and the signed Starling webhook retain explicit public
contracts. Viewer mutations are rejected before routing, apart from arranging
their own dashboard. Route coverage exercises every OpenAPI method through the
actual application, including lazy included routers.

Home Assistant uses `X-Admin-Token`, compared in constant time with
`FF_ADMIN_TOKEN`. This service identity has a specific shared-resource read
allowlist and the existing shared transaction, shared-destination overtime and
energy-statistics write actions. The actor is audited as `ha-service`; it never
impersonates a household member. Private accounts and employment writes remain
unavailable to the service. Other token-authenticated mutations are rejected in
ingress mode. Rule evaluation and notification listing are scoped to shared
resources plus the target member's accounts.

Private HA payroll reads are a separate default-deny administrator opt-in under
Settings. Household-specific named profile grants plus private payroll destination
grants authorize payroll events and named days-to-payday discovery; general banking
reads, private account events and mutation permissions do not change. Only a
resolved administrator session or trusted ingress identity can select grants;
the machine token and standalone compatibility profile header cannot manage them.
The explicit unprotected standalone development environment (`env=dev`, ingress
off) permits its existing selected administrator profile in Settings. Requests
carrying an admin/service token are excluded from that compatibility exception;
production, CI and ingress still require the resolved administrator identity.
Changes persist in `app_meta`, are audited with the administrator profile ID and
apply on the next read. Profile deactivation, account archival and ownership changes
fail closed. Employment activity controls upcoming payday discovery, not the
profile-and-destination grant over historical payroll events. Deactivating a job
does not revoke that granted history; explicitly revoke the grants to stop machine
history reads. The owning member retains their own history independently of HA grants.
New payroll events preserve original scope metadata, excluded from every payload.
Legacy private events without original snapshots remain unavailable to the service.
Safe/Detailed controls redact authorized payloads; they never authorize a private
read. HA's recorder, traces and notification destinations can retain earlier data.
Payday discovery carries employer labels and days in either event detail mode and
rechecks current grants, account ownership and employment dates on each read.
Continuously owning members retain their own historical events when changing pay
destinations; service reads remain bounded by both original and current scope.

Only the payroll owner may change overtime pay months. The server rechecks
the employer calendar, entry revisions and full eligible week before saving.
Payroll backed by payslips, actuals, matched income, overrides or corrections
blocks a move. Each changed entry has an audit event.

Human payroll mutations are owner-only even for administrators. The shared payroll
authorization dependency covers salary, overtime, runs and payslip routes; creation
and bulk year preparation enforce the same owner restriction. Existing shared-
destination HA overtime recording remains its own audited service capability and
cannot use these read grants to write private payroll.


Canonical financial-event snapshots remain internal database state. Shared budget
and energy events aggregate shared scopes only; seasonal, payslip and expected
payday events retain their source ownership checks in both Safe and Detailed
feeds. Detailed sync events use constant error codes rather than raw provider
responses. Backup events remain allowlisted and omit filenames, paths and exception
text in both modes. The shared Energy report excludes other members' private plans.

Historical annotations are private to the active administrator profile and its
household. Other profiles, administrator tokens without a profile, and the Home
Assistant service cannot read that archive. The endpoints return `Cache-Control:
no-store`; invalid import responses omit note inputs. No annotation content is
published to integration events or attached to current finance records. Database
backups still contain archives and require the same protection as financial data.


### Shared contribution access

A household admin configures alternate receiving accounts. Eligible accounts
are active shared accounts in the same household. Confirming a receipt into an
alternate account requires both a verified debit from the contributor's account
and write access to that account. The contributor or an admin can confirm it.

Proposal details are visible in the scoped inbox of the designated approver,
who is the contributor by default. The approver or a household admin can decide. Viewers cannot
approve. A replacement approval or conflict notice falls back to an active
household admin when the original recipient no longer has write access.
Generic transfer edits cannot bypass the source joint account's approval policy
by moving a fixed recurring rule to a shared bills account or extending a
fixed one-off into a standing top-up. Use the Shared approval flow for changes
to fixed standing amounts. Percentage and budget-linked rules retain their
normal editing flow.

## Another UK bank (optional)

Starling direct, manual accounts and statement imports work without an Open
Banking subscription. Choose **Banking → Choose a bank** (or **Connect another**)
and search by name. **Import a statement** goes straight to the import preview.
[Starling](https://developer.starlingbank.com/faq) supports personal tokens.
[Monzo](https://docs.monzo.com/) explicitly restricts its developer API to
personal use and says it is unsuitable for public apps. The picker recommends
direct Starling for your own account, then a verified Open Banking product,
then statement import if sync is unavailable. You can also use an existing
read-only Enable Banking session. Renewals stay on their original provider
and product. Importing statements does not renew consent.

[Wise personal tokens](https://docs.wise.com/guides/developer/auth-and-security/personal-api-token)
cannot retrieve UK statements, and the [Revolut Business API](https://developer.revolut.com/docs/guides/manage-accounts/get-started/sign-up-for-revolut-business-account)
does not cover personal accounts. Search for [Halifax](https://support.truelayer.com/hc/en-us/articles/50052854886673-Halifax-is-Migrating-to-Lloyds-What-This-Means-for-Your-Integration)
to find Lloyds for new connections. Banks outside the configured provider’s
coverage stay searchable for imports. No bank credentials are needed to import.

### Bank and credit card directory

The bundled directory is a snapshot of the [TrueLayer UK provider list](https://auth.truelayer.com/api/providers?country=uk).
It includes 34 UK options, counting personal and business variants separately.
The snapshot lets you browse without sending requests to a third party. A listing
does not guarantee live access. With setup complete, the app checks the
[provider directory](https://docs.truelayer.com/reference/getproviders) for the configured
client on opening the picker and again before authorisation. The client ID goes to
TrueLayer, never your search text or household details. Only UK Open Banking
products supporting balances, transactions and offline access are offered.

1. An administrator needs a dedicated **TrueLayer Data API v1** app with production
   access to the desired providers. Check eligibility, prices and approval with
   TrueLayer first. Family Finance does not provision access, supply keys or
   enrol you. Use only a data-only client without payment permissions.
2. In [Console](https://console.truelayer.com/) register
   `https://console.truelayer.com/redirect-page`. This manual hand-off uses
   [TrueLayer's console redirect](https://docs.truelayer.com/docs/generate-an-auth-link)
   intended for testing. It requires an app permitted to use it. This is a
   self-hosted preview, not a hosted production callback service. Use a trusted
   private browser over HTTPS. Never register a Home Assistant ingress URL.
3. Select **Open Banking setup** in the picker. Save the app ID and secret
   once. This checks the enabled directory. The secret is checked when you
   finish a connection. Replacing the app affects new links and renewals.
4. Choose the bank and select bank accounts or credit cards. Follow **Continue**
   to authorise with the bank. Paste the complete final TrueLayer address into
   the masked field within ten minutes. Treat the address as a secret. Clear
   clipboard and browsing history afterwards. Do not share it or enter a PIN,
   bank password or security code into Family Finance.
5. Link the discovered GBP accounts carefully, then sync. The app reads booked
   transactions and balance snapshots. Verify opening balances separately.
   [Credit card debt and purchases](https://docs.truelayer.com/docs/account-and-card-data)
   count as negative amounts. For cards without a stable reference, the adapter
   counts matching amounts, times and descriptions within a day. Check Review
   if a bank changes a description or timestamp. Never connect the same real
   account through two providers.

The backend binds a one-time consent to the administrator, app, bank and product.
It exchanges codes and refresh tokens only at the fixed TrueLayer HTTPS token
endpoint. Data requests are read-only GETs. Redirects are refused. The client
secret and refresh token are encrypted in the local vault. New consent may be
required by the bank. Use **Renew access** on the same connection, then confirm
any new account mappings. Disconnect removes the local connection credential,
not the shared application settings. Revoke access with the bank too. Migration
0086 records the selected product and extends transaction provenance. Back up
before upgrading. Downgrade is blocked if it would lose TrueLayer history.

#### What we checked for 1.7.0

On 18 December 2026 we compared each bank ID, name, product and requested
permission with the public TrueLayer UK directory. All 59 combinations across
34 entries matched. The rows below describe advertised permissions. They
cannot establish whether a particular customer can sign in or sync.

| Advertised products | UK directory entries |
| --- | --- |
| Bank accounts only (4) | Danske Bank, Mettle Bank, Wise, Zempler (formerly Cashplus) |
| Credit cards only (5) | American Express, Barclaycard, Capital One, M&S Bank, MBNA |
| Both (25) | Bank of Scotland, Bank of Scotland Business, Barclays, Barclays Business, first direct, HSBC, HSBC Business, Lloyds, Lloyds Business, Monzo, Nationwide, NatWest, NatWest Bankline, Revolut, Royal Bank of Scotland, Royal Bank of Scotland Bankline, Santander Business, Santander Personal, Starling, Tesco Bank, Tide, TSB, Ulster Bank, Ulster Bankline, Virgin Money Credit Card |

Only customers with eligible accounts can confirm the complete journey for
each bank. We used simulated responses. No individual bank has been verified
end to end through the new TrueLayer connector. The existing direct Starling
connection is separate.

TrueLayer says [stable transaction IDs are optional](https://support.truelayer.com/hc/en-us/articles/8338166637201-What-is-normalised-provider-transaction-id).
If a bank account booking lacks one, the sync stops to avoid duplicate entries.
Use statement import if needed. Credit cards use the fallback described above
when possible, so check repeated purchases and refunds carefully.

To help verify your bank, check sign-in, the correct GBP account, the booked
balance and a few completed transactions. Sync again and check for duplicates.
When you renew consent, confirm the account mapping and check the same entries
again. In a bug report include the bank name, product, app version and failing
step. Omit financial details, screenshots, credentials and consent links.

### Existing Enable Banking sessions

For households with a pre-authorised session, use [Enable Banking](https://enablebanking.com/open-banking-apis).
A single adapter covers multiple institutions where the bank offers the necessary
data. Check your bank, account type and [access terms](https://enablebanking.com/terms/)
before proceeding. Limited linked-account access has restrictions. Broader use can
require a commercial agreement and [monthly charges](https://enablebanking.com/docs/faq).
Family Finance does not sign you up, supply credentials or buy a plan.

1. In your own [provider application](https://enablebanking.com/docs/api/control-panel/),
   enable **only account information (AIS)**. Keep the RSA private key safe.
   Use a dedicated application for this household. Do not use a key shared with other services.
2. Complete the provider's [bank authorisation and session creation](https://enablebanking.com/docs/api/reference/)
   outside Family Finance. Choose a UK bank and grant read access to the intended
   accounts. You need the application ID, the authorised session ID and your
   unencrypted RSA PEM file (2048 to 4096 bits). The session ID differs from
   the temporary consent code. This is an advanced integration for users with
   API access. There is no in-app bank sign-in or credentials broker.
3. On a trusted HTTPS connection, open **Banking**, open the bank picker and select
   **Already have an Enable Banking session?**. Enter the IDs and select the PEM file. Check each
   proposed GBP account before creating or linking it. Link only one active feed
   to an account. Use a clear label for each connection.
4. Run **Sync now** and check the balances and history. A booked balance
   can lag the transactions. The adapter displays it separately, with the
   reporting date when known. It never adjusts your opening ledger balance.
   New accounts start at zero. Verify the opening in **Accounts** after syncing. Only booked GBP transactions
   with stable entry references and a booking date are accepted. Incomplete
   results fail the feed without advancing the cursor. Check **Review** for possible
   overlaps with imports or manual entries. Scheduled sync honours provider retry
   windows. A bank that lacks these fields or booked balances may be unsuitable.
   Check provider limits before choosing a short refresh interval.
5. For renewal, authorise a fresh session outside the app, use **Replace token**
   on the same connection and discover accounts again. Check for new proposals
   if the bank changes its account identifiers. **Disconnect** removes local
   credentials and stops future sync while preserving ledger history. Revoke
   consent at the bank or provider separately. Rotate the application key
   there too if it has been exposed.

### Handling credentials and upgrades

The local vault encrypts the credentials as a single secret. Protect the host,
vault key, provider key and backups. The backend signs short-lived requests
locally. Only HTTPS GET requests to the fixed Enable Banking API host are used
by this adapter. Redirects are rejected. An inactive application, payment-enabled
application or expired consent fails validation. No application private key goes
to the provider. No real credentials should be shared in support reports.

Back up before upgrading. Migration 0085 widens the transaction source constraint.
Downgrade refuses to discard or relabel connector history. If this provider has
been used, restore a pre-upgrade backup in isolation and account for newer activity
before rolling back.
