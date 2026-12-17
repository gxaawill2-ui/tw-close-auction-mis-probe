"""Offline only. Exercise the real scheduler with a synthetic clock."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import bounded_reference as b
import close_research as close
import probe
import run_control as control
import test_bounded_reference as sim
import test_schedule_health as fixtures

class AdaptiveTests(unittest.TestCase):
    def exercise(self,delay,errors=None,adaptive=True):
        clock=sim.FakeClock(probe.target(sim.DAY,'13:29:00'))
        context=sim.FakeContext(clock,{s['code']:delay for s in sim.SYMBOLS},errors)
        plan={'order':list(reversed(range(44))),'ab_median_seconds':5.89,
              'unresolved_per_batch':[50]*44}
        with tempfile.TemporaryDirectory() as directory:
            result=b.capture('pre_reference_C',clock.now(),sim.SYMBOLS,Path(directory),
                probe.target(sim.DAY,'13:29:30'),ctx=context,clock=clock.now,
                monotonic=lambda:clock.t,sleep=clock.sleep,dispatch=plan if adaptive else None)
        self.assertLessEqual(clock.t,24.1)
        self.assertLessEqual(context.peak,8)
        self.assertEqual([r['batch_no'] for r in result['records']],list(range(1,45)))
        self.assertEqual([s for r in result['records'] for s in r['symbols']],sim.SYMBOLS)
        return result['metrics']

    def test_all_hung_no_starvation(self):
        m=self.exercise(120)
        self.assertEqual(m['not_requested_batches'],0)
        self.assertEqual(m['timeouts'],44)

    def test_normal_order_and_coverage(self):
        m=self.exercise(.5)
        self.assertEqual(m['success_count'],2200)
        self.assertEqual(m['dispatch_batch_numbers'][0],44)

    def test_priority_wave_can_complete_under_slow_service(self):
        m=self.exercise(5.4)
        self.assertGreater(m['success_count'],self.exercise(5.4,adaptive=False)['success_count'])
        self.assertEqual(m['not_requested_batches'],0)

    def test_block_after_reorder(self):
        for code in (403,429):
            m=self.exercise(.5,{'3150':code})
            self.assertTrue(m['rate_limit_circuit_open'])
            self.assertEqual(m['not_requested_batches'],36)

    def test_budget_bounds(self):
        self.assertEqual(b.first_wave_budget(4.8,2),4.8)
        self.assertEqual(b.first_wave_budget(3,9),3)
        self.assertAlmostEqual(b.first_wave_budget(4.8,20),6.4)
        self.assertEqual(b.first_wave_budget(7,20),8)

    def test_hints_never_add_requests_or_become_prices(self):
        a=sim.SYMBOLS[:49]
        items=[dict(s,c=s['code'],d='20261116',trade={'z':'10','t':'13:24:59'},ip='4') for s in sim.SYMBOLS[49:52]]
        items[1].update(pz='12',ps='20')
        shot={'records':[{'http_status':200,'response':{'msgArray':items}}]}
        def extra(selected):return close.spare_checks(sim.DAY,shot,sim.SYMBOLS,selected,50)
        self.assertEqual(extra(a),[sim.SYMBOLS[50]])
        self.assertFalse(extra([]))
        self.assertFalse(extra(sim.SYMBOLS[:50]))
        items[1]['d']='20261115'
        self.assertEqual(extra(a),[sim.SYMBOLS[49]])
        shot['records'][0]['http_status']=429
        self.assertFalse(extra(a))

    def test_health_uses_saved_file_and_checks_owner(self):
        date=fixtures.DATE
        record={'trade_date':date,'run_id':'123','status':'partial','capture_outcome':'CAPTURE_PARTIAL'}
        with patch.object(probe,'now_tpe',return_value=fixtures.clock()), patch.object(control,'read_state',
            side_effect=[(record,None),(record,None),(fixtures.zero_payload(),None),(fixtures.CALENDAR,None)]), \
            patch.object(control,'api',return_value=fixtures.listed(fixtures.run())),patch.object(control,'merge_state') as save:
            control.completion_health(date,'456')
            save.assert_not_called()
            control.completion_health(date,'123')
            save.assert_called_once()
            self.assertEqual(save.call_args.args[0],'state/health/'+date+'.json')
            self.assertEqual(save.call_args.args[1]['publication_status'],'PUBLISHED')

    def test_stale_health_cannot_replace_completion(self):
        with patch.object(control,'read_state',return_value=({'checked_at':fixtures.clock().isoformat()},'sha')),patch.object(control,'api') as api:
            control.merge_state('state/health/'+fixtures.DATE+'.json',{'checked_at':fixtures.clock('09:00:00').isoformat()})
            api.assert_not_called()

class RetryDrainTest(unittest.TestCase):
    def test_budget_clamped_and_only_after_stalled_wave(self):
        from bounded_pre_retry import drain_budget
        cutoff=probe.target(sim.DAY,'13:29:30')
        def budget(n, end):
            shot={'metrics':{'phase':'pre_reference_B'},
                  'records':[{'error':'REQUEST_HARD_TIMEOUT'}]*n}
            return drain_budget([shot],probe.target(sim.DAY,end),cutoff)
        self.assertEqual(budget(7,'13:29:15'),0)
        self.assertEqual(budget(36,'13:29:18'),8)
        self.assertEqual(budget(36,'13:29:28'),2)
        self.assertEqual(budget(36,'13:29:30'),0)

    def test_drain_does_not_start_queued_groups_or_retry(self):
        start=probe.target(sim.DAY,'13:29:17')
        stop=probe.target(sim.DAY,'13:29:18')
        end=probe.target(sim.DAY,'13:29:26')
        clock=[start]
        def response(*args):
            clock[0]=probe.target(sim.DAY,'13:29:19')
            return 200,b'{"rtcode":"0000","msgArray":[]}'
        with patch.object(probe,'CONCURRENCY',1), patch.object(probe,'now_tpe',side_effect=lambda:clock[0]), patch.object(probe,'get_bytes',side_effect=response) as http:
            rows=list(probe.rolling_fetch([sim.SYMBOLS[:1]]*3,stop,True,end))
            self.assertEqual(len(rows),1)
            self.assertIsNone(rows[0][2].error)
            self.assertEqual(probe.fetch_mis(sim.SYMBOLS[:1],0,20,end,dispatch_until=stop).error,'CAPTURE_DEADLINE_NO_REQUEST')
            self.assertEqual(http.call_count,1)

    def test_late_drain_still_rejected(self):
        stop=probe.target(sim.DAY,'13:29:18')
        end=probe.target(sim.DAY,'13:29:26')
        with patch.object(probe,'now_tpe',side_effect=[probe.target(sim.DAY,'13:29:17'),probe.target(sim.DAY,'13:29:27')]), patch.object(probe,'get_bytes',return_value=(200,b'{"rtcode":"0000"}')):
            result=probe.fetch_mis(sim.SYMBOLS[:1],0,20,end,dispatch_until=stop)
        self.assertEqual(result.error,'RESPONSE_AFTER_CAPTURE_DEADLINE')
