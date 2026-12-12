"""Navigation can commit immediately before the old server stops."""
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from neo_mcp_bridge import Bridge, UpstreamError, NavigationRejected

TASK = '00000000-0000-4000-8000-000000000001'
KEY = '11111111-1111-4111-8111-111111111111'
NEW = '22222222-2222-4222-8222-222222222222'


class NavigationResumeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT'])
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = root/'browserclaw.sqlite'
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE tool_dispatches(session_id, target_id, tab_id, url, created_at, duration_ms, tool_name, result_meta);
            INSERT INTO tool_dispatches VALUES('original','b',42,'https://example.org/guide',10000,800,
                'evaluate','{"isError":false,"cancelled":false}');
            CREATE TABLE agent_session_ends(session_id, created_at, kind, reason);
            INSERT INTO agent_session_ends VALUES('original',12100,'closed','server exited');
        """)
        self.conn = conn
        b = self.b = Bridge('http://127.0.0.1:9010/mcp', lambda _: None, state_root=root,
                             task_id=TASK, restore_evidence_root=root)
        self.addAsyncCleanup(b.close)
        b.server_database = self.db
        b.tool_session = 'successor'
        b.endpoint_browser = (123, 456.0)
        b.catalog['catalog']['tools'] = [dict(name='tabs',inputSchema=dict(properties=dict(
            action=dict(enum=['list','new','close','reclaim_expired','reclaim_restored']))))]
        self.old = [dict(targetId=t, pageId=i, tabId=i, groupId='g', windowId=7,
                         url='https://example.org/'+path, ownership='mine',
                         restoreProof=dict(browser=[123,456.0],
                            historyKey=hashlib.sha256(k.encode()).hexdigest()))
                    for i,t,path,k in [(41,'a','other',NEW),(42,'b','guide',KEY)]]
        self.groups = [dict(groupId='g',windowId=7,tabIds=[41,42],title='test')]
        b.task_state.save('original', self.old, self.groups)
        self.live = [dict(p,ownership='user',ownerAgentId=None) for p in self.old]
        self.live[1]['url'] = 'https://example.org/invitation'
        self.calls = []
        self.claim = True
        self.proof = dict(previous=KEY, current=NEW, started=10500)
        async def listing(**kwargs):
            return copy.deepcopy(dict(pages=self.live,groups=self.groups,targets=[p['targetId'] for p in self.live]))
        async def rpc(name,args,**kwargs):
            if name=='run':
                self.assertIn('navigation',args['code'])
                return {'structuredContent':{'ok':True,'value':self.proof}}
            self.assertEqual(name,'tabs')
            self.calls.append(args)
            if self.claim:
                for page in self.live:
                    page['ownership']='mine'
            else:
                raise NavigationRejected('terminal rejection')
            return {'content':[{'type':'text','text':'Verified restored navigation entries and closed task ownership'}]}
        b.inventory = listing
        b.internal_tool = rpc
        self.keys = {'a':NEW,'b':NEW}
        async def read_keys(pages,**kwargs):
            return {p['targetId']:self.keys[p['targetId']] for p in pages}
        b.read_restoration_keys = AsyncMock(side_effect=read_keys)
        b.task_state.checkpoint_session(b.tool_session)

    async def resume(self, *, selected=True):
        recovery = None
        if selected:
            recovery = dict(prior_group_id='g',group_id='g',reason='Explicitly selected the two verified test tabs',
                pages=[dict(targetId=p['targetId'],url=p['url']) for p in self.live if p.get('groupId')=='g'])
        async with self.b.browser_operation(exclusive=True) as guard:
            return await self.b.prepare_task(allow_expired=True,auto_guard=guard,recovery=recovery)

    async def test_read_then_manual_link_never_grants_ownership(self):
        self.proof['started'] = 11000  # 200 ms after the read completed
        for name in ['evaluate','input.click']:
            self.conn.execute('UPDATE tool_dispatches SET tool_name=?',(name,))
            self.conn.commit()
            with self.assertRaises((ValueError,UpstreamError)):
                await self.resume(selected=False)
        self.assertEqual(self.calls,[])
        self.assertNotIn('navigation_attempt',self.b.task_state.read_record())

    async def test_unknown_rpc_followed_by_mine_is_rechecked_without_repeating(self):
        original = self.b.internal_tool
        async def lost(name,args,**kwargs):
            result = await original(name,args,**kwargs)
            if name=='tabs':
                raise UpstreamError('lost response')
            return result
        self.b.internal_tool = lost
        with self.assertRaisesRegex(UpstreamError,'lost response'):
            await self.resume()
        self.assertIn('navigation_attempt',self.b.task_state.read_record())
        self.assertTrue(all(p['ownership']=='mine' for p in self.live))
        self.assertEqual((await self.resume(selected=False))['navigationRecoveredGroupId'],'g')
        self.assertEqual(len(self.calls),1)

    async def test_same_physical_group_proves_one_navigation_and_reclaims_once(self):
        value = await self.resume()
        self.assertEqual(value['navigationRecoveredGroupId'],'g')
        self.assertEqual(self.calls,[dict(action='reclaim_expired',groupId='g',
            priorSession='original',restoreEntries={'a':NEW,'b':NEW},expected=[dict(targetId=p['targetId'],url=p['url']) for p in self.live])])
        self.assertEqual(self.b.task_state.read_record()['pages'][1]['url'],self.live[1]['url'])
        await self.resume(selected=False)
        self.assertEqual(len(self.calls),1)

    async def test_no_implicit_reclaim_or_takeover(self):
        with self.assertRaises((ValueError,UpstreamError)):
            await self.b.prepare_task()
        for changes in [dict(ownership='other-agent'),dict(ownerAgentId='foreign'),
                        dict(windowId=77),dict(tabId=123),dict(groupId='moved'),
                        dict(url='https://other.org/changed'),dict(url='https://example.org/?token=x')]:
            with self.subTest(changes=changes):
                original = self.live[1]
                self.live[1] = dict(original,**changes)
                with self.assertRaises((ValueError,UpstreamError)):
                    await self.resume()
                self.live[1] = original
        self.assertEqual(self.calls,[])

    async def test_stale_or_missing_evidence_and_newer_alias_cannot_claim(self):
        for changes in [dict(previous=NEW),dict(started=14000),dict(started=999),dict(current=None)]:
            with self.subTest(changes=changes):
                proof = self.proof
                self.proof = dict(proof,**changes)
                with self.assertRaises((ValueError,UpstreamError)):
                    await self.resume()
                self.proof = proof
        self.live.append(dict(self.live[1],pageId=45,ownership='other-agent',ownerAgentId='writer'))
        with self.assertRaises((ValueError,UpstreamError)):
            await self.resume()
        self.live.pop()
        self.conn.execute('DELETE FROM tool_dispatches')
        self.conn.commit()
        with self.assertRaises((ValueError,UpstreamError)):
            await self.resume()
        self.assertEqual(self.calls,[])

    async def test_no_save_without_confirmed_native_ownership(self):
        self.claim = False
        with self.assertRaises((ValueError,UpstreamError)):
            await self.resume()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.b.task_state.read_record()['pages_session'],'original')

        with self.assertRaisesRegex(UpstreamError,'plain resume'):
            await self.resume()
        with self.assertRaisesRegex(UpstreamError,'Verified exact group is unclaimed'):
            await self.resume(selected=False)
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.b.task_state.read_record()['navigation_attempt']['phase'],'verified_unclaimed')
        self.assertEqual(self.b.task_state.read_record()['pages_session'],'original')
        self.claim = True
        self.assertEqual((await self.resume())['navigationRecoveredGroupId'],'g')
        self.assertEqual(len(self.calls),2)
        self.assertNotIn('navigation_attempt',self.b.task_state.read_record())

    async def test_unanswered_call_never_reopens_from_unclaimed_snapshots(self):
        original = self.b.internal_tool
        async def delayed(name,args,**kwargs):
            if name=='tabs':
                self.calls.append(args)
                raise TimeoutError('still pending')
            return await original(name,args,**kwargs)
        self.b.internal_tool = delayed
        with self.assertRaises(TimeoutError):
            await self.resume()
        for selected in [False,False,True]:
            with self.assertRaises(UpstreamError):
                await self.resume(selected=selected)
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.b.task_state.read_record()['navigation_attempt']['phase'],'pending')
        for p in self.live:
            p['ownership']='mine'
        self.assertEqual((await self.resume(selected=False))['navigationRecoveredGroupId'],'g')
        self.assertEqual(len(self.calls),1)

    async def test_key_switch_between_observation_and_native_commit(self):
        original = self.b.internal_tool
        async def switched(name,args,**kwargs):
            if name=='tabs':
                self.assertEqual(args['restoreEntries'],{'a':NEW,'b':NEW})
                self.assertNotEqual(args['restoreEntries']['b'],KEY)
                raise NavigationRejected('native history entry changed')
            return await original(name,args,**kwargs)
        self.b.internal_tool=switched
        with self.assertRaises(NavigationRejected):
            await self.resume()
        self.assertTrue(all(p['ownership']=='user' for p in self.live))
        self.assertEqual(self.b.task_state.read_record()['navigation_attempt']['phase'],'rejected')

    async def test_late_claim_after_unclaimed_observations_is_not_repeated(self):
        self.claim = False
        with self.assertRaises(UpstreamError):
            await self.resume()
        with self.assertRaisesRegex(UpstreamError,'Verified exact group is unclaimed'):
            await self.resume(selected=False)
        for p in self.live:
            p['ownership']='mine'
        with self.assertRaises(UpstreamError):
            await self.resume()
        self.assertEqual((await self.resume(selected=False))['navigationRecoveredGroupId'],'g')
        self.assertEqual(len(self.calls),1)

    async def test_changed_receipt_after_unclaimed_observations_is_rejected(self):
        self.claim = False
        with self.assertRaises(UpstreamError):
            await self.resume()
        with self.assertRaisesRegex(UpstreamError,'Verified exact group is unclaimed'):
            await self.resume(selected=False)
        self.proof['current']='33333333-3333-4333-8333-333333333333'
        with self.assertRaisesRegex(UpstreamError,'Navigation receipt changed'):
            await self.resume()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.b.task_state.read_record()['pages_session'],'original')

    async def test_protected_physical_sibling_and_pending_submit_cannot_be_cleared(self):
        for data in [dict(used_tabs=[dict(targetId='a')]),
                     dict(review_required=[['original','a',self.live[0]['url']]]),
                     dict(retained=[[['original','b',self.old[1]['url']],'unsaved edits']]),
                     dict(work_items={'draft':dict(state='pending',binding=dict(targetId='a'))}),
                     dict(work_items={'submit':dict(pending=True)})]:
            with self.subTest(fields=list(data)):
                state = self.b.task_state
                before = copy.deepcopy(state.record)
                state.record.update(data)
                self.assertIsNone(state.navigation_candidate(self.live,self.groups,['a','b'],(123,456.0),'g'))
                state.record = before

    async def test_stale_or_ambiguous_continuity_never_calls_native_reclaim(self):
        self.b.endpoint_browser = (123,457.0)
        with self.assertRaises((ValueError,UpstreamError)):
            await self.resume()
        self.b.endpoint_browser = (123,456.0)
        self.live.append(dict(self.live[1],groupId='duplicate',tabId=47,targetId='copy'))
        with self.assertRaises((ValueError,UpstreamError)):
            await self.resume()
        self.live.pop()
        original = self.b.inventory
        async def raced(**kwargs):
            if kwargs:
                self.live[0].update(ownership='other-agent',ownerAgentId='writer')
            return await original(**kwargs)
        self.b.inventory = raced
        with self.assertRaises((ValueError,UpstreamError)):
            await self.resume()
        self.assertEqual(self.calls,[])
        self.assertEqual(self.b.task_state.read_record()['pages_session'],'original')

    async def test_stop_reports_resume_route_without_claiming_or_consuming_grants(self):
        b = self.b
        untouched = dict(targetId='independent',tabId=45,pageId=45,windowId=7,groupId='separate',
                         ownership='mine',url='https://example.org/separate')
        self.live.append(untouched)
        key = ('successor','independent',untouched['url'])
        b.cleanup.retained[key] = 'approved next use'
        async def listing(**kwargs):
            return dict(pages=self.live,groups=self.groups,targets=['a','b','independent'])
        b.inventory = listing
        b.post = AsyncMock(return_value={'result':{'structuredContent':{'ok':True,'value':self.live}}})
        v = await b.review_task_tabs(dict(action='check',task_id=TASK,stop_hook_active=False))
        self.assertEqual(v['cleanupStatus'],'navigation_verification_required')
        self.assertIn('explicit',v['reason'])
        self.assertEqual(self.calls,[])
        self.assertNotIn(key,b.cleanup.review_required)

    async def test_second_client_refreshes_only_committed_session_without_replaying(self):
        b = self.b
        other = Bridge('http://127.0.0.1:9010/mcp', lambda _:None,state_root=b.task_state.root,task_id=TASK)
        self.addAsyncCleanup(other.close)
        other.tool_session='stale'
        other.inventory_receipt='old'
        await self.resume()
        other.bind_task(TASK, refresh_scope=True)
        self.assertEqual(other.tool_session,'successor')
        self.assertTrue(other.reset_requires_inventory)
        self.assertIsNone(other.inventory_receipt)
        self.assertEqual(other.cleanup_reconnected_session,'successor')
        self.assertEqual(len(self.calls),1)

    async def test_concurrent_revision_change_aborts_before_native_reclaim(self):
        state = self.b.task_state
        original = self.b.inventory
        async def competing(**kwargs):
            if kwargs:
                from neo_task_state import TaskState
                other = TaskState(state.root)
                other.bind(TASK)
                other.save_used([dict(targetId='b',purpose='pending work')])
            return await original(**kwargs)
        self.b.inventory = competing
        with self.assertRaisesRegex(UpstreamError, 'changed before recovery'):
            await self.resume()
        self.assertFalse(self.calls)
        self.assertEqual(state.read_record()['used_tabs'][0]['targetId'],'b')

    async def test_changed_document_after_native_response_keeps_original_receipt(self):
        self.keys['b']=KEY
        with self.assertRaisesRegex(UpstreamError, 'navigation or URL uniqueness changed'):
            await self.resume()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.b.task_state.read_record()['pages_session'],'original')

        b = self.b
        self.assertTrue(all(p['ownership']=='mine' for p in self.live))
        pending = b.task_state.read_record()['navigation_attempt']
        self.assertEqual(pending['phase'],'confirmed')
        b.post = AsyncMock(return_value={'result':{'structuredContent':{'ok':True,'value':self.live}}})
        v = await b.review_task_tabs(dict(action='check',task_id=TASK,stop_hook_active=False))
        self.assertEqual(v['cleanupStatus'],'navigation_recheck_required')
        self.assertEqual(b.task_state.read_record()['pages_session'],'original')
        with self.assertRaises((UpstreamError,ValueError)):
            await b.prepare_task()
        with self.assertRaises(UpstreamError):
            await self.resume(selected=False)
        self.keys['b']=NEW
        self.proof['current'] = KEY
        with self.assertRaises(UpstreamError):
            await self.resume(selected=False)
        self.proof['current'] = NEW
        self.live[0]['ownership'] = 'user'
        with self.assertRaises(UpstreamError):
            await self.resume(selected=False)
        self.live[0]['ownership'] = 'mine'
        await self.resume(selected=False)
        self.assertNotIn('navigation_attempt',b.task_state.read_record())
        self.assertEqual(b.task_state.read_record()['pages_session'],'successor')
        self.assertEqual(len(self.calls),1)

    async def test_initial_stop_preview_never_acts_as_session_proof(self):
        state = self.b.task_state
        state.record.update(session='original',prior_bindings=[])
        inputs = (self.live,self.groups,['a','b'],(123,456.0),'g')
        self.assertTrue(state.navigation_candidate(*inputs,preview_session='successor'))
        self.assertFalse(state.navigation_candidate(*inputs))
        self.assertFalse(state.record['prior_bindings'])
        self.assertFalse(self.calls)
