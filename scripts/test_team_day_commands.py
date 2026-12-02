import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import command_runner
import team_day_control


class TeamDayCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.relative = 'artifacts/general-1/work/night-control.json'
        self.path = self.root / self.relative
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({'plan_id': 'general-1', 'schedule_steps': [
            {'id': 'market_research', 'kind': 'work', 'status': 'pending',
             'due_at': '2026-12-02T10:00:00+09:00', 'until': '2026-12-02T13:00:00+09:00'}]}))
        for obj, name, value in [(command_runner, 'ROOT', self.root),
                                 (command_runner, 'RUN_LOG', self.root / 'runs.jsonl'),
                                 (team_day_control, 'plan_directory', lambda *a, **k: self.root / 'state')]:
            mock = patch.object(obj, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def plan(self, name, args, operation='operation-1'):
        return {'version': 1, 'intent_id': 'general-1', 'judgment': {},
                'commands': [{'command_id': operation, 'name': name, 'args': args}]}

    def accepted(self, revision=None):
        return self.plan('teamday.step', {'manifest': self.relative, 'event': {
            'step_id': 'market_research', 'expected_revision': revision or hashlib.sha256(self.path.read_bytes()).hexdigest(),
            'event': 'accepted', 'handoff_id': 'receipt-1', 'observed_at': '2026-12-02T10:00:00+09:00',
            'evidence': 'existing native acceptance receipt', 'next_action': '첫 실제 검색 확인'}})

    def test_inspect_and_semantic_dry_run_do_not_write(self):
        before = self.path.read_bytes()
        result = command_runner.run(self.plan('teamday.control', {'manifest': self.relative, 'action': 'inspect'}), False)
        self.assertEqual(result['status'], 'pass')
        self.assertEqual(result['results'][0]['work_status'], 'pending')
        self.assertEqual(command_runner.run(self.accepted(), False)['status'], 'pass')
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.root / 'runs.jsonl').exists())

    def test_acceptance_replay_keeps_pending_and_one_transition(self):
        plan = self.accepted()
        self.assertEqual(command_runner.run(plan, True)['status'], 'pass')
        current = self.path.read_bytes()
        self.assertEqual(command_runner.run(plan, True)['status'], 'pass')
        self.assertEqual(self.path.read_bytes(), current)
        stage = json.loads(current)['schedule_steps'][0]
        self.assertEqual(stage['status'], 'pending')
        self.assertNotIn('run_id', stage)

    def test_status_reads_controller_without_apply(self):
        request = self.plan('teamday.control', {'manifest': self.relative, 'action': 'status'})
        with patch.object(team_day_control, 'run_control', return_value={'results': []}) as read:
            result = command_runner.run(request, False)
        self.assertEqual(result['results'][0]['command_status'], 'succeeded')
        read.assert_called_once_with(self.path, 'status', apply=False)
        self.assertFalse((self.root / 'runs.jsonl').exists())

    def test_revision_conflict_can_retry_same_meaning_after_fresh_read(self):
        failed = command_runner.run(self.accepted('0' * 64), True)
        self.assertEqual(failed['status'], 'fail')
        self.assertEqual(failed['results'][0]['reason'], 'revision_conflict')
        self.assertEqual(command_runner.run(self.accepted(), True)['status'], 'pass')

    def test_malformed_event_and_cross_plan_target_are_rejected(self):
        malformed = self.accepted()
        malformed['commands'][0]['args']['event']['event'] = 'in_progress'
        self.assertEqual(command_runner.run(malformed, True)['status'], 'rejected')
        cross = self.plan('teamday.control', {'manifest': '../outside.json', 'action': 'inspect'})
        self.assertEqual(command_runner.run(cross, True)['status'], 'rejected')

    def test_checkpoint_cannot_change_unrelated_job(self):
        request = self.plan('teamday.checkpoint', {'manifest': self.relative, 'job_id': 'unrelated-job'})
        self.assertEqual(command_runner.run(request, True)['status'], 'rejected')

    def test_uncertain_checkpoint_write_is_not_reported_as_rejected(self):
        request = self.plan('teamday.checkpoint', {'manifest': self.relative,
            'job_id': '82bca5ad-0b2e-4a31-a0c1-3dd24f23add4'})
        with patch('team_day_checkpoint.checkpoint', side_effect=team_day_control.ControlError('checkpoint_write_unconfirmed')):
            result = command_runner.run(request, True)
        self.assertEqual(result['status'], 'fail')
        self.assertEqual(result['results'][0]['command_status'], 'unconfirmed')

    def test_prepare_refresh_option_reaches_controller_and_preserves_binding_result(self):
        request = self.plan('teamday.control', {'manifest': self.relative, 'action': 'prepare',
                                              'refresh_sessions': True})
        binding = {'agent_id': 'marketing', 'status': 'refreshed',
                   'previous_session_id': 'old', 'session_id': 'current'}
        with patch.object(team_day_control, 'prepare_manifest', return_value={
                'session_bindings': [binding], 'command_status': 'ok',
                'work_status': 'unknown', 'summary': '세션 연결을 확인했습니다.'}) as prepare:
            result = command_runner.run(request, True)
        self.assertEqual(result['status'], 'pass')
        row = result['results'][0]
        self.assertEqual(row['session_bindings'], [binding])
        self.assertEqual(row['command_status'], 'succeeded')
        self.assertEqual(row['work_status'], 'unknown')
        prepare.assert_called_once_with(self.path, apply=True, refresh_sessions=True)

    def test_partial_refresh_is_not_hidden_by_successful_inspect(self):
        for apply in (False, True):
            with self.subTest(apply=apply):
                request = self.plan('teamday.control', {'manifest': self.relative, 'action': 'prepare',
                                                      'refresh_sessions': True}, operation=f'refresh-{apply}')
                with patch.object(team_day_control, 'prepare_manifest', return_value={
                        'session_bindings': [{'agent_id': 'marketing', 'status': 'blocked', 'reason': 'session_busy'}],
                        'command_status': 'partial', 'work_status': 'unknown'}):
                    result = command_runner.run(request, apply)
                self.assertEqual(result['status'], 'fail')
                self.assertEqual(result['results'][0]['command_status'], 'unconfirmed')
                self.assertEqual(result['results'][0]['session_bindings'][0]['reason'], 'session_busy')

    def test_refresh_option_requires_boolean_and_prepare_action(self):
        cases = [('prepare', 'true'), ('prepare', 1), ('prepare', None),
                 ('start', True), ('status', False), ('stop', True), ('inspect', True)]
        with patch.object(team_day_control, 'prepare_manifest') as prepare:
            for action, refresh in cases:
                with self.subTest(action=action, refresh=refresh):
                    result = command_runner.run(self.plan('teamday.control', {
                        'manifest': self.relative, 'action': action, 'refresh_sessions': refresh}), True)
                    self.assertEqual(result['status'], 'rejected')
        prepare.assert_not_called()

    def test_prepare_without_refresh_retains_existing_offline_path(self):
        request = self.plan('teamday.control', {'manifest': self.relative, 'action': 'prepare'})
        with patch.object(team_day_control, 'prepare_manifest', return_value={}) as prepare:
            result = command_runner.run(request, False)
        self.assertEqual(result['status'], 'pass')
        self.assertEqual(result['results'][0]['command_status'], 'dry_run')
        prepare.assert_called_once_with(self.path, apply=False)


if __name__ == '__main__':
    unittest.main()
