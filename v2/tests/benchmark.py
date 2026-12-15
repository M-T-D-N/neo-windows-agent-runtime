"""Compare an authenticated v1 distribution with the exact v2 RC on one local fixture."""

import contextlib
import hashlib
import json
import os
import runpy
import shutil
import socket
import subprocess as sp
import sys
import threading
import uuid
import zipfile
from pathlib import Path

import browser as b
import engine as e
import psutil

if not __debug__:
    raise RuntimeError("assertions required")

report = {"fixture": b.key, "samples": 100, "clients": 10}
clock, ms = b.clock, b.ms
base = b.root / "legacy"
runtime = base / "runtime"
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


def legacy_setup():
    dist = Path(sys.argv[2]).resolve(strict=True)
    server = dist / "browseros-claw-server.exe"
    archive = dist / "neo-windows-agent-runtime-0.1.23.zip"
    assert (
        hashlib.sha256(archive.read_bytes()).hexdigest()
        == "552b0394cf92c32562c3311d8c0ec1aeff1840ca3c77bd8b189348986d78703f"
    )
    base.mkdir()
    browser = base / "browser/Chrome-bin"
    assert not any(x.is_symlink() or x.is_junction() for x in b.neo.parent.rglob("*"))
    shutil.copytree(b.neo.parent, browser)
    assert (
        hashlib.sha256((browser / "chrome.exe").read_bytes()).digest()
        == hashlib.sha256(b.neo.read_bytes()).digest()
    )
    with zipfile.ZipFile(archive) as src:
        for member in src.namelist():
            if member.startswith("runtime/") or member in (
                "pins.json",
                "smoke-runtime.py",
            ):
                src.extract(member, base)
    pins = json.loads((base / "pins.json").read_bytes())
    assert pins["version"] == "0.52.1.1"
    assert (
        hashlib.sha256(server.read_bytes()).hexdigest()
        == pins["server_override"]["sha256"]
    )
    resources = base / "server/resources"
    (resources / "bin").mkdir(parents=True)
    target = resources / "bin" / server.name
    shutil.copyfile(server, target)
    scratch = base / "local/scratch"
    scratch.mkdir(parents=True)
    with contextlib.ExitStack() as stack:
        ports = []
        for _ in range(3):
            sock = stack.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
        assert not set(ports) & {9010, 9111, 9210}
    proxy, cdp, backend = ports
    report["ports"] = ports
    config = dict(pins)
    config.pop("patches")
    config.update(
        schema_version=1,
        proposed_runtime_root=str(browser.parent),
        profile_root=str(base / "local/profile"),
        server_state_root=str(base / "local/server"),
        ledger_root=str(base / "local/data"),
        scratch_root=str(scratch),
        python_executable=sys.executable,
        installation_id=str(uuid.uuid4()),
        mcp_endpoint=f"http://127.0.0.1:{proxy}/mcp",
        cdp_port=cdp,
        backend_port=backend,
        runtime_verified=False,
        runtime_mode="DIRECT_LOOPBACK",
    )
    config["server_override"] = dict(
        pins["server_override"],
        enabled=True,
        executable=str(target),
        resources_root=str(resources),
    )
    (runtime / "runtime-plan.json").write_text(json.dumps(config), encoding="utf8")
    sidecar = base / "local/profile/.browseros"
    sidecar.mkdir(parents=True)
    (sidecar / "config.json").write_text(
        json.dumps(
            {
                "directories": {"execution": str(sidecar), "resources": str(resources)},
                "ports": {"proxy": proxy, "server": backend, "cdp": cdp},
                "flags": {"allow_remote_in_mcp": False},
            }
        ),
        encoding="utf8",
    )
    (sidecar / "server.lock").touch()
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        not in {
            "PSMODULEPATH",
            "PYTHONPATH",
            "PYTHONHOME",
            "CODEX_THREAD_ID",
            "WORKSPACE_NEO_TASK_ID",
            "WORKSPACE_NEO_EXECUTION_ID",
        }
        and not k.startswith("NEO_")
    }
    env.update({k: str(scratch) for k in ("TEMP", "TMP", "TMPDIR")})

    def command(args):
        r = sp.run(
            args,
            cwd=runtime,
            env=env,
            check=False,
            capture_output=True,
            timeout=135,
            creationflags=sp.CREATE_NO_WINDOW,
        )
        if r.returncode:
            raise RuntimeError((r.stdout[-600:], r.stderr[-800:]))
        return r.stdout

    def owners():
        return {
            c.laddr.port: c.pid
            for c in psutil.net_connections(kind="tcp")
            if c.status == psutil.CONN_LISTEN and c.laddr.port in ports
        }

    assert not owners()
    Client = runpy.run_path(str(base / "smoke-runtime.py"))["Client"]
    stats = report["legacy"] = {}
    try:
        t = clock()
        command(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(runtime / "start-neo.ps1"),
                "-Background",
            ]
        )
        stats["launch_ms"] = ms(t)
        pids = owners()
        proc = b.track(pids[cdp])
        assert (
            Path(proc["exe"]) == browser / "chrome.exe"
            and "--user-data-dir=" + config["profile_root"] in proc["cmdline"]
        )
        assert Path(b.track(pids[proxy])["exe"]) == target
        with contextlib.ExitStack() as stack:
            clients = []
            for _ in range(10):
                c = Client(runtime, env, "codex")
                c.task_id = str(uuid.uuid4())
                t = clock()
                stack.enter_context(c)
                c.call("tools/list")
                stats.setdefault("initialize_ms", []).append(ms(t))
                if not clients:
                    start = clock()
                    c.tool("tabs", action="list")
                    stats["first_list_ms"] = ms(start)
                clients.append(c)
                b.track(c.process.pid)
            stats["client_private"] = private_clients(
                [c.process.pid for c in clients], pids[proxy]
            )
            stats["server_private"] = private([pids[proxy]])[0]
            legacy(clients[0], stats)
            stats["check"] = measured(lambda: clients[-1].cleanup("check"), 5)
    finally:
        if owners():
            result = json.loads(
                command(
                    [
                        sys.executable,
                        "-B",
                        "-X",
                        "utf8",
                        "stop-neo.py",
                        "--confirmed-safe",
                    ]
                )
            )
            assert (
                result["browserClosed"]
                and result["browserExitCode"] == result["serverExitCode"] == 0
                and not owners()
            )
            stats["shutdown"] = True


def legacy(c, stats):
    url = b.site + "/table/0"
    assert c.page(url) is None
    c.tool("tabs", action="new", url=url, **c.page_args)
    page = c.page(url)
    assert page is not None
    stats["list"] = measured(lambda: c.tool("tabs", action="list"), 100)
    print("legacy list", stats["list"]["p95_ms"], flush=True)

    def evaluate(code):
        return c.tool("evaluate", page=page, code=code, **c.page_args)["content"][0][
            "text"
        ]

    def batch():
        text = evaluate(
            "return Array.from(document.querySelectorAll('.row'),r=>r.children[0].innerText+'='+r.children[1].innerText).join('|');"
        )
        assert "|".join(r["id"] + "=" + r["title"] for r in expected) in text, (
            len(text),
            text[:245],
            text[-300:],
        )

    stats["batch"] = measured(batch, 5)
    key = "plan"
    url = b.site + "/editor/" + key
    c.tool("tabs", action="new", url=url, **c.page_args)
    page = c.page(url)
    assert page
    t = clock()
    sequence = c.sequence
    assert "editor-ok" in evaluate(
        "return location.href==="
        + json.dumps(url)
        + " && document.querySelector('#title')?'editor-ok':'missing';"
    )
    assert "visible-ok" in evaluate(
        "return document.querySelector('#title').offsetWidth>0?'visible-ok':'hidden';"
    )
    title = "문서 日本語 " + key
    assert "filled-ok" in evaluate(
        "const e=document.querySelector('#title'); e.value="
        + json.dumps(title)
        + ";e.dispatchEvent(new Event('input',{bubbles:true}));return 'filled-ok';"
    )
    # Supply exactly the fixture PNG via v1's evaluate API, including the byte transfer.
    import base64

    png = base64.b64encode(fixture.read_bytes()).decode()
    assert "upload-ok" in evaluate(
        "const d=new DataTransfer();d.items.add(new File([Uint8Array.from(atob('"
        + png
        + "'),x=>x.charCodeAt(0))],'test.png',{type:'image/png'}));const i=document.querySelector('#host').shadowRoot.querySelector('#file'); i.files=d.files;i.dispatchEvent(new Event('change'));await document.querySelector('#preview').decode();return 'upload-ok';"
    )
    evaluate("document.querySelector('#show').click();return true;")
    assert "event-ok" in evaluate(
        "if(!document.querySelector('#ready'))await new Promise(resolve=>{const m=new MutationObserver(()=>{if(document.querySelector('#ready')){m.disconnect();resolve()}});m.observe(document.body,{childList:true,subtree:true});});return document.querySelector('#ready')?'event-ok':'failed';"
    )
    assert events == [200]
    assert "preview-ok" in evaluate(
        "return document.querySelector('#ready').innerText==='ready' && document.querySelector('#preview').naturalWidth===9?'preview-ok':'failed';"
    )
    evaluate("document.querySelector('#save').click();return true;")
    assert "stable-ok" in evaluate(
        "await new Promise(resolve=>{let timer;const check=()=>{clearTimeout(timer);if(document.querySelector('#saved').textContent)timer=setTimeout(()=>{m.disconnect();resolve()},50)};const m=new MutationObserver(check);m.observe(document.body,{childList:true,subtree:true});check()}); return 'stable-ok';"
    )
    assert title in evaluate("return document.querySelector('#saved').textContent;")
    stats["workflow"] = {
        "elapsed_ms": ms(t),
        "roundtrips": c.sequence - sequence,
        "posts": len(e.posts[key]),
        "get": e.reads[key],
    }
    assert stats["workflow"]["roundtrips"] == 10
    confirm()
    e.posts.clear()
    e.reads.clear()
    e.arrivals.clear()
    b.uploads.clear()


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
            assert rpc(c, "initialize")["serverInfo"]["version"] == "2.0.1"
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
            legacy_setup()
            modern()
            for group in ("legacy", "modern"):
                s = report[group]
                s["cold_ms"] = round(
                    s["launch_ms"] + s["initialize_ms"][0] + s["first_list_ms"], 3
                )
            report["passed"] = True
        finally:
            server.shutdown()
            (b.root / "bench.json").write_text(
                json.dumps(report, indent=2), encoding="utf8"
            )
