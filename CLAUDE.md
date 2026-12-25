# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A multi-user, OAuth 2.1–protected **remote MCP gateway** that lets a small trusted circle each connect their own upstream-service accounts to Claude (mobile/desktop/web). The gateway terminates OAuth, performs the adapter-specific login — a credential form (garmin) or a redirect to the upstream's own OAuth (whoop: `/whoop/oauth/callback`) — stores per-account encrypted blobs, and forwards `/<adapter>/mcp` via one of three strategies: **worker** (garmin — spawns + reverse-proxies to a per-user subprocess of the **unmodified** `garmin_mcp` worker, `github.com/Taxuspt/garmin_mcp`), **remote** (no subprocess; forwards to a hosted upstream MCP, injecting the account's credentials as headers), or **local** (whoop — no subprocess, no shared upstream; the MCP server runs in-process, see `adapters/whoop/mcp.py`). No in-tree adapter uses the remote strategy today — rohlik used it until Rohlík shipped its own OAuth MCP (2026-07); the strategy stays covered by `tests/test_remote_forward.py` via a stub adapter.

The canonical design and the task-by-task implementation plan live in `docs/superpowers/specs/` and `docs/superpowers/plans/` — read them for rationale and the full data flow, but treat them as dated design records: the 2026-07-05 multi-adapter spec still describes a rohlik adapter that was implemented and then retired (2026-07-06, Rohlík ships its own OAuth MCP) — don't re-add it. Operator-facing docs (env-var reference, monitoring, deploy checklist) live in `README.md`; operational scripts (`status`, `revoke`, `usage`) live in `scripts/` and are documented in README → Monitoring.

## Commands

```bash
# Tests — the `--extra dev` is REQUIRED: pytest lives in [project.optional-dependencies].dev,
# so plain `uv run pytest` fails with "no module named pytest".
uv run --extra dev pytest -q                          # full suite
uv run --extra dev pytest tests/test_oauth.py -v      # one file
uv run --extra dev pytest tests/test_oauth.py::test_metadata_shape -v   # one test

# Run the gateway locally (no Garmin needed to exercise the OAuth surface).
# DATA_DIR defaults to /data (not writable locally) — point it somewhere writable.
# GATEWAY_SECRET must be >=32 chars AND must not start with "change-me" (startup guard).
# To exercise the full /<adapter>/mcp path locally, also set GARMIN_MCP_CMD (garmin-mcp isn't on
# PATH): GARMIN_MCP_CMD="uvx --python 3.12 --from git+https://github.com/Taxuspt/garmin_mcp garmin-mcp"
GATEWAY_SECRET="$(openssl rand -base64 48)" PUBLIC_URL=http://localhost:8088 PORT=8088 \
  DATA_DIR=./.localdata uv run missingmcp

# After changing adapters/whoop/mcp.py's TOOLS table, regenerate the landing
# page's tool listing:
python scripts/gen_whoop_tools.py
# ...and the same for the car connector (adapters/car/mcp.py TOOLS → templates/car.html):
python scripts/gen_car_tools.py

# After changing the link-preview card's copy or palette, redraw static/og.png
# (Pillow is not a project dependency, hence --with). The `?v=` cache-buster in
# pages.py is derived from the file's hash, so a redraw invalidates scraper caches
# by itself:
uv run --with pillow python scripts/gen_og_image.py
# per-connector cards: --variant car → static/og-car.png (alt text in pages.OG_IMAGES;
# an adapter picks its card via an optional `og_image` attribute)
uv run --with pillow python scripts/gen_og_image.py --variant car

# Production (missingmcp.com) runs on hydra (Hetzner VM, docker compose + Caddy
# behind Cloudflare; runbook deploy/README.md) and auto-deploys on every push to
# main via .github/workflows/deploy.yml — pushing = deploying. Verify after push:
# gh run list --workflow deploy.yml. (Self-host: plain `docker run` — see README.)
```

There is no separate lint step configured.

## Hard constraints

- **Never modify or import `garmin_mcp`.** Interact with it *only* as a black box via its documented CLI entrypoint (`garmin-mcp`) and env vars (`GARMIN_MCP_TRANSPORT`, `GARMIN_MCP_HOST`, `GARMIN_MCP_PORT`, `GARMINTOKENS`, `GARMIN_MCP_STATELESS_HTTP`). No source edits, no importing its internal modules.
- **Pin `GARMIN_MCP_REF`** to a reviewed commit SHA in production (the `main` default is a floating ref — supply-chain risk). After bumping the pin, run `python scripts/gen_garmin_tools.py` — it regenerates the "All tools" section of `src/missingmcp/templates/garmin.html` from the new ref.
- **The worker lives in its own venv** (`/opt/garmin-mcp` in the image, symlinked onto PATH). `garmin_mcp` pins its own `garminconnect` (0.3.2); in a shared site-packages that pin silently overwrote the gateway's sign-in library (prod ran 0.3.2 until 2026-10-12). Never install `garmin-mcp` into the gateway's environment.
- **Python 3.12** (matches the worker's interpreter). All source under `src/missingmcp/`, all tests under `tests/`.

## Architecture

Request flow (one user, one device):

```
Claude → OAuth 2.1 (DCR → /<adapter>/oauth/register → /<adapter>/oauth/authorize → /<adapter>/oauth/token, PKCE S256, RFC 8414 discovery at /.well-known/oauth-authorization-server/<adapter>)
       → adapter-specific login (garmin: garminconnect, password discarded, tokens kept; whoop: redirect to WHOOP's own OAuth, callback at /whoop/oauth/callback)
       → encrypted blob in SQLite, keyed by (adapter, account_key)
       → on POST /<adapter>/mcp, forward strategy (RFC 9728 discovery at /.well-known/oauth-protected-resource/<adapter>/mcp):
           worker (garmin): ensure the user's worker subprocess (127.0.0.1:<port>) → reverse-proxy
           remote (no in-tree adapter today): stream-forward to forward.upstream_url with forward.headers(blob) injected
           local (whoop): forward.handle(conn, account_key, blob, body) runs the MCP server in-process — no subprocess, no upstream_url
```

Modules (`src/missingmcp/`), in dependency order — one responsibility each, composing through small explicit contracts. **Full detail: [`docs/architecture.md`](docs/architecture.md).**

- **`config.py`** — `Config` frozen dataclass + `load_config(env)`; the single source of all tunables. Refuses to start without a valid `GATEWAY_SECRET`.
- **`log.py`** — structured JSON logging to stdout, with stdlib/uvicorn/warnings records bridged into the same stream.
- **`store.py`** — SQLite schema, AES-256-GCM crypto, token hashing, adapter-keyed CRUD, plus the data-hygiene ops the lifespan loop drives.
- **`security.py`** — PKCE S256 verify, redirect_uri allowlist, `CsrfStore`, sliding-window `RateLimiter`, security headers, `read_body_limited`.
- **`pages.py`** — `render_page`: wraps a `templates/` fragment in the shared site chrome, so every page is one visual site.
- **`adapters/base.py`** — the adapter contract: `Adapter` protocol, the three forward strategies as protocols, the login result shapes. The seam between the core and upstream services.
- **`adapters/garmin/`** — form-login adapter on the worker strategy: `garminconnect` wrapper, MFA state, worker CLI/env contract.
- **`adapters/whoop/`** — upstream-OAuth adapter on the local strategy: `api.py` (WHOOP v2 client + rotating refresh), `mcp.py` (the in-process MCP server that *is* `/whoop/mcp`).
- **`adapters/car/`** — form-login adapter on the local strategy, one connector for every car **brand** (picked per account; blob carries it): `skoda.py` (MyŠkoda Public API client + brand-neutral normalization), `bmw.py` (BMW CarData — every BMW Group make: BMW, Mini, Rolls-Royce, Toyota Supra, BMW Motorrad; tested on BMW only: device-code sign-in via the second-factor step, rotating refresh, read-only), `common.py` (shared error type + VIN rule), `mcp.py` (the in-process MCP server that *is* `/car/mcp`). Always registered (users bring their own key; no operator secret). Beta.
- **`oauth.py`** — metadata (RFC 8414), DCR (RFC 7591), the authorize form + adapter login + MFA two-step, and `/token` exchange.
- **`backup.py`** — off-box DB backups: SQLite snapshot → S3-compatible bucket, weekday-rotated keys. Disabled unless all `BACKUP_S3_*` are set.
- **`report.py`** — daily per-connector user stats (new / active / total + 7-day new / active) for the previous UTC day, computed from the DB (activity from `daily_activity`, ADR 0003); printed by `scripts/daily_report.py` (`sudo mmcp report`), which the operator's Grok bot reads. The app posts nothing itself. (Log-based monitoring is external to the app, which can't read its own stdout: uptime + host alerts, run by the operator outside this repo, and the read-only `mmcp` ops command on hydra — see `deploy/README.md`.)
- **`mailer.py`** — operator mail campaigns via Cloudflare Email Sending (REST): drains the active campaign from the lifespan loop in small batches under `MAIL_DAILY_CAP`, most active users first. Disabled unless `MAIL_API_TOKEN`/`MAIL_ACCOUNT_ID`/`MAIL_FROM` are set. Operator side: `scripts/campaign.py` + `campaigns/<slug>.txt`; `/unsubscribe` lives in `app.py`. Reports progress only as `campaign-*` log events — never mails or posts to the operator.
- **`usage.py`** — the public usage meter: per-adapter "N people used this in the last 30 days" count (30-day rolling window, protocol traffic excluded, hidden below 10), TTL-cached; `app.py` fills the `{USAGE_METER_<ADAPTER>}` placeholders per request.
- **`telemetry.py`** — PostHog events + an optional OTLP tee of the structured log stream (`POSTHOG_LOGS`, off by default — cost). Env-gated by `POSTHOG_API_KEY` (unset ⇒ every function is a no-op), fire-and-forget throughout. MCP usage leaves as aggregates only — `mcp_active` (once per account per UTC day) and `mcp_tool_calls` (per tool per UTC hour, flushed by the lifespan loop and on shutdown), both personless; no per-call events (cost). Funnel events stay identified.
- **`workers.py`** — `WorkerManager`: per-account lazy spawn under a lock, `/healthz` poll, idle reaper, LRU cap, token-rotation read-back into the store; worker output pumped into the structured log.
- **`workdir.py`** — `workdir_name`: the account's directory under `users/`, unique per `account_key`; stdlib only, shared with the scripts.
- **`gate.py`** — `HeavyCallGate`: queue for CPU-heavy tool calls (`forward.heavy_tools`), per account and node-wide.
- **`proxy.py`** — `authenticate` (Bearer + rate limits) and `handle_mcp`: shared core + strategy dispatch, every auth failure funnelling through `_reauth_required`.
- **`app.py`** — `build_app`: routes, middleware, shared singletons (one `WorkerManager` per worker-based adapter), the campaign `/unsubscribe` page, and the lifespan reap/cleanup loop. `main()` is the console entrypoint.

## Cross-cutting invariants (easy to break, hard to see from one file)

- **`account_key`** = the normalized **lowercased login email**, scoped by `adapter`. `(adapter, account_key)` is the join key across every table *and* (with `account_key` alone) the worker registry. A Bearer token carries its `adapter`; the proxy rejects a token used on a different adapter's `/mcp`.
- **Secret handling:** the Garmin **password is never persisted or logged** (held in a local, `del`-ed right after `start_login`). **Bearer tokens and client secrets are stored only as SHA-256 hashes.** Garmin tokens are AES-256-GCM encrypted at rest (`token files 0600`, `dirs 0700`). Logs carry at most an 8-char hash prefix. (A remote-strategy adapter may need to keep login credentials in its blob — the upstream authenticates every request — but they still live only inside the encrypted blob, never logged, never materialized to files.) **Telemetry egress obeys the same rule:** identity + metadata only, never MCP bodies, credentials or form contents — the account email travels only as PostHog's `distinct_id`.
- **WHOOP refresh tokens rotate on every use:** WHOOP invalidates the old refresh token the instant a new one is issued, so only the gateway ever refreshes (never a worker — there is no whoop worker), refreshes are serialized per account under an `asyncio.Lock` (`WhoopApi.ensure_fresh`), and the rotated blob is always persisted to the store *before* it's used for a request. Refresh requests carry `scope: offline` — the scope WHOOP requires to keep issuing refresh tokens at all.
- **Garmin rotates too — inside the worker's token file.** garth rewrites `garmin_tokens.json` on Garmin's refresh-token rotation, so `WorkerManager` persists that file back to the store (read-back via `forward.read_back`, injected `persist` callback): periodically from the lifespan loop (`persist_rotated()`, under the per-account lock), on reap/evict/shutdown, and on `ensure_worker`'s respawn path — which must materialize the recovered rotation, never the caller's stale blob. The read-back only ever updates an existing row (`store.update_account_blob`): a worker can outlive a purge and must not bring the account back. Never persist a torn (unparseable) file, and never "repair" from disk without a process-local baseline: a fresh process trusts the store (the file may predate a re-login) — drift older than the process is the explicit backfill's job.
- **Verify-then-persist:** in `oauth.py`, `adapter.verify` is the only "expectedly failing" step and gates `_finish` (which does upsert + code-mint + redirect) on **every** authorize path. A login/verify failure re-renders the form; a wrong MFA code re-prompts. Don't move `adapter.verify` back into `_finish`.
- **Blocking adapter sign-in runs off the event loop, capped.** `adapter.start_login` / `resume_second_factor` / `verify` do **synchronous** network I/O (garminconnect, WHOOP profile fetch); **every** call site in the async OAuth handlers — `oauth.authorize_post` (login + MFA) **and** `oauth.authorize_callback` (upstream-OAuth verify) — must go through `_bounded` (`asyncio.to_thread` + `wait_for(config.login_timeout)`), never directly. A direct call freezes the single-node event loop for every user, and a Garmin login that's being rate-limited can block ~2 minutes (a 125s POST was observed; the callback `verify` was a later-caught instance of the same bug). A timeout re-renders the form (`*-timeout` log events); the abandoned worker thread finishes on its own. **Garmin sign-ins additionally pass a process-local SSO circuit breaker** (`GarminAdapter.breaker`, `SsoBreaker`): one `reason="blocked"` failure opens it for a cooldown, during which `start_login` fails fast with the same "blocked" message instead of burning ~30s of login strategies against Garmin's rate limiter (events `login-breaker-open` / `login-breaker-reject`; reliability ticket 12). An abandoned timed-out thread that later fails "blocked" still trips it. MFA resume deliberately bypasses the breaker — a pending session already passed the portal. **The egress rest outlives the process** (`EgressPool.attach`, table `egress_state`, wall clock): level + rest end per route label survive deploys, reset only by a sign-in getting through or by the probe seeing the label leave from a new IP (`ip_learned`) — a different IP is a different egress to Garmin. A block that trips an egress fails the sign-in over to the next route once; a block on that retry (`record_blocked(failover=True)`) is the account's and never counts against a healthy egress. **A dead proxy is not a Garmin block:** a sign-in whose proxy couldn't carry the request (`login.start_login` reason `egress`, matched on curl's proxy-failure text) never cools the account or counts toward the egress's block trip; the egress rests `EGRESS_DOWN_REST_S` and the same call fails over to the next route (2026-10-16..18 three proxy ports lost their floating IPs and their sign-ins were misreported as "rate-limited"). **One in-flight sign-in per login email** (`EgressPool.begin`/`end`): the slot is released in `start_login`'s `finally` inside the worker thread, i.e. only when Garmin really answered — an abandoned timed-out thread keeps holding it, which is the point (overlapping sign-ins were the main avoidable traffic; `.scratch/failing-logins/`).
- **Per-IP rate limits assume a trusted reverse proxy.** Every `<name>:<ip>` limit keys on `request.client.host`, which is the real client IP only because `main()` runs uvicorn with `proxy_headers=True` + `forwarded_allow_ips` (default `*`) — in production hydra's Caddy resolves the client IP from `CF-Connecting-IP` (trusted only from Cloudflare's ranges) and **replaces** `X-Forwarded-For` with that single entry, so it is non-spoofable (`deploy/Caddyfile`). Remove that and all per-IP limits silently collapse into one shared-edge-IP bucket (cross-user DoS). `unauth:<ip>` gates only token-less requests; a valid Bearer is governed by `tok:<hash>` alone (the real per-session limit).
- **Worker reap/evict/replace all gate on `inflight`.** `reap_idle`, `_enforce_cap`, and `ensure_worker`'s reuse/replace path must never kill a worker with `inflight>0`; `ensure_worker` holds the worker in-flight across its `_healthy()` await (so a concurrent reap can't pop a just-validated worker), and `_enforce_cap` counts `_reserved` spawns toward the cap. **A terminated worker's port cools down** (skipped by `_alloc_port`, which round-robins instead of lowest-free-first) until its process is observed dead — a dying uvicorn still answers `/healthz`, and validating a fresh spawn against its predecessor's listener hands the forward a dead port (~100 user-facing 502s/day before the fix; reliability ticket 12). The proxy additionally retries a `ConnectError`ed worker forward once, re-running `ensure_worker`.
- **CPU is the scarce resource; two queues guard it.** FIT parsing is pure Python (a full core per account), and each worker boot costs ~1.5 CPU-seconds. On 2026-12-24 up to 69 parallel FIT calls starved the boots, every boot then missed `worker_startup_timeout`, and retries kept it that way until a restart. So `proxy.handle_mcp` queues `forward.heavy_tools` in `HeavyCallGate` **before** the Bearer re-check + blob load, and `ensure_worker` takes a boot slot **before** the startup deadline starts. A slot is released by `ReleasingResponse` (never by the stream generator, which may not start). No free boot slot is `WorkerSpawnBusy` → 503, never the re-auth 401. When a pin bump adds a tool that parses FIT files, add it to `GarminWorkerForward.heavy_tools`.
- **A healthy worker is not yet a signed-in worker.** Since garmin_mcp `e8554bc` the worker logs in to Garmin on a background thread and answers `/healthz` *before* the sign-in resolves; since `8e809d8` it also exposes `GET /readyz` (`ready`|`pending`|`failed`). `ensure_worker` additionally blocks on that readiness probe (`forward.readiness_path`, optional on the WorkerForward protocol, probed with `getattr` like `read_back`), inside the same `worker_startup_timeout` budget: `failed` → `WorkerCredentialsRejected` → re-auth 401 (self-heal, event `worker-login-rejected`), still `pending`/unreachable at the deadline → plain `WorkerStartError` (event `worker-login-timeout`). Stderr is still logged for diagnostics but no longer scraped for sign-in wording. Without the gate, stale tokens would surface as per-call "run garmin-mcp-auth" tool errors a missingmcp user can't act on, and the re-auth flow would never trigger. Injected test spawns omit `readiness_path` and skip the wait.
- **PKCE S256 only** (`plain` rejected); **`redirect_uri` exact-match allowlist** enforced on `authorize_get`, the login branch *and* the MFA branch of `authorize_post`, and at `/token`.
- **Garmin workers are stateless by default** (`GARMIN_MCP_STATELESS_HTTP`, config `garmin_stateless_http`): MCP sessions used to live inside the worker process, so every eviction/reap/respawn turned the client's next call into 404 "Session not found". The gateway always passes the flag explicitly (`GarminWorkerForward.env`) and validates it at startup — garmin_mcp exits on an unknown value, which would fail every spawn. With it on, `proxy.handle_mcp` answers GET/DELETE with 405 before touching a worker (forward attribute `stateless`, probed with `getattr`): a stateless GET stream can never carry a message but would hold the worker in flight until the 15-min edge cutoff. `false` is the rollback switch.
- **Workers bind `127.0.0.1` only** — only the gateway reaches them. TLS terminates in front of the gateway (Cloudflare + Caddy in production; a self-hoster brings their own proxy).
- **Process-local state** (worker registry, `AuthState`, `CsrfStore`, `RateLimiter`) means the gateway is **single-node by design**. The durable record is SQLite on `/data`; the worker registry is ephemeral and rebuilt lazily from persisted tokens after a restart.
- **The adapter owns identity normalization:** `LoginOk.account_key` is already normalized via `base.normalize_account_key` (strip + lowercase — the single owner of the rule); `oauth._finish` persists it as-is.
- **Everything goes to stdout as structured JSON.** NOTHING may write plain text to stderr — the log pipeline files it as error-severity (docker's journald driver on hydra). Log event names and fields are a stable schema (operators query them in the logs) — refactors must not rename events or the `status`/`reason` values.
- **Path-scoped connectors:** each adapter is mounted under `/<adapter>` — the connector is `/<adapter>/mcp` (e.g. `/garmin/mcp`), OAuth endpoints are `/<adapter>/oauth/*`, and discovery is path-scoped: `/.well-known/oauth-authorization-server/<adapter>` (RFC 8414, issuer `PUBLIC_URL/<adapter>`) and `/.well-known/oauth-protected-resource/<adapter>/mcp` (RFC 9728). There is no bare `/mcp` alias.
- **The campaign send ledger is at-most-once.** `campaign_sends` has one row per (campaign, recipient); `mailer.Mailer` writes `sending` *before* the API call. A row still `sending` at the next run (crash) and any ambiguous failure (timeout, 5xx) become `unknown` — never automatically re-sent; only the operator requeues them. A recipient-specific rejection (400/422) costs that recipient an attempt; an account-wide error (401/403/429, connect failure) charges nobody and backs the mailer off. Unsubscribes are global (`unsubscribes`) and enforced in `store.next_pending` — the one choke point before every send, requeues included. A GET on `/unsubscribe` must never unsubscribe (link scanners prefetch) — only POST does; the page carries no posthog-js (its URL holds the token), and only unknown tokens are rate-limited (one-click POSTs come from Gmail/Yahoo's shared IPs).
- **Car: one upstream call per sign-in, 20/h per car.** The Škoda upstream allows 20 requests/hour per VIN, shared with the owner's other keys. So `CarAdapter.start_login` makes the sign-in's only upstream call (`?include=operations`, capturing key expiry + supported operations into the blob) and `verify` checks the blob **offline**. Don't add a network call to `verify`. The car `account_key` is a **typed, unverified email** (the upstream exposes no identity), so anyone can sign in "as" any email. The guard is `CarAdapter.credential_subject` (brand + VIN): `oauth._finish` revokes the account's access tokens **and** pending auth codes whenever a sign-in changes the subject (event `account-subject-changed`). Never drop that hook, or the first squatter's token would ride the real owner's key. For the same reason `proxy.handle_mcp` re-checks the Bearer (`store.token_still_valid`, read-only) **after** awaiting the request body and loads the blob with no await in between. Never put an await between that re-check and `get_account_tokens`. The in-flight `operations[]` refresh in `car/mcp.py` is a compare-and-set against the stored blob (a reconnect may land mid-read). The API key and VIN live only in the blob; `get_vehicle_status` never returns location, plate, car name or full VIN (location only via `get_vehicle_location`). The S-PIN is never collected. An upstream 401 → `SessionExpired` → re-auth; every other upstream error is a tool error.
- **Car `bmw` brand: rotating refresh + ~50 requests/day per Client ID.** BMW CarData refresh tokens rotate, so the WHOOP rule applies: only the gateway refreshes (`BmwClient.ensure_fresh`, per-account lock, re-read the stored blob inside it) and the rotated blob is persisted before use. The daily quota is shared with the owner's other apps on the same Client ID, so one telematic read (15-min cache) serves status *and* location. The sign-in proves the VIN as a `PRIMARY` mapping of the BMW account — that's what makes `credential_subject` (`bmw:<VIN>`) safe. The confirm page's code + link come from the optional `second_factor_fields(state)` adapter hook (probed with `getattr` in `oauth.py`).
- **Adapter retirement is an explicit list, never registry-absence.** `adapters.RETIRED_ADAPTERS` names the adapters whose rows the cleanup loop purges from every table. A missing env var (e.g. `WHOOP_*`) drops an adapter from the registry *without* retiring it — conflating the two deletes live users' data ([ADR-0001](docs/adr/0001-retired-adapter-cleanup.md)).

## Testing approach

- `garminconnect` is **fully mocked** — the unit/integration suite never touches real Garmin. The worker manager and proxy are tested against a **fake worker HTTP server** (`tests/conftest.py::fake_worker`); the remote strategy against a **fake remote upstream** (`fake_remote`) driven through `conftest.StubRemoteAdapter` (`tests/test_remote_forward.py` + the generic authorize-flow tests in `test_oauth.py`); the local strategy the same way, through `conftest.StubLocalAdapter` (`tests/test_local_forward.py`); the upstream-OAuth login shape generically through `conftest.StubUpstreamOAuthAdapter` (`test_oauth.py`); backups against the same fake upstream posing as S3 (`tests/test_backup.py` — the SigV4 signer was additionally verified once against a real bucket). The whoop adapter itself (both pieces wired together) is covered end-to-end against a **fake WHOOP upstream** (`tests/conftest.py::fake_whoop`, a `FakeWhoopUpstream`) in `tests/test_whoop_e2e.py`. The car adapter runs against a **fake Škoda Public API** (`tests/conftest.py::fake_skoda`, `FakeSkodaUpstream`, with sentinel values for identity/location so privacy tests can grep for leaks) in `tests/test_car_*.py`; the real Škoda API is covered only by the manual release gate on the operator's car.
- Consequently the **real `garminconnect` login/token-dump/resume path is not covered by automated tests**, and neither is the real WHOOP OAuth exchange/refresh. A manual end-to-end smoke test — Garmin (email/password, MFA) and WHOOP (provider sign-in, tool calls, and a token refresh once the access token expires) — is the release gate before connecting real users.

## Agent skills

### Issue tracker

Issues and PRDs live as markdown files under `.scratch/<feature>/` in this repo (no remote issue tracker). See `docs/agents/issue-tracker.md`.

### Triage labels

Default vocabulary — each triage role's string equals its name (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`), recorded as a `Status:` line in each issue file. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `CONTEXT.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.
