from __future__ import annotations
import os
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class Config:
    gateway_secret: str
    public_url: str
    port: int
    data_dir: str
    db_path: str
    garmin_mcp_cmd: list[str]
    worker_port_start: int
    worker_port_end: int
    worker_idle_ttl: int          # seconds
    worker_startup_timeout: int   # seconds
    max_workers: int
    worker_spawn_concurrency: int # workers booting at once; 0 = no limit
    heavy_calls_per_account: int  # concurrent CPU-heavy tool calls (forward.heavy_tools); 0 = no limit
    heavy_calls_total: int        # the same across all accounts; 0 = no limit
    access_token_ttl: int         # seconds; 0 disables expiry
    refresh_token_ttl: int        # seconds, renewed on every refresh; 0 = no refresh tokens
    orphan_client_ttl: int        # seconds; a 0-token OAuth client older than this is swept
    login_timeout: int            # seconds; wall-clock cap on a synchronous adapter sign-in
    sso_probe_interval: int       # seconds between Garmin SSO reachability probes; 0 = off
    garmin_sso_proxy: str         # proxy URL for the gateway's Garmin sign-in traffic; "" = direct
    garmin_stateless_http: bool   # garmin workers serve Streamable HTTP without MCP sessions
    operator_name: str
    operator_email: str
    operator_url: str             # optional homepage the operator name links to
    # Off-box DB backups (backup.py); disabled when the S3 credentials are unset.
    backup_s3_endpoint: str
    backup_s3_bucket: str
    backup_s3_access_key: str
    backup_s3_secret_key: str
    backup_s3_region: str
    backup_s3_url_style: str      # "virtual-host" (most providers) | "path"
    backup_interval: int          # seconds
    # WHOOP adapter (adapters/whoop). The adapter is registered only when both
    # client credentials are set — see adapters.build_adapters.
    whoop_client_id: str
    whoop_client_secret: str
    whoop_api_base: str           # tests/staging override; both OAuth and data URLs derive from it
    whoop_member_cap: int         # WHOOP app tier's connected-member cap; 0 = no gate
    # car adapter (adapters/car), always registered; Škoda Public API base, tests/staging override.
    car_skoda_api_base: str
    car_bmw_auth_base: str        # BMW CarData OAuth (device flow + token)
    car_bmw_api_base: str         # BMW CarData customer REST API
    # PostHog telemetry (telemetry.py); disabled when the key is unset.
    posthog_api_key: str          # public phc_ project key — gates events (and, with posthog_logs, the log tee)
    posthog_host: str             # server-side ingestion host (EU cloud by default)
    posthog_web_host: str         # posthog-js api_host — the managed reverse proxy
    posthog_ui_host: str          # PostHog app host; posthog-js needs it behind a proxy
    posthog_logs: bool            # tee the stdout log stream to PostHog Logs (off by default)
    # Mail campaigns via Cloudflare Email Sending (mailer.py); disabled unless
    # the API token, account id and from-address are all set.
    mail_api_token: str           # Cloudflare token — Account → Email Sending → Edit only
    mail_account_id: str
    mail_api_base: str            # tests override
    mail_from: str                # address on an onboarded sending (sub)domain
    mail_from_name: str
    mail_reply_to: str            # replies land here; also the mailto: unsubscribe
    mail_daily_cap: int           # stay under the provider's daily quota (shared per account)


def mail_daily_cap(env: Mapping[str, str]) -> int:
    """MAIL_DAILY_CAP — own helper so scripts/campaign.py reads the same value
    without the full load_config (which demands GATEWAY_SECRET). A new
    Cloudflare account starts at 200/day; the default leaves headroom."""
    return int(env.get("MAIL_DAILY_CAP", "180"))


def whoop_member_cap(env: Mapping[str, str]) -> int:
    """WHOOP_MEMBER_CAP — the connected-member limit of the WHOOP developer
    app's tier (Build 100, Growth 1,000). WHOOP enforces it silently: once full,
    a new member gets "Session Expired" at WHOOP's sign-in and never reaches our
    callback. Own helper so scripts/daily_report.py reads the same value without
    load_config. 0 disables the gate and the report line."""
    return max(0, int(env.get("WHOOP_MEMBER_CAP", "100")))


_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    """Strict boolean env var: a typo must stop the deploy, not reach the
    worker — garmin_mcp exits on an unrecognized GARMIN_MCP_STATELESS_HTTP, so
    a bad value passed through would fail every spawn (= re-auth 401 for all)."""
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ValueError(f"{name} must be true or false, got {raw!r}")


def load_config(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    secret = env.get("GATEWAY_SECRET", "")
    if len(secret) < 32:
        raise ValueError("GATEWAY_SECRET must be set and at least 32 characters")
    if secret.startswith("change-me"):
        raise ValueError(
            "GATEWAY_SECRET is still the example placeholder; set a real random "
            "secret (e.g. `openssl rand -base64 48`)"
        )
    data_dir = env.get("DATA_DIR", "/data")
    public_url = env.get("PUBLIC_URL", "http://localhost:8080").rstrip("/")
    cmd = env.get("GARMIN_MCP_CMD", "garmin-mcp").split()
    return Config(
        gateway_secret=secret,
        public_url=public_url,
        port=int(env.get("PORT", "8080")),
        data_dir=data_dir,
        db_path=env.get("DB_PATH", os.path.join(data_dir, "gateway.db")),
        garmin_mcp_cmd=cmd,
        worker_port_start=int(env.get("WORKER_PORT_START", "9000")),
        worker_port_end=int(env.get("WORKER_PORT_END", "9099")),
        worker_idle_ttl=int(env.get("WORKER_IDLE_TTL", "900")),
        worker_startup_timeout=int(env.get("WORKER_STARTUP_TIMEOUT", "20")),
        max_workers=int(env.get("MAX_WORKERS", "10")),
        # A boot costs ~1.5 CPU-seconds. Unlimited, a slow node boots ever more
        # workers at once until none makes worker_startup_timeout (outage
        # 2026-12-24). Normal production traffic runs 1-4 at a time.
        worker_spawn_concurrency=max(0, int(env.get("WORKER_SPAWN_CONCURRENCY", "8"))),
        heavy_calls_per_account=max(0, int(env.get("HEAVY_CALLS_PER_ACCOUNT", "1"))),
        heavy_calls_total=max(0, int(env.get("HEAVY_CALLS_TOTAL", "2"))),
        access_token_ttl=int(env.get("ACCESS_TOKEN_TTL_DAYS", "90")) * 86400,
        refresh_token_ttl=max(0, int(env.get("REFRESH_TOKEN_TTL_DAYS", "365"))) * 86400,
        # Deliberately a hardcoded constant, not env-configurable (docs/adr/0001).
        # 30 DAYS, not hours: Claude/ChatGPT cache their DCR client per org and
        # re-use it for later (re-)authorizations — sweeping a cached client
        # strands the user on "unknown client_id" until they remove + re-add
        # the connector. The sweep only bounds scanner-registration growth.
        orphan_client_ttl=30 * 86400,
        # Hardcoded wall-clock cap on a blocking adapter sign-in (garminconnect does
        # synchronous network I/O, off the event loop). 75 s, not 30: a blocked
        # Garmin attempt runs 30-90 s, and an earlier timeout sent users
        # resubmitting while the first attempt kept going — overlapping sign-ins
        # were the main avoidable traffic (failing-logins map). Still short of
        # the ~2 min a rate-limited Garmin login can hang.
        login_timeout=75,
        # Diagnostic for ticket 12 (egress-IP blocking): attempt-independent
        # timeline of Garmin SSO reachability. Off unless explicitly enabled.
        sso_probe_interval=int(env.get("SSO_PROBE_INTERVAL", "0")),
        # Ticket 12: Garmin's SSO rate-limits our shared egress IP; sign-in
        # (and only sign-in) can leave through a dedicated IP instead.
        garmin_sso_proxy=env.get("GARMIN_SSO_PROXY", "").strip(),
        # MCP sessions live inside a worker process, so every eviction/respawn
        # turned the client's next call into 404 "Session not found" (~3,900/day
        # at MAX_WORKERS=60). Stateless workers accept any or no Mcp-Session-Id;
        # GARMIN_MCP_STATELESS_HTTP=false is the rollback switch.
        garmin_stateless_http=_flag(env, "GARMIN_MCP_STATELESS_HTTP", True),
        operator_name=env.get("OPERATOR_NAME", "the operator"),
        operator_email=env.get("OPERATOR_EMAIL", ""),
        operator_url=env.get("OPERATOR_URL", "").strip(),
        backup_s3_endpoint=env.get("BACKUP_S3_ENDPOINT", "").rstrip("/"),
        backup_s3_bucket=env.get("BACKUP_S3_BUCKET", ""),
        backup_s3_access_key=env.get("BACKUP_S3_ACCESS_KEY", ""),
        backup_s3_secret_key=env.get("BACKUP_S3_SECRET_KEY", ""),
        backup_s3_region=env.get("BACKUP_S3_REGION", "auto"),
        backup_s3_url_style=env.get("BACKUP_S3_URL_STYLE", "virtual-host"),
        backup_interval=int(env.get("BACKUP_INTERVAL_HOURS", "6")) * 3600,
        whoop_client_id=env.get("WHOOP_CLIENT_ID", ""),
        whoop_client_secret=env.get("WHOOP_CLIENT_SECRET", ""),
        whoop_api_base=env.get("WHOOP_API_BASE", "https://api.prod.whoop.com").rstrip("/"),
        whoop_member_cap=whoop_member_cap(env),
        car_skoda_api_base=env.get("CAR_SKODA_API_BASE",
                                   "https://public.api.connect.skoda-auto.cz").rstrip("/"),
        car_bmw_auth_base=env.get("CAR_BMW_AUTH_BASE",
                                  "https://customer.bmwgroup.com/gcdm/oauth").rstrip("/"),
        car_bmw_api_base=env.get("CAR_BMW_API_BASE",
                                 "https://api-cardata.bmwgroup.com").rstrip("/"),
        posthog_api_key=env.get("POSTHOG_API_KEY", ""),
        posthog_host=env.get("POSTHOG_HOST", "https://eu.i.posthog.com").rstrip("/"),
        # The browser goes through the managed reverse proxy (ad-blocker
        # resilience); the server talks to the ingestion host directly, so
        # backend telemetry never depends on the proxy being up.
        posthog_web_host=env.get("POSTHOG_WEB_HOST",
                                 env.get("POSTHOG_HOST", "https://eu.i.posthog.com")).rstrip("/"),
        posthog_ui_host=env.get("POSTHOG_UI_HOST", "https://eu.posthog.com").rstrip("/"),
        # Off by default (2026-10-19): the tee shipped every stdout line —
        # 43M+ lines / ~9 GB a month at 2,500 WAU — and PostHog billing hit
        # $120 with a $250 projection. The host journal keeps the logs regardless.
        posthog_logs=_flag(env, "POSTHOG_LOGS", False),
        mail_api_token=env.get("MAIL_API_TOKEN", "").strip(),
        mail_account_id=env.get("MAIL_ACCOUNT_ID", "").strip(),
        mail_api_base=env.get("MAIL_API_BASE",
                              "https://api.cloudflare.com/client/v4").rstrip("/"),
        mail_from=env.get("MAIL_FROM", "").strip(),
        mail_from_name=env.get("MAIL_FROM_NAME", "").strip(),
        mail_reply_to=env.get("MAIL_REPLY_TO", "").strip(),
        mail_daily_cap=mail_daily_cap(env),
    )
