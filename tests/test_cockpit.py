"""Unit tests for cockpit, config, state, and discovery modules (100% offline/mocked)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from codex_autoswitch.cockpit import (
    AccountQuota,
    CockpitAccount,
    CockpitClient,
    CockpitError,
    QuotaWindow,
    mask_email,
    select_best_candidate,
)
from codex_autoswitch.config import AppConfig, load_config, save_default_config
from codex_autoswitch.discovery import (
    _parse_windowsapps_version,
    find_cockpit_cli,
    find_codex_cli,
    resolve_codex_home,
)
from codex_autoswitch.state import AlreadyRunningError, SingleInstanceLock, StateStore


def _make_quota(
    account_id: str,
    hourly: int | None,
    weekly: int | None = 100,
    *,
    status: str = "available",
    credits: int = 0,
    reset_at: int = 1800000000,
) -> AccountQuota:
    return AccountQuota(
        account_id=account_id,
        platform="codex",
        status=status,
        updated_at=1797050000,
        hourly=QuotaWindow(hourly, reset_at, 300) if hourly is not None else None,
        weekly=QuotaWindow(weekly, reset_at + 600000, 10080) if weekly is not None else None,
        reset_credits_available=credits,
    )


class TestMaskEmail(unittest.TestCase):
    def test_masks_emails_safely(self) -> None:
        self.assertEqual(mask_email("alice.dev@example.com"), "al***@example.com")
        self.assertEqual(mask_email("ab@example.com"), "a***@example.com")
        self.assertEqual(mask_email("x@example.com"), "*@example.com")
        self.assertEqual(mask_email(None), "<unknown>")
        self.assertEqual(mask_email("   "), "<unknown>")
        self.assertEqual(mask_email("plainuser"), "pl***")


class TestCockpitClient(unittest.TestCase):
    def _runner_returning(self, stdout: str, returncode: int = 0, stderr: str = ""):
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)

        return fake_run, calls

    def test_doctor_and_status(self) -> None:
        runner, calls = self._runner_returning(
            json.dumps({"connected": True, "protocolVersion": 1, "targets": [{"id": "codex"}]})
        )
        client = CockpitClient(Path("C:/mock/cockpit-cli-bundled.exe"), runner=runner)
        doc = client.doctor()
        self.assertTrue(doc["connected"])
        self.assertEqual(doc["protocolVersion"], 1)
        self.assertEqual(calls[0][1:], ["doctor", "--json"])

        runner2, calls2 = self._runner_returning(
            json.dumps(
                {
                    "boundAccountId": "codex_aaa",
                    "instanceId": "__default__",
                    "launchMode": "app",
                    "running": True,
                }
            )
        )
        client2 = CockpitClient(Path("C:/mock/cockpit-cli-bundled.exe"), runner=runner2)
        st = client2.codex_status()
        self.assertEqual(st.bound_account_id, "codex_aaa")
        self.assertTrue(st.running)
        self.assertEqual(calls2[0][1:], ["account", "codex-status", "--json"])

    def test_list_accounts_and_quota_flags(self) -> None:
        runner, calls = self._runner_returning(
            json.dumps(
                [
                    {
                        "id": "codex_1",
                        "email": "alice@example.com",
                        "name": None,
                        "plan": "plus",
                        "tags": ["primary"],
                    }
                ]
            )
        )
        client = CockpitClient(Path("C:/mock/cockpit-cli-bundled.exe"), runner=runner)
        accounts = client.list_accounts()
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0].id, "codex_1")
        self.assertEqual(accounts[0].masked_email, "al***@example.com")
        self.assertEqual(calls[0][1:], ["account", "list", "codex", "--json"])

        quota_payload = {
            "accountId": "codex_1",
            "platform": "codex",
            "quota": {
                "status": "available",
                "updatedAt": 1797052409,
                "data": {
                    "hourly": {"remainingPercent": 88, "resetAt": 1797070409, "windowMinutes": 300},
                    "weekly": {"remainingPercent": 95, "resetAt": 1797657209, "windowMinutes": 10080},
                    "resetCreditsAvailable": 2,
                },
            },
        }
        q_runner, q_calls = self._runner_returning(json.dumps(quota_payload))
        q_client = CockpitClient(Path("C:/mock/cockpit-cli-bundled.exe"), runner=q_runner)
        q_cached = q_client.get_quota("codex_1", refresh=False)
        q_fresh = q_client.get_quota("codex_1", refresh=True)
        self.assertEqual(q_cached.hourly_remaining, 88)
        self.assertEqual(q_fresh.weekly_remaining, 95)
        self.assertEqual(q_fresh.reset_credits_available, 2)
        self.assertEqual(q_calls[0][1:], ["account", "quota", "codex", "codex_1", "--json"])
        self.assertEqual(q_calls[1][1:], ["account", "quota", "codex", "codex_1", "--refresh", "--json"])

    def test_switch_account_and_error_sanitization(self) -> None:
        runner, calls = self._runner_returning(
            json.dumps({"effect": "client_started", "warnings": []})
        )
        client = CockpitClient(Path("C:/mock/cockpit-cli-bundled.exe"), runner=runner)
        res = client.switch_account("codex_2", launch=True)
        self.assertEqual(res.effect, "client_started")
        self.assertEqual(calls[0][1:], ["account", "switch", "codex", "codex_2", "--launch", "--json"])

        res_no_launch = client.switch_account("codex_2", launch=False)
        self.assertEqual(res_no_launch.effect, "client_started")
        self.assertEqual(calls[1][1:], ["account", "switch", "codex", "codex_2", "--json"])

        err_runner, _ = self._runner_returning(
            "", returncode=1, stderr="Failed for secretuser@example.com"
        )
        err_client = CockpitClient(Path("C:/mock/cockpit-cli-bundled.exe"), runner=err_runner)
        with self.assertRaises(CockpitError) as ctx:
            err_client.doctor()
        self.assertNotIn("secretuser@example.com", str(ctx.exception))
        self.assertIn("se***@example.com", str(ctx.exception))


class TestSelectBestCandidate(unittest.TestCase):
    def setUp(self) -> None:
        self.accounts = [
            CockpitAccount(id="acc_current", email="cur@example.com", plan="plus"),
            CockpitAccount(id="acc_a", email="aaa@example.com", plan="plus"),
            CockpitAccount(id="acc_b", email="bbb@example.com", plan="plus"),
            CockpitAccount(id="acc_c", email="ccc@example.com", plan="plus"),
        ]
        self.config = AppConfig(
            min_candidate_hourly_percent=15,
            min_candidate_weekly_percent=10,
            refresh_top_candidates=2,
        )

    def test_excludes_current_and_ranks_by_quota_and_credits(self) -> None:
        quotas = {
            "acc_current": _make_quota("acc_current", 100, 100, credits=5),
            "acc_a": _make_quota("acc_a", 100, 90, credits=0),
            "acc_b": _make_quota("acc_b", 100, 100, credits=1),
            "acc_c": _make_quota("acc_c", 10, 100, credits=3),  # below hourly threshold
        }
        chosen = select_best_candidate(self.accounts, quotas, "acc_current", self.config)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen[0].id, "acc_b")

    def test_respects_allowed_and_excluded_lists(self) -> None:
        quotas = {
            "acc_a": _make_quota("acc_a", 80, 80),
            "acc_b": _make_quota("acc_b", 100, 100),
            "acc_c": _make_quota("acc_c", 90, 90),
        }
        cfg = AppConfig(allowed_account_ids=["acc_a", "acc_c"], excluded_account_ids=["acc_c"])
        chosen = select_best_candidate(self.accounts, quotas, "acc_current", cfg)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen[0].id, "acc_a")

    def test_refreshes_only_top_n_and_reranks(self) -> None:
        quotas = {
            "acc_a": _make_quota("acc_a", 100, 100, credits=1),
            "acc_b": _make_quota("acc_b", 95, 100, credits=0),
            "acc_c": _make_quota("acc_c", 80, 100, credits=0),
        }
        refreshed_ids: list[str] = []

        def fake_refresh(aid: str) -> AccountQuota:
            refreshed_ids.append(aid)
            if aid == "acc_a":
                # Cached 100%, actually exhausted now!
                return _make_quota("acc_a", 0, 100)
            return _make_quota(aid, 92, 99)

        chosen = select_best_candidate(
            self.accounts, quotas, "acc_current", self.config, refresh_fn=fake_refresh
        )
        self.assertEqual(refreshed_ids, ["acc_a", "acc_b"])
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen[0].id, "acc_b")
        self.assertEqual(chosen[1].hourly_remaining, 92)

    def test_refresh_handles_error_on_first_candidate(self) -> None:
        quotas = {
            "acc_a": _make_quota("acc_a", 100, 100),
            "acc_b": _make_quota("acc_b", 85, 85),
        }

        def fake_refresh(aid: str) -> AccountQuota:
            if aid == "acc_a":
                raise CockpitError("transient error")
            return _make_quota(aid, 85, 85)

        chosen = select_best_candidate(
            self.accounts, quotas, "acc_current", self.config, refresh_fn=fake_refresh
        )
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen[0].id, "acc_b")

    def test_rejects_low_weekly_quota(self) -> None:
        quotas = {
            "acc_a": _make_quota("acc_a", 100, 5),  # weekly < 10%
            "acc_b": _make_quota("acc_b", 50, 50),
        }
        chosen = select_best_candidate(self.accounts, quotas, "acc_current", self.config)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen[0].id, "acc_b")

    def test_prefers_reset_credits_over_higher_quota_when_enabled(self) -> None:
        quotas = {
            "acc_a": _make_quota("acc_a", 100, 100, credits=0),
            "acc_b": _make_quota("acc_b", 60, 50, credits=1),
            "acc_c": _make_quota("acc_c", 10, 100, credits=3),  # below hourly threshold -> still rejected
        }
        chosen = select_best_candidate(self.accounts, quotas, "acc_current", self.config)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen[0].id, "acc_b")

        # Among two eligible accounts that both have reset credits and equal 5h quota,
        # higher reset credits (+2) beats (+1) even with lower weekly %.
        quotas_tie = {
            "acc_a": _make_quota("acc_a", 100, 95, credits=0),
            "acc_b": _make_quota("acc_b", 100, 80, credits=1),
            "acc_c": _make_quota("acc_c", 100, 50, credits=2),
        }
        chosen_tie = select_best_candidate(self.accounts, quotas_tie, "acc_current", self.config)
        self.assertIsNotNone(chosen_tie)
        assert chosen_tie is not None
        self.assertEqual(chosen_tie[0].id, "acc_c")

        # When prefer_reset_credits is disabled, pure 5h -> 7d quota ordering applies.
        cfg_no_prefer = AppConfig(prefer_reset_credits=False)
        chosen_off = select_best_candidate(self.accounts, quotas, "acc_current", cfg_no_prefer)
        self.assertIsNotNone(chosen_off)
        assert chosen_off is not None
        self.assertEqual(chosen_off[0].id, "acc_a")


class TestConfigStateAndDiscovery(unittest.TestCase):
    def test_config_roundtrip_and_unknown_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            save_default_config(cfg_path)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.continue_prompt, "继续")
            self.assertEqual(loaded.max_switches_per_hour, 3)

            # Write custom config with BOM and extra comment key.
            custom = {"_comment": "ignored", "poll_interval_sec": 3.0, "max_switches_per_hour": 5}
            cfg_path.write_text(json.dumps(custom), encoding="utf-8-sig")
            loaded2 = load_config(cfg_path)
            self.assertEqual(loaded2.poll_interval_sec, 3.0)
            self.assertEqual(loaded2.max_switches_per_hour, 5)

    def test_state_store_limits_and_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "state.json"
            store = StateStore(sp)
            cfg = AppConfig(min_switch_interval_sec=180.0, max_switches_per_hour=2)
            t0 = 10000.0

            key = store.make_turn_key("th1", "tu1")
            self.assertFalse(store.is_processed(key))
            store.mark_processed("th1", "tu1", timestamp=t0)
            self.assertTrue(store.is_processed("th1", "tu1"))
            self.assertIn(key, store.processed_keys)

            ok, _ = store.can_switch(t0, cfg)
            self.assertTrue(ok)

            store.record_switch("a", "b", "th1", "tu1", success=True, timestamp=t0)
            ok, reason = store.can_switch(t0 + 60, cfg)
            self.assertFalse(ok)
            self.assertIn("min_switch_interval", reason)

            ok, _ = store.can_switch(t0 + 200, cfg)
            self.assertTrue(ok)

            store.record_switch("b", "c", "th1", "tu2", success=True, timestamp=t0 + 200)
            ok, reason = store.can_switch(t0 + 500, cfg)
            self.assertFalse(ok)
            self.assertIn("max_switches_per_hour", reason)

            # After 1 hour, cap clears.
            ok, _ = store.can_switch(t0 + 4000, cfg)
            self.assertTrue(ok)

            # 3 consecutive failures open circuit breaker.
            for i in range(3):
                store.record_switch(
                    "c", "a", "th1", f"f{i}", success=False, timestamp=t0 + 4000 + i
                )
            ok, reason = store.can_switch(t0 + 4050, cfg)
            self.assertFalse(ok)
            self.assertIn("circuit_breaker_open", reason)

            # Reload from disk preserves state.
            store2 = StateStore(sp)
            self.assertTrue(store2.is_processed("th1", "tu1"))
            summary = store2.get_summary(now=t0 + 4050)
            self.assertEqual(summary["consecutive_failures"], 3)

    def test_state_store_switch_succeeded_with_failed_continue_still_rate_limits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "state.json"
            store = StateStore(sp)
            cfg = AppConfig(min_switch_interval_sec=180.0, max_switches_per_hour=2)
            t0 = 20000.0

            self.assertIsNone(store.last_switch_at)

            # Switch itself failed -> should NOT advance last_switch_at or hourly count.
            store.record_switch(
                "a",
                "b",
                "th1",
                "tu0",
                success=False,
                switch_succeeded=False,
                continue_succeeded=False,
                timestamp=t0,
            )
            self.assertIsNone(store.last_switch_at)
            self.assertEqual(store.get_summary(now=t0 + 1)["switches_last_hour"], 0)
            self.assertEqual(store.get_summary(now=t0 + 1)["consecutive_failures"], 1)

            # Real switch succeeded, but post-switch continue failed -> MUST enforce interval & hourly cap!
            store.record_switch(
                "a",
                "b",
                "th1",
                "tu1",
                success=False,
                switch_succeeded=True,
                continue_succeeded=False,
                timestamp=t0 + 10,
            )
            self.assertEqual(store.last_switch_at, t0 + 10)
            self.assertEqual(store.get_summary(now=t0 + 20)["switches_last_hour"], 1)
            self.assertEqual(store.get_summary(now=t0 + 20)["consecutive_failures"], 2)

            ok, reason = store.can_switch(t0 + 60, cfg)
            self.assertFalse(ok)
            self.assertIn("min_switch_interval", reason)

            # Second real switch (with failed continue) after min_switch_interval -> hits hourly cap & circuit breaker.
            store.record_switch(
                "b",
                "c",
                "th1",
                "tu2",
                success=False,
                switch_succeeded=True,
                continue_succeeded=False,
                timestamp=t0 + 250,
            )
            self.assertEqual(store.last_switch_at, t0 + 250)
            self.assertEqual(store.get_summary(now=t0 + 260)["switches_last_hour"], 2)
            ok, reason = store.can_switch(t0 + 500, cfg)
            self.assertFalse(ok)
            self.assertIn("circuit_breaker_open", reason)

            # Even after circuit breaker clears (900s), hourly cap still blocks until +3600s!
            ok, reason = store.can_switch(t0 + 1300, cfg)
            self.assertFalse(ok)
            self.assertIn("max_switches_per_hour", reason)

    def test_single_instance_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "watcher.lock"
            lock1 = SingleInstanceLock(lock_path)
            lock2 = SingleInstanceLock(lock_path)
            with lock1:
                with self.assertRaises(AlreadyRunningError):
                    lock2.acquire()
            # Re-acquiring after release works cleanly.
            with lock2:
                self.assertTrue(lock_path.exists())

    def test_discovery_overrides_and_version_sort(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_cli = Path(td) / "cockpit-cli-bundled.exe"
            fake_cli.write_bytes(b"")
            fake_codex = Path(td) / "codex.exe"
            fake_codex.write_bytes(b"")

            self.assertEqual(find_cockpit_cli(str(fake_cli)), fake_cli)
            self.assertEqual(find_codex_cli(str(fake_codex)), fake_codex)
            self.assertEqual(resolve_codex_home(td), Path(td))

            with mock.patch.dict(os.environ, {"COCKPIT_CLI_PATH": str(fake_cli)}):
                self.assertEqual(find_cockpit_cli(), fake_cli)

            v_old = _parse_windowsapps_version(
                Path(r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1200.100.0_x64__abc\app\resources\codex.exe")
            )
            v_new = _parse_windowsapps_version(
                Path(r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1209.2770.0_x64__abc\app\resources\codex.exe")
            )
            self.assertGreater(v_new, v_old)


if __name__ == "__main__":
    unittest.main()
