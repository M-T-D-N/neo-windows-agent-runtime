"""Windows counterexamples for the guarded engine. All endpoints are fixtures."""

import asyncio
import hashlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import browser as b
from browser import clock, content, ms, stage

stop = threading.Event()
writes = []
release_unknown = threading.Event()


def serve(handler):
    if handler.path != "/pending":
        return False
    handler.send_response(200)
    handler.send_header("Content-Type", "application/octet-stream")
    handler.send_header("Content-Disposition", 'attachment; filename="pending.bin"')
    handler.send_header("Content-Length", "1048576")
    handler.end_headers()
    handler.wfile.write(b"x" * 262144)
    handler.wfile.flush()
    print("pending-stream", flush=True)
    stop.wait(8)
    return True


def page():
    return (
        """<style>a::before{content:'prefix'} a::after{content:'suffix'}</style>
    <div id=lines>"""
        + "".join(f"<div>line {i}</div>" for i in range(300))
        + """</div>
    <button id=insert onclick="document.querySelector('#lines').insertAdjacentHTML('afterbegin','<div>top</div>')">insert</button>
    <button id=loss onclick="fetch('/unknown',{method:'POST',headers:{'Idempotency-Key':'e5c6fde86910ded72db5cc7afc32f850440d4ef7caa5dbb69f5bdc0d3e39cb3b'},body:'probe'}).catch(()=>{})">loss</button>
    <button disabled id=off>not clickable</button>
    <a id=link href=/pending download>split <span>inside</span> text</a>
    <input id=i><select id=pick><option>x</option><option>y</option></select>
    <p id=multi><b>A</b><b>B</b></p><button id=bad onclick="this.textContent='called'">ok</button>"""
    ).encode()


def plan(c):
    l = c.new()["lease_id"]
    steps = [
        {"op": "navigate", "action": "goto", "url": b.site + "/cases"},
        {"op": "type", "ref": "#i", "value": "test1"},
        {"op": "press", "ref": "#i", "value": "Backspace"},
        {"op": "select", "ref": "#pick", "value": "y"},
        {"op": "read", "require_nonempty": True},
        {"op": "snapshot", "mode": "full"},
    ]
    result = c.call("run_plan", lease_id=l, steps=steps)
    assert result["ok"] and result["completed_steps"] == 6, result
    assert b.item_value(c, l) == "test" and b.item_value(c, l, "#pick") == "y"
    assert "line 299" in content(result["results"][4])["text"]
    assert content(result["results"][5])["mode"] == "full"
    failure = c.raw(
        "run_plan",
        lease_id=l,
        steps=[
            {"op": "fill", "ref": "#i", "value": "diff"},
            {"op": "click", "ref": "#bad", "assert_url": "invalid"},
            {"op": "click", "ref": "#bad"},
        ],
    )["result"]
    rec = failure["structuredContent"]
    assert (
        failure["isError"]
        and rec["step_index"] == rec["completed_steps"] == 1
        and rec["code"] == "ASSERT_URL"
    )
    d = content(rec["snapshot_diff"])
    assert d["mode"] == "diff" and d["changed"] and b.item_value(c, l, "#bad") == "ok"
    stage(
        "plan_ops",
        steps=len(steps),
        isError=failure["isError"],
        diff_changes=len(d["changed"]),
        stopped_at=1,
    )
    return l


def ax(c, l, size):
    full = c.call("snapshot", lease_id=l)
    ids = [n["id"] for n in content(full)["ax"]]
    assert ids and len(set(ids)) == len(ids)
    c.call("act", lease_id=l, kind="click", ref="#insert")
    delta = c.call("diff", lease_id=l)
    d = content(delta)
    saved = 100 * (1 - size(delta) / size(full))
    stage(
        "top_line",
        full=size(full),
        repeated_ax=content(full)["ax_repeated_nodes"],
        shared_backend=content(full)["ax_shared_backend"],
        delta=size(delta),
        saved_pct=saved,
        added=len(d["added"]),
        changed=len(d["changed"]),
        removed=len(d["removed"]),
    )
    assert "top" in str(d) and saved >= 90
    assert content(c.call("diff", lease_id=l))["unchanged"]


def parallel(c, l):
    clients = [b.Client(str(uuid.uuid4())) for _ in range(3)]
    opts = {
        "lease_id": l,
        "row_selector": "#multi",
        "fields": {"values": "b"},
        "timeout_ms": 6000,
    }
    assert c.raw("extract_many", **opts)["error"]["message"] == "MULTIPLE_MATCHES"
    assert content(c.call("extract_many", **opts, match="first")["results"][0])[
        "rows"
    ] == [{"values": "A"}]

    def observe(peer, op):
        start = clock()
        if op == "wait_event":
            assert peer.call(
                op, lease_id=l, event="dom_stable", quiet_ms=600, timeout_ms=3000
            )["matched"]
        elif op == "extract_many":
            assert content(peer.call(op, **opts, match="all")["results"][0])[
                "rows"
            ] == [{"values": ["A", "B"]}]
        else:
            assert "line 299" in content(peer.call(op, lease_id=l))["text"]
        return start, clock()

    with ThreadPoolExecutor(4) as pool:
        waited = pool.submit(observe, c, "wait_event")
        threading.Event().wait(0.075)
        calls = [
            pool.submit(observe, peer, op)
            for peer, op in zip(
                clients, ["read", "snapshot", "extract_many"], strict=True
            )
        ]
        ranges = [f.result(5) for f in calls]
        start, end = waited.result(5)
    assert all(start < x < y < end for x, y in ranges), (start, end, ranges)
    stage(
        "parallel",
        reader_ms=[round(1000 * (y - x), 3) for x, y in ranges],
        wait_ms=round(1000 * (end - start), 3),
        modes=["one", "first", "all"],
    )


async def cancel(c, l):
    _, socket = b.live()
    async with (
        b.aiohttp.ClientSession(trust_env=False) as session,
        session.ws_connect(socket) as ws,
    ):
        await ws.send_json(
            {
                "method": "Browser.setDownloadBehavior",
                "params": {
                    "behavior": "allowAndName",
                    "eventsEnabled": True,
                    "downloadPath": str(b.profile / "neo-downloads"),
                },
                "id": 1,
            }
        )
        assert "result" in await ws.receive_json(timeout=3)
        future = asyncio.create_task(
            asyncio.to_thread(
                c.raw,
                "download",
                lease_id=l,
                ref="#link",
                url_contains="/pending",
                timeout_ms=6000,
            )
        )
        while True:
            if future.done():
                raise AssertionError(future.result())
            r = await ws.receive_json(timeout=5)
            print("download-observer", r.get("method"), flush=True)
            if (
                r.get("method") == "Browser.downloadWillBegin"
                and r["params"]["url"] == b.site + "/pending"
            ):
                start = clock()
                await ws.send_json(
                    {
                        "method": "Browser.cancelDownload",
                        "params": {"guid": r["params"]["guid"]},
                        "id": 2,
                    }
                )
                break
        msg = await future
        elapsed = ms(start)
        assert msg["error"]["message"] == "DOWNLOAD_CANCELED" and elapsed < 1000, (
            msg,
            elapsed,
        )
        stage(
            "canceled",
            code=msg["error"]["message"],
            elapsed_ms=elapsed,
            timeout_ms=6000,
        )


def barriers(c):
    for key, selector, expected in [
        ("missing", "#missing", "FAILED_SAFE"),
        ("disabled", "#off", "FAILED_SAFE"),
        ("actual", "#loss", "NEEDS_RECONCILIATION"),
    ]:
        job = {
            "work_key": "probe:" + key,
            "idempotency_key": hashlib.sha256(key.encode()).hexdigest(),
        }
        actual = key == "actual"
        if actual:
            c = b.Client(str(uuid.uuid4()))
        lease = c.new("/cases", tier="ephemeral" if actual else "durable", work_key=job["work_key"])
        l = lease["lease_id"]
        assert c.call("work_item", action="prepare", **job)["state"] == "PREPARED"
        args = {
            "lease_id": l,
            "ref": selector,
            "endpoint": b.site + "/unknown",
            "receipt_url": b.site + "/absent",
            "expected_sha256": "1" * 64,
            "action": "submit",
            **job,
        }
        if actual:
            observer = b.Client(c.task)
            other = observer.new()
            with ThreadPoolExecutor(max_workers=1) as pool:
                request = pool.submit(c.raw, "work_item", **args)
                try:
                    b.wait(lambda: bool(writes))
                    report = observer.call("workspace_cleanup", action="check")
                finally:
                    release_unknown.set()
                assert report["closed"] == 1 and not report["cleanupVerified"], report
                assert report["preserved"] == [{"lease_id": l, "reason": "SUBMITTING"}], report
                targets = {p["targetId"] for p in b.pages()}
                assert lease["target_id"] in targets and other["target_id"] not in targets
                err = request.result(timeout=35)["error"]["message"]
            for action in ("check", "finish"):
                report = observer.call("workspace_cleanup", action=action)
                assert not report["cleanupVerified"] and report["closed"] == 0
                assert report["preserved"] == [{"lease_id": l, "reason": expected}], report
                assert not report["eligible_ids"]
            assert observer.raw("tabs", action="close", lease_id=l)["error"]["message"] == "SUBMISSION_PRESERVED"
            assert lease["target_id"] in {p["targetId"] for p in b.pages()}
            stage("pending_cleanup", submitting_retained=True, uncertain_retained=True,
                  unrelated_closed=1, observed=["check", "finish", "tabs.close"])
        else:
            err = c.raw("work_item", **args)["error"]["message"]
        state = c.call("work_item", action="status", **job)["state"]
        assert state == expected == err, (key, state, err)
        count = len(writes)
        assert (count > 0) == (key == "actual")
        assert c.raw("work_item", **args)["error"]["message"] == "WORK_BARRIER_REJECTED"
        assert count == len(writes)
        stage("barrier_" + key, state=state, received=count, redispatched=False)
        c.close(l)


def run(c, size):
    l = plan(c)
    ax(c, l, size)
    parallel(c, l)
    try:
        asyncio.run(cancel(c, l))
    finally:
        stop.set()
    c.close(l)
    barriers(c)
