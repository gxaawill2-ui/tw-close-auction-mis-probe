"""Fail-closed admission and orphan evidence checks. No network or writer."""
import hashlib
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Taipei')
WORKFLOW = '.github/workflows/twse-mis-probe.yml'
CRONS = {'47 3 * * 1-5': (3, [47]), '7 5 * * 1-5': (5, [7]),
         '12,17,22 5 * * 1-5': (5, [12, 17, 22])}
TERMINAL = {'cancelled', 'timed_out', 'failure'}


def instant(value):
    try:
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return value.astimezone(TZ) if value.tzinfo else None
    except (ValueError, TypeError, AttributeError):
        return None


def admission(now, started, event, cron='', run=None):
    """Check both actual readiness and runner time BEFORE any daily claim.

    GitHub does not expose the original scheduled timestamp. We label the latest
    possible cron occurrence at creation as inferred, never verified provenance.
    A stale prior-day receipt cannot acquire today's ownership.
    """
    now = now.astimezone(TZ)
    start = instant(started)
    report = {'allowed': False, 'checked_at': now.isoformat(), 'event': event,
              'cron': cron, 'trade_date': now.date().isoformat(),
              'mis_requests': 0, 'scheduled_time_provenance': 'NOT_PROVIDED'}
    created = instant((run or {}).get('created_at'))
    due = None
    if event == 'schedule' and cron in CRONS and created:
        hour, minutes = CRONS[cron]
        utc = created.astimezone(timezone.utc)
        possible = [utc.replace(hour=hour,minute=minute,second=0,microsecond=0)-timedelta(days=offset)
                    for offset in range(8) for minute in minutes]
        due = max(t for t in possible if t <= utc and t.weekday() < 5).astimezone(TZ)
        report.update(inferred_scheduled_at=due.isoformat(),
                      scheduled_time_provenance='INFERRED_LATEST_CRON_OCCURRENCE_NOT_GITHUB_PROOF')
    clock = now.strftime('%H:%M:%S.%f')
    if not start or start > now or start.date() != now.date():
        report['reason'] = 'INVALID_OR_CROSS_DATE_RUNNER_START'
    elif clock < '11:47:00.000000' or start.strftime('%H:%M:%S.%f') < '11:47:00.000000':
        report['reason'] = 'BEFORE_LEGAL_ARMING_WINDOW'
    elif clock > '13:24:45.000000':
        report['reason'] = 'AFTER_CAPTURE_START_DEADLINE'
    elif event == 'schedule':
        if cron not in CRONS or not created or created > start or created.date() != now.date():
            report['reason'] = 'UNKNOWN_OR_CROSS_DATE_SCHEDULE'
        else:
            if due.date() != now.date():
                report['reason'] = 'PREVIOUS_DAY_SCHEDULE_DELAY'
            else:
                report.update(allowed=True, reason='LEGAL_SAME_DAY_SCHEDULE')
    elif event in ('workflow_dispatch', None, ''):
        # Caller trigger_source is deliberately NOT trusted as authorization.
        report.update(allowed=True, reason='LEGAL_LIVE_WINDOW')
    else:
        report['reason'] = 'UNSUPPORTED_LIVE_EVENT'
    return report


def market_evidence(record):
    """Conservative: ambiguous nonempty capture fields protect the owner."""
    if not isinstance(record, dict):
        return True
    publication=record.get('candidate_publication')
    if publication is not None and not isinstance(publication,dict):
        return True
    return bool(record.get('preclose_captured') or record.get('snapshots') or
                record.get('reference_progress') or record.get('convergence') or
                record.get('freshness') or record.get('capture_completion') or
                record.get('mis_requests') or
                (publication or {}).get('status') not in (None,'NOT_PUBLISHED') or
                record.get('candidate_count') is not None or
                record.get('status') in ('partial','success_raw_capture') or
                record.get('capture_outcome') in ('CAPTURE_SUCCESS', 'CAPTURE_PARTIAL') or
                record.get('phase') == 'completed')


def terminal_owner(run, owner, now):
    return (isinstance(run, dict) and str(run.get('id')) == str(owner) and
            run.get('path') == WORKFLOW and run.get('head_branch') == 'main' and
            run.get('event') in ('schedule', 'workflow_dispatch') and
            run.get('status') == 'completed' and run.get('conclusion') in TERMINAL and
            instant(run.get('updated_at')) is not None and
            instant(run['updated_at']) <= now.astimezone(TZ))


SAFE_FILES = {'universe.json', 'company_universe.json', 'tradable_universe.json',
              'universe_exclusions.json', 'universe_source_TWSE.json', 'universe_source_TPEx.json',
              'universe_fetch_attempts.jsonl', 'calendar_gate.json', 'official_calendar.json',
              'official_calendar_cache.json', 'official_calendar_attempt_1.json',
              'official_calendar_attempt_2.json', 'claim_admission.json',
              'universe_status_twse_delisted.json', 'universe_status_twse_stopped.json',
              'universe_status_twse_reduction.json', 'universe_status_tpex_delisted.json',
              'universe_status_tpex_stopped.json', 'universe_status_tpex_reduction.json'}
MAX_ARCHIVE = 8 * 1024 * 1024


def _failed_listing_bundle(archive, files, owner, day):
    """Only the collector's exact pre-capture failure package may mirror results."""
    name = f'mis-probe-{day}.zip'
    reports = {'run_summary.json', 'controller_status.json'}
    names = {f.filename for f in files}
    required = {'results/'+x for x in reports | {'universe_fetch_attempts.jsonl', 'claim_admission.json'}}
    if (not owner or not day or name not in names or not required <= names or
            len(names) != len(files) or any(f.is_dir() or f.filename != f.orig_filename or
            (f.external_attr >> 16) & 0o170000 == 0o120000 for f in files)):
        raise ValueError('INVALID_FAILURE_PACKAGE')
    summary = json.loads(archive.read('results/run_summary.json'))
    controller = json.loads(archive.read('results/controller_status.json'))
    admission = json.loads(archive.read('results/claim_admission.json'))
    attempts = [json.loads(line) for line in archive.read('results/universe_fetch_attempts.jsonl').splitlines()]
    if (set(summary) != {'status','capture_outcome','error','finished_at','trade_date','run_id'} or
            summary['trade_date'] != day or summary['run_id'] != str(owner) or
            summary['status'] != 'failed' or summary['capture_outcome'] != 'CAPTURE_FAILED' or
            set(controller) != {'mode','exit_code','status_errors','finished_at'} or
            controller['mode'] != 'live' or controller['exit_code'] != 1 or controller['status_errors'] != [] or
            admission.get('trade_date') != day or admission.get('allowed') is not True or
            not attempts or attempts[-1].get('market') not in ('TWSE','TPEx') or
            not summary['error'] or attempts[-1].get('error') != summary['error'] or
            'results/universe_source_'+attempts[-1]['market']+'.json' in names or
            any(x not in {name} | required and x not in {
                'results/calendar_gate.json','results/official_calendar.json',
                'results/official_calendar_attempt_1.json','results/official_calendar_attempt_2.json',
                'results/official_calendar_cache.json','results/universe_source_TWSE.json'} for x in names)):
        raise ValueError('UNVERIFIED_LISTING_FAILURE')
    mirror = archive.read(name)
    with zipfile.ZipFile(io.BytesIO(mirror)) as inner:
        members = inner.infolist()
        if (len(members) != len(files)-1 or
                {'results/'+f.filename for f in members} != names-{name} or
                sum(f.file_size for f in members) > 32*1024*1024):
            raise ValueError('INVALID_FAILURE_MIRROR')
        for f in members:
            if (f.filename != f.orig_filename or '/' in f.filename or
                    (f.external_attr >> 16) & 0o170000 == 0o120000 or
                    inner.read(f) != archive.read('results/'+f.filename)):
                raise ValueError('FAILURE_MIRROR_MISMATCH')
    return name, reports


def inspect_archive(raw, owner=None, day=None):
    """A complete, digest-checked archive must contain only known pre-market IO.

    Missing/empty archives, any raw file (even empty), unverified nested ZIP, unknown filename,
    malformed JSON, duplicate paths and oversized input cannot authorize recovery.
    This intentionally favors missed recovery over duplicate market capture.
    """
    if not raw or len(raw) > MAX_ARCHIVE:
        raise ValueError('UNVERIFIABLE_ARTIFACT_SIZE')
    inventory = []
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        files = archive.infolist()
        if not files or len(files) > 100 or sum(x.file_size for x in files) > 32 * 1024 * 1024:
            raise ValueError('UNVERIFIABLE_ARTIFACT_INVENTORY')
        reports = set()
        mirror = None
        if any(f.filename.endswith('.zip') for f in files):
            mirror, reports = _failed_listing_bundle(archive, files, owner, day)
        seen = set()
        for item in files:
            if item.filename == mirror:
                inventory.append({'path':mirror, 'size':item.file_size, 'format':'EXACT_MIRROR',
                                  'sha256':hashlib.sha256(archive.read(item)).hexdigest()})
                continue
            path = PurePosixPath(item.filename)
            if item.is_dir():
                continue
            if (len(path.parts) != 2 or path.parts[0] != 'results' or
                    path.name not in (SAFE_FILES | reports) or item.filename in seen or
                    (item.external_attr >> 16) & 0o170000 == 0o120000):
                raise ValueError('POSSIBLE_MARKET_EVIDENCE_OR_UNKNOWN_ARTIFACT_FILE')
            seen.add(item.filename)
            data = archive.read(item)
            # The actual Dec1 archive has a preserved TWSE HTML error response
            # under its .json source filename. This is premarket source evidence,
            # not a malformed/missing price snapshot. Retain that distinction.
            html_error=(path.name.startswith('universe_status_') and
                        data.lstrip().lower().startswith((b'<!doctype html',b'<html')))
            values = [{}] if html_error else ([json.loads(line) for line in data.splitlines()] if path.suffix == '.jsonl' else [json.loads(data)])
            if not values or not all(isinstance(value, (dict, list)) for value in values):
                raise ValueError('MALFORMED_PREMARKET_EVIDENCE')
            inventory.append({'path': item.filename, 'size': len(data),
                              'format':'HTML_PREMARKET_SOURCE_ERROR' if html_error else 'JSON',
                              'sha256': hashlib.sha256(data).hexdigest()})
    if not inventory:
        raise ValueError('EMPTY_ARTIFACT')
    return {'no_market_files': True, 'sha256': hashlib.sha256(raw).hexdigest(), 'files': inventory}


def verify_artifact(raw, artifact, owner, run=None):
    if (str((artifact.get('workflow_run') or {}).get('id')) != str(owner) or
            artifact.get('name') != 'mis-probe-'+str(owner) or artifact.get('expired') is not False or
            type(artifact.get('size_in_bytes')) is not int or artifact['size_in_bytes'] != len(raw) or
            artifact.get('digest') != 'sha256:'+hashlib.sha256(raw).hexdigest()):
        raise ValueError('UNVERIFIED_ARTIFACT_BINDING_OR_DIGEST')
    if run is not None:
        started=instant(run.get('run_started_at'))
        created=instant(artifact.get('created_at'))
        ended=instant(run.get('updated_at'))
        if (not started or not created or not ended or not started <= created <= ended or
                (artifact.get('workflow_run') or {}).get('head_sha')!=run.get('head_sha') or
                type(run.get('run_attempt')) is not int or run['run_attempt']<1):
            raise ValueError('ARTIFACT_NOT_BOUND_TO_LATEST_RUN_ATTEMPT')
    day = started.date().isoformat() if run is not None else None
    return inspect_archive(raw, owner, day)
