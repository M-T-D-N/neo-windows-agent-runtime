"""Chromium 158: user download destinations before, during and after MCP use."""
import json
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import browser as b
import v210_m2 as attachments

payload = b"local user download\r\n"
names = ["idle", "transfer", "event", "timeout", "cancel"]
destination = b.root / "user downloads"
managed = b.profile / "neo-downloads"


requested = threading.Event()
release = threading.Event()


class Local(attachments.Local):
    def do_GET(self):
        if self.path == "/attachment/late":
            requested.set()
            assert release.wait(5)
        if not self.path.startswith("/user/"):
            return super().do_GET()
        name = self.path.split("/")[-1]
        assert name in names
        self.send_response(200)
        self.send_header("Content-Disposition", f'attachment; filename="{name}.txt"')
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def page(path):
    if path == "/users":
        return "".join(f'<a id="{n}" href="/user/{n}" download>{n}</a><br>' for n in names).encode()
    if path == "/opener":
        return b"""<button id="go" onclick="window.open('/slow','_blank','popup,width=420,height=320')">new</button>"""
    if path == "/slow":
        return b"<script>location.replace('/attachment/late')</script>"
    return attachments.page(path)


def run(c):
    assert not b.live()
    destination.mkdir()
    profile = b.profile / "Default"
    profile.mkdir()
    (profile / "Preferences").write_text(
        json.dumps({"download": {"default_directory": str(destination),
                                 "directory_upgrade": True, "prompt_for_download": False}}),
        encoding="utf8",
    )
    tab = c.new("/users")["lease_id"]
    checked = []

    def user(name):
        # Ordinary trusted click. No transfer, wait_event or CDP download override.
        prior = set(managed.iterdir())
        assert c.call("act", lease_id=tab, kind="click", ref="#" + name)["dispatched"]
        path = destination / (name + ".txt")
        def committed():
            try:
                return path.read_bytes() == payload
            except (FileNotFoundError, PermissionError):
                return False  # Chromium is still completing the final rename.
        b.wait(committed)
        assert set(managed.iterdir()) == prior
        checked.append(path)
        print("user", name, "original name and path", flush=True)

    with b.Observe(b.live()[0]["pid"]) as obs:
        user("idle")
        b.stage("D1", filename=checked[0].name, managed_files=len(list(managed.iterdir())))
        lease = c.new("/attachments")["lease_id"]

        def transfer():
            result = c.call("transfer", action="download", lease_id=lease, ref="#normal")
            proof = b.content(result["file"])
            path = Path(proof["path"])
            assert path.parent.samefile(managed) and path.read_bytes() == attachments.payload
            assert Path(str(path) + ":neo-mcp-download").read_bytes().startswith(b"neo-v1:")

        transfer()
        user("transfer")
        opener = c.new("/opener")["lease_id"]
        other = b.Client()
        marker = b"download wait armed"
        trace = b.evidence / "events.log"
        count = trace.read_bytes().count(marker)
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(other.call, "wait_event", event="download_done",
                                  lease_id=opener, timeout_ms=8000, url_contains="/attachment/late")
            b.wait(lambda: trace.read_bytes().count(marker) > count)
            try:
                assert c.call("act", lease_id=opener, kind="click", ref="#go")["dispatched"]
                assert requested.wait(4) and not pending.done()
            finally:
                release.set()
            result = pending.result(timeout=8)
            assert result["matched"] and Path(b.content(result["file"])["path"]).read_bytes() == attachments.payload
        b.stage("delayed_popup", matched=True)
        attachments.downloads(c)
        user("event")
        b.stage("D2", transfer=True, popup=True, iframe=True, receipt=True)
        args = dict(event="download_done", url_contains="/not-issued", lease_id=tab)
        assert c.call("wait_event", timeout_ms=50, **args) == {"timed_out": True, "matched": False}
        user("timeout")

        # Disconnect a real waiting shim while another transfer uses the same
        # browser. Never terminate a process looked up by name or PID alone.
        waiter = b.Client()
        p = waiter.p
        rec, = [r for r in b.result["processes"] if r["pid"] == p.pid]
        marker = b"download wait armed"
        trace = b.evidence / "events.log"
        count = trace.read_bytes().count(marker)
        req = dict(jsonrpc="2.0", method="tools/call", id=77,
                   params=dict(name="wait_event", arguments=dict(timeout_ms=30000, **args)))
        p.stdin.write(json.dumps(req).encode() + b"\n")
        p.stdin.flush()
        b.wait(lambda: trace.read_bytes().count(marker) > count)
        transfer()
        assert p.poll() is None and rec == b.identity(p.pid) and rec["ppid"] == os.getpid()
        start = b.clock()
        p.terminate()
        p.wait(5)
        b.clients.remove(waiter)
        p.stdin.close()
        p.stdout.close()
        user("cancel")
        elapsed = b.ms(start)
        assert elapsed < 6000
    assert not obs.events and not obs.changes
    b.quit_browser()
    with closing(sqlite3.connect((profile / "History").as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT target_path,current_path,state FROM downloads").fetchall()
    for path in checked:
        assert any(Path(t) == path == Path(cur) and state == 1 for t, cur, state in rows), rows
    b.stage("D3", history=[p.name for p in checked], canceled_ms=elapsed,
            wait_timeout_ms=30000, foreground_events=obs.events)


if __name__ == "__main__":
    b.run, b.page, b.Handler = run, page, Local
    b.main()
