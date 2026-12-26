"""Windows M1 only. All CDP fault injection targets the verified throwaway profile."""
import asyncio
import hashlib
import json
import re
import subprocess as sp
import time
from concurrent.futures import ThreadPoolExecutor

import aiohttp
import browser as b
import cases
import engine
from browser import clock, ms, stage


async def probe(tab, crash=False):
    rec, url = b.live()
    assert b.identity(rec["pid"]) == rec
    async with aiohttp.ClientSession(trust_env=False) as http, http.ws_connect(url) as ws:
        async def reply(idx):
            while True:
                packet = await ws.receive_json(timeout=5)
                if packet.get("id") == idx:
                    return packet["result"]

        await ws.send_json({"method": "Target.attachToTarget", "id": 1,
                            "params": {"targetId": tab["target_id"], "flatten": True}})
        sid = (await reply(1))["sessionId"]
        if crash:
            await ws.send_json({"method": "Page.enable", "id": 2, "sessionId": sid})
            await reply(2)
            start = clock()
            await ws.send_json({"method": "Page.crash", "id": 3, "sessionId": sid})
            while True:
                packet = await ws.receive_json(timeout=5)
                if packet.get("method") in ("Inspector.targetCrashed", "Target.targetCrashed"):
                    return start
        await ws.send_json({"method": "Page.getFrameTree", "id": 2, "sessionId": sid})
        return (await reply(2))["frameTree"]["frame"]["url"]


def crash_test(c, survivor):
    victim = c.new()
    l = victim["lease_id"]
    rec = b.live()[0]
    observer = b.Client()
    watcher = b.Client()
    def monitor():
        result = watcher.raw("wait_event", event="network_match", url_contains="/absent",
                             timeout_ms=20000, lease_id=l)
        return clock(), result

    def pending():
        result = observer.raw("wait_event", event="selector_visible", selector="#absent",
                              timeout_ms=20000, lease_id=l)
        return clock(), result
    with ThreadPoolExecutor(max_workers=2) as pool:
        monitoring = pool.submit(monitor)
        request = pool.submit(pending)
        time.sleep(0.15)
        assert not request.done() and not monitoring.done()
        start = asyncio.run(probe(victim, True))
        end, result = request.result(timeout=1)
        watch_end, observed = monitoring.result(timeout=1)
        event_ms = round((watch_end - start)*1000, 3)
        assert observed["error"]["message"] == "TARGET_CRASHED" and 0 <= event_ms <= 200, observed
        took = round((end - start) * 1000, 3)
        print("pending", took, result.get("error"), flush=True)
        assert result["error"]["message"] == "TARGET_CRASHED" and 0 <= took <= 200
    t = clock()
    err = c.raw("read", lease_id=l)["error"]["message"]
    immediate = ms(t)
    assert err == "TARGET_CRASHED" and immediate <= 200
    assert c.call("browser_status")["crashed_targets"] == 1
    assert b.item_value(c, survivor) == "retained"
    t = clock()
    assert c.call("navigate", action="reload", lease_id=l)["recovered"]
    b.wait(lambda: "Test Page" in b.content(c.call("read", lease_id=l))["text"])
    recovered = ms(t)
    assert c.call("browser_status")["crashed_targets"] == 0
    assert b.live()[0] == rec and b.item_value(c, survivor) == "retained"
    b.physical_close(c, l)
    stage("G6", network_ms=event_ms, pending_ms=took, read_ms=immediate, reload_ms=recovered, code=err,
          pid=rec["pid"], survivor=True)


def external(tab):
    assert asyncio.run(b.independent("Target.closeTarget", {"targetId": tab["target_id"]}))["success"]
    b.wait(lambda: tab["target_id"] not in {p["targetId"] for p in b.pages()})


def leases(c):
    checks = {}
    for key in ("clean", "dirty", "actual"):
        work = "probe:" + key
        tab = c.new("/cases" if key == "actual" else "/", work_key=work)
        l = tab["lease_id"]
        if key == "dirty":
            assert b.fill(c, l, "draft") == "draft"
        if key == "actual":
            job = dict(work_key=work, idempotency_key=hashlib.sha256(key.encode()).hexdigest())
            assert c.call("work_item", action="prepare", **job)["state"] == "PREPARED"
            observer = b.Client()
            with ThreadPoolExecutor(max_workers=1) as pool:
                req = pool.submit(observer.raw, "work_item", action="submit", lease_id=l,
                                  ref="#loss", endpoint=b.site+"/unknown", receipt_url=b.site+"/absent",
                                  expected_sha256="1"*64, **job)
                try:
                    b.wait(lambda: bool(cases.writes))
                    assert c.call("work_item", action="status", **job)["state"] == "SUBMITTING"
                    t = clock()
                    external(tab)
                finally:
                    cases.release_unknown.set()
                result = req.result(timeout=4)
                interrupted_ms = ms(t)
                assert "error" in result, result
            state = c.call("work_item", action="status", **job)["state"]
            assert state == "NEEDS_RECONCILIATION", state
        else:
            external(tab)
        if key == "clean":
            # The destruction notification alone must be enough without cleanup/open.
            b.wait(lambda: b.rows("SELECT state FROM leases WHERE lease_id='"+l+"'") == [("expired",)])
        new = c.new("/", work_key=work)
        assert not new["reused"] and new["target_id"] != tab["target_id"]
        if key == "actual":
            assert c.call("work_item", action="status", **job)["state"] == state
            assert c.call("workspace_cleanup", action="check")["preserved"]
            assert c.raw("tabs", action="close", lease_id=new["lease_id"])["error"]["message"] == "SUBMISSION_PRESERVED"
            external(new)
        old = b.rows("SELECT state,dirty_state FROM leases WHERE lease_id='"+l+"'")
        assert old == [("expired", "dirty" if key == "dirty" else "clean")], old
        checks[key] = old[0]
        report = c.call("workspace_cleanup", action="check")
        assert report["cleanupVerified"], report
    assert len(cases.writes) == 1
    stage("G2", expired=checks, conflicts=0, reopened=3, cleanupVerified=True,
          ledger=state, posts=len(cases.writes), interrupted_ms=interrupted_ms)


def urls(c):
    test = c.new("/@user?email=a@b.com")
    l = test["lease_id"]
    assert b.fill(c, l, "first") == "first"
    row = b.rows("SELECT last_safe_url FROM leases WHERE lease_id='"+l+"'")
    assert row == [(b.site+"/%40user?email=a%40b.com",)], row
    failed = c.raw("navigate", action="goto", url="http://127.0.0.1:1/", lease_id=l)
    assert failed["error"]["message"] == "NAVIGATION_FAILED", failed
    b.wait(lambda: asyncio.run(probe(test)).startswith("chrome-error://"))
    assert b.rows("SELECT last_safe_url FROM leases WHERE lease_id='"+l+"'") == [("about:blank",)]
    # An error document has no application controls. A request must reach
    # element resolution, not be rejected by stale lease bookkeeping.
    error_action = c.raw("act", kind="click", ref="#nonexistent", lease_id=l)
    assert error_action["error"]["message"] == "ELEMENT_NOT_FOUND", error_action
    assert c.call("navigate", action="goto", url=b.site+"/@again", lease_id=l)["navigated"]
    assert b.fill(c, l, "again") == "again"
    b.physical_close(c, l)
    stage("G3", error_action=error_action["error"]["message"], at_path=True, at_query=True, chrome_error=True, navigation_lease_errors=0)


def restart(c):
    before = b.live()[0]
    status = c.call("browser_status")
    old = b.broker
    b.broker = b.start([b.exe / "neo-broker.exe", *b.args, "--profile-dir", b.profile,
                        "--browser-exe", b.neo, "--upgrade"])
    assert old.wait(12) == 0
    t = clock()
    after = c.call("browser_status")
    elapsed = ms(t)
    assert after["pid"] == b.broker.pid and after["browser_attached"]
    assert after["browser_pid"] == before["pid"] and b.live()[0] == before
    assert status["browser_generation"] == after["browser_generation"]
    launches = (b.evidence/"events.log").read_bytes().count(b"dedicated browser pid=")
    assert launches == 1
    stage("G5", extra_launches=launches-1, first_status_ms=elapsed, pid=before["pid"], old=old.pid,
          new=b.broker.pid, attached=True, generation=after["browser_generation"])


def detach():
    config = b.root/"test.toml"
    config.write_text("".join(k+"="+json.dumps(str(v))+"\n" for k, v in
        dict(browser_exe=b.neo, profile_dir=b.root/"unused", state_dir=b.root/"smoke-state").items()))
    r = sp.run([b.exe/"neo-broker.exe","--config", config,"--smoke", b.root/"trial"],
        stdin=sp.DEVNULL, capture_output=True, timeout=45, creationflags=sp.CREATE_NO_WINDOW)
    assert r.returncode == 0 and b"SMOKE_OK" in r.stdout, r.stderr[-600:]
    matched = re.search(rb"DETACH_OK (\d+) (\d+)", r.stderr)
    assert matched, r.stderr[-600:]
    stage("detach", pid=int(matched[1]), recovery_us=int(matched[2]), session_replaced=True)


def run(c):
    status = c.call("browser_status")
    assert not status["browser_attached"] and not b.portfile.exists()
    assert status["detached_reason"] == "NO_ENDPOINT" and status["browser_pid"] is None
    survivor = b.Client(str(b.uuid.uuid4()))
    l = survivor.new()["lease_id"]
    assert b.fill(survivor, l, "retained") == "retained"
    crash_test(c, l)
    restart(c)
    urls(c)
    leases(c)
    assert b.item_value(survivor, l) == "retained"
    b.physical_close(survivor, l)
    detach()


if __name__ == "__main__":
    b.run, b.Handler, b.page = run, engine.Local, engine.page
    b.main()
