"""Benchmark the installed v2 build against an isolated local fixture."""

import json
import threading
import uuid
from pathlib import Path

import browser as b
import engine as e
import psutil

if not __debug__:
    raise RuntimeError("assertions required")

report = {"fixture": b.key, "samples": 100, "clients": 10}
clock, ms = b.clock, b.ms
fixture = b.root / "test.png"
expected = [{"id": str(i), "title": f"文서 {i}"} for i in range(300)]


def measured(fn, n):
    samples = []
    for _ in range(n):
        t = clock()
        fn()
        samples.append(ms(t))
    return {"ms": samples, "p95_ms": sorted(samples)[(n * 95 + 99) // 100 - 1]}


def private_clients(pids, broker_pid):
    # A Windows virtualenv launcher can retain a separate Python worker.
    groups = []
    for pid in pids:
        members = [pid] + [
            p.pid
            for p in psutil.Process(pid).children(recursive=True)
            if p.pid != broker_pid and p.name().lower() in ("python.exe", "pythonw.exe")
        ]
        groups.append(sum(private(members)))
    return groups


def private(pids):
    return [psutil.Process(i).memory_info().private for i in pids]


events = []


class Local(e.Local):
    def send_response(self, code, message=None):
        if self.path == "/event":
            events.append(code)
        return super().send_response(code, message)


def confirm():
    assert events == [200]
    events.clear()
    assert (
        e.posts == {"plan": ["문서 日本語 plan"]}
        and e.reads == {"plan": 1}
        and b.uploads == [fixture.stat().st_size]
    )


def modern():
    stats = report["modern"] = {}
    config = b.root / "v2.toml"
    config.write_text(
        "\n".join(
            k + " = " + json.dumps(str(v), ensure_ascii=False)
            for k, v in {
                "browser_exe": b.neo,
                "profile_dir": b.profile,
                "state_dir": b.root,
                "pipe_name": b.name,
            }.items()
        ),
        encoding="utf8",
    )
    b.args = ["--config", str(config)]

    def rpc(c, method):
        c.p.stdin.write(
            json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}
            ).encode()
            + b"\n"
        )
        c.p.stdin.flush()
        return json.loads(c.p.stdout.readline())["result"]

    try:
        clients = []
        for _ in range(10):
            t = clock()
            c = b.Client(str(uuid.uuid4()))
            assert rpc(c, "initialize")["serverInfo"]["version"] == "2.1.1"
            assert len(rpc(c, "tools/list")["tools"]) >= 25
            stats.setdefault("initialize_ms", []).append(ms(t))
            clients.append(c)
        broker = psutil.Process(clients[0].p.pid).children()[0]
        assert Path(b.track(broker.pid)["exe"]) == b.exe / "neo-broker.exe"
        stats["client_private"] = private_clients(
            [c.p.pid for c in clients], broker.pid
        )
        stats["server_private"] = private([broker.pid])[0]
        c = clients[0]
        t = clock()
        c.call("tabs", action="list")
        stats["launch_ms"] = ms(t)
        stats["first_list_ms"] = 0.0
        b.track(b.live()[0]["pid"])
        lease = c.new("/table/0")["lease_id"]
        stats["list"] = measured(lambda: c.call("tabs", action="list"), 100)

        def batch():
            assert (
                e.rows(
                    c.call(
                        "extract_many",
                        lease_id=lease,
                        row_selector=".row",
                        fields={"id": ".id", "title": ".title"},
                    )
                )
                == expected
            )

        stats["batch"] = measured(batch, 5)
        stats["workflow"] = e.workflow(c, True)
        confirm()
        stats["check"] = measured(
            lambda: rpc(clients[-1], "session.drain_and_cleanup"), 5
        )
        stats["hook_process"] = measured(clients[-1].hook, 5)
        c.close(lease)
    finally:
        try:
            b.quit_browser()
        finally:
            for c in b.clients:
                c.stop()
            assert b.admin().returncode == 0
            stats["shutdown"] = True


if __name__ == "__main__":
    print("fixture", b.key, flush=True)
    b.page = e.page
    e.Image.new("RGB", (9, 7), "#4daeda").save(fixture)
    with (
        b.Server(("127.0.0.1", 0), Local) as server,
        (b.root / "benchmark.log").open("wb") as b.log,
    ):
        b.site = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            modern()
            s = report["modern"]
            s["cold_ms"] = round(
                s["launch_ms"] + s["initialize_ms"][0] + s["first_list_ms"], 3
            )
            report["passed"] = True
        finally:
            server.shutdown()
            (b.root / "bench.json").write_text(
                json.dumps(report, indent=2), encoding="utf8"
            )
