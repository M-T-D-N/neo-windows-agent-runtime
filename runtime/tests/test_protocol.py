"""Protocol boundary regression checks. No live profiles, sites or credentials."""
import sys
import unittest
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import neo_protocol as protocol


class ProtocolTests(unittest.TestCase):
    def test_receipt_legacy_sentence_only_for_exact_uuid(self):
        valid, foreign = str(uuid4()), str(uuid4())
        for value in (valid, valid + '.'):
            self.assertTrue(protocol.receipt_matches(valid, value))
        for value in (None, '', foreign, foreign+'.', valid+'..', valid+' ', valid+'。', True, []):
            self.assertFalse(protocol.receipt_matches(valid, value))
        self.assertFalse(protocol.receipt_matches(None, None))
        self.assertFalse(protocol.receipt_matches('old', 'old.'))

    def test_session_labels(self):
        self.assertEqual(protocol.session_label("plain label"), "plain label")
        for first, second in (("메일 확인","메일 저장"),("予約","投稿"),("Neo 검색","Neo 작업")):
            label = protocol.session_label(first)
            self.assertRegex(label, '^[a-z0-9-]{1,32}$')
            self.assertNotEqual(label, protocol.session_label(second))
            self.assertEqual(label, protocol.session_label(first))
        for bad in ("!!!", "", "가"*65, "복구\n명령", "a\u202eb"):
            with self.assertRaises(ValueError):
                protocol.session_label(bad)

    def test_diagnostics_never_treat_a_block_as_success(self):
        for response, expected in [
            ({"decision":"block","pendingPageIds":[1]}, "protected"),
            ({"decision":"block","reason":"UpstreamError: Post-reset cleanup requires inventory_receipt"}, "receipt_required"),
            ({"decision":"block","reason":"ReadTimeout: "}, "timeout"),
            ({"cleanupVerified":False}, "unverified"),
            ({"decision":"block","reason":"unknown"}, "blocked"),
            ({"cleanupStatus":"deferred"}, "deferred"),
            ({"requestedActionExecuted":False}, "not_executed"),
            ({"matched":False}, "condition_unmet")]:
            self.assertEqual(protocol.classify({"structuredContent":response}),expected)
        self.assertEqual(protocol.classify({"isError":True,"content":[{"text":"OUTCOME_UNKNOWN: ..."}]}),"unknown")
        self.assertEqual(protocol.classify({"structuredContent":{"ok":False}}),"failed")

    def test_exact_window_rollover_and_equal_durations(self):
        metrics=protocol.Metrics(3)
        for i,(label,ms) in enumerate((('failed',2),('protected',3),('protected',3),('answered',8))):
            metrics.observe(label,ms/1000)
        self.assertEqual(metrics.report(),dict(observations=3,limit=3,p50Ms=3,p95Ms=8,
                                                outcomes={'protected':2,'answered':1}))

    def test_reject_unbounded_or_mutating_observation_plans(self):
        import neo_observation as o
        item=dict(page=1,url="https://example.org/",selectors=['.title'])
        for bad in ([item,item],[dict(item,page=True)],[dict(item,url="https://name@example.org")],
                    [dict(item,script="no")],[dict(item,selectors=[" "])],[dict(item,selectors=['li']*33)]):
            with self.assertRaises(ValueError):
                o.compile_plan(o.BATCH,{"pages":bad})
        for wait in (-1,True,10001):
            with self.assertRaises(ValueError):
                o.compile_plan(o.WAIT,{"pages":[item],"timeoutMs":wait})
        import json
        raw="a'\"});test();//"
        valid=o.compile_plan(o.BATCH,{"pages":[dict(item,selectors=[raw])]})
        payload,_,logic=valid['code'].partition(';\n')
        self.assertEqual(json.loads(payload.removeprefix('const plan='))['pages'][0]['selectors'],[raw])
        self.assertNotIn(raw,logic)


class BridgeProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_status_does_not_probe_or_dispatch(self):
        import neo_mcp_bridge as neo
        from unittest.mock import AsyncMock
        output=[]
        bridge=neo.Bridge('http://127.0.0.1:9010/mcp',output.append)
        self.addAsyncCleanup(bridge.close)
        bridge.guard_endpoint=AsyncMock(side_effect=AssertionError('endpoint probe'))
        await bridge.handle(dict(jsonrpc='2.0',id=1,method='tools/call',
                                 params={'name':'runtime_status','arguments':{}}))
        self.assertEqual(output[0]['result']['structuredContent']['loadedBuild'],neo.LOADED_BUILD)
        self.assertFalse(output[0]['result']['structuredContent']['browserProbed'])
        bridge.guard_endpoint.assert_not_awaited()

    async def test_legacy_period_and_echoed_metadata_preserve_the_dispatch_boundary(self):
        import neo_mcp_bridge as neo
        from unittest.mock import AsyncMock
        import httpx,json
        calls=[];output=[]
        def handler(request):
            calls.append(json.loads(request.content))
            return httpx.Response(200,json={'jsonrpc':'2.0','id':calls[-1]['id'],
                'result':{'content':[{'type':'text','text':'ok'}]}})
        bridge=neo.Bridge('http://127.0.0.1:9010/mcp',output.append,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        self.addAsyncCleanup(bridge.close)
        bridge.ensure_ready=AsyncMock()
        bridge.endpoint_epoch=1
        token=bridge.inventory_receipt=str(uuid4())
        def read(i,meta=None,**fields):
            return bridge.handle(dict(jsonrpc='2.0',id=i,method='tools/call',
                params={'name':'snapshot','arguments':dict(page=1,**fields),'_meta':meta or {}}))
        queued=read(0)
        await read(1,inventory_receipt=token+'.')
        await read(2,{neo.INVENTORY_META_KEY:token})
        self.assertEqual(len(calls),2)
        self.assertNotIn(token,json.dumps(calls))
        await read(3,{neo.INVENTORY_META_KEY:token},inventory_receipt='different')
        await queued
        await read(4,inventory_receipt=str(uuid4())+'.')
        self.assertEqual(len(calls),2)
        self.assertEqual(bridge.metrics.report()['outcomes']['receipt_required'],3)

    async def test_refresh_verified_module_only_at_safe_boundary(self):
        import json,os,shutil,tempfile
        import neo_mcp_bridge as neo
        import neo_refresh
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as tmp:
            root=Path(tmp).resolve()
            for name,path in neo_refresh.source_paths(neo.ROOT).items():
                (root/name).parent.mkdir(exist_ok=True)
                shutil.copyfile(path,root/name)
            (root/'neo_endpoint_identity.py').touch()
            plan=root/'runtime-plan.json'
            plan.write_text('{}')
            out=[]
            bridge=neo.Bridge('http://127.0.0.1:9010/mcp',out.append)
            self.addAsyncCleanup(bridge.close)
            bridge.initialize={'method':'initialize'}
            bridge.inventory_receipt='earlier'
            bridge.tool_session='preserved'
            old=neo_refresh.manifest(root)['build']
            refresh=neo_refresh.Refresh(root,plan,old)
            status=dict(jsonrpc='2.0',id=1,method='tools/call',params=dict(name='runtime_status',arguments={}))
            marker=root/'bridge-build.json'
            script=root/'neo_protocol.py'
            storage=root/'workspace_storage'/'atomic.py'
            original=storage.read_bytes()
            storage.write_bytes(original+b'\n# changed\n')
            marker.write_text(json.dumps(neo_refresh.manifest(root)))
            self.assertFalse(refresh.consider(bridge,status,[]))
            self.assertEqual(refresh.status,'restart_required')
            script.write_text(script.read_text(encoding="utf8")+"\nVERSION='refresh-test'\n",encoding="utf8")
            marker.write_text(json.dumps(neo_refresh.manifest(root)))
            self.assertFalse(refresh.consider(bridge,status,[]))
            self.assertEqual(refresh.status,'restart_required')
            storage.write_bytes(original)
            marker.write_text('{"abi":1,"build":"mismatch"}')
            self.assertFalse(refresh.consider(bridge,status,[]))
            marker.write_text(json.dumps(neo_refresh.manifest(root)))
            busy=Mock();busy.done.return_value=False
            self.assertFalse(refresh.consider(bridge,status,[busy]))
            from types import SimpleNamespace
            bridge.task_state=SimpleNamespace(record={'work_items':{'draft':{'pending':{'id':'a'}}}})
            self.assertFalse(refresh.consider(bridge,status,[]))
            self.assertEqual(refresh.status,'pending_work')
            bridge.task_state=None
            self.assertFalse(refresh.consider(bridge,dict(status,params=dict(name='act')),[]))
            plan.write_text('{"unexpected":"changed"}')
            self.assertFalse(refresh.consider(bridge,status,[]))
            plan.write_text('{}')
            self.assertEqual(bridge.inventory_receipt,'earlier')
            self.assertTrue(refresh.consider(bridge,status,[]),refresh.status)
            self.assertIsNone(bridge.inventory_receipt)
            self.assertTrue(bridge.reset_requires_inventory)
            self.assertEqual(bridge.tool_session,'preserved')
            self.assertIs(bridge.receipt_matches,bridge.handle.__func__.__globals__['neo_protocol'].receipt_matches)
            await bridge.handle(status)
            data=out[-1]['result']['structuredContent']
            self.assertEqual(data['version'],'refresh-test')
            self.assertFalse(data['reloadRequired'])
            self.assertNotEqual(data['loadedBuild'],old)
            self.assertNotEqual(protocol.VERSION,'refresh-test')

    async def test_boot_refuses_mixed_import_and_uses_pinned_sources(self):
        import os, json, shutil, subprocess, tempfile
        import neo_mcp_bridge as neo
        import neo_refresh
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as tmp:
            root=Path(tmp).resolve()
            for name,path in neo_refresh.source_paths(neo.ROOT).items():
                (root/name).parent.mkdir(exist_ok=True)
                shutil.copyfile(path,root/name)
            (root/'neo_endpoint_identity.py').touch()
            (root/'runtime-plan.json').write_text('{}')
            storage=root/'workspace_storage'/'atomic.py'
            original=storage.read_bytes()
            marker=root/'bridge-build.json'
            entry=root/'neo_mcp_bridge.py'
            def run():
                return subprocess.run([sys.executable,'-B',str(entry)],cwd=root,stdin=subprocess.DEVNULL,
                                      capture_output=True,timeout=20)
            marker.write_text(json.dumps(neo_refresh.manifest(root)))
            storage.write_bytes(original+b'\n# drift')
            self.assertIn(b'Mixed bridge installation before import',run().stderr)
            storage.write_bytes(original)
            with entry.open('a',encoding='utf8') as stream:
                stream.write("\nif __name__=='neo_mcp_bridge':\n"
                             "    (ROOT/'workspace_storage'/'atomic.py').write_bytes(b'# replacement')\n"
                             "    def start(*args): print('WRONG_START')\n")
            marker.write_text(json.dumps(neo_refresh.manifest(root)))
            mixed=run()
            self.assertNotEqual(mixed.returncode,0)
            self.assertIn(b'Mixed bridge installation during import',mixed.stderr)
            self.assertNotIn(b'WRONG_START',mixed.stdout)
