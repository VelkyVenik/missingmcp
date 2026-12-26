import asyncio
import json
import os
import stat
import subprocess
import sys
import time
import pytest
from missingmcp import workers
from missingmcp.adapters.garmin import GarminWorkerForward
from missingmcp.config import load_config


def _config(tmp_path, **over):
    env = {"GATEWAY_SECRET": "s" * 40, "DATA_DIR": str(tmp_path), "PUBLIC_URL": "https://x"}
    env.update({k.upper(): str(v) for k, v in over.items()})
    return load_config(env)


async def test_ensure_spawns_and_reuses(tmp_path, fake_worker):
    spawned = []

    class FakeProc:
        def __init__(self): self._alive = True
        def poll(self): return None if self._alive else 0
        def terminate(self): self._alive = False

    def spawn(key, port, token_dir):
        spawned.append((key, port, token_dir))
        return FakeProc()

    cfg = _config(tmp_path, worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=spawn)
    port1 = await mgr.ensure_worker("me@x.cz", '{"t":1}')
    assert port1 == fake_worker.port
    port2 = await mgr.ensure_worker("me@x.cz", '{"t":1}')
    assert port2 == fake_worker.port
    assert len(spawned) == 1                      # reused, not respawned
    # tokens were materialized
    assert (tmp_path / "users").exists()
    mgr.shutdown()


async def test_ensure_raises_when_never_healthy(tmp_path):
    class DeadProc:
        def poll(self): return 1                  # already exited
        def terminate(self): pass

    cfg = _config(tmp_path, worker_startup_timeout=1, worker_port_start=59999, worker_port_end=59999)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: DeadProc())
    with pytest.raises(workers.WorkerStartError):
        await mgr.ensure_worker("me@x.cz", "{}")


async def test_self_exit_during_startup_is_credentials_rejected(tmp_path):
    # A worker that quits by itself has judged the account unserviceable — for
    # garmin_mcp, stale tokens ("OAuth tokens not found ... Exiting.", rc 0). That's
    # the user's re-sign-in, not an operator's incident, so it must be its own
    # exception type and must not wait out the whole startup timeout.
    class SelfExitedProc:
        def poll(self): return 0                  # clean exit, exactly what garmin_mcp does
        def terminate(self): pass

    cfg = _config(tmp_path, worker_startup_timeout=30, worker_port_start=59995, worker_port_end=59995)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: SelfExitedProc())
    t0 = time.monotonic()
    with pytest.raises(workers.WorkerCredentialsRejected):
        await mgr.ensure_worker("me@x.cz", "{}")
    assert time.monotonic() - t0 < 5              # gave up on exit, didn't sit out the 30s


@pytest.mark.parametrize("rc", [1, 137, -11])
async def test_crashed_worker_is_not_filed_as_stale_credentials(tmp_path, rc):
    # A worker that dies non-zero has crashed — rc 1 on a traceback, 137 on an OOM
    # kill, negative on a signal. Filing those as stale credentials would silence
    # the ops alert on a real outage (e.g. a bad GARMIN_MCP_REF bump crashing every
    # worker), which is the opposite of what the event split is for.
    class CrashedProc:
        def poll(self): return rc
        def terminate(self): pass

    cfg = _config(tmp_path, worker_startup_timeout=30, worker_port_start=59993, worker_port_end=59993)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: CrashedProc())
    with pytest.raises(workers.WorkerStartError) as exc:
        await mgr.ensure_worker("me@x.cz", "{}")
    assert not isinstance(exc.value, workers.WorkerCredentialsRejected)
    assert str(rc) in str(exc.value)              # the code is in the message, for triage


async def test_hanging_worker_is_a_plain_start_error(tmp_path):
    # Alive but silent on /healthz is the other failure: something is genuinely
    # wrong with the worker, and it must NOT be filed as stale credentials.
    class AliveProc:
        def poll(self): return None               # still running, never answers
        def terminate(self): pass

    cfg = _config(tmp_path, worker_startup_timeout=1, worker_port_start=59994, worker_port_end=59994)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: AliveProc())
    with pytest.raises(workers.WorkerStartError) as exc:
        await mgr.ensure_worker("me@x.cz", "{}")
    assert not isinstance(exc.value, workers.WorkerCredentialsRejected)


class _ReadyProc:
    """Healthy-process stand-in carrying a readiness_path, as _default_spawn's
    procs do for garmin_mcp ≥ 8e809d8: the worker answers /healthz regardless
    of whether the Garmin sign-in succeeded, so /readyz is the startup signal
    that the tokens still work. Outcome comes from fake_worker's readyz knob,
    not from this object."""
    def __init__(self, readiness_path="/readyz"):
        self.alive = True
        self.readiness_path = readiness_path
    def poll(self): return None if self.alive else 0
    def terminate(self): self.alive = False


async def test_readyz_failed_is_credentials_rejected(tmp_path, fake_worker):
    # A healthy worker whose /readyz reports failed has rejected the account's
    # stored tokens — same self-heal path as the old clean startup exit: re-auth,
    # not an operator.
    fake_worker.readyz_status = "failed"
    procs = []
    def spawn(key, port, token_dir):
        procs.append(_ReadyProc())
        return procs[-1]

    cfg = _config(tmp_path, worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=spawn)
    with pytest.raises(workers.WorkerCredentialsRejected):
        await mgr.ensure_worker("me@x.cz", "{}")
    assert procs[0].alive is False                # the useless worker was stopped
    assert mgr.active_count() == 0                # and never registered


async def test_readyz_ready_admits_worker(tmp_path, fake_worker):
    fake_worker.readyz_status = "ready"
    cfg = _config(tmp_path, worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg),
                                spawn=lambda *a: _ReadyProc())
    port = await mgr.ensure_worker("me@x.cz", "{}")
    assert port == fake_worker.port
    mgr.shutdown()


async def test_readyz_silence_is_a_plain_start_error(tmp_path, fake_worker):
    # Healthy but /readyz never resolves (stuck pending, or endpoint missing):
    # genuinely wrong, must NOT be filed as stale credentials — mirrors
    # test_hanging_worker one boot stage later.
    fake_worker.readyz_status = "pending"
    cfg = _config(tmp_path, worker_startup_timeout=1,
                  worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    proc = _ReadyProc()
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg),
                                spawn=lambda *a: proc)
    t0 = time.monotonic()
    with pytest.raises(workers.WorkerStartError) as exc:
        await mgr.ensure_worker("me@x.cz", "{}")
    assert not isinstance(exc.value, workers.WorkerCredentialsRejected)
    assert time.monotonic() - t0 < 5              # bounded by the startup budget
    assert proc.alive is False                     # timed-out process was cleaned up
    assert mgr.active_count() == 0


async def test_readyz_unreachable_times_out_as_start_error(tmp_path, fake_worker):
    # /readyz 404 (or any unusable response) is treated like pending until the
    # shared startup budget expires — no stderr fallback, no false re-auth.
    fake_worker.readyz_status = None
    cfg = _config(tmp_path, worker_startup_timeout=1,
                  worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    proc = _ReadyProc()
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg),
                                spawn=lambda *a: proc)
    with pytest.raises(workers.WorkerStartError) as exc:
        await mgr.ensure_worker("me@x.cz", "{}")
    assert not isinstance(exc.value, workers.WorkerCredentialsRejected)
    assert proc.alive is False
    assert mgr.active_count() == 0


async def test_readyz_outcome_arriving_late_is_honored(tmp_path, fake_worker):
    # Status flips from pending → ready only after /healthz already answered —
    # the poll must keep asking instead of reading once.
    fake_worker.readyz_status = "pending"
    proc = _ReadyProc()
    cfg = _config(tmp_path, worker_startup_timeout=10,
                  worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: proc)

    async def flip():
        await asyncio.sleep(0.5)
        fake_worker.readyz_status = "ready"
    flip_task = asyncio.ensure_future(flip())
    port = await mgr.ensure_worker("me@x.cz", "{}")
    assert port == fake_worker.port
    await flip_task
    mgr.shutdown()


async def test_health_and_login_share_one_startup_deadline(tmp_path):
    # Health must not consume one full timeout and then give sign-in another one:
    # both stages are one boot and stay inside the existing startup SLA.
    clock = [100.0]
    proc = _ReadyProc()
    cfg = _config(tmp_path, worker_startup_timeout=7,
                  worker_port_start=59992, worker_port_end=59992)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg),
                                spawn=lambda *a: proc, clock=lambda: clock[0])
    deadlines = []

    async def wait_healthy(port, spawned, deadline):
        deadlines.append(deadline)
        clock[0] = 105.0                         # health used most of the budget
        return "healthy"

    async def wait_login(port, spawned, deadline, path="/readyz"):
        deadlines.append(deadline)
        return "ok"

    mgr._wait_healthy = wait_healthy
    mgr._wait_login = wait_login
    assert await mgr.ensure_worker("me@x.cz", "{}") == 59992
    assert deadlines == [107.0, 107.0]            # no fresh deadline after health
    mgr.shutdown()


@pytest.mark.parametrize(
    ("rc", "expected"),
    [(0, workers.WorkerCredentialsRejected),
     (1, workers.WorkerStartError),
     (-9, workers.WorkerStartError)],
)
async def test_exit_during_login_wait_keeps_startup_exit_semantics(
        tmp_path, rc, expected):
    # A process can disappear after /healthz succeeds but before its sign-in
    # verdict arrives. Preserve the established clean-exit/stale-token split;
    # crashes and signals must remain operator-visible failures.
    class ExitedReadyProc:
        def __init__(self):
            self.readiness_path = "/readyz"

        def poll(self):
            return rc

        def terminate(self):
            raise AssertionError("an exited process must not be terminated again")

    cfg = _config(tmp_path, worker_port_start=59991, worker_port_end=59991)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg),
                                spawn=lambda *a: ExitedReadyProc())

    async def healthy(*args):
        return "healthy"

    async def exited(*args, **kwargs):
        return "exited"

    mgr._wait_healthy = healthy
    mgr._wait_login = exited
    with pytest.raises(expected) as exc:
        await mgr.ensure_worker("me@x.cz", "{}")
    if rc != 0:
        assert not isinstance(exc.value, workers.WorkerCredentialsRejected)
    assert mgr.active_count() == 0


async def test_readyz_verdict_wins_over_a_simultaneous_process_exit(
        tmp_path, fake_worker):
    # /readyz may report failed just before the worker exits. The verdict is
    # stronger evidence than poll(), so it must not be lost to the race between
    # those two observations.
    fake_worker.readyz_status = "failed"

    class ExitedProc:
        def poll(self):
            return 1

    cfg = _config(tmp_path)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg))
    assert await mgr._wait_login(
        fake_worker.port, ExitedProc(), mgr._clock() + 1) == "failed"


async def test_readyz_probe_caps_timeout_to_remaining_startup_budget(tmp_path):
    # A fixed 2s HTTP timeout on /readyz would let a late ready admit the
    # worker (or stall worker-login-timeout) after the shared deadline when
    # /healthz already consumed most of worker_startup_timeout. Cap each probe
    # to the remaining budget and recheck the deadline before accepting.
    clock = [100.0]
    probes: list[float] = []
    cfg = _config(tmp_path)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg),
                                clock=lambda: clock[0])

    async def slow_readyz(port, path, timeout=2.0):
        probes.append(timeout)
        clock[0] += timeout                       # consume the whole probe budget
        return "ready"                            # would admit without the recheck

    class Alive:
        def poll(self):
            return None

    mgr._readyz = slow_readyz
    deadline = 100.5                              # only 0.5s left of the shared SLA
    assert await mgr._wait_login(9000, Alive(), deadline) == "timeout"
    assert probes == [0.5]                        # capped to remaining, not 2.0
    assert clock[0] == 100.5                      # did not run past the deadline

    # Plenty of budget left: full 2s probe timeout, ready admitted.
    clock[0] = 200.0
    probes.clear()

    async def quick_readyz(port, path, timeout=2.0):
        probes.append(timeout)
        clock[0] += 0.1
        return "ready"

    mgr._readyz = quick_readyz
    assert await mgr._wait_login(9000, Alive(), 207.0) == "ok"
    assert probes == [2.0]


async def test_cancelled_spawn_stops_the_orphan_worker(tmp_path, fake_worker):
    # A client disconnect cancels the request task mid-boot. The spawned process
    # is not yet registered and `finally` un-reserves its port — left running it
    # would hold a port the allocator considers free (CodeRabbit, PR #27).
    fake_worker.readyz_status = "pending"         # healthy, parks in the login wait
    proc = _ReadyProc()
    cfg = _config(tmp_path, worker_startup_timeout=30,
                  worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: proc)
    task = asyncio.ensure_future(mgr.ensure_worker("me@x.cz", "{}"))
    await asyncio.sleep(0.6)                      # past /healthz, into _wait_login
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.alive is False                    # stopped, port cooling — not orphaned
    assert mgr.active_count() == 0


def test_garmin_forward_advertises_readyz(tmp_path):
    assert GarminWorkerForward(_config(tmp_path)).readiness_path == "/readyz"


def test_pump_logs_without_classifying_sign_in(tmp_path):
    # Stderr stays diagnostics-only: the pump forwards lines into the structured
    # log and never fills a gate from wording that upstream may change.
    import io
    stream = io.StringIO(
        "INFO: Started server process\n"
        "\n"
        "Garmin Connect client failed to initialize (see errors above).\n"
    )
    workers._pump_worker_output(stream, "me@x.cz")
    # no exception, pipe closed — outcome detection is /readyz's job


def test_default_spawn_arms_readyz_only_when_forward_advertises_path(
        tmp_path, monkeypatch):
    # Pin the actual Popen -> pump wiring as well as backward compatibility for
    # worker adapters that become healthy only after login and expose no hook.
    spawned = []
    threads = []

    class Proc:
        def __init__(self):
            self.stdout = object()

    class Thread:
        def __init__(self, *, target, args, name, daemon):
            threads.append((target, args, name, daemon))

        def start(self):
            pass

    def popen(*args, **kwargs):
        proc = Proc()
        spawned.append(proc)
        return proc

    monkeypatch.setattr(workers.subprocess, "Popen", popen)
    monkeypatch.setattr(workers.threading, "Thread", Thread)
    cfg = _config(tmp_path)

    garmin = GarminWorkerForward(cfg)
    garmin_proc = workers.WorkerManager(cfg, garmin)._default_spawn(
        "garmin@example.com", 9000, str(tmp_path))
    assert garmin_proc.readiness_path == "/readyz"
    target, args, name, daemon = threads[-1]
    assert target is workers._pump_worker_output
    assert args == (garmin_proc.stdout, "garmin@example.com")
    assert name == "worker-log-garmin@e" and daemon is True

    class ForwardWithoutReadiness:
        def command(self):
            return ["legacy-worker"]

        def env(self, port, workdir):
            return {}

    legacy_proc = workers.WorkerManager(
        cfg, ForwardWithoutReadiness())._default_spawn(
            "legacy@example.com", 9001, str(tmp_path))
    assert not hasattr(legacy_proc, "readiness_path")
    assert threads[-1][1] == (legacy_proc.stdout, "legacy@example.com")
    assert spawned == [garmin_proc, legacy_proc]


async def test_reap_idle_terminates(tmp_path, fake_worker):
    clock = [1000.0]

    class FakeProc:
        def __init__(self): self.alive = True
        def poll(self): return None if self.alive else 0
        def terminate(self): self.alive = False

    proc = FakeProc()
    cfg = _config(tmp_path, worker_idle_ttl=10,
                  worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: proc, clock=lambda: clock[0])
    await mgr.ensure_worker("me@x.cz", "{}")
    clock[0] = 1100.0                              # advance past idle ttl
    await mgr.reap_idle()
    assert proc.alive is False


async def test_reap_idle_spares_busy_worker(tmp_path, fake_worker):
    clock = [1000.0]

    class FakeProc:
        def __init__(self): self.alive = True
        def poll(self): return None if self.alive else 0
        def terminate(self): self.alive = False

    proc = FakeProc()
    cfg = _config(tmp_path, worker_idle_ttl=10,
                  worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: proc, clock=lambda: clock[0])
    await mgr.ensure_worker("me@x.cz", "{}")
    mgr.request_started("me@x.cz")                 # a request is streaming
    clock[0] = 1100.0                              # past idle ttl
    await mgr.reap_idle()
    assert proc.alive is True                      # not reaped while busy
    mgr.request_finished("me@x.cz")                # refreshes last_active
    clock[0] = 1200.0                              # idle again past ttl
    await mgr.reap_idle()
    assert proc.alive is False                     # reaped once idle


def test_enforce_cap_spares_busy_worker(tmp_path):
    cfg = _config(tmp_path, max_workers=1)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: None)

    class P:
        def __init__(self): self.killed = False
        def poll(self): return None
        def terminate(self): self.killed = True

    busy = P()
    mgr._workers["a@x.cz"] = workers.WorkerHandle("a@x.cz", 9000, busy, 1.0, inflight=1)
    mgr._enforce_cap()                             # at cap, but A is mid-request
    assert "a@x.cz" in mgr._workers and busy.killed is False
    mgr._workers["a@x.cz"].inflight = 0
    mgr._enforce_cap()                             # now idle -> evictable
    assert "a@x.cz" not in mgr._workers and busy.killed is True


async def test_busy_worker_not_replaced_on_healthz_miss(tmp_path):
    # A worker mid-stream (inflight>0) whose /healthz momentarily misses (2s
    # timeout on a slow, busy worker) must NOT be terminated/replaced — that
    # would abort the live request it's serving. Keep serving it instead.
    spawned = []

    class FakeProc:
        def __init__(self): self.alive = True
        def poll(self): return None if self.alive else 0
        def terminate(self): self.alive = False

    busy = FakeProc()
    dead_port = 59998                              # nothing listening -> /healthz fails fast
    cfg = _config(tmp_path, worker_port_start=dead_port, worker_port_end=dead_port)

    def spawn(key, port, token_dir):
        spawned.append(port)
        return FakeProc()

    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=spawn)
    mgr._workers["me@x.cz"] = workers.WorkerHandle("me@x.cz", dead_port, busy, 1.0, inflight=1)
    port = await mgr.ensure_worker("me@x.cz", "{}")
    assert port == dead_port                       # reused the busy worker
    assert busy.alive is True                      # NOT terminated
    assert spawned == []                           # NOT respawned


async def test_idle_worker_replaced_on_healthz_miss(tmp_path):
    # Counterpart: an *idle* worker (inflight==0) that fails /healthz is a genuinely
    # broken worker and must be replaced.
    spawned = []

    class FakeProc:
        def __init__(self): self.alive = True
        def poll(self): return None if self.alive else 0
        def terminate(self): self.alive = False

    stale = FakeProc()
    dead_port = 59998
    cfg = _config(tmp_path, worker_port_start=dead_port, worker_port_end=dead_port,
                  worker_startup_timeout=1)

    def spawn(key, port, token_dir):
        spawned.append(port)
        return FakeProc()                          # new proc, also never healthy on dead_port

    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=spawn)
    mgr._workers["me@x.cz"] = workers.WorkerHandle("me@x.cz", dead_port, stale, 1.0, inflight=0)
    with pytest.raises(workers.WorkerStartError):
        await mgr.ensure_worker("me@x.cz", "{}")
    assert stale.alive is False                    # the broken idle worker was terminated
    assert spawned == [dead_port]                  # a replacement was attempted


async def test_worker_not_reaped_during_health_check(tmp_path):
    # TOCTOU: while ensure_worker is validating an existing worker (awaiting
    # /healthz), a concurrent reap_idle must not pop it out from under the caller
    # even though it is past its idle TTL.
    clock = [1000.0]

    class FakeProc:
        def __init__(self): self.alive = True
        def poll(self): return None if self.alive else 0
        def terminate(self): self.alive = False

    proc = FakeProc()
    cfg = _config(tmp_path, worker_idle_ttl=10,
                  worker_port_start=59997, worker_port_end=59997)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg),
                                spawn=lambda *a: proc, clock=lambda: clock[0])
    mgr._workers["me@x.cz"] = workers.WorkerHandle("me@x.cz", 59997, proc, 1000.0, inflight=0)
    clock[0] = 2000.0                              # far past the idle TTL

    observed = {}

    async def healthy_that_triggers_reap(port):
        # Fire the reaper during the validation await, then report survival.
        await mgr.reap_idle()
        observed["survived"] = "me@x.cz" in mgr._workers
        return True

    mgr._healthy = healthy_that_triggers_reap
    port = await mgr.ensure_worker("me@x.cz", "{}")
    assert observed["survived"] is True            # not reaped mid-validation
    assert proc.alive is True
    assert port == 59997
    assert mgr._workers["me@x.cz"].inflight == 0   # temp hold released -> no leak


def test_enforce_cap_counts_reserved_spawns(tmp_path):
    # An in-flight spawn holds a reserved port not yet registered in _workers; it
    # must count toward MAX_WORKERS so concurrent distinct-key spawns don't
    # overshoot the cap.
    cfg = _config(tmp_path, max_workers=2)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: None)

    class P:
        def __init__(self): self.killed = False
        def poll(self): return None
        def terminate(self): self.killed = True

    idle = P()
    mgr._workers["a@x.cz"] = workers.WorkerHandle("a@x.cz", 9000, idle, 1.0, inflight=0)
    mgr._reserved.add(9001)                        # a distinct-key spawn in flight
    mgr._enforce_cap()                             # 1 worker + 1 reserved == cap(2) -> free a slot
    assert "a@x.cz" not in mgr._workers and idle.killed is True


def test_alloc_port_excludes_reserved(tmp_path):
    cfg = _config(tmp_path, worker_port_start=9000, worker_port_end=9001)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: None)
    mgr._reserved.add(9000)
    assert mgr._alloc_port() == 9001               # 9000 reserved -> next free

    class P:
        def poll(self): return None

    mgr._workers["a"] = workers.WorkerHandle("a", 9001, P(), 1.0)
    with pytest.raises(workers.WorkerStartError):
        mgr._alloc_port()                          # 9000 reserved + 9001 used -> none free


async def test_materialize_tokens_sets_secure_perms(tmp_path):
    cfg = _config(tmp_path)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: None)
    token_dir = mgr._materialize("Me@X.cz", '{"t":1}')
    tok_file = os.path.join(token_dir, "garmin_tokens.json")
    assert stat.S_IMODE(os.stat(tok_file).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(token_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(os.path.dirname(token_dir)).st_mode) == 0o700


def _token_file(tmp_path, key="me@x.cz"):
    return tmp_path / "users" / key / "tokens" / "garmin_tokens.json"


def test_similar_emails_never_share_a_token_file(tmp_path):
    # a+b@x and a_b@x used to map to one directory: the read-back then stored one
    # account's Garmin tokens in the other account's row.
    persisted = []
    cfg = _config(tmp_path)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: None,
                                persist=lambda k, b: persisted.append((k, b)))
    keys = ["a_b@x.cz", "a+b@x.cz", "a!b@x.cz"]
    for k in keys:
        mgr._materialize(k, json.dumps({"owner": k}))
    for k in keys:
        assert mgr._read_back_and_persist(k, "periodic") is None
    assert persisted == []
    assert len({workers.workdir_name(k) for k in keys}) == 3
    # An ordinary email keeps its directory, so a deploy orphans no token files.
    assert workers.workdir_name("me.too-1@x.cz") == "me.too-1@x.cz"


async def test_persist_rotated_captures_worker_rotation(tmp_path, fake_worker):
    # Garmin rotates the refresh token; the worker (garth) writes the rotation
    # to its token file. The manager must persist that back to the store —
    # otherwise the next materialize replays a spent token (the ticket-02 bug).
    persisted = []

    class FakeProc:
        def poll(self): return None
        def terminate(self): pass

    cfg = _config(tmp_path, worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: FakeProc(),
                                persist=lambda k, b: persisted.append((k, b)))
    await mgr.ensure_worker("me@x.cz", '{"v": 1}')
    await mgr.persist_rotated()
    assert persisted == []                                # untouched file — nothing rotated
    _token_file(tmp_path).write_text('{"v": 2}')          # the worker rotated its tokens
    await mgr.persist_rotated()
    assert persisted == [("me@x.cz", '{"v": 2}')]
    await mgr.persist_rotated()
    assert persisted == [("me@x.cz", '{"v": 2}')]         # unchanged since — no re-persist
    mgr.shutdown()


async def test_drop_purged_kills_the_worker_and_deletes_its_directory(tmp_path):
    # A real process that keeps recreating its token file, like a worker saving a
    # rotation after the purge script deleted the directory.
    script = ("import os, sys, time\n"
              "while True:\n"
              "    os.makedirs(sys.argv[1], exist_ok=True)\n"
              "    open(os.path.join(sys.argv[1], 'garmin_tokens.json'), 'w').write('{}')\n"
              "    time.sleep(0.01)\n")
    cfg = _config(tmp_path)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), persist=lambda k, b: None)
    for key in ("gone@x.cz", "evicted@x.cz", "kept@x.cz"):
        mgr._materialize(key, "{}")
    proc = subprocess.Popen([sys.executable, "-c", script, mgr._workdir("gone@x.cz")])
    try:
        mgr._workers["gone@x.cz"] = workers.WorkerHandle("gone@x.cz", 1, proc, 0.0, inflight=1)
        await mgr.drop_purged(lambda: {"kept@x.cz"})
        assert proc.poll() is not None
        await asyncio.sleep(0.05)
        assert [p.name for p in (tmp_path / "users").iterdir()] == ["kept@x.cz"]
        assert mgr.active_count() == 0
        mgr._persisted.pop("gone@x.cz")
        # A just-evicted worker's last write lands after the delete: next tick gets it.
        os.makedirs(mgr._workdir("evicted@x.cz"))
        await mgr.drop_purged(lambda: {"kept@x.cz"})
        assert [p.name for p in (tmp_path / "users").iterdir()] == ["kept@x.cz"]
        await mgr.drop_purged(lambda: {"kept@x.cz"})
        assert set(mgr._persisted) == {"kept@x.cz"}       # confirmed gone, forgotten
    finally:
        proc.kill()


async def test_drop_purged_retries_a_failed_delete(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), persist=lambda k, b: None)
    mgr._materialize("gone@x.cz", "{}")

    def broken(path):
        raise PermissionError(path)
    with monkeypatch.context() as m:
        m.setattr(workers.shutil, "rmtree", broken)
        await mgr.drop_purged(set)
    assert (tmp_path / "users" / "gone@x.cz").exists()
    await mgr.drop_purged(set)
    assert not (tmp_path / "users" / "gone@x.cz").exists()


async def test_new_sign_in_replaces_the_running_worker(tmp_path, fake_worker):
    # The old worker used to stay, and its next rotation overwrote the new sign-in.
    class FakeProc:
        rc = None
        def poll(self): return self.rc
        def terminate(self): self.rc = 0
        def kill(self): self.rc = -9
        def wait(self, timeout): return self.rc

    db = {"me@x.cz": '{"v": "old"}'}
    procs = []
    cfg = _config(tmp_path, worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg),
                                spawn=lambda *a: procs.append(FakeProc()) or procs[-1],
                                persist=db.__setitem__, load=db.get)
    await mgr.ensure_worker("me@x.cz", db["me@x.cz"])
    _token_file(tmp_path).write_text('{"v": "old, rotated"}')
    await mgr.persist_rotated()
    assert db["me@x.cz"] == '{"v": "old, rotated"}'
    await mgr.ensure_worker("me@x.cz", '{"v": "old"}')     # caller loaded before the rotation
    assert len(procs) == 1                                  # not a sign-in: worker reused

    db["me@x.cz"] = '{"v": "new sign-in"}'
    _token_file(tmp_path).write_text('{"v": "old, rotated again"}')
    await mgr.persist_rotated()
    assert db["me@x.cz"] == '{"v": "new sign-in"}'
    mgr.request_started("me@x.cz")
    await mgr.ensure_worker("me@x.cz", db["me@x.cz"])
    assert len(procs) == 1                                  # never under a live request
    mgr.request_finished("me@x.cz")
    # The blob may be the old one: the sign-in can land while the request waits.
    async def admit(): return db["me@x.cz"]
    await mgr.ensure_worker("me@x.cz", '{"v": "old, rotated"}', admit=admit)
    assert len(procs) == 2 and procs[0].rc == -9
    assert _token_file(tmp_path).read_text() == db["me@x.cz"] == '{"v": "new sign-in"}'
    mgr.shutdown()


async def test_persist_rotated_skips_torn_file_until_it_parses(tmp_path, fake_worker):
    # garth may not write atomically; a half-written file must never reach the
    # store. The next tick picks the rotation up once the file parses again.
    persisted = []

    class FakeProc:
        def poll(self): return None
        def terminate(self): pass

    cfg = _config(tmp_path, worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: FakeProc(),
                                persist=lambda k, b: persisted.append((k, b)))
    await mgr.ensure_worker("me@x.cz", '{"v": 1}')
    _token_file(tmp_path).write_text('{"v": 2')           # torn mid-write
    await mgr.persist_rotated()
    assert persisted == []
    _token_file(tmp_path).write_text('{"v": 2}')          # write completed
    await mgr.persist_rotated()
    assert persisted == [("me@x.cz", '{"v": 2}')]
    mgr.shutdown()


async def test_reap_idle_captures_last_rotation(tmp_path, fake_worker):
    # A rotation written after the last periodic tick must be captured when the
    # worker is reaped — once it leaves the registry no tick will see it again.
    persisted = []
    clock = [1000.0]

    class FakeProc:
        def __init__(self): self.alive = True
        def poll(self): return None if self.alive else 0
        def terminate(self): self.alive = False

    cfg = _config(tmp_path, worker_idle_ttl=10,
                  worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: FakeProc(),
                                clock=lambda: clock[0],
                                persist=lambda k, b: persisted.append((k, b)))
    await mgr.ensure_worker("me@x.cz", '{"v": 1}')
    _token_file(tmp_path).write_text('{"v": 2}')
    clock[0] = 1100.0                                     # past the idle TTL
    await mgr.reap_idle()
    assert "me@x.cz" not in [h.key for h in mgr._workers.values()]
    assert persisted == [("me@x.cz", '{"v": 2}')]


async def test_respawn_recovers_rotation_from_dead_worker(tmp_path, fake_worker):
    # The worker rotated its tokens and then died. The caller still holds the
    # blob it read from the store BEFORE the rotation was captured — replaying
    # that spent blob is exactly the ticket-02 bug. The respawn must persist
    # the rotation and materialize IT, not the stale argument.
    persisted = []
    procs = []

    class FakeProc:
        def __init__(self): self.rc = None
        def poll(self): return self.rc
        def terminate(self): pass

    def spawn(key, port, token_dir):
        procs.append(FakeProc())
        return procs[-1]

    cfg = _config(tmp_path, worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=spawn,
                                persist=lambda k, b: persisted.append((k, b)))
    await mgr.ensure_worker("me@x.cz", '{"v": 1}')
    _token_file(tmp_path).write_text('{"v": 2}')          # worker rotated...
    procs[0].rc = 0                                       # ...and died
    await mgr.ensure_worker("me@x.cz", '{"v": 1}')        # caller's blob is pre-rotation
    assert persisted == [("me@x.cz", '{"v": 2}')]
    assert _token_file(tmp_path).read_text() == '{"v": 2}'
    mgr.shutdown()


async def test_fresh_manager_trusts_store_over_disk(tmp_path, fake_worker):
    # After a process restart the manager has no baseline: a differing file may
    # be an old generation, not a rotation — e.g. the user re-signed in while
    # the process was down. The store must win; repairing pre-fix drift is the
    # explicit backfill's job (reliability ticket 05), never this path's.
    persisted = []

    class FakeProc:
        def poll(self): return None
        def terminate(self): pass

    cfg = _config(tmp_path, worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    _token_file(tmp_path).parent.mkdir(parents=True)
    _token_file(tmp_path).write_text('{"stale-generation": 1}')
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: FakeProc(),
                                persist=lambda k, b: persisted.append((k, b)))
    await mgr.ensure_worker("me@x.cz", '{"fresh-login": 1}')
    assert persisted == []
    assert _token_file(tmp_path).read_text() == '{"fresh-login": 1}'
    mgr.shutdown()


async def test_shutdown_captures_rotations(tmp_path, fake_worker):
    # Deploys are frequent: a rotation written since the last tick must survive
    # the restart, or the next boot materializes a spent token from the store.
    persisted = []

    class FakeProc:
        def poll(self): return None
        def terminate(self): pass

    cfg = _config(tmp_path, worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: FakeProc(),
                                persist=lambda k, b: persisted.append((k, b)))
    await mgr.ensure_worker("me@x.cz", '{"v": 1}')
    _token_file(tmp_path).write_text('{"v": 2}')
    mgr.shutdown()
    assert persisted == [("me@x.cz", '{"v": 2}')]


async def test_evicted_worker_rotation_is_captured(tmp_path, fake_worker):
    # An eviction (cap pressure) forgets the worker just like a reap does — its
    # last rotation must be captured on the way out.
    persisted = []

    class FakeProc:
        def poll(self): return None
        def terminate(self): pass

    cfg = _config(tmp_path, max_workers=1,
                  worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: FakeProc(),
                                persist=lambda k, b: persisted.append((k, b)))
    await mgr.ensure_worker("me@x.cz", '{"v": 1}')
    _token_file(tmp_path).write_text('{"v": 2}')
    mgr._reserved.add(fake_worker.port + 1)               # a distinct-key spawn in flight
    mgr._enforce_cap()                                    # cap reached -> evict me@x.cz
    assert "me@x.cz" not in mgr._workers
    assert persisted == [("me@x.cz", '{"v": 2}')]


async def test_read_back_error_does_not_break_the_batch(tmp_path):
    # The contract doesn't promise read_back never raises, and the capture
    # points are batch contexts (periodic tick, eviction inside another
    # account's spawn, shutdown) — one account's disk problem must be logged
    # and skipped, never propagated into the batch.
    persisted = []

    class FakeProc:
        def poll(self): return None
        def terminate(self): pass

    class ExplodingReadBack(GarminWorkerForward):
        def read_back(self, workdir):
            if "a@x.cz" in workdir:
                raise RuntimeError("disk went away")
            return super().read_back(workdir)

    cfg = _config(tmp_path, worker_port_start=59900, worker_port_end=59901)
    mgr = workers.WorkerManager(cfg, ExplodingReadBack(cfg), spawn=lambda *a: FakeProc(),
                                persist=lambda k, b: persisted.append((k, b)))

    async def always_healthy(port):
        return True

    mgr._healthy = always_healthy
    await mgr.ensure_worker("a@x.cz", '{"v": 1}')
    await mgr.ensure_worker("b@x.cz", '{"v": 1}')
    _token_file(tmp_path, "a@x.cz").write_text('{"v": 2}')
    _token_file(tmp_path, "b@x.cz").write_text('{"v": 2}')
    await mgr.persist_rotated()                           # must not raise
    assert persisted == [("b@x.cz", '{"v": 2}')]          # A skipped, B still captured
    mgr.shutdown()                                        # must not raise either


def test_read_back_returns_current_token_file(tmp_path):
    # The worker (garth) rewrites garmin_tokens.json when Garmin rotates the
    # refresh token; read_back is how the gateway learns the current content.
    cfg = _config(tmp_path)
    fwd = GarminWorkerForward(cfg)
    assert fwd.read_back(str(tmp_path)) is None            # no file yet
    fwd.materialize('{"t": 1}', str(tmp_path))
    assert fwd.read_back(str(tmp_path)) == '{"t": 1}'
    # garth may not write atomically — a torn (unparseable) file must never
    # be persisted; report "nothing to read" and let the next tick retry.
    (tmp_path / "garmin_tokens.json").write_text('{"t": 1')
    assert fwd.read_back(str(tmp_path)) is None


async def test_manager_delegates_to_forward(tmp_path, fake_worker):
    calls = []

    class FakeForward:
        def command(self):
            return ["fake-worker"]
        def env(self, port, workdir):
            calls.append(("env", port, workdir))
            return {"FAKE": "1"}
        def materialize(self, blob, workdir):
            calls.append(("materialize", blob, workdir))

    class FakeProc:
        def poll(self): return None
        def terminate(self): pass

    cfg = _config(tmp_path, worker_port_start=fake_worker.port, worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, FakeForward(), spawn=lambda *a: FakeProc())
    await mgr.ensure_worker("me@x.cz", '{"blob":1}')
    assert ("materialize", '{"blob":1}', calls[0][2]) == calls[0]   # forward wrote the credentials
    assert calls[0][2].endswith("/tokens")                          # into the manager-owned workdir
    mgr.shutdown()


def test_pump_demotes_routine_stream_teardown_line(capsys):
    # The worker's uvicorn prints "ASGI callable returned without completing
    # response" on every routine MCP session teardown (the client hung up its
    # listen stream) — a real fault it is not, so it must stay info despite
    # matching the deliberately-loose _WORKER_ERROR filter (reliability 10).
    import json as jsonlib
    workers._pump_worker_output(iter([
        "ERROR:    ASGI callable returned without completing response.\n",
        "ERROR: something actually broke\n",
    ]), "me@x.cz")
    events = [jsonlib.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    levels = {e["line"][:22]: e["level"] for e in events if e["event"] == "worker-log"}
    assert levels["ERROR:    ASGI callabl"] == "info"
    assert levels["ERROR: something actua"] == "error"


# --- port hygiene: never hand a freed port to the next spawn while its ------
# --- previous owner may still be dying (reliability tickets 12/14) ----------

class LingeringProc:
    """SIGTERM was sent but the process is still shutting down — the state in
    which a real worker's uvicorn keeps answering /healthz for a moment."""
    def __init__(self):
        self.terminated = False
        self.killed = False
        self.dead = False
    def poll(self): return 0 if self.dead else None
    def terminate(self): self.terminated = True
    def kill(self): self.killed = True


def test_alloc_port_round_robins(tmp_path):
    # Lowest-free-first hands the next spawn exactly the port the eviction it
    # just triggered freed up; a rotating cursor spaces reuses out instead.
    cfg = _config(tmp_path, worker_port_start=9000, worker_port_end=9002)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: None)
    assert mgr._alloc_port() == 9000
    assert mgr._alloc_port() == 9001               # advanced, though 9000 is free
    assert mgr._alloc_port() == 9002
    assert mgr._alloc_port() == 9000               # wraps


def test_alloc_port_skips_port_of_dying_worker(tmp_path):
    cfg = _config(tmp_path, worker_port_start=9000, worker_port_end=9002)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: None)
    proc = LingeringProc()
    h = workers.WorkerHandle("a@x.cz", 9000, proc, 1.0)
    mgr._workers["a@x.cz"] = h
    mgr._terminate(h)                              # what evict/reap/replace do
    mgr._workers.pop("a@x.cz")
    assert mgr._alloc_port() == 9001               # 9000 cools until its owner dies


def test_cooling_port_frees_when_process_dies(tmp_path):
    cfg = _config(tmp_path, worker_port_start=9000, worker_port_end=9000)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: None)
    proc = LingeringProc()
    h = workers.WorkerHandle("a@x.cz", 9000, proc, 1.0)
    mgr._workers["a@x.cz"] = h
    mgr._terminate(h)
    mgr._workers.pop("a@x.cz")
    with pytest.raises(workers.WorkerStartError):
        mgr._alloc_port()                          # sole port still cooling
    proc.dead = True
    assert mgr._alloc_port() == 9000               # owner observed dead -> usable


def test_cooling_escalates_to_kill_then_expires(tmp_path):
    # A worker that ignores SIGTERM must not shrink the port pool forever:
    # escalate to SIGKILL after a grace period, and hard-expire the hold.
    clock = [1000.0]
    cfg = _config(tmp_path, worker_port_start=9000, worker_port_end=9000)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg),
                                spawn=lambda *a: None, clock=lambda: clock[0])
    proc = LingeringProc()
    h = workers.WorkerHandle("a@x.cz", 9000, proc, 1000.0)
    mgr._workers["a@x.cz"] = h
    mgr._terminate(h)
    mgr._workers.pop("a@x.cz")
    with pytest.raises(workers.WorkerStartError):
        mgr._alloc_port()
    assert proc.killed is False
    clock[0] = 1000.0 + workers._COOLING_KILL_S + 1
    with pytest.raises(workers.WorkerStartError):
        mgr._alloc_port()                          # still held, but escalated
    assert proc.killed is True
    clock[0] = 1000.0 + workers._COOLING_MAX_S + 1
    assert mgr._alloc_port() == 9000               # hard expiry frees the port


async def test_spawn_not_validated_against_dying_predecessors_listener(tmp_path, fake_worker):
    # THE ticket-12 regression: account A's evicted worker still answers
    # /healthz on its port while dying. A spawn for account B must not be
    # handed that port — the old code validated B's half-booted worker against
    # A's dying listener ("worker-started ms=6") and the forward then hit a
    # dead port (ConnectError -> 502).
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    cfg = _config(tmp_path, worker_port_start=fake_worker.port,
                  worker_port_end=fake_worker.port + 1, worker_startup_timeout=5)

    class Healthz(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")

    servers = []

    def spawn(key, port, token_dir):
        httpd = HTTPServer(("127.0.0.1", port), Healthz)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        proc = LingeringProc()
        return proc

    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=spawn)
    dying = LingeringProc()
    h = workers.WorkerHandle("a@x.cz", fake_worker.port, dying, 1.0)
    mgr._workers["a@x.cz"] = h
    mgr._terminate(h)                              # evicted; fake_worker keeps listening
    mgr._workers.pop("a@x.cz")
    try:
        port = await mgr.ensure_worker("b@x.cz", "{}")
        assert port != fake_worker.port            # not the dying predecessor's port
    finally:
        for s in servers:
            s.shutdown()


def _pumped(capsys, lines):
    import json as jsonlib
    workers._pump_worker_output(iter(l + "\n" for l in lines), "me@x.cz")
    return [jsonlib.loads(x)["line"] for x in capsys.readouterr().out.splitlines()
            if x.strip() and jsonlib.loads(x)["event"] == "worker-log"]


@pytest.mark.parametrize("found_by", ["reap", "next-request"])
async def test_a_worker_that_died_on_its_own_is_logged(tmp_path, fake_worker, capsys, found_by):
    # Its shutdown lines are dropped by the pump, so this event is the only trace.
    import json as jsonlib

    class Proc:
        rc = None
        def poll(self): return self.rc
        def terminate(self): self.rc = self.rc if self.rc is not None else 0
        def kill(self): self.terminate()

    procs = []

    def spawn(*a):
        procs.append(Proc())
        return procs[-1]

    cfg = _config(tmp_path, worker_port_start=fake_worker.port,
                  worker_port_end=fake_worker.port)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=spawn)
    await mgr.ensure_worker("me@x.cz", "{}")
    procs[0].rc = -9
    if found_by == "reap":
        await mgr.reap_idle()
    else:
        await mgr.ensure_worker("me@x.cz", "{}")
    mgr.shutdown()
    events = [jsonlib.loads(x) for x in capsys.readouterr().out.splitlines() if x.strip()]
    exited = [(e["account"], e["returncode"]) for e in events if e["event"] == "worker-exited"]
    assert exited == [("me@x.cz", -9)]


def test_pump_drops_routine_worker_chatter(capsys):
    # Over half of all log lines (2026-12-26); wording as seen in production.
    assert _pumped(capsys, [
        "INFO:     Started server process [4242]",
        "INFO:     Waiting for application startup.",
        "StreamableHTTP session manager started",
        "INFO:     Application startup complete.",
        "INFO:     Uvicorn running on http://127.0.0.1:9000 (Press CTRL+C to quit)",
        "Serving MCP over streamable-http (stateless) on 127.0.0.1:9000",
        "Trying to login to Garmin Connect using token data from directory "
        "'/data/users/me@x.cz/tokens'...",
        "Garmin Connect client initialized successfully.",
        "Processing request of type CallToolRequest",
        "Terminating session: None",
        "INFO:     Shutting down",
        "INFO:     Waiting for application shutdown.",
        "StreamableHTTP session manager shutting down",
        "INFO:     Application shutdown complete.",
        "INFO:     Finished server process [4242]",
    ]) == []


def test_pump_keeps_errors_and_lines_that_only_resemble_chatter(capsys):
    lines = [
        "Garmin Connect client failed to initialize (see errors above).",
        "Failed to validate request: 87 validation errors for ClientRequest",
        "Traceback (most recent call last):",
        '  File "/opt/garmin-mcp/x.py", line 1, in connectapi',
        "GarminConnectConnectionError: API Error 400",
        "Terminating session: 1f2e3d",
        "Processing request of type CallToolRequest failed: boom",
        "INFO:     Shutting down after an error",
        "delete_workouts: deleted workout 1 name='Run'",
    ]
    assert _pumped(capsys, lines) == lines


def test_pump_drops_the_workers_uvicorn_access_lines(capsys):
    # ~30 % of all log lines (2026-10-19); mcp-response records each forward.
    kept = _pumped(capsys, [
        'INFO:     127.0.0.1:38640 - "GET /healthz HTTP/1.1" 200 OK',
        'INFO:     127.0.0.1:38648 - "GET /readyz HTTP/1.1" 503 Service Unavailable',
        'INFO:     127.0.0.1:37698 - "POST /mcp HTTP/1.1" 200 OK',
        'INFO:     127.0.0.1:37698 - "DELETE /mcp HTTP/1.1" 405 Method Not Allowed',
        "some other worker line",
        'INFO:     127.0.0.1:1 - "GET /other HTTP/1.1" 200 OK',
    ])
    assert kept == ["some other worker line",
                    'INFO:     127.0.0.1:1 - "GET /other HTTP/1.1" 200 OK']


def test_pump_keeps_only_the_summary_of_a_pydantic_validation_dump(capsys):
    # A client probing "server/discover" (newer MCP spec) made the worker's
    # SDK print ~90 lines per probe.
    kept = _pumped(capsys, [
        "Failed to validate request: 31 validation errors for ClientRequest",
        "PingRequest.method",
        "  Input should be 'ping' [type=literal_error, input_value='server/discover', input_type=str]",
        "    For further information visit https://errors.pydantic.dev/2.14/v/literal_error",
        "CallToolRequest.params.name",
        "  Field required [type=missing, input_value={'_meta': {}}, input_type=dict]",
        "    For further information visit https://errors.pydantic.dev/2.14/v/missing",
        "Traceback (most recent call last):",
        "PingRequest.method",                       # outside a dump: kept
    ])
    assert kept == ["Failed to validate request: 31 validation errors for ClientRequest",
                    "Traceback (most recent call last):", "PingRequest.method"]


class _AliveProc:
    def poll(self): return None
    def terminate(self): pass


def _boot_limited(tmp_path, limit, timeout=5):
    cfg = _config(tmp_path, worker_spawn_concurrency=limit, worker_startup_timeout=timeout)
    mgr = workers.WorkerManager(cfg, GarminWorkerForward(cfg), spawn=lambda *a: _AliveProc())
    state = {"now": 0, "peak": 0, "gate": asyncio.Event()}

    async def wait_healthy(port, proc, deadline):
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await state["gate"].wait()
        state["now"] -= 1
        return "healthy"

    mgr._wait_healthy = wait_healthy
    return mgr, state


async def test_worker_boots_are_limited_and_queued(tmp_path):
    # Outage 2026-12-24: unlimited boots on a slow node starved each other until
    # none came up within the startup budget.
    mgr, state = _boot_limited(tmp_path, 2)
    boots = [asyncio.create_task(mgr.ensure_worker(f"u{i}@x.cz", "{}")) for i in range(6)]
    await asyncio.sleep(0.05)
    assert state["now"] == 2
    state["gate"].set()
    assert len(set(await asyncio.gather(*boots))) == 6
    assert state["peak"] == 2


async def test_no_boot_slot_in_time_is_busy_not_a_start_failure(tmp_path):
    mgr, state = _boot_limited(tmp_path, 1, timeout=1)
    first = asyncio.create_task(mgr.ensure_worker("a@x.cz", "{}"))
    await asyncio.sleep(0.05)
    with pytest.raises(workers.WorkerSpawnBusy):
        await mgr.ensure_worker("b@x.cz", "{}")
    cancelled = asyncio.create_task(mgr.ensure_worker("c@x.cz", "{}"))
    await asyncio.sleep(0.05)
    cancelled.cancel()
    await asyncio.gather(cancelled, return_exceptions=True)
    state["gate"].set()
    await first
    assert await mgr.ensure_worker("b@x.cz", "{}")   # the slot came back


async def test_same_account_requests_share_one_wait_for_a_boot_slot(tmp_path):
    # Each request used to start its own full wait when the one before it on
    # the account lock gave up: five of them meant 5x the timeout.
    mgr, state = _boot_limited(tmp_path, 1, timeout=1)
    first = asyncio.create_task(mgr.ensure_worker("a@x.cz", "{}"))
    await asyncio.sleep(0.05)
    t0 = time.monotonic()
    rs = await asyncio.gather(*[mgr.ensure_worker("b@x.cz", "{}") for _ in range(5)],
                              return_exceptions=True)
    assert all(isinstance(r, workers.WorkerSpawnBusy) for r in rs)
    assert time.monotonic() - t0 < 2
    state["gate"].set()
    await first


async def test_called_off_boot_spawns_nothing_and_frees_the_slot(tmp_path):
    mgr, state = _boot_limited(tmp_path, 1)
    state["gate"].set()

    async def off():
        raise RuntimeError("off")

    with pytest.raises(RuntimeError):
        await mgr.ensure_worker("a@x.cz", "{}", admit=off)
    assert mgr.active_count() == 0
    assert await mgr.ensure_worker("a@x.cz", "{}")
