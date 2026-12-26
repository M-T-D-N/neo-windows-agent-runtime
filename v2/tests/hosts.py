"""Run host compatibility contracts on a disposable local browser and pipe."""
import json
import os
import subprocess as sp
import uuid

import browser as b


def uid():
    return str(uuid.uuid4())


class Host(b.Client):
    def __init__(self, explicit=None, codex=None, agy=None):
        env = os.environ.copy()
        for name, value in (("CODEX_THREAD_ID", codex), ("AGY_CONVERSATION_ID", agy)):
            env.pop(name, None)
            if value:
                env[name] = value
        cmd = [b.exe / "neo-shim.exe", *b.args, "--client", "agy"]
        if explicit:
            cmd.extend(["--task-id", explicit])
        self.p = sp.Popen(cmd, env=env, creationflags=sp.CREATE_NO_WINDOW,
                          stdin=sp.PIPE, stdout=sp.PIPE, stderr=b.log)
        b.clients.append(self)
        assert b.track(self.p.pid)["ppid"] == os.getpid()

    def begin(self, **args):
        return self.call("workspace_cleanup", action="begin", **args)


def ids():
    return {p["targetId"] for p in b.pages()}


def run(c):
    x, y, z = uid(), uid(), uid()
    for h, expected in [(Host(x, y, z), x), (Host(None, y, z), y), (Host(agy=z), z)]:
        assert h.begin()["task_id"] == expected
        assert h.raw("workspace_cleanup", action="begin", task_id=uid())["error"]["code"] == -32006
    a, other = Host(), Host()
    provisional = a.begin()
    token = provisional["task_id"]
    assert not provisional["bound"] and uuid.UUID(token).version == 4
    assert token != other.begin()["task_id"] and a.begin()["task_id"] == token
    for bad in ("", "malformed", str(uuid.UUID(int=0)), None):
        assert a.raw("workspace_cleanup", action="begin", task_id=bad)["error"]["code"] == -32602
    for action in ("check", "finish"):
        cold = c.call("workspace_cleanup", action=action, task_id=x, stop_hook_active=False)
        assert cold["cleanupVerified"] and not cold["browser_attached"] and cold["closed"] == 0
        assert not b.portfile.exists()
    for host, action, flag, hook in [
        (c, "check", False, True),
        (c, "check", True, True),
        (c, "check", None, False),
        (c, "finish", False, False),
        (other, "check", False, False),
    ]:
        args = {} if flag is None else {"stop_hook_active": flag}
        result = host.raw("workspace_cleanup", action=action, task_id=x, **args)["result"]
        summary = result["structuredContent"]
        assert not result["isError"] and summary["cleanupVerified"] and summary["task_id"] == x
        assert json.loads(result["content"][0]["text"]) == ({} if hook else summary)
    b.stage("codex_stop", hook_shapes=2, ordinary_reports=3)
    old = other.new()
    assert other.raw("workspace_cleanup", action="begin", task_id=y)["error"]["code"] == -32006
    assert not other.begin()["bound"] and old["target_id"] in ids()
    assert other.call("workspace_cleanup", action="finish")["closed"] == 1
    assert other.begin(task_id=y)["bound"]
    assert a.begin(task_id=x)["bound"] and a.begin()["task_id"] == x
    assert a.raw("workspace_cleanup", action="begin", task_id=z)["error"]["code"] == -32006
    b.stage("PRE1", priority=["argument", "CODEX_THREAD_ID", "AGY_CONVERSATION_ID", "uuid4"],
            provisional_distinct=True, lease_guard=True, sticky=True, invalid_rejected=4)
    clean = a.new()
    draft = a.new(tier="durable", work_key="host-draft")
    assert b.fill(a, draft["lease_id"], "retained") == "retained"
    durable = a.new(tier="durable", work_key="host-durable")
    foreign = c.new()
    retained = {v["target_id"] for v in (draft, durable, foreign)}
    assert c.raw("workspace_cleanup", action="check", task_id="invalid")["error"]["code"] == -32602
    assert retained | {clean["target_id"]} <= ids()
    report = c.call("workspace_cleanup", action="check", task_id=x, stop_hook_active=False)
    assert report["closed"] == 1 and report["task_id"] == x and report["cleanupVerified"], report
    assert clean["target_id"] not in ids() and retained <= ids()
    assert c.call("workspace_cleanup", action="begin")["task_id"] == b.task
    assert b.item_value(a, draft["lease_id"]) == "retained"
    again = c.call("workspace_cleanup", action="check", task_id=x, stop_hook_active=True)
    assert again["closed"] == 0 and again["cleanupVerified"]
    assert c.call("workspace_cleanup", action="finish")["closed"] == 1
    assert foreign["target_id"] not in ids()
    clean = a.new()
    pid = b.live()[0]["pid"]
    broker = b.broker
    b.broker = b.start([b.exe / "neo-broker.exe", *b.args, "--profile-dir", b.profile,
                        "--browser-exe", b.neo, "--upgrade"])
    assert broker.wait(12) == 0
    report = a.call("workspace_cleanup", action="finish")
    assert report["task_id"] == x and report["closed"] == 1 and report["cleanupVerified"], report
    assert b.live()[0]["pid"] == pid and clean["target_id"] not in ids()
    assert b.item_value(a, draft["lease_id"]) == "retained"
    assert durable["target_id"] in ids()
    # Kill no browser. Stop only the fixture broker with a live clean lease.
    unverified = c.new()
    assert b.admin().returncode == 0 and b.broker.wait(10) == 0
    missing = c.hook()
    assert missing == {"running": False, "closed": 0, "cleanupVerified": False,
                       "warning": "BROKER_ABSENT"}, missing
    assert b.live()[0]["pid"] == pid and unverified["target_id"] in ids()
    b.broker = b.start([b.exe / "neo-broker.exe", *b.args, "--profile-dir", b.profile,
                        "--browser-exe", b.neo])
    # The previous DB still exists. Wait for this new broker's actual listener.
    marker = f"CreateNamedPipeW ok mode=8 pid={b.broker.pid}".encode()
    b.wait(lambda: marker in (b.evidence / "events.log").read_bytes().splitlines())
    report = c.call("workspace_cleanup", action="check")
    assert report["closed"] == 1 and report["cleanupVerified"], report
    assert unverified["target_id"] not in ids() and durable["target_id"] in ids()
    b.stage("absent_broker", hook=missing, physically_retained=True, later_verified=1)
    a.new()
    b.quit_browser()
    off = c.call("workspace_cleanup", action="check", task_id=x, stop_hook_active=True)
    assert off["cleanupVerified"] and off["closed"] == 0 and not b.live(), off
    b.stage("PRE2", cold_off=2, explicit_closed=1, repeat_closed=0, implicit_closed=1,
            after_upgrade_closed=1, verified_physical=True, preserved_durable=2,
            unchanged_other=True, offline_with_lease=off["cleanupVerified"])


if __name__ == "__main__":
    b.run = run
    b.main()
