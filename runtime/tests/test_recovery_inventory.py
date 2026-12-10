"""The supported metadata read must not depend on successful ownership recovery."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from neo_mcp_bridge import Bridge, SESSION_META_KEY
from neo_cleanup import TOOL
from neo_task_state import TaskState

TASK = '00000000-0000-4000-8000-000000000001'
INIT = {'params': {'protocolVersion': '2026-07-28', 'capabilities': {},
                   'clientInfo': {'name': 'codex-test', 'version': '1'}}}
MEMBER = dict(pageId=10, tabId=20, targetId='current-target', groupId='current-group',
              windowId=30, url='https://example.com/login', ownership='user', ownerAgentId=None,
              title='not part of metadata contract', body='private draft must not escape')


class RetireMissingGroupTests(unittest.IsolatedAsyncioTestCase):
    def setup_task(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT'])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / (TASK + '.json')
        prior = dict(targetId='old-target', tabId=21, groupId='old-group',
                     url='https://example.com/previous')
        sibling = dict(targetId='sibling-target', tabId=22, groupId='sibling-group',
                       url='https://example.com/sibling')
        saved = dict(schema_version=1, task_id=TASK, state_revision=73, session='same-session',
                     pages_session='older-session', pages=[prior, sibling], groups=[
                         dict(id='old-group'), dict(id='sibling-group')],
                     prior_bindings=[dict(prior, session='older-session')],
                     used_tabs=[dict(targetId=prior['targetId']), dict(targetId='other-user')],
                     retained=[[['older-session', prior['targetId'], prior['url']], 'Old work']],
                     review_required=[['older-session', prior['targetId'], prior['url']]],
                     outputs=[dict(path='old-result.txt')])
        self.path.write_text(json.dumps(saved), encoding='utf-8')
        self.saved = saved
        self.neighbor = self.root / 'unrelated.json'
        self.neighbor.write_text('unrelated untouched', encoding='utf-8')
        self.pages = [dict(sibling, pageId=22, ownership='mine'),
                      dict(targetId='other-user', tabId=23, pageId=23, groupId=None,
                           url='https://example.com/other', ownership='user')]
        for page in self.pages:
            page['windowId'] = 30
        self.groups = [dict(id='sibling-group')]
        self.native_only = []
        self.change_revision_during_proof = False
        self.disagree = False
        self.inventory_reads = 0
        self.inventory_transform = None
        self.calls = []
        self.selection = dict(group_id='old-group', revision=73,
                              target_ids=['old-target'], confirmed=True)

    def connect(self):
        output = []
        def handler(request):
            rpc = json.loads(request.content)
            params = rpc.get('params') or {}
            name = params.get('name')
            args = params.get('arguments') or {}
            self.calls.append((name or rpc['method'], args))
            result = {'_meta': {SESSION_META_KEY: 'same-session'}}
            if name == 'run':
                tabs = [{k:p[k] for k in ('targetId','tabId','url','groupId','windowId')} for p in self.pages]
                targets = [dict(targetId=p['targetId'], url=p['url'], type='page') for p in tabs]
                targets.extend(self.native_only)
                if 'Browser.getTabs' in args['code']:
                    self.inventory_reads += 1
                    if self.change_revision_during_proof:
                        self.path.write_text(json.dumps(dict(self.saved, state_revision=74)), encoding='utf-8')
                    groups = [dict(group, windowId=30,
                                   tabIds=[t['tabId'] for t in tabs if t.get('groupId') == group['id']])
                              for group in self.groups]
                    windows = [dict(windowId=30, tabCount=len(tabs))]
                    data = dict(tabs=tabs, pages=self.pages, groups=groups, targets=targets, windows=windows)
                    if self.disagree:
                        data['targets'] = []
                    if self.inventory_transform:
                        self.inventory_transform(self.inventory_reads, data)
                else:
                    data = dict(pages=self.pages, groups=self.groups,
                                targets=[t['targetId'] for t in targets])
                result['structuredContent'] = {'ok': True, 'value': data}
            if name == 'tabs':
                if args['action'] == 'new':
                    self.pages.append(dict(targetId='fresh-target', pageId=99, tabId=99,
                                           url=args['url'], groupId=None, windowId=30, ownership='mine'))
                if args['action'] == 'close':
                    self.pages = [page for page in self.pages if page['pageId'] != args['page']]
                result['content'] = [{'type':'text','text':'native tabs response'}]
            return httpx.Response(200, json={'jsonrpc':'2.0', 'id':rpc['id'], 'result':result})
        bridge = Bridge('http://127.0.0.1:9010/mcp', output.append,
                        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                        state_root=self.root, task_id=TASK)
        bridge.initialize = INIT
        bridge.starter = AsyncMock(side_effect=AssertionError('Retirement has no launch authority'))
        self.addAsyncCleanup(bridge.close)
        return bridge, output

    def cleanup_request(self, action='retire', **args):
        return {'jsonrpc':'2.0', 'id':1, 'method':'tools/call', 'params':{
            'name':'workspace_cleanup', 'arguments':dict(action=action, task_id=TASK, **args)}}

    def tabs_request(self, action, **args):
        return {'jsonrpc':'2.0', 'id':2, 'method':'tools/call', 'params':{
            'name':'tabs', 'arguments':dict(action=action, **args)}}

    async def test_explicit_retirement_drops_only_the_absent_group_and_reloads_stale_bridge(self):
        self.setup_task()
        bridge, output = self.connect()
        stale, stale_output = self.connect()
        await bridge.handle(self.cleanup_request('begin'))
        begin = output[-1]['result']['structuredContent']
        self.assertEqual(begin['stateRevision'], 73)
        self.assertEqual(begin['recordedGroupTargets']['old-group'], ['old-target'])
        await bridge.handle(self.cleanup_request('resume'))
        self.assertIn('read-only restored candidates', json.dumps(output[-1]))
        reason = output[-1]['result']['structuredContent']['reason']
        self.assertEqual(json.loads(reason.rsplit('candidates: ', 1)[1]),
                         [{'priorGroupId': 'old-group', 'candidates': []}])
        self.assertEqual(json.loads(self.path.read_bytes()), self.saved)
        self.assertIn('No restored candidates', reason)
        self.assertIn('assess_retirement', reason)
        self.assertNotIn('Explicit human designation required', reason)
        await bridge.handle(self.cleanup_request('check'))
        check_reason = output[-1]['result']['structuredContent']['reason']
        self.assertIn('No restored candidates', check_reason)
        self.assertIn('assess_retirement', check_reason)
        await bridge.handle(self.tabs_request('list'))
        receipt = output[-1]['result'].get('_meta', {}).get('com.workspace.neo/inventory_receipt')
        baseline = self.path.read_bytes()
        await bridge.handle(self.cleanup_request('assess_retirement', group_id='old-group',
                                                 inventory_receipt=receipt))
        assessment = output[-1]['result']['structuredContent']
        self.assertEqual(assessment['retirementStatus'], 'absent_at_assessment')
        self.assertEqual(assessment['retirementInput'],
                         dict(group_id='old-group', revision=73, target_ids=['old-target']))
        self.assertTrue(assessment['userAuthorizationRequired'])
        self.assertEqual(self.path.read_bytes(), baseline)
        await bridge.handle(self.cleanup_request(retirement=assessment['retirementInput']))
        self.assertEqual(output[-1]['result']['structuredContent']['decision'], 'block')
        self.assertEqual(self.path.read_bytes(), baseline)
        queued = stale.handle(self.tabs_request('new', url='about:blank'))
        await bridge.handle(self.cleanup_request(retirement=self.selection))
        value = output[-1]['result']['structuredContent']
        self.assertEqual(value, dict(retiredGroupId='old-group', previousRevision=73, stateRevision=74,
                         absenceVerified=dict(nativeTabs=2,nativeTargets=2,nativeGroups=1),
                         freshInventoryRequired=True))
        self.assertEqual(bridge.task_state.record['pages'], [self.saved['pages'][1]])
        self.assertEqual(bridge.task_state.record['used_tabs'], [self.saved['used_tabs'][1]])
        self.assertEqual(bridge.task_state.record['outputs'], self.saved['outputs'])
        self.assertEqual(bridge.task_state.record['retired_bindings'][0]['removed']['retained'],
                         self.saved['retained'])
        self.assertEqual(bridge.task_state.record['retired_bindings'][0]['removed']['prior_bindings'],
                         self.saved['prior_bindings'])
        self.assertEqual(self.neighbor.read_text(encoding='utf-8'), 'unrelated untouched')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'retirement changed'):
            stale.task_state._write_record()
        self.assertEqual(self.path.read_bytes(), before)
        await queued
        self.assertIn('predates task retirement', json.dumps(stale_output[-1]))
        self.assertFalse(any(name == 'tabs' and args['action'] == 'new' for name,args in self.calls))
        await stale.handle(self.tabs_request('list'))
        receipt = stale_output[-1]['result']['_meta']['com.workspace.neo/inventory_receipt']
        await stale.handle(self.tabs_request('new', url='about:blank', inventory_receipt=receipt))
        self.assertFalse(stale_output[-1]['result'].get('isError'))
        self.assertEqual(sum(name == 'tabs' and args['action'] == 'new' for name,args in self.calls), 1)
        current = TaskState(self.root).bind(TASK)
        self.assertEqual({p['targetId'] for p in current['pages']}, {'sibling-target', 'fresh-target'})
        self.assertEqual(current['retired_bindings'][0]['removed']['pages'], [self.saved['pages'][0]])
        self.assertEqual(self.neighbor.read_text(encoding='utf-8'), 'unrelated untouched')
        bridge.starter.assert_not_awaited()
        stale.starter.assert_not_awaited()

    async def test_native_only_target_and_possible_restored_url_both_preserve_the_record(self):
        self.setup_task()
        bridge, output = self.connect()
        before = self.path.read_bytes()
        for target in (dict(targetId='old-target', url='https://example.com/moved', type='page'),
                       dict(targetId='new-physical', url=self.saved['pages'][0]['url'], type='page')):
            self.native_only = [target]
            await bridge.handle(self.cleanup_request(retirement=self.selection))
            self.assertIn('possible restored page still exists', json.dumps(output[-1]))
            self.assertEqual(self.path.read_bytes(), before)
        self.native_only = []
        self.groups.append(dict(id='old-group'))
        await bridge.handle(self.cleanup_request(retirement=self.selection))
        self.assertIn('still exists', json.dumps(output[-1]))
        self.assertEqual(self.path.read_bytes(), before)

    async def test_revision_permission_and_inventory_checks_fail_closed(self):
        self.setup_task()
        bridge, output = self.connect()
        before = self.path.read_bytes()
        for changed in (dict(confirmed=False), dict(revision=72), dict(target_ids=['other-user'])):
            await bridge.handle(self.cleanup_request(retirement=dict(self.selection, **changed)))
            self.assertIn('"decision": "block"', json.dumps(output[-1]['result']['structuredContent']))
            self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.calls, [])
        self.disagree = True
        await bridge.handle(self.cleanup_request(retirement=self.selection))
        self.assertIn('inventory sources disagree', json.dumps(output[-1]))
        self.assertEqual(self.path.read_bytes(), before)
        self.disagree = False
        self.change_revision_during_proof = True
        await bridge.handle(self.cleanup_request(retirement=self.selection))
        self.assertIn('Task changed since verification', json.dumps(output[-1]))
        self.assertEqual(json.loads(self.path.read_bytes()), dict(self.saved, state_revision=74))

    async def test_same_tab_id_protects_live_tab_after_renderer_url_and_group_change(self):
        self.setup_task()
        bridge, output = self.connect()
        before = self.path.read_bytes()
        old = self.saved['pages'][0]
        self.pages.append(dict(targetId='replacement-renderer', tabId=old['tabId'], pageId=29,
                               groupId=None, windowId=30, url='https://example.com/changed-url', ownership='user'))
        await bridge.handle(self.cleanup_request(retirement=self.selection))
        self.assertIn('possible restored page still exists', json.dumps(output[-1]))
        self.assertEqual(self.path.read_bytes(), before)

    async def test_mismatched_physical_alias_and_inventory_drift_preserve_record(self):
        self.setup_task()
        bridge, output = self.connect()
        before = self.path.read_bytes()
        def incorrect_alias(_, data):
            data['pages'] = [dict(data['pages'][0], tabId=35), *data['pages'][1:]]
        self.inventory_transform = incorrect_alias
        await bridge.handle(self.cleanup_request(retirement=self.selection))
        self.assertIn('physical tab identities disagree', json.dumps(output[-1]))
        self.assertEqual(self.path.read_bytes(), before)
        def restored_between_reads(reads, data):
            if reads == 3:
                data['targets'].append(dict(targetId='restored-between-reads',
                    url=self.saved['pages'][0]['url'], type='page'))
        self.inventory_transform = restored_between_reads
        await bridge.handle(self.cleanup_request(retirement=self.selection))
        self.assertIn('possible restored page still exists', json.dumps(output[-1]))
        self.assertEqual(self.path.read_bytes(), before)
        def other_change_between_reads(reads, data):
            if reads == 5:
                data['targets'].append(dict(targetId='new-native-background',
                    url='https://example.com/unrelated', type='service_worker'))
        self.inventory_transform = other_change_between_reads
        await bridge.handle(self.cleanup_request(retirement=self.selection))
        self.assertIn('Browser inventory changed during retirement', json.dumps(output[-1]))
        self.assertEqual(self.path.read_bytes(), before)

    async def test_restore_during_final_endpoint_check_preserves_binding(self):
        self.setup_task()
        bridge, output = self.connect()
        before = self.path.read_bytes()
        guard = bridge.guard_endpoint

        async def guard_with_restore(*args, **kwargs):
            result = await guard(*args, **kwargs)
            if self.inventory_reads == 1:
                self.native_only = [dict(targetId='restoring-new-renderer', type='page', url='about:blank')]
            return result

        bridge.guard_endpoint = guard_with_restore
        await bridge.handle(self.cleanup_request(retirement=self.selection))
        self.assertIn('Unmapped browser target may be a restoring tab', json.dumps(output[-1]))
        self.assertEqual(self.path.read_bytes(), before)

    async def test_incomplete_window_group_or_page_inventory_cannot_retire(self):
        self.setup_task()
        bridge, output = self.connect()
        before = self.path.read_bytes()
        cases = (
            lambda _, data: data['windows'][0].update(tabCount=3),
            lambda _, data: data['groups'][0].update(tabIds=[123]),
            lambda _, data: data['groups'][0].update(windowId=123),
            lambda _, data: data['targets'].append(dict(targetId='unmapped', type='page', url='about:blank')),
        )
        for case in cases:
            self.inventory_transform = case
            await bridge.handle(self.cleanup_request(retirement=self.selection))
            self.assertIn('"decision": "block"', json.dumps(output[-1]))
            self.assertEqual(self.path.read_bytes(), before)

    async def test_begin_reads_fresh_revision_from_a_second_connections_ordinary_write(self):
        self.setup_task()
        first, output = self.connect()
        writer, _ = self.connect()
        await first.handle(self.cleanup_request('begin'))
        self.assertEqual(output[-1]['result']['structuredContent']['stateRevision'], 73)
        writer.task_state.record['prior_bindings'].append(dict(self.saved['pages'][0],
            targetId='also-recorded', tabId=25, session='older-session'))
        writer.task_state._write_record()
        await first.handle(self.cleanup_request('begin'))
        observed = output[-1]['result']['structuredContent']
        self.assertEqual(observed['stateRevision'], 74)
        self.assertEqual(observed['recordedGroupTargets']['old-group'], ['also-recorded', 'old-target'])
        self.assertEqual(first.task_state.record['state_revision'], 73)
        self.assertEqual(self.calls, [])

    async def test_non_tab_worker_at_prior_url_is_not_a_restored_browser_tab(self):
        self.setup_task()
        self.native_only = [dict(type='service_worker', targetId='worker',
                                 url=self.saved['pages'][0]['url'])]
        bridge, output = self.connect()
        await bridge.handle(self.tabs_request('list'))
        before = self.path.read_bytes()
        await bridge.handle(self.cleanup_request('assess_retirement', group_id='old-group'))
        self.assertEqual(output[-1]['result']['structuredContent']['retirementStatus'], 'absent_at_assessment')
        self.assertEqual(self.path.read_bytes(), before)
        self.native_only[0]['tabId'] = 506
        await bridge.handle(self.cleanup_request('assess_retirement', group_id='old-group'))
        self.assertEqual(output[-1]['result']['structuredContent']['decision'], 'block')
        self.assertEqual(self.path.read_bytes(), before)

    async def test_two_restored_groups_report_both_even_after_selecting_one(self):
        self.setup_task()
        selections = []
        for index, prior in enumerate(self.saved['pages']):
            group = 'restored-' + str(index)
            target = 'restored-target-' + str(index)
            selections.append(dict(prior_group_id=prior['groupId'], group_id=group,
                reason='Operator selected the complete restored group',
                pages=[dict(targetId=target, url=prior['url'])]))
        self.pages = [dict(pageId=40+i, tabId=40+i, windowId=30, groupId=s['group_id'],
                           ownership='user', ownerAgentId=None, **s['pages'][0]) for i,s in enumerate(selections)]
        self.groups = [dict(id=s['group_id']) for s in selections]
        bridge, output = self.connect()
        await bridge.handle(self.tabs_request('list'))
        for selection in selections:
            await bridge.handle(self.cleanup_request('resume', recovery=selection))
            why = output[-1]['result']['structuredContent']['reason']
            self.assertIn('multiple prior groups', why)
            for group in selections:
                self.assertIn(group['prior_group_id'], why)
        self.assertFalse(any(name == 'tabs' and args['action'] != 'list' for name,args in self.calls))
        self.assertEqual(bridge.task_state.record['pages'], self.saved['pages'])

        # A user authorizes a fresh start, leaving the two restored tabs in place.
        # Each archive must check the latest revision, even in the same bridge.
        live = copy.deepcopy(self.pages)
        for index, selection in enumerate(selections):
            await bridge.handle(self.cleanup_request('begin'))
            state = output[-1]['result']['structuredContent']
            old_group = selection['prior_group_id']
            abandonment = dict(group_id=old_group, revision=state['stateRevision'],
                               target_ids=state['recordedGroupTargets'][old_group], confirmed=True)
            if index:
                await bridge.handle(self.cleanup_request('abandon', abandonment=dict(abandonment, revision=old_revision)))
                self.assertIn('revision', output[-1]['result']['structuredContent']['reason'])
            old_revision = abandonment['revision']
            await bridge.handle(self.cleanup_request('abandon', abandonment=abandonment))
            self.assertEqual(output[-1]['result']['structuredContent']['abandonedGroupId'], old_group)
        await bridge.handle(self.tabs_request('list'))
        receipt = output[-1]['result']['_meta']['com.workspace.neo/inventory_receipt']
        await bridge.handle(self.tabs_request('new', url='about:blank', inventory_receipt=receipt))
        self.assertFalse(output[-1]['result'].get('isError'))
        self.assertEqual(self.pages[:-1], live)
        self.assertEqual(self.neighbor.read_text(encoding='utf-8'), 'unrelated untouched')

    async def test_failed_recovery_save_does_not_replace_in_memory_scope(self):
        self.setup_task()
        state = TaskState(self.root)
        state.bind(TASK)
        before = copy.deepcopy(state.record)
        changed = dict(before, state_revision=before['state_revision']+1)
        self.path.write_text(json.dumps(changed), encoding='utf-8')
        pages = [dict(p, ownership='mine') for p in before['pages']]
        with self.assertRaisesRegex(ValueError, 'changed in another connection'):
            state.save(before['pages_session'], pages, before['groups'])
        self.assertEqual(state.record, before)
        self.assertEqual(state.read_record(), changed)
        with self.assertRaisesRegex(ValueError, 'changed in another connection'):
            state.checkpoint_session('another-session')
        self.assertEqual(state.record, before)
        self.assertEqual(state.read_record(), changed)

    async def test_retirement_assessment_preserves_possible_live_tab_and_rejects_drift(self):
        for case in ('same-address', 'different-revision', 'inventory-drift', 'unknown-group'):
            with self.subTest(case=case):
                self.setup_task()
                if case == 'same-address':
                    # An ungrouped same-address tab is not a restored group candidate.
                    self.pages.append(dict(targetId='separate', tabId=41, pageId=41,
                                           groupId=None, url=self.saved['pages'][0]['url'],
                                           windowId=30, ownership='user'))
                if case == 'different-revision':
                    self.change_revision_during_proof = True
                if case == 'inventory-drift':
                    def change_between_reads(count, data):
                        if count == 2:
                            data['targets'].append(dict(targetId='new-service-worker',
                                                        type='service_worker', url='https://example.com/sw'))
                    self.inventory_transform = change_between_reads
                bridge, output = self.connect()
                await bridge.handle(self.tabs_request('list'))
                receipt = output[-1]['result'].get('_meta', {}).get('com.workspace.neo/inventory_receipt')
                before = self.path.read_bytes()
                group = 'unknown-group' if case == 'unknown-group' else 'old-group'
                await bridge.handle(self.cleanup_request('assess_retirement', group_id=group,
                                                         inventory_receipt=receipt))
                value = output[-1]['result']['structuredContent']
                self.assertEqual(value['decision'], 'block')
                self.assertNotIn('retirementInput', value)
                if case == 'different-revision':
                    self.assertEqual(json.loads(self.path.read_bytes()), dict(self.saved, state_revision=74))
                else:
                    self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual([args['action'] for name, args in self.calls if name == 'tabs'], ['list'])
                self.assertEqual(self.neighbor.read_text(encoding='utf-8'), 'unrelated untouched')

    async def test_abandon_archives_only_old_binding_and_preserves_same_url_tabs(self):
        self.setup_task()
        old = self.saved['pages'][0]
        same_address = [
            dict(old, targetId='restored-or-reopened', groupId='different-group',
                 tabId=41, pageId=41, windowId=30, ownership='user', ownerAgentId=None),
            dict(old, targetId='peer-target', groupId='peer-group',
                 tabId=42, pageId=42, windowId=30, ownership='other-agent', ownerAgentId='peer'),
        ]
        self.pages.extend(same_address)
        self.groups.extend(dict(id=p['groupId']) for p in same_address)
        visible_pages = copy.deepcopy(self.pages)
        bridge, output = self.connect()
        stale, stale_output = self.connect()
        await bridge.handle(self.cleanup_request(retirement=self.selection))
        self.assertIn('still exists', output[-1]['result']['structuredContent']['reason'])
        self.assertEqual(json.loads(self.path.read_bytes()), self.saved)
        queued = stale.handle(self.tabs_request('new', url='https://example.com/new'))
        await bridge.handle(self.cleanup_request('abandon', abandonment=self.selection))
        value = output[-1]['result']['structuredContent']
        self.assertEqual(value['abandonedGroupId'], 'old-group')
        self.assertEqual(value['stateRevision'], 74)
        self.assertFalse(value['browserTabsChanged'])
        self.assertTrue(value['freshInventoryRequired'])
        self.assertEqual(self.pages, visible_pages)
        record = json.loads(self.path.read_bytes())
        self.assertEqual(record['pages'], [self.saved['pages'][1]])
        self.assertEqual(record['outputs'], self.saved['outputs'])
        receipt = record['retired_bindings'][-1]
        self.assertEqual(receipt['disposition'], 'abandoned')
        self.assertEqual(receipt['removed']['pages'], [old])
        self.assertEqual(self.neighbor.read_text(encoding='utf-8'), 'unrelated untouched')
        # The two evidence snapshots are the only native calls during abandonment.
        self.assertEqual(self.inventory_reads, 3)  # rejected retire + two abandonment reads
        self.assertTrue(all('Browser.getTabs' in args['code'] for name, args in self.calls if name == 'run'))
        self.assertFalse(any(name == 'tabs' for name, _ in self.calls))
        await queued
        self.assertIn('predates task retirement', json.dumps(stale_output[-1]))
        await stale.handle(self.tabs_request('list'))
        inventory = stale_output[-1]['result']['_meta']['com.workspace.neo/inventory_receipt']
        await stale.handle(self.tabs_request('new', url='https://example.com/new', inventory_receipt=inventory))
        self.assertFalse(stale_output[-1]['result'].get('isError'))
        self.assertEqual(self.pages[:-1], visible_pages)

    def prepare_passive_scope(self):
        self.setup_task()
        old = self.saved['pages'][0]
        self.saved.update(retained=[], review_required=[],
                          passive_scope=dict(revision=73, pages=[dict(old)]))
        self.path.write_text(json.dumps(self.saved), encoding='utf-8')
        self.groups.append(dict(id='old-group'))
        self.pages.append(dict(old, targetId='replacement', tabId=41, pageId=41, windowId=30,
                               url='chrome://newtab/', ownership='user', ownerAgentId=None))

    async def test_plain_resume_auto_retires_one_scoped_binding_without_browser_dispatch(self):
        self.prepare_passive_scope()
        before = copy.deepcopy((self.pages, self.groups))
        actor, out = self.connect()
        queued_bridge, queued_out = self.connect()
        queued = queued_bridge.handle(self.tabs_request('new', url='https://example.com/queued'))
        await actor.handle(self.cleanup_request('resume'))
        value = out[-1]['result']['structuredContent']
        self.assertEqual(value.get('autoRetiredGroupId'), 'old-group', value)
        self.assertTrue(value['freshInventoryRequired'])
        self.assertFalse(value['requestedActionExecuted'])
        self.assertEqual(self.inventory_reads, 2)
        self.assertFalse(any(name == 'tabs' for name, _ in self.calls))
        self.assertEqual((self.pages, self.groups), before)
        record = json.loads(self.path.read_bytes())
        self.assertEqual(record['pages'], [self.saved['pages'][1]])
        self.assertEqual(record['retired_bindings'][-1]['disposition'], 'auto_retired')
        self.assertEqual(record['outputs'], self.saved['outputs'])
        await queued
        self.assertIn('predates task retirement', json.dumps(queued_out[-1]))

    async def test_standing_approval_archives_missing_retained_review_binding(self):
        self.setup_task()
        bridge, replies = self.connect()
        bridge.archive_absent_bindings = True
        before = copy.deepcopy((self.pages, self.groups))
        retained = copy.deepcopy(self.saved['retained'])
        await bridge.handle(self.tabs_request('list'))
        await bridge.handle(self.cleanup_request('assess_retirement', group_id='old-group'))
        assessment = replies[-1]['result']['structuredContent']
        self.assertFalse(assessment['userAuthorizationRequired'])
        await bridge.handle(self.cleanup_request('resume'))
        result = replies[-1]['result']['structuredContent']
        self.assertEqual(result['autoRetiredGroupId'], 'old-group')
        self.assertEqual(result['retirementPolicy'], 'standing_absence_authorization')
        self.assertTrue(result['priorOutcomeReadbackRequired'])
        self.assertTrue(result['freshInventoryRequired'])
        self.assertFalse(result['browserTabsChanged'])
        self.assertFalse(result['requestedActionExecuted'])
        record = json.loads(self.path.read_bytes())
        self.assertEqual(record['retired_bindings'][-1]['removed']['retained'], retained)
        self.assertEqual(record['retired_bindings'][-1]['removed']['review_required'], self.saved['review_required'])
        self.assertEqual(record['pages'], [self.saved['pages'][1]])
        self.assertEqual(record['outputs'], self.saved['outputs'])
        self.assertEqual((self.pages, self.groups), before)
        self.assertEqual(self.inventory_reads, 4)

    async def test_standing_approval_preserves_live_uncertain_and_pending_bindings(self):
        for reason in ('same-url', 'replacement-group', 'deferred', 'work-item', 'concurrent-change'):
            with self.subTest(reason=reason):
                self.setup_task()
                old = self.saved['pages'][0]
                if reason == 'same-url':
                    self.pages[-1]['url'] = old['url']
                if reason == 'replacement-group':
                    self.groups.append(dict(id='old-group'))
                    self.pages[-1]['groupId'] = 'old-group'
                if reason == 'deferred':
                    self.saved['used_tabs'][0]['deferred'] = {'condition': 'request_pending'}
                if reason == 'work-item':
                    self.saved['work_items'] = {'pending-item': {
                        'state': 'pending', 'binding': {'targetId': old['targetId']}}}
                if reason == 'concurrent-change':
                    self.change_revision_during_proof = True
                self.path.write_text(json.dumps(self.saved), encoding='utf-8')
                bridge, replies = self.connect()
                bridge.archive_absent_bindings = True
                await bridge.handle(self.cleanup_request('resume'))
                result = replies[-1]['result']['structuredContent']
                self.assertEqual(result.get('decision'), 'block', result)
                record = json.loads(self.path.read_bytes())
                self.assertEqual(record['pages'], self.saved['pages'])
                self.assertFalse(record.get('retired_bindings'))
                self.assertFalse(any(name == 'tabs' for name, _ in self.calls))

    async def test_auto_resume_preserves_unproven_protected_and_unstable_bindings(self):
        for case in ('legacy', 'legacy-writer', 'same-url', 'retained', 'review', 'deferred', 'tab-id',
                     'unknown-owner', 'hidden-target', 'revision-drift', 'inventory-drift', 'lost-session'):
            with self.subTest(case=case):
                self.prepare_passive_scope()
                old = self.saved['pages'][0]
                if case == 'legacy':
                    self.saved.pop('passive_scope')
                if case == 'legacy-writer':
                    self.saved['state_revision'] += 1
                if case == 'same-url':
                    self.pages[-1]['url'] = old['url']
                if case == 'retained':
                    self.saved['retained'] = [[['older-session', old['targetId'], old['url']], 'Unsaved draft']]
                if case == 'review':
                    self.saved['review_required'] = [['older-session', old['targetId'], old['url']]]
                if case == 'deferred':
                    self.saved['used_tabs'][0]['deferred'] = {'condition':'pending'}
                if case == 'tab-id':
                    self.pages[-1]['tabId'] = old['tabId']
                if case == 'unknown-owner':
                    self.pages[-1]['ownership'] = 'other-agent'
                if case == 'hidden-target':
                    self.native_only.append(dict(targetId=old['targetId'], type='page', url=old['url']))
                if case == 'revision-drift':
                    self.change_revision_during_proof = True
                if case == 'inventory-drift':
                    def drift(read, data):
                        if read == 2:
                            data['targets'].append(dict(targetId='new-worker', type='worker', url=''))
                    self.inventory_transform = drift
                self.path.write_text(json.dumps(self.saved), encoding='utf-8')
                actor, out = self.connect()
                if case == 'lost-session':
                    actor.guard_endpoint = AsyncMock(return_value=False)
                await actor.handle(self.cleanup_request('resume'))
                result = out[-1]['result']['structuredContent']
                self.assertEqual(result.get('decision'), 'block', result)
                stored = json.loads(self.path.read_bytes())
                self.assertEqual(stored['pages'], self.saved['pages'])
                self.assertFalse(stored.get('retired_bindings'))
                self.assertFalse(any(name == 'tabs' for name, _ in self.calls))

    async def test_same_session_owned_replacement_cannot_displace_unverified_binding(self):
        for protection in ('legacy', 'retained draft'):
            with self.subTest(protection=protection):
                self.prepare_passive_scope()
                self.saved['pages_session'] = self.saved['session']
                self.pages[-1]['ownership'] = 'mine'
                if protection == 'legacy':
                    del self.saved['passive_scope']
                else:
                    old = self.saved['pages'][0]
                    self.saved['retained'] = [[[self.saved['session'], old['targetId'], old['url']], 'Unsaved draft']]
                self.path.write_text(json.dumps(self.saved), encoding='utf-8')
                before = copy.deepcopy((self.pages, self.groups))
                actor, replies = self.connect()
                await actor.handle(self.cleanup_request('resume'))
                self.assertEqual(replies[-1]['result']['structuredContent'].get('decision'), 'block')
                await actor.handle(self.tabs_request('new', url='https://example.com/fresh'))
                self.assertTrue(replies[-1]['result'].get('isError'), replies[-1])
                stored = json.loads(self.path.read_bytes())
                for field in ('pages', 'prior_bindings', 'groups', 'retained', 'used_tabs', 'outputs'):
                    self.assertEqual(stored[field], self.saved[field], field)
                self.assertFalse(stored.get('retired_bindings'))
                self.assertEqual((self.pages, self.groups), before)
                self.assertFalse(any(name == 'tabs' for name, _ in self.calls))

    async def test_risky_dispatch_invalidates_passive_proof_before_response_loss(self):
        self.prepare_passive_scope()
        old = self.saved['pages'][0]
        self.pages[-1] = dict(old, pageId=41, windowId=30, ownership='mine')
        self.saved['pages_session'] = self.saved['session']
        self.saved['passive_scope']['pages'][0]['windowId'] = 30
        self.path.write_text(json.dumps(self.saved), encoding='utf-8')
        actor, out = self.connect()
        original_post = actor.post
        dispatched = []
        async def lose_response(message, **kwargs):
            if message.get('params', {}).get('name') == 'act':
                dispatched.append(message['id'])
                on_disk = json.loads(self.path.read_bytes())
                self.assertIsNone(TaskState.passive_pages(on_disk))
                raise httpx.ReadTimeout('test lost response')
            return await original_post(message, **kwargs)
        actor.post = lose_response
        await actor.handle(dict(id=99, method='tools/call', params=dict(name='act',
                                arguments=dict(kind='click', page=41, ref='e1'))))
        self.assertEqual(dispatched, [99])
        self.assertIn('OUTCOME_UNKNOWN', json.dumps(out[-1]))
        self.pages[-1] = dict(old, targetId='replacement', tabId=41, pageId=41, windowId=30,
                              url='chrome://newtab/', ownership='user', ownerAgentId=None)
        reconnected, replies = self.connect()
        await reconnected.handle(self.cleanup_request('resume'))
        self.assertEqual(replies[-1]['result']['structuredContent'].get('decision'), 'block')
        self.assertFalse(json.loads(self.path.read_bytes()).get('retired_bindings'))

    async def test_abandon_leaves_replacement_members_in_their_existing_group(self):
        self.setup_task()
        old = self.saved['pages'][0]
        self.groups.append(dict(id='old-group'))
        self.pages.extend([
            dict(old, targetId='new-tab', tabId=41, pageId=41, windowId=30,
                 url='chrome://newtab/', ownership='user', ownerAgentId=None),
            dict(old, targetId='same-url-peer', tabId=42, pageId=42, windowId=30,
                 ownership='other-agent', ownerAgentId='peer'),
        ])
        pages, groups = copy.deepcopy((self.pages, self.groups))
        bridge, output = self.connect()
        await bridge.handle(self.cleanup_request('resume'))
        self.assertEqual(output[-1]['result']['structuredContent']['decision'], 'block')
        await bridge.handle(self.cleanup_request('begin'))
        state = output[-1]['result']['structuredContent']
        selection = dict(self.selection, revision=state['stateRevision'])
        await bridge.handle(self.cleanup_request(retirement=selection))
        self.assertIn('Recorded group still exists', output[-1]['result']['structuredContent']['reason'])
        await bridge.handle(self.cleanup_request('abandon', abandonment=selection))
        result = output[-1]['result']['structuredContent']
        self.assertEqual(result.get('abandonedGroupId'), 'old-group', result)
        self.assertTrue(result['recordedIdentitiesAbsent']['liveGroupPreserved'])
        self.assertEqual((self.pages, self.groups), (pages, groups))
        self.assertEqual(json.loads(self.path.read_bytes())['pages'], [self.saved['pages'][1]])
        reconnected, replies = self.connect()
        await reconnected.handle(self.tabs_request('list'))
        receipt = replies[-1]['result']['_meta']['com.workspace.neo/inventory_receipt']
        await reconnected.handle(self.tabs_request('new', url='https://example.com/new', inventory_receipt=receipt))
        self.assertFalse(replies[-1]['result'].get('isError'))
        self.assertEqual([p['targetId'] for p in self.pages[len(pages):]], ['fresh-target'])
        self.assertEqual((self.pages[:len(pages)], self.groups), (pages, groups))
        saved_targets = {p['targetId'] for p in json.loads(self.path.read_bytes())['pages']}
        self.assertTrue(saved_targets.isdisjoint({'old-target', 'new-tab', 'same-url-peer'}))
        self.assertEqual(self.neighbor.read_text(encoding='utf-8'), 'unrelated untouched')

    async def test_abandon_rejects_original_ids_unverified_inventory_or_stale_record(self):
        for case in ('mine', 'unknown-owner', 'missing-alias', 'owner-drift', 'target', 'tab',
                     'stale', 'incomplete', 'drift', 'unconfirmed'):
            with self.subTest(case=case):
                self.setup_task()
                old = self.saved['pages'][0]
                if case in ('mine', 'unknown-owner', 'missing-alias', 'owner-drift', 'target', 'tab'):
                    current = dict(old, targetId='different-target', tabId=41, pageId=41,
                                   windowId=30, ownership='user', ownerAgentId=None)
                    if case in ('target', 'tab'):
                        key = dict(target='targetId', tab='tabId')[case]
                        current[key] = old[key]
                        current['groupId'] = 'different-group'
                    if case == 'mine':
                        current['ownership'] = 'mine'
                    if case == 'unknown-owner':
                        current['ownership'] = 'other-agent'
                    self.pages.append(current)
                    self.groups.append(dict(id=current['groupId']))
                    if case == 'missing-alias':
                        self.inventory_transform = lambda n, d: d.update(pages=d['pages'][:-1])
                    if case == 'owner-drift':
                        def change_owner(count, data):
                            if count == 2:
                                data['pages'] = [*data['pages'][:-1], dict(current, ownership='other-agent', ownerAgentId='peer')]
                        self.inventory_transform = change_owner
                if case == 'incomplete':
                    self.disagree = True
                if case == 'drift':
                    def change_between_reads(count, data):
                        if count == 2:
                            data['targets'].append(dict(targetId='new-service-worker',
                                                        type='service_worker', url='https://example.com/sw'))
                    self.inventory_transform = change_between_reads
                bridge, output = self.connect()
                selection = dict(self.selection, revision=72 if case == 'stale' else 73,
                                 confirmed=case != 'unconfirmed')
                before = self.path.read_bytes()
                await bridge.handle(self.cleanup_request('abandon', abandonment=selection))
                self.assertIn('block', json.dumps(output[-1]))
                self.assertEqual(self.path.read_bytes(), before)
                self.assertFalse(any(name == 'tabs' for name, _ in self.calls))


class RecoveryInventoryTests(unittest.IsolatedAsyncioTestCase):
    def setup_bridge(self, pages=None, groups=None, failure=None):
        temporary = tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT'])
        self.addCleanup(temporary.cleanup)
        self.calls = []
        self.pages = [copy.deepcopy(MEMBER)] if pages is None else pages
        self.groups = [dict(id='current-group', title='private title')] if groups is None else groups
        self.output = []
        def handler(request):
            rpc = json.loads(request.content)
            self.calls.append(rpc)
            if failure:
                raise httpx.ConnectError('endpoint offline', request=request)
            result = {'_meta': {SESSION_META_KEY: 'fresh-session'},
                      'structuredContent': {'ok': True, 'value': {'pages': self.pages, 'groups': self.groups, 'targets': [p['targetId'] for p in self.pages]}}}
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': rpc['id'], 'result': result})
        bridge = Bridge('http://127.0.0.1:9010/mcp', self.output.append,
                        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                        state_root=temporary.name, task_id=TASK)
        self.addAsyncCleanup(bridge.close)
        bridge.initialize = INIT
        bridge.starter = AsyncMock(side_effect=AssertionError('inventory must not start Neo'))
        bridge.ensure_ready = AsyncMock(side_effect=AssertionError('inventory must not run readiness startup'))
        bridge.task_state.save('old-session', [dict(targetId='old-target', groupId='old-group',
            url='https://example.com/offer', ownership='mine')], [dict(id='old-group', title='task')],
            retained=[(('old-session', 'old-target', 'https://example.com/offer'), 'Preserve pending draft')])
        bridge.task_state.record.update(used_tabs=[dict(targetId='old-target', purpose='follow-up')],
                                      execution_id='prior', execution_incomplete=True, browser_closed=False)
        bridge.task_state._write_record()
        bridge.tool_session = 'old-session'
        self.path = Path(temporary.name) / (TASK + '.json')
        self.before = self.path.read_bytes()
        return bridge

    async def call(self, bridge, **args):
        await bridge.handle({'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call',
            'params': {'name': 'workspace_cleanup', 'arguments': dict(action='inventory', task_id=TASK, **args)}})
        return self.output[-1]['result']['structuredContent']

    async def test_conflict_metadata_is_scoped_deduplicated_and_never_claims_or_saves(self):
        other = dict(MEMBER, pageId=11, ownership='other-agent', ownerAgentId='active-other')
        unrelated = dict(MEMBER, pageId=12, targetId='unrelated', groupId='unrelated', url='https://example.com/other')
        bridge = self.setup_bridge(pages=[copy.deepcopy(MEMBER), other, unrelated])
        bridge.prepare_task = AsyncMock(side_effect=AssertionError('inventory must skip reconciliation'))
        value = await self.call(bridge, group_id='current-group')
        self.assertTrue(value['inventoryOnly'])
        self.assertEqual(value['recoveryPages'], [dict(targetId='current-target', url=MEMBER['url'])])
        self.assertEqual([p['pageId'] for p in value['pages']], [10, 11])
        self.assertEqual(value['pages'][1]['ownership'], 'other-agent')
        self.assertNotIn('private', json.dumps(value))
        self.assertNotIn('title', json.dumps(value))
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertFalse(bridge.task_prepared)
        bridge.prepare_task.assert_not_awaited()
        bridge.ensure_ready.assert_not_awaited()
        bridge.starter.assert_not_awaited()
        self.assertEqual(self.output[-1]['result']['_meta'][SESSION_META_KEY], 'fresh-session')
        self.assertEqual([(c['params']['name'], c['params']['arguments']['code']) for c in self.calls],
                         [('run', 'const pages=await browser.pages.list(); const targets=(await browser.cdp("Target.getTargets",{})).targetInfos.map(t=>t.targetId); const groups=(await browser.cdp("Browser.getTabGroups",{})).groups; return {pages,groups,targets};')])
        self.assertEqual(bridge.task_state.record['pages'][0]['targetId'], 'old-target')

    async def test_invalid_scope_or_extra_arguments_never_dispatch(self):
        bridge = self.setup_bridge()
        for args in ({}, {'group_id': ''}, {'group_id': '  '}, {'group_id': 3},
                     {'group_id': 'current-group', 'pageIds': [10]},
                     {'group_id': 'current-group', 'code': 'arbitrary JS'},
                     {'group_id': 'current-group', 'session': 'untrusted'},
                     {'group_id': 'current-group', 'recovery': {}}):
            with self.subTest(args=args):
                result = await self.call(bridge, **args)
                self.assertEqual(result['decision'], 'block')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertIn('inventory', TOOL['inputSchema']['properties']['action']['enum'])
        self.assertIn('group_id', TOOL['inputSchema']['properties'])

    async def test_absent_incomplete_conflicting_or_sensitive_metadata_fails_without_record_changes(self):
        for pages, groups in (([], []), ([dict(MEMBER, targetId=None)], [dict(id='current-group')]),
                ([dict(MEMBER, url=None)], [dict(id='current-group')]),
                ([dict(MEMBER, url='https://example.com/?token=secret')], [dict(id='current-group')]),
                ([copy.deepcopy(MEMBER)], [dict(id='current-group'), dict(id='current-group')]),
                ([copy.deepcopy(MEMBER), dict(MEMBER, url='https://example.com/changed')], [dict(id='current-group')])):
            with self.subTest(pages=pages, groups=groups):
                bridge = self.setup_bridge(pages=pages, groups=groups)
                value = await self.call(bridge, group_id='current-group')
                self.assertEqual(value['decision'], 'block')
                self.assertNotIn('secret', json.dumps(value))
                self.assertEqual(self.path.read_bytes(), self.before)
                bridge.starter.assert_not_awaited()

    async def test_unreachable_browser_is_not_started_or_reported_as_empty_inventory(self):
        bridge = self.setup_bridge(failure=True)
        value = await self.call(bridge, group_id='current-group')
        self.assertEqual(value['decision'], 'block')
        self.assertNotIn('pages', value)
        self.assertEqual(self.path.read_bytes(), self.before)
        bridge.starter.assert_not_awaited()
        bridge.ensure_ready.assert_not_awaited()

    async def test_metadata_does_not_authorize_changed_membership_or_another_owner_on_resume(self):
        for change in ('other-owner', 'extra-member', 'changed-url'):
            with self.subTest(change=change):
                bridge = self.setup_bridge()
                value = await self.call(bridge, group_id='current-group')
                if change == 'other-owner':
                    self.pages.append(dict(MEMBER, ownership='other-agent', ownerAgentId='active-other'))
                elif change == 'extra-member':
                    self.pages.append(dict(MEMBER, targetId='new-member', pageId=12))
                else:
                    self.pages[0]['url'] = 'https://example.com/changed'
                bridge.ensure_ready = AsyncMock()
                before = json.loads(self.before)
                await bridge.handle({'jsonrpc': '2.0', 'id': 10, 'method': 'tools/call',
                    'params': {'name': 'workspace_cleanup', 'arguments': dict(action='resume', task_id=TASK,
                        recovery=dict(prior_group_id='old-group', group_id='current-group',
                            pages=value['recoveryPages'], reason='User selected the exact synthetic recovery group'))}})
                result = self.output[-1]['result']['structuredContent']
                self.assertEqual(result['decision'], 'block')
                after = json.loads(self.path.read_bytes())
                for key in ('pages', 'groups', 'retained', 'used_tabs'):
                    self.assertEqual(after[key], before[key])
                self.assertTrue(all(c['params']['name'] == 'run' for c in self.calls))
                bridge.starter.assert_not_awaited()
