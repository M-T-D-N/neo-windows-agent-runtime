"""Isolated Chromium NetLog correlation. Retain only counters for our loopback paths."""

import json
import socket
import threading

import browser as b

trace = b.root / "browser" / "trial-netlog.json"
requests = {}


def launch():
    # The test broker has prepared the empty, dedicated profile already.
    assert b.wait((b.profile / ".neo-v2-isolated").is_file) and not b.portfile.exists()
    proc = b.start(
        [
            b.neo,
            "--user-data-dir=" + str(b.profile),
            "--log-net-log=" + str(trace),
            "--remote-debugging-port=0",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-background-networking",
            "--disable-updates",
            "--site-per-process",
            "--start-minimized",
            "about:blank",
        ]
    )
    assert b.wait(b.live)[0]["pid"] == proc.pid


class Connection(b.Handler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path == "/probe":
            body = b"""<button id=go>go</button><script>
            document.querySelector('#go').onclick=async()=>{
              await (await fetch('/warm',{cache:'no-store'})).text();
              try{await fetch('/drop/'+location.port,{method:'POST',body:'test'})}catch{}
              document.body.insertAdjacentHTML('beforeend','<b id=done>ok</b>')
            }</script>"""
        else:
            body = b"warm"
        warm = self.path == "/warm"
        if warm:
            self.server.stats["warm"] = self.client_address[1]
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "text/html")
        self.send_header("Connection", self.server.mode if warm else "close")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        assert self.path == "/drop/" + str(self.server.server_port)
        assert self.rfile.read(int(self.headers["Content-Length"])) == b"test"
        self.server.stats["posts"].append(self.client_address[1])
        self.close_connection = True
        self.connection.shutdown(socket.SHUT_RDWR)


def compare(c):
    for mode in ["close", "keep-alive"]:
        with b.Server(("127.0.0.1", 0), Connection) as server:
            server.mode = mode
            server.stats = {"mode": mode, "posts": []}
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                l = c.call("tabs", action="open", url=base + "/probe")["lease_id"]
                c.call("act", kind="click", lease_id=l, ref="#go")
                assert c.call(
                    "wait_event", event="selector_visible", lease_id=l, selector="#done"
                )["matched"]
                requests[base + "/drop/" + str(server.server_port)] = server.stats
                c.close(l)
            finally:
                server.shutdown()
            stats = server.stats
            stats["reused"] = stats["warm"] == stats["posts"][0]
            print("http-test", stats, flush=True)
    requests[b.site + "/save/lost"] = {"mode": "editor"}


def correlate():
    raw = json.loads(trace.read_text(encoding="utf8"))
    names = {v: k for k, v in raw["constants"]["logEventTypes"].items()}
    by_id = {}
    for e in raw["events"]:
        p = e.get("params", {})
        url = p.get("url", "")
        if (
            url in requests
            and names[e["type"]] == "URL_REQUEST_START_JOB"
            and p.get("method") == "POST"
        ):
            by_id[e["source"]["id"]] = requests[url]
    for i, v in by_id.items():
        v.setdefault("jobs", []).append(i)
        v.setdefault("events", [])
    for e in raw["events"]:
        sid = e["source"]["id"]
        if sid not in by_id:
            continue
        name = names[e["type"]]
        if name.startswith(
            ("HTTP_TRANSACTION", "HTTP_STREAM", "URL_REQUEST", "SOCKET_")
        ):
            p = e.get("params", {})
            by_id[sid]["events"].append(
                [
                    name,
                    e["phase"],
                    {
                        k: p[k]
                        for k in (
                            "net_error",
                            "error",
                            "reason",
                            "connection_reused",
                            "is_reused",
                            "source_dependency",
                        )
                        if k in p
                    },
                ]
            )
    links = {}
    sockets = {}
    for e in raw["events"]:
        dep = e.get("params", {}).get("source_dependency", {}).get("id")
        kind = names[e["type"]]
        sid = e["source"]["id"]
        if kind == "HTTP_STREAM_REQUEST_BOUND_TO_JOB" and sid in by_id:
            links.setdefault(sid, []).append(dep)
        if kind == "SOCKET_POOL_BOUND_TO_SOCKET":
            sockets[sid] = dep
    for sid, rec in by_id.items():
        start = next(
            int(e["time"])
            for e in raw["events"]
            if e["source"]["id"] == sid and names[e["type"]] == "URL_REQUEST_START_JOB"
        )
        rec["sockets"] = []
        for job in links[sid]:
            socket_id = sockets[job]
            chain = [
                (int(e["time"]), names[e["type"]], e["phase"], e.get("params", {}))
                for e in raw["events"]
                if e["source"]["id"] == socket_id
            ]
            opened = next(
                t for t, k, phase, p in chain if k == "TCP_CONNECT" and phase == 2
            )
            rec["sockets"].append(
                {
                    "socket_id": socket_id,
                    "connected_before_post_ms": start - opened,
                    "previous_sends": sum(
                        1
                        for t, k, _, _ in chain
                        if t < start and k == "SOCKET_BYTES_SENT"
                    ),
                    "sent_bytes": [
                        p["byte_count"]
                        for t, k, _, p in chain
                        if t >= start and k == "SOCKET_BYTES_SENT"
                    ],
                }
            )
        rec["restart_errors"] = [
            p["net_error"]
            for k, _, p in rec["events"]
            if k == "HTTP_TRANSACTION_RESTART_AFTER_ERROR"
        ]
        rec["body_sends"] = sum(
            k == "HTTP_TRANSACTION_SEND_REQUEST_BODY" for k, _, _ in rec["events"]
        )
        print("trace", rec["mode"], rec["restart_errors"], rec["sockets"], flush=True)
    b.stage("transport", records=list(requests.values()))
    for v in requests.values():
        assert len(v["jobs"]) == 1
        count = (
            len(v["posts"])
            if "posts" in v
            else b.out["concurrent_dom_lost"]["raw_http"]
        )
        assert v["body_sends"] == count == 1 + len(v["restart_errors"])
        if v["mode"] == "keep-alive":
            assert v["reused"] and count == 2 and v["sockets"][0]["previous_sends"] > 0
        elif v["mode"] == "close":
            assert not v["reused"] and count == 1


if __name__ == "__main__":

    def probe(c):
        launch()
        compare(c)
        del requests[b.site + "/save/lost"]

    b.run = probe
    b.main()
    correlate()
