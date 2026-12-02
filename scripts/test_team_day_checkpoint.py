import copy
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import team_day_checkpoint
from team_day_checkpoint import checkpoint
from team_day_control import ControlError


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = patch.object(team_day_checkpoint, 'RECEIPT_ROOT', Path(self.temp.name))
        root.start()
        self.addCleanup(root.stop)
        self.content = {'notes': '이전 근거' * 20000, 'unknown_receipt': {'id': 'preserve'},
                        'slack_cursor': '123.45', 'work_watch': {'workers': {'pio': {'state': 'working'}}}}
        self.revision = 7
        self.writes = []
        self.args = {'job_id': 'existing-job', 'operation_id': 'check-1', 'expected_revision': 7,
                     'patch': {'work_watch': {'checked_at': '2026-12-02T13:00:00+09:00'}}}

    def rpc(self, method, params):
        if method.endswith('.get'):
            return {'currentRevision': self.revision, 'maxBytes': 1000000,
                    'scratch': {'content': json.dumps(self.content, ensure_ascii=False)}}
        self.assertEqual(params['expectedRevision'], self.revision)
        self.writes.append(params)
        self.content = json.loads(params['content'])
        self.revision += 1
        return {'ok': True, 'currentRevision': self.revision}

    def test_large_scratch_round_trip_preserves_history_without_exposing_it(self):
        before = copy.deepcopy(self.content)
        result = checkpoint(self.args, apply=True, rpc=self.rpc)
        self.assertEqual(self.content['notes'], before['notes'])
        self.assertEqual(self.content['unknown_receipt'], before['unknown_receipt'])
        self.assertEqual(self.content['work_watch']['workers'], before['work_watch']['workers'])
        self.assertLess(len(json.dumps(result)), 2000)
        self.assertNotIn('notes', result)
        self.assertEqual(result['revision'], 8)
        self.assertEqual(result['work_watch']['checked_at'], self.args['patch']['work_watch']['checked_at'])
        self.assertEqual(result['content_sha256'], hashlib.sha256(self.writes[-1]['content'].encode()).hexdigest())

    def test_lost_write_response_is_recovered_without_second_write(self):
        def lost(method, params):
            result = self.rpc(method, params)
            if method.endswith('.set'):
                raise ControlError('rpc_unconfirmed')
            return result
        with self.assertRaises(ControlError):
            checkpoint(self.args, apply=True, rpc=lost)
        result = checkpoint(self.args, apply=True, rpc=self.rpc)
        self.assertTrue(result['replayed'])
        self.assertEqual(len(self.writes), 1)
        with self.assertRaisesRegex(ControlError, 'operation_conflict'):
            checkpoint({**self.args, 'patch': {'slack_cursor': '999.0'}}, apply=True, rpc=self.rpc)

    def test_stale_revision_and_dry_run_do_not_write(self):
        result = checkpoint({**self.args, 'expected_revision': 6}, apply=True, rpc=self.rpc)
        self.assertEqual(result['command_status'], 'conflict')
        self.assertTrue(result['retryable'])
        self.assertEqual(checkpoint(self.args, rpc=self.rpc)['command_status'], 'dry_run')
        self.assertEqual(self.writes, [])

    def test_lost_response_then_newer_operation_never_rolls_cursor_back(self):
        first = {**self.args, 'patch': {'slack_cursor': '100'}}
        def lost(method, params):
            result = self.rpc(method, params)
            if method.endswith('.set'):
                raise ControlError('rpc_unconfirmed')
            return result
        with self.assertRaises(ControlError):
            checkpoint(first, apply=True, rpc=lost)
        checkpoint({**self.args, 'operation_id': 'check-2', 'expected_revision': 8,
                    'patch': {'slack_cursor': '200'}}, apply=True, rpc=self.rpc)
        result = checkpoint({**first, 'expected_revision': 9}, apply=True, rpc=self.rpc)
        self.assertEqual(result['command_status'], 'unconfirmed')
        self.assertEqual(self.content['slack_cursor'], '200')
        self.assertEqual(len(self.writes), 2)

    def test_completed_old_operation_after_newer_one_reuses_receipt(self):
        first = {**self.args, 'patch': {'slack_cursor': '100'}}
        checkpoint(first, apply=True, rpc=self.rpc)
        checkpoint({**self.args, 'operation_id': 'check-2', 'expected_revision': 8,
                    'patch': {'slack_cursor': '200'}}, apply=True, rpc=self.rpc)
        self.assertTrue(checkpoint({**first, 'expected_revision': 9}, apply=True, rpc=self.rpc)['replayed'])
        self.assertEqual(self.content['slack_cursor'], '200')
        self.assertEqual(len(self.writes), 2)

    def test_native_conflict_is_not_reported_as_saved(self):
        def conflict(method, params):
            return self.rpc(method, params) if method.endswith('.get') else {'ok': False, 'currentRevision': 8}
        self.assertEqual(checkpoint(self.args, apply=True, rpc=conflict)['command_status'], 'conflict')

    def test_native_cli_failure_never_guesses_revision_conflict(self):
        with patch.object(team_day_checkpoint.subprocess, 'run', return_value=SimpleNamespace(returncode=1)), \
             patch.object(team_day_checkpoint, 'call_rpc') as read:
            with self.assertRaisesRegex(ControlError, 'checkpoint_write_unconfirmed'):
                team_day_checkpoint.checkpoint_rpc('cron.scratch.set', {
                    'id': 'existing-job', 'expectedRevision': 7, 'content': '{}'})
            read.assert_not_called()

    def test_invalid_or_truncated_content_is_not_reconstructed(self):
        with self.assertRaisesRegex(ControlError, 'checkpoint_content_invalid'):
            checkpoint(self.args, apply=True, rpc=lambda *_: {'currentRevision': 7, 'scratch': {'content': '{'}})

    def test_notes_cannot_be_overwritten_or_removed(self):
        with self.assertRaisesRegex(ControlError, 'invalid_checkpoint_patch'):
            checkpoint({**self.args, 'patch': {'notes': 'replace'}}, apply=True, rpc=self.rpc)
        self.assertFalse(self.writes)


if __name__ == '__main__':
    unittest.main()
