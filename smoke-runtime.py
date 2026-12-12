"""Exercise one isolated Neo runtime with the actual stdio bridge and editor."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import subprocess
import sys
import threading
from urllib.parse import urlsplit

import httpx
import psutil


def verify_multiline_editor(client, page, url):
    """Use only the private loopback fixture after its saved draft was verified."""
    # The renderer uses two LFs per paragraph; the fixture discards blank
    # lines. Only exact display text or exact plain paragraph lines may pass.
    for value, alter, accept in (
        ("one  two\nthree\nfour", False, True),
        ("one  two\n\nthree\n\nfour", False, True),
        ("one  two\n\nthree\nfour", False, False),
        ("one  two\n\n\nthree\n\nfour", False, False),
        ("one  two\nthree\nfour", True, False),
    ):
        if client.page(url) != page:
            raise RuntimeError("Fixture changed before editor test")
        setup = """const el=document.createElement('div');
            el.id='plain-editor'; el.contentEditable=true;
            el.setAttribute('role','textbox'); el.setAttribute('aria-label','Plain editor');
            el.className='ProseMirror'; el.style='min-height:100px;white-space:pre-wrap';
            document.body.prepend(el); el.dataset.edits='0';
            el.onbeforeinput=e=>{
              if(e.inputType!=='insertText'||!e.data)return;
              e.preventDefault(); el.dataset.edits=String(Number(el.dataset.edits)+1);
              el.replaceChildren(...e.data.split(/\\n+/).map(line=>{
                const p=document.createElement('p');p.textContent=line+(ALTER?'x':'');return p;}));
            };return true;"""
        client.tool("evaluate", page=page, code=setup.replace("ALTER", json.dumps(alter)), **client.page_args)
        snap = client.tool("snapshot", page=page, **client.page_args)
        m = re.search(r'textbox "Plain editor"[^\n]*?ref=(e\d+)', snap['content'][0]['text'])
        if not m:
            raise RuntimeError("Fixture textbox unavailable")
        try:
            client.tool("act", kind="fill", fields=[{"ref":m[1], "value":value}],
                        page=page, **client.page_args)
        except RuntimeError as error:
            if accept or "did not retain the requested value" not in str(error):
                raise
        else:
            if not accept:
                raise RuntimeError("Altered editor content was accepted")
        verify = """const el=document.getElementById('plain-editor');
            const lines=Array.from(el.children,p=>p.textContent);
            const want=['one  two','three','four'].map(t=>t+(ALTER?'x':''));
            const ok=JSON.stringify(lines)===JSON.stringify(want)&&el.dataset.edits==='1';
            el.remove();return ok?'single-edit-verified':'failed';"""
        reply = client.tool("evaluate", page=page, code=verify.replace("ALTER", json.dumps(alter)), **client.page_args)
        if "single-edit-verified" not in reply["content"][0]["text"]:
            raise RuntimeError("Expected exactly one native edit")


class Client:
    def __init__(self, runtime, env, client):
        self.runtime, self.env, self.client = runtime, env, client
        self.task_id = "00000000-0000-4000-8000-000000000081"
        self.replies = queue.Queue()
        self.page_args = {}
        self.sequence = 0

    def __enter__(self):
        self.process = subprocess.Popen(
            [sys.executable, "-B", "-X", "utf8", str(self.runtime / "neo_mcp_bridge.py"),
             "--client", self.client, "--task-id", self.task_id],
            cwd=self.runtime, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW,
        )
        def read():
            for line in self.process.stdout:
                self.replies.put(line)
            self.replies.put(None)
        threading.Thread(target=read, daemon=True).start()
        try:
            self.call("initialize", protocolVersion="2025-06-18", capabilities={},
                      clientInfo={"name": "isolated-neo-smoke", "version": "1"})
        except Exception:
            self.__exit__(*sys.exc_info())
            raise
        return self

    def __exit__(self, *exc):
        self.process.stdin.close()
        try:
            code = self.process.wait(timeout=15)
            if code and not exc[0]:
                raise RuntimeError(f"Bridge exited with {code}")
        finally:
            if self.process.poll() is None:
                self.process.terminate()
                self.process.wait(timeout=10)
            self.process.stdout.close()

    def call(self, method, **params):
        self.sequence += 1
        request = {"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params}
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        while True:
            raw = self.replies.get(timeout=75)
            if raw is None:
                raise RuntimeError("Stdio bridge closed while a reply was pending")
            reply = json.loads(raw)
            if reply.get("id") == self.sequence:
                if reply.get("error") or reply["result"].get("isError"):
                    raise RuntimeError(str(reply))
                return reply["result"]

    def tool(self, name, /, **args):
        return self.call("tools/call", name=name, arguments=args)

    def page(self, url):
        result = self.tool("tabs", action="list")
        body = "\n".join(item["text"] for item in result["content"] if item.get("type") == "text")
        for key, pattern in (("session", r"browseros-neo session:\s+([0-9a-f-]+)"),
                             ("inventory_receipt", r"inventory_receipt:\s+([0-9a-f-]+)")):
            if match := re.search(pattern, body):
                self.page_args[key] = match[1]
        ids = re.findall(r"^\[(\d+)\] " + re.escape(url) + r"\s", body, re.M)
        if len(ids) > 1:
            raise RuntimeError("The fixture opened duplicate pages")
        return int(ids[0]) if ids else None

    def run(self, page_id, code):
        out = self.tool("run", code=f"const p=browser.page({page_id}); {code}", **self.page_args)
        return json.dumps(out)

    def cleanup(self, action, **args):
        reply = self.tool("workspace_cleanup", action=action, task_id=self.task_id, **args)
        return reply.get("structuredContent") or json.loads(reply["content"][0]["text"])


def verify_observations(client,page,url):
    import time
    status = client.tool("runtime_status")["structuredContent"]
    if status['reloadRequired'] or status['browserProbed']:
        raise RuntimeError("Unexpected bridge generation or startup")
    client.tool('name_session',name='브라우저 시험',**client.page_args)
    job = dict(page=page,url=url,selectors=['#title'])
    def value(name,**args):
        reply = client.tool(name,**args,**client.page_args)
        data = reply.get("structuredContent") or {}
        if data.get('ok') is not True:
            raise RuntimeError("Observation did not complete: "+str(reply)[:700])
        return data["value"]
    if not value('wait_until',pages=[job],timeoutMs=2000)['matched']:
        raise RuntimeError("Missing fixture field")
    if value('wait_until',pages=[dict(job,selectors=['#not-present'])],timeoutMs=150)['matched']:
        raise RuntimeError("A timeout was treated as a match")
    # Run the exact generated expression in the fixture renderer. Start a
    # synchronous 150 ms task immediately after arming it so neither the
    # observer nor the expiry timer can run until the new element exists.
    import runpy
    compile_plan=runpy.run_path(str(client.runtime/'neo_observation.py'))['compile_plan']
    for budget,expected_match in [(100,False),(500,True)]:
        test_job=dict(job,selectors=['#fixture-late'])
        probe=compile_plan('wait_until',dict(pages=[test_job],timeoutMs=budget))
        marker='contextId:world.executionContextId,expression,'
        if probe['code'].count(marker)!=1:
            raise RuntimeError("Unexpected observation call")
        wrapper="""contextId:world.executionContextId,expression:
          '(async()=>{const observing='+expression+';'+
          'const start=performance.now();while(performance.now()-start<150){}'+
          'const el=document.createElement("div");el.id="fixture-late";el.textContent="ready";document.body.appendChild(el);'+
          'try{return await observing;}finally{el.remove();}})()',"""
        probe['code']=probe['code'].replace(marker,wrapper)
        if value('run',**probe)['matched'] is not expected_match:
            raise RuntimeError("Late observer crossed the monotonic deadline")
    client.run(page, """return (await p.evaluate(()=>{
        const host=document.createElement('aside');host.id='fixture-rows';
        for(let i=0;i<100;i++){const row=document.createElement('div');
        row.className='probe-row';row.innerText='row-'+i;host.appendChild(row);}
        document.body.appendChild(host);
        return host.childElementCount;
    })).value;""")
    start=time.perf_counter()
    rows=value('observe_many',pages=[dict(job,selectors=['.probe-row'])])
    seconds=time.perf_counter()-start
    expected=['row-'+str(i) for i in range(100)]
    if rows[0]['result'][0] != dict(count=100,text=expected,truncated=False):
        raise RuntimeError("Missing, reordered or truncated rows")
    baseline = {}
    if os.environ.get('NEO_SMOKE_BENCHMARK') == '1':
        start=time.perf_counter()
        one=value('run',code=f"return (await browser.page({page}).evaluate(()=>Array.from(document.querySelectorAll('.probe-row'),x=>x.innerText))).value;")
        baseline["existingBulkSeconds"]=round(time.perf_counter()-start,4)
        start=time.perf_counter()
        serial=[value('run',code=f"return (await browser.page({page}).evaluate(()=>document.querySelectorAll('.probe-row')[{i}].innerText)).value;") for i in range(100)]
        baseline["serialSeconds"]=round(time.perf_counter()-start,4)
        if serial!=expected or one!=expected:
            raise RuntimeError("Benchmark content mismatch")
    peer_url=url+'#peer'
    client.tool('tabs',action='new',url=peer_url,**client.page_args)
    peer=client.page(peer_url)
    if not peer or peer==page:
        raise RuntimeError("Missing independent observation page")
    pair=value('observe_many',pages=[dict(job,selectors=['.probe-row']),
                                     dict(page=peer,url=peer_url,selectors=['.probe-row'])])
    if [p['page'] for p in pair]!=[page,peer] or [p['result'][0]['count'] for p in pair]!=[100,0]:
        raise RuntimeError("Observations crossed physical pages")
    client.tool('tabs',action='close',page=peer,**client.page_args)
    if client.page(peer_url) is not None or client.page(url)!=page:
        raise RuntimeError("Peer cleanup changed primary fixture tab")
    client.run(page,"return await p.evaluate(()=>{setTimeout(()=>document.querySelector('#fixture-rows').className='ready',1200);return true;});")
    if not value('wait_until',pages=[dict(job,selectors=['#fixture-rows.ready'])],timeoutMs=4000)['matched']:
        raise RuntimeError("Late readiness missed")
    client.run(page,"""return await p.evaluate(()=>{
        const node=document.querySelector('#fixture-rows');
        node.style.visibility='hidden';
        node.animate([{visibility:'visible'},{visibility:'visible'}],
            {delay:1300,duration:1500,fill:'none'});
        return true;
    });""")
    if not value('wait_until',pages=[dict(job,selectors=['#fixture-rows'])],timeoutMs=4500)['matched']:
        raise RuntimeError("Transient CSS visibility missed without a DOM mutation")
    client.run(page,"return await p.evaluate(()=>document.getElementById('fixture-rows').remove());")
    return dict(observationRows=100, batchSeconds=round(seconds,4), conditionTimeoutVerified=True, cssOnlyVisible=True,
                rendererDelayMs=150, deadlineBudgetsVerified=[100,500],
                loadedBuild=status['loadedBuild'], unicodeLabel=True, independentPages=True, **baseline)


def exercise(runtime, plan, client_kind, fixture_root, env):
    sys.path.insert(0, str(runtime))
    from web_automation.fixture import Fixture

    proxy = urlsplit(plan["mcp_endpoint"])
    ports = {proxy.port, int(plan["cdp_port"]), int(plan["backend_port"])}
    states = [Path(plan[name]).resolve() for name in ("profile_root", "server_state_root", "ledger_root")]
    if (proxy.hostname != "127.0.0.1" or len(ports) != 3 or ports & {9010, 9111, 9210}
        or len(set(states)) != 3 or any(not state.is_relative_to(runtime.parent) for state in states)):
        raise ValueError("Use a task-owned isolated runtime with separate local state and unused nonproduction ports.")

    def listeners():
        return {conn.laddr.port: conn.pid for conn in psutil.net_connections(kind="tcp")
                if conn.status == psutil.CONN_LISTEN and conn.laddr.port in ports}

    def command(args, timeout):
        result = subprocess.run(args, cwd=runtime, env=env, capture_output=True,
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=timeout)
        if result.returncode:
            raise RuntimeError(result.stderr.decode("utf-8", errors="replace")
                               + result.stdout.decode("utf-8", errors="replace"))
        return result.stdout

    def start():
        command(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-File", str(runtime / "start-neo.ps1"), "-Background"], 95)

    def stop():
        status = json.loads(command([sys.executable, "-B", "-X", "utf8",
                                     "stop-neo.py", "--confirmed-safe"], 130))
        if not status["browserClosed"] or status["browserExitCode"] or status["serverExitCode"] or listeners():
            raise RuntimeError(f"Isolated browser did not stop cleanly: {status}")
        return status

    def diagnose():
        return json.loads(command(["powershell.exe", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", str(runtime / "diagnose-neo.ps1")], 20))

    def session_counts():
        path = Path(plan["server_state_root"]) / "browserclaw.sqlite"
        with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
            return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("agent_session_starts", "agent_session_ends"))

    def target(http, url):
        response = http.get(f"http://127.0.0.1:{plan['cdp_port']}/json/list")
        response.raise_for_status()
        matches = [item["id"] for item in response.json() if item["url"] == url and item["type"] == "page"]
        if len(matches) != 1:
            raise RuntimeError(f"Expected one physical fixture tab, found {len(matches)}")
        return matches[0]

    if listeners() or fixture_root.exists() or (states[0] / "Local State").exists():
        raise ValueError("Use fresh fixture state, profile, and isolated ports.")
    server = Fixture(fixture_root).server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/"
    read_draft = "return (await p.evaluate(()=>document.querySelector('#title').value)).value;"
    evidence = {}
    try:
        closed = diagnose()
        if closed["connectionCode"] != "MCP_NOT_LISTENING" or closed["mcpProbeRequested"] or listeners():
            raise RuntimeError(f"Unexpected diagnostic for stopped instance: {closed}")
        start()
        counts = session_counts()
        running = diagnose()
        if (running["connectionCode"] != "MCP_LISTENER_PRESENT_NOT_PROBED"
            or running["mcpProbeRequested"] or running["mcpReady"] is not None or session_counts() != counts):
            raise RuntimeError(f"Local diagnosis changed MCP session state or probed readiness: {running}")
        evidence["localDiagnosticsPreservedSessions"] = True
        with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as http:
            with Client(runtime, env, client_kind) as client:
                if client.page(url) is not None:
                    raise RuntimeError("Start the smoke test with a fresh profile.")
                client.tool("tabs", action="new", url=url, **client.page_args)
                page = client.page(url)
                evidence.update(verify_observations(client,page,url))
                client.run(page, "await p.waitForSelector('#title'); await p.evaluate(()=>{"
                           "const title=document.querySelector('#title'); title.value='neo-saved-draft';"
                           "document.querySelector('#rich').innerText='Synthetic body';"
                           "title.dispatchEvent(new Event('input',{bubbles:true}));"
                           "});")
                original = target(http, url)
                draft_url = url + "api/drafts/synthetic-demo"
                if http.get(draft_url).status_code != 404 or "neo-saved-draft" not in client.run(page, read_draft):
                    raise RuntimeError("No unsaved draft to preserve")
                # A maintenance caller holds a restart while current input is dirty.
                # Leaving the stdio connection simulates a host reconnect during that hold.
                before_reconnect = listeners()
            with Client(runtime, env, client_kind) as client:
                page = client.page(url)
                if target(http, url) != original or listeners() != before_reconnect:
                    raise RuntimeError("Reconnect replaced a tab or browser process")
                if "neo-saved-draft" not in client.run(page, read_draft) or http.get(draft_url).status_code != 404:
                    raise RuntimeError("Reconnect lost the unsaved draft")
                evidence.update(unsavedDraftPreserved=True, samePhysicalTargetAfterReconnect=True)
                saved = client.run(page, r"""const s=await p.snapshot();
                    const m=s.text.match(/button "Save draft".*?\[ref=(e\d+)\]/);
                    if(!m)throw new Error("Save control unavailable");
                    await p.click(m[1]); return await p.waitForText("Draft saved");""")
                if not re.search(r'"matched"\s*:\s*true', saved.replace(r'\"', '"')):
                    raise RuntimeError(f"Editor did not confirm saving: {saved}")
                response = http.get(draft_url)
                response.raise_for_status()
                if response.json()["title"] != "neo-saved-draft":
                    raise RuntimeError("Saved draft did not match")
                evidence["savedDraftReadback"] = True
            evidence["firstStop"] = stop()
            start()
            with Client(runtime, env, client_kind) as client:
                page = client.page(url)
                if page is None:
                    raise RuntimeError("The fixture did not restore")
                restored = target(http, url)
                preview = client.cleanup("resume")
                if "Explicit human designation required" in preview.get("reason", ""):
                    prior, = json.loads(preview["reason"].split("candidates: ", 1)[1])
                    candidate, = prior["candidates"]
                    if (candidate["blockedByOwner"] or len(candidate["pages"]) != 1
                        or candidate["pages"][0] != {"url": url, "targetId": restored}):
                        raise RuntimeError("Unexpected restoration candidates")
                    client.cleanup("resume", recovery={"prior_group_id": prior["priorGroupId"],
                        "group_id": candidate["groupId"], "pages": candidate["pages"],
                        "reason": "This invocation owns the exact isolated synthetic fixture group."})
                page = client.page(url)
                client.run(page, r"""await p.waitForSelector('#reopen');
                    const s=await p.snapshot();
                    const m=s.text.match(/button "Reopen saved draft".*?\[ref=(e\d+)\]/);
                    if(!m)throw new Error("Reopen control unavailable");
                    await p.click(m[1]); return await p.waitForText("Saved draft reopened");""")
                if ("neo-saved-draft" not in client.run(page, read_draft)
                    or response.json()["title"] != http.get(draft_url).json()["title"]):
                    raise RuntimeError("Saved draft did not reopen after browser restart")
                verify_multiline_editor(client, page, url)
                evidence.update(plainParagraphsVerified=True, alteredInputRejected=True,
                                exactDoubleNewlinesPreserved=True, droppedBlankLinesRejected=True)
                client.tool("tabs", action="close", page=page, **client.page_args)
                if client.page(url) is not None or any(
                    item["id"] == restored for item in http.get(f"http://127.0.0.1:{plan['cdp_port']}/json/list").json()
                ):
                    raise RuntimeError("The owned fixture tab is still present")
                check = client.cleanup("check")
                if check.get("decision") == "block" or check.get("cleanupVerified") is False:
                    raise RuntimeError(f"Cleanup still pending: {check}")
                evidence.update(reusedRestoredTab=True, ownedTabClosed=True)
            evidence["finalStop"] = stop()
            if evidence["firstStop"]["browserPid"] == evidence["finalStop"]["browserPid"]:
                raise RuntimeError("No actual browser process replacement observed")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        if listeners():
            stop()
    return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--client", choices=("codex", "agy"), required=True)
    args = parser.parse_args()
    runtime = args.runtime.resolve(strict=True)
    plan = json.loads((runtime / "runtime-plan.json").read_text(encoding="utf-8"))
    scratch = Path(plan["scratch_root"]).resolve(strict=True)
    if not scratch.is_relative_to(runtime.parent):
        raise ValueError("The isolated scratch must be inside the runtime's parent.")
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"PSMODULEPATH", "PYTHONPATH", "PYTHONHOME", "CODEX_THREAD_ID",
                                  "WORKSPACE_NEO_TASK_ID", "WORKSPACE_NEO_EXECUTION_ID"}}
    env.update({key: str(scratch) for key in ("TEMP", "TMP", "TMPDIR")})
    evidence = exercise(runtime, plan, args.client, scratch / "smoke-fixture", env)
    print(json.dumps(evidence))
