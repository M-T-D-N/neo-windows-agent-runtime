"""Shared and dedicated shim contracts using only the disposable browser harness."""

import json
import os
import subprocess as sp
import threading
import uuid
from queue import Queue

import browser as b

A, B = (str(uuid.uuid4()) for _ in range(2))
release = threading.Event()
waiting = threading.Event()


class Local(b.Handler):
    def do_GET(self):
        if self.path == "/barrier":
            waiting.set()
            release.wait(15)
        super().do_GET()


def page(path):
    if path == "/a":
        return b"""<p>alpha</p><script>
        fetch('/barrier').then(()=>document.body.insertAdjacentHTML(
            'beforeend','<p id=ready>ready</p>'))</script>"""
    return b"""<button id=go onclick="this.textContent='clicked'">beta</button>"""


def environment():
    env = os.environ.copy()
    for var in ("CODEX_THREAD_ID", "AGY_CONVERSATION_ID"):
        env.pop(var, None)
    return env


def invalid_modes():
    bad = [
        ("codex", [], {}),
        ("agy", ["--task-id", A], {}),
        ("agy", [], {"CODEX_THREAD_ID": A}),
        ("agy", [], {"AGY_CONVERSATION_ID": A}),
        ("agy", ["--stop-hook"], {}),
    ]
    for client, extra, env in bad:
        r = sp.run(
            [
                b.exe / "neo-shim.exe",
                *b.args,
                "--client",
                client,
                "--shared-host",
                *extra,
            ],
            env=environment() | env,
            timeout=3,
            input=b"",
            capture_output=True,
            check=False,
            creationflags=sp.CREATE_NO_WINDOW,
        )
        assert r.returncode and b"invalid shared host" in r.stderr and not r.stdout, r
    return len(bad)


def data(r):
    assert "error" not in r, r.get("error")
    return r["result"]["structuredContent"]


def rejected(r, code, msg):
    assert (r["error"]["code"], r["error"]["message"]) == (code, msg), r.get("error")


class Shared(b.Client):
    def __init__(self):
        self.p = sp.Popen(
            [b.exe / "neo-shim.exe", *b.args, "--client", "agy", "--shared-host"],
            env=environment(),
            creationflags=sp.CREATE_NO_WINDOW,
            stdin=sp.PIPE,
            stdout=sp.PIPE,
            stderr=b.log,
        )
        b.clients.append(self)
        assert b.track(self.p.pid)["ppid"] == os.getpid()
        self.responses = Queue()
        self.seq = 0
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for line in self.p.stdout:
            self.responses.put((b.clock(), json.loads(line)))

    def send(self, tool, **args):
        self.seq += 1
        r = {
            "jsonrpc": "2.0",
            "id": self.seq,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }
        if tool == "tools/list":
            r.update(method=tool, params={})
        self.p.stdin.write(json.dumps(r).encode() + b"\n")
        self.p.stdin.flush()
        return self.seq

    def raw(self, n, **args):
        seq = self.send(n, **args)
        _, r = self.responses.get(timeout=10)
        assert r["id"] == seq
        return r


def guards(h, fixed):
    tools = h.raw("tools/list")["result"]["tools"]
    core = [
        t["inputSchema"] for t in tools if not t["inputSchema"]["additionalProperties"]
    ]
    assert len(core) == 12
    assert all(
        t["properties"]["task_id"] == {"type": "string", "minLength": 1}
        and "task_id" not in t["required"]
        for t in core
    )
    bad = invalid_modes()
    assert fixed.call("browser_status", task_id=b.task)["pid"] == b.broker.pid
    for t in tools:
        if t["name"] != "workspace_cleanup":
            rejected(fixed.raw(t["name"], task_id=A), -32006, "TASK_SCOPE_MISMATCH")
        rejected(h.raw(t["name"], task_id=None), -32602, "invalid task_id")
    for value in [0, "", "x", str(uuid.UUID(int=0))]:
        rejected(h.raw("tabs", action="list", task_id=value), -32602, "invalid task_id")
    for action in ["begin", "check", "finish"]:
        rejected(h.raw("workspace_cleanup", action=action), -32602, "TASK_ID_REQUIRED")
    missing = [
        ("tabs", {"action": "open"}),
        ("tabs", {"action": "close"}),
        ("act", {"kind": "click"}),
        ("navigate", {"action": "back"}),
        ("run_plan", {}),
        ("transfer", {}),
        ("work_item", {"action": "status"}),
        ("capture", {"path": str(b.root / "forbidden.png")}),
        ("extract_many", {"leases": []}),
        ("extract_many", {"targets": [{"lease_id": None}]}),
        ("diff", {"lease_id": "x"}),
        ("upload", {}),
        ("history", {"action": "back"}),
    ]
    for n, args in missing:
        rejected(h.raw(n, **args), -32602, "TASK_ID_REQUIRED")
    assert not b.portfile.exists() and not (b.root / "forbidden.png").exists()
    b.stage(
        "guards",
        invalid_modes=bad,
        core=len(core),
        fixed_mismatch=len(tools) - 1,
        invalid_ids=len(tools) + 4,
        missing=len(missing) + 3,
        cold=True,
    )


def isolation(h):
    tabs = {}
    for task, path in [(A, "/a"), (B, "/b")]:
        v = h.call("workspace_cleanup", task_id=task, action="begin")
        assert v["bound"] and v["shared_host"] and v["task_id"] == task
        tabs[task] = h.new(path, task_id=task)
    assert waiting.wait(3)
    assert h.call("browser_status")["pid"] == b.broker.pid
    anonymous = h.call("workspace_cleanup", action="inventory")
    assert anonymous["task_id"] not in tabs and anonymous["active"] == 0
    for who in [A, B, None]:
        args = {"task_id": who} if who else {}
        rows = {
            r["target_id"]: r for r in h.call("tabs", action="list", **args)["tabs"]
        }
        for owner, tab in tabs.items():
            assert rows[tab["target_id"]]["ownership"] == (
                "mine" if owner == who else "other_task"
            )
    for owner, other in [(A, B), (B, A)]:
        lease = tabs[owner]["lease_id"]
        for name, params in [
            ("act", {"kind": "click", "ref": "#go"}),
            ("navigate", {"action": "reload"}),
            ("tabs", {"action": "close", "force": True}),
        ]:
            rejected(
                h.raw(name, task_id=other, lease_id=lease, **params),
                -32007,
                "LEASE_NOT_FOUND",
            )
        for n in ["read", "snapshot", "wait_event", "extract_many", "capture"]:
            rejected(h.raw(n, lease_id=lease), -32602, "TASK_ID_REQUIRED")
        job = {
            "work_key": "shared",
            "idempotency_key": uuid.uuid4().hex + uuid.uuid4().hex,
        }
        assert (
            h.call("work_item", task_id=owner, action="prepare", **job)["state"]
            == "PREPARED"
        )
        rejected(
            h.raw("work_item", task_id=other, action="status", **job),
            -32006,
            "work item missing or owned elsewhere",
        )
        assert (
            h.call("work_item", task_id=owner, action="status", **job)["state"]
            == "PREPARED"
        )
    target = tabs[B]["target_id"]
    assert "beta" in b.content(h.call("read", target_id=target))["text"]
    assert h.call(
        "wait_event", target_id=target, event="selector_visible", selector="#go"
    )["matched"]
    assert h.call("extract_many", targets=[{"target_id": target}], selector="#go")
    assert (
        b.content(h.call("capture", target_id=target, format="screenshot"))["bytes"] > 0
    )
    for task, mode in [
        (A, "full"),
        (B, "full"),
        (None, "full"),
        (A, "diff"),
        (B, "diff"),
    ]:
        args = {"task_id": task} if task else {}
        v = b.content(h.call("snapshot", mode="diff", target_id=target, **args))
        assert v["mode"] == mode and (mode == "full" or v["unchanged"])
    b.stage(
        "isolation",
        bound=2,
        ownership_checks=6,
        denied_cross_writes=6,
        work_isolated=2,
        anonymous_observations=8,
        lease_denials=10,
        diff_scopes=3,
    )
    return tabs


def pipeline(h, tabs):
    assert not release.is_set()
    start = b.clock()
    first = h.send(
        "wait_event",
        task_id=A,
        lease_id=tabs[A]["lease_id"],
        event="selector_visible",
        selector="#ready",
        timeout_ms=5000,
    )
    expected = {
        h.send("tabs", task_id=B, action="list", scope="mine"): "list",
        h.send(
            "act", task_id=B, kind="click", lease_id=tabs[B]["lease_id"], ref="#go"
        ): "click",
        h.send("browser_status", task_id=B): "status",
    }
    elapsed = {}
    while expected:
        end, r = h.responses.get(timeout=7)
        assert r["id"] != first, r
        name = expected.pop(r["id"])
        elapsed[name] = round((end - start) * 1000, 3)
        v = data(r)
        if name == "list":
            assert [t["target_id"] for t in v["tabs"]] == [tabs[B]["target_id"]]
        elif name == "click":
            assert v["dispatched"]
        else:
            assert v["pid"] == b.broker.pid
    assert max(elapsed.values()) < 500, elapsed
    release.set()
    end, r = h.responses.get(timeout=6)
    assert r["id"] == first and data(r)["matched"], r
    assert (
        "clicked"
        in b.content(h.call("read", task_id=B, lease_id=tabs[B]["lease_id"]))["text"]
    )
    b.stage(
        "pipeline", ms=elapsed, wait_ms=round((end - start) * 1000, 3), matched=True
    )


def upgrade(h, tabs):
    old = b.broker
    rec = b.identity(h.p.pid)
    chrome = b.live()[0]
    job = {
        "work_key": "upgrade",
        "idempotency_key": uuid.uuid4().hex + uuid.uuid4().hex,
    }
    pending = h.send("work_item", task_id=A, action="prepare", _delay_ms=1200, **job)
    marker = ("prepare admitted " + job["idempotency_key"]).encode()
    b.wait(lambda: marker in (b.evidence / "events.log").read_bytes())
    assert h.responses.empty()
    b.broker = b.start(
        [
            b.exe / "neo-broker.exe",
            *b.args,
            "--profile-dir",
            b.profile,
            "--browser-exe",
            b.neo,
            "--upgrade",
        ]
    )
    assert old.poll() is None and h.responses.empty()
    check = h.send("workspace_cleanup", task_id=B, action="begin")
    responses = {}
    for _ in range(2):
        _, r = h.responses.get(timeout=10)
        responses[r["id"]] = data(r)
    assert responses[pending]["state"] == "PREPARED"
    assert responses[check]["task_id"] == B and responses[check]["shared_host"]
    assert old.wait(12) == 0
    assert h.call("browser_status", task_id=B)["pid"] == b.broker.pid
    assert h.call("work_item", task_id=A, action="status", **job)["state"] == "PREPARED"
    assert b.identity(h.p.pid) == rec and chrome == b.live()[0]
    assert {t["target_id"] for t in tabs.values()} <= {x["targetId"] for x in b.pages()}
    b.stage(
        "upgrade",
        shim=h.p.pid,
        old=old.pid,
        new=b.broker.pid,
        overlap=True,
        chrome_preserved=True,
    )


def run(fixed):
    h = Shared()
    try:
        guards(h, fixed)
        tabs = isolation(h)
        pipeline(h, tabs)
        report = h.call("workspace_cleanup", task_id=A, action="check")
        ids = {x["targetId"] for x in b.pages()}
        assert (
            report["task_id"] == A
            and report["closed"] == 1
            and report["cleanupVerified"]
        )
        assert tabs[A]["target_id"] not in ids and tabs[B]["target_id"] in ids
        assert h.call("workspace_cleanup", task_id=B, action="inventory")["active"] == 1
        b.stage("cleanup", closed_a=1, preserved_b=1)
        tabs[A] = h.new("/again", task_id=A)
        upgrade(h, tabs)
        # More than the worker limit, with EOF before collecting any response.
        ids = {h.send("browser_status", task_id=t) for t in (A, B) * 32}
        h.p.stdin.close()
        for _ in range(64):
            _, r = h.responses.get(timeout=8)
            ids.remove(r["id"])
            assert data(r)["pid"] == b.broker.pid
        h.reader.join(5)
        assert (
            not ids
            and not h.reader.is_alive()
            and h.p.wait(5) == 0
            and h.responses.empty()
        )
        b.stage("eof", completed=64, joined=True)
    finally:
        release.set()


if __name__ == "__main__":
    b.page = page
    b.Handler = Local
    b.run = run
    b.main()
