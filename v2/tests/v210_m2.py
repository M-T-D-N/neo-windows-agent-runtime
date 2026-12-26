"""Isolated Neo 2.1.0 M2 regression and interaction evidence."""
import hashlib
import json
import subprocess as sp
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import browser as b


def launcher(c):
    assert not c.call("tabs", action="list")["tabs"]
    rec = b.live()[0]
    pid = rec["pid"]
    assert "--no-startup-window" in rec["cmdline"]
    assert not b.browser_hwnd(pid) and not b.pages()
    config = b.root / "launcher.toml"
    config.write_text("".join(k + "=" + json.dumps(v) + "\n" for k,v in dict(
        browser_exe=str(b.neo), profile_dir=str(b.profile), state_dir=str(b.root),
        allowed_publishers=["Felafax, Inc."]).items()), encoding="utf8")
    tabs = []
    for i, shell in enumerate(("powershell.exe", "pwsh.exe")):
        r = sp.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    "distribution/open-neo.ps1", "-Config", config],
                   capture_output=True, timeout=20, creationflags=sp.CREATE_NO_WINDOW)
        assert r.returncode == 0, r.stderr
        assert (b"Existing Neo window restored" in r.stdout) == bool(i)
        assert b.live()[0] == rec
        hwnd = b.wait(lambda: b.browser_hwnd(pid))
        b.wait(lambda: b.u.GetWindowTextLengthW(hwnd)>0)
        tabs.append({v["targetId"] for v in b.pages()})
    assert len(tabs[0]) == 1 and tabs[0] == tabs[1]
    b.u.ShowWindowAsync(hwnd, 7)
    b.wait(lambda: b.u.IsIconic(hwnd))
    b.stage("M1_launcher", pid=pid, tabs=[0, *map(len,tabs)])


original = b.page
filename = "세금계산서_2026.pdf"
payload = b"%PDF-1.4\n" + b"fixture\n" * 1024 + b"%%EOF\n"


class Local(b.Handler):
    def do_GET(self):
        if self.path.startswith("/attachment/"):
            self.send_response(200)
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(filename))
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            super().do_GET()


def page(path):
    if path == "/attachments":
        return b"""<input id=files type=file multiple>
        <input id=rpc type=file onchange="fetch('/accept/pdf',{method:'POST',body:this.files[0]})">
        <input id=single type=file>
        <a id=normal href=/attachment/normal download>download</a>
        <a id=popup href=/attachment/popup target=_blank>download popup</a>
        <iframe src=/child name=child></iframe>"""
    if path == "/native":
        return ("<!doctype html><input id=log>" + "".join(
            f'<input type="{kind}" id="n-{kind}" onchange="log.value+=1">'
            for kind in native)).encode()
    if path == "/form":
        return b"""<input id=react><input type=number id=number><input type=date id=date>
        <textarea id=area></textarea><input id=log><input id=state>
        <input id=pwd type=password><input id=otp autocomplete=one-time-code>
        <input id=card autocomplete=cc-number><input id=file type=file>
        <script>
        const desc=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value');
        let tracked='',events=[];
        Object.defineProperty(react,'value',{get:desc.get,set(v){tracked=v;desc.set.call(this,v)}});
        react._valueTracker={getValue:()=>tracked};
        for(const el of [react,number,date,area]){
            for(const kind of ['beforeinput','input','change'])document.addEventListener(kind,e=>{
                if(e.target!==el || !e.bubbles || !e.composed)return;
                events.push(el.id+':'+kind);
                if(kind==='input' && el===react && el._valueTracker.getValue()!==el.value){
                    state.value=tracked=el.value;
                }
                log.value=events.join();
            });
        }
        </script>"""
    if path == "/switch":
        remote = b.site.replace("127.0.0.1", "localhost")
        return f"""<button id=add onclick="const f=document.createElement('iframe');
          f.src='{remote}/delayed';document.body.append(f)">insert</button>""".encode()
    if path == "/delayed":
        threading.Event().wait(.25)
        return page("/child")
    if path == "/frames":
        remote = b.site.replace("127.0.0.1", "localhost")
        return f"""<!doctype html><style>iframe{{display:block;margin:25px 55px;border:6px solid}}</style>
        <iframe name=outer width=490 height=240 src="/nested?token=masked"></iframe>
        <iframe name=remote width=420 height=150 src="{remote}/child"></iframe>""".encode()
    if path.startswith("/nested"):
        return b'<iframe style="margin:25px 60px;border:4px solid" name=inner width=300 height=135 src="/child"></iframe>'
    if path == "/child":
        return b"""<input id=field><input id=result><br>
        <button id=hit onclick="if(event.isTrusted)result.value='hit'">target</button>
        <a href=/attachment/child id=down download>child</a>"""
    if path == "/actions":
        return b"""<!doctype html><style>body{height:2400px}
        button{width:120px;height:64px}
        .box{position:relative;display:inline-block}
        .veil{position:absolute;inset:0;background:#aaa}
        .dot{position:absolute;left:calc(50% - .5px);top:calc(50% - .5px);width:1px;height:1px}
        </style><input id=keys><input id=events><br>
        <div class=box><button id=partial onclick="events.value+='c'">edge</button><div class=dot></div></div>
        <div class=box><button id=blocked onclick="events.value+='bad'">hidden</button><div class=veil></div></div>
        <button id=move onmouseenter="if(event.isTrusted)events.value+='h'" onclick="events.value+='bad'">hover</button>
        <button id=double ondblclick="if(event.isTrusted)events.value+='d'">double</button>
        <div id=box style="overflow:auto;width:130px;height:80px"><div style="width:600px;height:500px"></div></div>
        <script>keys.onkeydown=e=>{e.preventDefault();if(e.isTrusted)keys.value+=(e.ctrlKey?'Ctrl+':'')+e.key+'|'}</script>"""
    return original(path)


def uploads(c):
    import zipfile
    from PIL import Image
    pdf, archive, png = [b.root / name for name in (filename, "sample.zip", "preview.png")]
    pdf.write_bytes(payload)
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("sample.txt", "local")
    Image.new("RGB", (13, 7), "#246810").save(png)
    lease = c.new("/attachments")["lease_id"]

    def upload(ref, **args):
        return b.content(c.call("transfer", action="upload", lease_id=lease, ref=ref, **args))

    with b.Observe(b.live()[0]["pid"]) as obs:
        expected = [{"name": f.name, "bytes": f.stat().st_size} for f in (pdf, archive)]
        files = upload("#files", paths=[str(pdf), str(archive)], verify_mode="files")
        assert files == {"files": expected, "count": 2}, files
        for invalid in [dict(paths=[str(pdf),str(archive)]),dict(path=str(b.root)),
                        dict(path=str(pdf),paths=[str(archive)]),dict(paths=[])]:
            r=c.raw("transfer",action="upload",lease_id=lease,ref="#single",verify_mode="files",**invalid)
            assert "error" in r, r
        assert b.item_value(c,lease,"#single") == ""
        assert upload("#single", path=str(pdf), verify_mode="files")["files"] == expected[:1]
        reply = upload("#rpc", path=str(pdf), verify_mode="response", endpoint_contains="/accept/pdf")
        assert reply == {"http": 201}
        exact=upload("#rpc",path=str(archive),verify_mode="response",endpoint=b.site+"/accept/pdf")
        assert exact == reply
        lease = c.new("/")["lease_id"]
        image = upload("#file", path=str(png), endpoint=b.site+"/upload?draft=1", image_count=1)
        assert image["http"] == 201 and image["image"]["width"] == 13
    assert obs.dialogs == 0
    b.stage("H1", files=files, response=reply, image=image, file_dialogs=obs.dialogs)


native = {"text": "abc", "search": "find", "tel": "010", "url": "https://example.invalid/",
          "email": "test@example.invalid", "number": "12", "date": "2026-12-18", "time": "14:20",
          "datetime-local": "2026-12-18T14:20", "month": "2026-12", "week": "2026-W12",
          "range": "7", "color": "#112233"}


def fills(c):
    l = c.new("/form")["lease_id"]
    fields = {"react": "tracked", "number": "31.5", "date": "2026-12-18", "area": "abc"}
    pid = b.live()[0]["pid"]
    with b.Observe(pid) as obs:
        fg = b.u.GetForegroundWindow()
        for name, value in fields.items():
            assert b.fill(c, l, value, "#" + name) == value
        assert b.item_value(c, l, "#state") == "tracked"
        events = b.item_value(c, l, "#log").split(",")
        assert events == [key + ":" + event for key in fields for event in ("beforeinput", "input", "change")], events
        for ref in ("#pwd", "#otp", "#card", "#file"):
            r = c.raw("act", kind="fill", ref=ref, value="x", lease_id=l)
            assert r["error"]["message"] == "SENSITIVE_ELEMENT", r
        l = c.new("/native")["lease_id"]
        for kind, value in native.items():
            assert b.fill(c, l, value, "#n-" + kind) == value, kind
        assert b.item_value(c, l, "#log") == "1" * len(native)
    assert not obs.changes and b.u.GetForegroundWindow() == fg
    b.stage("H2", native=len(native), fills=len(fields), changes=len(events)//3, foreground_changes=obs.changes, blocked=4)


def frames(c):
    l = c.new("/frames")["lease_id"]

    def inspect(op, path):
        return b.content(c.call(op, lease_id=l, frame_path=path))

    summary = inspect("snapshot", [])["frames"]
    assert [(r["name"], r["index"], r["oopif"]) for r in summary] == [
        ("outer", 0, False), ("remote", 1, True)], summary
    assert "token" not in str(summary)
    assert inspect("snapshot", ["outer"])["frames"][0]["name"] == "inner"
    for path in ([0, "inner"], [b.site.replace("127.0.0.1", "localhost") + "/child"]):
        assert any(n["ref"] == "#field" for n in inspect("snapshot", path)["elements"])
        assert b.fill(c, l, "value", "#field", frame_path=path) == "value"
        result = c.call("act", lease_id=l, frame_path=path, kind="click", ref="#hit")
        assert result["dispatched"] and result["post_state"]=="present", result
        values = {e["ref"]: e["value"] for e in inspect("read", path)["elements"]}
        assert values["#field"] == "value" and values["#result"] == "hit", values
        assert c.call("wait_event", lease_id=l, frame_path=path, event="selector_visible",
                      selector="#hit", timeout_ms=800)["matched"]
    l = c.new("/switch")["lease_id"]
    assert c.call("act", lease_id=l, kind="click", ref="#add")["dispatched"]
    assert any(e["ref"] == "#field" for e in inspect("read", [0])["elements"])
    assert inspect("snapshot", [])["frames"][0]["oopif"]
    b.stage("H3", frames=summary, snapshots=5, hits=2, fills=2, delayed_oopif=True)


def fresh_shadow_frames(c):
    # A local hit-test may pass before the new OOPIF receives pointer events.
    # Give each new frame one click and verify the handler ran in the child.
    for _ in range(20):
        lease = c.new("/root")["lease_id"]
        args = dict(lease_id=lease, frame_path=[0])
        ref = "#shadow >>> #deep"
        tree = b.content(c.call("snapshot", **args))
        assert any(e["ref"] == ref for e in tree["elements"])
        assert b.fill(c, lease, "한글・テスト", ref, frame_path=[0]) == "한글・テスト"
        clicked = c.call("act", **args, kind="click", ref="#shadow >>> #btn")
        assert b.content(clicked)["value"] == "42"
        b.physical_close(c, lease)
    b.stage("H3_shadow", fresh_frames=20, clicks_per_frame=1)


def actions(c):
    l = c.new("/actions")["lease_id"]

    def act(kind, ref, **args):
        return c.call("act", lease_id=l, ref=ref, kind=kind, **args)

    for key in ("/", "?", "F5", "Ctrl+/", "Shift+?"):
        assert act("press", "#keys", value=key)["ok"]
    keys = b.item_value(c, l, "#keys")
    assert keys == "/|?|F5|Ctrl+/|?|", keys
    assert act("click", "#partial")["ok"]
    blocked = c.raw("act", lease_id=l, ref="#blocked", kind="click")
    assert blocked["error"]["message"] == "ELEMENT_OBSCURED", blocked
    plan = c.call("run_plan", lease_id=l, steps=[
        {"op": "hover", "ref": "#move"}, {"op": "dblclick", "ref": "#double"},
        {"op": "scroll", "ref": "#box", "delta_y": 78, "delta_x": 12}])
    assert plan["ok"] and plan["completed_steps"] == 3, plan
    events = b.item_value(c, l, "#events")
    assert events == "chd", events
    box = plan["results"][2]
    assert (box["scroll_x"], box["scroll_y"]) == (12, 78)
    assert box["scroll_height"] > box["client_height"]
    pos = act("scroll", "window", delta_y=100)["scroll_y"]
    assert act("scroll", "document", delta_y=50)["scroll_y"] == pos + 50
    b.stage("H8", keys=keys, events=events, blocked=blocked["error"]["message"],
            box=[box["scroll_x"], box["scroll_y"]], window_y=pos)


def downloads(c):
    l = c.new("/attachments")["lease_id"]
    digest = hashlib.sha256(payload).hexdigest()
    other = b.Client()
    checked = []
    for kind in ("normal", "popup", "child"):
        args = dict(lease_id=l, url_contains="/attachment/"+kind, timeout_ms=6000)
        if kind == "normal":
            result = c.call("transfer", action="download", ref="#normal", **args)
        else:
            with ThreadPoolExecutor(1) as pool:
                marker = b"download wait armed"
                def armed():
                    return (b.evidence / "events.log").read_bytes().count(marker)
                count = armed()
                pending = pool.submit(other.call, "wait_event", event="download_done", **args)
                b.wait(lambda: armed() > count)
                click = dict(ref="#popup") if kind == "popup" else dict(ref="#down",frame_path=["child"])
                assert c.call("act", lease_id=l, kind="click", **click)["dispatched"]
                result = pending.result(timeout=8)
        assert result["matched"] and not result["timed_out"], (kind, result)
        proof = b.content(result["file"])
        assert proof["suggested_filename"] == filename and proof["sha256"] == digest
        assert proof["bytes"] == len(payload)
        checked.append(kind)
    b.stage("H6", matched=checked, sha256=digest, suggested_filename=filename, timeouts=0)


def run(c):
    launcher(c)
    uploads(c)
    fills(c)
    frames(c)
    fresh_shadow_frames(c)
    actions(c)
    downloads(c)


if __name__ == "__main__":
    b.run, b.page, b.Handler = run, page, Local
    b.main()
