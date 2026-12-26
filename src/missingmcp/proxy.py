from __future__ import annotations
import asyncio
import json
import time
import httpx
from starlette.responses import JSONResponse, Response, StreamingResponse
from . import store, security, telemetry
from .adapters.base import is_remote, is_local, SessionExpired
from .gate import ReleasingResponse
from .workers import WorkerStartError, WorkerCredentialsRejected, WorkerSpawnBusy
from .log import log, log_warn, log_error, log_exc

# Upstream forward timeout for both strategies (parity with the TS proxy's 30s).
FORWARD_TIMEOUT_S = 30.0

# How long a CPU-heavy call queues for a slot. With a worker boot (20 s) and the
# forward timeout after it, the client still gets its headers inside the ~100 s
# after which Cloudflare cuts a silent request.
HEAVY_CALL_WAIT_S = 45.0

# How much of a tools/call response is kept to read its error flag. A failed
# tool answers with a short message; a response past this size is a real
# result (activity lists, FIT data) and counts as success without parsing.
RPC_ERROR_SCAN_BYTES = 64 * 1024


def _sse_event_data(text: str) -> list[str]:
    """The data of each SSE event: its `data:` lines joined with newlines (one
    JSON message may span several lines — valid SSE), events split on blank
    lines. A single space after `data:` is part of the field syntax, not data."""
    events, current = [], []
    for line in text.splitlines():
        if not line:
            if current:
                events.append("\n".join(current))
                current = []
        elif line.startswith("data:"):
            value = line[5:]
            current.append(value[1:] if value.startswith(" ") else value)
    if current:
        events.append("\n".join(current))
    return events


def _rpc_failed(raw: bytes, content_type: str | None) -> bool:
    """True when a tools/call response reports failure *inside* an HTTP 200:
    a JSON-RPC `error`, or a result with `isError: true` (how MCP servers
    report a tool that ran and failed — the case HTTP status never shows).
    Reads a JSON body or the `data:` lines of an SSE stream. Only this one
    boolean leaves (telemetry egress rule); nothing of the content is kept.
    Never raises: unparseable means "not known to have failed"."""
    if not raw or len(raw) > RPC_ERROR_SCAN_BYTES:
        return False
    text = raw.decode("utf-8", errors="replace")
    if "text/event-stream" in (content_type or ""):
        messages = []
        for data in _sse_event_data(text):
            try:
                messages.append(json.loads(data))
            except ValueError:
                continue   # one bad event must not hide a failure in another
    else:
        try:
            body = json.loads(text)
        except ValueError:
            return False
        messages = body if isinstance(body, list) else [body]
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("error") is not None:
            return True
        result = m.get("result")
        if isinstance(result, dict) and result.get("isError") is True:
            return True
    return False


def _mcp_tool(body) -> "str | None":
    """Extract the tool/method name from an MCP JSON-RPC request body for usage
    metrics — a tools/call name (e.g. get_activities) or the method (initialize,
    tools/list, ...). Returns None for empty/unparseable/batch bodies. Never
    inspects request arguments or data."""
    if not body:
        return None
    try:
        d = json.loads(body)
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict):
        return None
    method = d.get("method")
    if not isinstance(method, str):
        return None
    if method == "tools/call":
        name = (d.get("params") or {}).get("name")
        return name if isinstance(name, str) else "tools/call"
    return method


def _mcp_event(body, adapter_name: str) -> "tuple[str, dict] | None":
    """Map the JSON-RPC request to PostHog's canonical $mcp_* event + the
    property keys the built-in MCP analytics expects (the @posthog/mcp wire
    contract, docs/mcp-analytics/events). Only metadata leaves: tool name and
    clientInfo — never params/arguments (egress rule, spec ticket 03).

    Only tools/call is sent (2026-10-19, PostHog cost): the operator needs DAU,
    WAU and per-tool counts, all of which $mcp_tool_call carries;
    $mcp_initialize / $mcp_tools_list were 39 % of the events and ~1 % of
    active accounts never made a tool call."""
    if not body:
        return None
    try:
        d = json.loads(body)
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict):
        return None
    method = d.get("method")
    server = {"$mcp_server_name": f"missingmcp-{adapter_name}", "adapter": adapter_name}
    if method == "tools/call":
        name = (d.get("params") or {}).get("name")
        if not isinstance(name, str):
            name = "tools/call"
        return "$mcp_tool_call", {"$mcp_tool_name": name, **server}
    return None


def _capture_mcp(event, key: str, status: int, ttfb_ms: int, total_ms: int,
                 nbytes: int, rpc_failed: bool = False) -> None:
    """Count one tool call into the hourly/daily usage rollup (telemetry.mcp_call)
    — no per-call PostHog event any more (2026-10-19, cost). A call is an error
    when the HTTP status is >= 400 or the response reports failure in-band
    (`rpc_failed`, see `_rpc_failed`)."""
    _name, props = event
    telemetry.mcp_call(props["adapter"], key, props["$mcp_tool_name"],
                       status >= 400 or rpc_failed)


async def authenticate(request, adapter_name, conn, rate) -> "str | Response":
    ip = request.client.host if request.client else "unknown"

    def unauth_limited() -> bool:
        # Per-IP budget for traffic WITHOUT a valid Bearer token. Kept off the
        # hot path of a legitimate client (a valid token is governed by its own
        # tok:<hash> bucket alone) but still caps unauthenticated / token-guessing
        # floods — every distinct guess would otherwise get a fresh tok bucket.
        return not rate.check(f"unauth:{ip}", limit=30, window=60)

    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        if unauth_limited():
            return JSONResponse({"error": "rate_limited"}, status_code=429)
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    token_hash = store.hash_token(header[7:])
    if not rate.check(f"tok:{token_hash}", limit=60, window=60):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    found = store.account_key_for_token_hash(conn, token_hash)
    if found is None or found[0] != adapter_name:   # unknown, or belongs to another connector
        if unauth_limited():
            return JSONResponse({"error": "rate_limited"}, status_code=429)
        return JSONResponse({"error": "invalid_token"}, status_code=401)
    return found[1]


def _reauth_required(config, adapter, conn, token_hash,
                     keep_refresh: bool = False) -> JSONResponse:
    """Stored upstream credentials are stale or gone — worker start failed (worker
    strategy), the local server raised SessionExpired, the remote upstream rejected
    the injected credentials, or the account blob is missing. Answer 401 with the
    RFC 9728 resource-metadata challenge so the MCP client re-runs authorization and
    the user self-heals with a fresh sign-in. A 502 here is a dead end: MCP clients
    don't recover from it and retry forever (oauth-client-lifecycle follow-up #2)."""
    # A refresh would only hand the client a new token for the same dead
    # upstream session (and some clients retry refresh → 401 in a loop): make
    # this grant non-refreshable so the client falls through to a full sign-in.
    # `keep_refresh`: the failure doesn't prove the session dead (a worker that
    # didn't start in time) — a refresh and retry may well succeed.
    if not keep_refresh:
        store.drop_refresh_token(conn, token_hash)
    resource_meta = (f"{config.public_url}/.well-known/"
                     f"oauth-protected-resource/{adapter.name}/mcp")
    challenge = (f'Bearer error="invalid_token", '
                 f'error_description="stored {adapter.display_name} session expired", '
                 f'resource_metadata="{resource_meta}"')
    # The one string an affected user reliably sees (clients surface it when the
    # tool call fails), so it carries the complete recovery instruction — what
    # "reconnect" concretely means and where to get help — not just the verb.
    # Only ~5% of users are at the keyboard when the 401 lands; the rest read
    # this hours later (garmin-token-lifecycle drop-off measurement).
    x = adapter.display_name
    return JSONResponse(
        {"error": "invalid_token",
         "message": f"Your {x} session expired. Please sign in to {x} again "
                    f"to reconnect — your MCP client will prompt you (in Claude: "
                    f"Settings → Connectors → {x}). "
                    f"Help: {config.public_url}/{adapter.name}"},
        status_code=401,
        headers={"WWW-Authenticate": challenge},
    )


def _busy() -> JSONResponse:
    """The node is out of worker boot slots: retryable, and not the account's fault."""
    return JSONResponse({"error": "server_busy"}, status_code=503,
                        headers={"Retry-After": "5"})


def _heavy_call_rejected(body) -> JSONResponse:
    """A tool error (not an HTTP error) for a call that found no slot in time, so
    the model reads why and slows down instead of the client retrying blindly."""
    return JSONResponse({"jsonrpc": "2.0", "id": json.loads(body).get("id"), "result": {
        "isError": True,
        "content": [{"type": "text", "text":
                     "The server is busy processing other activity files. Request "
                     "detailed activity (FIT) data for one activity at a time, wait "
                     "for each result, and try this one again in a minute."}]}})


def _unsupported_method_answer(request, forward, body) -> "bytes | None":
    """The worker's own answer to a method it doesn't know, or None to forward.

    Byte for byte what the MCP SDK sends (tests/test_stateless_worker.py compares
    them), so a client can't tell the difference. Anything the worker would treat
    in another way (a notification, a malformed envelope or headers) is forwarded."""
    methods = getattr(forward, "unsupported_methods", ())
    if not methods or not getattr(forward, "stateless", False):
        return None
    try:
        req = json.loads(body)
    except (ValueError, TypeError):
        return None
    if (not isinstance(req, dict) or not isinstance(req.get("method"), str)
            or req["method"] not in methods):
        return None
    rid = req.get("id")
    sid = request.headers.get("mcp-session-id")
    accept = [a.strip() for a in request.headers.get("accept", "").split(",")]
    if (req.get("jsonrpc") != "2.0" or type(rid) not in (int, str)
            or not isinstance(req.get("params", {}), dict)
            or (sid and not security.validate_session_id(sid))
            or not all(any(a.startswith(t) for a in accept)
                       for t in ("application/json", "text/event-stream"))):
        return None
    error = json.dumps({"jsonrpc": "2.0", "id": rid, "error": {
        "code": -32602, "message": "Invalid request parameters", "data": ""}},
        separators=(",", ":"))
    return f"event: message\r\ndata: {error}\r\n\r\n".encode()


class _BootCalledOff(Exception):
    """The request must not go on after its wait for a boot slot; carries the answer."""

    def __init__(self, response):
        super().__init__("boot called off")
        self.response = response


async def _client_gone(request) -> bool:
    """Whether the client hung up. Only valid once the body has been read: the
    next ASGI message can then only be the disconnect. Not
    `request.is_disconnected()`: that one cancels itself at the first
    checkpoint, which behind BaseHTTPMiddleware is always before the answer."""
    try:
        async with asyncio.timeout(0.05):
            return (await request.receive())["type"] == "http.disconnect"
    except TimeoutError:
        return False


async def handle_mcp(request, method, adapter, conn, manager, config, secret, rate,
                     usage=None, gate=None) -> Response:
    t0 = time.monotonic()
    log("mcp-request", adapter=adapter.name, method=method,
        has_session=bool(request.headers.get("mcp-session-id")))
    auth = await authenticate(request, adapter.name, conn, rate)
    if isinstance(auth, Response):
        log("mcp-auth-rejected", method=method, status=auth.status_code)
        return auth
    key = auth

    if method != "POST" and (is_local(adapter.forward)
                             or getattr(adapter.forward, "stateless", False)):
        # Stateless server (in-process, or a session-less worker): no SSE
        # listen stream, no sessions. Answered here so a GET never holds a
        # worker in flight (or spawns one) for a stream that can't carry data.
        # Logged like every forwarded response, so the log stream shows these
        # 405s replacing the old GET 409s / 15-min streams.
        ms = int((time.monotonic() - t0) * 1000)
        log("mcp-response", adapter=adapter.name, account=key, tool=None,
            status=405, ttfb_ms=ms, total_ms=ms, bytes=0)
        return JSONResponse({"error": "method_not_allowed"}, status_code=405,
                            headers={"Allow": "POST"})

    body = await security.read_body_limited(request)
    if body is None:
        return JSONResponse({"error": "request_too_large"}, status_code=413)

    tool = _mcp_tool(body)
    if gate is None or tool not in getattr(adapter.forward, "heavy_tools", ()):
        return await _dispatch(request, method, adapter, conn, manager, config, secret,
                               usage, key, body, tool, t0)

    # Queue here, before the Bearer re-check and the credential load below, so
    # both are fresh when the call finally runs.
    gate_key, queued = f"{adapter.name}:{key}", time.monotonic()
    acquired = await gate.acquire(gate_key)
    waited_ms = int((time.monotonic() - queued) * 1000)
    if not acquired:
        log_warn("heavy-call-rejected", adapter=adapter.name, account=key, tool=tool,
                 waited_ms=waited_ms)
        telemetry.mcp_call(adapter.name, key, tool, True)
        return _heavy_call_rejected(body)
    try:
        if waited_ms >= 1000:
            log("heavy-call-queued", adapter=adapter.name, account=key, tool=tool,
                waited_ms=waited_ms)
            if await _client_gone(request):   # don't burn CPU for nobody
                gate.release(gate_key)
                return Response(status_code=499)
        response = await _dispatch(request, method, adapter, conn, manager, config, secret,
                                   usage, key, body, tool, t0)
    except BaseException:
        gate.release(gate_key)
        raise
    return ReleasingResponse(response, lambda: gate.release(gate_key))


async def _dispatch(request, method, adapter, conn, manager, config, secret, usage,
                    key, body, tool, t0) -> Response:
    """Forward one authenticated request through the adapter's strategy."""
    # Re-check the Bearer AFTER the body await and load the credentials with no
    # await in between: a reconnect may have revoked this token and replaced the
    # account's blob while the body was arriving (car: a squatter's token must
    # never read the real owner's new key — PR #65 review).
    token_hash = store.hash_token(request.headers.get("authorization", "")[7:])
    if not store.token_still_valid(conn, token_hash, adapter.name, key):
        log("mcp-auth-rejected", method=method, status=401)
        return JSONResponse({"error": "invalid_token"}, status_code=401)
    tokens = store.get_account_tokens(conn, adapter.name, key, secret)
    if tokens is None:
        # valid Bearer, but the account blob is gone → re-authorize to self-heal
        return _reauth_required(config, adapter, conn, token_hash)

    if tool:
        try:
            if usage is not None:   # buffered; the lifespan loop flushes it
                usage.add(adapter.name, key, tool)
            else:
                store.record_usage(conn, adapter.name, key, tool)
        except Exception:  # noqa: BLE001 - usage metrics must never break a request
            pass
    ph_event = _mcp_event(body, adapter.name)

    if is_local(adapter.forward):
        try:
            status, headers, payload = await adapter.forward.handle(conn, key, tokens, body)
        except SessionExpired:
            log_error("local-forward-auth-stale", adapter=adapter.name, account=key)
            return _reauth_required(config, adapter, conn, token_hash)
        except Exception as e:  # noqa: BLE001 - a local forward must never leak a raw 500
            log_exc("local-forward-error", e, adapter=adapter.name, account=key, tool=tool)
            return JSONResponse({"error": "bad_gateway"}, status_code=502)
        ms = int((time.monotonic() - t0) * 1000)
        log("mcp-response", adapter=adapter.name, account=key, tool=tool,
            status=status, ttfb_ms=ms, total_ms=ms, bytes=len(payload))
        if ph_event:
            ctype = next((v for k, v in headers.items() if k.lower() == "content-type"), None)
            _capture_mcp(ph_event, key, status, ms, ms, len(payload),
                         _rpc_failed(payload, ctype))
        return Response(payload, status_code=status, headers=headers)

    answer = _unsupported_method_answer(request, adapter.forward, body)
    if answer is not None:
        ms = int((time.monotonic() - t0) * 1000)
        log("mcp-response", adapter=adapter.name, account=key, tool=tool,
            status=200, ttfb_ms=ms, total_ms=ms, bytes=len(answer))
        return Response(answer, headers={"Content-Type": "text/event-stream"})

    # --- strategy dispatch: where the upstream is and what extra headers it needs
    remote = is_remote(adapter.forward)
    if remote:
        url = adapter.forward.upstream_url
        extra_headers = adapter.forward.headers(tokens)
    else:
        ensure_t0 = time.monotonic()

        async def admit() -> str:
            # Runs after the wait for a boot slot. Same rule as above: no await
            # between the Bearer re-check and the credential load.
            if time.monotonic() - ensure_t0 >= 1 and await _client_gone(request):
                raise _BootCalledOff(Response(status_code=499))
            if not store.token_still_valid(conn, token_hash, adapter.name, key):
                log("mcp-auth-rejected", method=method, status=401)
                raise _BootCalledOff(JSONResponse({"error": "invalid_token"}, status_code=401))
            fresh = store.get_account_tokens(conn, adapter.name, key, secret)
            if fresh is None:
                raise _BootCalledOff(_reauth_required(config, adapter, conn, token_hash))
            return fresh

        try:
            port = await manager.ensure_worker(key, tokens, admit=admit)
            # Only a slow ensure is news (a spawn + sign-in); the fast reuse
            # path was two lines per request (2026-10-19 log-noise cut).
            ensure_ms = int((time.monotonic() - t0) * 1000)
            if ensure_ms >= 1000:
                log("worker-ensure-ok", port=port, account=key, ms=ensure_ms)
        except WorkerCredentialsRejected as e:
            # The stored tokens went stale — same self-heal path as the local and
            # remote strategies (`*-forward-auth-stale`), so it's logged like them:
            # no traceback, and not an error the operator has to chase.
            log("worker-forward-auth-stale", adapter=adapter.name, account=key,
                error=str(e))
            return _reauth_required(config, adapter, conn, token_hash)
        except _BootCalledOff as e:
            return e.response
        except WorkerSpawnBusy:
            return _busy()
        except WorkerStartError as e:
            log_exc("worker-start-failed", e, error=str(e), account=key)
            return _reauth_required(config, adapter, conn, token_hash, keep_refresh=True)
        url = f"http://127.0.0.1:{port}/mcp"
        extra_headers = {}

    upstream_headers = {}
    accept = request.headers.get("accept")
    if accept:
        upstream_headers["Accept"] = accept
    sid = request.headers.get("mcp-session-id")
    if sid:
        if not security.validate_session_id(sid):
            return JSONResponse({"error": "invalid_session_id"}, status_code=400)
        upstream_headers["Mcp-Session-Id"] = sid
    if method != "DELETE":
        upstream_headers["Content-Type"] = "application/json"
    upstream_headers.update(extra_headers)

    client = httpx.AsyncClient(timeout=httpx.Timeout(FORWARD_TIMEOUT_S))
    finish = (lambda: None) if remote else (lambda: manager.request_finished(key))
    retried = False
    while True:
        if not remote:
            # Mark the worker busy so reap_idle / _enforce_cap won't kill it
            # mid-stream. Paired with finish() on every exit path below.
            manager.request_started(key)
        try:
            req = client.build_request(method, url, headers=upstream_headers,
                                       content=body if method != "GET" else None)
            upstream = await client.send(req, stream=True)
            break
        except httpx.ConnectError as e:
            finish()
            # A worker validated moments ago can be gone by the time the
            # forward connects (ticket 12: the startup health check can hit a
            # dying predecessor on a recycled port). Re-running ensure_worker
            # once replaces the bogus handle; a second refusal is a real
            # fault. Remote upstreams have no handle to repair.
            if remote or retried:
                await client.aclose()
                log_error("mcp-forward-error", error=type(e).__name__,
                          adapter=adapter.name, account=key, tool=tool,
                          ms=int((time.monotonic() - t0) * 1000))
                return JSONResponse({"error": "bad_gateway"}, status_code=502)
            retried = True
            log_warn("mcp-forward-retry", adapter=adapter.name, account=key,
                     tool=tool, error=type(e).__name__)
            try:
                port = await manager.ensure_worker(key, tokens, admit=admit)
            except WorkerCredentialsRejected as e2:
                await client.aclose()
                log("worker-forward-auth-stale", adapter=adapter.name,
                    account=key, error=str(e2))
                return _reauth_required(config, adapter, conn, token_hash)
            except _BootCalledOff as e2:
                await client.aclose()
                return e2.response
            except WorkerSpawnBusy:
                await client.aclose()
                return _busy()
            except WorkerStartError as e2:
                await client.aclose()
                log_exc("worker-start-failed", e2, error=str(e2), account=key)
                return _reauth_required(config, adapter, conn, token_hash, keep_refresh=True)
            url = f"http://127.0.0.1:{port}/mcp"
        except httpx.TimeoutException:
            await client.aclose()
            finish()
            log_error("mcp-timeout", adapter=adapter.name, account=key, tool=tool,
                      ms=int((time.monotonic() - t0) * 1000))
            return JSONResponse({"error": "gateway_timeout"}, status_code=504)
        except httpx.HTTPError as e:
            await client.aclose()
            finish()
            log_error("mcp-forward-error", error=type(e).__name__,
                      adapter=adapter.name, account=key, tool=tool,
                      ms=int((time.monotonic() - t0) * 1000))
            return JSONResponse({"error": "bad_gateway"}, status_code=502)
    ttfb_ms = int((time.monotonic() - t0) * 1000)   # request in → upstream headers out

    if remote and upstream.status_code in (401, 403):
        # The shared upstream rejected the injected credentials — don't stream
        # the raw 401/403 through; surface it like a worker start failure.
        log_error("remote-forward-auth-stale", adapter=adapter.name,
                  status=upstream.status_code, account=key)
        await upstream.aclose()
        await client.aclose()
        return _reauth_required(config, adapter, conn, token_hash)

    resp_headers = {}
    ct = upstream.headers.get("content-type")
    if ct:
        resp_headers["Content-Type"] = ct
    up_sid = upstream.headers.get("mcp-session-id")
    if up_sid:
        resp_headers["Mcp-Session-Id"] = up_sid

    async def stream():
        sent = 0
        scan = bytearray()   # tools/call only, up to RPC_ERROR_SCAN_BYTES + 1
        try:
            async for chunk in upstream.aiter_raw():
                sent += len(chunk)
                if ph_event and len(scan) <= RPC_ERROR_SCAN_BYTES:
                    scan += chunk[:RPC_ERROR_SCAN_BYTES + 1 - len(scan)]
                yield chunk
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ReadTimeout) as e:
            # Routine stream teardown: the upstream aborts an in-flight
            # chunked/SSE body — for MCP that's a session ending under an open
            # listen stream, ~hundreds/day in production with no user impact
            # (the client just re-opens; reliability ticket 09). End the
            # response instead of letting the exception hit the ASGI stack as
            # an ERROR traceback. Warn, not info: a surge on POST tool calls
            # WOULD be user-facing, and triage must still see it.
            log_warn("mcp-stream-interrupted", adapter=adapter.name, account=key,
                     tool=tool, error=type(e).__name__, bytes=sent)
        finally:
            await upstream.aclose()
            await client.aclose()
            finish()
            # The per-request latency record: ttfb_ms = gateway overhead +
            # upstream time to headers, total_ms includes streaming the body.
            total_ms = int((time.monotonic() - t0) * 1000)
            log("mcp-response", adapter=adapter.name, account=key, tool=tool,
                status=upstream.status_code, ttfb_ms=ttfb_ms,
                total_ms=total_ms, bytes=sent)
            if ph_event:
                _capture_mcp(ph_event, key, upstream.status_code,
                             ttfb_ms, total_ms, sent,
                             _rpc_failed(bytes(scan), ct))

    return StreamingResponse(stream(), status_code=upstream.status_code, headers=resp_headers)
