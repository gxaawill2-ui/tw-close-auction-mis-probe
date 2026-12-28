"""A killable wall clock around the original five-wide fixed phases and sample ticks.

One fresh process per phase, one atomic receipt per request. No extra market
queries. The parent exclusively owns the canonical raw files and phase clock.
"""
import concurrent.futures
import json
import multiprocessing
import threading
import time
import uuid
from dataclasses import asdict
from datetime import timedelta

from bounded_reference import _atomic, _stop

FIXED = {'preclose', 'pre_reference_A', 'close_reference_A',
         'close_reference_B', 'close_reference_C'}


def _socket_timeout(label, index, count, width, sample, retry):
    # The opening wave used to consume 20 of close A's 48 seconds on stalls.
    # Reserve time for the untouched queue. The parent still owns the hard cutoff.
    if sample:
        return 18
    if label == 'close_reference_A' and not retry and index < width and count >= 6 * width:
        return 12
    return 20


def _worker(tasks, directory, cutoff, sample):
    import probe
    import mis_transport
    blocked = threading.Event()
    label = directory.name.removeprefix('phase-').rsplit('-', 1)[0]

    def request(index, planned, symbols, prior=None):
        now = probe.now_tpe()
        if blocked.is_set() or now >= cutoff:
            return
        if sample and now > planned + timedelta(milliseconds=750):
            return
        folder = directory / str(index)
        if prior is None:
            folder.mkdir()
            _atomic(folder/'started.json', {'at': probe.iso(now)})
        else:
            # Keep the original backoff even for the last group dispatched.
            retry_at = probe.freshness.parsed_time(prior.received_at) + timedelta(seconds=.5)
            if retry_at >= cutoff:
                return
            probe.wait_until(retry_at)
            if blocked.is_set() or probe.now_tpe() >= cutoff:
                return
            _atomic(folder/'retry-started.json', {'at': probe.iso()})
        timeout = _socket_timeout(label, index, len(tasks), probe.CONCURRENCY, sample, prior is not None)
        result = probe.fetch_mis(symbols, 0, timeout, cutoff)
        mis_transport.record(result)
        if result.http_status in (403, 429):
            blocked.set()
        if prior is not None:
            if result.error == 'CAPTURE_DEADLINE_NO_REQUEST':
                return
            result.retry = 1
            for attempt in result.attempts:
                attempt['retry'] = 1
            result.attempts = prior.attempts + result.attempts
        _atomic(folder/'result.json', asdict(result))
        return result

    with concurrent.futures.ThreadPoolExecutor(max_workers=24 if sample else probe.CONCURRENCY,
            initializer=None if sample else mis_transport.enable) as pool:
        first = {}
        for index, (planned, symbols) in enumerate(tasks):
            if sample:
                probe.wait_until(planned)
            if blocked.is_set() or probe.now_tpe() >= cutoff:
                break
            if not sample and index == 0 and probe.now_tpe() > planned + timedelta(milliseconds=750):
                break
            first[pool.submit(request, index, planned, symbols)] = index
        # FIFO pool: all untouched groups are ahead of any optional second attempt.
        retries = []
        for future in concurrent.futures.as_completed(first):
            prior = future.result()
            if (not sample and prior and prior.error and not blocked.is_set()
                    and prior.error != 'CAPTURE_DEADLINE_NO_REQUEST' and probe.now_tpe() < cutoff):
                index = first[future]
                retries.append(pool.submit(request, index, *tasks[index], prior))
        for future in retries:
            future.result()


# The live controller owns a single output directory per run. Warm processes
# receive no symbols or network work until the original phase actually starts.
_warm = {}


def _standby(receiver, worker):
    import probe
    with receiver:
        worker(*receiver.recv())


def prepare(output, labels, worker=_worker):
    ctx = multiprocessing.get_context('spawn')
    for label in labels:
        receiver, sender = ctx.Pipe(duplex=False)
        child = ctx.Process(target=_standby, args=(receiver, worker), daemon=True)
        try:
            child.start()
        except OSError:
            sender.close()
            break  # cold launch remains available
        finally:
            receiver.close()
        _warm[output,label] = (child, sender)


def take_standby(output, label, args):
    """Hand off one job at most. Cold fallback only before any handoff."""
    standby = _warm.pop((output, label), None)
    if standby is None:
        return None
    child, sender = standby
    if not child.is_alive():
        sender.close()
        child.join(0)
        return None
    try:
        threading.Thread(target=_release, args=(sender, args), daemon=True).start()
    except RuntimeError:
        sender.close()
        _stop(child)
        return None
    return child


def cleanup(output):
    for key in list(_warm):
        if key[0] == output:
            child, sender = _warm.pop(key)
            try:
                _stop(child)
            finally:
                sender.close()


def _release(sender, args):
    with sender:
        try:
            sender.send(args)
        except (BrokenPipeError, OSError):
            pass  # parent checks exit code and every missing receipt


def collect(label, tasks, output, cutoff, sample=False, *, worker=_worker):
    import probe
    directory = output/('phase-'+label+'-'+uuid.uuid4().hex)
    directory.mkdir()
    end = time.monotonic() + (cutoff-probe.now_tpe()).total_seconds()
    child = multiprocessing.get_context('spawn').Process(
        target=worker, args=(tasks, directory, cutoff, sample), daemon=True)
    forced = False
    if tasks and end > time.monotonic():
        try:
            standby = _warm.pop((output,label),None)
            if standby:
                child, sender = standby
                # A wedged standby must not block the parent's deadline.
                threading.Thread(target=_release, args=(sender,(tasks,directory,cutoff,sample)),
                                 daemon=True).start()
            else:
                child.start()
            child.join(max(0, end-time.monotonic()))
            forced = child.is_alive()
        finally:
            if child.pid:
                _stop(child)
    rows = []
    for index, (planned, group) in enumerate(tasks):
        folder = directory/str(index)
        marker = folder/'started.json'
        path = folder/'result.json'
        if path.exists():
            result = probe.FetchResult(**json.loads(path.read_text()))
            received = probe.freshness.parsed_time(result.received_at)
            if not received or received > cutoff:
                result.error = 'RESPONSE_AFTER_CAPTURE_DEADLINE'
        else:
            stamp = probe.iso()
            attempted = json.loads(marker.read_text())['at'] if marker.exists() else None
            error = ('REQUEST_HARD_TIMEOUT' if forced else 'PHASE_WORKER_FAILED') if attempted else (
                'SCHEDULER_LATE_NO_REQUEST' if sample else 'CAPTURE_DEADLINE_NO_REQUEST')
            elapsed = round((probe.now_tpe()-probe.freshness.parsed_time(attempted)).total_seconds()*1000) if attempted else 0
            result = probe.FetchResult(attempted or stamp, stamp, elapsed, None, 0, error, None, None)
        row = {'planned_at':probe.iso(planned), 'symbols':group, **asdict(result),
               **probe.analyze(group, result)}
        if (folder/'retry-started.json').exists() and not result.retry:
            row['retry_incomplete'] = True
        if sample:
            row['window'] = label
        else:
            row.update(phase=label, batch_no=index+1, expected_count=len(group))
        rows.append(row)
    _atomic(directory/'phase.json', {'cutoff':probe.iso(cutoff), 'forced':forced,
                                     'exitcode':child.exitcode, 'count':len(rows)})
    if child.exitcode not in (0,None) and not forced:
        raise RuntimeError('PHASE_WORKER_FAILED:'+label)
    return rows
