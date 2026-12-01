#!/usr/bin/env python3
"""Regression tests for the canonical YAML lifecycle and dashboard ledger contract."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def registry(*, notification: bool = False, manifest: str = "") -> str:
    destination = (
        "    notification_channel: telegram\n"
        "    notification_target: 433493318\n"
        if notification
        else ""
    )
    files = f"  files:\n  - {manifest}\n" if manifest else "  files: []\n"
    return (
        "version: 1\n"
        "format: infinity-intents-yaml\n"
        "lanes:\n"
        "  inbox:\n"
        "  - id: work-1\n"
        "    title: 테스트 작업\n"
        "    task_name: 테스트 작업\n"
        "    status: inbox\n"
        "    user_intent: 테스트\n"
        "    desired_outcome: 테스트\n"
        "    out_of_scope: 테스트\n"
        "    success_evidence: 테스트\n"
        + destination
        + "  active: []\n"
        + "  waiting: []\n"
        + "archive:\n"
        + files
    )


def future_day_registry(*, duplicate_day: int | None = None) -> str:
    """The five approved Waiting cards that exposed the heartbeat/parser mismatch."""
    cards = []
    for day in range(2, 7):
        cards.append(
            f"  - id: team-day-plan-2026120{day}\n"
            f"    title: 12월 {day}일 업무\n"
            f"    task_name: 12월 {day}일 업무\n"
            "    status: waiting\n"
            "    waiting_on: agent\n"
            "    waiting_reason: approved_scheduled_start\n"
            "    next_action: 해당 날짜에 SAM이 실행\n"
            + ("    next_action: 덮어쓴 다음 행동\n" if day == duplicate_day else "")
            + "    notification_channel: slack\n"
            "    notification_target: channel:test\n"
            "    user_intent: 승인된 주간 목표\n"
            "    desired_outcome: 당일 산출물\n"
            "    out_of_scope: 승인 범위 밖 작업\n"
            "    success_evidence: 실제 실행과 결과\n"
        )
    return "version: 1\nlanes:\n  waiting:\n" + "".join(cards) + "archive:\n  files: []\n"


class CanonicalYamlContractTests(unittest.TestCase):
    def check(self, content: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "INTENTS.yaml"
            path.write_text(content, encoding="utf-8")
            return subprocess.run(
                ["python3", str(ROOT / "scripts/check_intents_consistency.py"), str(path)],
                text=True,
                capture_output=True,
                check=False,
            )

    def test_open_intent_requires_destination(self) -> None:
        result = self.check(registry())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing terminal notification", result.stderr)

    def test_open_intent_with_destination_passes(self) -> None:
        result = self.check(registry(notification=True))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_archive_manifest_rejects_detail_markdown(self) -> None:
        result = self.check(registry(notification=True, manifest="intents/archive/work-1.md"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a monthly YAML ledger", result.stderr)

    def test_archive_manifest_rejects_undated_yaml(self) -> None:
        result = self.check(registry(notification=True, manifest="intents/archive/undated.yaml"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a monthly YAML ledger", result.stderr)

    def test_archive_manifest_accepts_monthly_yaml(self) -> None:
        result = self.check(registry(notification=True, manifest="intents/archive/2026-10.yaml"))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_five_approved_future_day_cards_pass(self) -> None:
        result = self.check(future_day_registry())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_duplicate_next_action_in_any_future_day_fails(self) -> None:
        for day in range(2, 7):
            with self.subTest(day=day):
                content = future_day_registry(duplicate_day=day)
                result = self.check(content)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("duplicate_yaml_key", result.stderr)
                self.assertIn("next_action", result.stderr)
                duplicate_line = content.splitlines().index("    next_action: 덮어쓴 다음 행동") + 1
                self.assertIn(f"line {duplicate_line}", result.stderr)
                self.assertNotIn("consistency OK", result.stdout)
                self.assertNotIn("Traceback", result.stderr)

    def test_duplicate_nested_approval_fails(self) -> None:
        content = registry(notification=True).replace(
            "    status: inbox\n",
            "    status: inbox\n"
            "    daily_plan:\n"
            "      approval_status: pending\n"
            "      approval_status: approved_day_and_night\n",
        )
        result = self.check(content)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("duplicate_yaml_key", result.stderr)
        self.assertIn("approval_status", result.stderr)

    def test_duplicate_key_diagnostic_omits_source_values(self) -> None:
        result = self.check(
            "version: 1\nlanes: {}\nnext_action: first\nnext_action: PRIVATE42\n"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("duplicate_yaml_key", result.stderr)
        self.assertIn("next_action", result.stderr)
        self.assertIn("line 4", result.stderr)
        self.assertNotIn("PRIVATE42", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_syntax_error_diagnostic_omits_source_values(self) -> None:
        result = self.check("version: 1\nlanes: {}\nnext_action: [PRIVATE42\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("invalid registry YAML", result.stderr)
        self.assertIn("line", result.stderr)
        self.assertNotIn("PRIVATE42", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
