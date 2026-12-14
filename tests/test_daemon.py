"""Unit tests for codex_autoswitch.daemon and CLI (100% mocked, zero real side effects)."""

from __future__ import annotations

import io
import json
import logging
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from codex_autoswitch.__main__ import main as cli_main
from codex_autoswitch.cockpit import (
    AccountQuota,
    CockpitAccount,
    CockpitError,
    CodexStatus,
    QuotaWindow,
    SwitchResult,
)
from codex_autoswitch.codex_monitor import LimitEvent, RateLimitSnapshot, ThreadActivity
from codex_autoswitch.config import AppConfig
from codex_autoswitch.daemon import AutoSwitchDaemon
from codex_autoswitch.native_continue import ContinueResult
from codex_autoswitch.state import AlreadyRunningError, SingleInstanceLock, StateStore

THREAD_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _make_quota(account_id: str, hourly: int, weekly: int, status: str = "available") -> AccountQuota:
    return AccountQuota(
        account_id=account_id,
        platform="codex",
        status=status,
        updated_at=1_700_000_000,
        hourly=QuotaWindow(remaining_percent=hourly, reset_at=1_700_018_000, window_minutes=300),
        weekly=QuotaWindow(remaining_percent=weekly, reset_at=1_700_600_000, window_minutes=10080),
        reset_credits_available=1,
    )


class ListLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


class TestAutoSwitchDaemon(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.state_path = self.tmp_path / "state.json"
        self.state = StateStore(self.state_path)

        self.now = 1_700_000_100.0
        self.sleeps: list[float] = []

        self.log_handler = ListLogHandler()
        self.logger = logging.getLogger(f"test_daemon_{id(self)}")
        self.logger.setLevel(logging.DEBUG)
        self.logger.handlers.clear()
        self.logger.addHandler(self.log_handler)
        self.logger.propagate = False

        self.config = AppConfig(
            poll_interval_sec=2.0,
            cooldown_before_switch_sec=10.0,
            cooldown_jitter_sec=4.0,
            min_switch_interval_sec=120.0,
            max_switches_per_hour=3,
            min_candidate_hourly_percent=20,
            min_candidate_weekly_percent=10,
            refresh_top_candidates=2,
            continue_prompt="继续",
            proactive_switch_only_percent=None,
            launch_desktop_on_switch=True,
            state_path=str(self.state_path),
            log_path=str(self.tmp_path / "autoswitch.log"),
        )

        self.acc_a = CockpitAccount(id="codex_a", email="secret_alpha@example.com", plan="plus")
        self.acc_b = CockpitAccount(id="codex_b", email="secret_beta@example.com", plan="plus")
        self.acc_c = CockpitAccount(id="codex_c", email="secret_gamma@example.com", plan="plus")

        self.cockpit = MagicMock()
        self.cockpit.codex_status.return_value = CodexStatus(
            bound_account_id="codex_a",
            instance_id="__default__",
            launch_mode="app",
            running=True,
        )
        self.cockpit.list_accounts.return_value = [self.acc_a, self.acc_b, self.acc_c]
        self.cached_quotas = {
            "codex_a": _make_quota("codex_a", hourly=0, weekly=60),
            "codex_b": _make_quota("codex_b", hourly=85, weekly=90),
            "codex_c": _make_quota("codex_c", hourly=40, weekly=70),
        }
        self.fresh_quotas = {
            "codex_b": _make_quota("codex_b", hourly=80, weekly=90),
            "codex_c": _make_quota("codex_c", hourly=40, weekly=70),
        }

        def fake_get_quota(aid: str, refresh: bool = False) -> AccountQuota:
            return self.fresh_quotas[aid] if refresh else self.cached_quotas[aid]

        self.cockpit.get_quota.side_effect = fake_get_quota
        self.cockpit.switch_account.return_value = SwitchResult(effect="client_started", warnings=[])

        self.monitor = MagicMock()
        self.monitor.find_new_limit_events.return_value = []
        self.monitor.list_recent_user_threads.return_value = []

        self.continuer = MagicMock()
        self.continuer.wait_for_desktop_ready.return_value = True
        self.continuer.continue_thread.return_value = ContinueResult(
            success=True,
            enqueued=True,
            wake_attempts=1,
            drained=True,
            turn_started=True,
            detail="Queue drained & new turn started",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _time_fn(self) -> float:
        return self.now

    def _sleep_fn(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.now += sec

    def _make_daemon(self, config: AppConfig | None = None, doctor_fn=None) -> AutoSwitchDaemon:
        return AutoSwitchDaemon(
            config or self.config,
            cockpit=self.cockpit,
            monitor=self.monitor,
            continuer=self.continuer,
            state=self.state,
            logger=self.logger,
            sleep_fn=self._sleep_fn,
            time_fn=self._time_fn,
            random_fn=lambda lo, hi: (lo + hi) / 2.0,
            get_pids_fn=lambda: {"desktop_pids": [101], "app_server_pids": [202]},
            doctor_fn=doctor_fn or (lambda _cfg: {"ok": True, "checks": [], "accounts": []}),
        )

    def _sample_event(self, turn_id: str = "turn_limit_1") -> LimitEvent:
        return LimitEvent(
            thread_id=THREAD_UUID,
            turn_id=turn_id,
            rollout_path=self.tmp_path / "rollout.jsonl",
            cwd=r"E:\work",
            title="Build Plan B",
            completed_at=self.now + 5.0,
            error_code="usage_limit_exceeded",
            error_message="5h usage limit reached",
        )

    def test_ignores_when_no_new_limit_events_and_records_started_at(self) -> None:
        daemon = self._make_daemon()
        self.assertEqual(daemon.started_at, 1_700_000_100.0)

        res = daemon.run_once(dry_run=False)
        self.assertIsNone(res)
        self.monitor.find_new_limit_events.assert_called_once_with(1_700_000_100.0, set())
        self.cockpit.switch_account.assert_not_called()

    def test_limit_event_full_switch_and_native_continue_masks_emails(self) -> None:
        daemon = self._make_daemon()
        event = self._sample_event()
        self.monitor.find_new_limit_events.return_value = [event]

        res = daemon.run_once(dry_run=False)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["action"], "switched")
        self.assertEqual(res["from_account_id"], "codex_a")
        self.assertEqual(res["to_account_id"], "codex_b")
        self.assertEqual(res["to_email"], "se***@example.com")
        self.assertTrue(res["desktop_ready"])
        self.assertTrue(res["continue_result"]["success"])

        # Cooldown = 10.0 + midpoint(0, 4.0) = 12.0s
        self.assertEqual(self.sleeps, [12.0])
        self.cockpit.switch_account.assert_called_once_with("codex_b", launch=True)
        self.continuer.wait_for_desktop_ready.assert_called_once_with(self.cockpit, "codex_b", {202})
        self.continuer.continue_thread.assert_called_once()
        self.assertTrue(self.state.is_processed(THREAD_UUID, "turn_limit_1"))

        # Verify raw emails NEVER appear in logs
        all_logs = "\n".join(self.log_handler.messages)
        self.assertNotIn("secret_alpha@example.com", all_logs)
        self.assertNotIn("secret_beta@example.com", all_logs)
        self.assertNotIn("secret_gamma@example.com", all_logs)

        # Verify on-demand refresh only ran on top candidates (never codex_a)
        refresh_calls = [
            call.args[0]
            for call in self.cockpit.get_quota.call_args_list
            if call.kwargs.get("refresh") is True
        ]
        self.assertNotIn("codex_a", refresh_calls)
        self.assertIn("codex_b", refresh_calls)

    def test_dry_run_does_not_switch_refresh_sleep_or_mutate_state(self) -> None:
        daemon = self._make_daemon()
        event = self._sample_event()
        self.monitor.find_new_limit_events.return_value = [event]

        res = daemon.run_once(dry_run=True)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["action"], "dry_run_switch")
        self.assertEqual(self.sleeps, [])
        self.cockpit.switch_account.assert_not_called()
        self.assertFalse(self.state.is_processed(THREAD_UUID, "turn_limit_1"))
        # Zero --refresh network calls in dry-run!
        refresh_calls = [
            call for call in self.cockpit.get_quota.call_args_list if call.kwargs.get("refresh") is True
        ]
        self.assertEqual(refresh_calls, [])

    def test_blocked_by_cooldown_and_circuit_breaker_on_consecutive_failures(self) -> None:
        daemon = self._make_daemon()
        # Simulate 3 consecutive switch failures -> circuit breaker opens
        self.cockpit.switch_account.side_effect = CockpitError("ws disconnected")
        for idx in range(3):
            self.monitor.find_new_limit_events.return_value = [self._sample_event(f"turn_fail_{idx}")]
            res = daemon.run_once(dry_run=False)
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res["action"], "switch_failed")

        # 4th event must be blocked by circuit breaker!
        self.monitor.find_new_limit_events.return_value = [self._sample_event("turn_fail_3")]
        blocked = daemon.run_once(dry_run=False)
        self.assertIsNotNone(blocked)
        assert blocked is not None
        self.assertEqual(blocked["action"], "blocked")
        self.assertIn("circuit_breaker", blocked["reason"])

    def test_no_candidate_sets_backoff(self) -> None:
        self.cached_quotas["codex_b"] = _make_quota("codex_b", hourly=5, weekly=90)
        self.cached_quotas["codex_c"] = _make_quota("codex_c", hourly=0, weekly=90)
        self.fresh_quotas["codex_b"] = _make_quota("codex_b", hourly=5, weekly=90)
        self.fresh_quotas["codex_c"] = _make_quota("codex_c", hourly=0, weekly=90)

        daemon = self._make_daemon()
        self.monitor.find_new_limit_events.return_value = [self._sample_event()]

        res1 = daemon.run_once(dry_run=False)
        self.assertEqual(res1["action"], "no_candidate")
        self.cockpit.switch_account.assert_not_called()

        # Immediate next poll backs off without calling cockpit again
        prev_calls = self.cockpit.list_accounts.call_count
        res2 = daemon.run_once(dry_run=False)
        self.assertEqual(res2["action"], "backoff")
        self.assertEqual(self.cockpit.list_accounts.call_count, prev_calls)

    def test_proactive_switch_skips_when_thread_running_and_switches_silently_when_idle(self) -> None:
        cfg = AppConfig(
            cooldown_before_switch_sec=0.0,
            cooldown_jitter_sec=0.0,
            proactive_switch_only_percent=5,
            state_path=str(self.state_path),
            log_path=str(self.tmp_path / "autoswitch.log"),
        )
        daemon = self._make_daemon(config=cfg)

        # Case 1: thread is currently running -> must NOT proactively switch!
        running_thread = ThreadActivity(
            thread_id=THREAD_UUID,
            rollout_path=self.tmp_path / "rollout.jsonl",
            cwd=r"E:\work",
            title="Active",
            updated_at=self.now,
            is_running=True,
            last_turn_id="turn_active",
            rate_limits=RateLimitSnapshot(
                limit_id="codex",
                primary_used_percent=97.0,
                primary_window_minutes=300,
                primary_resets_at=1_700_018_000,
                secondary_used_percent=20.0,
                secondary_window_minutes=10080,
                secondary_resets_at=1_700_600_000,
            ),
        )
        self.monitor.list_recent_user_threads.return_value = [running_thread]
        self.assertIsNone(daemon.run_once(dry_run=False))
        self.cockpit.switch_account.assert_not_called()

        # Case 2: thread is idle, fresh observation, future reset, bound account low -> silently switch WITHOUT continue!
        idle_thread = ThreadActivity(
            thread_id=THREAD_UUID,
            rollout_path=self.tmp_path / "rollout.jsonl",
            cwd=r"E:\work",
            title="Idle",
            updated_at=self.now,
            is_running=False,
            last_turn_id="turn_done",
            rate_limits=RateLimitSnapshot(
                limit_id="codex",
                primary_used_percent=96.0,
                primary_window_minutes=300,
                primary_resets_at=int(self.now + 3600),
                secondary_used_percent=20.0,
                secondary_window_minutes=10080,
                secondary_resets_at=int(self.now + 86400),
                observed_at=self.now + 1.0,
            ),
        )
        self.monitor.list_recent_user_threads.return_value = [idle_thread]
        res = daemon.run_once(dry_run=False)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["action"], "proactive_switch")
        self.assertEqual(res["to_account_id"], "codex_b")
        self.cockpit.switch_account.assert_called_once_with("codex_b", launch=True)
        self.continuer.continue_thread.assert_not_called()

    def test_multi_thread_stale_limit_suppression_and_since_epoch_advances(self) -> None:
        daemon = self._make_daemon()
        thread_b_uuid = "11111111-2222-3333-4444-555555555555"
        ev_a = self._sample_event("turn_a_1")
        ev_b = LimitEvent(
            thread_id=thread_b_uuid,
            turn_id="turn_b_1",
            rollout_path=self.tmp_path / "rollout_b.jsonl",
            cwd=r"E:\work",
            title="Sibling",
            completed_at=self.now + 4.0,
            error_code="usage_limit_exceeded",
            error_message="5h limit",
        )
        self.monitor.find_new_limit_events.return_value = [ev_a, ev_b]

        res = daemon.run_once(dry_run=False)
        self.assertEqual(res["action"], "switched")
        # Both Thread A and sibling Thread B are marked processed!
        self.assertTrue(self.state.is_processed(THREAD_UUID, "turn_a_1"))
        self.assertTrue(self.state.is_processed(thread_b_uuid, "turn_b_1"))
        self.assertIsNotNone(self.state.last_switch_at)

        # Next poll must advance since_epoch to last_switch_at (> started_at) and pass both processed keys.
        self.monitor.find_new_limit_events.reset_mock()
        self.monitor.find_new_limit_events.return_value = []
        self.now += 200.0
        daemon.run_once(dry_run=False)
        called_since, called_keys = self.monitor.find_new_limit_events.call_args.args
        self.assertGreaterEqual(called_since, float(self.state.last_switch_at))
        self.assertIn(f"{THREAD_UUID}:turn_a_1", called_keys)
        self.assertIn(f"{thread_b_uuid}:turn_b_1", called_keys)

    def test_switch_succeeded_but_continue_failed_still_enforces_rate_limits(self) -> None:
        daemon = self._make_daemon()
        self.continuer.continue_thread.return_value = ContinueResult(
            success=False,
            enqueued=True,
            wake_attempts=3,
            drained=False,
            turn_started=False,
            detail="wake timed out",
        )
        self.monitor.find_new_limit_events.return_value = [self._sample_event("turn_1")]

        res1 = daemon.run_once(dry_run=False)
        self.assertEqual(res1["action"], "switched")
        self.assertFalse(res1["continue_result"]["success"])
        # Real switch happened -> last_switch_at updated & min_switch_interval enforced!
        self.assertIsNotNone(self.state.last_switch_at)
        allowed, reason = self.state.can_switch(self.now + 10.0, self.config)
        self.assertFalse(allowed)
        self.assertIn("min_switch_interval", reason)
        # Failure counter also incremented for circuit breaker accounting
        self.assertEqual(self.state.get_summary()["consecutive_failures"], 1)

    def test_launch_false_and_non_started_effect_skips_desktop_ready_wait(self) -> None:
        cfg = AppConfig(
            cooldown_before_switch_sec=0.0,
            cooldown_jitter_sec=0.0,
            launch_desktop_on_switch=False,
            state_path=str(self.state_path),
            log_path=str(self.tmp_path / "autoswitch.log"),
        )
        self.cockpit.switch_account.return_value = SwitchResult(
            effect="client_credentials_applied", warnings=[]
        )
        daemon = self._make_daemon(config=cfg)
        self.monitor.find_new_limit_events.return_value = [self._sample_event("turn_nol")]

        res = daemon.run_once(dry_run=False)
        self.assertEqual(res["action"], "switched")
        self.continuer.wait_for_desktop_ready.assert_not_called()
        self.continuer.continue_thread.assert_called_once()

    def test_proactive_rejects_stale_observed_at_expired_reset_and_healthy_bound_quota(self) -> None:
        cfg = AppConfig(
            cooldown_before_switch_sec=0.0,
            cooldown_jitter_sec=0.0,
            proactive_switch_only_percent=5,
            state_path=str(self.state_path),
            log_path=str(self.tmp_path / "autoswitch.log"),
        )
        daemon = self._make_daemon(config=cfg)

        def make_thread(observed_at, resets_at):
            return ThreadActivity(
                thread_id=THREAD_UUID,
                rollout_path=self.tmp_path / "rollout.jsonl",
                cwd=r"E:\work",
                title="Idle",
                updated_at=self.now,
                is_running=False,
                last_turn_id="turn_x",
                rate_limits=RateLimitSnapshot(
                    limit_id="codex",
                    primary_used_percent=98.0,
                    primary_window_minutes=300,
                    primary_resets_at=resets_at,
                    secondary_used_percent=10.0,
                    secondary_window_minutes=10080,
                    secondary_resets_at=int(self.now + 86400),
                    observed_at=observed_at,
                ),
            )

        # 1. Stale observed_at (before daemon started_at) -> rejected
        self.monitor.list_recent_user_threads.return_value = [
            make_thread(self.now - 50.0, int(self.now + 3600))
        ]
        self.assertIsNone(daemon.run_once(dry_run=False))

        # 2. Expired reset_at (window already reset) -> rejected
        self.monitor.list_recent_user_threads.return_value = [
            make_thread(self.now + 1.0, int(self.now - 10))
        ]
        self.assertIsNone(daemon.run_once(dry_run=False))

        # 3. Fresh rollout snapshot, but currently bound account actually has 80% remaining -> rejected
        self.cached_quotas["codex_a"] = _make_quota("codex_a", hourly=80, weekly=90)
        self.monitor.list_recent_user_threads.return_value = [
            make_thread(self.now + 1.0, int(self.now + 3600))
        ]
        self.assertIsNone(daemon.run_once(dry_run=False))
        self.cockpit.switch_account.assert_not_called()

    def test_proactive_switch_exception_records_failure_and_does_not_mark_done(self) -> None:
        cfg = AppConfig(
            cooldown_before_switch_sec=0.0,
            cooldown_jitter_sec=0.0,
            proactive_switch_only_percent=5,
            state_path=str(self.state_path),
            log_path=str(self.tmp_path / "autoswitch.log"),
        )
        self.cockpit.switch_account.side_effect = CockpitError("rpc failed")
        daemon = self._make_daemon(config=cfg)
        idle_thread = ThreadActivity(
            thread_id=THREAD_UUID,
            rollout_path=self.tmp_path / "rollout.jsonl",
            cwd=r"E:\work",
            title="Idle",
            updated_at=self.now,
            is_running=False,
            last_turn_id="turn_err",
            rate_limits=RateLimitSnapshot(
                limit_id="codex",
                primary_used_percent=97.0,
                primary_window_minutes=300,
                primary_resets_at=int(self.now + 3600),
                secondary_used_percent=20.0,
                secondary_window_minutes=10080,
                secondary_resets_at=int(self.now + 86400),
                observed_at=self.now + 1.0,
            ),
        )
        self.monitor.list_recent_user_threads.return_value = [idle_thread]

        res = daemon.run_once(dry_run=False)
        self.assertEqual(res["action"], "proactive_switch_failed")
        self.assertEqual(self.state.get_summary()["consecutive_failures"], 1)
        self.assertIsNone(self.state.last_switch_at)
        self.assertIsNone(daemon._proactive_last_thread_turn)

    def test_manual_switch_and_continue_options(self) -> None:
        daemon = self._make_daemon()
        # Switch only (--no-continue)
        res = daemon.manual_switch_and_continue(
            thread_id=None,
            target_account_id="codex_c",
            dry_run=False,
            send_continue=False,
        )
        self.assertEqual(res["action"], "manual_switched")
        self.assertEqual(res["to_account_id"], "codex_c")
        self.assertIsNone(res["continue_result"])
        self.continuer.continue_thread.assert_not_called()

        # Dry-run manual switch with explicit thread
        res_dry = daemon.manual_switch_and_continue(
            thread_id=THREAD_UUID,
            target_account_id=None,
            dry_run=True,
            send_continue=True,
        )
        self.assertEqual(res_dry["action"], "dry_run_manual_switch")
        self.assertEqual(res_dry["to_account_id"], "codex_b")
        self.assertEqual(res_dry["thread_id"], THREAD_UUID)

    def test_run_forever_respects_single_instance_lock_and_keyboard_interrupt(self) -> None:
        lock_path = self.state_path.parent / "autoswitch.lock"
        daemon = self._make_daemon()
        with SingleInstanceLock(lock_path):
            with self.assertRaises(AlreadyRunningError):
                daemon.run_forever(dry_run=True)

        # Once unlocked, KeyboardInterrupt exits cleanly
        def stop_after_one(_sec: float) -> None:
            raise KeyboardInterrupt()

        daemon._sleep_fn = stop_after_one
        daemon.run_forever(dry_run=True)
        self.monitor.find_new_limit_events.assert_called_once()

    def test_cli_doctor_and_wake_dry_run_mocked(self) -> None:
        buf = io.StringIO()
        fake_report = {
            "ok": True,
            "checks": [{"name": "cockpit_cli", "ok": True, "detail": "ok"}],
            "cockpit": {"bound_account_id": "codex_a", "running": True},
            "accounts": [],
            "codex": {},
            "recent_threads": [],
            "pids": {"desktop_pids": [], "app_server_pids": []},
        }
        with patch("codex_autoswitch.__main__.run_doctor", return_value=fake_report):
            with redirect_stdout(buf):
                rc = cli_main(["doctor", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ok"])

        buf2 = io.StringIO()
        fake_monitor = MagicMock()
        fake_monitor.list_recent_user_threads.return_value = []
        fake_monitor.has_queued_message.return_value = False
        with (
            patch("codex_autoswitch.__main__.find_codex_cli", return_value=Path(r"C:\Fake\codex.exe")),
            patch("codex_autoswitch.__main__.CodexMonitor", return_value=fake_monitor),
        ):
            with redirect_stdout(buf2):
                rc2 = cli_main(["wake", "--thread", THREAD_UUID, "--dry-run"])
        self.assertEqual(rc2, 0)
        wake_out = json.loads(buf2.getvalue())
        self.assertTrue(wake_out["success"])
        self.assertTrue(wake_out["enqueued"])

    def test_continues_both_simultaneous_limited_threads(self) -> None:
        daemon = self._make_daemon()
        thread_b_uuid = "11111111-2222-3333-4444-555555555555"
        ev_a = self._sample_event("turn_a_1")
        ev_b = LimitEvent(
            thread_id=thread_b_uuid,
            turn_id="turn_b_1",
            rollout_path=self.tmp_path / "rollout_b.jsonl",
            cwd=r"E:\work",
            title="Concurrent Thread B",
            completed_at=self.now + 3.0,
            error_code="usage_limit_exceeded",
            error_message="5h limit",
        )
        # First scan sees both A and B; post-cooldown re-scan returns no additional new events.
        self.monitor.find_new_limit_events.side_effect = [[ev_a, ev_b], []]
        self.monitor.list_recent_user_threads.return_value = []

        res = daemon.run_once(dry_run=False)
        self.assertEqual(res["action"], "switched")
        self.assertEqual(len(res["continued_threads"]), 2)
        self.assertTrue(res["continue_result"]["success"])
        self.assertEqual(self.continuer.continue_thread.call_count, 2)
        # Primary thread uses config.focus_thread_window; secondary thread wakes silently (focus=False).
        first_call = self.continuer.continue_thread.call_args_list[0]
        second_call = self.continuer.continue_thread.call_args_list[1]
        self.assertEqual(first_call.args[0], THREAD_UUID)
        self.assertEqual(first_call.kwargs["focus"], self.config.focus_thread_window)
        self.assertEqual(second_call.args[0], thread_b_uuid)
        self.assertFalse(second_call.kwargs["focus"])

    def test_continues_thread_that_hits_limit_during_cooldown_and_running_thread(self) -> None:
        daemon = self._make_daemon()
        thread_b_uuid = "11111111-2222-3333-4444-555555555555"
        thread_c_uuid = "22222222-3333-4444-5555-666666666666"
        ev_a = self._sample_event("turn_a_1")
        ev_b_late = LimitEvent(
            thread_id=thread_b_uuid,
            turn_id="turn_b_late",
            rollout_path=self.tmp_path / "rollout_b.jsonl",
            cwd=r"E:\work",
            title="Late Cooldown Limit",
            completed_at=self.now + 12.0,
            error_code="usage_limit_exceeded",
            error_message="5h limit",
        )
        running_c = ThreadActivity(
            thread_id=thread_c_uuid,
            rollout_path=self.tmp_path / "rollout_c.jsonl",
            cwd=r"E:\work",
            title="Still Running Thread C",
            updated_at=self.now + 14.0,
            is_running=True,
            last_turn_id="turn_c_running",
        )
        stale_running = ThreadActivity(
            thread_id="33333333-4444-5555-6666-777777777777",
            rollout_path=self.tmp_path / "rollout_stale.jsonl",
            cwd=r"E:\work",
            title="Stale Zombie",
            updated_at=self.now - 500.0,  # > 180s stale -> must be ignored
            is_running=True,
            last_turn_id="turn_stale",
        )
        # First scan sees only A; post-cooldown re-scan sees B.
        self.monitor.find_new_limit_events.side_effect = [[ev_a], [ev_b_late]]
        self.monitor.list_recent_user_threads.return_value = [running_c, stale_running]

        res = daemon.run_once(dry_run=False)
        self.assertEqual(res["action"], "switched")
        continued_ids = [item["thread_id"] for item in res["continued_threads"]]
        self.assertEqual(continued_ids, [THREAD_UUID, thread_b_uuid, thread_c_uuid])
        self.assertTrue(self.state.is_processed(thread_b_uuid, "turn_b_late"))

    def test_continue_all_disabled_only_continues_primary_thread(self) -> None:
        cfg = AppConfig(
            cooldown_before_switch_sec=0.0,
            cooldown_jitter_sec=0.0,
            continue_all_interrupted_threads=False,
        )
        daemon = self._make_daemon(config=cfg)
        thread_b_uuid = "11111111-2222-3333-4444-555555555555"
        ev_a = self._sample_event("turn_a_1")
        ev_b = LimitEvent(
            thread_id=thread_b_uuid,
            turn_id="turn_b_1",
            rollout_path=self.tmp_path / "rollout_b.jsonl",
            cwd=r"E:\work",
            title="Sibling",
            completed_at=self.now + 3.0,
            error_code="usage_limit_exceeded",
            error_message="5h limit",
        )
        self.monitor.find_new_limit_events.side_effect = [[ev_a, ev_b], []]
        res = daemon.run_once(dry_run=False)
        self.assertEqual(res["action"], "switched")
        self.assertEqual(self.continuer.continue_thread.call_count, 1)
        self.assertEqual(self.continuer.continue_thread.call_args.args[0], THREAD_UUID)
        # Sibling is STILL marked processed so it never causes a spurious second switch.
        self.assertTrue(self.state.is_processed(thread_b_uuid, "turn_b_1"))


if __name__ == "__main__":
    unittest.main()
