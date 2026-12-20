# Operations Runbook — Family Finance

Day-2 operations for the add-on: install, health, backup/restore,
bank re-auth, upgrade rollback and diagnostics. Written for a clean
operator — every step uses the UI or a documented endpoint.

## 1. Install & setup

| Component | Where | Notes |
|---|---|---|
| App (add-on) | Settings → Add-ons → Family Finance | Updates ship via the add-on store; update the add-on **first**, then the integration |
| Entities (integration) | HACS → Family Finance (Entities) | Restart HA after updating |
| Shared data | `/share` mapped volume | The DB lives under the add-on's `/data`; snapshots under the configured `backup_dir` |

Post-install: open the sidebar panel — the first HA user becomes the
admin profile automatically (no setup wizard needed).

## 2. Health & readiness

| Probe | Endpoint | Meaning |
|---|---|---|
| Liveness | `GET /healthz` | Process is up — always 200 |
| Readiness | `GET /readyz` | Database, migrations and boot checks. The database probe closes its own connection on success or failure. Degraded readiness returns 503 with component details. |

When the add-on shows "unhealthy": read the add-on Log first — the
120 s healthcheck grace covers alembic migrations on big databases.

## 3. Backups

- **Take a snapshot:** Settings → Backup → *Take snapshot*
  (or `POST /api/v1/admin/backups`). The button locks while a
  snapshot runs and the list shows newest-first with a `Latest`
  badge.
- **Every app boot** also writes a **pre-migration snapshot** before
  Alembic runs — the latest-before-upgrade snapshot is the rollback
  anchor.
- **Download:** `GET /api/v1/admin/backups/{name}/download` — keep an
  off-box copy before any risky operation.

## 4. Restore

- **Same install:** `POST /api/v1/admin/restore` queues a listed snapshot
  for the next boot. The server checks SQLite integrity and verifies the
  Family Finance application metadata and migration revisions.
- **Move installs (upload):** `POST /api/v1/admin/restore/upload`
  accepts a downloaded snapshot and stores it in the pending directory.
  The default maximum snapshot size is 512 MiB. Use the add-on's
  `restore_upload_max_bytes` option or `FF_RESTORE_UPLOAD_MAX_BYTES` in
  standalone installs if a larger snapshot must be moved.
  Boot migrates a temporary copy, checks required columns and foreign
  keys, then replaces the destination through SQLite. If validation
  fails, readiness reports `restore_failed` and the current data stays
  available. Select another backup or restart to resume using that data.
- **After a restore:** bank connections need re-authentication
  (§5) — the vault key does not travel with the backup by design.

## 5. Bank connection re-auth (Starling)

Symptoms: sync runs failing with `401`/`422 re-authenticate` in the
add-on log or Settings → Banking showing a degraded connection.

1. Generate a new personal-access token in Starling (same scopes:
   accounts, balances, transactions read).
2. Settings → Banking → connection → **Rotate token**
   (`POST /api/v1/banks/connections/{id}/rotate`).
3. Trigger a manual sync — the cursor clears once a run succeeds.

Provider `429` responses from discovery, balance or feed requests persist
their `Retry-After` window on linked cursors (60 seconds when absent).
The connection deadline also lives in `app_meta` under
`bank_retry_at:<connection id>`, including before any account is linked.
Discover and Balances enforce it too; successful re-authentication clears it.
Scheduled refresh and **Sync now** wait for that connection-wide window,
including newly linked sibling accounts. An optional Spaces permission
failure instead delays only the denied space until the next configured
sync interval; valid main-account feeds remain usable. While any linked
cursor is waiting, connection-wide discovery and balance refresh wait too.
Settings shows
credential connection status separately from account sync failures and
the retry time. A DNS failure needs network/DNS recovery; it does not
mean the token has been revoked. A complete successful connection refresh
clears stale errors. An incomplete Spaces response never closes mappings.

## 6. Upgrade rollback

If an upgrade boots badly:

1. Stop the add-on; restore the **pre-migration snapshot** via
   `POST /api/v1/admin/restore` (or copy it back over `/data` if the
   app won't boot — the snapshot is a plain SQLite file).
2. Downgrade the add-on to the previous store version.
3. If the DB already migrated forward, alembic will refuse to run
   against the older app — restore first, then downgrade.

## 7. Diagnostics

`GET /api/v1/diagnostics` returns a sanitised JSON bundle:

- `app.version`, `database.alembic_revision`, per-table row counts
- `scheduler` — `tick_seconds`, effective `sync_interval_minutes`
  and its `sync_interval_source` (`environment` | `app` | `default`)
- `runtime` — in-process counters (issue #460): `ticks_total`,
  `tick_errors`, `last_tick_at`/`last_tick_ms`/`last_tick_error`,
  `requests_total`, `errors_5xx`, and `db_locked_total` — SQLite
  lock/busy timeouts observed by the error handler. A rising
  `db_locked_total` or a stale `last_tick_at` is the first place to
  look when the dashboard feels intermittently unresponsive.
- `sync[]` — per-account cursor status, `retry_at`, last success
- `bank_connections[]` — provider status + sanitised last error
- `recent_failures` — last 10 failed sync runs + notification
  deliveries + pending merge-candidate count

**Privacy boundary:** amounts, payees, refs and any digit runs in
free-text fields are redacted before the response leaves the process
(`test_no_financial_values_or_identifiers`). It is safe to attach to
a support issue as-is.

## 8. Logs

All logs are structured JSON (`ts`, `level`, `logger`, `msg`,
`request_id`). Secret-shaped values (Bearer tokens, `token=`/
`password=`/`secret=`/`api_key=` params and keys) are redacted by
`SecretRedactionFilter` — verified by `test_logging_and_errors`.

- Add-on log: Settings → Add-ons → Family Finance → Log.
- Notification-rule failures log `notification rule <id> evaluation
  failed` — the rule id, never the rule content.

## 9. Scheduler

Two ticks run from the app lifespan (`sync_tick`, `notify_tick`):

- `sync_tick` drains queued manual refreshes past their backoff
  window and runs due scheduled syncs. Cadence resolves per wake
  (issue #431): an explicit `FF_SYNC_INTERVAL_MINUTES` /
  `options.json` value wins, then the admin-saved value from
  Settings → Banking & synchronisation (persisted in `app_meta`,
  survives restarts/backups), then the 4 h default. For each
  connection with due work it first refreshes provider state —
  account discovery (renames/closures) and live balances — then pulls
  the transaction feeds, matching what the manual Sync button does.
  A provider error on the refresh marks `conn.last_error` but never
  starves the feed pull; one mapping's failure marks its own
  run/cursor — never aborts the tick.
- `notify_tick` evaluates enabled rules and delivers pending
  notification deliveries. Manual and scheduled sends share one delivery lock per
  household. An overlapping caller reports zero sent while the active caller
  finishes. If HA accepts a message just before the backend stops, the pending
  row can still be retried on restart. A rule's exception is logged and the tick
  continues.

After any successful ingest (scheduled, manual Sync, or a
webhook-drained refresh — issue #429) a post-sync settlement pass
runs per household: transfer legs pair, refunds link, transfer-rule
movements match, then scored reconciliation settles expected
occurrences. A reliable match writes an `ExpectedMatch` and advances
the originating schedule (`next_date` on commitments, renewal +
price history on subscriptions) so paid items leave the Bills
overdue tile and `bills_remaining` — genuinely unpaid past-due
occurrences stay overdue. Ambiguous matches queue in Review; the
pass is idempotent across replays and a settlement fault never
fails the sync itself. The Sync response reports `auto_matched`
and `review_queued` counts.

## 10. Starling webhooks (optional, #422)

Polling stays the default. A webhook only makes a refresh arrive
sooner — it never writes the ledger itself; a verified delivery
flags the account's sync cursor and the scheduler drains it
through the normal pipeline (discovery → balances → feed) within
one tick (~60 s). If the webhook is deleted or Starling stops
delivering, behaviour degrades back to `sync_interval_minutes`
polling automatically.

Requirements: a public HTTPS URL that reaches
`POST /api/v1/integrations/starling/webhook` (a reverse proxy or
tunnel in front of the app port — ingress port 8099 must be
published for add-on installs). Do not expose more of the app
than this path requires.

Setup:

1. Create a V2 webhook on developer.starlingbank.com (feed item +
   standing order events) pointing at that URL, and copy the
   public key Starling shows for it.
2. Configure the key:
   - standalone/container: `FF_STARLING_WEBHOOK_PUBLIC_KEY`
   - add-on: `starling_webhook_public_key` in options.json /
     the add-on configuration page.
3. Restart the app. The route registers only when the key is
   present — unconfigured deployments expose no endpoint at all.

Security: `X-Hook-Signature` is verified SHA512withRSA over the
raw body against the configured public key; missing or invalid
signatures get a `401` and never queue a refresh. An unmapped
account uid is not an error — the endpoint always answers `200`
to a correctly signed delivery (non-2xx triggers Starling
retries).

## 11. Data safety reminders

- `Family Budget.xlsx` and real financial data must never be
  committed or posted — the repo is public.
- The workbook is a one-time migration source; the app is the system
  of record since the 2026-11-09 retirement sign-off.

Freshness is measured from each active Starling cursor's last successful sync,
with a grace window of twice the configured sync interval and a five-minute
minimum. A never-synced cursor uses its creation timestamp. Scheduled ticks append
one `data.stale` event per cursor/freshness episode; repeated ticks do not replay
it. A later successful sync begins a new episode. Stale events contain source,
status and date only, and retain account ownership in the integration feed.
