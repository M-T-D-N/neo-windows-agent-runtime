"""2.1.1 regression tests on the signed browser, random profile and loopback only."""

import asyncio
import base64
import hashlib
import json
import os
import subprocess
from pathlib import Path

import browser as b
from lifecycle import one_entry, script_popups

original = b.page


def page(path):
    if path == "/scope":
        return b"""<main>outside<button id=outer>outer</button></main>
        <section id=scope>inside<button id=inside>click</button><div id=host></div></section>
        <script>host.attachShadow({mode:'open'}).innerHTML=
        '<article class=nest>shadow<input class=item><button class=item>go</button></article>'</script>"""
    if path == "/large":
        return (
            ("<button>" + "a" * 480 + "</button>") * 380
            + '<div id="late">late text<input id="last" value="'
            + "b" * 2000
            + '"></div>'
        ).encode()
    if path == "/options":
        return b"""<input id=events><select id=s>
        <option value=x>First</option><option value=y>   Label   </option>
        <option value=Label2>By value</option><option value=wrong>Label2</option>
        <option value=a>Twice</option><option value=b>Twice</option>
        <option disabled value=locked>Locked</option>
        <optgroup disabled><option value=hidden>Hidden</option></optgroup></select>
        <script>for (const k of ['input','change'])document.addEventListener(k,e=>{events.value+=k+','})</script>"""
    if path == "/two":
        return b"""<button id=push onclick="history.pushState({},'', '/spa')">push</button>
        <a href="#anchor" id=hash>anchor</a>"""
    if path in ("/one", "/spa"):
        return path.encode()
    if path == "/upload-next":
        return b"""<form method=post enctype="multipart/form-data" action="/accept/pdf">
        <input type=file id=f onchange="this.form.submit()"></form>"""
    if path == "/upload-close":
        return b'<input id=f type=file onchange="window.close()">'
    if path == "/noise":
        return b"""<style>*{margin:0}</style><canvas width=1800 height=1200></canvas>
        <script>const ctx=document.querySelector('canvas').getContext('2d');
        const img=ctx.createImageData(1800,1200);let x=42;
        for(let i=0;i<img.data.length;i++){
          x^=x<<13;x^=x>>>17;x^=x<<5;img.data[i]=i%4===3?255:x&255;}
        ctx.putImageData(img,0,0)</script>"""
    return original(path)


def error(c, op, expected, **args):
    r = c.raw(op, **args)
    code = r.get("error", {}).get("message")
    assert code == expected, (op, code, expected)
    return code


def catalog(c):
    c.p.stdin.write(b'{"jsonrpc":"2.0","id":7,"method":"tools/list","params":{}}\n')
    c.p.stdin.flush()
    entries = json.loads(c.p.stdout.readline())["result"]["tools"]
    schema = {o["name"]: o["inputSchema"].get("properties", {}) for o in entries}
    steps = schema["run_plan"]["steps"]["items"]["properties"]
    required = {
        "ref",
        "value",
        "url",
        "action",
        "wait_until",
        "compact",
        "mode",
        "root_selector",
        "require_nonempty",
        "selector",
        "row_selector",
        "fields",
        "selectors",
        "match",
        "contains",
        "query",
        "max_bytes",
        "timeout_ms",
        "quiet_ms",
        "event",
        "url_contains",
        "status_min",
        "status_max",
        "since_seq",
        "counter",
        "path",
        "work_key",
        "idempotency_key",
        "endpoint",
        "receipt_url",
        "readback_selector",
        "expected_sha256",
        "images",
        "image_count",
    }
    assert required <= steps.keys(), required - steps.keys()
    assert {"back", "forward"} <= set(schema["navigate"]["action"]["enum"])
    for props in (schema["read"], schema["snapshot"], steps):
        assert props["root_selector"] == {"type": "string", "minLength": 1}
    assert "path" in schema["capture"]
    b.stage("schema", required=len(required), exposed=len(steps))


def captures(c):
    error(
        c,
        "capture",
        "INVALID_PATH",
        target_id="absent",
        format="screenshot",
        path="relative.png",
    )
    assert not b.portfile.exists()
    lease = c.new("/one")["lease_id"]
    directory = b.evidence / "captures"
    directory.mkdir()
    saved = {}
    for fmt, ext, magic in [
        ("screenshot", ".PNG", b"\x89PNG"),
        ("pdf", ".pdf", b"%PDF"),
    ]:
        f = directory / ("저장" + ext)
        f.write_bytes(b"old")
        info = b.content(c.call("capture", lease_id=lease, format=fmt, path=str(f)))
        data = f.read_bytes()
        assert "data" not in info and Path(info["path"]) == f and info["format"] == fmt
        assert data.startswith(magic) and info["bytes"] == len(data)
        assert hashlib.sha256(data).hexdigest() == info["sha256"]
        assert not list(directory.glob("*.tmp"))
        inline = b.content(c.call("capture", lease_id=lease, format=fmt))
        assert base64.b64decode(inline["data"]).startswith(magic)
        b.fixture.retain_capture(f)
        saved[fmt] = info["bytes"]
    d = directory / "directory.png"
    d.mkdir()
    invalid = [
        "relative.png",
        str(directory / ".." / "p.png"),
        str(directory / "bad.pdf"),
        str(directory / "p:n.png"),
        str(d),
        str(directory / "missing" / "p.png"),
        str(directory / "NUL.png"),
        str(directory / "p.png") + "\\",
        "",
    ]
    for path in invalid:
        error(
            c, "capture", "INVALID_PATH", lease_id=lease, format="screenshot", path=path
        )
    target = directory / "real"
    target.mkdir()
    alias = directory / "alias.png"
    subprocess.run(
        [
            "pwsh.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "New-Item -ItemType Junction -Path $env:NEO_ALIAS -Target $env:NEO_REAL -ErrorAction Stop | Out-Null",
        ],
        env={**os.environ, "NEO_REAL": str(target), "NEO_ALIAS": str(alias)},
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert alias.is_junction() and alias.resolve() == target
    try:
        for path in (alias, alias / "blocked.png"):
            error(
                c,
                "capture",
                "INVALID_PATH",
                lease_id=lease,
                format="screenshot",
                path=str(path),
            )
        assert not list(target.iterdir())
    finally:
        assert alias.is_junction() and alias.resolve() == target
        alias.rmdir()
    protected = directory / "preserved.png"
    protected.write_bytes(b"original")
    secret = c.new("/secret")["lease_id"]
    error(
        c,
        "capture",
        "SENSITIVE_CAPTURE",
        lease_id=secret,
        format="screenshot",
        path=str(protected),
    )
    assert protected.read_bytes() == b"original" and not list(directory.glob("*.tmp"))
    protected.chmod(0o444)
    try:
        error(
            c,
            "capture",
            "CAPTURE_WRITE_FAILED",
            lease_id=lease,
            format="screenshot",
            path=str(protected),
        )
        assert protected.read_bytes() == b"original" and not list(
            directory.glob("*.tmp")
        )
    finally:
        protected.chmod(0o666)
    noisy = c.new("/noise")["lease_id"]
    big = directory / "big.pdf"
    result = b.content(c.call("capture", lease_id=noisy, format="pdf", path=str(big)))
    assert (
        result["bytes"] == big.stat().st_size
        and 2_800_000 <= result["bytes"] < 50_000_000
    ), result
    assert hashlib.sha256(big.read_bytes()).hexdigest() == result["sha256"]
    error(c, "capture", "CAPTURE_TOO_LARGE", lease_id=noisy, format="pdf")
    b.stage(
        "capture",
        saved=saved,
        invalid=len(invalid),
        reparse=2,
        sensitive=True,
        inline=2,
        large_pdf=result["bytes"],
        atomic_failure_preserved=True,
    )


def scopes(c):
    l = c.new("/scope")["lease_id"]

    def observe(op, **args):
        return b.content(c.call(op, lease_id=l, **args))

    assert observe("snapshot")["mode"] == "full"
    for op in ("read", "snapshot"):
        v = observe(op, root_selector="#scope")
        assert (
            "inside" in v["text"] and "outside" not in str(v) and "#outer" not in str(v)
        )
        v = observe(op, root_selector="#host >>> .nest")
        assert "shadow" in v["text"] and len(v["elements"]) == 2
        ref = next(e["ref"] for e in v["elements"] if e["role"] == "input")
        assert ">>>" in ref
        assert len(observe(op, root_selector="#inside")["elements"]) == 1
        for selector, code in [
            ("#absent", "ELEMENT_NOT_FOUND"),
            ("button", "AMBIGUOUS_REF"),
            ("[", "INVALID_REF"),
            ("#host >>> .item", "AMBIGUOUS_REF"),
        ]:
            error(c, op, code, lease_id=l, root_selector=selector)
    diff = observe("snapshot", mode="diff")
    assert diff["mode"] == "diff" and diff["unchanged"], diff.get("mode")
    assert b.fill(c, l, "works", ref) == "works"
    plan = c.call(
        "run_plan",
        lease_id=l,
        steps=[{"op": op, "root_selector": "#scope"} for op in ("read", "snapshot")],
    )
    assert plan["completed_steps"] == 2 and "outside" not in str(plan["results"])
    l = c.new("/large")["lease_id"]
    whole = observe("snapshot", compact=True)
    small = observe("snapshot", compact=True, root_selector="#late")
    assert not any(e["ref"] == "#last" for e in whole["elements"])
    assert small["elements"][0]["ref"] == "#last" and small["text"].startswith(
        "late text"
    )
    b.stage(
        "scope",
        errors=8,
        shadow_ref=True,
        baseline=True,
        unscoped=len(whole["elements"]),
        scoped=len(small["elements"]),
        steps=2,
    )


def options(c):
    l = c.new("/options")["lease_id"]
    for arg, expected in [("y", "y"), ("Label2", "Label2"), ("Label", "y")]:
        reply = c.call("act", lease_id=l, kind="select", ref="#s", value=arg)
        assert b.content(reply)["value"] == expected
    for ref, value, code in [
        ("#events", "x", "ELEMENT_NOT_SELECT"),
        ("#s", "Twice", "AMBIGUOUS_OPTION"),
        ("#s", "none", "OPTION_NOT_FOUND"),
        ("#s", "locked", "OPTION_NOT_FOUND"),
        ("#s", "Hidden", "OPTION_NOT_FOUND"),
    ]:
        error(c, "act", code, lease_id=l, kind="select", ref=ref, value=value)
        assert b.item_value(c, l, "#s") == "y"
    assert b.item_value(c, l, "#events") == "input,change," * 3
    b.stage("select", matched=3, rejected=5, changes=3)


def history(c):
    tab = c.new("/one")
    l = tab["lease_id"]
    asyncio.run(one_entry(tab))
    error(c, "navigate", "NO_HISTORY_ENTRY", lease_id=l, action="back")
    for name in ("back", "forward"):
        error(
            c,
            "navigate",
            "INVALID_PARAMS",
            lease_id=l,
            action=name,
            url=b.site + "/two",
        )
    error(c, "navigate", "NO_HISTORY_ENTRY", lease_id=l, action="forward")
    c.call("navigate", lease_id=l, action="goto", url=b.site + "/two")
    times = []

    def move(action, path, same=False):
        start = b.clock()
        v = c.call(
            "navigate",
            lease_id=l,
            action=action,
            wait_until="domcontentloaded" if action == "forward" else "load",
        )
        times.append(b.ms(start))
        assert (
            v["navigated"]
            and v.get("same_document", False) == same
            and v["final_url"] == b.site + path
        ), v
        assert b.rows(f"SELECT last_safe_url FROM leases WHERE lease_id='{l}'") == [
            (b.site + path,)
        ]

    move("back", "/one")
    move("forward", "/two")
    for ref in ("#push", "#hash"):
        assert c.call("act", lease_id=l, kind="click", ref=ref)["dispatched"]
    for action, path in [
        ("back", "/spa"),
        ("back", "/two"),
        ("forward", "/spa"),
        ("forward", "/spa"),
    ]:
        move(action, path, True)
    error(c, "navigate", "NO_HISTORY_ENTRY", lease_id=l, action="forward")
    b.stage("history", cross_document=2, same_document=4, bounds=3, times_ms=times)


def uploads(c):
    f = b.root / "fixture.txt"
    f.write_text("local", encoding="utf8")
    tab = c.new("/upload-next")
    v = c.call(
        "transfer",
        lease_id=tab["lease_id"],
        action="upload",
        path=str(f),
        ref="#f",
        verify_mode="response",
        endpoint=b.site + "/accept/pdf",
    )
    assert b.content(v)["http"] == 201
    b.wait(
        lambda: any(
            t["targetId"] == tab["target_id"] and t["url"] == b.site + "/accept/pdf"
            for t in b.pages()
        )
    )
    tab = c.new("/upload-close")
    asyncio.run(one_entry(tab))
    result = c.raw(
        "transfer",
        lease_id=tab["lease_id"],
        action="upload",
        path=str(f),
        ref="#f",
        verify_mode="response",
        endpoint=b.site + "/no-response",
    )
    code = result.get("error", {}).get("message")
    assert code in ("TARGET_CLOSED", "SESSION_DETACHED", "FRAME_DETACHED"), code
    b.wait(lambda: not any(t["targetId"] == tab["target_id"] for t in b.pages()))
    b.stage("upload", navigated_http=201, closed=code)


def run(c):
    catalog(c)
    captures(c)
    scopes(c)
    options(c)
    history(c)
    uploads(c)
    script_popups()
    proof = (b.evidence / "popup-test.log").read_bytes()
    assert proof.count(b"UNWIND_OK LAYOUT_FAILED") == 2, proof[-800:]
    b.stage("unwind", closed_capture_errors=2, original="LAYOUT_FAILED")


if __name__ == "__main__":
    b.page = page
    b.run = run
    b.main()
