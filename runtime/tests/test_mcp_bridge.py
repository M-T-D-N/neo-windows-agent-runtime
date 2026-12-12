import asyncio
import json
import sys
import subprocess
import os
from pathlib import Path
import tempfile
import unittest
from queue import Queue
from threading import Thread

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from neo_mcp_bridge import Bridge, SESSION_META_KEY, TOOL_PROTOCOL, UpstreamError, WINDOW_BLOCK_META_KEY
import neo_mcp_bridge

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {},
    "clientInfo": {"name": "codex-test", "version": "1"}}}
CALL = {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "run", "arguments": {"code": "return 1"}}}

class StdioEncodingTests(unittest.TestCase):
    def start_isolated_bridge(self, root, task_id=None, client='agy'):
        plan = root / 'runtime-plan.json'
        plan.write_text(json.dumps({
            'mcp_endpoint': 'http://127.0.0.1:1/mcp',
            'server_override': {'sha256': json.loads(
                (Path(neo_mcp_bridge.__file__).parent / 'official-tools.json').read_text(encoding='utf-8')
            )['server_sha256']},
            'ledger_root': str(root / 'ledger'),
            'server_state_root': str(root / 'server'),
        }), encoding='utf-8')
        environment = dict(os.environ, PYTHONUTF8='0', PYTHONIOENCODING='cp949')
        environment.pop('WORKSPACE_NEO_TASK_ID', None)
        environment.pop('CODEX_THREAD_ID', None)
        program = """
import asyncio, sys
from pathlib import Path
import neo_mcp_bridge as neo
plan = Path(sys.argv.pop(1))
sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')
with asyncio.Runner(loop_factory=getattr(neo, 'GuardedProactorEventLoop', None)) as runner:
    runner.run(neo.main(plan))
"""
        command = [sys.executable, '-B', '-c', program, str(plan), '--client', client]
        if task_id:
            command.extend(['--task-id', task_id])
        return subprocess.Popen(command,
                                cwd=Path(neo_mcp_bridge.__file__).parent, env=environment,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_real_initialize_uses_utf8_even_with_windows_legacy_encoding(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('WEB_AUTOMATION_TEST_ROOT')) as folder:
            root = Path(folder)
            with self.start_isolated_bridge(root) as process:
                try:
                    stdout, stderr = process.communicate((json.dumps(INIT) + '\n').encode('utf-8'), timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                    raise
                self.assertEqual(process.returncode, 0, stderr)
                reply = json.loads(stdout.decode('utf-8'))
                self.assertNotIn('error', reply)
                self.assertEqual(reply['result']['serverInfo']['name'], 'browseros-neo')
                record = json.loads((root / 'server/logs/bridge-exit-agy-unbound.json').read_text(encoding='utf-8'))
                self.assertEqual(record['reason'], 'host_stdin_eof')
                # On Windows a virtualenv redirector may be the direct parent.
                self.assertIn(process.pid, (record['pid'], record['parent_pid']))
                self.assertEqual(record['active_tool_handlers'], 0)

    def test_real_stdio_omits_and_blocks_human_help_for_both_clients_while_offline(self):
        names = ('request_human_help', 'await_human_help')
        for client in ('codex', 'agy'):
            with self.subTest(client=client), tempfile.TemporaryDirectory(
                dir=os.environ.get('WEB_AUTOMATION_TEST_ROOT')
            ) as folder:
                requests = [INIT, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}]
                requests.extend(dict(CALL, id=number, params={'name': name, 'arguments': {}})
                                for number, name in enumerate(names, 3))
                with self.start_isolated_bridge(Path(folder), client=client) as process:
                    lines = Queue()

                    def read_replies():
                        for line in process.stdout:
                            lines.put(line)

                    Thread(target=read_replies, daemon=True).start()
                    replies = {}
                    try:
                        for request in requests:
                            process.stdin.write((json.dumps(request) + '\n').encode('utf-8'))
                            process.stdin.flush()
                            reply = json.loads(lines.get(timeout=10))
                            self.assertEqual(reply['id'], request['id'])
                            replies[reply['id']] = reply['result']
                        process.stdin.close()
                        self.assertEqual(process.wait(timeout=10), 0, process.stderr.read())
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.wait(timeout=10)
                instructions = replies[1]['instructions']
                self.assertIn('ask in chat', instructions)
                self.assertTrue(all(name not in instructions for name in names))
                tools = {tool['name'] for tool in replies[2]['tools']}
                self.assertTrue({'tabs', 'run', 'workspace_cleanup'}.issubset(tools))
                self.assertTrue(tools.isdisjoint(names))
                for number in (3, 4):
                    result = replies[number]
                    self.assertTrue(result['isError'])
                    self.assertEqual(result['structuredContent'], dict(
                        code='NEO_HUMAN_HELP_DISABLED', requestedActionExecuted=False))

    def test_closed_host_output_logs_bound_exit_without_request_contents(self):
        task_id = 'c858215e-f9cc-4376-bca1-cfd82896f849'
        marker = 'SYNTHETIC_PRIVATE_TOOL_INPUT'
        request = {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {
            'name': 'workspace_cleanup', 'arguments': {'action': 'begin', 'task_id': task_id},
            '_meta': {'clientContext': marker}}}
        with tempfile.TemporaryDirectory(dir=os.environ.get('WEB_AUTOMATION_TEST_ROOT')) as folder:
            root = Path(folder)
            with self.start_isolated_bridge(root, task_id) as process:
                try:
                    process.stdout.close()
                    process.stdin.write((json.dumps(request) + '\n').encode('utf-8'))
                    process.stdin.flush()
                    self.assertEqual(process.wait(timeout=15), 74)
                finally:
                    if process.poll() is None:
                        process.kill()
                log, = (root / 'server/logs').glob('bridge-exit-agy-*.json')
                self.assertRegex(log.name, r'^bridge-exit-agy-(0[0-9]|[1-5][0-9]|6[0-3])\.json$')
                raw = log.read_text(encoding='utf-8')
                self.assertNotIn(task_id, raw)
                self.assertNotIn(marker, raw)
                record = json.loads(raw)
                self.assertEqual(set(record), {'time_utc', 'started_at_utc', 'pid', 'parent_pid',
                                               'client', 'reason', 'active_tool_handlers'})
                self.assertEqual(record['reason'], 'host_stdout_write_failed')
                self.assertEqual(record['active_tool_handlers'], 0)


def response(request, result=None, status=200, session="first"):
    message = json.loads(request.content)
    value = ((result or {}).get('structuredContent') or {}).get('value')
    if (isinstance(value, dict) and 'pages' in value and 'targets' not in value
            and 'Target.getTargets' in (message.get('params',{}).get('arguments',{}).get('code') or '')):
        value['targets'] = [p['targetId'] for p in value['pages'] if p.get('targetId')]
    return httpx.Response(status, headers={"Mcp-Session-Id": session}, json={
        "jsonrpc": "2.0", "id": message.get("id"), "result": result or {}})


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_closed_parent_with_used_user_child_reconciles_without_claiming(self):
        import tempfile
        from unittest.mock import AsyncMock
        task='00000000-0000-4000-8000-000000000001'
        parent=dict(pageId=1,tabId=101,targetId='parent',groupId='g',url='https://example.com/parent',ownership='mine')
        child=dict(pageId=2,tabId=202,targetId='child',groupId='g',url='https://example.com/child',ownership='user',ownerAgentId=None)
        for prior_closed, same_url in ((False, False), (True, False), (False, True), (True, True)):
            child['url'] = parent['url'] if same_url else 'https://example.com/child'
            with self.subTest(prior_closed=prior_closed, same_url=same_url), tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
                pages=[child] if prior_closed else [parent,child]
                groups=[dict(groupId='g',title='session',tabIds=[p['tabId'] for p in pages])]
                actions=[]
                def handler(request):
                    rpc=json.loads(request.content);name=rpc['params']['name'];args=rpc['params']['arguments']
                    if name=='tabs':
                        actions.append(args['action']);self.assertEqual(args['action'],'close');self.assertEqual(args['page'],1)
                        pages.remove(parent);groups[0]['tabIds']=[202]
                        return response(request,dict(content=[dict(type='text',text='closed page 1')]))
                    code=args['code']
                    value=(dict(pages=list(pages),groups=groups,targets=[p['targetId'] for p in pages])
                           if 'Browser.getTabGroups' in code else
                           dict(pages=list(pages),tabs=list(pages),targets=[p['targetId'] for p in pages])
                           if 'Browser.getTabs' in code else list(pages))
                    return response(request,dict(structuredContent=dict(ok=True,value=value)))
                output=[];bridge=Bridge('http://127.0.0.1:9010/mcp',output.append,state_root=root,task_id=task,
                    client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
                bridge.initialize=INIT;bridge.tool_session='original';bridge.ensure_ready=AsyncMock()
                bridge.task_state.save('original',[parent],[dict(groupId='g',title='session',tabIds=[101,202])])
                used=dict(targetId='child',tabId=202,url=child['url'],purpose='Inspect the link-opened child')
                bridge.task_state.record['used_tabs']=[used];bridge.cleanup.used={'child':used}
                try:
                    if prior_closed:
                        recovery=dict(prior_group_id='g',group_id='g',pages=[dict(targetId='child',url=child['url'])],
                                      reason='Human approved cleanup of the already registered child')
                        await bridge.prepare_task(recovery=recovery)
                    else:
                        await bridge.handle(dict(jsonrpc='2.0',id=12,method='tools/call',
                            params=dict(name='tabs',arguments=dict(action='close',page=1))))
                        self.assertNotIn('WORKSPACE_TRACKING_FAILED',json.dumps(output[-1]))
                    self.assertEqual(bridge.task_state.record['pages'],[])
                    await bridge.handle(dict(jsonrpc='2.0',id=13,method='tools/call',
                        params=dict(name='workspace_cleanup',arguments=dict(action='resume',task_id=task))))
                    check=output[-1]['result']['structuredContent']
                    self.assertFalse(check.get('pendingReconciliationGroups'))
                    self.assertEqual(check['pendingUsedTargetIds'],['child'])
                    self.assertEqual(child['ownership'],'user')
                    self.assertEqual(actions,[] if prior_closed else ['close'])
                    self.assertEqual(pages,[child])
                finally:
                    await bridge.close()

    async def test_known_user_sibling_cannot_fall_back_to_url_reclaim(self):
        import tempfile
        from unittest.mock import AsyncMock
        task='00000000-0000-4000-8000-000000000001'
        parent=dict(pageId=1,tabId=101,targetId='parent',groupId='g',url='https://example.com/same',ownership='mine')
        child=dict(pageId=2,tabId=202,targetId='child',groupId='g',url=parent['url'],ownership='user',ownerAgentId=None)
        for case in ('unregistered','url_mismatch','tab_mismatch','current_tab_mismatch','foreign_alias','raw_parent_sdk_missing'):
            with self.subTest(case=case), tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
                current=dict(child, tabId=303 if case=='current_tab_mismatch' else 202)
                pages=[current]
                if case=='foreign_alias':pages.append(dict(current,pageId=3,ownership='other-agent',ownerAgentId='foreign'))
                groups=[dict(groupId='g',title='session',tabIds=[current['tabId']])]
                actions=[]
                targets=['parent','child'] if case=='raw_parent_sdk_missing' else ['child']
                def handler(request):
                    rpc=json.loads(request.content);name=rpc['params']['name']
                    if name!='run':actions.append(name);raise AssertionError('Reclaim/create/close must not dispatch')
                    return response(request,dict(structuredContent=dict(ok=True,value=dict(pages=pages,groups=groups,targets=targets))))
                output=[];bridge=Bridge('http://127.0.0.1:9010/mcp',output.append,state_root=root,task_id=task,
                    client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
                bridge.initialize=INIT;bridge.tool_session='original';bridge.ensure_ready=AsyncMock()
                bridge.task_state.save('original',[parent],[dict(groupId='g',title='session',tabIds=[101,202])])
                used=dict(targetId='child',tabId=303 if case=='tab_mismatch' else 202,
                          url='https://example.com/changed' if case=='url_mismatch' else child['url'],purpose='Known user sibling')
                bridge.task_state.record['used_tabs']=[] if case=='unregistered' else [used]
                bridge.task_state._write_record()
                path=Path(root)/(task+'.json');before=path.read_bytes()
                try:
                    candidates,conflicts=bridge.task_state.reconciliation(pages,groups,native_targets=targets)
                    self.assertEqual(candidates,[]);self.assertTrue(conflicts)
                    with self.assertRaisesRegex(UpstreamError,'ownership reconciliation'):
                        await bridge.prepare_task()
                    await bridge.handle(dict(jsonrpc='2.0',id=12,method='tools/call',params=dict(name='workspace_cleanup',arguments=dict(action='resume',task_id=task))))
                    self.assertIn('block',json.dumps(output[-1]))
                    self.assertEqual(actions,[])
                    self.assertEqual(path.read_bytes(),before)
                    self.assertEqual(current['ownership'],'user')
                finally:
                    await bridge.close()

    async def test_inventory_disagreement_preserves_saved_record_unless_absence_proven(self):
        import tempfile
        task='00000000-0000-4000-8000-000000000001'
        a=dict(pageId=1,targetId='a',groupId='a-group',url='https://example.com/a',ownership='mine')
        b=dict(pageId=2,targetId='b',groupId='b-group',url='https://example.com/b',ownership='mine')
        groups=[dict(groupId=p['groupId'],title='same title') for p in [a,b]]
        for evidence in ({'absent':[],'present':'a'}, {}, {'absent':[]}, {'absent':['different']},
                         {'absent':['a'],'present':'a'}, {'absent':['a']}):
            with self.subTest(evidence=evidence), tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
                calls=[]
                def handler(request):
                    code=json.loads(request.content)['params']['arguments']['code'];calls.append(code)
                    value=(dict(pages=[a,b],groups=groups[1:],targets=['b'])
                           if 'Target.getTargets' in code else evidence)
                    return response(request,dict(structuredContent=dict(ok=True,value=value)))
                bridge=Bridge('http://127.0.0.1:9010/mcp',lambda x:None,state_root=root,task_id=task,
                    client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
                bridge.initialize=INIT;bridge.tool_session='original'
                bridge.task_state.save('original',[a,b],groups)
                path=Path(root)/(task+'.json');before=path.read_bytes()
                try:
                    if evidence == {'absent':['a']}:
                        await bridge.remember_task()
                        self.assertEqual([p['targetId'] for p in json.loads(path.read_text())['pages']],['b'])
                        await bridge.prepare_task()
                        self.assertEqual(bridge.task_state.record['pages'][0]['targetId'],'b')
                    else:
                        with self.assertRaisesRegex(UpstreamError,'preserve prior bindings'):
                            await bridge.remember_task()
                        self.assertEqual(path.read_bytes(),before)
                    self.assertIn('Target.getTargetInfo',calls[1])
                    self.assertIn('No target with given id found',calls[1])
                finally:
                    await bridge.close()

    async def test_malformed_native_target_inventory_preserves_record(self):
        import tempfile
        for targets in (None,'a',[None],[''],[5]):
            with self.subTest(targets=targets), tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
                page=dict(pageId=1,targetId='a',groupId='g',url='https://example.com/a',ownership='mine')
                def handler(request):
                    return response(request,dict(structuredContent=dict(ok=True,value=dict(pages=[page],groups=[],targets=targets))))
                bridge=Bridge('http://127.0.0.1:9010/mcp',lambda x:None,state_root=root,
                    task_id='00000000-0000-4000-8000-000000000001',client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
                bridge.initialize=INIT;bridge.tool_session='original';bridge.task_state.save('original',[page],[])
                path=Path(root)/(bridge.task_state.task_id+'.json');before=path.read_bytes()
                try:
                    with self.assertRaisesRegex(UpstreamError,'preserve prior bindings'):
                        await bridge.remember_task()
                    self.assertEqual(path.read_bytes(),before)
                finally:
                    await bridge.close()

    async def test_close_last_group_member_updates_binding_despite_duplicate_titles(self):
        import tempfile
        from unittest.mock import AsyncMock
        task='00000000-0000-4000-8000-000000000001'
        closed=dict(pageId=1,tabId=101,targetId='closed',groupId='closed-group',
                    url='https://example.com/temporary',ownership='mine')
        keep=dict(pageId=2,tabId=102,targetId='keep',groupId='keep-group',
                  url='https://example.com/follow-up',ownership='mine')
        pages=[closed,keep]
        groups=[dict(groupId=p['groupId'],title='same session title') for p in pages]
        closes=[]
        def handler(request):
            rpc=json.loads(request.content)
            if rpc['params']['name']=='tabs':
                self.assertEqual(rpc['params']['arguments']['action'],'close')
                closes.append(rpc['params']['arguments']['page'])
                pages.remove(closed);groups.pop(0)
                return response(request,dict(content=[dict(type='text',text='closed page 1')]))
            code=rpc['params']['arguments']['code']
            value=(dict(pages=list(pages),groups=list(groups),targets=[p['targetId'] for p in pages])
                   if 'Browser.getTabGroups' in code else list(pages))
            return response(request,dict(structuredContent=dict(ok=True,value=value)))
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
            output=[];bridge=Bridge('http://127.0.0.1:9010/mcp',output.append,state_root=root,task_id=task,
                client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            self.addAsyncCleanup(bridge.close)
            bridge.initialize=INIT;bridge.tool_session='original-session';bridge.ensure_ready=AsyncMock()
            retention=(('original-session','keep',keep['url']),'Confirmed next task needs this page')
            bridge.cleanup.retained=dict([retention])
            bridge.task_state.save('original-session',pages,groups,[retention])
            async def invoke(name,args):
                await bridge.handle(dict(jsonrpc='2.0',id=12,method='tools/call',params=dict(name=name,arguments=args)))
                return output[-1]['result']
            result=await invoke('tabs',dict(action='close',page=1))
            self.assertFalse(result.get('isError'))
            self.assertNotIn('WORKSPACE_TRACKING_FAILED',json.dumps(result))
            record=json.loads((Path(root)/(task+'.json')).read_text(encoding='utf-8'))
            self.assertEqual([p['targetId'] for p in record['pages']],['keep'])
            self.assertEqual(record['retained'][0][1],retention[1])
            result=await invoke('workspace_cleanup',dict(action='resume',task_id=task))
            self.assertNotEqual(result['structuredContent'].get('decision'),'block')
            self.assertEqual(closes,[1])

    async def test_reclaim_is_internal_and_cannot_dispatch_from_public_tools(self):
        calls = []
        bridge, output = await self.make_bridge(lambda request: calls.append(request))
        bridge.catalog['catalog']['tools'] = [{'name': 'tabs', 'inputSchema': {'properties': {
            'action': {'enum': ['list', 'new', 'reclaim', 'reclaim_expired','reclaim_restored']},
            'expected': {'type': 'array'},'priorSession':{'type':'string'},
            'priorGroupId':{'type':'string'},'prior':{'type':'array'}}}}]
        await bridge.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        properties = output[-1]['result']['tools'][0]['inputSchema']['properties']
        self.assertEqual(properties['action']['enum'], ['list', 'new'])
        self.assertNotIn('expected', properties)
        self.assertNotIn('priorSession',properties)
        self.assertNotIn('priorGroupId',properties)
        self.assertNotIn('prior',properties)
        self.assertIn('reclaim_expired', bridge.catalog['catalog']['tools'][0]['inputSchema']['properties']['action']['enum'])
        for args in ({'action': 'reclaim', 'groupId': 'foreign'}, {'action': 'new', 'expected': []},
                     {'action':'reclaim_expired','groupId':'foreign'}, {'action':'new','priorSession':'foreign'},
                     {'action':'reclaim_restored','groupId':'foreign'}, {'action':'new','priorGroupId':'foreign'},
                     {'action':'new','prior':[]}):
            await bridge.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                                 'params': {'name': 'tabs', 'arguments': args}})
            self.assertTrue(output[-1]['result']['isError'])
            self.assertIn('internal', output[-1]['result']['content'][0]['text'])
        self.assertEqual(calls, [])

    async def make_bridge(self, handler, starter=None, deadline=1):
        output = []
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        bridge = Bridge("http://127.0.0.1:9010/mcp", output.append,
                        client=client, starter=starter, startup_seconds=deadline)
        self.addAsyncCleanup(bridge.close)
        return bridge, output

    async def test_readonly_inventory_survives_reconciliation_conflict_without_binding_changes(self):
        import tempfile
        task_id='00000000-0000-4000-8000-000000000001'
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
            calls=[]
            pages=[dict(pageId=10,tabId=20,targetId='restored',groupId='old-group',
                        url='https://example.com/login',ownership='user',ownerAgentId=None)]
            groups=[dict(groupId='old-group',title='recorded task')]
            def handler(request):
                rpc=json.loads(request.content);calls.append(rpc)
                if rpc['method']=='ping': return response(request)
                if rpc['params']['name']=='run':
                    return response(request,{'structuredContent':{'ok':True,'value':dict(pages=pages,groups=groups)}})
                return response(request,{'content':[{'type':'text','text':'listed'}]})
            bridge=Bridge('http://127.0.0.1:9010/mcp',lambda m:output.append(m),
                client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),state_root=root,task_id=task_id)
            self.addAsyncCleanup(bridge.close)
            output=[];bridge.initialize=INIT;bridge.tool_session='prior-session'
            bridge.task_state.save('prior-session',[
                dict(targetId='old-target',groupId='old-group',url='https://example.com/offer',ownership='mine')],
                [dict(groupId='old-group',title='recorded task')],
                retained=[(('prior-session','old-target','https://example.com/offer'),'Preserve approved follow-up')])
            bridge.execution_id='inspection-execution'
            bridge.cleanup_empty_session='prior-session'
            saved=Path(root)/(task_id+'.json');before=json.loads(saved.read_text(encoding='utf-8'))
            for name in ('tabs','windows','tab_groups'):
                with self.subTest(name=name):
                    await bridge.handle({'jsonrpc':'2.0','id':20,'method':'tools/call',
                        'params':{'name':name,'arguments':{'action':'list'}}})
                    self.assertFalse(output[-1]['result'].get('isError',False))
                    after=json.loads(saved.read_text(encoding='utf-8'))
                    for key in ('pages','groups','retained','review_required','session'):
                        self.assertEqual(after.get(key),before.get(key))
                    self.assertTrue(after['execution_incomplete'])
                    self.assertIsNone(bridge.cleanup_empty_session)
                    self.assertFalse(bridge.task_prepared)
            for name in ('snapshot','read','grep','diff','screenshot'):
                with self.subTest(observation=name):
                    await bridge.handle({'jsonrpc':'2.0','id':22,'method':'tools/call',
                        'params':{'name':name,'arguments':{'page':10}}})
                    self.assertFalse(output[-1]['result'].get('isError',False))
                    after=json.loads(saved.read_text(encoding='utf-8'))
                    for key in ('pages','groups','retained','session'):
                        self.assertEqual(after.get(key),before.get(key))
                    self.assertFalse(bridge.task_prepared)
            for name,args in (('tabs',{'action':'new'}),('tabs',{'action':'close','page':10}),
                              ('windows',{'action':'close','windowId':1}),
                              ('tabs',{'action':'list','url':'https://example.com'}),
                              ('run',{'code':'return 1'}),
                              ('evaluate',{'page':10,'code':'document.body.textContent="changed"'}),
                              ('act',{'page':10,'kind':'fill','ref':'e1','value':'changed'})):
                with self.subTest(blocked=name,args=args):
                    await bridge.handle({'jsonrpc':'2.0','id':21,'method':'tools/call',
                        'params':{'name':name,'arguments':args}})
                    self.assertIn('NEO_NOT_READY',output[-1]['result']['content'][0]['text'])
                    self.assertIn('Ownership/membership conflict',output[-1]['result']['content'][0]['text'])
            dispatched=[rpc['params']['name'] for rpc in calls if rpc['method']=='tools/call']
            self.assertEqual([name for name in dispatched if name!='run'],
                ['tabs','windows','tab_groups','snapshot','read','grep','diff','screenshot'])
            self.assertNotIn('new',[rpc.get('params',{}).get('arguments',{}).get('action') for rpc in calls])

    async def test_expired_resume_uses_only_proven_protocol_and_never_legacy_takeover(self):
        import tempfile
        task='00000000-0000-4000-8000-000000000001'
        for mode in ('accepted','rejected','unsupported','ack-unverified','implicit','unclaimed-no-proof'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
                old=dict(pageId=5,tabId=7,targetId='old-target',groupId='saved-group',
                    url='https://example.com/editor',ownership='mine',ownerAgentId=None)
                pages=[dict(old,ownership='other-agent',ownerAgentId='prior-owner')]
                groups=[dict(groupId='saved-group',title='original task')]
                calls=[]
                def handler(request):
                    rpc=json.loads(request.content);calls.append(rpc)
                    if rpc['method']=='ping':return response(request)
                    name=rpc['params']['name'];args=rpc['params']['arguments']
                    if name=='tabs':
                        self.assertEqual(args['action'],'reclaim_expired')
                        self.assertEqual(args['priorSession'],'old-session')
                        self.assertEqual(args['expected'],[dict(targetId='old-target',url=old['url'])])
                        self.assertEqual(args['session'],'new-session')
                        if mode=='rejected':return response(request,dict(isError=True,content=[dict(type='text',text='active owner')]))
                        if mode!='ack-unverified':pages[0]=dict(old)
                        return response(request,dict(content=[dict(type='text',text='verified expired task')]))
                    self.assertEqual(name,'run')
                    value=(dict(pages=pages,groups=groups) if 'Browser.getTabGroups' in args['code'] else pages)
                    return response(request,dict(structuredContent=dict(ok=True,value=value)))
                out=[];b=Bridge('http://127.0.0.1:9010/mcp',out.append,state_root=root,task_id=task,
                    client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
                self.addAsyncCleanup(b.close);b.initialize=INIT;b.tool_session='new-session'
                b.catalog['catalog']['tools']=[dict(name='tabs',inputSchema=dict(properties=dict(
                    action=dict(enum=['list','new','close']+([] if mode=='unsupported' else ['reclaim_expired'])))))]
                b.task_state.save('old-session',[old],groups)
                if mode=='unclaimed-no-proof':
                    pages[0]=dict(old,ownership='user')
                    b.task_state.record.pop('pages_session')
                request=(dict(name='run',arguments=dict(code='return 1')) if mode=='implicit'
                         else dict(name='workspace_cleanup',arguments=dict(action='resume',task_id=task)))
                await b.handle(dict(jsonrpc='2.0',id=9,method='tools/call',params=request))
                actual=[c['params']['arguments']['action'] for c in calls
                        if c['method']=='tools/call' and c['params']['name']=='tabs']
                self.assertEqual(actual,[] if mode in ('unsupported','implicit','unclaimed-no-proof') else ['reclaim_expired'])
                self.assertEqual(b.task_state.record['pages'][0]['targetId'],'old-target')
                self.assertEqual(b.task_state.record.get('pages_session'),
                    'new-session' if mode=='accepted' else None if mode=='unclaimed-no-proof' else 'old-session')
                if mode=='accepted':self.assertTrue(b.task_prepared)
                elif mode=='implicit':self.assertTrue(out[-1]['result']['isError'])
                else:self.assertEqual(out[-1]['result']['structuredContent']['decision'],'block')

    async def test_restored_resume_needs_explicit_selection_and_keeps_prior_record_on_failure(self):
        import tempfile
        task='00000000-0000-4000-8000-000000000001'
        for mode in ('accepted','no-designation','renamed-group','missing-group','ambiguous-groups','rejected','ack-unverified','missing-proof','alias-owner','implicit'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
                old=dict(pageId=1,tabId=101,targetId='old-target',groupId='original',
                    url='https://example.com/editor',ownership='mine',ownerAgentId=None)
                pages=[dict(old,pageId=2,tabId=202,targetId='restored-target',groupId='restored',ownership='user')]
                groups=[dict(groupId='restored',title='original task')]
                calls=[]
                def handler(request):
                    rpc=json.loads(request.content);calls.append(rpc)
                    if rpc['method']=='ping':return response(request)
                    name=rpc['params']['name'];args=rpc['params']['arguments']
                    if name=='tabs':
                        self.assertEqual(args['action'],'reclaim_restored')
                        self.assertEqual(args['priorSession'],'old-session')
                        self.assertEqual(args['priorGroupId'],'original')
                        self.assertEqual(args['prior'],[dict(tabId=101,targetId='old-target',url=old['url'])])
                        self.assertEqual(args['expected'],[dict(targetId='restored-target',url=old['url'])])
                        if mode=='rejected':
                            return response(request,dict(isError=True,content=[dict(type='text',
                                text='reclaim_expired: No complete normally closed original task proof')]))
                        if mode=='accepted':pages[0]['ownership']='mine'
                        return response(request,dict(content=[dict(type='text',text='recovery ACK')]))
                    self.assertEqual(name,'run')
                    value=dict(pages=pages,groups=groups) if 'Browser.getTabGroups' in args['code'] else pages
                    return response(request,dict(structuredContent=dict(ok=True,value=value)))
                out=[];b=Bridge('http://127.0.0.1:9010/mcp',out.append,state_root=root,task_id=task,
                    client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
                self.addAsyncCleanup(b.close);b.initialize=INIT;b.tool_session='new-session'
                b.catalog['catalog']['tools']=[dict(name='tabs',inputSchema=dict(properties=dict(
                    action=dict(enum=['list','new','close','reclaim_expired','reclaim_restored']))))]
                b.task_state.save('old-session',[old],[dict(groupId='original',title='original task')])
                if mode=='renamed-group':groups[0]['title']='renamed by user'
                if mode=='missing-group':pages.clear();groups.clear()
                if mode=='ambiguous-groups':
                    groups.append(dict(groupId='second',title='original task'))
                    pages.append(dict(pages[0],pageId=8,tabId=303,targetId='second-target',groupId='second'))
                if mode=='missing-proof':b.task_state.record.pop('pages_session')
                if mode=='alias-owner':pages.append(dict(pages[0],pageId=3,ownership='other-agent',ownerAgentId='active-same-client'))
                args=dict(action='resume',task_id=task)
                if mode not in ('no-designation','renamed-group','missing-group','ambiguous-groups','implicit'):
                    args['recovery']=dict(prior_group_id='original',group_id='restored',
                        pages=[dict(targetId='restored-target',url=old['url'])],reason='Human selected this restored group after normal restart')
                request=dict(name='workspace_cleanup',arguments=args)
                if mode=='implicit':request=dict(name='run',arguments=dict(code='return 1'))
                await b.handle(dict(jsonrpc='2.0',id=10,method='tools/call',params=request))
                actual=[c['params']['arguments']['action'] for c in calls
                    if c['method']=='tools/call' and c['params']['name']=='tabs']
                self.assertEqual(actual,['reclaim_restored'] if mode in ('accepted','rejected','ack-unverified') else [])
                self.assertNotIn('new',actual)
                self.assertEqual(b.task_state.record['pages'][0]['targetId'],
                    'restored-target' if mode=='accepted' else 'old-target')
                if mode=='accepted':self.assertTrue(b.task_prepared)
                elif mode=='implicit':self.assertTrue(out[-1]['result']['isError'])
                else:self.assertEqual(out[-1]['result']['structuredContent']['decision'],'block')
                if mode in ('no-designation','renamed-group','missing-group','ambiguous-groups'):
                    self.assertIn('read-only restored candidates',str(out[-1]))
                if mode=='rejected':
                    self.assertIn('NEO_RESTORE_CLOSURE_PROOF_MISSING',
                                  out[-1]['result']['structuredContent']['reason'])

    async def test_cleanup_resume_cancellation_cancels_the_actual_internal_waiter(self):
        from unittest.mock import AsyncMock
        bridge,out=await self.make_bridge(lambda request:self.fail('must not forward a mismatched external request id'))
        entered=asyncio.Event()
        async def wait(message, *, operation_guard, arrival_retirement_id):
            entered.set();await asyncio.Event().wait()
        bridge.cleanup_call=AsyncMock(side_effect=wait)
        task=asyncio.create_task(bridge.handle(dict(jsonrpc='2.0',id=70,method='tools/call',
            params=dict(name='workspace_cleanup',arguments=dict(action='resume',task_id='00000000-0000-4000-8000-000000000001')))))
        await asyncio.wait_for(entered.wait(), timeout=2)
        await bridge.handle(dict(jsonrpc='2.0',method='notifications/cancelled',params=dict(requestId=70)))
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertNotIn(70,bridge.active_tools)

    async def test_explicit_session_is_reconciled_before_dispatch(self):
        import tempfile
        task='00000000-0000-4000-8000-000000000001'
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
            dispatched=[]
            def handler(request):
                rpc=json.loads(request.content)
                if rpc['method']=='ping':return response(request)
                params=rpc['params'];args=params['arguments']
                if params['name']=='navigate':
                    dispatched.append(args)
                    return response(request,{'_meta':{SESSION_META_KEY:'new-session'}})
                ownership='mine' if args.get('session')=='old-session' else 'other-agent'
                page=dict(pageId=1,targetId='one',groupId='original',url='https://example.com/a',ownership=ownership,ownerAgentId=None)
                return response(request,{'structuredContent':{'ok':True,'value':dict(pages=[page],groups=[dict(id='original',title='task')])}})
            out=[];b=Bridge('http://127.0.0.1:9010/mcp',out.append,state_root=root,task_id=task,
                client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            self.addAsyncCleanup(b.close);b.initialize=INIT;b.tool_session='old-session'
            b.task_state.save('old-session',[dict(targetId='one',groupId='original',url='https://example.com/a',ownership='mine')],[dict(id='original',title='task')])
            await b.handle({'jsonrpc':'2.0','id':3,'method':'tools/call','params':{
                'name':'navigate','arguments':{'session':'new-session','page':1,'url':'https://example.com/b'}}})
            self.assertEqual(dispatched,[])
            self.assertIn('NEO_NOT_READY',out[-1]['result']['content'][0]['text'])
            self.assertEqual(b.task_state.record['pages'][0]['targetId'],'one')

    async def test_post_action_owner_loss_preserves_record_and_original_result(self):
        import tempfile
        task='00000000-0000-4000-8000-000000000001'
        for replacement in (False,True):
            with self.subTest(replacement=replacement), tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
                acted=False;action_count=0
                def handler(request):
                    nonlocal acted,action_count
                    rpc=json.loads(request.content)
                    if rpc['method']=='ping':return response(request)
                    args=rpc['params']['arguments']
                    if rpc['params']['name']=='navigate':
                        acted=True;action_count+=1
                        result={'content':[{'type':'text','text':'original action ack'}]}
                        if replacement:result['_meta']={SESSION_META_KEY:'replacement'}
                        return response(request,result)
                    page=dict(pageId=1,targetId='one',groupId='original',url='https://example.com/a',ownership='other-agent' if acted else 'mine',ownerAgentId=None)
                    return response(request,{'structuredContent':{'ok':True,'value':dict(pages=[page],groups=[dict(id='original',title='task')])}})
                out=[];b=Bridge('http://127.0.0.1:9010/mcp',out.append,state_root=root,task_id=task,
                    client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
                self.addAsyncCleanup(b.close);b.initialize=INIT;b.tool_session='old-session'
                b.task_state.save('old-session',[dict(targetId='one',groupId='original',url='https://example.com/a',ownership='mine')],[dict(id='original',title='task')])
                await b.handle({'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'navigate','arguments':{'page':1,'url':'https://example.com/b'}}})
                self.assertEqual(action_count,1)
                self.assertEqual(out[-1]['result']['content'][0]['text'],'original action ack')
                self.assertTrue(any('WORKSPACE_TRACKING_FAILED' in c.get('text','') for c in out[-1]['result']['content']))
                self.assertEqual(b.task_state.record['pages'][0]['targetId'],'one')
                self.assertFalse(b.task_prepared)

    async def test_finish_rechecks_ownership_after_prepared_state(self):
        import tempfile
        task='00000000-0000-4000-8000-000000000001'
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
            p=dict(pageId=1,targetId='one',groupId='original',url='https://example.com/a',ownership='other-agent',ownerAgentId='active')
            def handler(request):
                rpc=json.loads(request.content)
                value=dict(pages=[p],groups=[dict(id='original',title='task')]) if 'Browser.getTabGroups' in rpc['params']['arguments']['code'] else [p]
                return response(request,{'structuredContent':{'ok':True,'value':value}})
            out=[];b=Bridge('http://127.0.0.1:9010/mcp',out.append,state_root=root,task_id=task,
                client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            self.addAsyncCleanup(b.close);b.initialize=INIT;b.tool_session='old-session';b.task_prepared=True
            b.task_state.save('old-session',[dict(p,ownership='mine')],[dict(id='original',title='task')])
            await b.handle({'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'workspace_cleanup','arguments':dict(action='check',task_id=task)}})
            self.assertEqual(out[-1]['result']['structuredContent'].get('decision'),'block')
            self.assertEqual(b.task_state.record['pages'][0]['targetId'],'one')

    async def test_invalid_cleanup_fields_do_not_bind_or_contact_browser(self):
        def handler(request):
            self.fail('Malformed local cleanup must not contact the browser')
        bridge, output = await self.make_bridge(handler)
        task_id = '00000000-0000-4000-8000-000000000001'
        for malformed in ({'page_id':9}, {'pages':[9]}, {'help':True}, {'session':'old'}):
            await bridge.handle({'jsonrpc':'2.0','id':7,'method':'tools/call','params':{
                'name':'workspace_cleanup','arguments':{'action':'retain','task_id':task_id,**malformed}}})
            self.assertIsNone(bridge.cleanup.task_id)
            self.assertEqual(output[-1]['result']['structuredContent']['decision'],'block')
            self.assertIn('pageIds=[integer pageId]',output[-1]['result']['structuredContent']['reason'])
        await bridge.handle({'jsonrpc':'2.0','id':8,'method':'tools/call','params':{
            'name':'workspace_cleanup','arguments':{'action':'begin','task_id':task_id}}})
        self.assertTrue(output[-1]['result']['structuredContent']['taskBound'])

    async def test_cold_discovery_does_not_start_runtime_until_browser_call(self):
        state = {"running": False, "starts": 0}
        async def starter():
            state.update(running=True, starts=state["starts"] + 1)
        def handler(request):
            if not state["running"]:
                raise httpx.ConnectError("refused", request=request)
            message = json.loads(request.content)
            if message["method"] == "initialize":
                return response(request, {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "official"}})
            return response(request, {"content": [{"type":"text","text":"ok"}]})
        bridge, output = await self.make_bridge(handler, starter)
        await bridge.handle(INIT)
        await bridge.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        await bridge.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
        await bridge.handle({'jsonrpc':'2.0','id':3,'method':'ping'})
        self.assertEqual(state["starts"], 0)
        self.assertEqual(output[0]["result"]["serverInfo"]["name"], "browseros-neo")
        self.assertIn('run', [t['name'] for t in output[1]['result']['tools']])
        await bridge.handle(CALL)
        self.assertEqual(state['starts'], 1)
        self.assertFalse(output[-1]['result'].get('isError',False))

    async def test_stateless_to_stateful_preflight_422_reinitializes_before_dispatch(self):
        calls = []
        def handler(request):
            message = json.loads(request.content)
            calls.append(message["method"])
            if message["method"] == "ping":
                return httpx.Response(422, text="Unexpected message, expect initialize request")
            if message["method"] == "initialize":
                return response(request, {"protocolVersion": "2025-06-18"}, session="renewed")
            return response(request, {"content": [{"type": "text", "text": "ok"}]})
        bridge, output = await self.make_bridge(handler)
        bridge.initialize, bridge.session = INIT, None
        await bridge.handle(CALL)
        self.assertEqual(calls, ["ping", "initialize", "tools/call"])
        self.assertFalse(output[-1]["result"].get("isError", False))

    async def test_pdf_result_does_not_validate_a_different_empty_tab(self):
        nonce = '0123456789abcdef'
        expected_shell = 'No sent messages'
        reads = iter(('(empty)', expected_shell, '(empty)'))
        calls = []
        def handler(request):
            message = json.loads(request.content)
            if message['method'] == 'ping':
                return response(request)
            params = message['params']
            calls.append((params['name'], params['arguments']))
            if params['name'] == 'pdf':
                body = 'PDF saved successfully'
            else:
                body = (f'[UNTRUSTED_PAGE_CONTENT nonce={nonce} origin=about:blank] Notice\n'
                        f'{next(reads)}\n[END_UNTRUSTED_PAGE_CONTENT nonce={nonce}]')
            return response(request, {'content': [{'type': 'text', 'text': body}],
                                      '_meta': {SESSION_META_KEY: 'same-tabs'}})
        bridge, output = await self.make_bridge(handler)
        await bridge.handle(INIT)
        await bridge.handle(dict(CALL, params={'name': 'pdf', 'arguments': {'page': 6}}))
        self.assertIn('PDF saved', output[-1]['result']['content'][0]['text'])
        read = dict(CALL, params={'name': 'read', 'arguments': {'page': 5, 'selector': '#sent', 'requireContent': True}})
        await bridge.handle(read)
        blank = output[-1]['result']
        self.assertTrue(blank['isError'])
        self.assertIn('NEO_CONTENT_UNVERIFIED', blank['content'][-1]['text'])
        self.assertEqual(blank['_meta'][SESSION_META_KEY], 'same-tabs')
        await bridge.handle(read)
        self.assertFalse(output[-1]['result'].get('isError'))
        self.assertIn(expected_shell, output[-1]['result']['content'][0]['text'])
        await bridge.handle(dict(CALL, params={'name': 'read', 'arguments': {'page': 5}}))
        self.assertFalse(output[-1]['result'].get('isError'))
        self.assertEqual([(name, args['page']) for name, args in calls],
                         [('pdf', 6), ('read', 5), ('read', 5), ('read', 5)])
        self.assertTrue(all('requireContent' not in args for _, args in calls))

    async def test_event_404_and_lost_http_session_keep_the_host_transport_alive(self):
        observations = []
        def handler(request):
            if request.method == 'GET':
                observations.append('event-get')
                return httpx.Response(404)
            message = json.loads(request.content)
            method = message['method']
            observations.append(method)
            if method == 'ping' and request.headers.get('Mcp-Session-Id') == 'old':
                return httpx.Response(404)
            if method == 'initialize':
                return response(request, {'protocolVersion': '2025-06-18'}, session='restored')
            return response(request, {'content': [{'type': 'text', 'text': 'ok'}]}, session='restored')
        bridge, output = await self.make_bridge(handler)
        await bridge.handle(INIT)
        bridge.session = 'old'
        await bridge.events('old')
        await bridge.handle({'jsonrpc': '2.0', 'id': 3, 'method': 'ping'})
        self.assertEqual(output[-1], {'jsonrpc': '2.0', 'id': 3, 'result': {}})
        await bridge.handle(CALL)
        self.assertEqual(observations[:4], ['event-get', 'ping', 'initialize', 'tools/call'])
        self.assertEqual(observations.count('tools/call'), 1)
        self.assertFalse(output[-1]['result'].get('isError'))

    async def test_window_restore_block_identifies_only_known_single_actions(self):
        cases = [
            ('navigate', None, 'navigate failed: Ambiguous normal windows; no automatic restoration', 'multiple_windows'),
            ('navigate', None, 'navigate failed: Non-activating restoration not confirmed; action not dispatched',
             'restore_unverified'),
            ('navigate', None, 'navigate failed: Foreground unavailable or changed; leave window untouched',
             'foreground_unavailable'),
            ('navigate', None, 'navigate failed: upstream connection ended', None),
            ('run', None, 'navigate failed: Ambiguous normal windows; no automatic restoration', None),
            ('tabs', 'close', 'tabs failed: Non-activating restoration not confirmed; action not dispatched',
             'restore_unverified'),
            ('tabs', 'close', 'tabs failed: close timed out', None),
            ('tabs', 'new', 'tabs failed: Non-activating restoration not confirmed; action not dispatched', None),
        ]
        next_result = iter(cases)
        dispatches = []
        def handler(request):
            message = json.loads(request.content)
            if message['method'] == 'ping':
                return response(request)
            name, _, raw_error, _ = next(next_result)
            self.assertEqual(message['params']['name'], name)
            dispatches.append(name)
            return response(request, {
                'isError': True, 'content': [{'type': 'text', 'text': raw_error}],
                '_meta': {SESSION_META_KEY: 'same-tray-session'},
            })
        bridge, output = await self.make_bridge(handler)
        await bridge.handle(INIT)
        for name, action, raw_error, reason in cases:
            args = {'page': 5, 'url': 'about:blank'} if name == 'navigate' else {'code': 'return 1'}
            if name == 'tabs':
                args = {'action': action, 'page': 5} if action == 'close' else {'action': 'new'}
            await bridge.handle(dict(CALL, params={'name': name, 'arguments': args}))
            result = output[-1]['result']
            self.assertTrue(result['isError'])
            self.assertEqual(result['content'][0]['text'], raw_error)
            self.assertEqual(result['_meta'][SESSION_META_KEY], 'same-tray-session')
            if reason:
                self.assertEqual(result['_meta'][WINDOW_BLOCK_META_KEY],
                                 {'reason': reason, 'requestedActionExecuted': False})
                self.assertIn('NEO_WINDOW_RESTORE_BLOCKED', result['content'][-1]['text'])
            else:
                self.assertNotIn(WINDOW_BLOCK_META_KEY, result['_meta'])
                self.assertEqual(len(result['content']), 1)
        self.assertEqual(dispatches, [case[0] for case in cases])

    async def test_other_preflight_422_is_not_treated_as_session_expiry(self):
        calls = []
        def handler(request):
            calls.append(json.loads(request.content)["method"])
            return httpx.Response(422, text="invalid request content")
        bridge, output = await self.make_bridge(handler)
        bridge.initialize = INIT
        await bridge.handle(CALL)
        self.assertEqual(calls, ["ping"])
        self.assertEqual(output[-1]["result"]["content"][0]["text"].partition(":")[0], "NEO_NOT_READY")

    async def test_dispatched_initialize_required_error_never_replays_tool(self):
        calls = []
        def handler(request):
            method = json.loads(request.content)["method"]
            calls.append(method)
            if method == "ping":
                return response(request)
            return httpx.Response(422, text="Unexpected message, expect initialize request")
        bridge, output = await self.make_bridge(handler)
        bridge.initialize = INIT
        await bridge.handle(CALL)
        self.assertEqual(calls, ["ping", "tools/call"])
        self.assertEqual(output[-1]["result"]["content"][0]["text"].partition(":")[0], "OUTCOME_UNKNOWN")

    async def test_503_while_starting_is_retried_only_for_initialization(self):
        state = {"ready": False}
        async def starter():
            state["ready"] = True
        def handler(request):
            return response(request, {"protocolVersion": "2025-03-26"}, status=200 if state["ready"] else 503)
        bridge, output = await self.make_bridge(handler, starter)
        result = await bridge.connect(INIT)
        self.assertIn("result", result)

    async def test_preflight_reconnects_expired_session_before_one_tool_dispatch(self):
        calls = []
        def handler(request):
            message = json.loads(request.content)
            calls.append(message["method"])
            if message["method"] == "ping":
                return response(request, status=404)
            if message["method"] == "initialize":
                return response(request, {"protocolVersion": "2025-03-26"}, session="replacement")
            self.assertNotIn("Mcp-Session-Id", request.headers)
            self.assertEqual(request.headers["MCP-Protocol-Version"], TOOL_PROTOCOL)
            return response(request, {"content": [{"type": "text", "text": "ok"}], "_meta": {"official-session": "preserved"}})
        bridge, output = await self.make_bridge(handler)
        bridge.initialize, bridge.session = INIT, "old"
        await bridge.handle(CALL)
        self.assertEqual(calls, ["ping", "initialize", "tools/call"])
        self.assertEqual(output[-1]["result"]["_meta"], {"official-session": "preserved"})

    async def test_response_loss_after_commit_never_replays_tool(self):
        submissions = []
        def handler(request):
            message = json.loads(request.content)
            if message["method"] == "ping":
                return response(request)
            submissions.append(message)
            raise httpx.ReadError("reply lost after commit", request=request)
        bridge, output = await self.make_bridge(handler)
        bridge.initialize = INIT
        await bridge.handle(CALL)
        self.assertEqual(len(submissions), 1)
        self.assertTrue(output[-1]["result"]["isError"])
        self.assertIn("OUTCOME_UNKNOWN", output[-1]["result"]["content"][0]["text"])

    async def test_launcher_failure_dispatches_no_tool(self):
        calls = []
        async def starter():
            raise RuntimeError("signed launcher unavailable")
        def handler(request):
            calls.append(json.loads(request.content)["method"])
            raise httpx.ConnectError("refused", request=request)
        bridge, output = await self.make_bridge(handler, starter)
        bridge.initialize = INIT
        await bridge.handle(CALL)
        self.assertNotIn("tools/call", calls)
        self.assertIn("NEO_NOT_READY", output[-1]["result"]["content"][0]["text"])

    async def test_sse_keepalive_notifications_and_result_metadata_survive(self):
        async def handler(request):
            rpc = json.loads(request.content)
            data = 'data: \nid: 0\n\n: comment\n\ndata: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n\n'
            data += "data: " + json.dumps({"jsonrpc": "2.0", "id": rpc["id"], "result": {"protocolVersion": "2025-03-26", "_meta": {"a": 1}}}) + "\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream", "Mcp-Session-Id": "real-session"}, content=data)
        bridge, output = await self.make_bridge(handler)
        result = await bridge.connect(INIT)
        self.assertEqual(bridge.session, "real-session")
        self.assertEqual(output[0]["method"], "notifications/tools/list_changed")
        self.assertEqual(result['result']["_meta"], {"a": 1})

    async def test_heartbeat_does_not_reopen_closed_browser(self):
        async def starter():
            self.fail("Heartbeat must not start neo")
        def handler(request):
            self.fail("Heartbeat must stay local to the live stdio transport")
        bridge, output = await self.make_bridge(handler, starter)
        await bridge.handle({"jsonrpc": "2.0", "id": 99, "method": "ping"})
        self.assertEqual(output, [{"jsonrpc": "2.0", "id": 99, "result": {}}])

    async def test_incomplete_initialization_is_retried_without_old_session(self):
        calls = []
        async def starter():
            pass
        def handler(request):
            calls.append(request)
            if len(calls) == 1:
                raise httpx.ReadTimeout("server still starting", request=request)
            self.assertNotIn("Mcp-Session-Id", request.headers)
            return response(request, {"protocolVersion": "2025-03-26"})
        bridge, output = await self.make_bridge(handler, starter)
        result = await bridge.connect(INIT)
        self.assertEqual(len(calls), 2)
        self.assertIn("result", result)
    async def test_browser_session_survives_http_expiry_and_explicit_new_connection(self):
        observed = []
        expired = False
        def handler(request):
            nonlocal expired
            rpc = json.loads(request.content)
            if rpc["method"] == "ping" and expired:
                expired = False
                return response(request, status=404)
            if rpc["method"] == "initialize":
                return response(request, {"protocolVersion": "2025-03-26"}, session="new-http")
            if rpc["method"] == "ping":
                return response(request)
            self.assertNotIn("Mcp-Session-Id", request.headers)
            self.assertEqual(request.headers["Mcp-Method"], "tools/call")
            self.assertEqual(request.headers["Mcp-Name"], "run")
            self.assertEqual(rpc["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"], TOOL_PROTOCOL)
            self.assertEqual(rpc["params"]["arguments"]["agentName"], "codex-test")
            observed.append(rpc["params"]["arguments"].get("session"))
            return response(request, {"content": [], "_meta": {SESSION_META_KEY: "browser-original"}})
        bridge, output = await self.make_bridge(handler)
        await bridge.handle(INIT)
        await bridge.handle(CALL)
        expired = True
        await bridge.handle(dict(CALL, id=5))
        second, _ = await self.make_bridge(handler)
        await second.handle(INIT)
        resume = dict(CALL, params={"name": "run", "arguments": {"code": "return 1", "session": "browser-original"}})
        await second.handle(resume)
        self.assertEqual(observed, [None, "browser-original", "browser-original"])
        self.assertEqual(output[-1]["result"]["_meta"][SESSION_META_KEY], "browser-original")
        self.assertNotIn("session", CALL["params"]["arguments"])

    async def test_concurrent_first_calls_share_one_browser_handle(self):
        handles = []
        async def handler(request):
            rpc = json.loads(request.content)
            if rpc["method"] == "ping":
                return response(request)
            handles.append(rpc["params"]["arguments"].get("session"))
            await asyncio.sleep(0)
            return response(request, {"_meta": {SESSION_META_KEY: "one-browser"}})
        bridge, _ = await self.make_bridge(handler)
        bridge.initialize = INIT
        await asyncio.gather(bridge.handle(CALL), bridge.handle(dict(CALL, id=5)))
        self.assertEqual(handles, [None, "one-browser"])

    async def test_stopped_handle_is_not_cleared_or_automatically_replaced(self):
        seen = []
        def handler(request):
            rpc = json.loads(request.content)
            if rpc["method"] == "ping":
                return response(request)
            seen.append(rpc["params"]["arguments"].get("session"))
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"],
                "error": {"code": -32602, "message": "Session was stopped by the operator"}})
        bridge, output = await self.make_bridge(handler)
        bridge.initialize, bridge.tool_session = INIT, "stopped-browser"
        await bridge.handle(CALL)
        self.assertEqual(seen, ["stopped-browser"])
        self.assertEqual(bridge.tool_session, "stopped-browser")
        self.assertIn("stopped", output[-1]["error"]["message"])

    async def test_cancel_notification_closes_only_matching_tool_stream(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        async def handler(request):
            rpc = json.loads(request.content)
            if rpc["method"] == "ping":
                return response(request)
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        bridge, _ = await self.make_bridge(handler)
        bridge.initialize = INIT
        pending = asyncio.create_task(bridge.handle(CALL))
        await asyncio.wait_for(started.wait(), 1)
        await bridge.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 4}})
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(cancelled.is_set())
        self.assertEqual(bridge.active_tools, {})

    async def test_cleanup_without_browser_use_never_starts_or_calls_upstream(self):
        def handler(request):
            self.fail("Unused browser must not be contacted")
        bridge, output = await self.make_bridge(handler)
        await bridge.handle({"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"workspace_cleanup","arguments":{"action":"check","task_id":"00000000-0000-4000-8000-000000000001"}}})
        self.assertFalse(output[-1]["result"]["structuredContent"]["browserUsed"])

    async def test_cleanup_uses_existing_browser_handle_and_returns_hook_json(self):
        calls=[]
        def handler(request):
            rpc=json.loads(request.content);calls.append(rpc)
            return response(request,{"structuredContent":{"ok":True,"value":[{"pageId":7,"targetId":"physical-a","url":"about:blank","ownership":"mine"}]}})
        bridge, output = await self.make_bridge(handler)
        bridge.initialize,bridge.tool_session=INIT,"existing-browser"
        await bridge.handle({"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"workspace_cleanup","arguments":{"action":"check","task_id":"00000000-0000-4000-8000-000000000001"}}})
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0]["params"]["arguments"]["session"],"existing-browser")
        value=json.loads(output[-1]["result"]["content"][0]["text"])
        self.assertEqual(value["decision"],"block")
        self.assertEqual(value["pendingPageIds"],[7])

    async def test_stop_requires_fresh_retention_at_next_boundary(self):
        pages=[{"pageId":7,"targetId":"physical-a","url":"about:blank","ownership":"mine"}]
        def handler(request):
            return response(request,{"structuredContent":{"ok":True,"value":pages}})
        bridge,output=await self.make_bridge(handler)
        bridge.initialize,bridge.tool_session=INIT,"existing-browser"
        async def cleanup(action="check",**kwargs):
            await bridge.handle({"jsonrpc":"2.0","id":9,"method":"tools/call","params":{
                "name":"workspace_cleanup","arguments":dict(action=action,
                    task_id="00000000-0000-4000-8000-000000000001",**kwargs)}})
            return output[-1]["result"]["structuredContent"]
        await cleanup("retain",pageIds=[7],reason="Approved next inspection is pending")
        self.assertNotIn("decision",await cleanup(stop_hook_active=False))
        self.assertEqual(json.loads(output[-1]['result']['content'][0]['text']), {'suppressOutput': True})
        stale=await cleanup(stop_hook_active=False)
        self.assertEqual(stale["reviewPageIds"],[7])
        self.assertEqual(stale["decision"],"block")
        self.assertEqual(json.loads(output[-1]['result']['content'][0]['text']),
                         {'decision': 'block', 'reason': stale['reason']})
        warning=await cleanup(stop_hook_active=True)
        self.assertNotIn("decision",warning)
        self.assertIn("systemMessage",warning)
        self.assertEqual(json.loads(output[-1]['result']['content'][0]['text']),
                         {'systemMessage': warning['systemMessage']})
        await cleanup("release",pageIds=[7])
        pages.clear()
        self.assertEqual((await cleanup(stop_hook_active=True))["pendingPageIds"],[])
        self.assertEqual(bridge.cleanup.retained,{})
        self.assertEqual(bridge.cleanup.review_required,set())

    async def test_cleanup_replaced_session_blocks_and_is_never_replayed(self):
        calls=[]
        def handler(request):
            calls.append(json.loads(request.content))
            return response(request,{"_meta":{SESSION_META_KEY:"replacement"},"structuredContent":{"ok":True,"value":[]}})
        bridge,output=await self.make_bridge(handler)
        bridge.initialize,bridge.tool_session=INIT,"prior-session"
        await bridge.handle({"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"workspace_cleanup","arguments":{"action":"check","task_id":"00000000-0000-4000-8000-000000000001"}}})
        self.assertEqual(len(calls),1)
        self.assertIn("Target.getTargets",calls[0]["params"]["arguments"]["code"])
        value=output[-1]["result"]["structuredContent"]
        self.assertEqual(value["decision"],"block")
        self.assertIn("Reconcile",value["reason"])

    async def test_invalid_endpoint_is_rejected(self):
        with self.assertRaises(ValueError):
            Bridge("https://remote.invalid/mcp", lambda _: None)

    async def test_workspace_browser_replacement_blocks_old_actions_without_launcher(self):
        from unittest.mock import AsyncMock

        sent = []
        generation = (10, 100.)

        def handler(request):
            message = json.loads(request.content)
            sent.append(message.get('params', {}).get('name', message['method']))
            return response(request, {'content': [{'type':'text','text':'fresh inventory'}]})

        bridge, output = await self.make_bridge(handler)
        bridge.initialize = INIT
        bridge.browser_generation = lambda: generation
        bridge.starter = AsyncMock(side_effect=AssertionError('Do not relaunch a browser'))
        await bridge.ensure_ready()
        generation = (11, 200.)
        old = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{
            'name':'read','arguments':{'pageId':5}}}
        await bridge.handle(old)
        self.assertIn('original request was not dispatched',output[-1]['result']['content'][0]['text'])
        await bridge.handle({'jsonrpc':'2.0','id':2,'method':'tools/call','params':{
            'name':'tabs','arguments':{'action':'list'}}})
        self.assertEqual(output[-1]['result']['_meta']['com.workspace.neo/inventory_receipt'],bridge.inventory_receipt)
        for extra in ({}, {'inventory_receipt': 'outdated'}):
            with self.subTest(extra=extra):
                await bridge.handle(dict(old, id=3, params={
                    'name': 'tabs', 'arguments': {'action': 'close', 'page': 5, **extra}}))
                result = output[-1]['result']
                self.assertEqual(result['content'][0]['text'].partition(':')[0], 'NEO_INVENTORY_RECEIPT_REQUIRED')
                self.assertEqual(result['structuredContent'],
                                 {'code': 'NEO_INVENTORY_RECEIPT_REQUIRED', 'requestedActionExecuted': False})
        self.assertEqual(sent,['ping','ping','tabs'])
        bridge.starter.assert_not_awaited()

    async def test_managed_reconnect_waits_through_empty_ports_without_launching(self):
        from unittest.mock import AsyncMock

        generation = (10, 100.0)
        requests = []

        def handler(request):
            nonlocal generation
            message = json.loads(request.content)
            method = message['method']
            requests.append(message.get('params', {}).get('name', method))
            if generation is None:
                if method == 'initialize':
                    generation = (11, 200.0)
                raise httpx.ConnectError('Managed browser and MCP listeners are both absent')
            if method == 'initialize':
                return response(request, {'protocolVersion': '2025-03-26'})
            return response(request, {'content': [{'type': 'text', 'text': 'fresh inventory'}]})

        bridge, output = await self.make_bridge(handler)
        bridge.initialize = INIT
        bridge.browser_generation = lambda: generation
        bridge.backend_resolver = lambda: None
        bridge.starter = AsyncMock()
        await bridge.connect(INIT)

        generation = None
        await bridge.handle(CALL)

        bridge.starter.assert_not_awaited()
        self.assertIn('original request was not dispatched', output[-1]['result']['content'][0]['text'])
        self.assertEqual(requests, ['initialize', 'ping', 'initialize'])
        await bridge.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {
            'name': 'tabs', 'arguments': {'action': 'list'}}})
        self.assertFalse(output[-1]['result'].get('isError', False))
        self.assertEqual(requests[-2:], ['ping', 'tabs'])

    async def test_timeout_keeps_dispatch_boundary_and_never_replays(self):
        from unittest.mock import AsyncMock

        dispatched = []
        def handler(request):
            msg = json.loads(request.content)
            if msg['method'] == 'tools/call':
                dispatched.append(msg['params']['name'])
                raise httpx.ReadTimeout('fixture')
            return response(request)

        bridge, output = await self.make_bridge(handler)
        bridge.initialize = INIT
        bridge.prepare_task = AsyncMock(side_effect=httpx.ReadTimeout('inventory'))
        await bridge.handle(CALL)
        failure = output[-1]['result']['structuredContent']
        self.assertEqual(failure['phase'], 'reconciliation')
        self.assertIs(failure['requestedActionExecuted'], False)
        self.assertFalse(dispatched)
        bridge.prepare_task = AsyncMock()
        await bridge.handle(dict(CALL, id=5))
        failure = output[-1]['result']['structuredContent']
        self.assertEqual(failure['phase'], 'dispatch')
        self.assertEqual(failure['code'], 'OUTCOME_UNKNOWN')
        self.assertNotIn('requestedActionExecuted', failure)
        self.assertEqual(dispatched, ['run'])
        await bridge.handle(dict(CALL, id=6, params={'name': 'tabs', 'arguments': {'action': 'list'}}))
        self.assertIn('Inventory response timed out', output[-1]['result']['content'][0]['text'])
        self.assertEqual(dispatched, ['run', 'tabs'])

    async def test_replacement_receipt_cannot_authorize_a_retired_session(self):
        import copy
        import tempfile
        from unittest.mock import AsyncMock

        sent = []

        def handler(request):
            message = json.loads(request.content)
            if message['method'] != 'tools/call':
                return response(request)
            params = message['params']
            sent.append((params['name'], params['arguments'].get('session')))
            result = {'content': [{'type': 'text', 'text': 'fixture'}]}
            if params['name'] == 'tabs':
                result['_meta'] = {SESSION_META_KEY: 'current-session'}
            return response(request, result)

        bridge, output = await self.make_bridge(handler)
        bridge.initialize = INIT
        state = tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT'])
        self.addCleanup(state.cleanup)
        task_id = '00000000-0000-4000-8000-000000000002'
        bridge.task_state = neo_mcp_bridge.TaskState(state.name)
        bridge.bind_task(task_id)
        bridge.task_state.save('retired-session', [], [])
        record_path = Path(state.name) / (task_id + '.json')
        bridge.endpoint_epoch = 1
        bridge.reset_requires_inventory = True
        bridge.prepare_task = AsyncMock()

        async def call(sequence, name, **arguments):
            await bridge.handle({'jsonrpc': '2.0', 'id': sequence, 'method': 'tools/call',
                                 'params': {'name': name, 'arguments': arguments}})
            return output[-1]['result']

        first = await call(1, 'tabs', action='list')
        receipt = first['_meta']['com.workspace.neo/inventory_receipt']
        self.assertEqual(bridge.tool_session, 'current-session')
        before = record_path.read_bytes()
        bound = copy.deepcopy(bridge.task_state.record)
        sent.clear()
        for seq, name, args in ((2, 'snapshot', {'page': 5}),
                                (3, 'act', {'page': 5, 'kind': 'click_at', 'x': 1, 'y': 1})):
            with self.subTest(name=name):
                result = await call(seq, name, session='retired-session', inventory_receipt=receipt, **args)
                self.assertTrue(result.get('isError'))
                self.assertIn('Retired session hint', result['content'][0]['text'])
                self.assertEqual(result['structuredContent']['code'], 'NEO_INVENTORY_RECEIPT_REQUIRED')
                self.assertFalse(result['structuredContent']['requestedActionExecuted'])
                self.assertEqual(sent, [])
                self.assertEqual(bridge.tool_session, 'current-session')
                self.assertEqual(bridge.task_state.record, bound)
                self.assertEqual(record_path.read_bytes(), before)
        bridge.prepare_task.assert_not_awaited()

        await call(4, 'tabs', action='list', session='retired-session')
        self.assertEqual(sent, [('tabs', 'current-session')])
        self.assertEqual(bridge.tool_session, 'current-session')
        result = await call(5, 'snapshot', page=5, session='current-session', inventory_receipt=receipt)
        self.assertFalse(result.get('isError', False))
        self.assertEqual(sent[-1], ('snapshot', 'current-session'))

    async def test_managed_reconnect_timeout_does_not_allow_old_tools_to_start_browser(self):
        import tempfile
        from unittest.mock import AsyncMock

        generation = (10, 100.0)

        def handler(request):
            if generation is None:
                raise httpx.ConnectError('Managed runtime is unavailable')
            reply = response(request, {'protocolVersion': '2025-03-26'})
            del reply.headers['Mcp-Session-Id']
            return reply

        bridge, output = await self.make_bridge(handler)
        state = tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT'])
        self.addCleanup(state.cleanup)
        bridge.task_state = neo_mcp_bridge.TaskState(state.name)
        bridge.bind_task('00000000-0000-4000-8000-000000000001')
        bridge.initialize = INIT
        bridge.browser_generation = lambda: generation
        bridge.backend_resolver = lambda: None
        bridge.starter = AsyncMock()
        bridge.startup_seconds = 0
        await bridge.connect(INIT)

        generation = None
        await bridge.handle(CALL)
        self.assertIn('observing an owned runtime', output[-1]['result']['content'][0]['text'])
        await bridge.handle(dict(CALL, id=5))
        self.assertIn('never starts it', output[-1]['result']['content'][0]['text'])
        bridge.starter.assert_not_awaited()

    async def test_browser_replacement_after_readiness_ping_retires_old_handles(self):
        generation = (10, 100.0)

        def handler(request):
            nonlocal generation
            method = json.loads(request.content)['method']
            self.assertNotEqual(method, 'tools/call')
            generation = (11, 200.0)
            return response(request)

        bridge, output = await self.make_bridge(handler)
        bridge.initialize = INIT
        bridge.browser_generation = lambda: generation
        await bridge.handle(CALL)

        self.assertIn('original request was not dispatched', output[-1]['result']['content'][0]['text'])
        self.assertEqual(bridge.endpoint_browser, generation)
        self.assertTrue(bridge.reset_requires_inventory)

    async def test_stop_reconnects_to_verified_generation_without_replaying_browser_work(self):
        task = '00000000-0000-4000-8000-000000000001'
        scenarios = ((False, False, None), (False, True, None), (True, False, None),
                     (False, False, 1), (False, False, 2), (False, False, 3),
                     (False, True, 'replaced_again'), (False, False, 'no_session'))
        for retains_group, detected_before_hook, drift_at in scenarios:
            with self.subTest(group=retains_group, detected_before_hook=detected_before_hook, drift_at=drift_at), tempfile.TemporaryDirectory(
                    dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as state:
                calls = []
                generation = (11, 200.0)
                page = dict(pageId=7, tabId=21, targetId='prior-target', groupId='prior-group',
                            windowId=30, url='https://example.invalid/review', ownership='mine')

                def handler(request):
                    nonlocal generation
                    rpc = json.loads(request.content)
                    if rpc['method'] == 'ping':
                        return response(request, status=404)
                    if rpc['method'] == 'initialize':
                        return response(request, {'protocolVersion': '2025-03-26'})
                    self.assertEqual(rpc['method'], 'tools/call')
                    params = rpc['params']
                    args = params['arguments']
                    calls.append((params['name'], args))
                    base = {'_meta': {SESSION_META_KEY: 'fresh-handle'}}
                    if params['name'] == 'tabs':
                        self.assertEqual(args['action'], 'list')
                        self.assertNotEqual(args.get('session'), 'old-handle')
                        base['content'] = [{'type': 'text', 'text': "User's tabs: none"}]
                        if drift_at == 'no_session':
                            base.pop('_meta')
                        if drift_at == 'replaced_again':
                            generation = (12, 300.0)
                    else:
                        self.assertEqual(params['name'], 'run')
                        self.assertEqual(args['session'], 'fresh-handle')
                        self.assertIn('Target.getTargets', args['code'])
                        value = dict(pages=[], groups=[], targets=[]) if 'Browser.getTabGroups' in args['code'] else []
                        base['structuredContent'] = {'ok': True, 'value': value}
                        if sum(name == 'run' for name, _ in calls) == drift_at:
                            if drift_at == 2:
                                base.pop('_meta')
                            else:
                                base['_meta'][SESSION_META_KEY] = 'old-handle'
                    return response(request, base)

                async def forbidden_start():
                    self.fail('Stop reconnect must not start the browser')

                bridge, replies = await self.make_bridge(handler, starter=forbidden_start)
                bridge.task_state = neo_mcp_bridge.TaskState(state)
                bridge.bind_task(task)
                bridge.initialize = INIT
                bridge.tool_session = 'old-handle'
                bridge.protocol = '2025-03-26'
                bridge.endpoint_browser = (10, 100.0)
                bridge.browser_generation = lambda: generation
                if retains_group:
                    bridge.task_state.save('old-handle', [page], [dict(id='prior-group', title='review')])
                before = bridge.task_state.read_record()
                if detected_before_hook:
                    with self.assertRaisesRegex(UpstreamError, 'Browser replacement verified'):
                        await bridge.ensure_ready()
                stop = {'jsonrpc':'2.0', 'id':9, 'method':'tools/call', 'params':{
                    'name':'workspace_cleanup', 'arguments':{
                        'action':'check', 'task_id':task, 'stop_hook_active':True}}}
                await bridge.handle(stop)
                result = replies[-1]['result']['structuredContent']
                self.assertEqual(bridge.endpoint_epoch, 1)
                self.assertEqual(bridge.tool_session, 'old-handle' if drift_at == 'no_session' else 'fresh-handle')
                self.assertTrue(bridge.reset_requires_inventory)
                self.assertIsNone(bridge.inventory_receipt)
                self.assertEqual(sum(name == 'tabs' for name, _ in calls), 1)
                if drift_at:
                    self.assertEqual(sum(name == 'run' for name, _ in calls), drift_at if isinstance(drift_at, int) else 0)
                    self.assertEqual(result['cleanupStatus'], 'unverified')
                    self.assertFalse(result['cleanupVerified'])
                    self.assertIn('call tabs action=list separately', result['diagnostic'])
                    self.assertEqual(json.loads(replies[-1]['result']['content'][0]['text']), {'suppressOutput': True})
                    self.assertEqual(bridge.task_state.read_record(), before)
                    self.assertIsNone(bridge.cleanup_reconnected_session)
                    if drift_at == 'no_session':
                        self.assertIsNotNone(bridge.protocol)
                        await bridge.handle(dict(stop, id=10))
                        self.assertEqual([name for name, _ in calls], ['tabs', 'tabs'])
                        self.assertFalse(replies[-1]['result']['structuredContent']['cleanupVerified'])
                        self.assertEqual(bridge.task_state.read_record(), before)
                elif retains_group:
                    self.assertIn('preserve original binding', result['systemMessage'])
                    self.assertEqual(bridge.task_state.read_record(), before)
                else:
                    self.assertEqual(result['pendingPageIds'], [])
                    self.assertNotIn('systemMessage', result)
                    self.assertEqual(json.loads(replies[-1]['result']['content'][0]['text']), {'suppressOutput': True})
                    await bridge.handle(dict(CALL, id=10))
                    self.assertTrue(replies[-1]['result']['structuredContent']['freshInventoryProvided'])
                    self.assertFalse(replies[-1]['result']['structuredContent']['requestedActionExecuted'])

    async def test_offline_check_is_unverified_without_stop_continuation_or_state_loss(self):
        import copy
        import tempfile
        task_id = '00000000-0000-4000-8000-000000000001'
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
            for active in (False, True):
                with self.subTest(stop_hook_active=active):
                    requests = []
                    def handler(request):
                        requests.append(request)
                        raise httpx.ConnectError('refused', request=request)
                    async def starter():
                        self.fail('An offline Stop check must never start Neo')
                    output = []
                    bridge = Bridge('http://127.0.0.1:9010/mcp', output.append,
                        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                        starter=starter, state_root=root, task_id=task_id)
                    self.addAsyncCleanup(bridge.close)
                    bridge.initialize, bridge.tool_session = INIT, 'prior-browser'
                    pages = [dict(pageId=7, tabId=7, targetId='saved-target', groupId='saved-group',
                                  url='https://example.com/draft', ownership='mine')]
                    retained = [(('prior-browser', 'saved-target', 'https://example.com/draft'),
                                 'Unconfirmed saved draft needs inspection')]
                    bridge.task_state.record.update(execution_incomplete=True, finish_checked_execution=None)
                    bridge.task_state.save('prior-browser', pages,
                        [dict(id='saved-group', title='verified task')], retained=retained)
                    bridge.cleanup.retained = dict(retained)
                    bridge.cleanup.review_required = set(bridge.cleanup.retained)
                    before = copy.deepcopy(bridge.task_state.record)
                    path = Path(root) / (task_id + '.json')
                    raw = path.read_bytes()
                    await bridge.handle({'jsonrpc':'2.0','id':9,'method':'tools/call','params':{
                        'name':'workspace_cleanup','arguments':{'action':'check', 'task_id':task_id,
                            'stop_hook_active':active}}})
                    value = output[-1]['result']['structuredContent']
                    self.assertEqual(json.loads(output[-1]['result']['content'][0]['text']),
                                     {'suppressOutput': True})
                    self.assertEqual(value['cleanupStatus'], 'unverified')
                    self.assertFalse(value['cleanupVerified'])
                    self.assertIn('ConnectError', value['diagnostic'])
                    for key in ('decision', 'reason', 'systemMessage', 'pendingPageIds', 'retained', 'browserClosed'):
                        self.assertNotIn(key, value)
                    self.assertEqual(bridge.task_state.record, before)
                    self.assertEqual(path.read_bytes(), raw)
                    self.assertEqual(bridge.cleanup.retained, dict(retained))
                    self.assertEqual(bridge.cleanup.review_required, set(dict(retained)))
                    self.assertIsNone(bridge.cleanup_closed_session)
                    self.assertEqual(bridge.tool_session, 'prior-browser')
                    self.assertEqual(len(requests), 1)

    async def test_stop_last_proof_timeout_preserves_retention_and_finish_until_next_stop(self):
        from copy import deepcopy
        from unittest.mock import patch
        task = '10000000-0000-4000-8000-000000000011'
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
            pages = [dict(pageId=4, tabId=101, targetId='draft', groupId='group',
                          ownership='mine', url='https://example.org/draft')]
            groups = [dict(groupId='group', title='draft')]
            key = ('original','draft',pages[0]['url'])
            calls, output = [], []
            async def observe(request):
                rpc = json.loads(request.content)
                name = rpc['params']['name']
                code = rpc['params']['arguments']['code']
                if 'workspace-neo-restore-observation' in code:
                    calls.append((name, 'proof'))
                    if calls.count(('run','proof')) == 1:
                        await asyncio.Event().wait()
                    value = {'draft':'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'}
                elif 'Browser.getTabGroups' in code:
                    calls.append((name, 'inventory'))
                    value = dict(pages=pages, groups=groups, targets=['draft'])
                else:
                    calls.append((name, 'list'))
                    value = pages
                return response(request, {'_meta':{SESSION_META_KEY:'original'},
                    'structuredContent':{'ok':True,'value':value}}, session='original')
            bridge = Bridge('http://127.0.0.1:9010/mcp', output.append,
                client=httpx.AsyncClient(transport=httpx.MockTransport(observe)),
                state_root=root, task_id=task, restore_evidence_root=root)
            self.addAsyncCleanup(bridge.close)
            bridge.initialize, bridge.tool_session = INIT, 'original'
            bridge.endpoint_browser = (42,1000)
            bridge.execution_id = 'new-stop'
            bridge.task_state.record.update(execution_incomplete=True,finish_checked_execution='old')
            bridge.cleanup.retained[key] = 'Preserve pending draft'
            bridge.task_state.save('original',pages,groups,retained=bridge.cleanup.retained.items())
            path = Path(root)/(task+'.json')
            saved = path.read_bytes()
            before = deepcopy(bridge.task_state.record)
            retained = deepcopy(bridge.cleanup.retained)
            def check(n):
                return bridge.handle({'jsonrpc':'2.0','id':n,'method':'tools/call','params':{
                    'name':'workspace_cleanup','arguments':{'action':'check','task_id':task,
                                                           'stop_hook_active':False}}})
            with patch.object(neo_mcp_bridge,'STOP_CHECK_SECONDS',.25):
                await asyncio.wait_for(check(1),2)
            self.assertEqual(calls, [('run','inventory'),('run','list'),('run','inventory'),('run','proof')])
            self.assertEqual(len(output),1)
            self.assertFalse(output[0]['result']['structuredContent']['cleanupVerified'])
            self.assertFalse(bridge.cleanup.review_required)
            self.assertEqual(bridge.cleanup.retained,retained)
            self.assertEqual(bridge.task_state.record,before)
            self.assertEqual(path.read_bytes(),saved)
            await asyncio.wait_for(check(2),2)
            self.assertEqual(len(output),2)
            self.assertEqual(calls,calls[:4]*2)
            result=output[1]['result']['structuredContent']
            self.assertNotIn('decision',result)
            self.assertNotIn('reviewPageIds',result)
            self.assertEqual(result['retained'][0]['pageId'],4)
            self.assertEqual(bridge.cleanup.review_required,{key})
            self.assertEqual(bridge.task_state.record['finish_checked_execution'],'new-stop')
            self.assertFalse(bridge.task_state.record['execution_incomplete'])

    async def test_only_inventory_reads_get_the_shorter_http_budget(self):
        calls = []
        def observe(request):
            rpc = json.loads(request.content)
            if rpc['method'] == 'tools/call':
                calls.append((rpc['params']['name'], request.extensions['timeout']['read']))
            return response(request, {'content':[{'type':'text','text':'ok'}]})
        bridge, output = await self.make_bridge(observe)
        bridge.client.timeout = httpx.Timeout(185)
        bridge.initialize, bridge.tool_session = INIT, 'first'
        for name in ('tabs', 'windows', 'tab_groups'):
            await bridge.handle({'jsonrpc':'2.0','id':len(output)+1,'method':'tools/call',
                'params':{'name':name,'arguments':{'action':'list'}}})
        await bridge.handle(CALL)
        self.assertEqual(calls, [('tabs',20), ('windows',20), ('tab_groups',20), ('run',185)])

    async def test_stop_read_timeout_preserves_claims_and_never_requests_another_turn(self):
        task = '10000000-0000-4000-8000-000000000010'
        for active in (False, True):
            with self.subTest(active=active), tempfile.TemporaryDirectory(
                    dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
                calls = []
                def stalled(request):
                    calls.append(json.loads(request.content)['params']['name'])
                    raise httpx.ReadTimeout('', request=request)
                output = []
                bridge = Bridge('http://127.0.0.1:9010/mcp', output.append,
                    client=httpx.AsyncClient(transport=httpx.MockTransport(stalled)),
                    state_root=root, task_id=task)
                self.addAsyncCleanup(bridge.close)
                bridge.initialize, bridge.tool_session = INIT, 'original'
                pages = [dict(pageId=4, tabId=101, targetId='draft', groupId='group',
                              ownership='mine', url='https://example.org/draft')]
                bridge.task_state.record.update(execution_incomplete=True)
                bridge.task_state.save('original', pages, [dict(id='group', title='draft')])
                path = Path(root) / (task + '.json')
                before = path.read_bytes()
                await bridge.handle({'jsonrpc':'2.0','id':3,'method':'tools/call','params':{
                    'name':'workspace_cleanup','arguments':{'action':'check','task_id':task,
                                                             'stop_hook_active':active}}})
                result = output[-1]['result']
                self.assertEqual(json.loads(result['content'][0]['text']), {'suppressOutput': True})
                info = result['structuredContent']
                self.assertFalse(info['cleanupVerified'])
                self.assertEqual(info['cleanupStatus'], 'unverified')
                self.assertIn('ReadTimeout', info['diagnostic'])
                self.assertNotIn('pendingPageIds', info)
                self.assertEqual(calls, ['run'])
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(bridge.tool_session, 'original')
                self.assertFalse(bridge.active_tools)

    async def test_stop_deadline_covers_queue_and_inventory_without_cancelling_other_work(self):
        from unittest.mock import patch
        for queued in (False, True):
            calls = []
            async def stalled(request):
                calls.append(request)
                await asyncio.Event().wait()
            bridge, output = await self.make_bridge(stalled)
            bridge.initialize, bridge.tool_session = INIT, 'original'
            if queued:
                await bridge.tool_lock.acquire()
            with self.subTest(queued=queued), patch.object(neo_mcp_bridge, 'STOP_CHECK_SECONDS', .08):
                await asyncio.wait_for(bridge.handle({'jsonrpc':'2.0','id':4,'method':'tools/call','params':{
                    'name':'workspace_cleanup','arguments':{'action':'check',
                        'task_id':'10000000-0000-4000-8000-000000000010','stop_hook_active':False}}}), 1)
                self.assertEqual(bridge.tool_lock.locked(), queued)
                self.assertEqual(len(calls), 0 if queued else 1)
                self.assertEqual(len(output), 1)
                self.assertFalse(bridge.active_tools)
                result = output[0]['result']
                self.assertEqual(json.loads(result['content'][0]['text']), {'suppressOutput': True})
                self.assertFalse(result['structuredContent']['cleanupVerified'])
                self.assertIn('deadline', result['structuredContent']['diagnostic'])
                if queued:
                    bridge.tool_lock.release()

    async def test_only_check_connect_error_is_nonblocking(self):
        task_id = '00000000-0000-4000-8000-000000000001'
        for action, error_type in (('retain', httpx.ConnectError), ('release', httpx.ConnectError),
                                   ('check', httpx.ReadTimeout), ('check', httpx.ReadError)):
            with self.subTest(action=action, error_type=error_type):
                def handler(request):
                    raise error_type('unavailable', request=request)
                bridge, output = await self.make_bridge(handler)
                bridge.initialize, bridge.tool_session = INIT, 'prior-browser'
                await bridge.handle({'jsonrpc':'2.0','id':9,'method':'tools/call','params':{
                    'name':'workspace_cleanup','arguments':{'action':action, 'task_id':task_id}}})
                self.assertEqual(output[-1]['result']['structuredContent']['decision'], 'block')

    async def test_cleanup_after_verified_empty_and_native_close_never_contacts_off_browser(self):
        calls = []
        closed = False
        def handler(request):
            nonlocal closed
            self.assertFalse(closed, "Stop must not contact a normally closed browser")
            rpc = json.loads(request.content); calls.append(rpc)
            if rpc['method'] == 'ping':
                return response(request)
            if rpc['params']['name'] == 'windows':
                closed = True
                return response(request, {'content':[{'type':'text','text':'closed window 42'}]})
            return response(request, {'structuredContent':{'ok':True,'value':[]}})
        bridge, output = await self.make_bridge(handler)
        bridge.initialize, bridge.tool_session = INIT, 'existing-browser'
        check = {'jsonrpc':'2.0','id':9,'method':'tools/call','params':{'name':'workspace_cleanup','arguments':{'action':'check','task_id':'00000000-0000-4000-8000-000000000001'}}}
        await bridge.handle(check)
        await bridge.handle({'jsonrpc':'2.0','id':10,'method':'tools/call','params':{'name':'windows','arguments':{'action':'close','windowId':42}}})
        count = len(calls)
        await bridge.handle(check)
        self.assertEqual(len(calls), count)
        self.assertEqual(output[-1]['result']['structuredContent'], {'pendingPageIds':[],'retained':[],'browserClosed':True})

    async def test_close_receipt_requires_empty_proof_exact_ack_and_same_session(self):
        for kind in ('owned-page', 'missing-ack', 'other-session'):
            with self.subTest(kind=kind):
                closed = False
                def handler(request):
                    nonlocal closed
                    if closed:
                        raise httpx.ConnectError('refused', request=request)
                    rpc = json.loads(request.content)
                    if rpc['method'] == 'ping': return response(request)
                    if rpc['params']['name'] == 'windows':
                        closed = True
                        return response(request, {'content':[{'type':'text','text':'unknown' if kind=='missing-ack' else 'closed window 42'}]})
                    pages = [{'pageId':7,'targetId':'physical-a','url':'about:blank','ownership':'mine'}] if kind=='owned-page' else []
                    return response(request, {'structuredContent':{'ok':True,'value':pages}})
                bridge, output = await self.make_bridge(handler)
                bridge.initialize, bridge.tool_session = INIT, 'existing-browser'
                check = {'jsonrpc':'2.0','id':9,'method':'tools/call','params':{'name':'workspace_cleanup','arguments':{'action':'check','task_id':'00000000-0000-4000-8000-000000000001'}}}
                await bridge.handle(check)
                args = {'action':'close','windowId':42}
                if kind=='other-session': args['session']='another-browser'
                await bridge.handle({'jsonrpc':'2.0','id':10,'method':'tools/call','params':{'name':'windows','arguments':args}})
                await bridge.handle(check)
                value = output[-1]['result']['structuredContent']
                self.assertEqual(value['cleanupStatus'], 'unverified')
                self.assertFalse(value['cleanupVerified'])
                self.assertNotIn('browserClosed', value)
                self.assertIsNone(bridge.cleanup_closed_session)

    async def test_new_browser_work_invalidates_close_receipt(self):
        def handler(request):
            rpc = json.loads(request.content)
            if rpc['method'] == 'ping': return response(request)
            return response(request, {'structuredContent':{'ok':True,'value':[{'pageId':7,'targetId':'physical-a','url':'about:blank','ownership':'mine'}]}})
        bridge, output = await self.make_bridge(handler)
        bridge.initialize, bridge.tool_session = INIT, 'existing-browser'
        bridge.cleanup_closed_session = 'existing-browser'
        await bridge.handle(CALL)
        self.assertIsNone(bridge.cleanup_closed_session)
        await bridge.handle({'jsonrpc':'2.0','id':9,'method':'tools/call','params':{'name':'workspace_cleanup','arguments':{'action':'check','task_id':'00000000-0000-4000-8000-000000000001'}}})
        self.assertEqual(output[-1]['result']['structuredContent']['pendingPageIds'],[7])


@unittest.skipUnless(sys.platform == "win32", "Windows internal wakeup channel")
class WindowsLoopTests(unittest.TestCase):
    def test_closed_internal_socket_exits_instead_of_spinning(self):
        # Use a real Windows loop and a closed peer, the observed failure path.
        # Run out of process because the guard must terminate blocked-stdin threads.
        program = """
import asyncio, socket
from neo_mcp_bridge import GuardedProactorEventLoop
async def fail_channel():
    loop = asyncio.get_running_loop()
    loop._csock.shutdown(socket.SHUT_RDWR)
    loop._csock.close()
    await asyncio.sleep(2)
with asyncio.Runner(loop_factory=GuardedProactorEventLoop) as runner:
    runner.run(fail_channel())
"""
        result = subprocess.run([sys.executable, "-B", "-c", program],
                                cwd=Path(neo_mcp_bridge.__file__).parent,
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn(b"NEO_LOOP_CHANNEL_CLOSED", result.stderr)
        self.assertEqual(result.stdout, b"")


class OutputBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_local_outputs_entrypoint_never_contacts_or_starts_browser(self):
        import tempfile, time, uuid
        from neo_task_state import TaskState
        task = '00000000-0000-4000-8000-000000000001'
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as directory:
            root = Path(directory)
            output_root = root / 'tool-output'; output_root.mkdir()
            state = TaskState(root / 'tasks', output_root=output_root); state.bind(task)
            dispatched = time.time_ns()
            if os.name == 'nt':
                await asyncio.sleep(0.02)  # Dispatch and file creation span a Windows clock tick.
            path = output_root / f'evaluate-{time.time_ns()//1000000}-{uuid.uuid4()}.txt'
            path.write_text('synthetic local result', encoding='utf-8')
            if os.name == 'nt':
                await asyncio.sleep(0.02)
            state.record_output('evaluate', {'structuredContent':dict(writtenToFile=True,path=str(path),contentLength=22)}, dispatched, 'direct-1', 'old', frozenset())
            async def starter(): self.fail('outputs must never start Neo')
            def handler(request): self.fail('outputs must never call HTTP')
            responses = []
            bridge = Bridge('http://127.0.0.1:9010/mcp', responses.append,
                            state_root=root/'tasks', client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), starter=starter)
            self.addAsyncCleanup(bridge.close)
            bridge.task_state.output_root = output_root
            before = (root/'tasks'/(task+'.json')).read_bytes()
            await bridge.handle({'jsonrpc':'2.0','id':10,'method':'tools/call','params':{'name':'workspace_cleanup','arguments':{'action':'outputs','task_id':task}}})
            value = responses[-1]['result']['structuredContent']
            self.assertEqual(value['outputs'][0]['status'], 'present')
            self.assertEqual(value['present_bytes'], path.stat().st_size)
            self.assertEqual((root/'tasks'/(task+'.json')).read_bytes(), before)
            self.assertTrue(path.exists())

    async def test_mocked_http_direct_spill_tracks_and_save_failure_preserves_original_response(self):
        import tempfile, time, uuid
        from unittest.mock import AsyncMock, patch
        task = '00000000-0000-4000-8000-000000000001'
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as directory:
            root = Path(directory); output_root = root/'tool-output'; output_root.mkdir()
            calls = []
            def handler(request):
                rpc = json.loads(request.content); calls.append(rpc)
                path = output_root / f'evaluate-{time.time_ns()//1000000}-{uuid.uuid4()}.txt'
                path.write_text('synthetic upstream result', encoding='utf-8')
                return response(request, dict(content=[dict(type='text',text='original response')],
                    structuredContent=dict(writtenToFile=True,path=str(path),contentLength=25,page=1)))
            out=[]
            bridge = Bridge('http://127.0.0.1:9010/mcp', out.append,state_root=root/'tasks',task_id=task,
                            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            self.addAsyncCleanup(bridge.close)
            bridge.task_state.output_root=output_root
            bridge.ensure_ready=AsyncMock(); bridge.prepare_task=AsyncMock(); bridge.remember_task=AsyncMock()
            bridge.tool_session='session-owned'
            message={'jsonrpc':'2.0','id':11,'method':'tools/call','params':{'name':'evaluate','arguments':{'page':1,'code':'return synthetic'}}}
            await bridge.handle(message)
            self.assertEqual(len(calls),1)
            self.assertEqual(len(bridge.task_state.record['outputs']),1)
            self.assertEqual(out[-1]['result']['content'][0]['text'],'original response')
            import neo_task_state
            actual_write=neo_task_state.atomic_write_json
            def fail_new_output(path,record,**kwargs):
                if len(record.get('outputs',[]))>1:
                    raise OSError('synthetic post-dispatch disk failure')
                return actual_write(path,record,**kwargs)
            with patch('neo_task_state.atomic_write_json', side_effect=fail_new_output):
                await bridge.handle(dict(message,id=12))
            self.assertEqual(len(calls),2)
            self.assertEqual(out[-1]['result']['content'][0]['text'],'original response')
            self.assertTrue(out[-1]['result']['structuredContent']['writtenToFile'])
            self.assertIn('WORKSPACE_OUTPUT_TRACKING_FAILED',out[-1]['result']['content'][1]['text'])
            self.assertEqual(len(bridge.task_state.record['outputs']),1)
            with patch.object(bridge.task_state, 'output_baseline', side_effect=OSError('synthetic baseline denial')):
                await bridge.handle(dict(message,id=13))
            self.assertEqual(len(calls),3)
            self.assertEqual(out[-1]['result']['content'][0]['text'],'original response')
            self.assertIn('synthetic baseline denial',out[-1]['result']['content'][1]['text'])
            self.assertEqual(len(bridge.task_state.record['outputs']),1)
            with patch('neo_task_state.atomic_write_json', side_effect=OSError('synthetic pre-dispatch disk failure')):
                await bridge.handle(dict(message,id=14))
            self.assertEqual(len(calls),3)
            self.assertTrue(out[-1]['result']['isError'])
            self.assertIn('NOT dispatched',out[-1]['result']['content'][0]['text'])


if __name__ == "__main__":
    unittest.main()


class UsedBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_conflict_allows_use_defer_check_without_claiming_or_losing_prior_bindings(self):
        import tempfile
        from neo_cleanup import has_pending_cleanup
        task='00000000-0000-4000-8000-000000000001'
        current=dict(pageId=5,tabId=7,targetId='prior',groupId='prior-group',
            url='https://example.com/editor',ownership='other-agent',ownerAgentId='unknown-owner')
        groups=[dict(groupId='prior-group',title='recorded task')]
        calls=[]
        def handler(request):
            rpc=json.loads(request.content);calls.append(rpc)
            if rpc['method']=='ping':
                return response(request)
            self.assertEqual(rpc['params']['name'],'run')
            code=rpc['params']['arguments']['code']
            value=(dict(tabs=[dict(tabId=7,targetId='prior',url=current['url'])],
                        targets=['prior'],pages=[current]) if 'Browser.getTabs' in code
                   else dict(pages=[current],groups=groups) if 'Browser.getTabGroups' in code else [current])
            return response(request,dict(structuredContent=dict(ok=True,value=value)))
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
            out=[];bridge=Bridge('http://127.0.0.1:9010/mcp',out.append,state_root=root,task_id=task,
                client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                catalog={'catalog':{'tools':[]}})
            self.addAsyncCleanup(bridge.close);bridge.initialize=INIT;bridge.tool_session='new-session'
            retained=[(('prior-session','prior',current['url']),'Unfinished real work needs this exact editor')]
            bridge.task_state.save('new-session',[dict(current,ownership='mine')],groups,retained)
            bridge.cleanup.retained={tuple(k):v for k,v in retained}
            bridge.execution_id='current-execution'
            before=json.loads((Path(root)/(task+'.json')).read_text(encoding='utf-8'))
            async def invoke(action,**kw):
                await bridge.handle(dict(jsonrpc='2.0',id=10,method='tools/call',params=dict(
                    name='workspace_cleanup',arguments=dict(action=action,task_id=task,**kw))))
                self.assertNotIn('error',out[-1]);self.assertFalse(out[-1]['result'].get('isError',False))
                return out[-1]['result']['structuredContent']
            used=await invoke('use',pageIds=[5],reason='Read the existing approved editor without changing ownership')
            self.assertEqual(used['pendingUsedTargetIds'],['prior'])
            deferred=await invoke('defer',pageIds=[5],condition='other_owner',
                reason='Original owner recovery unresolved; preserve unfinished work')
            self.assertEqual(deferred['pendingUsedTargetIds'],[])
            self.assertEqual(len(deferred['deferredUsedPages']),1)
            first=await invoke('check',stop_hook_active=False)
            self.assertEqual(first['decision'],'block')
            checked=await invoke('check',stop_hook_active=True)
            self.assertTrue(checked['pendingReconciliationGroups'])
            self.assertTrue(has_pending_cleanup(checked))
            self.assertIn('systemMessage',checked)
            self.assertNotIn('decision',checked)
            after=json.loads((Path(root)/(task+'.json')).read_text(encoding='utf-8'))
            for key in ('pages','groups','retained','session'):
                self.assertEqual(after.get(key),before.get(key))
            self.assertTrue(after['execution_incomplete'])
            self.assertIsNone(after['finish_checked_execution'])
            self.assertIsNone(bridge.cleanup_empty_session)
            self.assertFalse(bridge.task_prepared)
            # Resume and edits must still meet the unchanged ownership guard.
            await bridge.handle(dict(jsonrpc='2.0',id=11,method='tools/call',params=dict(
                name='workspace_cleanup',arguments=dict(action='resume',task_id=task))))
            self.assertIn('ownership reconciliation',json.dumps(out[-1]))
            failure = out[-1]['result']
            self.assertEqual(failure['structuredContent']['code'], 'NEO_PRIOR_TASK_CONFLICT')
            self.assertEqual(failure['structuredContent']['pendingReconciliationGroups'][0]['groupId'], 'prior-group')
            self.assertEqual(set(json.loads(failure['content'][0]['text'])), {'decision', 'reason'})
            await bridge.handle(dict(jsonrpc='2.0',id=12,method='tools/call',params=dict(
                name='tabs',arguments=dict(action='new',url='about:blank'))))
            failure = out[-1]['result']
            self.assertTrue(failure['isError'])
            self.assertFalse(failure['structuredContent']['requestedActionExecuted'])
            self.assertIn('NEO_PRIOR_TASK_CONFLICT', failure['content'][0]['text'])
            self.assertFalse(any(c.get('params',{}).get('name')=='tabs' for c in calls))

    async def test_durable_use_survives_reconnect_alias_loss_and_only_absence_clears_it(self):
        import tempfile
        task='00000000-0000-4000-8000-000000000001'
        pages=[dict(pageId=5,tabId=7,targetId='used',url='https://stale.example/',ownership='user',ownerAgentId=None)]
        tabs=[dict(tabId=7,targetId='used',url='https://example.com/editor')]
        targets=['used'];calls=[]
        def handler(request):
            rpc=json.loads(request.content);calls.append(rpc)
            code=rpc['params']['arguments']['code']
            value=(dict(tabs=tabs,targets=targets,pages=pages) if 'Browser.getTabs' in code
                   else dict(pages=pages,groups=[]) if 'Browser.getTabGroups' in code else pages)
            return response(request,dict(structuredContent=dict(ok=True,value=value)))
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as root:
            async def make():
                out=[]; b=Bridge('http://127.0.0.1:9010/mcp',out.append,state_root=root,task_id=task,
                    client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
                self.addAsyncCleanup(b.close);b.initialize=INIT;b.tool_session='s'
                return b,out
            async def invoke(b,out,action='check',**kw):
                await b.handle(dict(jsonrpc='2.0',id=10,method='tools/call',params=dict(name='workspace_cleanup',arguments=dict(action=action,task_id=task,**kw))))
                return out[-1]['result']['structuredContent']
            b,out=await make(); await invoke(b,out,'use',pageIds=[5],reason='Actual editor reuse for approved task')
            self.assertEqual(len(b.task_state.record['used_tabs']),1)
            fresh,out=await make(); self.assertEqual((await invoke(fresh,out))['pendingUsedTargetIds'],['used'])
            await invoke(fresh,out,'defer',pageIds=[5],condition='permission_missing',reason='User tab close permission absent; preserve document')
            self.assertEqual((await invoke(fresh,out))['cleanupStatus'],'deferred')
            again,out=await make(); self.assertEqual((await invoke(again,out))['decision'],'block')
            pages.clear()
            self.assertEqual((await invoke(again,out))['pendingUsedTargetIds'],['used'])
            tabs.clear();targets.clear()
            result=await invoke(again,out)
            self.assertEqual(result['closedUsedTargetIds'],['used'])
            self.assertEqual(again.task_state.record['used_tabs'],[])
            self.assertFalse(any(c['params']['name']!='run' for c in calls))

    async def test_raw_transport_has_no_task_scope_and_use_cannot_certify_it(self):
        out=[]; b=Bridge('http://127.0.0.1:9010/mcp',out.append)
        self.addAsyncCleanup(b.close);b.tool_session='s'
        await b.handle(dict(jsonrpc='2.0',id=1,method='tools/call',params=dict(name='workspace_cleanup',arguments=dict(action='use',task_id='00000000-0000-4000-8000-000000000001',pageIds=[1],reason='Require durable actual task binding'))))
        self.assertIn('durable bound task',out[-1]['result']['structuredContent']['reason'])
