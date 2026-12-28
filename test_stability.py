"""Offline transport, clock, and monitoring regressions. Never issue MIS HTTP."""
import json
import multiprocessing
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import bounded_phase
import convergence
import probe
import schedule_health
import tradable
from test_close_research import ref, DAY, SYMBOL


def simulated_worker(tasks, directory, cutoff, sample):
    def fetch(group, *args):
        if group[0]['code']=='hang':
            time.sleep(120)
        body = {'rtcode':'0000','msgArray':[{'ex':s['ex'],'c':s['code'],'n':'fixture'} for s in group]}
        now = probe.iso()
        return probe.FetchResult(now,now,0,200,0,None,json.dumps(body),body)
    with patch.object(probe,'fetch_mis',side_effect=fetch), patch('urllib.request.urlopen',side_effect=AssertionError):
        bounded_phase._worker(tasks,directory,cutoff,sample)


class Stability(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out=Path(tmp.name)

    def test_warm_standby_waits_for_release_and_cleans_unused(self):
        before=multiprocessing.active_children()
        try:
            bounded_phase.prepare(self.out,['preclose','close_reference_C'],simulated_worker)
            time.sleep(.85)
            self.assertFalse(list(self.out.iterdir()))
            now=probe.now_tpe()
            rows=bounded_phase.collect('preclose',[(now,[SYMBOL])],self.out,now+timedelta(seconds=3))
            self.assertEqual(rows[0]['returned_count'],1)
        finally:
            bounded_phase.cleanup(self.out)
        self.assertEqual(before,multiprocessing.active_children())

    def test_conflict_cannot_be_resolved_by_row_order(self):
        from official_quotes import parse_quotes
        a=['1234','20','900']
        for b in [['1234','21','900'],['1234','20','800']]:
            for values in [[a,b,a],[b,a,b],[a,a]]:
                quotes,status=parse_quotes('tse',DAY,{'date':DAY.replace('-',''),'stat':'OK',
                    'tables':[{'fields':['證券代號','收盤價','成交股數'],'data':values}]})
                self.assertEqual('1234' in quotes,values==[a,a])

    def test_batch_ledger_rejects_loss_duplicate_and_wrong_group(self):
        from capture_completion import intact_batches
        universe=[dict(SYMBOL,code=str(3000+i)) for i in range(1986)]
        rows=[dict(batch_no=i//50+1,symbols=universe[i:i+50],expected_count=len(universe[i:i+50])) for i in range(0,1986,50)]
        def valid(items):
            return intact_batches('pre_reference_B',items,dict(batch_size=50,batch_count=40),universe,DAY)
        self.assertTrue(valid(rows[::-1]))
        self.assertFalse(valid(rows[:-1]))
        self.assertFalse(valid(rows+[rows[0]]))
        self.assertFalse(valid([dict(rows[0],symbols=rows[1]['symbols'])]+rows[1:]))
        self.assertFalse(valid([dict(rows[0],batch_no=2)]+rows[1:]))

    def test_real_spawn_2200_atomic_receipts(self):
        symbols=[dict(SYMBOL,code=str(3000+i)) for i in range(2200)]
        now=probe.now_tpe()
        tasks=[(now,symbols[i:i+50]) for i in range(0,2200,50)]
        rows=bounded_phase.collect('close_reference_A',tasks,self.out,now+timedelta(seconds=8),worker=simulated_worker)
        self.assertEqual([r['returned_count'] for r in rows],[50]*44)
        self.assertEqual(len(list(self.out.rglob('result.json'))),44)

    def test_hung_first_batch_cannot_hold_following_phase(self):
        before=multiprocessing.active_children()
        now=probe.now_tpe()
        tasks=[(now,[dict(SYMBOL,code='hang')]),(now,[SYMBOL])]
        rows=bounded_phase.collect('close_reference_B',tasks,self.out,now+timedelta(seconds=1.6),worker=simulated_worker)
        self.assertLess((probe.now_tpe()-now).total_seconds(),2.5)
        self.assertEqual(rows[0]['error'],'REQUEST_HARD_TIMEOUT')
        self.assertIsNone(rows[0]['response'])
        self.assertEqual(rows[1]['returned_count'],1)
        self.assertEqual(multiprocessing.active_children(),before)

    def test_sample_late_tick_no_backfill(self):
        now=probe.now_tpe()
        rows=bounded_phase.collect('close_window',[(now-timedelta(seconds=2),[SYMBOL]),(now,[SYMBOL])],
                                   self.out,now+timedelta(seconds=4),True,worker=simulated_worker)
        self.assertEqual(rows[0]['error'],'SCHEDULER_LATE_NO_REQUEST')
        self.assertEqual(rows[1]['returned_count'],1)

    def test_absolute_expiry_is_unrequested(self):
        now=probe.now_tpe()
        rows=bounded_phase.collect('close_reference_C',[(now,[SYMBOL])],self.out,now)
        self.assertEqual(rows[0]['error'],'CAPTURE_DEADLINE_NO_REQUEST')
        self.assertFalse(list(self.out.rglob('started.json')))

    def test_first_pass_reserves_time_for_successor(self):
        for label, start, end, expected in [
            ('preclose','13:24:50',None,'13:26:57'),
            ('pre_reference_A','13:27:00','13:28:15','13:28:13'),
            ('close_reference_A','13:32:30','13:33:20','13:33:18'),
            ('close_reference_B','13:33:20','13:34:08','13:34:08'),
            ('close_reference_C','13:34:10','13:35:00','13:35:00')]:
            with patch.object(bounded_phase,'collect',return_value=[]) as collect:
                probe.snapshot(label,probe.target(DAY,start),[SYMBOL],self.out,probe.target(DAY,end) if end else None)
                self.assertEqual(collect.call_args.args[-1],probe.target(DAY,expected))

    def test_retry_queue_stops_on_throttle(self):
        for code in (403,429):
            stamp=probe.iso()
            result=probe.FetchResult(stamp,stamp,0,code,0,'HTTP_'+str(code),None,None)
            with patch.object(probe,'fetch_mis',return_value=result) as fetch:
                rows=list(probe.rolling_fetch([[SYMBOL]]*40,probe.now_tpe()+timedelta(seconds=5),True))
                self.assertLessEqual(fetch.call_count,5)
                self.assertEqual(len(rows),fetch.call_count)

    def test_prioritize_one_fresh_observation_without_granting_price(self):
        blank=dict(SYMBOL,code='1000')
        raw=ref('pre_reference_A',trade='13:24:59')
        symbols=[blank,SYMBOL]
        self.assertEqual(convergence.unresolved(DAY,[{'records':[raw]}],symbols,'pre'),[SYMBOL,blank])
        self.assertFalse(convergence.pre_with_c(convergence.grouped([{'records':[raw]}],DAY)[('tse','2330')],DAY)['converged'])

    def test_partial_publication_and_unknown_separate(self):
        live={'universe_count':2000,'research_calculable_count':1300,
              'snapshots':{'pre_reference_C':{'success_count':30,'stock_universe_count':2000,
                            'failure_reasons':{'REQUEST_HARD_TIMEOUT':30}}}}
        quality=schedule_health.quality(live,None)
        self.assertEqual(quality['unknown'],700)
        self.assertIn('LOW_COVERAGE',quality['alerts'])
        self.assertEqual(quality['phases']['pre_reference_C']['hard_timeouts'],30)
        final=schedule_health.quality(live,{'coverage':{'tradable_universe':2000,'research_calculable':1999}})
        self.assertEqual(final['unknown'],1)
        self.assertNotIn('LOW_COVERAGE',final['alerts'])
        self.assertIsNone(schedule_health.quality({},None)['coverage_pct'])

    @patch('tradable.time.sleep')
    def test_source_retry_never_retries_denial_stale_or_late(self,sleep):
        for first,late,expected in [(503,False,2),(503,True,1),(403,False,1),(429,False,1),(200,False,1)]:
            calls=[]
            def fetch(url,timeout):
                if '/violation/stop' not in url:
                    raise RuntimeError('offline')
                calls.append(timeout)
                if len(calls)==1 and first!=200:
                    raise HTTPError(url,first,'test',{},None)
                return 200,json.dumps({'stat':'ok','tables':[{'title':'old date','data':[]}]}).encode()
            _,audit=tradable.build(DAY,[],self.out,fetch,retry_until=probe.now_tpe()-timedelta(seconds=1) if late else None)
            self.assertEqual(len(calls),expected)
            self.assertTrue(any('/violation/stop' in e['source'] for e in audit['errors']))

    def test_retry_behind_first_pass_and_keeps_original_attempt(self):
        calls=[]
        def get(url,timeout,headers):
            calls.append(url)
            if len(calls)==1:
                return 200,b'  '
            return 200,b'{"rtcode":"0000","msgArray":[]}'
        now=probe.now_tpe()
        with patch.object(probe,'CONCURRENCY',1),patch.object(probe,'get_bytes',side_effect=get):
            tasks=[(now,[dict(SYMBOL,code=str(x))]) for x in range(2000,2003)]
            bounded_phase._worker(tasks,self.out,now+timedelta(seconds=4),False)
        self.assertEqual(len(calls),4)
        for url,code in zip(calls,['2000','2001','2002','2000']):
            self.assertIn(code+'.tw',url)
        result=json.loads((self.out/'0/result.json').read_text())
        self.assertEqual(result['retry'],1)
        self.assertEqual([x['error'] for x in result['attempts']],['MIS_EMPTY_BODY',None])

    def test_fixed_429_no_unstarted_work(self):
        now=probe.now_tpe()
        with patch.object(probe,'CONCURRENCY',1),patch.object(probe,'get_bytes',return_value=(429,b'limit')) as get:
            bounded_phase._worker([(now,[SYMBOL])]*40,self.out,now+timedelta(seconds=4),False)
        self.assertEqual(get.call_count,1)
        self.assertEqual(len(list(self.out.rglob('started.json'))),1)

    def test_delayed_reap_has_bounded_grace_and_never_ignores_live_child(self):
        import bounded_reference
        from unittest.mock import Mock
        child=Mock()
        child.is_alive.side_effect=[True,True,False]
        bounded_reference._stop(child)
        child.kill.assert_called_once()
        self.assertEqual(child.join.call_args_list[1].args,(.25,))
        stuck=Mock()
        stuck.is_alive.return_value=True
        with self.assertRaisesRegex(RuntimeError,'DID_NOT_STOP'):
            bounded_reference._stop(stuck)

    def test_close_a_first_wave_reserves_queue_time_only(self):
        budget = bounded_phase._socket_timeout
        for label in sorted(bounded_phase.FIXED):
            for index in range(44):
                self.assertEqual(budget(label,index,44,5,False,False),
                    12 if label=='close_reference_A' and index<5 else 20)
                self.assertEqual(budget(label,index,44,5,False,True),20)
        self.assertEqual(budget('close_reference_A',0,5,5,False,False),20)
        self.assertEqual(budget('close_window',0,40,5,True,False),18)

    def test_close_a_budget_reaches_transport_once_per_batch(self):
        folder=self.out/'phase-close_reference_A-test'
        folder.mkdir()
        now=probe.now_tpe()
        calls={}
        def fetch(group, retry, timeout, cutoff):
            calls.setdefault(group[0]['code'],[]).append((retry,timeout))
            return probe.FetchResult(probe.iso(),probe.iso(),0,200,0,None,'{}',{})
        tasks=[(now,[dict(SYMBOL,code=str(i))]) for i in range(40)]
        with patch.object(probe,'fetch_mis',side_effect=fetch):
            bounded_phase._worker(tasks,folder,now+timedelta(seconds=48),False)
        self.assertEqual(calls,{str(i):[(0,12 if i<5 else 20)] for i in range(40)})

    def test_reference_preparation_bounded_and_interleaved(self):
        import bounded_reference as ref
        with patch.object(bounded_phase,'prepare') as prepare:
            ref.prepare(self.out,batches=200)
            labels=list(prepare.call_args.args[1])
            self.assertEqual(len(set(labels)),88)
            self.assertEqual(labels[:2],[('pre_reference_B',0),('pre_reference_C',0)])
            ref.prepare(self.out,batches=40,stop_at=time.monotonic()-1)
            self.assertEqual(list(prepare.call_args.args[1]),[])

    def test_warm_second_wave_once_with_permuted_c(self):
        import bounded_reference as ref
        from test_bounded_reference import synthetic_complete, SYMBOLS
        start=probe.now_tpe()
        plan={'order':list(reversed(range(10))), 'unresolved_per_batch':[50]*10,
              'ab_median_seconds':0}
        try:
            ref.prepare(self.out,synthetic_complete,batches=10)
            self.assertFalse(list(self.out.iterdir()))
            shot=ref.capture('pre_reference_C',start,SYMBOLS[:500],self.out,
                             start+timedelta(seconds=30),dispatch=plan,child_target=synthetic_complete)
            self.assertEqual(shot['metrics']['standby_batch_numbers'],list(range(10,0,-1)))
            self.assertEqual(shot['metrics']['success_count'],500)
            self.assertEqual(sorted(r['batch_no'] for r in shot['records']),list(range(1,11)))
        finally:
            bounded_phase.cleanup(self.out)
        self.assertFalse(any(key[0]==self.out for key in bounded_phase._warm))
