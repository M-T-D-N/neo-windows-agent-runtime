"""2.1.10 acceptance with local, disposable UI, state and pipe names."""

import ctypes as ct
import json
import shutil
import subprocess as sp
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes as wt
from urllib.request import ProxyHandler, build_opener

import browser as b
import lifecycle
import v212
import v213
import v215

late = threading.Event()
returned = threading.Event()
saved = uuid.uuid4().hex.encode()


def page(path):
    if path == "/server-draft":
        return saved
    if path == "/after-return":
        assert returned.wait(12)
        return saved
    if path == "/manage/newpost/":
        ask = """document.querySelector('#out').value=String(confirm(
          '[2026-12-19 07:51:00] 저장된 글이 있습니다.\\n이어서 작성하시겠습니까?'));"""
        if late.is_set():
            ask = "fetch('/after-return').then(()=>{" + ask + "})"
        return ("<!doctype html><input id=out><script>" + ask + "</script>").encode()
    if path == "/modal":
        return (
            """<!doctype html><style>[tabindex]{cursor:pointer}
          [role=dialog]>*{display:block;width:60px;height:30px;background:#ccc}
          </style><main id=dialogs></main><input id=count value=0>
          <div id=rich contenteditable=true><p>replace</p></div>
          <script>
          for(const icon of ['<div class=ant-modal-close>×</div>',
              '<span aria-label="닫기">×</span>','<img alt="Close">',
              '<div tabindex=0>×</div>']){
            const modal=document.createElement('section');
            modal.setAttribute('role','dialog');
            modal.innerHTML=icon;
            modal.firstChild.id='icon'+dialogs.children.length;
            modal.firstChild.onclick=e=>{if(e.isTrusted){modal.remove();count.value=+count.value+1}};
            dialogs.appendChild(modal);
          }
          </script>""".encode()
            + b"<span tabindex=0>not modal</span>" * 500
        )
    if path == "/noise":
        return (
            b"<section role=dialog>"
            + b"<div tabindex=0 style='cursor:pointer'>x</div>" * 80
            + b"</section>"
        )
    return lifecycle.page(path)


def editor(c):
    tab = c.new("/modal")
    lease = tab["lease_id"]
    for i in range(4):
        for name in ("read", "snapshot"):
            nodes = b.content(c.call(name, lease_id=lease))["elements"]
            buttons = [
                n
                for n in nodes
                if n["role"] == "button" and "browseros-neo-takeover" not in n["ref"]
            ]
            assert len(buttons) == 4 - i, buttons
            ref = next(n["ref"] for n in buttons if n["ref"] == "#icon" + str(i))
        v213.click(c, tab, ref)
        assert b.item_value(c, lease, "#count") == str(i + 1)
    want = ""
    for kind, value in [
        ("fill", "안녕하세요 😊\n\n두 번째 줄 🌱"),
        ("type", "\n추가 🧑‍💻\n마지막 줄"),
    ]:
        r = c.call("act", kind=kind, ref="#rich", value=value, lease_id=lease)
        want += value
        assert r["dispatched"] and b.content(r)["value"] == want, (kind, r)
        assert b.item_value(c, lease, "#rich") == want
    assert c.close(lease)["closed"]
    noise = c.new("/noise")
    extra = b.content(
        c.call("read", lease_id=noise["lease_id"], root_selector="section[role=dialog]")
    )["elements"]
    assert len(extra) == 12 and all(
        n["role"] == "button" and n["label"] == "x" for n in extra
    ), extra[-4:]
    assert c.close(noise["lease_id"])["closed"]
    b.stage(
        "G8_editor",
        trusted_closes=4,
        nonmodal_noise=0,
        limited=len(extra),
        fill=True,
        type=True,
        readback=want,
    )


def mixed(c):
    clients = [
        v212.Shared(),
        v212.Shared(),
        b.Client(str(uuid.uuid4())),
        b.Client(str(uuid.uuid4())),
    ]
    tasks = [str(uuid.uuid4()), str(uuid.uuid4()), clients[2].task, clients[3].task]
    external = [v215.external(c, b.site + "/") for _ in tasks]
    barrier = threading.Barrier(4, timeout=10)
    claimed = [None] * 4

    def worker(i):
        cli = clients[i]

        def call(op, **kw):
            return cli.call(op, task_id=tasks[i], **kw)

        hello = call("workspace_cleanup", action="begin")
        assert hello["task_id"] == tasks[i] and hello["bound"]
        assert bool(hello.get("shared_host")) == (i < 2)
        assert call("browser_status")["pid"] == b.broker.pid
        barrier.wait()
        scratch = cli.new("/", task_id=tasks[i])
        barrier.wait()
        tab = call("tabs", action="claim", target_id=external[i], tier="ephemeral")
        assert tab["dirty"] == "unknown"
        claimed[i] = tab["lease_id"]
        barrier.wait()
        value = "owner-" + str(i)
        assert (
            b.content(
                call("act", kind="fill", lease_id=claimed[i], ref="#i", value=value)
            )["value"]
            == value
        )
        for j in range(4):
            if i != j:
                v213.failed(
                    cli.raw(
                        "tabs", task_id=tasks[i], action="release", lease_id=claimed[j]
                    ),
                    "LEASE_NOT_FOUND",
                )
        barrier.wait()
        clean = call("workspace_cleanup", action="check")
        assert clean["cleanupVerified"] and clean["closed"] == 1
        barrier.wait()
        assert v213.physical(scratch) is None
        data = b.content(call("read", lease_id=claimed[i]))
        assert next(e["value"] for e in data["elements"] if e["ref"] == "#i") == value
        barrier.wait()
        assert call("tabs", action="release", lease_id=claimed[i])["released"]
        return cli.p.pid

    with ThreadPoolExecutor(4) as pool:
        pids = list(pool.map(worker, range(4)))
    assert len(set(pids)) == len(set(claimed)) == 4
    listing = v213.listed(c)
    for target in external:
        assert listing[target]["ownership"] == "unmanaged"
        tab = v215.claim(c, target)
        assert c.close(tab["lease_id"])["closed"]
    b.stage(
        "G9",
        broker=b.broker.pid,
        clients=pids,
        shared=2,
        dedicated=2,
        foreign_releases_denied=12,
        clean_closed=4,
        wrong_closed=0,
        released=4,
    )


def request():
    return (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "browser_status", "arguments": {}},
            }
        ).encode()
        + b"\n"
    )


def mismatch():
    folder = b.root / "compat"
    folder.mkdir()
    shim = folder / "neo-shim.exe"
    shutil.copyfile(b.exe / "examples/compat_peer.exe", folder / "neo-broker.exe")
    shutil.copyfile(b.exe / shim.name, shim)
    cases = []
    for shared in (False, True):
        args = [
            "--pipe-name",
            "neo-broker-test-" + uuid.uuid4().hex,
            "--state-dir",
            str(folder),
        ]
        peer = b.start([folder / "neo-broker.exe", *args])
        assert peer.stdout.readline().strip() == b"ready"
        flags = (
            ["--shared-host", "--client", "agy"]
            if shared
            else ["--client", "codex", "--task-id", str(uuid.uuid4())]
        )
        with sp.Popen(
            [shim, *args, *flags],
            stdin=sp.PIPE,
            stdout=sp.PIPE,
            stderr=b.log,
            env=v212.environment(),
            creationflags=sp.CREATE_NO_WINDOW,
        ) as proc:
            b.track(proc.pid)
            raw = proc.communicate(request(), timeout=10)[0]
        assert proc.returncode == 0 and peer.wait(13) == 0
        result = json.loads(raw)
        v212.rejected(result, -32010, "BROKER_VERSION_MISMATCH")
        data = result["error"]["data"]
        assert (data["broker_pid"], data["shim_pid"]) == (peer.pid, proc.pid)
        assert data["broker_version"] == "2.0.0" and data["shim_version"] == "2.1.10"
        assert (
            data["shared_host_requested"] == shared and not data["shared_host_accepted"]
        )
        assert (data["broker_protocol"] == data["shim_protocol"]) == shared
        cases.append(data)
    b.stage("G7", compatibility=cases)


def job_test(allow):
    k = ct.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wt.HANDLE
    h = wt.HANDLE(k.CreateJobObjectW(None, None))
    assert h and ct.sizeof(ct.c_void_p) == 8
    # x64 JOBOBJECT_EXTENDED_LIMIT_INFORMATION, BasicLimitInformation.LimitFlags
    limits = ct.create_string_buffer(144)
    ct.c_uint32.from_buffer(limits, 16).value = 0x2000 | (0x800 if allow else 0)
    assert k.SetInformationJobObject(h, 9, limits, ct.sizeof(limits)), (
        ct.get_last_error()
    )
    args = [
        "--pipe-name",
        "neo-broker-test-" + uuid.uuid4().hex,
        "--state-dir",
        str(b.root),
    ]
    broker = b.exe / "neo-broker.exe"
    owner = None

    def admin(flag):
        return sp.run(
            [broker, *args, flag],
            capture_output=True,
            creationflags=sp.CREATE_NO_WINDOW,
            timeout=12,
            check=True,
        )

    try:
        child = b.start([b.exe / "neo-shim.exe", *args, "--task-id", str(uuid.uuid4())])
        assert k.AssignProcessToJobObject(h, wt.HANDLE(int(child._handle))), (
            ct.get_last_error()
        )
        child.stdin.write(request())
        child.stdin.flush()
        pid = v212.data(json.loads(child.stdout.readline()))["pid"]
        owner = b.track(pid)
        assert (
            owner["ppid"] == child.pid
            and owner["exe"] == str(broker)
            and args[1] in owner["cmdline"]
        )
        member = wt.BOOL()
        k.OpenProcess.restype = wt.HANDLE
        process = wt.HANDLE(k.OpenProcess(0x1000, False, pid))
        try:
            assert k.IsProcessInJob(process, h, ct.byref(member))
            assert bool(member.value) != allow
        finally:
            k.CloseHandle(process)
        if not allow:
            # A restrictive job owns its children. Drain before closing this job.
            admin("--shutdown")
            owner = None
        assert child.poll() is None and b.identity(child.pid) in b.result["processes"]
        assert k.CloseHandle(h)
        h = None
        # Job closure can report exit code zero. Check actual process exit.
        child.wait(5)
        assert not b.psutil.pid_exists(child.pid)
        if allow:
            assert (
                b.identity(pid) == owner and int(admin("--probe-owner").stdout) == pid
            )
        b.stage(
            "G10_job" if allow else "G10_fallback",
            pid=pid,
            member=bool(member.value),
            survived=allow,
        )
    finally:
        if h:
            k.CloseHandle(h)
        if (
            owner
            and b.psutil.pid_exists(owner["pid"])
            and b.identity(owner["pid"]) == owner
        ):
            admin("--shutdown")


def diagnostics(c):
    log = b.db.parent / "broker.log"
    past = log.with_suffix(".log.1")
    seed = log.read_bytes()
    assert b" Ready " in seed
    for i in range(2):
        line = seed.splitlines(keepends=True)[0]
        data = line * ((1 << 20) // len(line))
        log.write_bytes(data)
        canary = uuid.uuid4().hex
        error = c.raw(
            "evaluate",
            expression="document.cookie + '" + canary + "'",
            path="/private/" + canary,
            url="https://example.invalid/?q=" + canary,
            headers={"Authorization": "Bearer " + canary},
            body=canary,
        )["error"]
        assert error["code"] == -32602 and error["message"].startswith("UNSUPPORTED_TOOL:")
        assert c.raw("tabs", action="list", task_id=canary)["error"]["code"] == -32006
        assert c.raw("tabs", action="list", task_id="!" + canary)["error"]["code"] == -32602
        browser_errors = {}
        for code, args in [
            ("INVALID_URL", dict(action="open", url=f"file:///private/{canary}?token={canary}")),
            ("LEASE_NOT_FOUND", dict(action="close", lease_id=canary)),
        ]:
            failure = c.raw("tabs", **args)["error"]
            assert failure["code"] == -32007 and failure["data"]["code"] == code
            browser_errors[code] = failure["code"]
        assert set(log.parent.glob("broker.log*")) == {log, past}
        assert past.read_bytes() == data
        raw = log.read_bytes()
        for content in (raw, past.read_bytes()):
            assert 0 < len(content) <= 1 << 20 and content.isascii()
            for secret in (
                canary.encode(), b"example.invalid", b"document.cookie", b"evaluate",
                b"/private/", b"file://", b"?token=", b"Bearer", b"Authorization",
            ):
                assert secret not in content
        tags = [log_tag(record) for record in raw.splitlines()]
        assert tags == [
            "UNSUPPORTED_TOOL", "TASK_SCOPE_MISMATCH", "INVALID_PARAMS",
            "INVALID_URL", "LEASE_NOT_FOUND",
        ], tags
    b.stage(
        "G7_log", rotations=i + 1, bytes=[len(raw), len(data)], canary_hits=0,
        tags=tags, browser_errors=browser_errors,
    )


def logged_error(c, name, rpc, code, **args):
    log = b.db.parent / "broker.log"
    offset = log.stat().st_size
    error = c.raw(name, **args)["error"]
    assert error["code"] == rpc and error["data"]["code"] == code
    record, = log.read_bytes()[offset:].splitlines()
    tag = log_tag(record)
    assert tag == code
    b.stage("G7_" + code, rpc=rpc, tag=tag)


def log_tag(record):
    ts, level, event, version, pid, elapsed, tag = record.split()
    assert ts.isdigit() and elapsed.isdigit() and int(pid) == b.broker.pid
    assert (level, event, version) == (b"ERROR", b"RequestFailed", b"2.1.10")
    return tag.decode("ascii")


def resume_dialog(c):
    browser = build_opener(ProxyHandler({}))

    def verify():
        with browser.open(b.site + "/server-draft", timeout=3) as response:
            assert response.read() == saved

    url = b.site + "/manage/newpost/"
    other = b.Client(str(uuid.uuid4()))
    ids = []
    for mode in ("deferred", "manual"):
        tab = c.new("/")
        target, lease = tab["target_id"], tab["lease_id"]
        args = {"lease_id": lease, "action": "goto", "url": url}
        if mode == "manual":
            late.set()
            assert c.call("navigate", **args, wait_until="load")["navigated"]
            assert not v213.listed(c)[target]["dialog_pending"]
            returned.set()
        else:
            logged_error(
                c, "navigate", -32008, "DIALOG_DEFERRED", **args,
                wait_until="domcontentloaded", dialog_policy={"mode": "defer"},
            )
        b.wait(lambda target=target: v213.listed(c)[target]["dialog_pending"])
        row = v213.listed(c)[target]
        d = row["last_dialog"]
        assert (
            row["ownership"] == "mine"
            and d["handled"] == mode
            and d.get("saved_draft_prompt")
            and d["url"] == url
        ), row
        verify()
        op = {
            "action": "skip_saved_draft",
            "lease_id": lease,
            "dialog_id": d["dialog_id"],
            "url": url,
            "saved_draft_verified": True,
        }
        v213.failed(other.raw("tabs", **op), "LEASE_NOT_FOUND")
        for changed, code in [
            ({"url": url + "wrong"}, "DIALOG_MISMATCH"),
            ({"dialog_id": ids[0] if ids else "stale"}, "DIALOG_MISMATCH"),
            ({"saved_draft_verified": False}, "INVALID_PARAMS"),
            ({"force": True}, "INVALID_PARAMS"),
        ]:
            v213.failed(c.raw("tabs", **(op | changed)), code)
        assert v213.listed(c)[target]["dialog_pending"]
        assert c.call("tabs", **op)["dismissed"]
        ids.append(d["dialog_id"])
        row = v213.listed(c)[target]
        assert (
            not row["dialog_pending"] and row["last_dialog"]["handled"] == "dismissed"
        )
        assert b.item_value(c, lease, "#out") == "false"
        verify()
        v213.failed(c.raw("tabs", **op), "DIALOG_MISMATCH")
        assert c.close(lease)["closed"]
    assert len(set(ids)) == 2
    b.stage(
        "saved_draft", deferred=True, after_load=True, server_preserved=True, denied=12
    )


def run(c):
    diagnostics(c)
    mismatch()
    job_test(True)
    job_test(False)
    tab = c.new("", tier="durable")
    with b.Observe(b.live()[0]["pid"]):
        logged_error(
            c, "act", -32007, "ELEMENT_NOT_FOUND",
            kind="click", lease_id=tab["lease_id"], ref="#missing-" + uuid.uuid4().hex,
        )
        editor(c)
        mixed(c)
        resume_dialog(c)


if __name__ == "__main__":
    b.page = page
    b.run = run
    b.main()
