"""Hardening trials. Only the signed, isolated browser from browser.py."""

import asyncio
import base64
import hashlib
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import browser as b
import v212
import v213
import v214
import v215


def page(path):
    if path == "/stream":
        return b"""<!doctype html><main></main><script>
        const list=document.querySelector("main"),start=performance.now();
        const sampler=setInterval(()=>{
            const now=performance.now()-start;
            const row=document.createElement("div");
            row.className="sample";
            row.textContent=JSON.stringify([list.childElementCount,now,performance.memory.usedJSHeapSize]);
            list.appendChild(row);
            if(now>=200 && !list.id)list.id="sampling";
            if(now>=60000){clearInterval(sampler);list.id="complete";}
        },100);</script>"""
    if path.startswith("/pixels/"):
        height = int(path.rsplit("/", 1)[1])
        return b"""<!doctype html><style>*{margin:0;overflow:hidden}canvas{display:block;width:100vw;height:auto}</style>
        <canvas width="4000" height="HEIGHT"></canvas><script>
        (()=>{
        const ctx=document.querySelector('canvas').getContext('2d',{alpha:false});
        const img=ctx.createImageData(4000,HEIGHT);let n=42;
        for(let i=0;i<img.data.length;i+=4){
            n^=n<<13;n^=n>>>17;n^=n<<5;
            img.data[i]=n&255; img.data[i+1]=(n>>>8)&255; img.data[i+2]=(n>>>16)&255;img.data[i+3]=255;
        }
        ctx.putImageData(img,0,0)})()</script>""".replace(b"HEIGHT", str(height).encode())
    if path == "/peer":
        return b"""<input id=i value=alive><button id=go onclick="document.body.insertAdjacentHTML('beforeend','<div id=done>done</div>')">go</button>"""
    return v214.page(path)


async def large(c, peer, fmt, height):
    oversized = height > 4000
    tab = c.new(f"/pixels/{height}")
    rec, url = b.live()
    assert b.identity(rec["pid"]) == rec
    async with (
        b.aiohttp.ClientSession(trust_env=False) as http,
        http.ws_connect(url, max_msg_size=96 << 20) as ws,
    ):
        seq = 0

        async def call(method, params, sid=None):
            nonlocal seq
            seq += 1
            await ws.send_json(
                dict(
                    id=seq,
                    method=method,
                    params=params,
                    **({"sessionId": sid} if sid else {}),
                )
            )
            while True:
                msg = await ws.receive_json(timeout=25)
                if msg.get("id") == seq:
                    assert "result" in msg, msg.get("error")
                    return msg["result"]

        sid = (
            await call(
                "Target.attachToTarget", {"targetId": tab["target_id"], "flatten": True}
            )
        )["sessionId"]
        if fmt == "screenshot":
            await call(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": 4000,
                    "height": height,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
                sid,
            )
        reference = None
        if oversized:
            # Size the exact same fixture via an independent session: the
            # runtime must stop reading a large stream before EOF.
            if fmt == "pdf":
                handle = (
                    await call(
                        "Page.printToPDF", {"transferMode": "ReturnAsStream"}, sid
                    )
                )["stream"]
                reference = 0
                try:
                    while True:
                        chunk = await call(
                            "IO.read", {"handle": handle, "size": 1048576}, sid
                        )
                        reference += len(base64.b64decode(chunk["data"]))
                        if chunk["eof"]:
                            break
                finally:
                    await call("IO.close", {"handle": handle}, sid)
            else:
                png = await call("Page.captureScreenshot", {}, sid)
                reference = len(base64.b64decode(png["data"]))
                del png
            print("reference", fmt, reference, flush=True)
            assert reference > 52_000_000, reference
        folder = b.evidence / "captures"
        folder.mkdir(exist_ok=True)
        dest = folder / (str(height) + (".png" if fmt == "screenshot" else ".pdf"))
        before = set(folder.iterdir())
        lease = peer["lease_id"]
        other = b.Client()
        observer = b.Client()
        generation = c.call("browser_status")["browser_generation"]
        with ThreadPoolExecutor(2) as pool:
            waiting = pool.submit(
                observer.call,
                "wait_event",
                lease_id=lease,
                event="selector_visible",
                selector="#done",
                timeout_ms=30000,
            )
            start = b.clock()
            job = pool.submit(
                c.raw, "capture", lease_id=tab["lease_id"], format=fmt, path=str(dest)
            )
            reads = 0
            while not job.done():
                assert b.item_value(other, lease) == "alive"
                reads += 1
            r = job.result()
            elapsed = b.ms(start)
            assert reads and not waiting.done()
            v213.click(other, peer, "#go")
            assert waiting.result(timeout=5)["matched"]
        assert c.call("browser_status")["browser_generation"] == generation
        assert b.item_value(c, lease) == "alive"
        info = {
            "format": fmt,
            "concurrent_reads": reads,
            "capture_ms": elapsed,
            "same_session_wait": True,
        }
        if oversized:
            v213.failed(r, "CAPTURE_TOO_LARGE")
            assert set(folder.iterdir()) == before
            info.update(reference=reference, error=r["error"]["message"], remaining=0)
        else:
            data = b.content(v212.data(r))
            raw = dest.read_bytes()
            if fmt == "screenshot":
                import struct

                assert struct.unpack(">II", raw[16:24]) == (4000, height)
            print("size", fmt, len(raw), flush=True)
            assert raw.startswith(b"%PDF" if fmt == "pdf" else b"\x89PNG")
            assert 45_000_000 <= len(raw) == data["bytes"] <= 49_000_000, data["bytes"]
            assert hashlib.sha256(raw).hexdigest() == data["sha256"]
            assert set(folder.iterdir()) == before | {dest}
            b.fixture.retain_capture(dest)
            info.update(bytes=len(raw), sha256=data["sha256"])
        # Release the fixture's full-size backing store before restoring
        # device metrics or destroying its target. Never mutate a user page.
        released = await call("Runtime.evaluate", {
            "expression": "(()=>{const c=document.querySelector('canvas');"
                          "c.width=c.height=0;return c.width+c.height})()",
            "returnByValue": True,
        }, sid)
        assert released["result"]["value"] == 0
        info["canvas_released"] = True
        if fmt == "screenshot":
            metrics = (await call("Page.getLayoutMetrics", {}, sid))[
                "cssLayoutViewport"
            ]
            assert (metrics["clientWidth"], metrics["clientHeight"]) == (4000, height)
            await call("Emulation.clearDeviceMetricsOverride", {}, sid)
            info["preserved_viewport"] = True
        await call("Target.detachFromTarget", {"sessionId": sid})
        b.stage("G6_" + fmt + ("_over" if oversized else "_saved"), **info)
    assert c.close(tab["lease_id"])["closed"]


def captures(c):
    for fmt in ("pdf", "screenshot"):
        for height in (3900, 4500):
            peer = c.new("/peer")
            asyncio.run(large(c, peer, fmt, height))
            assert c.close(peer["lease_id"])["closed"]


def dialogs(c):
    c.new("", tier="durable")
    tab = c.new("/controls")
    timings = []
    pending = 0
    for i in range(50):
        case = asyncio.run(
            v214.manual(
                c, tab, ["confirm", "confirm", "prompt", "alert"][i % 4], bool(i % 2)
            )
        )
        assert b.item_value(c, tab["lease_id"]) == str(i + 1)
        pending += int(case["caller_reply_outstanding_at_ack"])
        expected = ["false", "true", "null", "undefined"][i % 4]
        assert b.item_value(c, tab["lease_id"], "#out") == expected
        timings.append(case["immediate_ms"])
        print("immediate", i + 1, timings[-1], flush=True)
    b.stage("G2", confirmed=len(timings), ms=timings, outstanding_at_ack=pending)
    assert c.close(tab["lease_id"])["closed"]


def release(c):
    other = b.Client(str(uuid.uuid4()))
    target = v215.external(c, b.site + "/peer")
    tab = v215.claim(c, target, tier="ephemeral", work_key="user")
    assert tab["dirty"] == "unknown" and v213.state(tab) == ("active", "unknown")
    assert c.call("workspace_cleanup", action="check")["closed"] == 0
    assert v213.physical(tab) == b.site + "/peer"
    lease = tab["lease_id"]
    v213.failed(other.raw("tabs", action="release", lease_id=lease), "LEASE_NOT_FOUND")
    v213.failed(
        c.raw("tabs", action="release", lease_id=lease, force=True), "INVALID_PARAMS"
    )
    v213.failed(
        c.raw("tabs", action="release", lease_id=lease, dialog_policy=v213.LEAVE),
        "INVALID_DIALOG_POLICY",
    )
    returned = c.call("tabs", action="release", lease_id=lease)
    assert returned["released"] and v213.state(tab) == ("released", "unknown")
    assert v213.listed(c)[target]["ownership"] == "unmanaged"
    v213.failed(
        c.raw("act", lease_id=lease, kind="fill", ref="#i", value="blocked"),
        "LEASE_NOT_FOUND",
    )
    again = v215.claim(other, target, work_key="user")
    assert not again["reused"] and again["lease_id"] != lease
    assert b.item_value(other, again["lease_id"]) == "alive"
    assert other.close(again["lease_id"])["closed"]
    parent = c.new("/root", tier="durable")
    early = 0
    for _ in range(25):
        v213.click(c, parent, "#spawn")
        popup = v213.popup_event(c, parent["target_id"])
        assert c.call("tabs", action="release", lease_id=popup["lease_id"])["released"]
        child = popup["target_id"]
        listed = v213.listed(c)[child]
        assert listed["ownership"] == "unmanaged"
        early += listed["url"] == "about:blank"
        new = v215.claim(other, child)
        assert new["target_id"] == child and new["dirty"] == "unknown"
        assert other.close(new["lease_id"])["closed"]
    assert c.close(parent["lease_id"])["closed"]
    b.stage(
        "G11_release",
        initial="unknown",
        auto_closed=0,
        returned=True,
        foreign_reclaim=True,
        popup_claims=25,
        early_listings=early,
        popup=True,
    )


def overload(c):
    sh = v212.Shared()
    tab = c.new("/peer")

    def wait():
        return sh.send(
            "wait_event",
            task_id=c.task,
            event="selector_visible",
            lease_id=tab["lease_id"],
            selector="#done",
            timeout_ms=20000,
        )

    ids = {wait() for _ in range(63)}
    t = b.clock()
    fast = sh.send("tabs", task_id=c.task, action="list")
    end, resp = sh.responses.get(timeout=3)
    ms = round(1000 * (end - t), 3)
    assert resp["id"] == fast and v212.data(resp)["tabs"] and ms < 500, ms
    ids.add(wait())
    t = b.clock()
    rejected = sh.send("browser_status", task_id=c.task)
    end, resp = sh.responses.get(timeout=2)
    delay = round((end - t) * 1000, 3)
    assert resp["id"] == rejected and delay < 500
    v212.rejected(resp, -32009, "SHIM_OVERLOADED")
    v213.click(c, tab, "#go")
    while ids:
        _, resp = sh.responses.get(timeout=5)
        ids.remove(resp["id"])
        assert v212.data(resp)["matched"]
    assert sh.call("browser_status", task_id=c.task)["pid"] == b.broker.pid
    assert c.close(tab["lease_id"])["closed"]
    b.stage(
        "G11_overload",
        completed=64,
        fast_ms=ms,
        overload_ms=delay,
        error=-32009,
        recovered=True,
    )


def restart(c):
    a = c.new("/peer", tier="ephemeral")
    d = c.new("/peer", tier="durable")
    before = c.call("browser_status")
    b.restart(c, True)
    after = c.call("browser_status")
    assert before["browser_generation"] + 1 == after["browser_generation"]
    assert v213.state(a)[0] == "expired" and v213.state(d)[0] == "parked"
    tab = c.new("/peer")
    assert b.fill(c, tab["lease_id"], "recovered") == "recovered"
    assert c.close(tab["lease_id"])["closed"]
    b.stage(
        "G12",
        old=before["browser_generation"],
        new=after["browser_generation"],
        ephemeral="expired",
        durable="parked",
        readback=True,
    )


def drain(c):
    """One minute of live browser timing samples. No broker test delay."""
    import json

    old = b.broker
    observer = b.Client()
    other = b.Client(str(uuid.uuid4()))
    cleanup = other.new("/peer")
    hook_target = other.new("/peer", tier="durable")
    source = c.new("/stream")
    # The stream is populated at 10Hz in the page and the last sample
    # commits the batch. The server must drain a real pending CDP evaluation.
    log = b.evidence / "events.log"
    with ThreadPoolExecutor(2) as pool:
        ready = observer.call(
            "wait_event",
            lease_id=source["lease_id"],
            event="selector_visible",
            selector="#sampling",
            timeout_ms=3000,
        )
        assert ready["matched"]
        start = b.clock()
        job = pool.submit(
            c.call,
            "extract_many",
            lease_id=source["lease_id"],
            row_selector="#complete .sample",
            timeout_ms=60000,
            require_nonempty=True,
        )
        b.wait(lambda: b"stream extract admitted" in log.read_bytes())
        assert not job.done()
        b.broker = b.start(
            [
                b.exe / "neo-broker.exe",
                *b.args,
                "--profile-dir",
                b.profile,
                "--browser-exe",
                b.neo,
                "--upgrade",
            ]
        )
        b.wait(lambda: f"drain started pid={old.pid}".encode() in log.read_bytes())
        assert not job.done()
        t = b.clock()
        check = other.call("workspace_cleanup", action="check")
        duration = b.ms(t)
        assert duration < 5000 and check["cleanupVerified"] and check["closed"] == 1
        assert v213.physical(cleanup) is None
        t = b.clock()
        hook = other.hook()
        hook_ms = b.ms(t)
        assert hook_ms < 5000 and hook["cleanupVerified"] and hook["closed"] == 0
        assert old.poll() is None and not job.done() and v213.physical(hook_target)
        print("during drain", duration, hook_ms, flush=True)
        rows = b.content(job.result(timeout=62)["results"][0])["rows"]
        elapsed = b.ms(start)
        samples = [json.loads(r["text"]) for r in rows]
        print("stream ms", elapsed, len(samples), samples[-1], flush=True)
        assert (
            len(samples) >= 550 and samples[-1][1] >= 60000 and 59000 <= elapsed < 61000
        )
        assert old.wait(6) == 0
        resumed = c.call("browser_status")
        assert (
            resumed["pid"] == b.broker.pid
            and resumed["browser_generation"] == source["browser_generation"]
        )
        assert v213.listed(c)[source["target_id"]]["lease_id"] == source["lease_id"]
    b.stage(
        "G5",
        extract_ms=elapsed,
        sample_span_ms=samples[-1][1],
        samples=len(rows),
        timeout_ms=60000,
        check_ms=duration,
        hook_ms=hook_ms,
        old=old.pid,
        new=b.broker.pid,
        continued=True,
    )
    assert c.close(source["lease_id"])["closed"]
    assert other.close(hook_target["lease_id"])["closed"]


def seed_v5():
    b.db.parent.mkdir()
    src = Path(__file__).resolve().parents[1] / "crates/neo-store/src"
    with closing(sqlite3.connect(b.db)) as db:
        for file in ("schema.sql", "guards.sql"):
            db.executescript((src / file).read_text(encoding="utf8"))
        db.executescript("""
          ALTER TABLE leases ADD COLUMN label TEXT;
          CREATE TABLE forced_closures(lease_id TEXT PRIMARY KEY REFERENCES leases(lease_id),target_id TEXT NOT NULL,browser_generation INTEGER NOT NULL,confirmed_ms INTEGER NOT NULL);
          INSERT INTO leases VALUES('C','T','durable',NULL,'C',1,'about:blank','dirty','closed',1,unixepoch()*1000,'확인');
          INSERT INTO leases VALUES('X','T','durable',NULL,'X',1,'about:blank','dirty','closed',1,unixepoch('now','-31 days')*1000,'old');
          INSERT INTO forced_closures VALUES('C','C',1,3),('X','X',1,4);
          INSERT INTO idempotency_ledger VALUES(lower(hex(zeroblob(32))),'W','T','PREPARED',NULL,NULL,NULL,'{}',1);
          PRAGMA user_version=5;""")


def history(c):
    assert b.rows("PRAGMA user_version") == [(6,)]
    assert b.rows("SELECT lease_id,label FROM leases WHERE task_id='T'") == [
        ("C", "확인")
    ]
    assert b.rows(
        "SELECT * FROM forced_closures WHERE lease_id IN ('C','X') ORDER BY 1"
    ) == [("C", "C", 1, 3), ("X", "X", 1, 4)]
    assert b.rows("SELECT state FROM idempotency_ledger WHERE work_key='W'") == [
        ("PREPARED",)
    ]
    tab = c.new("/peer", tier="durable", work_key="pending")
    with closing(sqlite3.connect(b.db)) as db:
        db.execute(
            "INSERT INTO idempotency_ledger VALUES(lower(hex(randomblob(32))),'pending',?,'PREPARED',NULL,NULL,NULL,'{}',1)",
            (c.task,),
        )
        for state in ("SUBMITTING", "NEEDS_RECONCILIATION"):
            db.execute(
                "UPDATE idempotency_ledger SET state=? WHERE work_key='pending'",
                (state,),
            )
            db.commit()
            v213.failed(
                c.raw("tabs", action="release", lease_id=tab["lease_id"]),
                "SUBMISSION_PRESERVED",
            )
            assert v213.state(tab)[0] == "active" and v213.physical(tab)
    b.stage("G12_history", schema=6, pruned=1, receipts=2, ledger=True, blocked=2)


def run(c):
    dialogs(c)
    release(c)
    overload(c)
    record = b.live()[0]
    assert record == b.identity(record["pid"])
    import ctypes as ct

    k = ct.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ct.c_void_p
    h = ct.c_void_p(k.OpenProcess(0x1000, False, record["pid"]))
    assert h.value
    try:
        captures(c)
        drain(c)
    finally:
        code = ct.c_ulong()
        try:
            assert k.GetExitCodeProcess(h, ct.byref(code))
            b.stage("browser_liveness", pid=record["pid"], exit_code=code.value)
        finally:
            k.CloseHandle(h)
    assert code.value == 259
    restart(c)
    history(c)


if __name__ == "__main__":
    b.page = page
    b.run = run
    b.main(setup=seed_v5)
