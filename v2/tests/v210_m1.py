"""Neo 2.1 M1. Only harness-owned loopback targets, pipes and throwaway profiles."""
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
import subprocess as sp
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import browser as b
import lifecycle
import m1

original = b.page
release_resource = threading.Event()


class Local(b.Handler):
    def do_GET(self):
        if self.path == "/start":
            self.send_response(302)
            self.send_header("Location", "/hop")
            self.end_headers()
        elif self.path == "/stall":
            release_resource.wait(60)
        else:
            super().do_GET()


def page(path):
    if path == "/open":
        return b"""<button id=go onclick="window.open('/popup');fetch('/signal')">Open</button>"""
    if path == "/popup":
        return b"<script>window.close()</script>"
    if path == "/hop":
        return b"<script>location.replace('/final?keep=1&token=masked#frag')</script>"
    if path.startswith("/pending"):
        return b"<main>pending</main><img src=/stall>"
    return original(path)


def waits(c, lease, target):
    a, d = b.Client(), b.Client()
    with ThreadPoolExecutor(2) as pool:
        popup = pool.submit(a.call, "wait_event", event="popup_opened",
                            lease_id=lease, timeout_ms=10000)
        network = pool.submit(d.call, "wait_event", event="network_match",
                              lease_id=lease, url_contains="/signal", timeout_ms=10000)
        threading.Event().wait(.25)
        assert not popup.done() and not network.done()
        t = b.clock()
        result = c.call("act", lease_id=lease, kind="click", ref="#go")
        click = b.ms(t)
        child = popup.result(timeout=2)
        elapsed = b.ms(t)
        assert child["matched"] and child["opener_id"] == target
        assert network.result(timeout=2)["matched"]
        assert click <= 500 and result["dispatched"], (click, result)
        assert c.call("wait_event", event="target_closed", target_id=child["target_id"],
                      timeout_ms=3000)["closed"]
        observer = pool.submit(a.raw, "wait_event", event="selector_visible",
                               selector="#absent", lease_id=lease, timeout_ms=10000)
        threading.Event().wait(.2)
        assert not observer.done()
        t = b.clock()
        assert b.content(c.call("capture", lease_id=lease, format="screenshot"))["bytes"] > 0
        capture = b.ms(t)
        assert not observer.done()
        t = b.clock()
        assert c.call("navigate", lease_id=lease, action="goto", url=b.site + "/")["navigated"]
        nav = b.ms(t)
        assert max(capture, nav) < 2000
        # A new document invalidates the pending isolated-world observer.
        assert "error" in observer.result(timeout=3)
        b.stage("H4", click_ms=click, popup_ms=elapsed, network=True,
                capture_ms=capture, navigate_ms=nav)


def navigate(c, lease):
    times = {}
    try:
        for path, options, expected in [
            ("/start", {}, "/final?keep=1"),
            ("/pending?code=masked&keep=1", {"wait_until": "domcontentloaded"}, "/pending?keep=1"),
        ]:
            t = b.clock()
            v = c.call("navigate", action="goto", url=b.site + path, lease_id=lease, **options)
            times[path] = b.ms(t)
            assert v["navigated"] and v["final_url"] == b.site + expected, v
            assert b.rows(f"SELECT last_safe_url FROM leases WHERE lease_id='{lease}'") == [(b.site + expected,)]
        assert "error" in c.raw("navigate", action="reload", wait_until="bad", lease_id=lease)
        b.stage("H5", times_ms=times, sanitized=2, timeouts=0)
    finally:
        release_resource.set()


def seed():
    src = Path(__file__).resolve().parents[1] / "crates/neo-store/src"
    b.db.parent.mkdir()
    with closing(sqlite3.connect(b.db)) as conn, conn:
        for name in ("schema.sql", "guards.sql"):
            conn.executescript((src / name).read_text(encoding="utf8"))
        conn.execute("PRAGMA user_version=4")
        conn.executemany("INSERT INTO leases VALUES(?, 'prior','durable',NULL,?,1,'about:blank','dirty','parked',1,2)",
                         [(str(i), str(i)) for i in range(12)])
        return conn.execute("SELECT * FROM leases ORDER BY lease_id").fetchall()


def leases(c):
    assert b.rows("PRAGMA user_version") == [(6,)]
    upgraded = b.rows("SELECT * FROM leases WHERE task_id='prior' ORDER BY lease_id")
    assert upgraded == [(*r, None) for r in legacy]
    before = {p["targetId"] for p in b.pages()}
    for bad in ["x" * 181, "bad\nlabel"]:
        assert "error" in c.raw("tabs", action="open", label=bad)
    for _ in range(2):
        r = c.raw("tabs", action="open", url="http://127.0.0.1:1/", work_key="k")
        assert "error" in r and "CONFLICT" not in str(r), r
        assert not b.rows("SELECT 1 FROM leases WHERE state='active' AND work_key='k'")
        assert {p["targetId"] for p in b.pages()} == before
    label = "시험" * 90
    t = c.new("/", work_key="k", label=label)
    assert not t["reused"]
    m1.restart(c)
    restored = {row["lease_id"]: row["label"] for row in c.call("tabs", action="list", scope="mine")["tabs"]}
    assert restored[t["lease_id"]] == label and restored[opener["lease_id"]] == "M1"
    b.stage("H7", migrated=len(upgraded), labels=2, failed_opens=2, ghosts=0, conflicts=0)


def launcher():
    config = b.root / "launcher.toml"
    config.write_text("".join(k + "=" + json.dumps(v) + "\n" for k, v in dict(
        browser_exe=str(b.neo), profile_dir=str(b.profile), state_dir=str(b.root),
        allowed_publishers=["Felafax, Inc."]).items()), encoding="utf8")
    targets = {p["targetId"] for p in b.pages()}
    proc = b.live()[0]
    for ps in ("powershell.exe", "pwsh.exe"):
        r = sp.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    "distribution/open-neo.ps1", "-Config", config],
                   capture_output=True, timeout=25, creationflags=sp.CREATE_NO_WINDOW)
        assert r.returncode == 0 and b"Existing Neo window restored" in r.stdout, (r.stdout, r.stderr)
        assert b.live()[0] == proc and {p["targetId"] for p in b.pages()} == targets
    b.stage("H9_launcher", restores=2, extra_tabs=0, pid=proc["pid"])


def peers():
    root = b.exe.parent
    good = root / "2.0.5"
    cases = [good, root / "2.0", root / "latest", b.root / "outside/agent/2.0.5"]
    for path in cases:
        path.mkdir(parents=True)
        shutil.copyfile(b.exe / "neo-shim.exe", path / "neo-shim.exe")
    request = json.dumps({"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                          "params": {"name": "browser_status", "arguments": {}}}).encode() + b"\n"
    for path in [*cases, good]:
        proc = b.start([path / "neo-shim.exe", *b.args, "--task-id", b.task])
        data = json.loads(proc.communicate(request, timeout=10)[0])
        assert proc.returncode == 0
        if path == good:
            assert data["result"]["structuredContent"]["pid"] == b.broker.pid
        else:
            assert data["error"]["message"] == "BROKER_UNAVAILABLE", data
    b.stage("H10", accepted=2, rejected=3, shim_build="2.1.10", shim_folder="2.0.5")


def keepalive():
    os.environ["NEO_KEEPALIVE_TRIAL"] = "1"
    try:
        lifecycle.script_popups()
    finally:
        os.environ.pop("NEO_KEEPALIVE_TRIAL")
    proof = (b.evidence / "popup-test.log").read_bytes()
    m = re.search(rb"KEEPALIVE_OK (\d+) (\d+)", proof)
    assert m and 9000 <= int(m[1]) <= 27000 and int(m[2]) > int(m[1]), proof[-800:]
    b.stage("H9_keepalive", lost_ms=int(m[1]), reattached_ms=int(m[2]),
            recovery_ms=int(m[2]) - int(m[1]))


def run(c):
    global opener
    peers()
    opener = c.new("/open", label="M1")
    waits(c, opener["lease_id"], opener["target_id"])
    navigate(c, opener["lease_id"])
    leases(c)
    launcher()
    keepalive()


if __name__ == "__main__":
    binaries = b.root / "agent/2.1.10"
    binaries.mkdir(parents=True)
    for name in ("neo-shim.exe", "neo-broker.exe"):
        shutil.copyfile(b.exe / name, binaries / name)
    b.exe = binaries
    legacy = seed()
    b.run, b.Handler, b.page = run, Local, page
    b.main()
