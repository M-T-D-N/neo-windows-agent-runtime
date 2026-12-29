"""Windows-only isolated Phase 1 evidence. Never touch a live profile or service."""

import ctypes as ct
import hashlib
import json
import os
import shutil
import socket
import sqlite3
from contextlib import closing
import subprocess as sp
import threading
import time
import uuid
from concurrent import futures
from ctypes import wintypes as wt
from pathlib import Path

import psutil

if not __debug__:
    raise RuntimeError("run with assertions")
from neo_fixture import Fixture, shutdown, test_bin

exe = test_bin()
shim, broker = [
    (exe / (name + ".exe")).resolve(strict=True) for name in ["neo-shim", "neo-broker"]
]
fixture = Fixture()
key = fixture.key
name = "neo-broker-test-" + key
pipe = "\\\\.\\pipe\\" + name
base = fixture.root / "state"
base.mkdir(exist_ok=True)
exe = fixture.root / "agent" / "2.0.5"
exe.mkdir(parents=True)
for binary in (shim, broker):
    shutil.copyfile(binary, exe / binary.name)
shim, broker = exe / shim.name, exe / broker.name
alt = exe.parent / "2.1.10" / "neo-broker.exe"
alt.parent.mkdir(parents=True)
shutil.copyfile(broker, alt)

os.environ["NEO_STATE_DIR"] = str(base)
db = base / name / "broker.sqlite"
task = str(uuid.uuid4())
opt = ["--pipe-name", name]
hook = [shim, *opt, "--stop-hook", "--task-id", task]
clock = time.perf_counter


def ms(t):
    return round((clock() - t) * 1000, 3)


def process(pid):
    p = psutil.Process(pid)
    return p.as_dict(attrs=["pid", "create_time", "ppid", "exe", "cmdline"])


def identity(pid, path):
    rec = process(pid)
    assert Path(rec["exe"]).resolve() == path and name in rec["cmdline"]
    return rec


def launch(args):
    p = sp.Popen(
        [str(x) for x in args],
        stdin=sp.PIPE,
        stdout=sp.PIPE,
        stderr=log,
        creationflags=sp.CREATE_NO_WINDOW,
    )
    rec = identity(p.pid, args[0])
    assert rec["ppid"] == os.getpid()
    history.append(rec)
    return p


def wait(f, seconds=6):
    end = clock() + seconds
    event = threading.Event()
    while clock() < end:
        val = f()
        if val:
            return val
        event.wait(0.002)
    raise TimeoutError(f.__name__)


def rows(sql):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as c:
        return c.execute(sql).fetchall()


def msg(op="browser_status", a=None):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": op, "arguments": a or {}},
    }


class Client:
    def __init__(self, kind="codex"):
        self.p = launch(
            [shim, *opt, "--state-dir", str(base), "--client", kind, "--task-id", task]
        )
        clients.append(self)

    def raw(self, m):
        self.p.stdin.write(json.dumps(m).encode() + b"\n")
        self.p.stdin.flush()
        r = self.p.stdout.readline()
        assert r, "shim EOF"
        return json.loads(r)

    def call(self, m=None):
        r = self.raw(m or msg())
        if "error" in r:
            raise ValueError(r["error"])
        return r["result"]["structuredContent"]

    def stop(self):
        if self.p.poll() is None:
            self.p.stdin.close()
        assert self.p.wait(8) == 0
        self.p.stdout.close()


def terminate(rec):
    assert (
        rec in history
        and identity(rec["pid"], broker) == rec
        and rec["cmdline"][1:3] == opt
    )
    p = psutil.Process(rec["pid"])
    assert process(p.pid) == rec
    op = sp.run(
        ["taskkill.exe", "/PID", str(p.pid), "/F"],
        capture_output=True,
        check=False,
        timeout=4,
        creationflags=sp.CREATE_NO_WINDOW,
    )
    if op.returncode:
        raise RuntimeError(op.stderr.decode("mbcs", errors="replace"))
    p.wait(3)


def admin(flag):
    return sp.run(
        [broker, *opt, flag],
        timeout=10,
        capture_output=True,
        check=False,
        creationflags=sp.CREATE_NO_WINDOW,
    )


def check_nonowner(sd):
    """Apply Windows Authz to the live descriptor for the built-in Guests SID.
    No sign-in, account lookup, token impersonation or remote connection.
    """
    lib = ct.WinDLL("authz", use_last_error=True)
    adv = ct.WinDLL("advapi32", use_last_error=True)
    k = ct.WinDLL("kernel32", use_last_error=True)
    ptr = ct.c_void_p

    class Request(ct.Structure):
        _fields_ = [
            ("access", wt.DWORD),
            ("selfsid", ptr),
            ("types", ptr),
            ("count", wt.DWORD),
            ("args", ptr),
        ]

    class Reply(ct.Structure):
        _fields_ = [
            ("count", wt.DWORD),
            ("granted", ct.POINTER(wt.DWORD)),
            ("audit", ptr),
            ("error", ct.POINTER(wt.DWORD)),
        ]

    def check(ok):
        if not ok:
            raise ct.WinError(ct.get_last_error())

    rm, ctx, other = ptr(), ptr(), ptr()
    try:
        check(adv.ConvertStringSidToSidW("S-1-5-32-546", ct.byref(other)))
        check(
            lib.AuthzInitializeResourceManager(1, None, None, None, None, ct.byref(rm))
        )
        check(
            lib.AuthzInitializeContextFromSid(
                2, other, rm, None, ct.c_ulonglong(0), None, ct.byref(ctx)
            )
        )
        request = Request(3, None, None, 0, None)
        granted = wt.DWORD()
        error = wt.DWORD()
        reply = Reply(1, ct.pointer(granted), None, ct.pointer(error))
        check(
            lib.AuthzAccessCheck(
                0, ctx, ct.byref(request), None, sd, None, 0, ct.byref(reply), None
            )
        )
        assert error.value == 5 and granted.value == 0
        return error.value
    finally:
        if ctx.value:
            lib.AuthzFreeContext(ctx)
        if rm.value:
            lib.AuthzFreeResourceManager(rm)
        if other.value:
            k.LocalFree(other)


def acl():
    k = ct.WinDLL("kernel32", use_last_error=True)
    a = ct.WinDLL("advapi32", use_last_error=True)
    k.CreateFileW.argtypes = [
        wt.LPCWSTR,
        wt.DWORD,
        wt.DWORD,
        ct.c_void_p,
        wt.DWORD,
        wt.DWORD,
        wt.HANDLE,
    ]
    k.CreateFileW.restype = wt.HANDLE
    k.CloseHandle.argtypes = [wt.HANDLE]
    k.LocalFree.argtypes = [ct.c_void_p]
    k.LocalFree.restype = ct.c_void_p
    h = k.CreateFileW(pipe, 0xC0020000, 0, None, 3, 0, None)
    if h == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    dacl = ct.c_void_p()
    sd = ct.c_void_p()
    sid = (
        sp.check_output(
            ["whoami.exe", "/user", "/fo", "csv", "/nh"],
            creationflags=sp.CREATE_NO_WINDOW,
        )
        .split(b'"')[-2]
        .decode("ascii")
    )
    try:
        a.GetSecurityInfo.argtypes = (
            [wt.HANDLE, ct.c_int, wt.DWORD] + [ct.c_void_p] * 4 + [ct.c_void_p]
        )
        code = a.GetSecurityInfo(
            h, 6, 7, None, None, ct.byref(dacl), None, ct.byref(sd)
        )
        if code:
            raise ct.WinError(code)
        assert dacl.value
        n = ct.c_ushort.from_address(dacl.value + 4).value
        allowed = []
        for i in range(n):
            ace = ct.c_void_p()
            assert a.GetAce(dacl, i, ct.byref(ace))
            assert ct.c_ubyte.from_address(ace.value).value == 0
            text = wt.LPWSTR()
            assert a.ConvertSidToStringSidW(ct.c_void_p(ace.value + 8), ct.byref(text))
            allowed.append(text.value)
            k.LocalFree(text)
        assert allowed == [sid]
        # An unauthorized client, even under our current SID, must not receive a handshake.
        hello = json.dumps(
            {
                "client_kind": "codex",
                "task_id": task,
                "protocol_ver": 1,
                "shim_pid": os.getpid(),
                "state": hashlib.sha256(str(db.parent).lower().encode()).hexdigest(),
            }
        ).encode()
        packet = len(hello).to_bytes(4, "little") + hello
        nbytes = wt.DWORD()
        assert k.WriteFile(wt.HANDLE(h), packet, len(packet), ct.byref(nbytes), None)
        buf = ct.create_string_buffer(4)
        read = k.ReadFile(wt.HANDLE(h), buf, 4, ct.byref(nbytes), None)
        failure = ct.get_last_error()
        assert not read and failure in [109, 232, 233], failure
        return {
            "kernel_GetSecurityInfo": True,
            "nonowner_authz": check_nonowner(sd),
            "allow_aces": len(allowed),
            "other_allow_aces": 0,
            "unauthorized_handshake_error": failure,
        }
    finally:
        if sd.value:
            k.LocalFree(sd)
        k.CloseHandle(h)


def boot(c, method):
    r = c.raw({"jsonrpc": "2.0", "id": 7, "method": method, "params": {}})
    assert r["id"] == 7 and "result" in r, r
    return r["result"]


def inspect_meta(c, g, core):
    info = boot(c, "initialize")
    listed = boot(c, "tools/list")
    m = info["_meta"]
    assert m == listed["_meta"] == boot(c, "ping")["_meta"]
    assert m["broker_generation"] == g and m["core_only"] is core
    names = [v["name"] for v in listed["tools"]]
    assert len(set(names)) == len(names) == (12 if core else 31), names
    return {
        "generation": g,
        "count": len(names),
        "version": m["version"],
        "pid": c.p.pid,
    }


def check_aliases(c):
    aliases = [
        "runtime_status",
        "tabs",
        "tab_groups",
        "history",
        "navigate",
        "snapshot",
        "diff",
        "act",
        "download",
        "upload",
        "read",
        "grep",
        "screenshot",
        "pdf",
        "wait",
        "windows",
        "run",
        "name_session",
        "save_skill",
        "mark_skill_run",
        "workspace_cleanup",
        "workspace_work_item",
        "observe_many",
        "wait_until",
    ]
    names = {v["name"] for v in boot(c, "tools/list")["tools"]}
    assert set(aliases) <= names
    assert "evaluate" not in names and "run_plan" in names
    for args in ({}, {"expression": "not-for-execution"}, {"steps": []}):
        reply = c.raw(msg("evaluate", args))
        assert reply["error"]["code"] == -32602
        assert reply["error"]["message"].startswith("UNSUPPORTED_TOOL: evaluate.")
        assert "not-for-execution" not in str(reply)
    for op in aliases:
        result = c.raw(msg(op, {"action": "check"}))
        if op in ("workspace_cleanup", "runtime_status"):
            assert "result" in result
        else:
            assert result["error"]["code"] == (
                -32602 if op == "workspace_work_item" else -32005
            ), result
            assert result["error"]["data"]["code"]
    return len(aliases)


def check_hook():
    st = sp.run(
        hook,
        capture_output=True,
        check=True,
        creationflags=sp.CREATE_NO_WINDOW,
        timeout=8,
    )
    return json.loads(st.stdout)


def busy_hook():
    # A separate, non-operational pipe with just one instance, held busy by
    # this process. Verify that both connect paths wait for availability.
    k = ct.WinDLL("kernel32", use_last_error=True)
    k.CreateNamedPipeW.restype = k.CreateFileW.restype = wt.HANDLE
    k.CloseHandle.argtypes = [wt.HANDLE]
    test = name + "-busy"
    endpoint = r"\\.\pipe" + chr(92) + test
    server = k.CreateNamedPipeW(endpoint, 3, 8, 1, 4096, 4096, 0, None)
    invalid = ct.c_void_p(-1).value
    assert server != invalid
    try:
        f = k.CreateFileW(endpoint, 0xC0000000, 0, None, 3, 0, None)
        assert f != invalid
        try:

            def probe(stop):
                args = [shim, "--pipe-name", test, "--task-id", task]
                if stop:
                    args.append("--stop-hook")
                t = clock()
                proc = sp.run(
                    args,
                    input=b'{"id":1,"method":"ping","jsonrpc":"2.0"}\n',
                    stdout=sp.PIPE,
                    stderr=log,
                    check=True,
                    creationflags=sp.CREATE_NO_WINDOW,
                    timeout=4,
                )
                elapsed = ms(t)
                result = json.loads(proc.stdout)
                if stop:
                    assert result["cleanupVerified"] is False
                else:
                    assert result["error"]["code"] == -32001
                assert 145 <= elapsed < 1000
                return elapsed

            return {"hook_ms": probe(True), "ping_ms": probe(False)}
        finally:
            k.CloseHandle(f)
    finally:
        k.CloseHandle(server)


def exercise(listener):
    out = evidence["results"]
    before = {
        p.pid for p in psutil.process_iter(["name"]) if p.info["name"] == "chrome.exe"
    }
    t = clock()
    hook_result = check_hook()
    hook_ms = ms(t)
    assert hook_result == {"running": False, "closed": 0, "cleanupVerified": False, "warning": "BROKER_ABSENT"} and not db.exists()
    sp.run(
        [Path(os.environ["CARGO_TARGET_DIR"]) / "release/examples/seed_leases.exe", name, task],
        check=True,
        creationflags=sp.CREATE_NO_WINDOW,
    )
    lease_sql = "select * from leases order by lease_id"
    leases = rows(lease_sql)
    assert len(leases) == 6
    c = Client()
    c.p.stdin.write(b"   \r\n\n")
    t = clock()
    start = boot(c, "initialize")
    first = ms(t)
    g = start["_meta"]["broker_generation"]
    assert g == 2
    first_meta = inspect_meta(c, g, False)
    initial = c.call()
    old = identity(initial["pid"], broker)
    assert old["ppid"] == c.p.pid
    history.append(old)
    out["startup_ms"] = first
    after = {
        p.pid for p in psutil.process_iter(["name"]) if p.info["name"] == "chrome.exe"
    }
    out["8"] = {
        "exit": 0,
        "ms": hook_ms,
        "browser_new_pids": len(after - before),
        "hook_spawn": hook_result["running"],
        "shim_children": [p.name() for p in psutil.Process(c.p.pid).children()],
    }
    assert not after - before and out["8"]["shim_children"] == ["neo-broker.exe"]
    print("boot", out["8"], first, flush=True)
    out["5"] = acl()
    out["aliases"] = check_aliases(c)
    out["busy"] = busy_hook()
    port = listener.getsockname()[1]

    def occupancy():
        # An outbound socket on 9010 can also deny SO_EXCLUSIVEADDRUSE.
        sockets = psutil.net_connections(kind="tcp")
        assert any(a.pid == os.getpid() and a.status == "LISTEN"
                   and a.laddr == ("127.0.0.1", port) for a in sockets)
        listeners = sorted({a.pid for a in sockets if a.status == "LISTEN"
                            and a.laddr.port == 9010 and a.laddr.ip in ("0.0.0.0", "127.0.0.1")})
        if listeners or port == 9010:
            return "LISTEN", listeners
        # series() reached its fallback only after a real bind denial.
        return "ESTABLISHED", sorted({a.pid for a in sockets if a.laddr.port == 9010
                                      and a.status == "ESTABLISHED" and a.pid})

    kind, taken = occupancy()
    assert taken and initial["pid"] not in taken and (os.getpid() in taken or port != 9010)
    assert c.call()["pid"] == initial["pid"]
    p = psutil.Process(initial["pid"])
    t = clock()
    cpu = p.cpu_times()
    threading.Event().wait(5)
    end = p.cpu_times()
    elapsed = clock() - t
    idle = round(100 * (end.system + end.user - cpu.system - cpu.user) / elapsed, 4)
    out["4"] = {
        "occupied_by": taken,
        "own_listener": port,
        "occupancy_9010": kind,
        "other_listener_unchanged": (kind, taken) == occupancy(),
        "cpu_percent": idle,
        "duration_ms": elapsed * 1000,
        "adguard": psutil.win_service_get("Adguard Service").status(),
        "broker_tcp_sockets": len(p.net_connections(kind="tcp")),
    }
    assert (
        idle < 0.5
        and out["4"]["other_listener_unchanged"]
        and out["4"]["broker_tcp_sockets"] == 0
    )
    print("ipc", out["4"], out["5"], flush=True)
    readers = [Client("agy" if i % 2 else "codex") for i in range(30)]
    writers = [Client() for _ in range(4)]
    pids = [s.p.pid for s in readers]
    jobs = [
        {
            "work_key": "phase1:" + str(i),
            "idempotency_key": hashlib.sha256(f"{key}/{i}".encode()).hexdigest(),
        }
        for i in range(100)
    ]
    completed = [0] * 30
    errors = []
    event = threading.Event()

    def read_worker(i):
        while not event.is_set():
            try:
                v = readers[i].call()
                assert v["broker_generation"] >= 2
                completed[i] += 1
            except (ValueError, OSError, KeyError, AssertionError, TypeError) as e:
                errors.append(str(e))
                break
            event.wait(0.004)

    def prepare(i, jobs_in, delay):
        done = []
        for job in jobs_in:
            a = {**job, "action": "prepare"}
            if delay:
                a["_delay_ms"] = delay
            reply = writers[i].call(msg("work_item", a))
            assert reply["state"] == "PREPARED"
            done.append(job["idempotency_key"])
        return done

    def trace():
        return fixture.events.read_text(encoding="utf8", errors="replace")

    def switch(old, g, path, extra):
        u = launch([path, *opt, "--upgrade", *extra])
        rec = history[-1]

        def ready():
            if u.poll() is not None:
                raise RuntimeError(f"upgrade exited: {u.returncode}")
            try:
                return rows(
                    "select value from runtime_meta where key='broker_generation'"
                ) == [(str(g),)]
            except sqlite3.OperationalError:
                return False

        wait(ready, 12)
        assert not psutil.pid_exists(old["pid"]) or process(old["pid"]) != old
        return rec

    old = switch(old, 3, broker, [])
    assert c.call()["pid"] == old["pid"]
    generations = [first_meta, inspect_meta(c, 3, False)]
    writes = []
    inflight = []
    delays = []
    with futures.ThreadPoolExecutor(max_workers=35) as pool:
        assert all(
            v["pid"] == old["pid"] for v in pool.map(lambda s: s.call(), readers)
        )
        workers = [pool.submit(read_worker, i) for i in range(30)]
        try:
            for i in range(10):
                group = jobs[10 * i : 10 * i + 10]
                slow = pool.submit(prepare, 0, group[:1], 4200 if i == 9 else 600)
                marker = "prepare admitted " + group[0]["idempotency_key"]
                wait(lambda marker=marker: marker in trace())
                pointer = old["pid"]
                core = i % 2 == 0
                started = clock()
                upgrade = pool.submit(
                    switch,
                    old,
                    i + 4,
                    alt if core else broker,
                    ["--core-only"] if core else [],
                )
                draining = f"drain started pid={pointer}"
                wait(lambda draining=draining: draining in trace())
                assert not slow.done(), "no overlap"
                inflight.append(pointer)
                pending = [
                    pool.submit(prepare, j, group[j::3] if j < 3 else group[3::3], 0)
                    for j in (1, 2, 3)
                ]
                hook_during = pool.submit(check_hook)
                old = upgrade.result(13)
                delays.append(ms(started))
                assert hook_during.result()["eligible_ids"] == ["A"]
                for future in [slow, *pending]:
                    writes.extend(future.result(8))
                assert c.call()["pid"] == old["pid"]
                generations.append(inspect_meta(c, i + 4, core))
                floor = list(completed)
                wait(
                    lambda floor=floor: (
                        errors or all(x > y for x, y in zip(completed, floor))
                    )
                )
                assert not errors, errors
        finally:
            event.set()
            for w in workers:
                w.result(8)
    assert len(writes) == len(set(writes)) == 100 and len(inflight) == 10
    snapshot = "select * from idempotency_ledger order by idempotency_key"
    prior = rows(snapshot)
    assert sorted(writes) == [r[0] for r in prior] and all(
        r[3] == "PREPARED" for r in prior
    )
    assert all(s.p.pid == pid and s.p.poll() is None for s, pid in zip(readers, pids))
    out["1"] = {
        "clients": 30,
        "reads": sum(completed),
        "minimum": min(completed),
        "errors": errors,
        "shim_restarts": 0,
        "swap_ms": delays,
    }
    out["1-B"] = {
        "received": len(writes),
        "unique_rows": len(prior),
        "overlap": len(inflight),
        "hook_during_swap": len(delays),
    }
    out["1-C"] = generations
    assert all(meta["pid"] == c.p.pid for meta in generations)
    out["cross_dir"] = sum(Path(rec["exe"]) == alt for rec in history)
    assert out["cross_dir"] == 5
    print("upgrade", out["1"], out["1-B"], flush=True)
    for s in readers + writers:
        s.stop()
    duplicate = c.raw(msg("work_item", {**jobs[0], "action": "prepare"}))["error"]
    assert duplicate["code"] == -32006 and duplicate["data"]["code"] == "CONFLICT"
    terminate(old)
    t = clock()
    restored = c.call()
    latency = ms(t)
    old = identity(restored["pid"], broker)
    history.append(old)
    assert old["ppid"] == c.p.pid and restored["broker_generation"] == 14
    assert prior == rows(snapshot) and leases == rows(lease_sql)
    assert rows("pragma integrity_check") == [("ok",)] and rows(
        "pragma journal_mode"
    ) == [("wal",)]
    out["2"] = {
        "recovery_ms": latency,
        "preserved_rows": len(prior),
        "preserved_leases": len(leases),
        "generation": 14,
    }
    old = switch(old, 15, broker, ["--hold-test-submit"])
    assert c.call()["pid"] == old["pid"]
    other = Client("agy")
    with futures.ThreadPoolExecutor(1) as pool:
        request = pool.submit(c.raw, msg("work_item", {**jobs[0], "action": "submit"}))
        wait(
            lambda: (
                rows("SELECT count(*) FROM idempotency_ledger WHERE state='SUBMITTING'")
                == [(1,)]
            )
        )
        drain = other.raw(
            {"jsonrpc": "2.0", "method": "session.drain_and_cleanup", "id": 31}
        )["result"]
        stop = check_hook()
        assert (
            stop == drain
            and drain["warning"] == "SUBMITTING"
            and drain["eligible_ids"] == ["A"]
            and drain["active"] == 5
            and drain["closed"] == 0
        )
        barrier = other.raw(msg("work_item", {**jobs[0], "action": "submit"}))["error"]
        assert (
            barrier["code"] == -32004
            and barrier["data"]["code"] == "WORK_BARRIER_REJECTED"
        )
        assert (
            other.call(msg("work_item", {**jobs[1], "action": "status"}))["state"]
            == "PREPARED"
        )
        next_job = {
            "work_key": "phase1:independent",
            "idempotency_key": hashlib.sha256(
                (key + "independent").encode()
            ).hexdigest(),
        }
        assert (
            other.call(msg("work_item", {**next_job, "action": "prepare"}))["state"]
            == "PREPARED"
        )
        assert rows(lease_sql) == leases
        terminate(old)
        r = request.result(6)
    assert r["error"]["message"] == "DISPATCH_OUTCOME_UNKNOWN", r
    state = c.call(msg("work_item", {**jobs[0], "action": "status"}))["state"]
    assert state == "NEEDS_RECONCILIATION"
    history.append(identity(c.call()["pid"], broker))
    assert rows(lease_sql) == leases and c.call()["submitting"] == 0
    assert (
        c.call(msg("work_item", {**next_job, "action": "status"}))["state"]
        == "PREPARED"
    )
    assert (
        c.call(msg("work_item", {**jobs[1], "action": "status"}))["state"] == "PREPARED"
    )
    out["leases"] = {
        "session": drain,
        "stop_hook": stop,
        "preserved": len(leases),
        "independent_work": True,
    }
    assert trace().splitlines().count(f"submit frame attempt pid={c.p.pid}") == 1
    assert trace().splitlines().count(f"submit frame attempt pid={other.p.pid}") == 1
    out["3"] = {
        "error": r["error"]["message"],
        "state": state,
        "incident_frames": 1,
        "explicit_negative_checks": 1,
        "replayed": 0,
    }
    out["5"]["kernel_create_mode_8"] = "CreateNamedPipeW ok mode=8" in trace()
    assert out["5"]["kernel_create_mode_8"]
    print("recovery", out["2"], out["3"], "timing", hook_ms, first, flush=True)
    assert first <= 150 and hook_ms < 20 and latency <= 200


def series():
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind(("127.0.0.1", 9010))
        except OSError as e:
            if e.winerror not in (10048, 10013):
                raise
            listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        exercise(listener)


def main():
    global history, clients, log, evidence
    history = []
    clients = []
    evidence = {"pipe": name, "results": {}, "processes": history, "passed": False}

    def stop_broker():
        d = admin("--shutdown")
        evidence["shutdown_exit"] = d.returncode
        assert d.returncode == 0

    with fixture.session(evidence), fixture.events.open("wb") as log:
        try:
            series()
        finally:
            shutdown(stop_broker, *(c.stop for c in clients))


if __name__ == "__main__":
    main()
