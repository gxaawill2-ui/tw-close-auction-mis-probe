"""No credentials/network. Synthetic races plus saved Dec1 evidence are separate."""
import base64
import copy
import hashlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest.mock import patch

import claim_safety as safety
import probe
import run_control as control
import schedule_health

DATE='2026-12-01'
def clock(time='13:00:00',date=DATE):return probe.target(date,time)
def owner_run(conclusion='cancelled'):
    return {'id':123,'path':safety.WORKFLOW,'head_branch':'main','event':'schedule',
            'created_at':DATE+'T00:46:11+08:00','updated_at':DATE+'T02:51:32+08:00',
            'status':'completed','conclusion':conclusion,'run_attempt':1,'head_sha':'source',
            'run_started_at':DATE+'T00:46:11+08:00',
            'display_title':'MIS live / schedule / 1'}
def old_claim():
    return {'trade_date':DATE,'status':'running','phase':'waiting_preclose','run_id':'123',
            'capture_claimed':True,'capture_owner_run_id':'123','preclose_captured':False,
            'claimed_at':DATE+'T00:47:06+08:00','snapshots':{},'universe_count':1987}
def archive(files=None):
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w') as z:
        for name,body in (files or {'results/universe.json':'[]'}).items():z.writestr(name,body)
    return out.getvalue()
def artifact(raw):
    return {'id':9,'name':'mis-probe-123','expired':False,'size_in_bytes':len(raw),
            'workflow_run':{'id':123,'head_sha':'source'},'created_at':DATE+'T02:51:28+08:00',
            'digest':'sha256:'+hashlib.sha256(raw).hexdigest()}


class AdmissionTests(unittest.TestCase):
    def check(self,time,event='workflow_dispatch',cron='',run=None,start=None):
        return safety.admission(clock(time),start or clock(time).isoformat(),event,cron,run)

    def test_previous_day_native_delayed_into_midnight_is_rejected(self):
        result=self.check('00:47:05','schedule','7 5 * * 1-5',owner_run())
        self.assertFalse(result['allowed'])
        self.assertEqual(result['reason'],'BEFORE_LEGAL_ARMING_WINDOW')

    def test_normal_1147_arming_and_all_external_backups_survive(self):
        for time in ['11:47:00','13:00:00','13:10:00','13:18:00','13:24:45']:
            self.assertTrue(self.check(time)['allowed'])
        run=owner_run();run['created_at']=DATE+'T11:47:00+08:00'
        self.assertTrue(self.check('11:47:10','schedule','47 3 * * 1-5',run)['allowed'])

    def test_original_cron_date_is_checked_not_assumed_today(self):
        run=owner_run();run['created_at']=DATE+'T12:00:00+08:00'
        result=self.check('12:01:00','schedule','7 5 * * 1-5',run)
        self.assertEqual(result['reason'],'PREVIOUS_DAY_SCHEDULE_DELAY')
        self.assertTrue(result['inferred_scheduled_at'].startswith('2026-11-30'))
        self.assertIn('INFERRED',result['scheduled_time_provenance'])

    def test_cross_date_queued_job_cannot_claim_at_next_midday(self):
        run=owner_run();run['created_at']='2026-11-30T13:07:00+08:00'
        self.assertFalse(self.check('13:10:00','schedule','7 5 * * 1-5',run)['allowed'])

    def test_original_1312_1317_1322_and_same_day_native_delay(self):
        for time in ['13:12:00','13:17:00','13:22:00']:
            run=owner_run();run['created_at']=DATE+'T'+time+'+08:00'
            self.assertTrue(self.check(time,'schedule','12,17,22 5 * * 1-5',run)['allowed'])

    def test_unknown_cron_missing_metadata_and_unsupported_event_fail_closed(self):
        for event,cron,run in [('schedule','* * * * *',owner_run()),('schedule','7 5 * * 1-5',None),('push','',None)]:
            self.assertFalse(self.check('13:10:00',event,cron,run)['allowed'])

    def test_december2_arming_and_backups_use_december2_not_previous_day(self):
        for time in ['11:47:00','13:00:00','13:10:00','13:18:00']:
            now=clock(time,'2026-12-02')
            self.assertTrue(safety.admission(now,now.isoformat(),'workflow_dispatch')['allowed'])
        now=clock('00:47:00','2026-12-02');run=owner_run();run['created_at']=now.isoformat()
        result=safety.admission(now,now.isoformat(),'schedule','7 5 * * 1-5',run)
        self.assertFalse(result['allowed']);self.assertTrue(result['inferred_scheduled_at'].startswith('2026-12-01'))

    def test_actual_ready_late_even_when_runner_started_on_time(self):
        self.assertFalse(self.check('13:24:46',start=clock('13:00:00').isoformat())['allowed'])
        result=safety.admission(clock('13:24:45')+__import__('datetime').timedelta(microseconds=1),clock().isoformat(),'workflow_dispatch')
        self.assertFalse(result['allowed'])

    def test_bad_or_future_runner_time_is_rejected(self):
        for start in ['bad','2026-12-01T13:00:00','2026-11-30T13:00:00+08:00',clock('13:01:00').isoformat()]:
            self.assertFalse(self.check('13:00:00',start=start)['allowed'])

    def test_rejected_midnight_entry_never_claims_fetches_or_writes_daily_state(self):
        with tempfile.TemporaryDirectory() as folder,patch.object(probe,'now_tpe',return_value=clock('00:47:05')),\
             patch.object(control,'receipt'),patch.object(control,'read_state',return_value=({},None)),\
             patch.object(control,'api',return_value=owner_run()),patch.object(control,'claim_capture') as claim,\
             patch.object(control,'merge_state') as write,patch.object(control,'calendar_state') as calendar,\
             patch.object(probe,'live') as live,patch.object(probe,'fetch_mis') as mis,\
             patch.dict(os.environ,{'GITHUB_EVENT_NAME':'schedule','GITHUB_RUN_ID':'123',
                                   'RUNNER_STARTED_AT':clock('00:46:16').isoformat(),'SCHEDULE_CRON':'7 5 * * 1-5'}):
            self.assertEqual(control.run('live',Path(folder)),2)
            self.assertFalse(json.loads((Path(folder)/'claim_admission.json').read_text())['allowed'])
            claim.assert_not_called();write.assert_not_called();calendar.assert_not_called();live.assert_not_called();mis.assert_not_called()


class ArchiveTests(unittest.TestCase):
    def test_known_premarket_only_inventory_proves_no_market_file(self):
        raw=archive();self.assertTrue(safety.verify_artifact(raw,artifact(raw),'123')['no_market_files'])

    def test_preserved_official_universe_html_error_is_not_a_market_snapshot(self):
        raw=archive({'results/universe_status_twse_reduction.json':'<!DOCTYPE html><html>source error</html>'})
        result=safety.inspect_archive(raw)
        self.assertEqual(result['files'][0]['format'],'HTML_PREMARKET_SOURCE_ERROR')

    def test_raw_even_empty_and_unknown_nested_zip_or_traversal_deny_recovery(self):
        for name in ['results/preclose_raw.jsonl','results/probe_raw.jsonl','results/foo.json','mis-probe.zip','../universe.json']:
            with self.assertRaises(ValueError):safety.inspect_archive(archive({name:'[]'}))

    def test_expired_wrong_run_name_digest_or_size_never_authorizes(self):
        raw=archive()
        for key,value in [('expired',True),('workflow_run',{'id':999}),('digest','sha256:wrong'),('size_in_bytes',0),('name','other')]:
            meta=artifact(raw);meta[key]=value
            with self.assertRaises(ValueError):safety.verify_artifact(raw,meta,'123')

    def test_corrupt_zip_json_duplicate_and_empty_fail_closed(self):
        for raw in [b'bad',archive({'results/universe.json':'bad'}),archive({'results/universe.json':'null'})]:
            with self.assertRaises((ValueError,zipfile.BadZipFile)):safety.inspect_archive(raw)
        out=io.BytesIO()
        with zipfile.ZipFile(out,'w'):pass
        with self.assertRaises(ValueError):safety.inspect_archive(out.getvalue())


class RecoveryTests(unittest.TestCase):
    def simulate(self,record=None,owner=None,raw=None,candidates=None,conflict=False,listing=None,download_error=None):
        record=copy.deepcopy(old_claim() if record is None else record);raw=raw or archive()
        owner=owner or owner_run();saved=copy.deepcopy(record);puts=[];calls=[]
        def read(path):
            if path.startswith('state/candidates/'):return copy.deepcopy(candidates or {}),'candidate' if candidates else None
            return copy.deepcopy(saved),'old-sha' if saved.get('run_id')=='123' else 'new-sha'
        def api(path,method='GET',payload=None):
            calls.append((path,method))
            if method=='PUT':
                puts.append(payload)
                if conflict:
                    saved.update(run_id='999',capture_owner_run_id='999',preclose_captured=True)
                    raise urllib.error.HTTPError('',409,'race',{},None)
                self.assertEqual(payload['sha'],'old-sha')
                saved.clear();saved.update(json.loads(base64.b64decode(payload['content'])))
                return {'content':{'sha':'new-sha'}}
            if '/artifacts?' in path:return listing if listing is not None else {'total_count':1,'artifacts':[artifact(raw)]}
            return copy.deepcopy(owner)
        with patch.object(probe,'now_tpe',return_value=clock()),patch.object(control,'read_state',side_effect=read),\
             patch.object(control,'api',side_effect=api),\
             patch.object(control,'download_claim_artifact',return_value=raw,side_effect=download_error),\
             patch.dict(os.environ,{'GITHUB_RUN_ID':'456','GITHUB_EVENT_NAME':'workflow_dispatch'}):
            result=control.claim_capture(control.live_path(DATE),{'trade_date':DATE,'run_id':'456','status':'running','snapshots':{}},
                recovery={'started':clock().isoformat()})
        return result,saved,puts,calls

    def test_cancelled_125_minute_owner_backup_takes_over_with_full_claim_history(self):
        result,saved,puts,_=self.simulate()
        self.assertTrue(result[0]);self.assertEqual(saved['capture_owner_run_id'],'456')
        self.assertEqual(saved['claim_history'][0]['record'],old_claim())
        self.assertEqual(saved['claim_history'][0]['state_sha'],'old-sha');self.assertEqual(len(puts),1)

    def test_terminal_timeout_and_failure_recover_but_success_does_not(self):
        for conclusion in ['timed_out','failure']:
            self.assertTrue(self.simulate(owner=owner_run(conclusion))[0][0])
        self.assertFalse(self.simulate(owner=owner_run('success'))[0][0])

    def test_no_ttl_unlock_for_alive_queued_unknown_or_missing_owner(self):
        for state in ['in_progress','queued','pending',None]:
            owner=owner_run();owner['status']=state
            result,_,puts,_=self.simulate(owner=owner)
            self.assertFalse(result[0]);self.assertEqual(puts,[])

    def test_any_saved_real_or_ambiguous_capture_and_candidates_protect_owner(self):
        for extra in [{'preclose_captured':True},{'snapshots':{'preclose':{}}},{'reference_progress':{'A':{}}},
                      {'candidate_count':0},{'capture_outcome':'CAPTURE_PARTIAL'},{'capture_blocked':True},
                      {'status':'partial'},{'mis_requests':1},{'capture_completion':{'status':'failed'}}]:
            self.assertFalse(self.simulate(record={**old_claim(),**extra})[0][0])
        self.assertFalse(self.simulate(candidates={'candidate_count':0})[0][0])

    def test_artifact_with_raw_never_reclaimed_even_when_live_state_looks_empty(self):
        self.assertFalse(self.simulate(raw=archive({'results/preclose_raw.jsonl':''}))[0][0])

    def test_missing_expired_truncated_artifacts_or_api_error_fail_closed(self):
        for listing in [{'total_count':0,'artifacts':[]},{'total_count':2,'artifacts':[artifact(archive())]},{}]:
            self.assertFalse(self.simulate(listing=listing)[0][0])
        self.assertFalse(self.simulate(download_error=TimeoutError('secret-url'))[0][0])

    def test_compare_and_swap_race_preserves_competing_capture(self):
        result,saved,puts,_=self.simulate(conflict=True)
        self.assertFalse(result[0]);self.assertTrue(saved['preclose_captured'])
        self.assertEqual(saved['capture_owner_run_id'],'999');self.assertEqual(len(puts),1)

    def test_recovery_after_deadline_never_writes(self):
        with patch.object(probe,'now_tpe',return_value=clock('13:25:00')),\
             patch.object(control,'read_state',return_value=({},None)),patch.object(control,'api') as api,\
             patch.dict(os.environ,{'GITHUB_EVENT_NAME':'workflow_dispatch'}):
            self.assertFalse(control.claim_capture(control.live_path(DATE),{'run_id':'456'},recovery={'started':clock().isoformat()})[0])
        api.assert_not_called()

    def test_stale_owner_cannot_write_progress_or_summary_after_handoff(self):
        for body in [{'phase':'waiting_preclose'},{'run_id':'123','status':'failed'}]:
            with patch.object(control,'read_state',return_value=({'capture_owner_run_id':'456'},'new-sha')),\
                 patch.object(control,'api') as api,patch.dict(os.environ,{'GITHUB_RUN_ID':'123'}):
                with self.assertRaisesRegex(RuntimeError,'STALE_CAPTURE_OWNER'):control.merge_state(control.live_path(DATE),body)
                api.assert_not_called()

    def test_watchdog_cas_does_not_mark_a_new_owner_failed(self):
        with patch.object(control,'read_state',return_value=({'capture_owner_run_id':'456'},'new-sha')),patch.object(control,'api') as api:
            result=control.merge_state(control.live_path(DATE),{'status':'failed_orphan_claim'},expected_owner='123')
        api.assert_not_called();self.assertEqual(result['capture_owner_run_id'],'456')

    def test_new_candidate_or_owner_rerun_during_archive_verification_blocks_recovery(self):
        for change in ['candidate','rerun']:
            fresh=owner_run();fresh.update(status='queued',conclusion=None,run_attempt=2)
            reads=[({},None),({'candidate_count':0},'new')] if change=='candidate' else [({},None),({},None)]
            with patch.object(probe,'now_tpe',return_value=clock()),\
                 patch.object(control,'read_state',side_effect=reads),\
                 patch.object(control,'api',side_effect=[owner_run(),{'total_count':1,'artifacts':[artifact(archive())]},fresh if change=='rerun' else owner_run()]),\
                 patch.object(control,'download_claim_artifact',return_value=archive()):
                self.assertFalse(control.orphan_proof(control.live_path(DATE),old_claim(),{})['allowed'])

    def test_older_attempt_artifact_cannot_prove_latest_attempt_had_no_market(self):
        run=owner_run();run.update(run_attempt=2,run_started_at=DATE+'T12:00:00+08:00',updated_at=DATE+'T12:10:00+08:00')
        self.assertFalse(self.simulate(owner=run)[0][0])

    def test_calendar_failure_without_claim_or_market_can_retry(self):
        self.assertFalse(control.skip_existing({'status':'failed_calendar','capture_claimed':False,
            'candidate_publication':{'status':'NOT_PUBLISHED'},'preclose_captured':False}))

    def test_window_expiring_during_recovery_refuses_atomic_put(self):
        with patch.object(probe,'now_tpe',return_value=clock('13:24:46')),\
             patch.object(control,'read_state',return_value=(old_claim(),'sha')),\
             patch.object(control,'orphan_proof',return_value={'allowed':True}),patch.object(control,'api') as api,\
             patch.dict(os.environ,{'GITHUB_EVENT_NAME':'workflow_dispatch'}):
            self.assertFalse(control.claim_capture(control.live_path(DATE),{'run_id':'456'},recovery={'started':clock().isoformat()})[0])
        api.assert_not_called()

    def test_cancelled_owner_from_wrong_workflow_branch_or_future_timestamp_is_not_recovered(self):
        for key,value in [('path','.github/workflows/other.yml'),('head_branch','other'),('id',999),('updated_at',DATE+'T23:00:00+08:00')]:
            run=owner_run();run[key]=value
            self.assertFalse(self.simulate(owner=run)[0][0])

    def test_live_entry_1300_admits_backup_then_claims_before_mock_collector(self):
        saved=old_claim();raw=archive();order=[]
        def read(path):return (copy.deepcopy(saved),'sha') if path==control.live_path(DATE) else ({},None)
        def api(path,method='GET',payload=None):
            if method=='PUT':
                order.append('atomic_claim');saved.clear();saved.update(json.loads(base64.b64decode(payload['content'])))
                return {'content':{'sha':'new'}}
            return {'total_count':1,'artifacts':[artifact(raw)]} if '/artifacts?' in path else owner_run()
        def live(output):
            self.assertEqual(saved['capture_owner_run_id'],'456');order.append('mock_collector')
            (output/'run_summary.json').write_text(json.dumps({'status':'failed','capture_outcome':'CAPTURE_FAILED','phase':'completed'}))
            return 1
        with tempfile.TemporaryDirectory() as folder,patch.object(probe,'now_tpe',return_value=clock()),\
             patch.object(control,'receipt'),patch.object(control,'read_state',side_effect=read),\
             patch.object(control,'api',side_effect=api),patch.object(control,'download_claim_artifact',return_value=raw),\
             patch.object(control,'calendar_state',return_value={'is_trading_day':True}),\
             patch.object(control,'publish'),patch.object(control,'merge_state'),patch.object(probe,'live',side_effect=live),\
             patch.object(probe,'fetch_mis') as mis,patch.dict(os.environ,{'GITHUB_RUN_ID':'456','GITHUB_EVENT_NAME':'workflow_dispatch','RUNNER_STARTED_AT':clock().isoformat()}):
            self.assertEqual(control.run('live',Path(folder)),1)
        self.assertEqual(order,['atomic_claim','mock_collector']);mis.assert_not_called()


    def test_listing_failure_exact_mirror_and_protected_variants(self):
        files = {
            'run_summary.json': json.dumps(dict(status='failed',capture_outcome='CAPTURE_FAILED',
                error='TimeoutError:timeout',finished_at=clock().isoformat(),trade_date=DATE,run_id='123')),
            'controller_status.json': json.dumps(dict(mode='live',exit_code=1,status_errors=[],
                                                       finished_at=clock().isoformat())),
            'claim_admission.json':json.dumps(dict(trade_date=DATE,allowed=True)),
            'universe_fetch_attempts.jsonl':json.dumps(dict(market='TPEx',error='TimeoutError:timeout')),
            'universe_source_TWSE.json':'[]',
        }
        def bundle(inner,outer=files):
            return archive({**{'results/'+k:v for k,v in outer.items()},
                            'mis-probe-'+DATE+'.zip':archive(inner)})
        raw=bundle(files)
        result,saved,puts,_=self.simulate(raw=raw,owner=owner_run('failure'))
        self.assertTrue(result[0])
        self.assertEqual(len(puts),1)
        self.assertEqual(saved['claim_history'][0]['record'],old_claim())
        self.assertFalse(self.simulate(raw=raw,conflict=True)[0][0])
        for change in [{'preclose_raw.jsonl':''},{'unknown.zip':'bad'},
                       {'controller_status.json':'{}'},{'universe_source_TPEx.json':'[]'},
                       {'run_summary.json':files['run_summary.json'].replace('123','999')}]:
            changed={**files,**change}
            for invalid in [bundle(changed),bundle(changed,changed),bundle(files,changed)]:
                self.assertFalse(self.simulate(raw=invalid)[0][0])
        self.assertFalse(self.simulate(raw=raw,record=dict(old_claim(),preclose_captured=True))[0][0])

    def test_backup_updates_health_only_for_terminal_owner(self):
        for status in ['completed','in_progress']:
            runs={'total_count':1,'workflow_runs':[dict(owner_run(),status=status)]}
            with patch.object(probe,'now_tpe',return_value=clock()), \
                 patch.object(control,'read_state',side_effect=[(old_claim(),'sha'),({},None),
                     ({'year':2026,'closed_dates':[]},'cal')]), \
                 patch.object(control,'api',return_value=runs),patch.object(control,'merge_state') as write:
                control.completion_health(DATE,'123',backup='456')
                if status=='completed':
                    self.assertEqual(write.call_args.args[0],'state/health/'+DATE+'.json')
                    self.assertEqual(write.call_args.args[1]['state'],'ORPHAN_CLAIM_BLOCKING_BACKUPS')
                else:
                    write.assert_not_called()

    def test_tpex_gateway_retries_keep_request_cap_and_throttle_stop(self):
        tw=json.dumps([{'公司代號':str(c),'公司簡稱':'test'} for c in range(2000,2501)]).encode()
        def error(code):return urllib.error.HTTPError('',code,'gateway',{},None)
        for hour,errors,waits in [('13:01:00',[error(525),error(520),TimeoutError()],[3,8]),
                                  ('13:22:00',[error(525),error(520),TimeoutError()],[.5,1]),
                                  ('13:00:00',[error(429)],[]),('13:00:00',[error(403)],[])]:
            with patch.object(probe,'now_tpe',return_value=clock(hour)), \
                 patch.object(probe,'get_bytes',side_effect=[(200,tw),*errors]) as get, \
                 patch.object(probe.time,'sleep') as sleep:
                with self.assertRaises(OSError):probe.fetch_universe()
                self.assertEqual(get.call_count,1+len(errors))
                self.assertEqual([c.args[0] for c in sleep.call_args_list],waits)


class HealthTests(unittest.TestCase):
    def test_terminated_owner_and_blocked_backups_are_not_capturing_or_zero(self):
        backup={**owner_run(),'id':456,'event':'workflow_dispatch','created_at':DATE+'T13:00:30+08:00','conclusion':'success'}
        runs={'total_count':2,'workflow_runs':[owner_run(),backup]}
        s=schedule_health.summarize(clock('14:00:00'),{'year':2026,'closed_dates':[]},old_claim(),{},runs,owner_run())
        self.assertEqual(s['state'],'ORPHAN_CLAIM_BLOCKING_BACKUPS');self.assertIsNone(s['candidate_count'])

    def test_midnight_receipt_does_not_satisfy_1300_primary(self):
        runs={'total_count':1,'workflow_runs':[owner_run()]}
        s=schedule_health.summarize(clock('14:00:00'),{'year':2026,'closed_dates':[]},old_claim(),{},runs,owner_run())
        self.assertEqual(s['trigger_status'],'NO_LIVE_RUN_BY_1302')

    def test_missing_owner_lookup_after_deadline_is_unknown_incomplete_not_forever_capturing(self):
        s=schedule_health.summarize(clock('14:00:00'),{'year':2026,'closed_dates':[]},old_claim(),{},None)
        self.assertEqual(s['state'],'CAPTURE_INCOMPLETE_AFTER_DEADLINE');self.assertFalse(s['owner_terminal_verified'])


if __name__=='__main__':unittest.main()
