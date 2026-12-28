"""Bounded B/C transport only; price/convergence/publication rules are unchanged.

50 symbols/request, one first-pass attempt, at most eight live HTTP workers.
Completed responses are journalled immediately. Socket timeout is advisory;
process lifetime and the phase deadline are enforced by the parent.
"""
import json
import math
import multiprocessing
import os
import statistics
import time
import uuid
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path

CONCURRENCY = 8
MAX_STANDBY_BATCHES = 44  # 2,200 symbols, no extra HTTP workers
# C retains its original cap. B has a longer window and a separate reserve.
MAX_REQUEST_SECONDS = 8.0
MIN_REQUEST_SECONDS = 1.0
SHUTDOWN_RESERVE = 1.0
C_RETRY_RESERVE = 5.0
POLL_SECONDS = .01
MAX_RESPONSE_BYTES = 4_000_000


def request_budget(remaining, batches):
    """Fair first-pass budget: a stalled worker cannot consume later waves."""
    return min(MAX_REQUEST_SECONDS, max(0., (remaining-SHUTDOWN_RESERVE) /
                                           max(1, math.ceil(batches/CONCURRENCY))))


def b_budget(remaining, outstanding):
    """Give slow B reads headroom, protecting at least 8s per later
    wave when available. Never move the parent cutoff or borrow C time.
    """
    fair = request_budget(remaining, outstanding)
    if fair < MAX_REQUEST_SECONDS:
        return fair
    later = max(0, math.ceil(outstanding / CONCURRENCY) - 1)
    spare = remaining - SHUTDOWN_RESERVE - (MAX_REQUEST_SECONDS + 2 * POLL_SECONDS) * later
    return max(fair, min(13.5, spare))


def plan_c(date, snapshots, universe, probes, size):
    """Prioritize whole original batches. No re-keying or quote substitution."""
    import convergence
    singles = set()
    missing = convergence.unresolved(date,snapshots,universe,'pre',probes,single_keys=singles)
    recoverable = [sum((s['ex'],s['code']) in singles for s in universe[i:i+size])
                   for i in range(0,len(universe),size)]
    keys = {(s['ex'],s['code']) for s in missing}
    scores = [sum((s['ex'],s['code']) in keys for s in universe[i:i+size])
              for i in range(0,len(universe),size)]
    order = sorted(range(len(scores)), key=lambda i:-scores[i])
    # Prefer recent failed B attempts among equally unresolved groups.
    # Older responses may already be stale by C. A timeout is never evidence.
    failed = {r['batch_no']-1:r.get('requested_at') or ''
              for shot in snapshots for r in shot['records']
              if r.get('phase')=='pre_reference_B' and r.get('error')=='REQUEST_HARD_TIMEOUT'
              and type(r.get('batch_no')) is int and 1 <= r['batch_no'] <= len(scores)}
    if len(failed) >= CONCURRENCY:
        order.sort(key=lambda i:(scores[i], failed.get(i,'')), reverse=True)
    # One fresh observation can be confirmed by C. Two absent observations
    # need a later retry as well. During widespread B stalls keep recency first.
    if len(failed) < CONCURRENCY:
        order.sort(key=lambda i:-recoverable[i])
    times = [r['latency_ms']/1000 for shot in snapshots for r in shot['records']
             if not r.get('error') and r.get('http_status')==200 and r.get('latency_ms',0)>0]
    typical = statistics.median(times) if len(times)>=CONCURRENCY else 0
    return {'order':order, 'unresolved_per_batch':scores,'one_fresh_per_batch':recoverable, 'ab_median_seconds':typical}


def first_wave_budget(fair, typical):
    # Borrow at most 1.6 seconds from later waves. The overall cutoff and
    # optional retry reserve are fixed. No borrowing on a short clock.
    if typical <= fair or fair < 3.9:
        return fair
    return min(MAX_REQUEST_SECONDS, fair+1.6, typical+.45)


def _atomic(path, value):
    temp = Path(str(path)+'.tmp')
    with temp.open('w', encoding='utf-8') as file:
        json.dump(value, file, ensure_ascii=False); file.flush(); os.fsync(file.fileno())
    temp.replace(path)


def _worker(group, deadline, timeout, directory):
    import probe
    directory = Path(directory)
    _atomic(directory/'started.json', {'requested_at':probe.iso()})
    result = probe.fetch_mis(group, retry=0, timeout=timeout,
                             deadline=probe.freshness.parsed_time(deadline))
    _atomic(directory/'result.json', asdict(result))


def _stop(child):
    if child.is_alive(): child.terminate(); child.join(.05)
    if child.is_alive():
        child.kill()
        # A busy runner may not reap SIGKILL within one 50 ms slice. This
        # waits for process exit only, never extends the HTTP deadline.
        child.join(.25)
    if child.is_alive(): raise RuntimeError('REFERENCE_HTTP_WORKER_DID_NOT_STOP')
    child.join(0)


def prepare(output, worker=_worker, *, batches=CONCURRENCY, stop_at=None):
    # Move process startup out of the HTTP budget. No symbols or requests
    # before release. Interleave B and C waves if resources run short.
    # Slot numbers are independent of C's eventual priority permutation.
    import bounded_phase
    def labels():
        for slot in range(min(MAX_STANDBY_BATCHES, batches)):
            for phase in ('pre_reference_B', 'pre_reference_C'):
                if stop_at is not None and time.monotonic() >= stop_at:
                    return
                yield phase, slot
    try:
        bounded_phase.prepare(output, labels(), worker)
    except (RuntimeError, OSError) as exc:
        print('REFERENCE_STANDBY_FALLBACK', type(exc).__name__)


def capture(phase, planned, universe, output, deadline, *, ctx=None, child_target=None,
            clock=None, monotonic=None, sleep=None, dispatch=None):
    import probe
    import bounded_phase
    clock = clock or probe.now_tpe; tick = monotonic or time.monotonic
    sleep = sleep or time.sleep; ctx = ctx or multiprocessing.get_context('spawn')
    output = Path(output); started = clock(); start_tick = tick()
    # Finish C early enough for the existing optional targeted retry. Neither
    # deadline extends the original allowed observation window.
    phase_end = deadline-timedelta(seconds=C_RETRY_RESERVE if phase=='pre_reference_C' else 0)
    seconds = max(0., (phase_end-started).total_seconds())
    dispatch_end = start_tick+max(0.,seconds-SHUTDOWN_RESERVE)
    directory = output/('reference-worker-'+phase+'-'+uuid.uuid4().hex); directory.mkdir()
    groups = [universe[i:i+probe.BATCH_SIZE] for i in range(0,len(universe),probe.BATCH_SIZE)]
    order = list(range(len(groups)))
    if phase == 'pre_reference_C' and dispatch and sorted(dispatch['order']) == order:
        order = dispatch['order']
    else:
        dispatch = None
    records = []; active = {}; next_batch = 0; blocked = False; no_budget = False
    raw = output/(phase+'_raw.jsonl'); raw.touch(exist_ok=False)
    queued_at = probe.iso(started)

    def retain(index, group, result, meta):
        nonlocal blocked
        # Late/invalid responses remain preserved in the worker directory but
        # cannot supply a comparison price.
        received = probe.freshness.parsed_time(result.received_at)
        if result.error != 'CAPTURE_DEADLINE_NO_REQUEST' and (not received or received>phase_end):
            result.error = 'RESPONSE_AFTER_CAPTURE_DEADLINE'+(':'+result.error if result.error else '')
        row = {'phase':phase,'planned_at':probe.iso(planned),'batch_no':index+1,
               'expected_count':len(group),'symbols':group,**asdict(result),**meta}
        row.update(probe.analyze(group,result)); records.append(row)
        with raw.open('a',encoding='utf-8') as file:
            file.write(json.dumps(row,ensure_ascii=False)+'\n'); file.flush(); os.fsync(file.fileno())
        if result.http_status in (403,429): blocked = True

    def finish(index, job, forced=False):
        child, group, folder, launched, limit = job
        # A complete response already on disk is retained even when the process
        # hangs during teardown. Never read partial atomic files.
        _stop(child)
        result = None
        try:
            path=folder/'result.json'
            if path.stat().st_size<=MAX_RESPONSE_BYTES:
                result=probe.FetchResult(**json.loads(path.read_text()))
        except (OSError,ValueError,TypeError): pass
        stamp=probe.iso(clock()); attempted=None
        try: attempted=json.loads((folder/'started.json').read_text())['requested_at']
        except (OSError,ValueError,KeyError,TypeError): pass
        if result is None:
            error = ('REQUEST_HARD_TIMEOUT' if forced else 'REFERENCE_WORKER_FAILED') if attempted else 'CAPTURE_DEADLINE_NO_REQUEST'
            result=probe.FetchResult(attempted or stamp,stamp,round((tick()-launched)*1000),None,0,error,None,None)
        retain(index,group,result,{'queued_at':queued_at,'worker_launched_at':job_times[index],
              'queue_wait_ms':round((launched-start_tick)*1000),
              'request_hard_budget_seconds':round(limit,6),'forced_termination':forced,
              'worker_exitcode':child.exitcode,'evidence_directory':str(folder.relative_to(output))})

    job_times = {}
    warm_slots = []
    release_after = start_tick
    try:
        while active or next_batch<len(groups):
            # Drain completions before starting more work, so a reported rate
            # limit stops dispatch immediately (already in-flight work is bounded).
            for index, job in list(active.items()):
                child, _, folder, launched, limit = job
                if (folder/'result.json').exists() or not child.is_alive() or tick()>=min(dispatch_end,launched+limit):
                    finish(index,job,forced=child.is_alive() and not (folder/'result.json').exists())
                    del active[index]
            if tick()>=dispatch_end or blocked or no_budget:
                for index,job in list(active.items()):
                    finish(index,job,forced=job[0].is_alive()); del active[index]
                break
            while next_batch<len(groups) and len(active)<CONCURRENCY and tick()<dispatch_end and not blocked:
                # Avoid a synchronized burst when standby workers are ready.
                if tick() < release_after:
                    break
                index=order[next_batch]
                remaining = start_tick+seconds-tick()
                outstanding = len(groups)-next_batch+len(active)
                limit = (b_budget(remaining, outstanding) if phase=='pre_reference_B'
                         else request_budget(remaining, outstanding))
                if dispatch and next_batch<CONCURRENCY and dispatch['unresolved_per_batch'][index]:
                    limit=first_wave_budget(limit,dispatch['ab_median_seconds'])
                if limit<MIN_REQUEST_SECONDS:
                    no_budget=True; break
                next_batch+=1; group=groups[index]
                folder=directory/str(index+1); folder.mkdir()
                launched=tick(); job_times[index]=probe.iso(clock())
                args=(group,probe.iso(phase_end),limit,str(folder))
                slot=next_batch-1
                if slot < MAX_STANDBY_BATCHES:
                    standby=bounded_phase.take_standby(output,(phase,slot),args)
                    if standby is not None:
                        active[index]=(standby,group,folder,launched,limit)
                        warm_slots.append(index+1)
                        if slot < CONCURRENCY:
                            release_after=tick()+.02
                        break
                child=ctx.Process(target=child_target or _worker, args=args,daemon=True)
                try:
                    child.start(); active[index]=(child,group,folder,launched,limit)
                except Exception:
                    if child.pid: _stop(child)
                    stamp=probe.iso(clock())
                    retain(index,group,probe.FetchResult(stamp,stamp,0,None,0,'CAPTURE_DEADLINE_NO_REQUEST',None,None),
                           {'queued_at':queued_at,'worker_start_failed':True})
            if active or tick() < release_after: sleep(POLL_SECONDS)
    finally:
        for job in active.values(): _stop(job[0])
    # Unsent work remains a mandatory execution failure. This is deliberately
    # the existing fatal code, never disguised as a completed HTTP attempt.
    for index in order[next_batch:]:
        stamp=probe.iso(clock())
        retain(index,groups[index],probe.FetchResult(stamp,stamp,0,None,0,'CAPTURE_DEADLINE_NO_REQUEST',None,None),
               {'queued_at':queued_at,'not_sent_reason':'HTTP_403_429' if blocked else 'PHASE_DEADLINE'})
    records.sort(key=lambda row:row['batch_no'])
    successful=set()
    for row in records:
        successful.update({s['ex']+':'+s['code'] for s in row['symbols']}-set(row['missing'])-set(row['empty']))
    latencies=sorted(r['latency_ms'] for r in records)
    metrics={'phase':phase,'stock_universe_count':len(universe),'batch_size':probe.BATCH_SIZE,
             'batch_count':len(groups),'concurrency':CONCURRENCY,'retries':0,
             'first_request_started_at':min((r['requested_at'] for r in records),default=None),
             'last_response_received_at':max((r['received_at'] for r in records),default=None),
             'wall_time_seconds':round(tick()-start_tick,3),'success_count':len(successful),
             'missing_count':len(universe)-len(successful),'symbol_set_equal':len(successful)==len(universe),
             'missing_codes':sorted({s['ex']+':'+s['code'] for s in universe}-successful),
             'http_errors':sum(r['http_status'] is not None and r['http_status']!=200 for r in records),
             'timeouts':sum('TIMEOUT' in (r['error'] or '').upper() for r in records),
             'not_requested_batches':sum(r['error']=='CAPTURE_DEADLINE_NO_REQUEST' for r in records),
             'forced_terminations':sum(r.get('forced_termination',False) for r in records),
             'failure_reasons':{reason:sum(r['error']==reason for r in records) for reason in sorted({r['error'] for r in records if r['error']})},
             'empty_count':sum(len(r['empty']) for r in records),
             'duplicate_count':sum(len(r['duplicate']) for r in records),
             'insufficient_batches':[r['batch_no'] for r in records if r['returned_count']<r['expected_count']],
             'phase_deadline':probe.iso(phase_end),'rate_limit_circuit_open':blocked,
             'fastest_batch_ms':min(latencies,default=None),'slowest_batch_ms':max(latencies,default=None),
             'average_batch_ms':round(statistics.mean(latencies),1) if latencies else None,
             'median_batch_ms':round(statistics.median(latencies),1) if latencies else None,
             'p95_batch_ms':latencies[max(0,math.ceil(len(latencies)*.95)-1)] if latencies else None}
    metrics['standby_batch_numbers'] = warm_slots
    offsets = [(probe.freshness.parsed_time(r['requested_at']) - planned).total_seconds()*1000
               for r in records if r['batch_no'] in warm_slots and
               r['error'] != 'CAPTURE_DEADLINE_NO_REQUEST' and
               probe.freshness.parsed_time(r.get('requested_at'))]
    if offsets:
        metrics['standby_first_request_ms'] = round(min(offsets))
        metrics['standby_last_request_ms'] = round(max(offsets))
    if dispatch:
        metrics['dispatch_batch_numbers']=[i+1 for i in order]
        if 'one_fresh_per_batch' in dispatch:
            metrics['one_fresh_per_batch']=dispatch['one_fresh_per_batch']
        metrics['ab_median_seconds']=dispatch['ab_median_seconds']
        metrics['unresolved_per_batch']=dispatch['unresolved_per_batch']
    return {'records':records,'metrics':metrics}
