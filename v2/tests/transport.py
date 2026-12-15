"""Isolated Chromium NetLog correlation. Retain only counters for our loopback paths."""

import hashlib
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
            "--no-startup-window",
        ]
    )
    assert b.wait(b.live)[0]["pid"] == proc.pid


class Connection(b.Handler):
    protocol_version = "HTTP/1.1"

    def do_OPTIONS(self):
        if self.path != "/guard":
            return super().do_OPTIONS()
        self.send_response(204)
        self.send_header("Neo-Idempotency","atomic-v1")
        self.end_headers()

    def do_GET(self):
        if self.path == "/receipt":
            body=json.dumps(self.server.commit).encode()
            self.send_response(200)
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/guarded":
            raw="""<input id=attempt value=0><button id=go>go</button>
            <script>go.onclick=async()=>{
              attempt.value=Number(attempt.value)+1;
              await (await fetch('/warm',{cache:'no-store'})).text();
              try{await fetch('/guard',{method:'POST',headers:{'Idempotency-Key':'KEY'},body:'same'})}catch{}
            }</script>"""
            body=raw.replace("KEY",self.server.key).encode()
            self.send_response(200)
            self.send_header("Content-Type","text/html")
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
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
        if self.path == "/guard":
            value=self.rfile.read(int(self.headers["Content-Length"])).decode()
            key=self.headers.get("Idempotency-Key")
            with self.server.lock:
                self.server.stats["posts"].append(self.client_address[1])
                if key != self.server.key or value != "same":
                    self.send_error(409)
                    return
                if not self.server.commit:
                    self.server.commit.update(key=key,body=value,object_id="obj")
                    self.server.stats["effects"]+=1
            self.close_connection=True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        assert self.path == "/drop/" + str(self.server.server_port)
        assert self.rfile.read(int(self.headers["Content-Length"])) == b"test"
        self.server.stats["posts"].append(self.client_address[1])
        self.close_connection = True
        self.connection.shutdown(socket.SHUT_RDWR)


class ReplaceForm(b.Handler):
    # Only the ephemeral test database. Hold the writer after OPTIONS until
    # Fetch is armed and form B has replaced A. No fixture code in the broker.
    def do_OPTIONS(self):
        import sqlite3
        assert self.path == "/send"
        lock = sqlite3.connect(b.db)
        try:
            lock.execute("BEGIN IMMEDIATE")
            self.send_response(204)
            self.send_header("Neo-Idempotency", "atomic-v1")
            self.end_headers()
            self.wfile.flush()
            self.server.authorized.set()
            self.server.replaced.wait(4)
        finally:
            lock.rollback()
            lock.close()

    def do_GET(self):
        html = ""
        if self.path == "/armed":
            self.server.authorized.wait(4)
        elif self.path == "/ready":
            self.server.replaced.set()
        elif self.path in ("/a", "/b"):
            html = """<input id=attempt value=0><button id=go>send</button>
            <script>go.onclick=()=>{attempt.value=+attempt.value+1;
              fetch('/send',{method:'POST',headers:{'Idempotency-Key':'KEY'},body:location.pathname})};
            </script>""".replace("KEY", self.server.key)
            if self.path == "/a":
                # Intercepted GET fails only after the real Fetch.enable.
                html += """<script>fetch('/armed').then(async()=>{
                  for(let i=0;i<150;i++){
                    try{await fetch('/send',{cache:'no-store'})}
                    catch{location.replace('/b');return}
                    await new Promise(r=>setTimeout(r,10))
                  }
                })</script>"""
            else:
                html += "<script>fetch('/ready')</script>"
        data = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        self.server.posts.append(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(201)
        self.end_headers()


def replace_forms(c):
    for kind in ("work_item", "run_plan"):
        with b.Server(("127.0.0.1", 0), ReplaceForm) as server:
            server.authorized = threading.Event()
            server.replaced = threading.Event()
            server.key = hashlib.sha256(("replace:" + kind).encode()).hexdigest()
            server.posts = []
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                job = dict(work_key="replace:" + kind, idempotency_key=server.key)
                lease = c.call("tabs", action="open", url=base + "/a",
                               work_key=job["work_key"], tier="durable")["lease_id"]
                c.call("work_item", action="prepare", **job)
                args = dict(**job, ref="#go", endpoint=base + "/send",
                            receipt_url=base + "/receipt",
                            expected_sha256=hashlib.sha256(b"/a").hexdigest())
                if kind == "work_item":
                    reply = c.raw(kind, action="submit", lease_id=lease, **args)
                    code = reply.get("error", {}).get("message")
                else:
                    reply = c.raw(kind, lease_id=lease, steps=[dict(op="work_submit", **args)])
                    assert reply["result"]["isError"]
                    code = reply["result"]["structuredContent"]["code"]
                assert server.replaced.is_set() and code == "DOCUMENT_CHANGED", (code, server.posts)
                state = c.call("work_item", action="status", **job)["state"]
                assert state == "FAILED_SAFE", state
                assert b.item_value(c, lease, "#attempt") == "0" and not server.posts
                b.stage("replacement_" + kind, after_fetch_enabled=True, form_b_loaded=True,
                        clicks=0, posts=len(server.posts), code=code, state=state)
                c.close(lease)
            finally:
                server.shutdown()


def guarded(c):
    with b.Server(("127.0.0.1",0),Connection) as server:
        server.mode="keep-alive"
        server.key=hashlib.sha256(b"guard").hexdigest()
        server.stats={"mode":"guarded","posts":[],"effects":0}
        server.commit={}
        server.lock=threading.Lock()
        threading.Thread(target=server.serve_forever,daemon=True).start()
        base=f"http://127.0.0.1:{server.server_port}"
        try:
            for kind in ("unsupported","wrong","guard"):
                key=hashlib.sha256(kind.encode()).hexdigest()
                job=dict(work_key="once:"+kind,idempotency_key=key)
                lease=c.call("tabs", action="open",url=base+"/guarded",work_key=job["work_key"],tier="durable")["lease_id"]
                c.call("work_item",action="prepare",**job)
                opts=dict(**job,action="submit",lease_id=lease,ref="#go",
                          endpoint=base+("/unsupported" if kind=="unsupported" else "/guard"),
                          receipt_url=base+"/receipt",expected_sha256=hashlib.sha256(b"same").hexdigest())
                response=c.raw("work_item",**opts)
                if kind=="guard":
                    r=b.content(response["result"]["structuredContent"])
                    assert r["state"]=="VERIFIED" and r["dispatched"] and r["reconciled"]
                    assert not b.content(c.call("work_item",**opts))["dispatched"]
                    assert b.item_value(c,lease,"#attempt")=="1"
                    assert server.stats["effects"]==1 and len(server.stats["posts"])>=1
                    requests[base+"/guard"]=server.stats
                    c.close(lease)
                else:
                    expected="ORIGIN_IDEMPOTENCY_REQUIRED" if kind=="unsupported" else "NEEDS_RECONCILIATION"
                    assert response["error"]["message"]==expected,response
                    assert not server.stats["posts"] and not server.commit
                    if kind=="unsupported":
                        assert b.item_value(c,lease,"#attempt")=="0"
                        c.close(lease)
                    else:
                        assert c.call("work_item",action="status",**job)["state"]==expected
            b.stage("guarded",unsupported_clicks=0,wrong_key_posts=0,
                    clicks=1,wire_posts=len(server.stats["posts"]),effects=server.stats["effects"])
        finally:
            server.shutdown()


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
