"""CPU-heavy tool calls queue per account and across the node (outage 2026-12-24)."""
import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import StreamingResponse
from starlette.routing import Route
from missingmcp import proxy, security, store, workers
from missingmcp.adapters.garmin import GarminAdapter
from missingmcp.config import load_config
from missingmcp.gate import HeavyCallGate, ReleasingResponse


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def test_one_call_per_account_and_two_in_total():
    gate = HeavyCallGate(1, 2, 5)
    assert await gate.acquire("a")
    second_a = asyncio.create_task(gate.acquire("a"))
    await _settle()
    assert not second_a.done()                    # the account's own limit
    assert await gate.acquire("b")                # another account still fits
    c = asyncio.create_task(gate.acquire("c"))
    await _settle()
    assert not c.done()                           # the shared limit
    gate.release("b")
    assert await c
    gate.release("a")
    assert await second_a
    gate.release("a")
    gate.release("c")
    assert gate._keys == {}                       # nothing kept per account


async def test_burst_from_one_account_does_not_starve_others():
    gate = HeavyCallGate(1, 1, 5)
    assert await gate.acquire("a")
    burst = [asyncio.create_task(gate.acquire("a")) for _ in range(10)]
    await _settle()
    other = asyncio.create_task(gate.acquire("b"))
    await _settle()
    gate.release("a")
    await _settle()
    assert sum(t.done() for t in burst) + other.done() == 1
    if not other.done():                          # at most one of the burst goes first
        gate.release("a")
        await _settle()
    assert other.done()
    for t in burst:
        t.cancel()
    await asyncio.gather(*burst, return_exceptions=True)


@pytest.mark.parametrize("give_up", ["timeout", "cancel"])
async def test_giving_up_leaks_no_slot(give_up):
    gate = HeavyCallGate(1, 1, 0.05 if give_up == "timeout" else 5)
    assert await gate.acquire("a")
    waiting = [asyncio.create_task(gate.acquire(k)) for k in ("a", "b")]   # own + shared queue
    await _settle()
    if give_up == "timeout":
        assert await asyncio.gather(*waiting) == [False, False]
    else:
        for t in waiting:
            t.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
    gate.release("a")
    assert gate._keys == {}
    for key in ("a", "b"):
        assert await gate.acquire(key)
        gate.release(key)


async def test_zero_means_no_limit():
    gate = HeavyCallGate(0, 0, 0.05)
    assert all([await gate.acquire("a") for _ in range(20)])


async def test_slot_is_released_when_the_client_is_gone_before_the_first_chunk():
    released = []

    async def body():
        yield b"x"

    async def send(_):
        raise OSError("client gone")

    async def receive():
        await asyncio.sleep(60)

    resp = ReleasingResponse(StreamingResponse(body()), lambda: released.append(1))
    with pytest.raises(BaseException):
        await resp({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    assert released == [1]


# --- through the proxy ---------------------------------------------------------

class SlowWorker:
    """Counts how many tool calls it is serving at once."""

    def __init__(self):
        self.now, self.peak, self.calls = 0, 0, 0
        lock, me = threading.Lock(), self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                with lock:
                    me.now += 1
                    me.calls += 1
                    me.peak = max(me.peak, me.now)
                time.sleep(0.1)
                with lock:
                    me.now -= 1
                out = b'{"jsonrpc":"2.0","id":1,"result":{"content":[]}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


class StubManager:
    def __init__(self, port, error=None):
        self.port, self.error = port, error

    async def ensure_worker(self, key, blob, admit=None):
        if self.error:
            raise self.error
        return self.port

    def request_started(self, key): pass
    def request_finished(self, key): pass


@pytest.fixture
def slow_worker():
    w = SlowWorker()
    yield w
    w.httpd.shutdown()
    w.httpd.server_close()


def _client(tmp_path, manager, gate, accounts=("a", "b", "c")):
    cfg = load_config({"GATEWAY_SECRET": "s" * 40, "PUBLIC_URL": "https://x",
                       "DATA_DIR": str(tmp_path)})
    conn = store.init_db(":memory:")
    for a in accounts:
        store.upsert_account(conn, "garmin", a, '{"t":1}', cfg.gateway_secret)
        store.create_access_token(conn, store.hash_token(f"tok-{a}"), "garmin", a, "c1")
    adapter, rate = GarminAdapter(cfg), security.RateLimiter()

    async def mcp(request):
        return await proxy.handle_mcp(request, "POST", adapter, conn, manager, cfg,
                                      cfg.gateway_secret, rate, gate=gate)
    app = Starlette(routes=[Route("/mcp", mcp, methods=["POST"])])
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def _call(client, account, tool="get_activity_fit_data"):
    return client.post("/mcp", headers={"Authorization": f"Bearer tok-{account}"},
                       json={"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                             "params": {"name": tool, "arguments": {}}})


async def test_fit_calls_are_queued_not_dropped(tmp_path, slow_worker):
    gate = HeavyCallGate(1, 2, 10)
    async with _client(tmp_path, StubManager(slow_worker.port), gate) as c:
        rs = await asyncio.gather(*[_call(c, "a") for _ in range(4)])
        assert [r.status_code for r in rs] == [200] * 4
        assert (slow_worker.calls, slow_worker.peak) == (4, 1)

        rs = await asyncio.gather(*[_call(c, a) for a in "abc" for _ in range(2)])
        assert [r.status_code for r in rs] == [200] * 6
        assert (slow_worker.calls, slow_worker.peak) == (10, 2)
    assert gate._keys == {}


async def test_other_tools_bypass_the_queue(tmp_path, slow_worker):
    gate = HeavyCallGate(1, 1, 10)
    assert await gate.acquire("garmin:a")         # every slot taken
    async with _client(tmp_path, StubManager(slow_worker.port), gate) as c:
        rs = await asyncio.gather(*[_call(c, "a", "get_activities") for _ in range(3)])
    assert [r.status_code for r in rs] == [200] * 3
    assert slow_worker.peak > 1


async def test_no_slot_in_time_is_a_readable_tool_error(tmp_path, slow_worker, capsys):
    gate = HeavyCallGate(1, 1, 0.05)
    assert await gate.acquire("garmin:b")
    async with _client(tmp_path, StubManager(slow_worker.port), gate) as c:
        r = await _call(c, "a")
    assert r.status_code == 200
    d = r.json()
    assert d["id"] == 7 and d["result"]["isError"] is True
    assert "one activity at a time" in d["result"]["content"][0]["text"]
    assert slow_worker.calls == 0
    events = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.strip()]
    assert any(e["event"] == "heavy-call-rejected" and e["tool"] == "get_activity_fit_data"
               for e in events)


async def test_failures_give_the_slot_back(tmp_path, slow_worker):
    gate = HeavyCallGate(1, 1, 0.5)
    mgr = StubManager(slow_worker.port, error=workers.WorkerStartError("x"))
    async with _client(tmp_path, mgr, gate) as c:
        assert (await _call(c, "a")).status_code == 401
        mgr.error = RuntimeError("unexpected")
        with pytest.raises(RuntimeError):
            await _call(c, "a")
        mgr.error = None
        assert (await _call(c, "a")).status_code == 200


async def test_busy_node_answers_503_not_a_sign_in_prompt(tmp_path, slow_worker):
    mgr = StubManager(slow_worker.port, error=workers.WorkerSpawnBusy("full"))
    async with _client(tmp_path, mgr, None) as c:
        r = await _call(c, "a", "get_activities")
    assert r.status_code == 503
    assert r.headers["retry-after"] == "5"
    assert "www-authenticate" not in r.headers


async def test_queued_call_is_skipped_when_the_client_hung_up(tmp_path, slow_worker):
    # A real server and the app's own middleware type: behind it Starlette's
    # request.is_disconnected() never reports the hang-up.
    import uvicorn
    from starlette.middleware.base import BaseHTTPMiddleware

    gate = HeavyCallGate(1, 1, 10)
    assert await gate.acquire("garmin:b")         # keeps the call below queued
    app = _client(tmp_path, StubManager(slow_worker.port), gate)._transport.app

    async def passthrough(request, call_next):
        return await call_next(request)
    app.add_middleware(BaseHTTPMiddleware, dispatch=passthrough)
    # log_config=None: uvicorn's default would reconfigure logging for the whole
    # test process (test_log.py then misses the uvicorn records).
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_config=None))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_call(c, "a"), 1.1)   # hangs up while queued
    try:
        gate.release("garmin:b")
        await asyncio.sleep(0.4)
        assert slow_worker.calls == 0
        assert gate._keys == {}                   # and its slot came back
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            assert (await _call(c, "a")).status_code == 200
    finally:
        server.should_exit = True
        await task


class QueueingManager(StubManager):
    """Runs `during_wait` where the real manager queues for a boot slot."""

    def __init__(self, port, during_wait):
        super().__init__(port)
        self.during_wait, self.booted_with = during_wait, []

    async def ensure_worker(self, key, blob, admit=None):
        await self.during_wait()
        self.booted_with.append(await admit())
        return self.port


@pytest.mark.parametrize("change, status, booted", [
    ("reconnect", 200, ['{"t":"new"}']),          # boots with the NEW credentials
    ("revoke", 401, []),
    ("hang-up", 499, []),
])
async def test_state_is_rechecked_after_waiting_for_a_boot_slot(
        tmp_path, slow_worker, monkeypatch, change, status, booted):
    db, real_init = {}, store.init_db
    monkeypatch.setattr(store, "init_db", lambda p: db.setdefault("conn", real_init(p)))

    async def during_wait():
        if change == "reconnect":
            store.upsert_account(db["conn"], "garmin", "a", '{"t":"new"}', "s" * 40)
        elif change == "revoke":
            db["conn"].execute("DELETE FROM access_tokens")
        else:
            async def gone(_): return True
            monkeypatch.setattr(proxy, "_client_gone", gone)
            await asyncio.sleep(1.05)

    mgr = QueueingManager(slow_worker.port, during_wait)
    async with _client(tmp_path, mgr, None) as c:
        r = await _call(c, "a", "get_activities")
    assert (r.status_code, mgr.booted_with) == (status, booted)


def test_limits_defaults_and_overrides():
    base = {"GATEWAY_SECRET": "s" * 40}
    c = load_config(base)
    assert (c.heavy_calls_per_account, c.heavy_calls_total, c.worker_spawn_concurrency) == (1, 2, 8)
    c = load_config({**base, "HEAVY_CALLS_PER_ACCOUNT": "3", "HEAVY_CALLS_TOTAL": "0",
                     "WORKER_SPAWN_CONCURRENCY": "4"})
    assert (c.heavy_calls_per_account, c.heavy_calls_total, c.worker_spawn_concurrency) == (3, 0, 4)
