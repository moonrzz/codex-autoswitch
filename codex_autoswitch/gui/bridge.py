"""Thread-safe pywebview JS-API backend bridge for Codex AutoSwitch Desktop App.

Zero HTTP proxy, zero OpenAI traffic interception:
- Background sync reads ONLY Cockpit Tools local cached state (`refresh=False`)
  plus local `~/.codex` SQLite/JSONL snapshots.
- On-demand quota refresh (`refresh=True`) is strictly user-initiated and
  protected by per-account (15s) and global pool (60s) cooldown guards.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from dataclasses import asdict, fields
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Union

from .. import __version__
from ..cockpit import (
    AccountQuota,
    CockpitAccount,
    CockpitClient,
    CockpitError,
    CodexStatus,
    _sanitize_text,
    is_quota_eligible,
    mask_email,
)
from ..codex_monitor import CodexMonitor, ThreadActivity
from ..config import AppConfig, load_config, save_config
from ..daemon import AutoSwitchDaemon, run_doctor
from ..discovery import (
    check_codex_uri_registered,
    find_cockpit_cli,
    find_codex_cli,
    get_running_codex_pids,
    resolve_codex_home,
)
from ..native_continue import NativeContinuer, validate_thread_uuid
from ..state import AlreadyRunningError, StateStore


class RingBufferLogHandler(logging.Handler):
    """Thread-safe in-memory ring buffer handler storing sanitized log entries."""

    def __init__(self, maxlen: int = 500) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._entries: deque[dict[str, Any]] = deque(maxlen=max(10, int(maxlen)))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            raw_msg = self.format(record) if self.formatter else record.getMessage()
            entry = {
                "ts": float(getattr(record, "created", time.time())),
                "level": str(record.levelname or "INFO").upper(),
                "message": _sanitize_text(raw_msg),
            }
            with self._lock:
                self._entries.append(entry)
        except Exception:
            self.handleError(record)

    def get_entries(self, limit: int = 200, level: str = "ALL") -> list[dict[str, Any]]:
        norm_level = str(level or "ALL").strip().upper()
        max_items = max(1, min(1000, int(limit or 200)))
        with self._lock:
            items = list(self._entries)
        if norm_level != "ALL":
            items = [e for e in items if e.get("level") == norm_level]
        return items[-max_items:]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def _ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def _err(message: Any) -> dict[str, Any]:
    return {"ok": False, "error": _sanitize_text(str(message))}


def _derive_turn_status(thread: ThreadActivity) -> str:
    if thread.is_running:
        return "running"
    err = str(thread.last_error_code or "").strip().lower()
    if err:
        if "limit" in err:
            return "limit_exceeded"
        return "error"
    if thread.last_completed_turn_id:
        return "completed"
    return "idle"


def _dedupe_ids(values: Any) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, bytes)):
        raise ValueError("selected_ids must be a list of account IDs")
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        cleaned = str(item).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


class AppBackend:
    """Thread-safe facade exposed to pywebview via `js_api`.

    All internal attributes start with `_` so `pywebview`'s JS bridge scanner
    does not recurse into internal Python objects (window, locks, clients).
    Non-JS lifecycle methods are marked `_serializable = False`.
    """

    def __init__(
        self,
        config_path: Optional[Union[Path, str]] = None,
        *,
        config: Optional[AppConfig] = None,
        cockpit_factory: Optional[Callable[[AppConfig], Optional[CockpitClient]]] = None,
        monitor_factory: Optional[Callable[[AppConfig], CodexMonitor]] = None,
        continuer_factory: Optional[Callable[[AppConfig, CodexMonitor, logging.Logger], Optional[NativeContinuer]]] = None,
        state_factory: Optional[Callable[[AppConfig], StateStore]] = None,
        get_pids_fn: Optional[Callable[[], dict[str, list[int]]]] = None,
        check_uri_fn: Optional[Callable[[], dict[str, Any]]] = None,
        find_codex_cli_fn: Optional[Callable[[str], Optional[Path]]] = None,
        doctor_fn: Optional[Callable[[AppConfig], dict[str, Any]]] = None,
        time_fn: Optional[Callable[[], float]] = None,
        open_folder_fn: Optional[Callable[[str], None]] = None,
        account_refresh_cooldown_sec: float = 15.0,
        pool_refresh_cooldown_sec: float = 60.0,
        auto_start_sync: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._sync_op_lock = threading.Lock()
        self._time_fn = time_fn or time.time
        self._get_pids_fn = get_pids_fn or get_running_codex_pids
        self._check_uri_fn = check_uri_fn or check_codex_uri_registered
        self._find_codex_cli_fn = find_codex_cli_fn or find_codex_cli
        self._doctor_fn = doctor_fn or run_doctor
        self._open_folder_fn = open_folder_fn or self._default_open_folder
        self._account_refresh_cooldown_sec = max(0.0, float(account_refresh_cooldown_sec))
        self._pool_refresh_cooldown_sec = max(0.0, float(pool_refresh_cooldown_sec))

        self._config_path = Path(config_path) if config_path is not None else Path("config.json")
        if config is not None:
            self._config = config
        else:
            if self._config_path.is_file():
                self._config = load_config(self._config_path)
            else:
                self._config = AppConfig()
                try:
                    save_config(self._config, self._config_path)
                except Exception:
                    pass

        self._cockpit_factory = cockpit_factory
        self._monitor_factory = monitor_factory
        self._continuer_factory = continuer_factory
        self._state_factory = state_factory

        # Logger + in-memory ring buffer (last 500 entries)
        self._ring_handler = RingBufferLogHandler(maxlen=500)
        self._ring_handler.setFormatter(logging.Formatter("%(message)s"))
        self._file_handler: Optional[RotatingFileHandler] = None
        self._logger = self._setup_logger()

        # Window & tray callbacks (set by app.py)
        self._window: Any = None
        self._on_state_change: Optional[Callable[[dict[str, Any]], None]] = None

        # Cached snapshot state
        self._cockpit_connected: bool = False
        self._cockpit_error: Optional[str] = None
        self._codex_cli_found: bool = False
        self._codex_uri_registered: bool = False
        self._desktop_pids: list[int] = []
        self._app_server_pids: list[int] = []
        self._current_account_id: Optional[str] = None
        self._desktop_running: bool = False
        self._accounts: list[CockpitAccount] = []
        self._quotas: dict[str, AccountQuota] = {}
        self._threads: list[ThreadActivity] = []
        self._last_sync_at: Optional[float] = None
        self._sync_in_progress: bool = False

        # Cooldown tracking for on-demand quota refresh
        self._last_account_refresh: dict[str, float] = {}
        self._last_pool_refresh_at: float = 0.0

        # Watcher lifecycle state
        self._watcher_thread: Optional[threading.Thread] = None
        self._watcher_stop_event: Optional[threading.Event] = None
        self._watcher_daemon: Optional[AutoSwitchDaemon] = None
        self._watcher_running: bool = False
        self._watcher_dry_run: bool = False
        self._watcher_started_at: Optional[float] = None
        self._watcher_last_scan_at: Optional[float] = None
        self._watcher_last_action: Optional[dict[str, Any]] = None
        self._watcher_last_error: Optional[str] = None

        # Background auto-sync loop state
        self._sync_stop_event = threading.Event()
        self._sync_wake_event = threading.Event()
        self._sync_thread: Optional[threading.Thread] = None

        if auto_start_sync:
            self.start_background_sync()

    # ------------------------------------------------------------------
    # Internal logging, discovery, and factory helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _default_open_folder(folder_path: str) -> None:
        startfile = getattr(os, "startfile", None)
        if startfile is None:
            raise RuntimeError("os.startfile is only available on Windows")
        startfile(folder_path)

    def _resolve_runtime_path(self, raw_path: str, default_rel: str) -> Path:
        p = Path(raw_path) if raw_path else Path(default_rel)
        if not p.is_absolute():
            p = self._config_path.resolve().parent / p
        return p

    def _setup_logger(self) -> logging.Logger:
        logger = logging.getLogger("codex_autoswitch")
        logger.setLevel(logging.INFO)
        logger.propagate = False

        # Remove any stale RingBufferLogHandler from a prior backend instance in the same process.
        for handler in list(logger.handlers):
            if isinstance(handler, RingBufferLogHandler):
                logger.removeHandler(handler)

        has_file_handler = any(isinstance(h, RotatingFileHandler) for h in logger.handlers)
        if not has_file_handler and self._config.log_path:
            try:
                log_file = self._resolve_runtime_path(self._config.log_path, "data/autoswitch.log")
                log_file.parent.mkdir(parents=True, exist_ok=True)
                fh = RotatingFileHandler(
                    log_file,
                    maxBytes=2 * 1024 * 1024,
                    backupCount=5,
                    encoding="utf-8",
                )
                fh.setLevel(logging.INFO)
                fh.setFormatter(
                    logging.Formatter(
                        fmt="%(asctime)s [%(levelname)s] %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S",
                    )
                )
                logger.addHandler(fh)
                self._file_handler = fh
            except Exception:
                pass

        self._ring_handler.setLevel(logging.DEBUG)
        logger.addHandler(self._ring_handler)
        return logger

    def _make_cockpit(self, config: AppConfig) -> Optional[CockpitClient]:
        if self._cockpit_factory is not None:
            return self._cockpit_factory(config)
        cli_path = find_cockpit_cli(config.cockpit_cli_path)
        if cli_path is None or not cli_path.exists():
            return None
        return CockpitClient(cli_path, cli_override=config.cockpit_cli_path)

    def _make_monitor(self, config: AppConfig) -> CodexMonitor:
        if self._monitor_factory is not None:
            return self._monitor_factory(config)
        return CodexMonitor(resolve_codex_home(config.codex_home))

    def _make_continuer(
        self,
        config: AppConfig,
        monitor: CodexMonitor,
    ) -> Optional[NativeContinuer]:
        if self._continuer_factory is not None:
            return self._continuer_factory(config, monitor, self._logger)
        codex_cli = self._find_codex_cli_fn(config.codex_cli_path)
        if codex_cli is None:
            return None
        return NativeContinuer(
            codex_cli=codex_cli,
            monitor=monitor,
            config=config,
            logger=self._logger,
            codex_cli_resolver=self._find_codex_cli_fn,
        )

    def _make_state_store(self, config: AppConfig) -> StateStore:
        if self._state_factory is not None:
            return self._state_factory(config)
        state_file = self._resolve_runtime_path(config.state_path, "data/state.json")
        return StateStore(state_file)

    # ------------------------------------------------------------------
    # Lifecycle hooks for app.py (hidden from pywebview JS API)
    # ------------------------------------------------------------------

    def attach_window(
        self,
        window: Any,
        on_state_change: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        with self._lock:
            self._window = window
            self._on_state_change = on_state_change

    attach_window._serializable = False  # type: ignore[attr-defined]

    def get_config_copy(self) -> AppConfig:
        with self._lock:
            return AppConfig.from_dict(self._config.to_dict())

    get_config_copy._serializable = False  # type: ignore[attr-defined]

    def is_watcher_running(self) -> bool:
        with self._lock:
            return bool(self._watcher_running)

    is_watcher_running._serializable = False  # type: ignore[attr-defined]

    def start_background_sync(self) -> None:
        with self._lock:
            if self._sync_thread is not None and self._sync_thread.is_alive():
                return
            self._sync_stop_event.clear()
            self._sync_wake_event.clear()
            thread = threading.Thread(
                target=self._sync_loop,
                name="codex-autoswitch-sync",
                daemon=True,
            )
            self._sync_thread = thread
            thread.start()

    start_background_sync._serializable = False  # type: ignore[attr-defined]

    def stop_background_sync(self, timeout: float = 3.0) -> None:
        self._sync_stop_event.set()
        self._sync_wake_event.set()
        thread = self._sync_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.1, float(timeout)))
        self._sync_thread = None

    stop_background_sync._serializable = False  # type: ignore[attr-defined]

    def shutdown(self) -> None:
        """Stop watcher and background sync cleanly on application exit."""
        self.stop_background_sync(timeout=2.0)
        try:
            self.stop_watcher()
        except Exception:
            pass
        with self._lock:
            self._window = None
            self._on_state_change = None
            logger = logging.getLogger("codex_autoswitch")
            if self._ring_handler in logger.handlers:
                logger.removeHandler(self._ring_handler)
            if self._file_handler is not None:
                if self._file_handler in logger.handlers:
                    logger.removeHandler(self._file_handler)
                try:
                    self._file_handler.close()
                except Exception:
                    pass
                self._file_handler = None

    shutdown._serializable = False  # type: ignore[attr-defined]

    # ------------------------------------------------------------------
    # Snapshot building & push notification
    # ------------------------------------------------------------------

    def _is_account_in_pool(self, account_id: str, config: AppConfig) -> bool:
        if account_id in set(config.excluded_account_ids):
            return False
        if config.pool_mode == "manual":
            return account_id in set(config.allowed_account_ids)
        if config.allowed_account_ids:
            return account_id in set(config.allowed_account_ids)
        return True

    def _build_snapshot_locked(self) -> dict[str, Any]:
        cfg = self._config
        current_id = self._current_account_id

        email_map: dict[str, str] = {}
        account_rows: list[dict[str, Any]] = []
        selected_ids: list[str] = []
        combined_hourly = 0

        for acc in self._accounts:
            masked = mask_email(acc.email)
            email_map[acc.id] = masked
            quota = self._quotas.get(acc.id)
            in_pool = self._is_account_in_pool(acc.id, cfg)
            if in_pool:
                selected_ids.append(acc.id)

            hourly_rem = quota.hourly_remaining if quota is not None else None
            hourly_reset = (
                quota.hourly.reset_at
                if quota is not None and quota.hourly is not None
                else None
            )
            weekly_rem = quota.weekly_remaining if quota is not None else None
            weekly_reset = (
                quota.weekly.reset_at
                if quota is not None and quota.weekly is not None
                else None
            )
            quota_status = quota.status if quota is not None else "unavailable"
            quota_updated_at = quota.updated_at if quota is not None else None
            reset_credits = int(quota.reset_credits_available or 0) if quota is not None else 0
            eligible = is_quota_eligible(quota, cfg, allow_stale=True)

            if in_pool and hourly_rem is not None and quota_status in ("available", "stale"):
                combined_hourly += int(hourly_rem)

            account_rows.append(
                {
                    "id": acc.id,
                    "email_masked": masked,
                    "plan": acc.plan,
                    "tags": list(acc.tags or []),
                    "is_current": bool(current_id and acc.id == current_id),
                    "in_pool": in_pool,
                    "quota_status": quota_status,
                    "quota_updated_at": quota_updated_at,
                    "hourly_remaining": hourly_rem,
                    "hourly_reset_at": hourly_reset,
                    "weekly_remaining": weekly_rem,
                    "weekly_reset_at": weekly_reset,
                    "reset_credits_available": reset_credits,
                    "eligible": eligible,
                }
            )

        if not self._accounts and cfg.pool_mode == "manual":
            selected_ids = list(cfg.allowed_account_ids)

        thread_rows: list[dict[str, Any]] = []
        for th in self._threads:
            rl = th.rate_limits
            thread_rows.append(
                {
                    "thread_id": th.thread_id,
                    "cwd": th.cwd,
                    "title": th.title,
                    "updated_at": th.updated_at,
                    "is_running": bool(th.is_running),
                    "last_turn_id": th.last_turn_id,
                    "last_turn_status": _derive_turn_status(th),
                    "last_error_code": th.last_error_code,
                    "primary_used_percent": rl.primary_used_percent if rl is not None else None,
                    "primary_resets_at": rl.primary_resets_at if rl is not None else None,
                }
            )

        # Read persistent state summary
        try:
            raw_state = self._make_state_store(cfg).get_summary(now=float(self._time_fn()))
        except Exception:
            raw_state = {}

        recent_switches_sanitized: list[dict[str, Any]] = []
        for rec in raw_state.get("recent_switches", []) or []:
            if not isinstance(rec, dict):
                continue
            item = dict(rec)
            if "detail" in item and item["detail"]:
                item["detail"] = _sanitize_text(str(item["detail"]))
            from_id = item.get("from_account_id")
            to_id = item.get("to_account_id")
            if from_id and from_id in email_map:
                item["from_email_masked"] = email_map[from_id]
            if to_id and to_id in email_map:
                item["to_email_masked"] = email_map[to_id]
            recent_switches_sanitized.append(item)

        state_summary = {
            "switches_last_hour": int(raw_state.get("switches_last_hour", 0) or 0),
            "max_switches_per_hour": int(cfg.max_switches_per_hour),
            "last_switch_at": raw_state.get("last_switch_at"),
            "consecutive_failures": int(raw_state.get("consecutive_failures", 0) or 0),
            "circuit_open_until": raw_state.get("circuit_open_until"),
            "recent_switches": recent_switches_sanitized,
        }

        # Watcher status
        daemon = self._watcher_daemon
        last_scan_at = (
            daemon.last_scan_at
            if daemon is not None and daemon.last_scan_at is not None
            else self._watcher_last_scan_at
        )
        last_action = (
            daemon.last_action
            if daemon is not None and daemon.last_action is not None
            else self._watcher_last_action
        )

        if self._watcher_running:
            if self._watcher_dry_run:
                status_text = "演练守护中 (Dry-Run)"
            elif cfg.pool_mode == "manual" and len(selected_ids) == 0:
                status_text = "守护中（手动号池为空，已暂停自动切换）"
            else:
                status_text = "自动守护运行中"
        elif self._watcher_last_error:
            status_text = f"守护已停止（{_sanitize_text(self._watcher_last_error)}）"
        else:
            status_text = "自动守护未启动"

        return {
            "app_version": __version__,
            "cockpit_connected": bool(self._cockpit_connected),
            "cockpit_error": self._cockpit_error,
            "codex_cli_found": bool(self._codex_cli_found),
            "codex_uri_registered": bool(self._codex_uri_registered),
            "desktop_pids": list(self._desktop_pids),
            "app_server_pids": list(self._app_server_pids),
            "current_account_id": current_id,
            "desktop_running": bool(self._desktop_running),
            "last_sync_at": self._last_sync_at,
            "sync_in_progress": bool(self._sync_in_progress),
            "watcher": {
                "running": bool(self._watcher_running),
                "dry_run": bool(self._watcher_dry_run),
                "started_at": self._watcher_started_at,
                "last_scan_at": last_scan_at,
                "last_action": last_action,
                "status_text": status_text,
            },
            "pool": {
                "mode": cfg.pool_mode,
                "selected_ids": selected_ids,
                "selected_count": len(selected_ids),
                "total_count": len(account_rows),
                "combined_hourly_percent": combined_hourly,
            },
            "accounts": account_rows,
            "threads": thread_rows,
            "state_summary": state_summary,
            "config": cfg.to_dict(),
        }

    def _notify_ui(self, snapshot: dict[str, Any]) -> None:
        win = None
        cb = None
        with self._lock:
            win = self._window
            cb = self._on_state_change

        if cb is not None:
            try:
                cb(snapshot)
            except Exception:
                pass

        if win is not None:
            try:
                payload = json.dumps(snapshot, ensure_ascii=False)
                win.evaluate_js(
                    f"if (window.__onBackendSnapshot) {{ window.__onBackendSnapshot({payload}); }}"
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Background passive cached sync (ZERO extra OpenAI API calls!)
    # ------------------------------------------------------------------

    def _perform_cached_sync(self) -> dict[str, Any]:
        """Synchronize Cockpit cached state + local Codex threads + PIDs without any API refresh."""
        with self._sync_op_lock:
            with self._lock:
                self._sync_in_progress = True
                cfg = AppConfig.from_dict(self._config.to_dict())

            cockpit_connected = False
            cockpit_error: Optional[str] = None
            current_account_id: Optional[str] = None
            desktop_running = False
            accounts: list[CockpitAccount] = []
            quotas: dict[str, AccountQuota] = {}

            try:
                cockpit = self._make_cockpit(cfg)
                if cockpit is None:
                    cockpit_error = "未找到 Cockpit CLI，请先安装或启动 Cockpit Tools"
                else:
                    doc = cockpit.doctor()
                    cockpit_connected = bool(doc.get("connected", False))
                    if not cockpit_connected:
                        cockpit_error = "Cockpit Tools 未连接，请先启动 Cockpit Tools"
                    else:
                        status: CodexStatus = cockpit.codex_status()
                        current_account_id = status.bound_account_id
                        desktop_running = bool(status.running)
                        accounts = cockpit.list_accounts()
                        for acc in accounts:
                            try:
                                # Cached only (refresh=False): ZERO extra OpenAI API requests!
                                quotas[acc.id] = cockpit.get_quota(acc.id, refresh=False)
                            except Exception as exc:
                                self._logger.debug("Cached quota read skipped for %s: %s", acc.id, exc)
            except Exception as exc:
                cockpit_connected = False
                cockpit_error = _sanitize_text(str(exc))

            # Local Codex discovery & threads (100% read-only local files/registry)
            try:
                codex_cli_found = self._find_codex_cli_fn(cfg.codex_cli_path) is not None
            except Exception:
                codex_cli_found = False

            try:
                uri_info = self._check_uri_fn()
                codex_uri_registered = bool(uri_info.get("registered", False))
            except Exception:
                codex_uri_registered = False

            try:
                pids = self._get_pids_fn() or {}
                desktop_pids = list(pids.get("desktop_pids", []) or [])
                app_server_pids = list(pids.get("app_server_pids", []) or [])
            except Exception:
                desktop_pids = []
                app_server_pids = []

            if desktop_pids:
                desktop_running = True

            try:
                monitor = self._make_monitor(cfg)
                threads = monitor.list_recent_user_threads(limit=10)
            except Exception as exc:
                self._logger.debug("Could not read Codex threads: %s", exc)
                threads = []

            now = float(self._time_fn())
            with self._lock:
                self._cockpit_connected = cockpit_connected
                self._cockpit_error = cockpit_error
                self._codex_cli_found = codex_cli_found
                self._codex_uri_registered = codex_uri_registered
                self._desktop_pids = desktop_pids
                self._app_server_pids = app_server_pids
                self._current_account_id = current_account_id
                self._desktop_running = desktop_running
                if cockpit_connected:
                    self._accounts = accounts
                    self._quotas = quotas
                self._threads = threads
                self._last_sync_at = now
                self._sync_in_progress = False
                snapshot = self._build_snapshot_locked()

            self._notify_ui(snapshot)
            return snapshot

    def _sync_loop(self) -> None:
        # Initial sync immediately upon startup
        while not self._sync_stop_event.is_set():
            try:
                self._perform_cached_sync()
            except Exception as exc:
                self._logger.error("Background Cockpit sync error: %s", _sanitize_text(str(exc)))
                with self._lock:
                    self._sync_in_progress = False

            with self._lock:
                interval = max(5.0, float(self._config.cockpit_sync_interval_sec))

            self._sync_wake_event.clear()
            self._sync_wake_event.wait(timeout=interval)

    def _on_watcher_cycle(self, result: Optional[dict[str, Any]]) -> None:
        with self._lock:
            if self._watcher_daemon is not None:
                self._watcher_last_scan_at = self._watcher_daemon.last_scan_at
                if result is not None:
                    self._watcher_last_action = result
            snapshot = self._build_snapshot_locked()
        if result is not None:
            # A real or dry-run action occurred; refresh cached snapshot asynchronously.
            self._sync_wake_event.set()
        self._notify_ui(snapshot)

    # ------------------------------------------------------------------
    # Public pywebview js_api methods (exact 14-method contract)
    # ------------------------------------------------------------------

    def get_snapshot(self) -> dict[str, Any]:
        """Return the latest thread-safe state snapshot."""
        try:
            with self._lock:
                snapshot = self._build_snapshot_locked()
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def sync_now(self) -> dict[str, Any]:
        """Trigger an immediate passive cached sync (0 extra OpenAI calls)."""
        try:
            snapshot = self._perform_cached_sync()
            self._logger.info(
                "Synced Cockpit cache (%d accounts, connected=%s)",
                snapshot["pool"]["total_count"],
                snapshot["cockpit_connected"],
            )
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def refresh_account_quota(self, account_id: str) -> dict[str, Any]:
        """On-demand quota refresh for a single account with 15s per-account cooldown."""
        try:
            aid = str(account_id or "").strip()
            if not aid:
                return _err("account_id 不能为空")

            now = float(self._time_fn())
            with self._lock:
                last_ts = self._last_account_refresh.get(aid, 0.0)
                elapsed = now - last_ts
                if last_ts > 0.0 and elapsed < self._account_refresh_cooldown_sec:
                    remaining = max(1, int(round(self._account_refresh_cooldown_sec - elapsed)))
                    return _err(f"刷新过于频繁，请在 {remaining} 秒后再试")
                cfg = AppConfig.from_dict(self._config.to_dict())

            cockpit = self._make_cockpit(cfg)
            if cockpit is None:
                return _err("未找到 Cockpit CLI，无法刷新额度")

            fresh = cockpit.get_quota(aid, refresh=True)
            done_ts = float(self._time_fn())
            with self._lock:
                self._quotas[aid] = fresh
                self._last_account_refresh[aid] = done_ts
                snapshot = self._build_snapshot_locked()

            self._logger.info(
                "Refreshed quota for account %s (5h=%s%%, 7d=%s%%)",
                aid,
                fresh.hourly_remaining if fresh.hourly_remaining is not None else "?",
                fresh.weekly_remaining if fresh.weekly_remaining is not None else "?",
            )
            self._notify_ui(snapshot)
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def refresh_pool_quotas(self) -> dict[str, Any]:
        """Refresh all in-pool accounts sequentially with a 60s global cooldown guard."""
        try:
            now = float(self._time_fn())
            with self._lock:
                if self._last_pool_refresh_at > 0.0:
                    elapsed = now - self._last_pool_refresh_at
                    if elapsed < self._pool_refresh_cooldown_sec:
                        remaining = max(1, int(round(self._pool_refresh_cooldown_sec - elapsed)))
                        return _err(f"号池批量刷新冷却中，请在 {remaining} 秒后再试")
                cfg = AppConfig.from_dict(self._config.to_dict())
                target_accounts = [
                    acc for acc in self._accounts if self._is_account_in_pool(acc.id, cfg)
                ]

            if not target_accounts:
                return _err("当前号池中没有已选账号可刷新")

            cockpit = self._make_cockpit(cfg)
            if cockpit is None:
                return _err("未找到 Cockpit CLI，无法刷新号池额度")

            refreshed_count = 0
            errors: list[str] = []
            for acc in target_accounts:
                try:
                    fresh = cockpit.get_quota(acc.id, refresh=True)
                    ts = float(self._time_fn())
                    with self._lock:
                        self._quotas[acc.id] = fresh
                        self._last_account_refresh[acc.id] = ts
                    refreshed_count += 1
                except Exception as exc:
                    errors.append(f"{acc.id}: {_sanitize_text(str(exc))}")

            with self._lock:
                self._last_pool_refresh_at = float(self._time_fn())
                snapshot = self._build_snapshot_locked()

            self._logger.info(
                "Refreshed pool quotas (%d/%d succeeded)",
                refreshed_count,
                len(target_accounts),
            )
            self._notify_ui(snapshot)
            if refreshed_count == 0 and errors:
                return _err(f"号池额度刷新失败: {errors[0]}")
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def set_pool_selection(self, mode: str, selected_ids: Optional[Sequence[str]] = None) -> dict[str, Any]:
        """Switch pool mode ('all' | 'manual') and persist selected account IDs atomically."""
        try:
            norm_mode = str(mode or "").strip().lower()
            if norm_mode not in ("all", "manual"):
                return _err(f"不支持的号池模式: {mode!r}（仅支持 'all' 或 'manual'）")

            deduped = _dedupe_ids(selected_ids)
            with self._lock:
                data = self._config.to_dict()
                data["pool_mode"] = norm_mode
                # In 'all' mode, clear allowed_account_ids so all current & newly added accounts are auto-included.
                data["allowed_account_ids"] = [] if norm_mode == "all" else deduped
                new_cfg = AppConfig.from_dict(data)
                save_config(new_cfg, self._config_path)
                self._config = new_cfg
                if self._watcher_daemon is not None:
                    self._watcher_daemon.update_config(new_cfg)
                snapshot = self._build_snapshot_locked()

            self._logger.info(
                "Updated pool selection: mode=%s, selected=%d/%d",
                norm_mode,
                snapshot["pool"]["selected_count"],
                snapshot["pool"]["total_count"],
            )
            self._notify_ui(snapshot)
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def start_watcher(self, dry_run: bool = False) -> dict[str, Any]:
        """Start AutoSwitchDaemon in a managed background thread with OS single-instance lock."""
        try:
            with self._lock:
                if self._watcher_running and self._watcher_thread is not None and self._watcher_thread.is_alive():
                    return _ok(self._build_snapshot_locked())
                cfg = AppConfig.from_dict(self._config.to_dict())

            cockpit = self._make_cockpit(cfg)
            if cockpit is None:
                return _err("无法启动守护：未找到 Cockpit CLI，请先安装或启动 Cockpit Tools")

            monitor = self._make_monitor(cfg)
            continuer = self._make_continuer(cfg, monitor)
            if continuer is None:
                return _err("无法启动守护：未找到 codex.exe，请检查 Codex Desktop 安装或 codex_cli_path 配置")

            state_store = self._make_state_store(cfg)
            daemon = AutoSwitchDaemon(
                cfg,
                cockpit=cockpit,
                monitor=monitor,
                continuer=continuer,
                state=state_store,
                logger=self._logger,
                time_fn=self._time_fn,
                get_pids_fn=self._get_pids_fn,
                doctor_fn=self._doctor_fn,
            )

            stop_event = threading.Event()
            started_event = threading.Event()
            error_box: list[BaseException] = []
            dry_flag = bool(dry_run)

            def _runner() -> None:
                try:
                    daemon.run_forever(
                        dry_run=dry_flag,
                        stop_event=stop_event,
                        on_cycle=self._on_watcher_cycle,
                        on_started=started_event.set,
                    )
                except BaseException as exc:
                    error_box.append(exc)
                    started_event.set()
                    with self._lock:
                        self._watcher_last_error = _sanitize_text(str(exc))
                finally:
                    with self._lock:
                        self._watcher_running = False
                        if daemon.last_scan_at is not None:
                            self._watcher_last_scan_at = daemon.last_scan_at
                        if daemon.last_action is not None:
                            self._watcher_last_action = daemon.last_action
                        self._watcher_daemon = None
                        self._watcher_stop_event = None
                        self._watcher_thread = None
                        snap = self._build_snapshot_locked()
                    self._notify_ui(snap)

            thread = threading.Thread(
                target=_runner,
                name="codex-autoswitch-watcher",
                daemon=True,
            )

            with self._lock:
                self._watcher_daemon = daemon
                self._watcher_stop_event = stop_event
                self._watcher_thread = thread
                self._watcher_running = True
                self._watcher_dry_run = dry_flag
                self._watcher_started_at = daemon.started_at
                self._watcher_last_error = None

            thread.start()
            started_event.wait(timeout=3.0)

            if error_box:
                exc = error_box[0]
                if isinstance(exc, AlreadyRunningError):
                    return _err("已有另一个自动守护实例正在运行，请勿重复启动")
                return _err(f"守护启动失败: {exc}")

            with self._lock:
                snapshot = self._build_snapshot_locked()
            self._notify_ui(snapshot)
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def stop_watcher(self) -> dict[str, Any]:
        """Stop the running watcher thread cleanly and release the single-instance lock."""
        try:
            with self._lock:
                stop_ev = self._watcher_stop_event
                thread = self._watcher_thread

            if stop_ev is not None:
                stop_ev.set()

            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=5.0)

            with self._lock:
                if thread is None or not thread.is_alive():
                    self._watcher_running = False
                    self._watcher_daemon = None
                    self._watcher_stop_event = None
                    self._watcher_thread = None
                snapshot = self._build_snapshot_locked()

            self._notify_ui(snapshot)
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def update_config(self, partial_dict: dict[str, Any]) -> dict[str, Any]:
        """Validate partial config update, save atomically, and apply live."""
        try:
            if not isinstance(partial_dict, dict):
                return _err("配置更新参数必须是对象")

            valid_fields = {f.name for f in fields(AppConfig)}
            unknown = [k for k in partial_dict.keys() if k not in valid_fields]
            if unknown:
                return _err(f"包含未知配置项: {', '.join(unknown)}")

            with self._lock:
                merged = self._config.to_dict()
                merged.update(partial_dict)
                new_cfg = AppConfig.from_dict(merged)
                save_config(new_cfg, self._config_path)
                interval_changed = (
                    new_cfg.cockpit_sync_interval_sec != self._config.cockpit_sync_interval_sec
                )
                self._config = new_cfg
                if self._watcher_daemon is not None:
                    self._watcher_daemon.update_config(new_cfg)
                snapshot = self._build_snapshot_locked()

            if interval_changed:
                self._sync_wake_event.set()

            self._logger.info("Configuration updated and saved (%d fields)", len(partial_dict))
            self._notify_ui(snapshot)
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def reset_config_defaults(self) -> dict[str, Any]:
        """Reset risk-control & UI settings to safe defaults while preserving pool selection & paths."""
        try:
            with self._lock:
                defaults = AppConfig().to_dict()
                # Preserve current account pool selection and explicit custom paths.
                for keep_key in (
                    "pool_mode",
                    "allowed_account_ids",
                    "excluded_account_ids",
                    "codex_home",
                    "cockpit_cli_path",
                    "codex_cli_path",
                    "state_path",
                    "log_path",
                ):
                    defaults[keep_key] = getattr(self._config, keep_key)
                new_cfg = AppConfig.from_dict(defaults)
                save_config(new_cfg, self._config_path)
                self._config = new_cfg
                if self._watcher_daemon is not None:
                    self._watcher_daemon.update_config(new_cfg)
                snapshot = self._build_snapshot_locked()

            self._sync_wake_event.set()
            self._logger.info("Configuration reset to safe defaults (pool selection preserved)")
            self._notify_ui(snapshot)
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def manual_switch(
        self,
        account_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        send_continue: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Execute a one-shot manual switch (+ optional native continuation)."""
        try:
            with self._lock:
                cfg = AppConfig.from_dict(self._config.to_dict())

            cockpit = self._make_cockpit(cfg)
            if cockpit is None:
                return _err("未找到 Cockpit CLI，无法执行切号")
            monitor = self._make_monitor(cfg)
            continuer = self._make_continuer(cfg, monitor)
            if continuer is None:
                return _err("未找到 codex.exe，无法执行切号与续跑")
            state_store = self._make_state_store(cfg)

            daemon = AutoSwitchDaemon(
                cfg,
                cockpit=cockpit,
                monitor=monitor,
                continuer=continuer,
                state=state_store,
                logger=self._logger,
                time_fn=self._time_fn,
                get_pids_fn=self._get_pids_fn,
                doctor_fn=self._doctor_fn,
            )

            target_id = str(account_id).strip() if account_id else None
            resolved_thread = str(thread_id).strip() if thread_id else None

            result = daemon.manual_switch_and_continue(
                thread_id=resolved_thread,
                target_account_id=target_id,
                dry_run=bool(dry_run),
                send_continue=bool(send_continue),
            )
            snapshot = self._perform_cached_sync()
            return _ok({"result": result, "snapshot": snapshot})
        except Exception as exc:
            return _err(exc)

    def manual_wake(
        self,
        thread_id: str,
        message: Optional[str] = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Enqueue a continuation message and send `codex://threads/wake/<UUID>`."""
        try:
            canonical_tid = validate_thread_uuid(str(thread_id or "").strip())
            with self._lock:
                cfg = AppConfig.from_dict(self._config.to_dict())

            monitor = self._make_monitor(cfg)
            continuer = self._make_continuer(cfg, monitor)
            if continuer is None:
                return _err("未找到 codex.exe，无法执行原生唤醒")

            rollout_path: Optional[Path] = None
            previous_turn_id: Optional[str] = None
            try:
                for th in monitor.list_recent_user_threads(limit=20):
                    if th.thread_id.lower() == canonical_tid:
                        rollout_path = th.rollout_path
                        previous_turn_id = th.last_turn_id
                        break
            except Exception:
                pass

            prompt_text = str(message).strip() if message is not None and str(message).strip() else None
            cont_res = continuer.continue_thread(
                thread_id=canonical_tid,
                rollout_path=rollout_path,
                previous_turn_id=previous_turn_id,
                since_epoch=float(self._time_fn()),
                dry_run=bool(dry_run),
                prompt=prompt_text,
            )
            with self._lock:
                snapshot = self._build_snapshot_locked()
            self._notify_ui(snapshot)
            return _ok({"result": asdict(cont_res), "snapshot": snapshot})
        except Exception as exc:
            return _err(exc)

    def get_logs(self, limit: int = 200, level: str = "ALL") -> dict[str, Any]:
        """Return recent in-memory log entries and configured log file path."""
        try:
            with self._lock:
                log_path = Path(self._config.log_path or "data/autoswitch.log").resolve()
            entries = self._ring_handler.get_entries(limit=limit, level=level)
            return _ok({"entries": entries, "log_path": str(log_path)})
        except Exception as exc:
            return _err(exc)

    def clear_logs(self) -> dict[str, Any]:
        """Clear the in-memory log ring buffer (does not delete disk log file)."""
        try:
            self._ring_handler.clear()
            with self._lock:
                log_path = Path(self._config.log_path or "data/autoswitch.log").resolve()
            return _ok({"entries": [], "log_path": str(log_path)})
        except Exception as exc:
            return _err(exc)

    def open_logs_folder(self) -> dict[str, Any]:
        """Open the log directory in Windows File Explorer."""
        try:
            with self._lock:
                log_file = Path(self._config.log_path or "data/autoswitch.log").resolve()
            log_dir = log_file.parent
            log_dir.mkdir(parents=True, exist_ok=True)
            self._open_folder_fn(str(log_dir))
            return _ok({"path": str(log_dir)})
        except Exception as exc:
            return _err(exc)
