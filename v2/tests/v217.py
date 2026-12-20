"""Windows cold launches on an isolated desktop with private profiles only."""

import collections
import ctypes as ct
import json
import os
import subprocess as sp
import sys
import threading
from ctypes import wintypes as wt

import browser as b
import psutil

if not __debug__:
    raise RuntimeError("assertions required")


class Births:
    """Observe job process-start notifications, including short-lived helpers."""

    def __init__(self):
        k = self.k = ct.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = k.CreateIoCompletionPort.restype = wt.HANDLE
        self.job = wt.HANDLE(k.CreateJobObjectW(None, None))
        self.port = wt.HANDLE(k.CreateIoCompletionPort(wt.HANDLE(-1), None, 0, 1))
        assert self.job and self.port
        association = (wt.HANDLE * 2)(1, self.port.value)
        assert k.SetInformationJobObject(
            self.job, 7, association, ct.sizeof(association)
        )
        # No termination policy. The job contains only this test and its children.
        assert k.AssignProcessToJobObject(self.job, wt.HANDLE(-1)), ct.get_last_error()
        self.started = {}
        self.done = threading.Event()
        self.worker = threading.Thread(target=self.record, daemon=True)
        self.worker.start()

    def record(self):
        message, key, pid = wt.DWORD(), ct.c_size_t(), ct.c_size_t()
        while self.k.GetQueuedCompletionStatus(
            self.port, ct.byref(message), ct.byref(key), ct.byref(pid), -1
        ):
            if not key.value:
                self.done.set()
                return
            if message.value == 6:  # JOB_OBJECT_MSG_NEW_PROCESS
                self.started[pid.value] = psutil.Process(pid.value).name().lower()

    def finish(self):
        assert self.k.PostQueuedCompletionStatus(self.port, 0, 0, None)
        self.worker.join(5)
        assert self.done.is_set()
        assert self.k.CloseHandle(self.port) and self.k.CloseHandle(self.job)
        return collections.Counter(self.started.values())


def cold_launch(mode):
    assert mode in ("broker", "ps51", "ps7")
    sid = (
        sp.check_output(
            ["whoami.exe", "/user", "/fo", "csv", "/nh"],
            creationflags=sp.CREATE_NO_WINDOW,
        )
        .split(b",")[-1]
        .strip(b'"\r\n')
        .decode("ascii")
    )
    assert sid.startswith("S-1-")
    # A private SID-scoped pipe exercises the non-test configuration branch.
    pipe = "neo-broker-" + sid + "-" + b.key
    config = b.root / "config.toml"
    settings = {
        "browser_exe": str(b.neo),
        "profile_dir": str(b.profile),
        "state_dir": str(b.root / "state"),
        "allowed_publishers": ["Felafax, Inc."],
        "pipe_name": pipe,
    }
    config.write_text(
        "".join(k + " = " + json.dumps(v) + "\n" for k, v in settings.items()),
        encoding="utf8",
    )
    b.args = ["--config", str(config)]
    home = b.root / "test-caller"
    home.mkdir()
    os.environ.update(HOME=str(home), USERPROFILE=str(home))
    monitor = Births()
    broker = None
    try:
        if mode == "broker":
            broker = b.start([b.exe / "neo-broker.exe", *b.args])
            b.wait(
                lambda: b.ct.windll.kernel32.WaitNamedPipeW("\\\\.\\pipe\\" + pipe, 10)
            )
            client = b.Client()
            assert client.new("")["lease_id"]
        else:
            host = "powershell.exe" if mode == "ps51" else "pwsh.exe"
            launch = b.start(
                [
                    host,
                    "-NoProfile",
                    "-NonInteractive",
                    "-File",
                    "distribution/open-neo.ps1",
                    "-Config",
                    config,
                ]
            )
            assert launch.wait(25) == 0
        rec, _ = b.wait(b.live, 12)
        assert rec["cmdline"].count("--disable-browseros-server") == 1
        assert not (b.profile / "fixture-home").exists()
        assert rec["ppid"] == (broker or launch).pid
        start = b.clock()
        process = psutil.Process(rec["pid"])
        # Dedicated observation interval covering deferred server startup.
        try:
            process.wait(timeout=30)
        except psutil.TimeoutExpired:
            pass
        assert b.live()[0] == rec and b.pages()
        elapsed = b.ms(start)
    finally:
        try:
            b.quit_browser()
        finally:
            for client in b.clients:
                client.stop()
            if broker is not None and broker.poll() is None:
                assert b.admin().returncode == 0 and broker.wait(10) == 0
            counts = monitor.finish()
    assert monitor.started[rec["pid"]] == "chrome.exe" and counts["chrome.exe"] > 1
    assert not counts["browseros-claw-server.exe"], counts
    assert not list(b.root.rglob(".browserclaw/harness-integrations/skills.json"))
    b.result["completed"] = True
    b.stage(
        "cold_launch",
        mode=mode,
        chrome=rec["pid"],
        births=counts,
        observed_ms=elapsed,
        claw_starts=counts["browseros-claw-server.exe"],
        registries=0,
    )


if __name__ == "__main__":
    print("fixture", b.key, flush=True)
    with (b.root / "events.log").open("wb") as b.log:
        cold_launch(sys.argv[2])
