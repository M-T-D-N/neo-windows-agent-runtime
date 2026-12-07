"""An earlier writer and a new work item share one real task and one session."""
import copy
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from neo_mcp_bridge import Bridge
import neo_work_items as wi

TASK = '00000000-0000-4000-8000-000000000001'
OLD = dict(targetId='prior', tabId=10, pageId=5, groupId='prior-group',
           url='https://example.com/draft/31', ownership='mine')
CURRENT = dict(OLD, ownership='other-agent', ownerAgentId='prior-writer')
NEW = dict(targetId='new', tabId=11, page=6, groupId='new-group', session='current',
           owner='current-writer', epoch=1, serverGeneration='instance', url='about:blank')
CATALOG = {'catalog':{'tools':[{'name':wi.NATIVE_TOOL,'inputSchema':{'properties':{'submission':{'type':'boolean'},'submitGuard':{'type':'object'},
    'action':{'enum':['bind','open','click','fill','navigate','upload','close']}}}}]}}
ATTEMPT = 'a' * 32


class WorkItemTests(unittest.IsolatedAsyncioTestCase):
    def test_note_editor_and_reader_share_the_protected_document(self):
        with self.assertRaisesRegex(ValueError,'already recorded'):
            wi.check_resource('https://note.com/fixture/n/n123456789abc',['https://note.com'],
                              [{'url':'https://editor.note.com/notes/n123456789abc/edit/'}])

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT'])
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        self.root = base / 'codex'
        self.root.mkdir()
        package = base / 'fixture-package'
        package.mkdir()
        key = sha256(str(package).encode()).hexdigest()[:20]
        self.intent = dict(task_id=TASK, work_item_id=key+'.note.draft')
        self.open = dict(self.intent, action='open',step_id='create',origins=['https://example.com'])
        self.receipt = base / (key+'.json')
        self.project = dict(schema_version=1,package_id=package.name,package=str(package),
            sites={'note':dict(local='ready',input_version='v1',account='fixture',external='unverified')},
            attempt=dict(id=ATTEMPT,site='note',mode='draft',input_version='v1',result='unknown',request_ref='fixture'))
        site = self.project['sites']['note']
        site['work_item_urls'] = ['https://example.com/'+p for p in ('draft/32','new','fresh')]
        site['submission_guard'] = dict(attempt_id=ATTEMPT, operation='draft',input_version='v1',
            url=site['work_item_urls'][0],selector='button.save',label='Save draft',
            account=dict(selector='#account',source='text',sha256=sha256(b'fixture').hexdigest()),
            inputs=[dict(selector='#title',source='value',sha256=sha256(b'Example').hexdigest())])
        self.receipt.write_text(json.dumps(self.project),encoding='utf-8')
        authorities={TASK:dict(kind='publishing_v1',client='codex',data_root=str(base),
                               sites={'note':['https://example.com']})}
        self.bridge = Bridge('http://127.0.0.1:1/mcp', lambda m:None,
                             state_root=self.root, task_id=TASK, catalog=CATALOG,work_item_authorities=authorities)
        self.addAsyncCleanup(self.bridge.close)
        self.bridge.tool_session = 'current'
        self.bridge.work_item_inventory_session = 'current'
        state = self.bridge.task_state
        state.save('prior-session', [OLD], [{'groupId':'prior-group','title':'former'}],
                   retained=[(('prior-session','prior',OLD['url']),'Retain the earlier unsaved editor')])
        self.original = state.read_record()
        self.pages = [dict(CURRENT)]
        self.native_calls = []
        self.binding = dict(NEW)
        self.bridge.inventory = AsyncMock(side_effect=self.inventory)
        self.bridge.work_item_rpc = AsyncMock(side_effect=self.native)

    async def inventory(self):
        return dict(pages=self.pages, targets=[p['targetId'] for p in self.pages],
                    groups=[{'groupId':p['groupId']} for p in self.pages])

    async def native(self, args, session):
        self.assertEqual(session, 'current')
        self.native_calls.append(copy.deepcopy(args))
        action = args['action']
        if action == 'open':
            self.assertEqual(args['protectedGroupIds'], ['prior-group'])
            self.assertEqual(args['protectedTargetIds'], ['prior'])
            self.pages.append(dict(pageId=6, targetId='new', tabId=11, groupId='new-group',
                                   ownership='mine',url='about:blank'))
        if action in ('bind','open'):
            return dict(capability=wi.NATIVE_TOOL, binding=dict(self.binding), issuedFreshBlank=action=='open')
        self.assertEqual(args['binding']['targetId'],'new')
        if action == 'navigate':
            self.pages[1]['url'] = self.binding['url'] = args['url']
        if action == 'close':
            self.pages.pop()
        return dict(capability=wi.NATIVE_TOOL, applied=True)

    async def test_new_item_while_old_editor_is_live_and_belongs_to_other_owner(self):
        await wi.execute(self.bridge,self.open)
        again = await wi.execute(self.bridge,self.open)
        self.assertEqual(again['targetId'],'new')
        await wi.execute(self.bridge,dict(self.intent,action='navigate',step_id='new-editor',
                                          url='https://example.com/draft/32'))
        await wi.execute(self.bridge,dict(self.intent,action='fill',step_id='title',selector='#title',value='Example'))
        await wi.execute(self.bridge,dict(self.intent,action='submit',step_id=ATTEMPT,selector='button.save'))
        with self.assertRaisesRegex(ValueError,'already recorded'):
            await wi.execute(self.bridge,dict(self.intent,action='submit',step_id=ATTEMPT,selector='button.save'))
        with self.assertRaisesRegex(ValueError,'already recorded'):
            await wi.execute(self.bridge,dict(self.intent,action='submit',step_id='renamed-attempt',selector='button.save'))
        with self.assertRaisesRegex(ValueError,'unknown'):
            await wi.execute(self.bridge,dict(self.intent,action='close',step_id='finish'))
        self.assertEqual(len(self.pages), 2)
        self.project['last_attempt'] = dict(id='b'*32,site='another-site',mode='draft',result='draft_verified')
        self.project['sites']['note'].update(external='draft_verified', verified_version='v1')
        self.project['sites']['note']['last_observation'] = dict(attempt_id=ATTEMPT, status='draft_verified',
            input_version='v1',account='fixture',account_checked=True,reopened=True,url='https://example.com/draft/32',
            observation_ref='fixture-service-readback')
        self.project['sites']['note']['work_item_urls'] = ['https://example.com/another']
        self.receipt.write_text(json.dumps(self.project),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'left the registered document'):
            await wi.execute(self.bridge,dict(self.intent,action='close',step_id='finish'))
        self.project['sites']['note']['work_item_urls'] = ['https://example.com/draft/32']
        self.receipt.write_text(json.dumps(self.project),encoding='utf-8')
        done = await wi.execute(self.bridge,dict(self.intent,action='close',step_id='finish'))
        self.assertEqual(done['state'],'closed')
        self.assertEqual([r['action'] for r in self.native_calls].count('open'),1)
        self.assertEqual([r['action'] for r in self.native_calls].count('click'),1)
        self.assertEqual([r['action'] for r in self.native_calls if r.get('submission')], ['click'])
        self.assertEqual(self.pages,[CURRENT])
        record = self.bridge.task_state.read_record()
        for key in ('pages','session','pages_session','groups','retained','prior_bindings','used_tabs'):
            self.assertEqual(record.get(key),self.original.get(key))

    async def test_stale_alias_owner_or_epoch_and_protected_resource_fail_before_input(self):
        await wi.execute(self.bridge,self.open)
        nav = dict(self.intent,action='navigate',step_id='next',url='https://example.com/fresh')
        for key, value in [('ownership','other-agent'),('tabId',10),('groupId','prior-group')]:
            previous = self.pages[1][key]
            self.pages[1][key] = value
            with self.assertRaises(ValueError):
                await wi.execute(self.bridge,nav)
            self.pages[1][key] = previous
        with self.assertRaisesRegex(ValueError,'already recorded'):
            await wi.execute(self.bridge,dict(nav,url=OLD['url']+'?ref=another'))
        self.binding['epoch'] += 1
        with self.assertRaisesRegex(ValueError,'expired'):
            await wi.execute(self.bridge,nav)
        self.assertFalse(any(r['action']=='navigate' for r in self.native_calls))

    async def test_lost_dispatch_response_remains_pending_after_reconnect(self):
        await wi.execute(self.bridge,self.open)
        async def lost(args, session):
            if args['action']=='bind':
                return await self.native(args, session)
            raise TimeoutError('response lost')
        self.bridge.work_item_rpc.side_effect = lost
        request = dict(self.intent,action='navigate',step_id='create-editor',url='https://example.com/new')
        with self.assertRaises(TimeoutError):
            await wi.execute(self.bridge,request)
        reopened = Bridge('http://127.0.0.1:1/mcp', lambda m:None,
                          state_root=self.root, task_id=TASK,catalog=CATALOG,work_item_authorities=self.bridge.work_item_authorities)
        self.addAsyncCleanup(reopened.close)
        reopened.tool_session = 'current'
        reopened.work_item_inventory_session = 'current'
        status = await wi.execute(reopened,dict(self.intent,action='status'))
        self.assertEqual(status['pending']['stepId'],'create-editor')
        with self.assertRaisesRegex(ValueError,'unresolved'):
            await wi.execute(reopened,dict(request,step_id='second-try'))

    async def test_old_server_and_unbound_task_never_dispatch(self):
        self.bridge.catalog = {'catalog':{'tools':[]}}
        with self.assertRaisesRegex(ValueError,'does not advertise'):
            await wi.execute(self.bridge,self.open)
        self.bridge.catalog = copy.deepcopy(CATALOG)
        self.bridge.catalog['catalog']['tools'][0]['inputSchema']['properties'].pop('submission')
        with self.assertRaisesRegex(ValueError,'does not advertise'):
            await wi.execute(self.bridge,self.open)
        self.bridge.catalog = CATALOG
        with self.assertRaisesRegex(ValueError,'actual conversation'):
            await wi.execute(self.bridge,dict(self.open,task_id='00000000-0000-4000-8000-000000000002'))
        self.assertEqual(self.native_calls,[])
        self.assertNotIn('work_items',self.bridge.task_state.read_record())

    async def test_missing_reservation_or_generic_click_sends_nothing(self):
        await wi.execute(self.bridge,self.open)
        calls = len(self.native_calls)
        self.project.pop('attempt')
        self.receipt.write_text(json.dumps(self.project),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'Reserve the exact site'):
            await wi.execute(self.bridge,dict(self.intent,action='navigate',step_id='edit',url='https://example.com/new'))
        with self.assertRaises(ValueError):
            await wi.execute(self.bridge,dict(self.intent,action='click',step_id='edit',selector='button'))
        self.assertEqual(len(self.native_calls),calls)

    async def test_partial_creation_persists_only_recovery_evidence_and_cannot_repeat(self):
        evidence = dict(targetId='created-blank',tabId=101,epoch=1)
        self.bridge.work_item_rpc.side_effect = wi.NativePartial(evidence)
        with self.assertRaises(wi.NativePartial):
            await wi.execute(self.bridge,self.open)
        status = await wi.execute(self.bridge,dict(self.intent,action='status'))
        self.assertEqual(status['recoveryEvidence'],evidence)
        self.assertEqual(status['pending']['action'],'open')
        retry = await wi.execute(self.bridge,dict(self.open,step_id='new-key'))
        self.assertEqual(retry,status)
        self.bridge.work_item_rpc.assert_awaited_once()

    async def test_item_classification_keeps_original_editor_protected(self):
        await wi.execute(self.bridge,self.open)
        state = self.bridge.task_state
        items = state.read_record()
        items['used_tabs'] = [dict(targetId='new',tabId=11,url='about:blank')]
        items['retained'].append([['current','new','about:blank'],'Inspect the newly issued work item'])
        state._write_record(items)
        await wi.execute(self.bridge,dict(self.intent,action='navigate',step_id='edit',url='https://example.com/new'))
        with self.assertRaisesRegex(ValueError,'already recorded'):
            await wi.execute(self.bridge,dict(self.intent,action='navigate',step_id='prior',url=OLD['url']))

    async def test_other_client_cannot_open_same_work_after_lost_submission(self):
        other = '00000000-0000-4000-8000-000000000002'
        second = Bridge('http://127.0.0.1:1/mcp', lambda m:None, state_root=self.root.parent/'agy',
                        task_id=other, catalog=CATALOG, work_item_authorities={other:dict(
                        self.bridge.work_item_authorities[TASK],clients=['codex','agy'])})
        self.addAsyncCleanup(second.close)
        self.project['sites']['note']['submission_guard'].update(url='https://example.com/new',selector='#save')
        self.receipt.write_text(json.dumps(self.project),encoding='utf-8')
        second.tool_session = second.work_item_inventory_session = 'agy-session'
        second.work_item_rpc = AsyncMock()
        await wi.execute(self.bridge,self.open)
        self.assertEqual((await wi.execute(second,dict(self.intent,task_id=other,action='status')))['state'],'active')
        with self.assertRaisesRegex(ValueError, 'another conversation'):
            await wi.execute(second,dict(self.open,task_id=other))
        await wi.execute(self.bridge,dict(self.intent,action='navigate',step_id='new',url='https://example.com/new'))
        async def lost(args,session):
            if args['action']=='click':
                raise TimeoutError('submission dispatched, response lost')
            return await self.native(args,session)
        self.bridge.work_item_rpc.side_effect = lost
        with self.assertRaises(TimeoutError):
            await wi.execute(self.bridge,dict(self.intent,action='submit',step_id=ATTEMPT,selector='#save'))
        self.project['attempt']['id']='b'*32
        self.receipt.write_text(json.dumps(self.project),encoding='utf-8')
        self.assertEqual((await wi.execute(second,dict(self.intent,task_id=other,action='status')))['state'],'pending')
        with self.assertRaisesRegex(ValueError, 'another conversation'):
            await wi.execute(second,dict(self.open,task_id=other))
        second.work_item_rpc.assert_not_awaited()
        self.project.pop('attempt')
        self.project['last_attempt'] = dict(id=ATTEMPT,site='note',mode='draft',result='draft_verified')
        self.project['sites']['note'].update(external='draft_verified', verified_version='v1')
        observation = dict(attempt_id=ATTEMPT, status='draft_verified', input_version='v1', account='fixture',
                           account_checked=True, reopened=True, url='https://example.com/new', observation_ref='fixture-observed')
        self.project['sites']['note']['last_observation'] = dict(observation,attempt_id='b'*32)
        close = dict(self.intent,action='close',step_id='cleanup')
        self.receipt.write_text(json.dumps(self.project),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'unknown'):
            await wi.execute(self.bridge,close)
        self.project['sites']['note']['last_observation'] = observation
        self.project['sites']['note']['account'] = 'other-account'
        self.project['sites']['note']['last_observation'] = dict(observation,account='other-account')
        self.receipt.write_text(json.dumps(self.project),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'unknown'):
            await wi.execute(self.bridge,close)
        self.project['sites']['note']['account'] = 'fixture'
        self.project['sites']['note']['last_observation'] = observation
        self.receipt.write_text(json.dumps(self.project),encoding='utf-8')
        self.bridge.work_item_rpc.side_effect = self.native
        self.assertEqual((await wi.execute(self.bridge,close))['state'],'closed')
        self.assertEqual((await wi.execute(second,dict(self.intent,task_id=other,action='status')))['state'],'submitted')

    async def test_returned_tab_cannot_dispatch_untracked_writes(self):
        await wi.execute(self.bridge,self.open)
        record = self.bridge.task_state.read_record()
        info = await self.inventory()
        for name,args in [('act',{'page':6}),('evaluate',{'page':6}),('tab_groups',{'action':'ungroup','pages':[6]})]:
            with self.assertRaisesRegex(ValueError,'managed work page'):
                wi.guard_ordinary_write(record,name,args,info)
        wi.guard_ordinary_write(record,'act',{'page':5},info)
        # The native hook checks the actual target of each script operation.
        wi.guard_ordinary_write(record,'run',{'code':'read an unrelated tab'},info,native_script_guard=True)
        with self.assertRaisesRegex(ValueError,'managed work page'):
            wi.guard_ordinary_write(record,'run',{'code':'read an unrelated tab'},info)

    async def test_registered_application_rechecks_participant_and_exact_resource(self):
        item_id='0'*20+'.fixture.send'
        scope = dict(task_id=TASK,work_item_id=item_id)
        entry = self.root.parent/(item_id+'.json')
        settings = dict(kind='intent_v1',clients=['codex','agy'],sites={'fixture':['https://example.com']},
                        operations=['send'],data_root=str(entry.parent))
        self.bridge.work_item_authorities={'applications':[settings]}
        record = dict(schema_version=1,work_item_id=item_id,state='ready',account='test',input_version='1',
                      urls=['https://example.com/new'],participants=[],
                      attempt=dict(id=ATTEMPT,site='fixture',mode='send',input_version='1',result='unknown',request_ref='test'))
        entry.write_text(json.dumps(record),encoding='utf-8')
        open_args=dict(scope,action='open',step_id='create',origins=['https://example.com'])
        with self.assertRaisesRegex(ValueError, 'did not authorize'):
            await wi.execute(self.bridge,open_args)
        record['participants']=[dict(client='codex',task_id=TASK)]
        entry.write_text(json.dumps(record),encoding='utf-8')
        await wi.execute(self.bridge,open_args)
        with self.assertRaisesRegex(ValueError,'exact resource'):
            await wi.execute(self.bridge,dict(scope,action='navigate',step_id='different',url='https://example.com/unknown'))
        await wi.execute(self.bridge,dict(scope,action='navigate',step_id='same',url=record['urls'][0]))
        record['participants']=[]
        entry.write_text(json.dumps(record),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'did not authorize'):
            await wi.execute(self.bridge,dict(scope,action='submit',step_id=ATTEMPT,selector='#save'))
        self.assertNotIn('click',[c['action'] for c in self.native_calls])

    async def test_reopen_recertifies_physical_owner(self):
        await wi.execute(self.bridge,self.open)
        self.pages[1]['ownership']='other-agent'
        with self.assertRaisesRegex(ValueError,'identity or ownership'):
            await wi.execute(self.bridge,self.open)
        self.assertEqual([c['action'] for c in self.native_calls].count('open'),1)

    async def test_submit_requires_exact_app_action_input_version_account_and_document(self):
        await wi.execute(self.bridge, self.open)
        await wi.execute(self.bridge,dict(self.intent,action='navigate',step_id='new',url='https://example.com/new'))
        params=dict(self.intent,action='submit',step_id=ATTEMPT,selector='button.save')
        site=self.project['sites']['note']
        guard=copy.deepcopy(site['submission_guard'])
        for changed in (dict(selector='#other-button'), dict(operation='publish'),dict(input_version='v2'),
                        dict(account=dict(guard['account'],sha256='0'*64)),dict(url='https://example.com/draft/32')):
            site['submission_guard']={**guard, 'url':'https://example.com/new', **changed}
            self.receipt.write_text(json.dumps(self.project),encoding='utf-8')
            with self.assertRaises(ValueError):
                await wi.execute(self.bridge, params)
        self.assertNotIn('click', [c['action'] for c in self.native_calls])

    async def test_next_item_reuses_owner_group_and_closes_only_its_issued_page(self):
        self.pages = [dict(OLD)]
        state = self.bridge.task_state
        group = OLD['groupId']
        state.save('current', self.pages, [{'groupId':group, 'title':'existing'}],
                   retained=[(('current', OLD['targetId'], OLD['url']), 'Keep the unsaved draft')])
        original = state.read_record()
        self.binding['groupId'] = group

        async def in_existing_group(args, session):
            reply = await self.native(args, session)
            if args['action'] == 'open':
                self.pages[-1]['groupId'] = group
                reply['reusedOwnerGroup'] = True
            return reply

        self.bridge.work_item_rpc.side_effect = in_existing_group
        issued = await wi.execute(self.bridge, self.open)
        self.assertEqual((issued['groupId'], issued['targetId']), (group, 'new'))
        self.assertEqual(await wi.execute(self.bridge, self.open), issued)
        await wi.execute(self.bridge, dict(self.intent, action='close', step_id='done'))
        self.assertEqual(self.pages, [OLD])
        self.assertEqual([c['action'] for c in self.native_calls].count('open'), 1)
        final = state.read_record()
        for key in ('pages','groups','retained','session','prior_bindings'):
            self.assertEqual(final.get(key),original.get(key))

    async def test_two_client_registrations_cannot_split_the_same_operation_journal(self):
        config = self.bridge.work_item_authorities[TASK]
        other = dict(config, client='agy', data_root=str(self.root))
        self.bridge.work_item_authorities['00000000-0000-4000-8000-000000000002'] = other
        with self.assertRaisesRegex(ValueError, 'Conflicting application roots'):
            await wi.execute(self.bridge, self.open)
        self.assertEqual(self.native_calls, [])
        other['data_root'] = str(Path(config['data_root']) / '.')
        self.assertEqual((await wi.execute(self.bridge, self.open))['targetId'], 'new')
