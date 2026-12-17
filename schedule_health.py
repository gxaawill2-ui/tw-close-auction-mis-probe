"""Read-only interpretation of saved state and GitHub run metadata; no MIS IO."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import candidate_publication
import claim_safety

TZ = ZoneInfo('Asia/Taipei')
WORKFLOW = '.github/workflows/twse-mis-probe.yml'


def run_query(now):
    now = now.astimezone(TZ)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    stamp = lambda value: value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return 'actions/workflows/twse-mis-probe.yml/runs?per_page=100&created='+stamp(start)+'..'+stamp(now)


def instant(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.astimezone(TZ) if parsed.tzinfo else None
    except (AttributeError, TypeError, ValueError):
        return None


def quality(live, published):
    """Monitoring only. Keep final published coverage separate from live research."""
    coverage = (published or {}).get('coverage') or {}
    n, count = ((coverage.get('tradable_universe'), coverage.get('research_calculable'))
                if published else (live.get('universe_count'), live.get('research_calculable_count')))
    valid = type(n) is int and n > 0 and type(count) is int and 0 <= count <= n
    alerts = []
    if valid and count*100 < 95*n:
        alerts.append('LOW_COVERAGE')
    audit = live.get('universe_audit_status')
    if audit and audit != 'OFFICIAL_SOURCES_DATE_CHECKED':
        alerts.append('UNVERIFIED_UNIVERSE')
    snapshots = live.get('snapshots') or {}
    phases = {}
    for name in ('preclose','pre_reference_A','pre_reference_B','pre_reference_C',
                 'close_reference_A','close_reference_B','close_reference_C'):
        row = snapshots.get(name) or {}
        if not row:
            continue
        success, total = row.get('success_count'), row.get('stock_universe_count')
        if type(total) is int and total > 0 and type(success) is int and success*100 < 95*total:
            alerts.append(name+'_LOW_RETURN')
        phases[name] = {key:row.get(key) for key in (
            'success_count','stock_universe_count','missing_count','not_requested_batches',
            'first_request_started_at','last_response_received_at')}
        quality_counts = row.get('reference_quality')
        if isinstance(quality_counts, dict) and type(total) is int and total > 0 and quality_counts and all(
                type(v) is int and v >= 0 for v in quality_counts.values()) and sum(quality_counts.values()) == total:
            eligible = quality_counts.get('eligible_observation', 0)
            phases[name].update(eligible_observations=eligible,
                                stale_observations=quality_counts.get('stale_cache', 0))
            if eligible * 100 < 95 * total:
                alerts.append(name+'_LOW_ELIGIBLE')
        failures = row.get('failure_reasons') or {}
        phases[name].update(hard_timeouts=row.get('hard_timeouts',failures.get('REQUEST_HARD_TIMEOUT')),
                            empty_responses=row.get('empty_responses',failures.get('MIS_EMPTY_BODY')))
    retry = [r.get('status') for r in snapshots.get('targeted_retry_rounds',[])
             if r.get('phase')=='pre_targeted_retry']
    if 'HARD_TIMEOUT' in retry:
        alerts.append('PRE_RETRY_TIMEOUT')
    first = instant((live.get('candidate_publication') or {}).get('initial_published_at')
                    or (live.get('candidate_publication') or {}).get('published_at'))
    if first and first.strftime('%H:%M:%S') > '13:40:00':
        alerts.append('LATE_PUBLICATION')
    return {'basis':'publication' if published else 'live_research',
            'coverage_pct':round(100*count/n,2) if valid else None,
            'unknown':n-count if valid else None,'alerts':alerts,'phases':phases,
            'pre_retry_status':retry,'first_write':first.isoformat() if first else None}


def summarize(now, calendar, live, candidates, runs, owner_run=None):
    """A GitHub Run is a trigger receipt, never proof of MIS/publication success."""
    now = now.astimezone(TZ)
    date = now.date().isoformat()
    live = live if live.get('trade_date') == date else {}
    known_calendar = (calendar.get('year') == now.year and
                      isinstance(calendar.get('closed_dates'), list))
    trading = (now.weekday() < 5 and date not in calendar['closed_dates']) if known_calendar else None
    observed = []
    valid_runs = (isinstance(runs, dict) and isinstance(runs.get('workflow_runs'), list) and
                  type(runs.get('total_count')) is int and runs['total_count'] >= 0)
    if valid_runs:
        for run in runs.get('workflow_runs', []):
            created = instant(run.get('created_at'))
            if (created and created.date().isoformat() == date and created <= now and
                    run.get('path') == WORKFLOW and run.get('head_branch') == 'main' and
                    run.get('event') in ('workflow_dispatch', 'schedule') and
                    run.get('display_title', '').startswith('MIS live /')):
                observed.append({'run_id': str(run['id']), 'created_at': created.isoformat(),
                                 'status': run.get('status'), 'conclusion': run.get('conclusion'),
                                 'event': run['event']})
    observed.sort(key=lambda r: r['created_at'])
    complete_run_list = valid_runs and runs['total_count'] == len(runs['workflow_runs'])
    cutoff = now.replace(hour=13, minute=2, second=0, microsecond=0)
    on_time = any(now.replace(hour=11,minute=47,second=0,microsecond=0) <= instant(r['created_at']) <= cutoff for r in observed)
    trigger = ('RUN_CREATED_BY_1302' if on_time else
               'UNKNOWN_RUN_LOOKUP' if not complete_run_list else
               'WAITING_FOR_1302' if now < cutoff else 'NO_LIVE_RUN_BY_1302')
    publication = 'NOT_PUBLISHED'
    count = None
    if candidates:
        try:
            candidate_publication.validate(candidates, date)
            for key in ('generated_at', 'updated_at', 'published_at'):
                if candidates.get(key):
                    stamp = instant(candidates[key])
                    if not stamp or stamp > now or stamp.date().isoformat() != date:
                        raise ValueError('INVALID_PUBLICATION_TIME')
            if live.get('run_id') and str(live['run_id']) != str(candidates.get('capture_run_id')):
                raise ValueError('CAPTURE_RUN_CONFLICT')
            publication = 'PUBLISHED'
            count = candidates['candidate_count']
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
            publication = 'INVALID_OR_WRONG_DAY_PUBLICATION'
    failed_attempt = (live.get('candidate_publication') or {}).get('status') == 'FAILED'
    overdue = now.strftime('%H:%M:%S') >= '13:40:00'
    if failed_attempt and publication == 'NOT_PUBLISHED':
        publication = 'PUBLICATION_FAILED'
    failed_capture = (str(live.get('status', '')).startswith('failed') or
                      live.get('capture_outcome') == 'CAPTURE_FAILED')
    owner=str(live.get('capture_owner_run_id') or live.get('run_id') or '')
    terminal=claim_safety.terminal_owner(owner_run,owner,now)
    if not terminal:
        terminal=any(claim_safety.terminal_owner(r,owner,now) for r in runs.get('workflow_runs',[]) if isinstance(r,dict)) if valid_runs else False
    orphan=bool(live.get('capture_claimed') and terminal and not claim_safety.market_evidence(live))
    blocked=orphan and any(r['run_id']!=owner for r in observed)
    if trading is False:
        state = 'NONTRADING_DAY'
        trigger = 'NOT_REQUIRED'
    elif trading is None:
        state = 'UNKNOWN_CALENDAR'
    elif orphan:
        state = 'ORPHAN_CLAIM_BLOCKING_BACKUPS' if blocked else 'OWNER_TERMINATED_WITHOUT_CAPTURE'
    elif terminal and live.get('capture_claimed') and publication != 'PUBLISHED':
        state = 'OWNER_TERMINATED_WITH_CAPTURE_EVIDENCE'
    elif failed_capture:
        state = 'CAPTURE_FAILED'
    elif publication in ('PUBLICATION_FAILED', 'INVALID_OR_WRONG_DAY_PUBLICATION'):
        state = publication
    elif publication == 'PUBLISHED':
        state = 'PUBLISHED_ZERO_CANDIDATES' if count == 0 else 'PUBLISHED_CANDIDATES'
    elif live.get('capture_outcome') in ('CAPTURE_SUCCESS', 'CAPTURE_PARTIAL'):
        state = 'PUBLICATION_OVERDUE' if overdue else 'CAPTURE_COMPLETED_PUBLICATION_PENDING'
    elif live.get('preclose_captured') or live.get('reference_progress'):
        state = 'CAPTURE_INCOMPLETE_AFTER_DEADLINE' if overdue else 'CAPTURING'
    elif live.get('status') == 'running':
        state = 'CAPTURE_INCOMPLETE_AFTER_DEADLINE' if now.strftime('%H:%M:%S') >= '13:40:00' else 'RUNNER_ARMED_MIS_PENDING'
    elif any(r['status'] == 'in_progress' for r in observed):
        state = 'WORKFLOW_STARTED_MIS_PENDING'
    elif any(r['status'] in ('queued', 'pending', 'waiting', 'requested') for r in observed):
        state = 'WORKFLOW_QUEUED'
    elif observed:
        state = 'WORKFLOW_FINISHED_WITHOUT_CAPTURE_STATE'
    else:
        state = 'NOT_STARTED' if trigger == 'NO_LIVE_RUN_BY_1302' else trigger
    return {'trade_date': date, 'checked_at': now.isoformat(), 'state': state,
            'is_trading_day': trading, 'trigger_status': trigger,
            'primary_check_deadline': cutoff.isoformat(), 'live_runs': observed,
            'capture_status': live.get('capture_outcome') or live.get('status'),
            'quality':quality(live,candidates if publication=='PUBLISHED' else None),
            'publication_attempt_failed': failed_attempt, 'publication_status': publication, 'candidate_count': count,
            'claim_owner_run_id':owner or None,'owner_terminal_verified':terminal,
            'orphan_claim':orphan,'backup_runs_observed':blocked,
            'mis_requests': 0, 'no_backfill': True,
            'limitations': 'Run creation is not runner start; external HTTP/token status requires provider history. Native health schedule can itself be delayed.'}
