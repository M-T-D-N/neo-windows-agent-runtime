"""Phase 3. Standalone Windows exercise using the Phase 2 isolation/teardown contract."""

import hashlib
import json
import socket
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import browser as b
import cases
import transport
from browser import clock, content, ms, stage
from PIL import Image

original = b.page
payload = bytes(range(256)) * 1024
posts = {}
reads = {}
sentinel = []
arrivals = {}
commits = {}
commit_lock = threading.Lock()


class Local(b.Handler):
    def do_GET(self):
        if cases.serve(self):
            return
        if self.path != "/download":
            return super().do_GET()
        self.send_response(200)
        self.send_header("Connection", "close")
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", 'attachment; filename="fixture.bin"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        if self.path == "/unknown":
            cases.writes.append(
                len(self.rfile.read(int(self.headers["Content-Length"])))
            )
            cases.release_unknown.wait(8)
            self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        if not self.path.startswith("/save/"):
            return super().do_POST()
        key = self.path.split("/")[-1]
        data = self.rfile.read(int(self.headers["Content-Length"])).decode()
        receipt = json.loads(data)
        assert self.headers["Idempotency-Key"] == receipt["key"] == hashlib.sha256(key.encode()).hexdigest()
        with commit_lock:
            arrivals.setdefault(key, []).append(receipt["attempt"])
            # The browser/network may repeat a POST even after a single click.
            # Model an atomic origin-side idempotency constraint for this case.
            if key != "interim":
                if receipt["key"] not in commits:
                    commits[receipt["key"]] = receipt["body"]
                    posts.setdefault(key, []).append(receipt["body"])
                else:
                    assert commits[receipt["key"]] == receipt["body"]
            else:
                posts.setdefault(key, []).append(receipt["body"])
        if key in ("lost", "interim"):
            if key == "interim":
                # Send an informational response but lose the final response.
                # No server deduplication in this independent case.
                self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")

            print(
                "lost-http",
                key,
                len(arrivals[key]),
                receipt["attempt"],
                self.client_address,
                flush=True,
            )
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        self.send_response(201)
        self.send_header("Connection", "close")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", "0")
        self.end_headers()


def page(path):
    if path == "/cases":
        return cases.page()
    if path == "/absent":
        return b"{}"
    if path.startswith("/table"):
        rows = "".join(
            f"<div class=row id=r{i}><span class=id>{i}</span> <span class=title>文서 {i}</span></div>"
            for i in range(300)
        )
        return (
            rows
            + """<button id=edit onclick="document.querySelector('#r100 .title').textContent='updated';document.querySelector('#remove').remove();this.insertAdjacentHTML('afterend','<button id=insert>new</button>')">edit</button><button id=remove>old</button>"""
        ).encode()
    if path.startswith("/saved/"):
        key = path.split("/")[-1]
        reads[key] = reads.get(key, 0) + 1
        return posts[key][-1].encode()
    if path == "/sentinel":
        sentinel.append(True)
        return b"bad"
    if path == "/event":
        return b"ok"
    if path.startswith("/editor/"):
        return b"""<!doctype html><body>
    <input id=title><div id=host></div><img id=preview>
    <input type=password id=secret value=PRIVATE>
    <button id=show>preview</button><button id=save>save</button><div id=saved></div>
    <button id=bad onclick="this.textContent='sent';fetch('/sentinel')">untouched</button>
    <a href=/download download id=d>file</a>
    <button id=delay onclick="setTimeout(()=>document.querySelector('#d').click(),300)">delayed</button>
    <script>
    const key=location.pathname.split('/').pop(), $=s=>document.querySelector(s);
    const sh=$('#host').attachShadow({mode:'open'});
    sh.innerHTML='<input type=file id=file>';
    sh.querySelector('#file').onchange=async e=>{
      const file=e.target.files[0];$('#preview').src=URL.createObjectURL(file);
      await fetch('/upload?draft=1',{method:'POST',body:file});
    };
    $('#show').onclick=()=>setTimeout(async()=>{
        await fetch('/event');$('#show').insertAdjacentHTML('afterend','<b id=ready>ready</b>')
    },250);
    let attempt=0;
    $('#save').onclick=async()=>{
        const digest=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(key));
        const id=[...new Uint8Array(digest)].map(b=>b.toString(16).padStart(2,'0')).join('');
        const r=await fetch('/save/'+key,{method:'POST',headers:{'Idempotency-Key':id},body:JSON.stringify({attempt:++attempt,key:id,body:$('#title').value})}).catch(()=>({ok:key==='lost'||key==='interim'}));
        if(r.ok)$('#saved').textContent=await (await fetch('/saved/'+key,{cache:'no-store'})).text()
    };
    </script></body>"""
    return original(path)


def timing(c):
    t = []
    pipe = []
    wall = []
    for _ in range(1000):
        start = clock()
        r = c.raw("tabs", action="list")["result"]
        wall.append(ms(start))
        pipe.append(r["_meta"]["shim_broker_us"])
        t.append(r["structuredContent"]["twin_us"])
    p95 = lambda seq: sorted(seq)[949]
    stage(
        20,
        samples=len(t),
        twin_p95_us=p95(t),
        shim_broker_p95_us=p95(pipe),
        client_p95_ms=p95(wall),
        max_us=[max(t), max(pipe)],
        twin_us=t,
        shim_us=pipe,
    )
    assert p95(t) < 100 and p95(pipe) < 1000


def rows(v):
    return [row for x in v["results"] for row in content(x)["rows"]]


def size(v):
    return len(json.dumps(v, separators=(",", ":"), ensure_ascii=False).encode())


def extract(c, first):
    l = first["lease_id"]
    opts = {"fields": {"id": ".id", "title": ".title"}}
    expected = [{"id": str(i), "title": f"文서 {i}"} for i in range(300)]
    pairs = []
    for _ in range(5):
        start = clock()
        single = [
            rows(c.call("extract_many", lease_id=l, row_selector=f"#r{i}", **opts))[0]
            for i in range(300)
        ]
        single_ms = ms(start)
        start = clock()
        batch = rows(c.call("extract_many", lease_id=l, row_selector=".row", **opts))
        batch_ms = ms(start)
        assert single == batch == expected, (single[:2], batch[:2])
        pairs.append((single_ms, batch_ms))
    single_ms, batch_ms = sorted(pairs, key=lambda v: v[0] / v[1])[2]
    tabs = [first] + [c.new(f"/table/{i}") for i in range(1, 8)]
    targets = [{"target_id": t["target_id"]} for t in tabs]
    peer = b.Client(str(uuid.uuid4()), "agy")
    start = clock()
    many = peer.call("observe_many", targets=targets, row_selector=".row", **opts)
    multi_ms = ms(start)
    assert rows(many) == expected * 8 and len(many["results"]) == 8
    assert (
        rows(
            peer.call(
                "extract_many",
                targets=targets,
                row_selector=".row",
                dedupe_by="id",
                **opts,
            )
        )
        == expected
    )
    assert (
        rows(
            peer.call(
                "grep", lease_id=l, row_selector=".row", contains="文서 299", **opts
            )
        )
        == expected[-1:]
    )
    for args, code in [
        ({"targets": targets + [targets[0]]}, "TARGET_COUNT"),
        ({"targets": [targets[0], {"lease_id": l}]}, "DUPLICATE_TARGET"),
        ({"lease_id": l, "max_bytes": 20}, "BYTE_BUDGET"),
    ]:
        assert (
            c.raw("extract_many", row_selector=".row", **opts, **args)["error"][
                "message"
            ]
            == code
        )
    for tab in tabs[1:]:
        c.close(tab["lease_id"])
    frame = c.new("/root")["lease_id"]
    assert rows(
        peer.call(
            "extract_many",
            lease_id=frame,
            frame_path=[0],
            row_selector="#shadow >>> #btn",
        )
    ) == [{"text": "0"}]
    c.close(frame)
    stage(
        21,
        pairs_ms=pairs,
        baseline_ms=single_ms,
        batch_ms=batch_ms,
        speedup=single_ms / batch_ms,
        parallel_ms=multi_ms,
        parallel_rows=2400,
        tabs=8,
        rows=len(batch),
        missing=0,
        duplicates=0,
        deduped=300,
        oopif_shadow=True,
    )
    assert batch_ms < 500 and single_ms >= batch_ms * 100


def snapshots(c, l):
    full = c.call("snapshot", lease_id=l, mode="full")
    assert content(full)["ax"]
    assert content(c.call("diff", lease_id=l))["unchanged"]
    c.call("act", lease_id=l, kind="click", ref="#edit")
    delta = c.call("snapshot", lease_id=l, mode="diff")
    d = content(delta)
    assert d["added"] and d["removed"] and d["changed"] and "updated" in str(d)
    assert content(c.call("diff", lease_id=l))["unchanged"]
    c.call("navigate", lease_id=l, action="reload")
    assert content(c.call("diff", lease_id=l))["mode"] == "full"
    savings = 100 * (1 - size(delta) / size(full))
    stage(
        "diff",
        full=size(full),
        delta=size(delta),
        saved_pct=savings,
        added=len(d["added"]),
        removed=len(d["removed"]),
        changed=len(d["changed"]),
        unchanged=True,
        loader_fallback=True,
    )
    assert savings >= 80


def upload():
    return {
        "ref": "#host >>> #file",
        "path": str(b.root / "test.png"),
        "endpoint": b.site + "/upload?draft=1",
        "image_count": 1,
    }


def events(c):
    l = c.new("/editor/events")["lease_id"]
    assert rows(c.call("extract_many", lease_id=l, row_selector="#secret")) == [
        {"text": "[masked]"}
    ]
    c.call("act", lease_id=l, kind="click", ref="#show")
    visible = c.call(
        "wait_until", event="selector_visible", lease_id=l, selector="#ready"
    )
    stable = c.call("wait", lease_id=l, event="dom_stable", quiet_ms=40)
    c.call("act", lease_id=l, kind="click", ref="#show")
    network = c.call(
        "wait_event",
        event="network_match",
        lease_id=l,
        url_contains="/event",
        status_min=200,
        status_max=200,
    )
    assert network["status"] == 200
    d = c.call("download", lease_id=l, ref="#d", url_contains="/download")
    assert all(
        v["matched"] and not v["timed_out"] for v in [visible, network, stable, d]
    )
    f = content(d["file"])
    path = Path(f["path"])
    assert (
        any(p.samefile(b.root) for p in path.resolve(strict=True).parents)
        and path.read_bytes() == payload
    ), f
    assert (
        f["bytes"] == len(payload)
        and f["sha256"] == hashlib.sha256(payload).hexdigest()
    )
    c.call("act", lease_id=l, kind="click", ref="#delay")
    direct = c.call(
        "wait_event",
        lease_id=l,
        event="download_done",
        url_contains="/download",
        timeout_ms=4000,
    )
    assert direct["matched"]
    second = content(direct["file"])
    assert second["path"] != f["path"] and second["sha256"] == f["sha256"]
    assert direct["seq"] > d["seq"]
    too_large = c.raw(
        "download", lease_id=l, ref="#d", url_contains="/download", max_bytes=1024
    )
    assert too_large["error"]["message"] == "DOWNLOAD_TOO_LARGE", too_large
    for event in ["selector_visible", "network_match", "dom_stable", "download_done"]:
        assert c.call(
            "wait_event",
            event=event,
            lease_id=l,
            selector=".missing",
            url_contains="/absent",
            timeout_ms=40,
            quiet_ms=300,
        ) == {"matched": False, "timed_out": True}
    stage(
        "events",
        visible=visible,
        network=network,
        stable=stable,
        download=f,
        direct_download=second,
        seq=[d["seq"], direct["seq"]],
        cap_error=too_large["error"]["message"],
        timeouts=4,
        masked=True,
    )
    with b.Observe(b.live()[0]["pid"]) as obs:
        res = content(c.call("upload", lease_id=l, **upload()))
    assert (
        res["http"] == 201
        and res["image"]["width"] == 9
        and b.uploads == [(b.root / "test.png").stat().st_size]
        and not obs.dialogs
    )
    stage(
        "shadow", width=res["image"]["width"], status=res["http"], dialogs=obs.dialogs
    )
    r = c.raw(
        "run_plan",
        lease_id=l,
        steps=[
            {"op": "fill", "ref": "#title", "value": "kept"},
            {"op": "click", "ref": "#bad", "assert_selector": "#missing"},
            {"op": "click", "ref": "#bad"},
        ],
    )["result"]
    err = r["structuredContent"]
    assert (
        r["isError"]
        and err["code"] == "ASSERT_SELECTOR"
        and err["step_index"] == err["completed_steps"] == 1
    ), err
    assert (
        rows(c.call("extract_many", lease_id=l, row_selector="#bad"))
        == [{"text": "untouched"}]
        and not sentinel
    )
    assert b.item_value(c, l, "#title") == "kept"
    stage(
        "fail_fast",
        step=err["step_index"],
        completed=err["completed_steps"],
        snapshot_diff=content(err["snapshot_diff"]),
        sentinel=len(sentinel),
    )
    c.close(l)


def workflow(c, plan):
    key = "plan" if plan else "individual"
    job = {
        "work_key": "editor:" + key,
        "idempotency_key": hashlib.sha256(key.encode()).hexdigest(),
    }
    l = c.new("/editor/" + key, tier="durable", work_key=job["work_key"])["lease_id"]
    title = "문서 日本語 " + key
    send = dict(
        **job,
        ref="#save",
        endpoint=b.site + "/save/" + key,
        readback_selector="#saved",
        expected_sha256=hashlib.sha256(title.encode()).hexdigest(),
    )
    steps = [
        {
            "op": "assert",
            "assert_url": b.site + "/editor/" + key,
            "assert_selector": "#title",
            "assert_no_dialog": True,
        },
        {"op": "wait", "event": "selector_visible", "selector": "#title"},
        {"op": "fill", "ref": "#title", "value": title},
        dict(op="upload", **upload()),
        {"op": "click", "ref": "#show"},
        {
            "op": "verify_net",
            "url_contains": "/event",
            "status_min": 200,
            "status_max": 200,
        },
        {"op": "assert", "assert_selector": "#ready"},
        dict(op="work_submit", **send),
        {"op": "wait", "event": "dom_stable", "quiet_ms": 50},
        {"op": "extract", "row_selector": "#saved"},
    ]
    count = 0

    def call(n, **kw):
        nonlocal count
        count += 1
        return c.call(n, **kw)

    start = clock()
    assert call("work_item", action="prepare", **job)["state"] == "PREPARED"
    if plan:
        r = call("run_plan", lease_id=l, steps=steps)
        assert r["ok"] and r["completed_steps"] == 10, r
        receipt = content(r["results"][7])
        final = content(r["results"][-1])["rows"]
    else:
        assert rows(call("extract_many", lease_id=l, row_selector="#title")) == [
            {"text": ""}
        ]
        assert call(
            "wait_event", lease_id=l, event="selector_visible", selector="#title"
        )["matched"]
        call("act", kind="fill", lease_id=l, ref="#title", value=title)
        call("transfer", lease_id=l, action="upload", **upload())
        call("act", kind="click", lease_id=l, ref="#show")
        assert call(
            "wait_event",
            lease_id=l,
            event="network_match",
            url_contains="/event",
            status_min=200,
            status_max=200,
        )["matched"]
        assert rows(call("extract_many", lease_id=l, row_selector="#ready")) == [
            {"text": "ready"}
        ]
        receipt = content(call("work_item", lease_id=l, action="submit", **send))
        assert call("wait_event", lease_id=l, event="dom_stable", quiet_ms=50)[
            "matched"
        ]
        final = rows(call("extract_many", lease_id=l, row_selector="#saved"))
    elapsed = ms(start)
    assert (
        receipt["state"] == "VERIFIED"
        and receipt["dispatched"]
        and final == [{"text": title}]
    )
    assert not content(c.call("work_item", lease_id=l, action="submit", **send))[
        "dispatched"
    ]
    assert posts[key] == [title] and reads[key] == 1
    c.close(l)
    return {
        "elapsed_ms": elapsed,
        "roundtrips": count,
        "posts": len(posts[key]),
        "get": reads[key],
        "state": receipt["state"],
    }


def concurrent_loss(c, key):
    # Both shims are allowed to submit. The second must see the durable receipt.
    job = {
        "work_key": "editor:" + key,
        "idempotency_key": hashlib.sha256(key.encode()).hexdigest(),
    }
    l = c.new("/editor/" + key, tier="durable", work_key=job["work_key"])["lease_id"]
    title = "reconcile draft"
    assert b.fill(c, l, title, "#title") == title
    assert c.call("work_item", action="prepare", **job)["state"] == "PREPARED"
    item = {
        "op": "work_submit",
        "ref": "#save",
        "endpoint": b.site + "/save/" + key,
        "readback_selector": "#saved",
        "expected_sha256": hashlib.sha256(title.encode()).hexdigest(),
        **job,
    }
    agy = b.Client(c.task, "agy")
    barrier = threading.Barrier(2)

    def submit(peer):
        barrier.wait(5)
        r = peer.call("run_plan", lease_id=l, steps=[item])
        assert r["ok"], r
        return content(r["results"][0])

    with ThreadPoolExecutor(2) as pool:
        receipts = list(pool.map(submit, [c, agy]))
    print("lost-receipts", receipts, flush=True)
    assert posts[key] == [title] and reads[key] == 1, (posts, reads)
    assert set(arrivals[key]) == {1}
    assert all(r["state"] == "VERIFIED" for r in receipts)
    assert sum(r["dispatched"] for r in receipts) == 1 and any(
        r.get("reconciled") for r in receipts
    )
    assert len({r["object"] for r in receipts}) == 1
    stage(
        "concurrent_dom_" + key,
        clients=2,
        same_authorized_task=True,
        zero_response_bytes=key == "lost",
        origin_idempotency=key == "lost",
        attempts=arrivals[key],
        raw_http=len(arrivals[key]),
        posts=len(posts[key]),
        readbacks=reads[key],
        receipts=receipts,
    )
    c.close(l)


def run(c):
    transport.launch()
    Image.new("RGB", (9, 7), "#4daeda").save(b.root / "test.png")
    first = c.new("/table/0")
    b.track(b.live()[0]["pid"])
    timing(c)
    extract(c, first)
    snapshots(c, first["lease_id"])
    c.close(first["lease_id"])
    events(c)
    baseline = workflow(c, False)
    macro = workflow(c, True)
    concurrent_loss(c, "lost")
    concurrent_loss(c, "interim")
    cases.run(c, size)
    transport.replace_forms(c)
    transport.guarded(c)
    transport.compare(c)
    stage(22, individual=baseline, plan=macro, steps=10)
    assert macro["roundtrips"] <= 2 and macro["elapsed_ms"] < 2000


if __name__ == "__main__":
    b.run = run
    b.page = page
    b.Handler = Local
    b.main()
    transport.correlate()
