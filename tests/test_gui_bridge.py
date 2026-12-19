"""Unit tests for Desktop GUI backend bridge, manual pool selection, config persistence, and icons."""

from __future__ import annotations

import json
import logging
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional

from codex_autoswitch.cockpit import (
    AccountQuota,
    CockpitAccount,
    CockpitModeStatus,
    CodexStatus,
    QuotaWindow,
    SwitchResult,
    select_best_candidate,
)
from codex_autoswitch.codex_monitor import RateLimitSnapshot, ThreadActivity
from codex_autoswitch.config import AppConfig, load_config, save_config
from codex_autoswitch.gui.bridge import AppBackend
from codex_autoswitch.gui.icons import create_tray_icon, ensure_icon_assets, render_brand_icon
from codex_autoswitch.native_continue import ContinueResult
from codex_autoswitch.state import SingleInstanceLock, StateStore


def _quota(
    account_id: str,
    hourly: Optional[int],
    weekly: Optional[int] = 100,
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


class _FakeCockpit:
    def __init__(
        self,
        accounts: list[CockpitAccount],
        quotas: dict[str, AccountQuota],
        bound_id: Optional[str] = None,
        *,
        connected: bool = True,
    ) -> None:
        self.accounts = list(accounts)
        self.quotas = dict(quotas)
        self.bound_id = bound_id
        self.connected = connected
        self.quota_calls: list[tuple[str, bool]] = []
        self.switch_calls: list[tuple[str, bool]] = []

    def doctor(self) -> dict[str, Any]:
        return {"connected": self.connected, "protocolVersion": 1, "targets": [{"id": "codex"}]}

    def codex_status(self) -> CodexStatus:
        return CodexStatus(
            bound_account_id=self.bound_id,
            instance_id="__default__",
            launch_mode="app",
            running=True,
        )

    def list_accounts(self) -> list[CockpitAccount]:
        return list(self.accounts)

    def get_quota(self, account_id: str, refresh: bool = False) -> AccountQuota:
        self.quota_calls.append((account_id, bool(refresh)))
        q = self.quotas[account_id]
        if refresh:
            # Simulate a slightly updated value on refresh
            new_h = q.hourly_remaining if q.hourly_remaining is not None else 50
            return _quota(account_id, new_h, q.weekly_remaining, credits=q.reset_credits_available)
        return q

    def switch_account(self, account_id: str, launch: bool = True) -> SwitchResult:
        self.switch_calls.append((account_id, bool(launch)))
        self.bound_id = account_id
        return SwitchResult(effect="client_started", warnings=[])


class _FakeMonitor:
    def __init__(self, threads: Optional[list[ThreadActivity]] = None) -> None:
        self.threads = list(threads or [])

    def list_recent_user_threads(self, limit: int = 10) -> list[ThreadActivity]:
        return self.threads[:limit]

    def find_new_limit_events(self, since_epoch: float, processed_keys: set[str]) -> list[Any]:
        return []


class _FakeContinuer:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.continue_calls: list[dict[str, Any]] = []

    def wait_for_desktop_ready(self, cockpit: Any, expected_id: str, old_pids: set[int]) -> bool:
        return True

    def continue_thread(
        self,
        thread_id: str,
        rollout_path: Optional[Path],
        previous_turn_id: Optional[str],
        *,
        since_epoch: float,
        dry_run: bool = False,
        prompt: Optional[str] = None,
        focus: Optional[bool] = None,
    ) -> ContinueResult:
        self.continue_calls.append(
            {
                "thread_id": thread_id,
                "dry_run": dry_run,
                "prompt": prompt or self.config.continue_prompt,
            }
        )
        return ContinueResult(
            success=True,
            enqueued=not dry_run,
            wake_attempts=0 if dry_run else 1,
            drained=not dry_run,
            turn_started=not dry_run,
            detail="dry-run simulated" if dry_run else "continued",
        )


class _Clock:
    def __init__(self, initial: float = 1797060000.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class TestPoolModeAndConfigPersistence(unittest.TestCase):
    def setUp(self) -> None:
        self.accounts = [
            CockpitAccount(id="acc_cur", email="owner_secret@example.com", plan="plus"),
            CockpitAccount(id="acc_1", email="alpha_secret@example.com", plan="plus"),
            CockpitAccount(id="acc_2", email="beta_secret@example.com", plan="pro"),
            CockpitAccount(id="acc_3", email="gamma_secret@example.com", plan="plus"),
        ]
        self.quotas = {
            "acc_cur": _quota("acc_cur", 5, 80),
            "acc_1": _quota("acc_1", 90, 90),
            "acc_2": _quota("acc_2", 100, 100),
            "acc_3": _quota("acc_3", 80, 80),
        }

    def test_manual_mode_empty_returns_none(self) -> None:
        cfg = AppConfig(pool_mode="manual", allowed_account_ids=[])
        chosen = select_best_candidate(self.accounts, self.quotas, "acc_cur", cfg)
        self.assertIsNone(chosen)

    def test_manual_mode_selects_only_allowed(self) -> None:
        cfg = AppConfig(pool_mode="manual", allowed_account_ids=["acc_1", "acc_3"])
        chosen = select_best_candidate(self.accounts, self.quotas, "acc_cur", cfg)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        # acc_2 has 100% quota but is NOT in manual allowed list; acc_1 (90%) wins over acc_3 (80%)
        self.assertEqual(chosen[0].id, "acc_1")

    def test_all_mode_includes_all_non_excluded(self) -> None:
        cfg = AppConfig(pool_mode="all", allowed_account_ids=[], excluded_account_ids=["acc_2"])
        chosen = select_best_candidate(self.accounts, self.quotas, "acc_cur", cfg)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen[0].id, "acc_1")

    def test_save_config_atomic_roundtrip_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg = AppConfig(
                pool_mode="manual",
                allowed_account_ids=["acc_1", "acc_2", "acc_1"],
                cockpit_sync_interval_sec=45.0,
                minimize_to_tray=False,
                ui_theme="light",
                degradation_probe_profile="quick128",
            )
            save_config(cfg, cfg_path)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.pool_mode, "manual")
            self.assertEqual(loaded.allowed_account_ids, ["acc_1", "acc_2"])
            self.assertEqual(loaded.cockpit_sync_interval_sec, 45.0)
            self.assertFalse(loaded.minimize_to_tray)
            self.assertEqual(loaded.ui_theme, "light")
            self.assertEqual(loaded.degradation_probe_profile, "quick128")
            self.assertEqual(loaded.degradation_cache_ttl_min, 0)

        self.assertEqual(AppConfig().degradation_probe_profile, "review")
        self.assertEqual(AppConfig().degradation_cache_ttl_min, 0)
        self.assertEqual(AppConfig(degradation_probe_profile="invalid_profile").degradation_probe_profile, "review")

        with self.assertRaises(ValueError):
            AppConfig(pool_mode="invalid_mode")
        with self.assertRaises(ValueError):
            AppConfig(ui_theme="neon")


class TestAppBackendBridge(unittest.TestCase):
    def _build_backend(
        self,
        td: str,
        *,
        clock: Optional[_Clock] = None,
        cockpit: Optional[_FakeCockpit] = None,
        monitor: Optional[_FakeMonitor] = None,
        opened_folders: Optional[list[str]] = None,
    ) -> tuple[AppBackend, _FakeCockpit, _FakeContinuer, Path]:
        clk = clock or _Clock()
        cfg_path = Path(td) / "config.json"
        state_path = Path(td) / "data" / "state.json"
        log_path = Path(td) / "data" / "autoswitch.log"
        cfg = AppConfig(
            poll_interval_sec=0.5,
            state_path=str(state_path),
            log_path=str(log_path),
            pool_mode="all",
            allowed_account_ids=[],
        )
        save_config(cfg, cfg_path)

        fake_cockpit = cockpit or _FakeCockpit(
            accounts=[
                CockpitAccount(id="acc_cur", email="alice.private@example.com", plan="plus", tags=["main"]),
                CockpitAccount(id="acc_2", email="bob.private@example.com", plan="pro", tags=[]),
                CockpitAccount(id="acc_3", email="carol.private@example.com", plan="plus", tags=["backup"]),
            ],
            quotas={
                "acc_cur": _quota("acc_cur", 88, 95, credits=0),
                "acc_2": _quota("acc_2", 100, 100, credits=2),
                "acc_3": _quota("acc_3", 10, 100, credits=0),  # below min 15% hourly threshold
            },
            bound_id="acc_cur",
        )
        fake_monitor = monitor or _FakeMonitor(
            threads=[
                ThreadActivity(
                    thread_id="019d8000-1111-7222-8333-444455556666",
                    rollout_path=Path(td) / "rollout.jsonl",
                    cwd=r"C:\workspace\demo-project",
                    title="Test Thread",
                    updated_at=clk.now - 10.0,
                    is_running=False,
                    last_turn_id="turn_abc",
                    last_completed_turn_id="turn_abc",
                    last_error_code=None,
                    rate_limits=RateLimitSnapshot(
                        limit_id="codex",
                        primary_used_percent=12.0,
                        primary_window_minutes=300,
                        primary_resets_at=1800000000,
                        secondary_used_percent=5.0,
                        secondary_window_minutes=10080,
                        secondary_resets_at=1800600000,
                        observed_at=clk.now - 5.0,
                    ),
                )
            ]
        )
        fake_continuer = _FakeContinuer(cfg)
        folders = opened_folders if opened_folders is not None else []

        backend = AppBackend(
            config_path=cfg_path,
            cockpit_factory=lambda _c: fake_cockpit,
            monitor_factory=lambda _c: fake_monitor,
            continuer_factory=lambda c, _m, _l: fake_continuer,
            state_factory=lambda c: StateStore(Path(c.state_path)),
            get_pids_fn=lambda: {"desktop_pids": [12345], "app_server_pids": [23456]},
            check_uri_fn=lambda: {"registered": True, "handler_type": "msix_protocol"},
            find_codex_cli_fn=lambda _o: Path(td) / "codex.exe",
            doctor_fn=lambda _c: {"ok": True, "checks": [], "accounts": [1, 2, 3]},
            mode_detector_fn=lambda _c: CockpitModeStatus(mode="single_account"),
            time_fn=clk,
            open_folder_fn=lambda p: folders.append(p),
            account_refresh_cooldown_sec=15.0,
            pool_refresh_cooldown_sec=60.0,
            auto_start_sync=False,
        )
        return backend, fake_cockpit, fake_continuer, cfg_path

    def test_sync_and_snapshot_schema_and_email_masking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend, cockpit, _, _ = self._build_backend(td)
            try:
                res = backend.sync_now()
                self.assertTrue(res["ok"])
                snap = res["data"]

                # Cached sync MUST NOT call refresh=True
                self.assertTrue(all(refresh is False for _, refresh in cockpit.quota_calls))
                self.assertEqual(len(cockpit.quota_calls), 3)

                # Verify required top-level keys
                for key in (
                    "app_version",
                    "cockpit_connected",
                    "cockpit_error",
                    "codex_cli_found",
                    "codex_uri_registered",
                    "desktop_pids",
                    "app_server_pids",
                    "current_account_id",
                    "desktop_running",
                    "last_sync_at",
                    "sync_in_progress",
                    "watcher",
                    "pool",
                    "accounts",
                    "threads",
                    "state_summary",
                    "config",
                ):
                    self.assertIn(key, snap)

                self.assertTrue(snap["cockpit_connected"])
                self.assertEqual(snap["current_account_id"], "acc_cur")
                self.assertEqual(snap["pool"]["mode"], "all")
                self.assertEqual(snap["pool"]["selected_count"], 3)
                self.assertEqual(snap["pool"]["total_count"], 3)
                self.assertEqual(snap["pool"]["combined_hourly_percent"], 198)  # 88 + 100 + 10

                by_id = {a["id"]: a for a in snap["accounts"]}
                self.assertEqual(by_id["acc_cur"]["email_masked"], "al***@example.com")
                self.assertTrue(by_id["acc_cur"]["is_current"])
                self.assertTrue(by_id["acc_cur"]["eligible"])
                self.assertFalse(by_id["acc_3"]["eligible"])  # 10% < 15%

                # Zero raw emails anywhere in serialized snapshot
                raw_json = json.dumps(snap, ensure_ascii=False)
                self.assertNotIn("alice.private@example.com", raw_json)
                self.assertNotIn("bob.private@example.com", raw_json)
                self.assertNotIn("carol.private@example.com", raw_json)
            finally:
                backend.shutdown()

    def test_set_pool_selection_persists_and_hot_updates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend, _, _, cfg_path = self._build_backend(td)
            try:
                backend.sync_now()

                # Switch to manual with only acc_2
                res = backend.set_pool_selection("manual", ["acc_2", "acc_2"])
                self.assertTrue(res["ok"])
                snap = res["data"]
                self.assertEqual(snap["pool"]["mode"], "manual")
                self.assertEqual(snap["pool"]["selected_ids"], ["acc_2"])
                self.assertEqual(snap["pool"]["selected_count"], 1)
                self.assertEqual(snap["pool"]["combined_hourly_percent"], 100)

                disk_cfg = load_config(cfg_path)
                self.assertEqual(disk_cfg.pool_mode, "manual")
                self.assertEqual(disk_cfg.allowed_account_ids, ["acc_2"])

                # Switch to manual with empty selection
                res_empty = backend.set_pool_selection("manual", [])
                self.assertTrue(res_empty["ok"])
                self.assertEqual(res_empty["data"]["pool"]["selected_count"], 0)
                self.assertEqual(res_empty["data"]["pool"]["combined_hourly_percent"], 0)

                # Switch back to all mode -> clears allowed_account_ids so all accounts re-enter pool
                res_all = backend.set_pool_selection("all", [])
                self.assertTrue(res_all["ok"])
                self.assertEqual(res_all["data"]["pool"]["mode"], "all")
                self.assertEqual(res_all["data"]["pool"]["selected_count"], 3)
                self.assertEqual(load_config(cfg_path).allowed_account_ids, [])

                # Invalid mode returns ok=False
                bad = backend.set_pool_selection("bogus", [])
                self.assertFalse(bad["ok"])
            finally:
                backend.shutdown()

    def test_watcher_start_stop_and_lock_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend, _, _, _ = self._build_backend(td)
            try:
                backend.sync_now()

                # Start watcher in dry_run mode
                started = backend.start_watcher(dry_run=True)
                self.assertTrue(started["ok"], started)
                self.assertTrue(started["data"]["watcher"]["running"])
                self.assertTrue(started["data"]["watcher"]["dry_run"])

                # Hot-update pool selection while watcher is running
                sel = backend.set_pool_selection("manual", ["acc_2"])
                self.assertTrue(sel["ok"])
                self.assertEqual(backend._watcher_daemon.config.pool_mode, "manual")  # type: ignore[union-attr]

                # External lock attempt should fail while watcher holds SingleInstanceLock
                lock_path = Path(td) / "data" / "autoswitch.lock"
                external_lock = SingleInstanceLock(lock_path)
                with self.assertRaises(Exception):
                    external_lock.acquire()

                # Stop watcher cleanly -> releases lock
                stopped = backend.stop_watcher()
                self.assertTrue(stopped["ok"])
                self.assertFalse(stopped["data"]["watcher"]["running"])

                # Now external lock can be acquired, and starting watcher while external lock is held fails cleanly
                with external_lock:
                    conflict = backend.start_watcher(dry_run=True)
                    self.assertFalse(conflict["ok"])
                    self.assertIn("运行", conflict["error"])
            finally:
                backend.shutdown()

    def test_refresh_cooldown_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            clock = _Clock()
            backend, cockpit, _, _ = self._build_backend(td, clock=clock)
            try:
                backend.sync_now()
                cockpit.quota_calls.clear()

                # First single-account refresh succeeds
                r1 = backend.refresh_account_quota("acc_2")
                self.assertTrue(r1["ok"])
                self.assertEqual(cockpit.quota_calls, [("acc_2", True)])

                # Immediate retry within 15s is rejected
                clock.advance(5.0)
                r2 = backend.refresh_account_quota("acc_2")
                self.assertFalse(r2["ok"])
                self.assertEqual(len(cockpit.quota_calls), 1)

                # After 15s cooldown passes, succeeds again
                clock.advance(11.0)
                r3 = backend.refresh_account_quota("acc_2")
                self.assertTrue(r3["ok"])
                self.assertEqual(len(cockpit.quota_calls), 2)

                # Pool refresh refreshes in-pool accounts & enforces 60s cooldown
                backend.set_pool_selection("manual", ["acc_cur", "acc_2"])
                cockpit.quota_calls.clear()
                p1 = backend.refresh_pool_quotas()
                self.assertTrue(p1["ok"])
                self.assertEqual(cockpit.quota_calls, [("acc_cur", True), ("acc_2", True)])

                clock.advance(20.0)
                p2 = backend.refresh_pool_quotas()
                self.assertFalse(p2["ok"])
                self.assertEqual(len(cockpit.quota_calls), 2)

                clock.advance(45.0)
                p3 = backend.refresh_pool_quotas()
                self.assertTrue(p3["ok"])
                self.assertEqual(len(cockpit.quota_calls), 4)
            finally:
                backend.shutdown()

    def test_update_config_reset_manual_actions_and_logs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            opened: list[str] = []
            backend, cockpit, continuer, cfg_path = self._build_backend(td, opened_folders=opened)
            try:
                backend.sync_now()
                backend.set_pool_selection("manual", ["acc_2"])

                # Update config (including degradation_probe_profile)
                upd = backend.update_config(
                    {
                        "max_switches_per_hour": 5,
                        "ui_theme": "light",
                        "continue_prompt": "继续推进",
                        "degradation_probe_profile": "quick128",
                    }
                )
                self.assertTrue(upd["ok"])
                self.assertEqual(upd["data"]["config"]["max_switches_per_hour"], 5)
                self.assertEqual(upd["data"]["config"]["ui_theme"], "light")
                self.assertEqual(upd["data"]["config"]["degradation_probe_profile"], "quick128")
                self.assertEqual(load_config(cfg_path).continue_prompt, "继续推进")
                self.assertEqual(load_config(cfg_path).degradation_probe_profile, "quick128")

                # Unknown key rejected
                bad = backend.update_config({"nonexistent_field": 123})
                self.assertFalse(bad["ok"])

                # Reset defaults preserves manual pool selection & restores review profile + TTL=0
                rst = backend.reset_config_defaults()
                self.assertTrue(rst["ok"])
                self.assertEqual(rst["data"]["config"]["max_switches_per_hour"], 3)
                self.assertEqual(rst["data"]["config"]["ui_theme"], "dark")
                self.assertEqual(rst["data"]["config"]["degradation_probe_profile"], "review")
                self.assertEqual(rst["data"]["config"]["degradation_cache_ttl_min"], 0)
                self.assertEqual(rst["data"]["config"]["pool_mode"], "manual")
                self.assertEqual(rst["data"]["config"]["allowed_account_ids"], ["acc_2"])

                # Manual switch (dry-run only; zero real switches!)
                sw = backend.manual_switch(
                    account_id="acc_2",
                    thread_id="019d8000-1111-7222-8333-444455556666",
                    send_continue=True,
                    dry_run=True,
                )
                self.assertTrue(sw["ok"])
                self.assertEqual(sw["data"]["result"]["action"], "dry_run_manual_switch")
                self.assertEqual(cockpit.switch_calls, [])

                # Manual wake (dry-run)
                wk = backend.manual_wake(
                    "019d8000-1111-7222-8333-444455556666",
                    message="继续测试",
                    dry_run=True,
                )
                self.assertTrue(wk["ok"])
                self.assertTrue(wk["data"]["result"]["success"])
                self.assertEqual(continuer.continue_calls[-1]["prompt"], "继续测试")

                # Logs ring buffer masks raw emails & supports level filtering + clear + open folder
                logging.getLogger("codex_autoswitch").warning(
                    "Simulated alert for secret_leak@example.com"
                )
                logs = backend.get_logs(limit=50, level="WARNING")
                self.assertTrue(logs["ok"])
                messages = [e["message"] for e in logs["data"]["entries"]]
                self.assertTrue(any("se***@example.com" in m for m in messages))
                self.assertFalse(any("secret_leak@example.com" in m for m in messages))

                cleared = backend.clear_logs()
                self.assertTrue(cleared["ok"])
                self.assertEqual(backend.get_logs()["data"]["entries"], [])

                folder_res = backend.open_logs_folder()
                self.assertTrue(folder_res["ok"])
                self.assertEqual(len(opened), 1)
            finally:
                backend.shutdown()

    def test_pywebview_js_api_surface_is_clean(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend, _, _, _ = self._build_backend(td)
            try:
                exposed = []
                for name in dir(backend):
                    if name.startswith("_"):
                        continue
                    attr = getattr(backend, name)
                    if not getattr(attr, "_serializable", True):
                        continue
                    exposed.append(name)

                expected = {
                    "cancel_degradation_scan",
                    "clear_degradation_cache",
                    "clear_logs",
                    "get_logs",
                    "get_snapshot",
                    "manual_switch",
                    "manual_wake",
                    "open_logs_folder",
                    "open_totp_helper",
                    "probe_account",
                    "refresh_account_quota",
                    "refresh_modeldial_status",
                    "refresh_pool_quotas",
                    "reset_config_defaults",
                    "scan_all_degradation",
                    "scan_untested_degradation",
                    "set_pool_selection",
                    "start_watcher",
                    "stop_watcher",
                    "sync_api_pool_now",
                    "sync_now",
                    "update_config",
                }
                self.assertEqual(set(exposed), expected)

                # Verify open_totp_helper cleanly delegates to attached desktop window callback
                unattached = backend.open_totp_helper()
                self.assertFalse(unattached["ok"])
                opened_helper = [0]
                backend.attach_window(
                    None,
                    on_open_totp_helper=lambda: opened_helper.__setitem__(0, opened_helper[0] + 1),
                )
                attached = backend.open_totp_helper()
                self.assertTrue(attached["ok"])
                self.assertEqual(opened_helper[0], 1)
            finally:
                backend.shutdown()


class TestIconGeneration(unittest.TestCase):
    def test_generate_icons_in_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            png_path, ico_path = ensure_icon_assets(Path(td))
            self.assertTrue(png_path.is_file())
            self.assertTrue(ico_path.is_file())
            self.assertGreater(png_path.stat().st_size, 1000)
            self.assertGreater(ico_path.stat().st_size, 1000)

            tray_idle = create_tray_icon(watcher_running=False, size=64)
            tray_active = create_tray_icon(watcher_running=True, dry_run=False, size=64)
            tray_dry = create_tray_icon(watcher_running=True, dry_run=True, size=64)
            self.assertEqual(tray_idle.size, (64, 64))
            self.assertEqual(tray_active.size, (64, 64))
            self.assertEqual(tray_dry.size, (64, 64))
            self.assertEqual(render_brand_icon(128).size, (128, 128))


if __name__ == "__main__":
    unittest.main()
