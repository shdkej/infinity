"""Bounded views and revision-checked patches for the existing automation cache."""
import hashlib
import json
import subprocess
from pathlib import Path

from team_day_control import ControlError, atomic_save, call_rpc, target_lock


PATCH_FIELDS = {'slack_cursor', 'slack_cursors', 'handoff_receipts', 'work_watch', 'fingerprint'}
RECEIPT_ROOT = Path.home() / '.local/state/openclaw/team-day/checkpoints'
HANDOFF_FIELDS = ('plan_id', 'task_id', 'request_id', 'message_ts', 'requested_at',
                  'accepted_at', 'started_at', 'next_check_at', 'status', 'reply_ts')


def checkpoint_rpc(method, params):
    if method != 'cron.scratch.set':
        return call_rpc(method, params)
    # Native --file - avoids the OS per-argument limit for large retained notes.
    result = subprocess.run(
        ['openclaw', 'automations', 'scratch', params['id'], '--file', '-',
         '--expected-revision', str(params['expectedRevision']), '--json', '--timeout', '15000'],
        input=params['content'], capture_output=True, text=True, timeout=35)
    if result.returncode:
        # A changed revision cannot distinguish our lost success from another
        # writer. Preserve the prepared receipt until the result is recovered.
        raise ControlError('checkpoint_write_unconfirmed')
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise ControlError('checkpoint_write_unconfirmed') from None


def short(value):
    return value[:256] if isinstance(value, str) else value if isinstance(value, (int, bool)) else None


def merge(current, patch):
    result = dict(current)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = value
    return result


def handoff_summary(receipts):
    """Expose bounded routing metadata, never the retained message/evidence."""
    result, truncated = {}, False
    if not isinstance(receipts, dict):
        return result, truncated
    # The remote follow-up must not disappear behind old coordinator receipts.
    keys = (['genie-remote'] if 'genie-remote' in receipts else [])
    keys.extend(key for key in receipts if key != 'genie-remote')
    for key in keys:
        receipt = receipts[key]
        if not isinstance(receipt, dict):
            continue  # Legacy top-level status/evidence is not a worker receipt.
        if len(result) >= 8 or len(key.encode()) > 80:
            truncated = True
            continue
        item = {}
        for field in HANDOFF_FIELDS:
            if field not in receipt:
                continue
            value = receipt[field]
            if isinstance(value, str):
                encoded = value.encode()
                truncated |= len(encoded) > 256
                item[field] = encoded[:256].decode('utf-8', errors='ignore')
            elif value is None or type(value) is bool or (type(value) is int and -(2**63) <= value < 2**63):
                item[field] = value
        if not item:
            continue
        candidate = {**result, key: item}
        if len(json.dumps(candidate, ensure_ascii=False).encode()) > 6144:
            truncated = True
            continue
        result = candidate
    return result, truncated


def summarize(job_id, revision, raw, current):
    handoffs, handoffs_truncated = handoff_summary(current.get('handoff_receipts'))
    summary = {
        'command_status': 'succeeded', 'work_status': 'unknown',
        'job_id': job_id, 'revision': revision, 'content_bytes': len(raw.encode()),
        'content_sha256': hashlib.sha256(raw.encode()).hexdigest(),
        'slack_cursor': short(current.get('slack_cursor')),
        'slack_cursors': {str(key)[:80]: short(value) for key, value in
                          list((current.get('slack_cursors') or {}).items())[:8]}
                         if isinstance(current.get('slack_cursors'), dict) else {},
        'handoff_receipts': handoffs,
        'summary': '진행 기록을 확인했습니다.',
    }
    if handoffs_truncated:
        summary['handoff_receipts_truncated'] = True
    watch = current.get('work_watch') or {}
    if isinstance(watch, dict):
        summary['work_watch'] = {key: short(watch.get(key)) for key in
                                 ('plan_id', 'phase', 'checked_at', 'fingerprint')}
        workers = watch.get('workers') or {}
        summary['workers'] = {str(key)[:80]: {field: short(value.get(field)) for field in
                                   ('state', 'execution_id', 'progress_version', 'progress_due_at', 'recheck_at',
                                    'remaining_work', 'completion_scope', 'check_act_evidence', 'next_action',
                                    'reason', 'evidence', 'resume_condition', 'wait_kind')}
                              for key, value in list(workers.items())[:8]
                              if isinstance(value, dict)} if isinstance(workers, dict) else {}
    return summary


def checkpoint(args, *, apply=False, rpc=checkpoint_rpc):
    # Technical operation receipts share the controller's private receipt area.
    # A lost reply must not become an old patch replayed over a newer operation.
    if not apply or not args.get('patch'):
        return _checkpoint(args, apply=apply, rpc=rpc)
    identity = str(args.get('job_id', ''))
    directory = RECEIPT_ROOT / hashlib.sha256(identity.encode()).hexdigest()
    operation = str(args.get('operation_id', ''))
    with target_lock(directory, 'checkpoint', True):
        path = directory / (hashlib.sha256(operation.encode()).hexdigest() + '.json')
        if path.is_symlink():
            raise ControlError('checkpoint_receipt_symlink')
        return _checkpoint(args, apply=True, rpc=rpc, receipt_path=path)


def _checkpoint(args, *, apply=False, rpc=checkpoint_rpc, receipt_path=None):
    """Keep full native content in code, never in the model response or logs.

    This uses the supported owner-checked API, never a database/file fallback.
    Unknown fields and historical notes are retained exactly as data.
    """
    job_id = args.get('job_id')
    if not isinstance(job_id, str) or not job_id or len(job_id) > 100:
        raise ControlError('job_id_required')
    patch = args.get('patch', {})
    if not isinstance(patch, dict) or not set(patch) <= PATCH_FIELDS:
        raise ControlError('invalid_checkpoint_patch')
    if len(json.dumps(patch, ensure_ascii=False).encode()) > 16384:
        raise ControlError('checkpoint_patch_too_large')
    if any(value is None for value in patch.values()):
        raise ControlError('checkpoint_delete_not_allowed')
    response = rpc('cron.scratch.get', {'id': job_id})
    revision = response.get('currentRevision')
    scratch = response.get('scratch') or {}
    if type(revision) is not int or revision < 0:
        raise ControlError('checkpoint_revision_missing')
    raw = scratch.get('content', '{}')
    if not isinstance(raw, str):
        raise ControlError('checkpoint_content_invalid')
    try:
        current = json.loads(raw)
    except (ValueError, TypeError):
        raise ControlError('checkpoint_content_invalid') from None
    if not isinstance(current, dict):
        raise ControlError('checkpoint_content_invalid')
    updated = merge(current, patch)
    summary = summarize(job_id, revision, raw, current)
    if not patch:
        return summary
    operation = args.get('operation_id')
    if not isinstance(operation, str) or not operation or len(operation) > 160:
        raise ControlError('operation_id_required')
    digest = hashlib.sha256(json.dumps({'job_id': job_id, 'patch': patch},
                                      sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    local = json.loads(receipt_path.read_text()) if receipt_path and receipt_path.exists() else {}
    if local and local.get('request_sha256') != digest:
        raise ControlError('operation_conflict')
    previous = current.get('checkpoint_receipt') or {}
    if previous.get('operation_id') == operation:
        if previous.get('request_sha256') != digest:
            raise ControlError('operation_conflict')
        if receipt_path:
            atomic_save(receipt_path, {'request_sha256': digest, 'state': 'committed', 'revision': revision})
        return {**summary, 'command_status': 'noop', 'replayed': True}
    if local.get('state') == 'committed':
        return {**summary, 'command_status': 'noop', 'replayed': True,
                'summary': '이전에 저장한 요청의 영수증을 회수했습니다.'}
    if local.get('state') == 'prepared' and revision != local.get('before_revision'):
        return {**summary, 'command_status': 'unconfirmed', 'reason': 'later_checkpoint_after_unknown_write',
                'summary': '후속 기록이 있어 이전 요청을 다시 저장하지 않았습니다. 기존 영수증 확인이 필요합니다.'}
    expected = args.get('expected_revision')
    if type(expected) is not int or expected != revision:
        return {**summary, 'command_status': 'conflict', 'reason': 'revision_conflict',
                'retryable': True, 'summary': '다른 점검이 기록을 갱신했습니다. 최신 상태를 다시 확인해야 합니다.'}
    if not apply:
        return {**summary, 'command_status': 'dry_run', 'changed_fields': sorted(patch)}
    updated['checkpoint_receipt'] = {'operation_id': operation, 'request_sha256': digest}
    content = json.dumps(updated, ensure_ascii=False, separators=(',', ':'))
    maximum = response.get('maxBytes')
    if type(maximum) is not int or len(content.encode()) > maximum:
        raise ControlError('checkpoint_capacity_exceeded')
    atomic_save(receipt_path, {'request_sha256': digest, 'state': 'prepared', 'before_revision': revision})
    result = rpc('cron.scratch.set', {'id': job_id, 'content': content, 'expectedRevision': revision})
    if result.get('ok') is not True:
        atomic_save(receipt_path, {'request_sha256': digest, 'state': 'not_applied', 'before_revision': revision})
        return {**summary, 'command_status': 'conflict', 'reason': 'revision_conflict',
                'revision': result.get('currentRevision'), 'retryable': True,
                'summary': '진행 기록이 바뀌어 저장하지 않았습니다. 최신 상태를 다시 확인해야 합니다.'}
    atomic_save(receipt_path, {'request_sha256': digest, 'state': 'committed', 'revision': result.get('currentRevision')})
    return {**summarize(job_id, result.get('currentRevision'), content, updated),
            'changed_fields': sorted(patch),
            'summary': '진행 기록을 저장했습니다.'}
