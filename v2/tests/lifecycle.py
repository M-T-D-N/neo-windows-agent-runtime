"""M2 real-browser lifecycle. Only loopback origins and the harness-owned profile."""
import asyncio
import hashlib
import json
import os
import subprocess as sp

import browser as b
import engine
from PIL import Image

original = b.page


def page(path):
    if path == "/events":
        return b"""<!doctype html><body><button id=hit>hit</button><input id=field>
          <input id=out><button id=warning onclick="alert('Saved token=private-value')">alert</button>
          <button id=ask onclick="out.value=String(confirm('Save record? password: private-value'))">confirm</button>
          <button id=twice onclick="out.value=[confirm('Save 1'),confirm('Save 2')].join()">twice</button>
          <button id=prompted onclick="out.value=String(prompt('Enter OTP 123456'))">prompt</button>
          <input id=reject oninput="this.value='changed'"><select id=sel onchange="this.value='yes'"><option>yes</option><option>no</option></select>
          <script>
          const scenario=location.hash.slice(1);
          function fire(e){
             if (!e.isTrusted) return;
             e.preventDefault();
             if(scenario==='remove')e.currentTarget.remove();
             if(scenario==='nav')location.assign('/destination');
             if(scenario==='close')window.close();
          }
          hit.onclick=fire;
          field.onkeydown=e=>{if(e.ctrlKey && e.key==='Enter')fire(e)};
          field.oninput=e=>{if(scenario==='type')e.currentTarget.remove()};
          </script>"""
    if path == "/message":
        return b"<script>alert('Saved secret: private-value')</script>done"
    if path == "/destination":
        return b"<main>destination</main>"
    if path == "/opener":
        return b"""<!doctype html><button id=login>login</button><input id=state value=0>
        <script>
        let n=0;
        login.onclick=e=>{
          if(!e.isTrusted)return;
          ++n;
          window.open('/step/'+n,'_blank','popup,width=460,height=600');
        };
        onmessage=e=>{ if(e.origin===location.origin&&e.data===n)state.value=String(n) };
        </script>"""
    if path.startswith("/step/"):
        i = int(path.split("/")[-1])
        if i % 2:
            return f"<script>opener.postMessage({i},location.origin);window.close()</script>".encode()
        return f"<script>location.replace('/bounce/{i}')</script>".encode()
    if path.startswith("/bounce/"):
        i = int(path.split("/")[-1])
        return f"<script>location.replace('/auth/{i}')</script>".encode()
    if path.startswith("/auth/"):
        i = int(path.split("/")[-1])
        return (f"""<iframe src="{b.site.replace('127.0.0.1','localhost')}/frame"></iframe>
        <script>window.onload=()=>setTimeout(()=>{{opener.postMessage({i},location.origin);window.close()}},900)</script>""").encode()
    if path == "/layout":
        return original("/").replace(b"</script>",b"""</script>
            <input id=sizes value=0><input id=hits value=0><button id=hit>Hit</button>
            <div id=up role=button tabindex=0>Upload</div><div role=button tabindex=0 id=down>Download</div>
            <script>
            onresize=()=>sizes.value=Number(sizes.value)+1;
            hit.onclick=e=>{if(e.isTrusted)hits.value=Number(hits.value)+1};
            for(const el of [up,down]){
              let good=0;
              el.onmousedown=e=>good=e.isTrusted?1:0;
              el.onmouseup=e=>good=good===1&&e.isTrusted?2:0;
              el.onclick=e=>{
                if(!e.isTrusted||good!==2)return;
                if(el===up){
                   const input=document.createElement('input');input.type='file';
                   input.onchange=document.querySelector('#file').onchange;
                   document.body.append(input);input.click();
                }else{
                   const a=document.createElement('a');a.href='/download';a.download='file.bin';a.click()
                }
              }
            }
            </script>""")
    if path == "/big":
        return (b"<main><h1>Large</h1><button id=start>Go</button>"
                b"<input id=secret type=password value='private-value'>"+b"<p>Example text</p>"*5500+b"</main>")
    return original(path)


def action(c, lease, ref, **args):
    return c.call("act", lease_id=lease, kind="click", ref=ref, **args)


async def one_entry(tab):
    # The harness opens about:blank first and then navigates, unlike a
    # script-closable auxiliary page. Chromium refuses window.close at length 2.
    rec,url=b.live()
    assert b.identity(rec["pid"])==rec
    async with b.aiohttp.ClientSession(trust_env=False) as http, http.ws_connect(url) as ws:
        async def send(i,method,params,sid=None):
            await ws.send_json({"id":i,"method":method,"params":params,**({"sessionId":sid} if sid else {})})
            while True:
                packet=await ws.receive_json(timeout=4)
                if packet.get("id")==i:
                    return packet["result"]
        sid=(await send(1,"Target.attachToTarget",{"targetId":tab["target_id"],"flatten":True}))["sessionId"]
        await send(2,"Page.resetNavigationHistory",{},sid)
        assert len((await send(3,"Page.getNavigationHistory",{},sid))["entries"])==1


def g1(c):
    results = {}
    for kind in ["click", "press", "type"]:
        for mode, expected in ([("type", "element_gone")] if kind == "type" else [
            ("remove", "element_gone"), ("nav", "navigated"), ("close", "target_closed")
        ]):
            tab = c.new("/events#"+mode)
            l = tab["lease_id"]
            if mode=="close": asyncio.run(one_entry(tab))
            args = {} if kind == "click" else {"value": "Control+Enter" if kind == "press" else "x"}
            v = c.call("act", lease_id=l, kind=kind, ref="#hit" if kind == "click" else "#field", **args)
            print("post", kind, mode, v.get("post_state"), flush=True)
            data = b.content(v)
            assert data["ok"] and data["dispatched"] and data["post_state"] == expected, data
            assert "not_clicked" not in data and v["dispatched"] and v["ok"]
            if mode == "close":
                b.wait(lambda: not any(t["targetId"] == tab["target_id"] for t in b.pages()))
            else:
                if mode == "nav":
                    b.wait(lambda: any(t["targetId"] == tab["target_id"] and t["url"] == b.site+"/destination" for t in b.pages()))
                b.physical_close(c, l)
            results[kind+"_"+mode] = expected
    b.stage("G1", states=results, not_clicked=0, unwind_masking=0)


def g4(c):
    tab = c.new("/events")
    l = tab["lease_id"]
    def click(ref, policy=None):
        opts = {"dialog_policy": policy} if policy is not None else {}
        return c.raw("act", lease_id=l, kind="click", ref=ref, **opts)

    def denied(r, kind, code="DIALOG_BLOCKED"):
        d = r["error"]["data"]
        assert d["code"] == code and d["dialog_type"] == kind and len(d["message"]) <= 256, d
        assert "private-value" not in str(d) and "123456" not in str(d)
        return d

    allow = {"accept_confirm_contains":"Save"}
    missing = c.raw("act", kind="select", ref="#sel", value="absent", lease_id=l)
    assert missing["error"]["data"] == {"code":"OPTION_NOT_FOUND","dispatched":False}, missing
    assert b.item_value(c,l,"#sel") == "yes"
    # A real selection that the page reverts must still report a dispatched mismatch.
    for kind, ref in [("select", "#sel"),("fill", "#reject")]:
        failed = c.raw("act", kind=kind, ref=ref, value="no", lease_id=l)
        assert failed["error"]["data"] == {"code":"READBACK_MISMATCH","dispatched":True}, failed
    assert not click("#missing")["error"]["data"]["dispatched"]
    alert = action(c, l, "#warning")
    assert alert["dialog"]["handled"] == "accepted" and "private-value" not in str(alert)
    plan = c.call("run_plan", lease_id=l, steps=[dict(op="click", ref="#warning", assert_no_dialog=True)])
    assert not plan["ok"] and plan["code"] == "DIALOG_BLOCKED", plan
    nav = c.new("/events")
    message = c.call("navigate",action="goto",lease_id=nav["lease_id"],url=b.site+"/message")
    assert message["navigated"] and message["dialog"]["handled"]=="accepted" and "private-value" not in str(message)
    b.physical_close(c,nav["lease_id"])
    print("alert ok",flush=True)
    assert denied(click("#ask"),"confirm")["handled"] == "dismissed"
    assert b.item_value(c,l,"#out") == "false"
    accepted = action(c,l,"#ask",dialog_policy=allow)
    assert accepted["dialog"]["handled"] == "accepted" and b.item_value(c,l,"#out") == "true"
    denied(click("#ask", {"accept_confirm_contains":"different"}),"confirm")
    denied(click("#twice",allow),"confirm")
    assert b.item_value(c,l,"#out") == "true,false"
    denied(click("#prompted",allow),"prompt")
    assert b.item_value(c,l,"#out") == "null"
    assert click("#ask",{"accept_confirm_contains":" "})["error"]["message"]=="INVALID_DIALOG_POLICY"
    print("confirm ok",flush=True)
    work = "dialog-probe"
    job = dict(work_key=work, idempotency_key=hashlib.sha256(work.encode()).hexdigest())
    w = c.new("/events", work_key=work)
    c.call("work_item",action="prepare",**job)
    request=dict(action="submit", lease_id=w["lease_id"],ref="#ask",endpoint=b.site+"/unknown",
                 receipt_url=b.site+"/absent",expected_sha256="1"*64,**job)
    assert "error" in c.raw("work_item",dialog_policy=allow,**request)
    assert c.call("work_item",action="status",**job)["state"]=="PREPARED"
    assert denied(c.raw("work_item",**request),"confirm")["submission_state"]=="NEEDS_RECONCILIATION"
    assert b.item_value(c,w["lease_id"],"#out")=="false"
    blocked=next(t for t in c.call("tabs",action="list")["tabs"] if t["target_id"]==w["target_id"])
    assert blocked["last_dialog"]["handled"]=="dismissed"
    print("work ok",flush=True)
    draft = c.new("/dirty")["lease_id"]
    assert b.fill(c,draft,"saved here")=="saved here"
    for p in (allow,{"mode":"defer"}):
        r=c.raw("navigate",action="goto",lease_id=draft,url=b.site+"/",dialog_policy=p)
        assert denied(r,"beforeunload")["handled"]=="dismissed"
        assert b.item_value(c,draft,"#i")=="saved here"
    # A deferred dialog belongs to this disposable profile, never a live session.
    start=b.clock()
    assert denied(click("#ask",{"mode":"defer"}),"confirm","DIALOG_DEFERRED")["handled"]=="deferred"
    elapsed=b.ms(start)
    assert elapsed < 1600,elapsed
    item=next(t for t in c.call("tabs",action="list")["tabs"] if t["target_id"]==tab["target_id"])
    assert item["last_dialog"]["handled"]=="deferred" and "private-value" not in str(item)
    b.stage("G4", beforeunload_denied=2, alert=True, navigate_alert=True, plan_failed=True, default_dismiss=True,
            matching=True,mismatch=True,once=True,prompt=True,work_item=True,deferred_ms=elapsed,
            missing_option_withheld=True,readback_errors_dispatched=2)


def g7(c):
    opener = c.new("/opener")
    l = opener["lease_id"]
    pid = b.live()[0]["pid"]
    seen = set()
    iframe = 0
    elapsed = []
    with b.Observe(pid) as obs:
        fg = b.u.GetForegroundWindow()
        for i in range(1,21):
            start=b.clock()
            action(c,l,"#login")
            child=c.call("wait_event",lease_id=l,event="popup_opened",timeout_ms=2500)
            assert child["matched"] and child["opener_id"] == opener["target_id"],child
            target=child["target_id"]
            assert target not in seen
            seen.add(target)
            if not i%2:
                def loaded():
                    return next((t for t in c.call("tabs",action="list")["tabs"] if
                        t["target_id"]==target and t["url"]==b.site+"/auth/"+str(i) and t["session_state"]=="ready"),None)
                row=b.wait(loaded,2)
                assert row["opener_id"]==opener["target_id"] and row["last_dialog"] is None
                frame=b.content(c.call("read",target_id=target,frame_path=[0]))
                assert any("#deep" in e["ref"] for e in frame["elements"])
                iframe+=1
            assert c.call("wait_event",target_id=target,event="target_closed",timeout_ms=3000)["closed"]
            b.wait(lambda:b.item_value(c,l,"#state")==str(i),2)
            elapsed.append(b.ms(start))
            assert not obs.changes and b.u.GetForegroundWindow()==fg,obs.events
    assert len(seen)==20 and iframe==10 and not obs.changes
    ghosts = seen.intersection(t for t, in b.rows("SELECT target_id FROM leases WHERE state='active'"))
    assert not ghosts, ghosts
    b.stage("G7",ghosts=len(ghosts),opened=len(seen),closed=len(elapsed),early=10,redirect_oopif=iframe,
            foreground_changes=obs.changes,opener_readbacks=len(elapsed),ms=elapsed)
    b.physical_close(c,l)


def g8(c):
    t=c.new("/layout")
    l=t["lease_id"]
    pid=b.live()[0]["pid"]
    h=b.wait(lambda:b.browser_hwnd(pid))
    b.u.ShowWindowAsync(h,4)  # SW_SHOWNOACTIVATE
    b.wait(lambda:not b.u.IsIconic(h) and b.u.IsWindowVisible(h))
    try:
        with b.Observe(pid):
            initial=b.geometry(h)
            before=int(b.item_value(c,l,"#sizes"))
            for _ in range(10):
                action(c,l,"#hit")
                assert b.geometry(h)==initial and not b.u.IsIconic(h)
            changes=int(b.item_value(c,l,"#sizes"))-before
        assert changes==0 and b.item_value(c,l,"#hits")=="10",changes
    finally:
        b.u.ShowWindowAsync(h,7)
        b.wait(lambda:b.u.IsIconic(h))
    print("visible ok",flush=True)
    with b.Observe(pid) as obs:
        fg=b.u.GetForegroundWindow()
        for _ in range(100):
            action(c,l,"#hit")
            assert b.u.IsIconic(h) and b.u.GetForegroundWindow()==fg, (
                b.u.IsIconic(h), b.owner(b.u.GetForegroundWindow()) == pid, obs.events)
        assert b.item_value(c,l,"#hits")=="110"
        file=b.root/"upload.png"
        Image.new("RGB",(9,7),"#123456").save(file)
        up=b.content(c.call("transfer",action="upload",lease_id=l,ref="#up",path=str(file),
                            endpoint=b.site+"/upload?draft=1",image_count=1))
        assert up["http"]==201 and up["image"]["width"]==9
        down=c.call("transfer",action="download",lease_id=l,ref="#down",url_contains="/download")
        proof=b.content(down["file"])
        assert proof["sha256"]==hashlib.sha256(engine.payload).hexdigest()
    assert not obs.changes and not obs.dialogs,obs.events
    b.physical_close(c,l)
    print("transfers ok",flush=True)
    l=c.new("/big")["lease_id"]
    sizes=[]
    for options in ({},{"compact":True}):
        result=c.call("snapshot",lease_id=l,**options)
        size=len(json.dumps(result).encode())
        sizes.append(size)
        data=b.content(result)
        assert size<1400000 and data["mode"]=="compact" and data["ax_bytes"]>1500000
        assert any(n["role"]=="heading" for n in data["ax"])
        assert any(e["ref"]=="#start" for e in data["elements"]) and "private-value" not in str(data)
    b.stage("G8",visible=10,rect=initial,geometry_changes=0,resizes=changes,minimized=100,foreground_changes=obs.changes,
            upload=up["http"],download_sha=proof["sha256"],file_dialogs=obs.dialogs,
            ax_bytes=data["ax_bytes"],compact_bytes=sizes)
    b.physical_close(c,l)


def script_popups():
    config = b.root/"test.toml"
    config.write_text("".join(k+"="+json.dumps(str(v))+"\n" for k, v in
        dict(browser_exe=b.neo, profile_dir=b.root/"unused", state_dir=b.root/"smoke-state").items()))
    env = dict(os.environ, NEO_CONFIG=str(config), NEO_LIFECYCLE_TRIAL=str(b.root/"trial"))
    r = sp.run(["cargo","test","--locked","--offline","-j","4","-p","neo-cdp","--features",
                "lifecycle-fixture","--lib","smoke::popup_test","--","--exact","--nocapture"],
               env=env, stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.STDOUT, timeout=150,
               creationflags=sp.CREATE_NO_WINDOW)
    (b.evidence/"popup-test.log").write_bytes(r.stdout)
    trial = b.root/"trial/profile"
    assert (trial/"fixture-home").is_dir()
    assert not (trial/".browseros/.browserclaw/harness-integrations/skills.json").exists()
    assert r.returncode == 0 and all(mark in r.stdout for mark in
        (b"1 passed", b"SMOKE_OK", b"POPUP_OK click", b"POPUP_OK press")), r.stdout[-1000:]
    b.stage("G1_script_popup", click=True, press=True, physical_closures=2,
            pid=int(r.stdout.split(b"SMOKE_OK ")[1].split()[0]))


def run(c):
    script_popups()
    c.new("")
    for f in [g1,g7,g8,g4]:
        f(c)


if __name__=="__main__":
    b.page=page
    b.Handler=engine.Local
    b.run=run
    b.main()
