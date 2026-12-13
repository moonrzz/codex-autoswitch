"""Unit tests for codex_autoswitch.native_continue (100% mocked, zero real side effects)."""

from __future__ import annotations

import logging
import subprocess
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from codex_autoswitch.cockpit import CockpitError, CodexStatus
from codex_autoswitch.config import AppConfig
from codex_autoswitch.native_continue import (
    ContinueResult,
    NativeContinuer,
    validate_thread_uuid,
)

VALID_UUID = "12345678-1234-5678-1234-567812345678"


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.now += max(0.0, sec)


def _silent_logger() -> logging.Logger:
    logger = logging.getLogger("test_native_continue")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    return logger


class TestValidateThreadUuid(unittest.TestCase):
    def test_accepts_canonical_uuid_and_lowercases(self) -> None:
        self.assertEqual(validate_thread_uuid(VALID_UUID.upper()), VALID_UUID)

    def test_rejects_malformed_or_uri_unsafe_strings(self) -> None:
        bad_values = [
            "",
            "not-a-uuid",
            f" {VALID_UUID}",
            f"{VALID_UUID} ",
            f"{VALID_UUID}?foo=1",
            f"{VALID_UUID}#frag",
            f"{VALID_UUID}/extra",
            VALID_UUID.replace("-", ""),
        ]
        for bad in bad_values:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_thread_uuid(bad)


class TestNativeContinuer(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.monitor = MagicMock()
        self.monitor.codex_home = Path(r"C:\CustomCodexHome")
        self.monitor.has_queued_message.return_value = False
        self.monitor.count_queued_items.return_value = 1
        self.monitor.has_turn_started_after.return_value = False

        self.config = AppConfig(
            continue_prompt="继续",
            post_switch_settle_sec=5.0,
            desktop_ready_timeout_sec=10.0,
            wake_retries=3,
            wake_retry_interval_sec=4.0,
            queue_drain_timeout_sec=20.0,
            focus_thread_window=False,
        )
        self.opened_uris: list[str] = []
        self.commands: list[list[str]] = []
        self.envs: list[dict[str, str] | None] = []

    def _make_continuer(
        self,
        *,
        cmd_returncode: int = 0,
        cmd_stderr: str = "",
        pids_seq: list[dict[str, list[int]]] | None = None,
    ) -> NativeContinuer:
        def fake_run(cmd, env=None):
            self.commands.append(list(cmd))
            self.envs.append(dict(env) if env is not None else None)
            return subprocess.CompletedProcess(
                args=list(cmd),
                returncode=cmd_returncode,
                stdout="",
                stderr=cmd_stderr,
            )

        pid_iter = iter(pids_seq or [{"desktop_pids": [100], "app_server_pids": [200]}])
        last_pids = {"desktop_pids": [100], "app_server_pids": [200]}

        def fake_pids():
            nonlocal last_pids
            try:
                last_pids = next(pid_iter)
            except StopIteration:
                pass
            return last_pids

        return NativeContinuer(
            codex_cli=Path(r"C:\Fake\codex.exe"),
            monitor=self.monitor,
            config=self.config,
            logger=_silent_logger(),
            run_cmd=fake_run,
            open_uri=self.opened_uris.append,
            sleep_fn=self.clock.sleep,
            time_fn=self.clock.time,
            get_pids_fn=fake_pids,
        )

    def test_enqueue_skips_if_already_queued(self) -> None:
        self.monitor.has_queued_message.return_value = True
        cont = self._make_continuer()

        ok = cont.enqueue_continue(VALID_UUID)
        self.assertTrue(ok)
        self.assertEqual(self.commands, [])

    def test_enqueue_runs_codex_queue_without_resume_and_confirms_sqlite(self) -> None:
        # First call (dedup check) -> False; second call (post-enqueue verify) -> True.
        self.monitor.has_queued_message.side_effect = [False, True]
        cont = self._make_continuer(cmd_returncode=0)

        ok = cont.enqueue_continue(VALID_UUID)
        self.assertTrue(ok)
        self.assertEqual(len(self.commands), 1)
        cmd = self.commands[0]
        self.assertEqual(
            cmd,
            [r"C:\Fake\codex.exe", "queue", "--thread", VALID_UUID, "--message", "继续"],
        )
        self.assertNotIn("--resume", cmd)

    def test_enqueue_fails_on_nonzero_exit_code(self) -> None:
        cont = self._make_continuer(cmd_returncode=2, cmd_stderr="database locked")
        self.assertFalse(cont.enqueue_continue(VALID_UUID))

    def test_enqueue_fails_when_item_not_observed_in_queue_sqlite(self) -> None:
        self.monitor.has_queued_message.side_effect = [False, False]
        self.monitor.count_queued_items.return_value = 0
        cont = self._make_continuer(cmd_returncode=0)
        self.assertFalse(cont.enqueue_continue(VALID_UUID))

    def test_enqueue_dry_run_never_spawns_subprocess(self) -> None:
        cont = self._make_continuer()
        self.assertTrue(cont.enqueue_continue(VALID_UUID, dry_run=True))
        self.assertEqual(self.commands, [])

    def test_trigger_wake_uri_exact_format_and_optional_focus(self) -> None:
        cont = self._make_continuer()
        cont.trigger_wake_uri(VALID_UUID, focus=False, dry_run=False)
        self.assertEqual(self.opened_uris, [f"codex://threads/wake/{VALID_UUID}"])

        self.opened_uris.clear()
        cont.trigger_wake_uri(VALID_UUID, focus=True, dry_run=False)
        self.assertEqual(
            self.opened_uris,
            [f"codex://threads/wake/{VALID_UUID}", f"codex://threads/{VALID_UUID}"],
        )

    def test_trigger_wake_uri_dry_run_does_not_open(self) -> None:
        cont = self._make_continuer()
        cont.trigger_wake_uri(VALID_UUID, focus=True, dry_run=True)
        self.assertEqual(self.opened_uris, [])

    def test_wait_for_desktop_ready_waits_for_new_pid_and_settle(self) -> None:
        cockpit = MagicMock()
        cockpit.codex_status.side_effect = [
            CockpitError("restarting"),
            CodexStatus(bound_account_id="acc_old", instance_id="__default__", launch_mode="app", running=True),
            CodexStatus(bound_account_id="acc_new", instance_id="__default__", launch_mode="app", running=True),
            CodexStatus(bound_account_id="acc_new", instance_id="__default__", launch_mode="app", running=True),
        ]
        cont = self._make_continuer(
            pids_seq=[
                {"desktop_pids": [10], "app_server_pids": [1001]},
                {"desktop_pids": [10], "app_server_pids": [1001]},
                {"desktop_pids": [10], "app_server_pids": [1001]},  # old pid still there
                {"desktop_pids": [20], "app_server_pids": [2002]},  # fresh pid arrived!
            ]
        )

        ready = cont.wait_for_desktop_ready(cockpit, "acc_new", old_app_server_pids={1001})
        self.assertTrue(ready)
        # Last sleep must be post_switch_settle_sec (5.0)
        self.assertEqual(self.clock.sleeps[-1], 5.0)

    def test_wait_for_desktop_ready_when_previously_closed(self) -> None:
        cockpit = MagicMock()
        cockpit.codex_status.return_value = CodexStatus(
            bound_account_id="acc_new", instance_id="__default__", launch_mode="app", running=True
        )
        cont = self._make_continuer(
            pids_seq=[
                {"desktop_pids": [], "app_server_pids": []},
                {"desktop_pids": [99], "app_server_pids": [5005]},
            ]
        )

        ready = cont.wait_for_desktop_ready(cockpit, "acc_new", old_app_server_pids=set())
        self.assertTrue(ready)
        self.assertEqual(self.clock.sleeps[-1], 5.0)

    def test_wait_for_desktop_ready_times_out(self) -> None:
        cockpit = MagicMock()
        cockpit.codex_status.return_value = CodexStatus(
            bound_account_id="acc_old", instance_id="__default__", launch_mode="app", running=False
        )
        cont = self._make_continuer(pids_seq=[{"desktop_pids": [], "app_server_pids": []}])

        ready = cont.wait_for_desktop_ready(cockpit, "acc_new", old_app_server_pids={1001})
        self.assertFalse(ready)

    def test_continue_thread_succeeds_when_queue_drains(self) -> None:
        self.monitor.has_queued_message.side_effect = [False, True]
        self.monitor.count_queued_items.side_effect = [1, 0]
        cont = self._make_continuer()

        res = cont.continue_thread(
            VALID_UUID,
            rollout_path=Path(r"C:\Fake\rollout.jsonl"),
            previous_turn_id="turn_1",
            since_epoch=999.0,
            dry_run=False,
        )
        self.assertIsInstance(res, ContinueResult)
        self.assertTrue(res.success)
        self.assertTrue(res.enqueued)
        self.assertTrue(res.drained)
        self.assertEqual(res.wake_attempts, 1)
        self.assertEqual(self.opened_uris, [f"codex://threads/wake/{VALID_UUID}"])

    def test_continue_thread_succeeds_on_retry_via_turn_started(self) -> None:
        self.monitor.has_queued_message.side_effect = [False, True]
        self.monitor.count_queued_items.return_value = 1
        # Turn starts on attempt 2
        self.monitor.has_turn_started_after.side_effect = [False, False, False, False, False, True]
        cont = self._make_continuer()

        res = cont.continue_thread(
            VALID_UUID,
            rollout_path=Path(r"C:\Fake\rollout.jsonl"),
            previous_turn_id="turn_1",
            since_epoch=999.0,
            dry_run=False,
        )
        self.assertTrue(res.success)
        self.assertTrue(res.turn_started)
        self.assertEqual(res.wake_attempts, 2)
        self.assertEqual(len(self.opened_uris), 2)

    def test_continue_thread_fails_after_exhausting_retries(self) -> None:
        self.monitor.has_queued_message.side_effect = [False, True]
        self.monitor.count_queued_items.return_value = 1
        self.monitor.has_turn_started_after.return_value = False
        cont = self._make_continuer()

        res = cont.continue_thread(
            VALID_UUID,
            rollout_path=Path(r"C:\Fake\rollout.jsonl"),
            previous_turn_id="turn_1",
            since_epoch=999.0,
            dry_run=False,
        )
        self.assertFalse(res.success)
        self.assertTrue(res.enqueued)
        self.assertFalse(res.drained)
        self.assertFalse(res.turn_started)
        self.assertEqual(res.wake_attempts, 3)
        self.assertEqual(len(self.opened_uris), 3)

    def test_continue_thread_dry_run_simulates_without_side_effects(self) -> None:
        cont = self._make_continuer()
        res = cont.continue_thread(
            VALID_UUID,
            rollout_path=None,
            previous_turn_id=None,
            since_epoch=999.0,
            dry_run=True,
        )
        self.assertTrue(res.success)
        self.assertTrue(res.enqueued)
        self.assertEqual(res.wake_attempts, 1)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.opened_uris, [])

    def test_enqueue_forwards_codex_home_env(self) -> None:
        self.monitor.has_queued_message.side_effect = [False, True]
        cont = self._make_continuer(cmd_returncode=0)

        self.assertTrue(cont.enqueue_continue(VALID_UUID))
        self.assertEqual(len(self.envs), 1)
        self.assertIsNotNone(self.envs[0])
        assert self.envs[0] is not None
        self.assertEqual(self.envs[0].get("CODEX_HOME"), str(Path(r"C:\CustomCodexHome")))

    def test_continue_thread_sqlite_busy_none_does_not_false_drain(self) -> None:
        self.monitor.has_queued_message.side_effect = [False, True]
        # None represents SQLITE_BUSY / transient read error; must NOT be treated as drained!
        self.monitor.count_queued_items.side_effect = [None, None, None, None, None, 0]
        cont = self._make_continuer()

        res = cont.continue_thread(
            VALID_UUID,
            rollout_path=None,
            previous_turn_id="turn_1",
            since_epoch=999.0,
            dry_run=False,
        )
        self.assertTrue(res.success)
        self.assertTrue(res.drained)
        # First attempt saw None throughout its 4s window (5 polls), so attempt 2 saw 0.
        self.assertEqual(res.wake_attempts, 2)
        self.assertEqual(len(self.opened_uris), 2)

    def test_continue_thread_enforces_queue_drain_timeout_cap(self) -> None:
        self.config.wake_retries = 5
        self.config.wake_retry_interval_sec = 4.0
        self.config.queue_drain_timeout_sec = 5.0
        self.monitor.has_queued_message.side_effect = [False, True]
        self.monitor.count_queued_items.return_value = 1
        cont = self._make_continuer()

        start_time = self.clock.now
        res = cont.continue_thread(
            VALID_UUID,
            rollout_path=None,
            previous_turn_id="turn_1",
            since_epoch=999.0,
            dry_run=False,
        )
        self.assertFalse(res.success)
        # Capped at 5.0s -> only 2 wake attempts fit instead of all 5 (20s).
        self.assertLessEqual(self.clock.now - start_time, 5.001)
        self.assertEqual(res.wake_attempts, 2)

    def test_enqueue_recovers_from_msix_update_file_not_found(self) -> None:
        old_cli = Path(r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1209.2770.0_x64\app\resources\codex.exe")
        new_cli = Path(r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1209.5187.0_x64\app\resources\codex.exe")
        self.monitor.has_queued_message.side_effect = [False, True]
        calls: list[list[str]] = []

        def fake_run(cmd, env=None):
            calls.append(list(cmd))
            if Path(cmd[0]) == old_cli:
                raise FileNotFoundError(2, "系统找不到指定的文件。", str(old_cli))
            return subprocess.CompletedProcess(args=list(cmd), returncode=0, stdout="", stderr="")

        cont = NativeContinuer(
            codex_cli=old_cli,
            monitor=self.monitor,
            config=self.config,
            logger=_silent_logger(),
            run_cmd=fake_run,
            open_uri=self.opened_uris.append,
            sleep_fn=self.clock.sleep,
            time_fn=self.clock.time,
            codex_cli_resolver=lambda _override: new_cli,
        )

        ok = cont.enqueue_continue(VALID_UUID)
        self.assertTrue(ok)
        self.assertEqual(cont.codex_cli, new_cli)
        self.assertEqual(len(calls), 2)
        self.assertEqual(Path(calls[0][0]), old_cli)
        self.assertEqual(Path(calls[1][0]), new_cli)

    def test_trigger_wake_uri_with_focus_waits_briefly_between_uris(self) -> None:
        cont = self._make_continuer()
        cont.trigger_wake_uri(VALID_UUID, focus=True, dry_run=False)
        self.assertEqual(
            self.opened_uris,
            [f"codex://threads/wake/{VALID_UUID}", f"codex://threads/{VALID_UUID}"],
        )
        self.assertIn(0.6, self.clock.sleeps)


if __name__ == "__main__":
    unittest.main()
