"""Thread-safe pywebview JS-API backend bridge for Codex AutoSwitch Desktop App.

Zero HTTP proxy, zero OpenAI traffic interception:
- Background sync reads ONLY Cockpit Tools local cached state (`refresh=False`)
  plus local `~/.codex` SQLite/JSONL snapshots.
- On-demand quota refresh (`refresh=True`) is strictly user-initiated and
  protected by per-account (15s) and global pool (60s) cooldown guards.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import random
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
    CockpitModeStatus,
    CodexStatus,
    _sanitize_text,
    compute_desired_api_pool_ids,
    detect_cockpit_mode,
    is_quota_eligible,
    is_real_account_id,
    mask_email,
)
from ..codex_monitor import CodexMonitor, ThreadActivity
from ..config import AppConfig, load_config, save_config
from ..daemon import AutoSwitchDaemon, run_doctor
from ..degradation import (
    MODELDIAL_STATUS_PAGE_URL,
    CockpitAccessLogAttributor,
    CodexFingerprintProber,
    FingerprintAssetManager,
    ModelDialStatusClient,
    canonical_model_id,
)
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


def _degradation_ttl_sec(cfg: AppConfig) -> float:
    return max(0, int(getattr(cfg, "degradation_cache_ttl_min", 0))) * 60.0


def _supports_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
    """Return True if `fn` accepts `kwarg_name` as a keyword argument (or `**kwargs`)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == kwarg_name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _format_account_health(
    raw: Optional[dict[str, Any]],
    *,
    now: float,
    ttl_sec: float,
    target_model: str,
) -> dict[str, Any]:
    want_canon = canonical_model_id(target_model)
    if not isinstance(raw, dict) or not raw:
        return {
            "verdict": "unchecked",
            "is_fresh": False,
            "is_degraded": False,
            "target_model": target_model,
            "target_rank": None,
            "predicted_model": None,
            "predicted_label": None,
            "top_candidates": [],
            "supplemental_top1": None,
            "supplemental_target_supported": None,
            "margin": None,
            "decision": None,
            "engine_mode": None,
            "wasm_rerank_applied": False,
            "top1_probability": None,
            "uncertain_reason": None,
            "probe_profile": None,
            "probes_used": 0,
            "probes_sent": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "avg_reasoning_tokens": None,
            "avg_elapsed_sec": None,
            "per_turn_reasoning_tokens": [],
            "per_turn_elapsed_sec": [],
            "format_anomaly_count": 0,
            "format_anomaly_details": [],
            "elapsed_sec": None,
            "checked_at": None,
            "source": None,
            "via_api_gateway": False,
            "gateway_upstream_model": None,
            "attributed_by": None,
            "error": None,
        }
    verdict = str(raw.get("verdict") or "unchecked")
    checked_at = raw.get("checked_at")
    age: Optional[float] = None
    if checked_at is not None:
        try:
            age = float(now) - float(checked_at)
        except (TypeError, ValueError):
            age = None
    rec_model = str(raw.get("target_model") or target_model)
    same_model = not want_canon or canonical_model_id(rec_model) == want_canon
    no_expiry = float(ttl_sec) <= 0.0
    within_ttl = True if no_expiry else (age is not None and -300.0 <= age <= max(60.0, float(ttl_sec)))
    is_fresh = bool(
        same_model
        and checked_at is not None
        and within_ttl
        and verdict not in ("unchecked", "error")
    )
    is_degraded = bool(is_fresh and verdict == "mismatch")
    return {
        "verdict": verdict,
        "is_fresh": is_fresh,
        "is_degraded": is_degraded,
        "target_model": rec_model,
        "target_rank": raw.get("target_rank"),
        "predicted_model": raw.get("predicted_model"),
        "predicted_label": raw.get("predicted_label"),
        "top_candidates": list(raw.get("top_candidates") or [])[:3],
        "supplemental_top1": raw.get("supplemental_top1"),
        "supplemental_target_supported": raw.get("supplemental_target_supported"),
        "margin": raw.get("margin"),
        "decision": raw.get("decision"),
        "engine_mode": raw.get("engine_mode"),
        "wasm_rerank_applied": bool(raw.get("wasm_rerank_applied", False)),
        "top1_probability": raw.get("top1_probability"),
        "uncertain_reason": raw.get("uncertain_reason"),
        "probe_profile": raw.get("probe_profile"),
        "probes_used": int(raw.get("probes_used") or 0),
        "probes_sent": int(raw.get("probes_sent") or 0),
        "output_tokens": int(raw.get("output_tokens") or 0),
        "reasoning_tokens": int(raw.get("reasoning_tokens") or 0),
        "avg_reasoning_tokens": raw.get("avg_reasoning_tokens"),
        "avg_elapsed_sec": raw.get("avg_elapsed_sec"),
        "per_turn_reasoning_tokens": list(raw.get("per_turn_reasoning_tokens") or []),
        "per_turn_elapsed_sec": list(raw.get("per_turn_elapsed_sec") or []),
        "format_anomaly_count": int(raw.get("format_anomaly_count") or 0),
        "format_anomaly_details": list(raw.get("format_anomaly_details") or [])[:6],
        "elapsed_sec": raw.get("elapsed_sec"),
        "checked_at": float(checked_at) if checked_at is not None else None,
        "source": raw.get("source"),
        "via_api_gateway": bool(raw.get("via_api_gateway", False)),
        "gateway_upstream_model": raw.get("gateway_upstream_model"),
        "attributed_by": raw.get("attributed_by"),
        "error": _sanitize_text(str(raw["error"])) if raw.get("error") else None,
    }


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
        status_client_factory: Optional[Callable[[AppConfig], ModelDialStatusClient]] = None,
        prober_factory: Optional[Callable[[AppConfig], Optional[CodexFingerprintProber]]] = None,
        attributor_factory: Optional[Callable[[AppConfig], CockpitAccessLogAttributor]] = None,
        mode_detector_fn: Optional[Callable[[AppConfig], CockpitModeStatus]] = None,
        random_fn: Optional[Callable[[float, float], float]] = None,
        account_refresh_cooldown_sec: float = 15.0,
        pool_refresh_cooldown_sec: float = 60.0,
        auto_start_sync: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._sync_op_lock = threading.Lock()
        self._time_fn = time_fn or time.time
        self._random_fn = random_fn or random.uniform
        self._get_pids_fn = get_pids_fn or get_running_codex_pids
        self._check_uri_fn = check_uri_fn or check_codex_uri_registered
        self._find_codex_cli_fn = find_codex_cli_fn or find_codex_cli
        self._doctor_fn = doctor_fn or run_doctor
        self._open_folder_fn = open_folder_fn or self._default_open_folder
        self._status_client_factory = status_client_factory
        self._prober_factory = prober_factory
        self._attributor_factory = attributor_factory
        self._mode_detector_fn = mode_detector_fn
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
        self._on_open_totp_helper: Optional[Callable[[], None]] = None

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

        # ModelDial live status & local degradation fingerprint probe state
        self._modeldial_status: Optional[dict[str, Any]] = None
        self._modeldial_refreshing: bool = False
        self._modeldial_last_force_at: float = 0.0
        self._probe_lock = threading.Lock()
        self._probe_thread: Optional[threading.Thread] = None
        self._probe_stop_event = threading.Event()
        self._probe_busy: bool = False
        self._probe_mode: str = "idle"
        self._probe_current_account_id: Optional[str] = None
        self._probe_progress_done: int = 0
        self._probe_progress_total: int = 0
        self._probe_round_done: int = 0
        self._probe_round_total: int = 0
        self._probe_message: str = ""
        self._probe_last_summary: Optional[str] = None

        # Cockpit operating mode (single_account vs api_gateway) & API pool sync state
        self._cockpit_mode_status: CockpitModeStatus = CockpitModeStatus(
            mode="single_account",
            reason="等待同步检测 Cockpit 运行模式",
        )
        self._api_service_members: list[str] = []
        self._api_pool_sync_lock = threading.Lock()
        self._api_pool_last_sync_at: Optional[float] = None
        self._api_pool_last_sync_summary: Optional[str] = None
        self._api_pool_last_sync_error: Optional[str] = None

        # Load any existing disk-cached ModelDial live status (0 network calls)
        try:
            self._modeldial_status = self._make_status_client(self._config).get_cached()
        except Exception:
            self._modeldial_status = None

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

    def _fingerprint_cache_dir(self, config: AppConfig) -> Path:
        state_file = self._resolve_runtime_path(config.state_path, "data/state.json")
        return state_file.parent / "fingerprint"

    def _make_status_client(self, config: AppConfig) -> ModelDialStatusClient:
        if self._status_client_factory is not None:
            return self._status_client_factory(config)
        state_file = self._resolve_runtime_path(config.state_path, "data/state.json")
        cache_file = state_file.parent / "modeldial_status_cache.json"
        return ModelDialStatusClient(cache_path=cache_file, time_fn=self._time_fn)

    def _make_asset_manager(self, config: AppConfig) -> FingerprintAssetManager:
        return FingerprintAssetManager(self._fingerprint_cache_dir(config), logger=self._logger)

    def _make_prober(self, config: AppConfig) -> Optional[CodexFingerprintProber]:
        if self._prober_factory is not None:
            return self._prober_factory(config)
        codex_cli = self._find_codex_cli_fn(config.codex_cli_path)
        if codex_cli is None:
            return None
        return CodexFingerprintProber(
            codex_cli=codex_cli,
            asset_manager=self._make_asset_manager(config),
            codex_home=resolve_codex_home(config.codex_home),
            logger=self._logger,
            time_fn=self._time_fn,
        )

    def _make_attributor(self, config: AppConfig) -> CockpitAccessLogAttributor:
        if self._attributor_factory is not None:
            return self._attributor_factory(config)
        return CockpitAccessLogAttributor(logger=self._logger)

    def _detect_cockpit_mode(self, config: AppConfig) -> CockpitModeStatus:
        if self._mode_detector_fn is not None:
            return self._mode_detector_fn(config)
        return detect_cockpit_mode(resolve_codex_home(config.codex_home))

    # ------------------------------------------------------------------
    # Lifecycle hooks for app.py (hidden from pywebview JS API)
    # ------------------------------------------------------------------

    def attach_window(
        self,
        window: Any,
        on_state_change: Optional[Callable[[dict[str, Any]], None]] = None,
        on_open_totp_helper: Optional[Callable[[], None]] = None,
    ) -> None:
        with self._lock:
            self._window = window
            self._on_state_change = on_state_change
            self._on_open_totp_helper = on_open_totp_helper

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
        self._probe_stop_event.set()
        thread = self._sync_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.1, float(timeout)))
        self._sync_thread = None
        probe_thread = self._probe_thread
        if probe_thread is not None and probe_thread.is_alive() and probe_thread is not threading.current_thread():
            probe_thread.join(timeout=max(0.1, float(timeout)))
        self._probe_thread = None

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
            self._on_open_totp_helper = None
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

        now = float(self._time_fn())
        # Read persistent state summary & cached degradation health
        try:
            st_store = self._make_state_store(cfg)
            raw_state = st_store.get_summary(now=now)
            health_map = st_store.get_all_account_health()
        except Exception:
            raw_state = {}
            health_map = {}

        ttl_sec = _degradation_ttl_sec(cfg)
        target_model = str(cfg.degradation_target_model or "gpt-6.3-astra")
        health_counts = {"healthy": 0, "near": 0, "uncertain": 0, "degraded": 0, "unchecked": 0}
        degraded_ids: set[str] = set()
        verified_ok_ids: set[str] = set()
        api_member_set = set(self._api_service_members)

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

            health_obj = _format_account_health(
                health_map.get(acc.id),
                now=now,
                ttl_sec=ttl_sec,
                target_model=target_model,
            )
            if health_obj["is_fresh"]:
                if health_obj["verdict"] == "match":
                    health_counts["healthy"] += 1
                    verified_ok_ids.add(acc.id)
                elif health_obj["verdict"] == "near":
                    health_counts["near"] += 1
                    verified_ok_ids.add(acc.id)
                elif health_obj["verdict"] == "uncertain":
                    health_counts["uncertain"] += 1
                elif health_obj["verdict"] == "mismatch":
                    health_counts["degraded"] += 1
                    degraded_ids.add(acc.id)
                else:
                    health_counts["unchecked"] += 1
            else:
                health_counts["unchecked"] += 1

            account_rows.append(
                {
                    "id": acc.id,
                    "email_masked": masked,
                    "plan": acc.plan,
                    "tags": list(acc.tags or []),
                    "is_current": bool(current_id and acc.id == current_id),
                    "in_pool": in_pool,
                    "in_api_pool": bool(acc.id in api_member_set),
                    "quota_status": quota_status,
                    "quota_updated_at": quota_updated_at,
                    "hourly_remaining": hourly_rem,
                    "hourly_reset_at": hourly_reset,
                    "weekly_remaining": weekly_rem,
                    "weekly_reset_at": weekly_reset,
                    "reset_credits_available": reset_credits,
                    "eligible": eligible,
                    "health": health_obj,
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

        try:
            asset_info = self._make_asset_manager(cfg).get_info(target_model=target_model)
        except Exception:
            asset_info = {"ready": False, "model_count": 0, "target_supported": None}

        modeldial_status = (
            dict(self._modeldial_status)
            if isinstance(self._modeldial_status, dict)
            else {
                "available": False,
                "product": "codex",
                "source_url": MODELDIAL_STATUS_PAGE_URL,
                "official_health": "unknown",
                "fingerprint_status": "unknown",
                "error": None,
            }
        )
        modeldial_status["refreshing"] = bool(self._modeldial_refreshing)

        desired_api_ids = compute_desired_api_pool_ids(
            self._accounts,
            cfg,
            degraded_ids,
            verified_ok_ids=verified_ok_ids,
        )
        desired_api_set = set(desired_api_ids)
        if cfg.api_pool_remove_excluded:
            api_in_sync = api_member_set == desired_api_set
        else:
            api_in_sync = desired_api_set.issubset(api_member_set)
        mode_st = self._cockpit_mode_status

        return {
            "app_version": __version__,
            "cockpit_connected": bool(self._cockpit_connected),
            "cockpit_error": self._cockpit_error,
            "cockpit_mode": {
                "mode": mode_st.mode,
                "api_takeover_active": bool(mode_st.api_takeover_active),
                "api_service_enabled": bool(mode_st.api_service_enabled),
                "api_service_port": mode_st.api_service_port,
                "api_gateway_mode": mode_st.api_gateway_mode,
                "codex_model_provider": mode_st.codex_model_provider,
                "codex_base_url": mode_st.codex_base_url,
                "codex_auth_mode": mode_st.codex_auth_mode,
                "reason": mode_st.reason,
                "api_members": list(self._api_service_members),
                "api_member_count": len(self._api_service_members),
                "desired_member_count": len(desired_api_ids),
                "in_sync": bool(api_in_sync),
                "last_sync_at": self._api_pool_last_sync_at,
                "last_sync_summary": self._api_pool_last_sync_summary,
                "last_sync_error": self._api_pool_last_sync_error,
            },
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
            "modeldial_status": modeldial_status,
            "degradation": {
                "enabled": bool(cfg.degradation_enabled),
                "target_model": target_model,
                "busy": bool(self._probe_busy),
                "mode": self._probe_mode,
                "current_account_id": self._probe_current_account_id,
                "progress_done": int(self._probe_progress_done),
                "progress_total": int(self._probe_progress_total),
                "round_done": int(self._probe_round_done),
                "round_total": int(self._probe_round_total),
                "message": self._probe_message,
                "last_summary": self._probe_last_summary,
                "asset_ready": bool(asset_info.get("ready", False)),
                "asset_model_count": int(asset_info.get("model_count", 0) or 0),
                "target_supported": asset_info.get("target_supported"),
                "counts": health_counts,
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
            api_members: Optional[list[str]] = None

            try:
                mode_status = self._detect_cockpit_mode(cfg)
            except Exception as exc:
                self._logger.debug("Cockpit mode detection failed: %s", exc)
                mode_status = CockpitModeStatus(mode="single_account", reason="运行模式检测异常")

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
                        list_members_fn = getattr(cockpit, "list_api_service_members", None)
                        if callable(list_members_fn):
                            try:
                                api_members = list(list_members_fn())
                            except Exception as exc:
                                self._logger.debug("API service members read skipped: %s", exc)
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
                self._cockpit_mode_status = mode_status
                self._codex_cli_found = codex_cli_found
                self._codex_uri_registered = codex_uri_registered
                self._desktop_pids = desktop_pids
                self._app_server_pids = app_server_pids
                self._current_account_id = current_account_id
                self._desktop_running = desktop_running
                if cockpit_connected:
                    self._accounts = accounts
                    self._quotas = quotas
                    if api_members is not None:
                        self._api_service_members = api_members
                self._threads = threads
                self._last_sync_at = now
                self._sync_in_progress = False
                snapshot = self._build_snapshot_locked()

            if (
                cockpit_connected
                and mode_status.mode == "api_gateway"
                and cfg.api_pool_auto_sync
            ):
                synced_snap = self._reconcile_api_service_pool(
                    cfg,
                    force=False,
                    reason="auto_sync",
                )
                if synced_snap is not None:
                    snapshot = synced_snap

            self._notify_ui(snapshot)
            return snapshot

    def _maybe_refresh_modeldial_background(self) -> None:
        with self._lock:
            cfg = AppConfig.from_dict(self._config.to_dict())
            if not cfg.modeldial_status_enabled or self._modeldial_refreshing:
                return
            cached = self._modeldial_status
            ttl_sec = max(5, int(cfg.modeldial_status_interval_min)) * 60.0
            now = float(self._time_fn())
            if cached and cached.get("available") and (now - float(cached.get("fetched_at") or 0.0)) < ttl_sec:
                return
            self._modeldial_refreshing = True

        def _worker() -> None:
            try:
                client = self._make_status_client(cfg)
                st = client.get_status(ttl_sec=ttl_sec, force=False)
                with self._lock:
                    self._modeldial_status = st
                    self._modeldial_refreshing = False
                    snap = self._build_snapshot_locked()
                self._notify_ui(snap)
            except Exception as exc:
                self._logger.debug("ModelDial background status fetch failed: %s", exc)
                with self._lock:
                    self._modeldial_refreshing = False

        threading.Thread(target=_worker, name="modeldial-status-fetch", daemon=True).start()

    def _sync_loop(self) -> None:
        # Initial sync immediately upon startup
        while not self._sync_stop_event.is_set():
            try:
                self._perform_cached_sync()
                self._maybe_refresh_modeldial_background()
            except Exception as exc:
                self._logger.error("Background Cockpit sync error: %s", _sanitize_text(str(exc)))
                with self._lock:
                    self._sync_in_progress = False

            with self._lock:
                interval = max(5.0, float(self._config.cockpit_sync_interval_sec))

            self._sync_wake_event.clear()
            self._sync_wake_event.wait(timeout=interval)

    def _on_watcher_cycle(self, result: Optional[dict[str, Any]]) -> None:
        to_check_account_id: Optional[str] = None
        with self._lock:
            if self._watcher_daemon is not None:
                self._watcher_last_scan_at = self._watcher_daemon.last_scan_at
                if result is not None:
                    self._watcher_last_action = result
            cfg = AppConfig.from_dict(self._config.to_dict())
            if (
                isinstance(result, dict)
                and cfg.degradation_enabled
                and cfg.degradation_check_after_switch
                and result.get("action") in ("switched", "proactive_switch")
                and result.get("to_account_id")
            ):
                to_check_account_id = str(result["to_account_id"])
            snapshot = self._build_snapshot_locked()
        if result is not None:
            # A real or dry-run action occurred; refresh cached snapshot asynchronously.
            self._sync_wake_event.set()
        self._notify_ui(snapshot)
        if to_check_account_id:
            self._schedule_post_switch_probe(to_check_account_id)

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
            synced = self._reconcile_api_service_pool(new_cfg, force=False, reason="pool_selection")
            if synced is not None:
                snapshot = synced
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
            synced = self._reconcile_api_service_pool(new_cfg, force=False, reason="config_update")
            if synced is not None:
                snapshot = synced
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
            if (
                not dry_run
                and cfg.degradation_enabled
                and cfg.degradation_check_after_switch
                and isinstance(result, dict)
                and result.get("to_account_id")
            ):
                self._schedule_post_switch_probe(str(result["to_account_id"]))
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

    # ------------------------------------------------------------------
    # ModelDial Live Status & Local Degradation Fingerprint Probing
    # ------------------------------------------------------------------

    def _has_running_codex_threads(self, cfg: AppConfig) -> bool:
        try:
            monitor = self._make_monitor(cfg)
            threads = monitor.list_recent_user_threads(limit=10)
            return any(bool(th.is_running) for th in threads)
        except Exception:
            return False

    def _account_label_locked(self, account_id: Optional[str]) -> str:
        if not account_id:
            return "<unknown>"
        for acc in self._accounts:
            if acc.id == account_id:
                return mask_email(acc.email)
        return str(account_id)

    def _schedule_post_switch_probe(self, account_id: str) -> None:
        aid = str(account_id or "").strip()
        if not is_real_account_id(aid):
            return
        with self._lock:
            cfg = AppConfig.from_dict(self._config.to_dict())
            if not cfg.degradation_enabled or not cfg.degradation_check_after_switch:
                return
            if self._probe_busy or self._cockpit_mode_status.mode == "api_gateway":
                return
        # Skip if already fresh within TTL
        try:
            now = float(self._time_fn())
            rec = self._make_state_store(cfg).get_account_health(aid)
            formatted = _format_account_health(
                rec,
                now=now,
                ttl_sec=_degradation_ttl_sec(cfg),
                target_model=cfg.degradation_target_model,
            )
            if formatted["is_fresh"]:
                return
        except Exception:
            pass

        def _delayed() -> None:
            if self._sync_stop_event.wait(timeout=3.0):
                return
            self._start_probe_worker(
                account_ids=[aid],
                mode="post_switch",
                allow_switch=False,
            )

        threading.Thread(target=_delayed, name="post-switch-degradation-probe", daemon=True).start()

    def _build_scan_targets(
        self,
        cfg: AppConfig,
        *,
        only_untested: bool,
    ) -> list[str]:
        now = float(self._time_fn())
        ttl_sec = _degradation_ttl_sec(cfg)
        target_model = str(cfg.degradation_target_model or "gpt-6.3-astra")
        try:
            health_map = self._make_state_store(cfg).get_all_account_health()
        except Exception:
            health_map = {}

        with self._lock:
            current_id = self._current_account_id
            accounts = list(self._accounts)
            quotas = dict(self._quotas)

        candidates: list[tuple[int, float, int, str]] = []
        for acc in accounts:
            if not is_real_account_id(acc.id):
                continue
            if not self._is_account_in_pool(acc.id, cfg):
                continue
            q = quotas.get(acc.id)
            hourly = q.hourly_remaining if q is not None else None
            # Skip accounts with confirmed 0% 5h quota so we don't trigger limit errors on probe
            if hourly is not None and hourly <= 0:
                continue
            h_obj = _format_account_health(
                health_map.get(acc.id),
                now=now,
                ttl_sec=ttl_sec,
                target_model=target_model,
            )
            if only_untested and h_obj["is_fresh"]:
                continue
            is_cur = 0 if (current_id and acc.id == current_id) else 1
            checked_at = float(h_obj["checked_at"] or 0.0)
            hourly_sort = -(hourly if hourly is not None else 50)
            candidates.append((is_cur, checked_at, hourly_sort, acc.id))

        # Order: current account first (0 switch), then never-tested/oldest, then highest quota
        candidates.sort()
        return [aid for _, _, _, aid in candidates]

    def _start_probe_worker(
        self,
        *,
        account_ids: list[str],
        mode: str,
        allow_switch: bool,
    ) -> tuple[bool, str]:
        if not account_ids:
            return False, "没有需要检测的账号"

        with self._lock:
            if self._probe_busy:
                return False, "当前已有降智检测正在进行，请等待完成或先停止巡检"
            cfg = AppConfig.from_dict(self._config.to_dict())
            self._probe_stop_event.clear()
            self._probe_busy = True
            self._probe_mode = mode
            self._probe_current_account_id = account_ids[0]
            self._probe_progress_done = 0
            self._probe_progress_total = len(account_ids)
            self._probe_round_done = 0
            self._probe_round_total = 2
            self._probe_message = f"准备检测 {self._account_label_locked(account_ids[0])}…"
            snap = self._build_snapshot_locked()
        self._notify_ui(snap)

        def _worker() -> None:
            raw_original_bound_id: Optional[str] = None
            original_bound_id: Optional[str] = None
            switched_away = False
            cockpit: Optional[CockpitClient] = None
            done_count = 0
            match_count = 0
            uncertain_count = 0
            degraded_count = 0
            err_count = 0
            interrupted_reason: Optional[str] = None

            try:
                prober = self._make_prober(cfg)
                if prober is None:
                    raise RuntimeError("未找到 codex.exe，无法运行降智指纹检测")

                cockpit = self._make_cockpit(cfg)
                if cockpit is not None:
                    try:
                        raw_original_bound_id = cockpit.codex_status().bound_account_id
                    except Exception:
                        raw_original_bound_id = self._current_account_id
                else:
                    raw_original_bound_id = self._current_account_id

                raw_bound_clean = str(raw_original_bound_id or "").strip()
                if is_real_account_id(raw_original_bound_id):
                    original_bound_id = raw_bound_clean
                else:
                    original_bound_id = None

                state_store = self._make_state_store(cfg)
                active_bound_id = original_bound_id
                probe_profile = str(getattr(cfg, "degradation_probe_profile", "review") or "review")

                for idx, aid in enumerate(account_ids):
                    if self._probe_stop_event.is_set():
                        interrupted_reason = "已手动停止巡检"
                        break

                    if not is_real_account_id(aid):
                        self._logger.warning("Skipping degradation probe for pseudo/invalid account ID: %r", aid)
                        continue

                    with self._lock:
                        label = self._account_label_locked(aid)
                        self._probe_current_account_id = aid
                        self._probe_progress_done = idx
                        self._probe_round_done = 0
                        self._probe_round_total = 3
                        self._probe_message = f"正在检测 ({idx + 1}/{len(account_ids)}) {label}…"
                        s = self._build_snapshot_locked()
                    self._notify_ui(s)

                    need_switch = bool(active_bound_id != aid)
                    if need_switch:
                        if raw_bound_clean == "__api_service__":
                            interrupted_reason = (
                                "检测到 Cockpit 处于 API 网关接管状态（__api_service__），"
                                "已跳过静默切号检测以免破坏网关绑定"
                            )
                            self._logger.warning(interrupted_reason)
                            break
                        if not allow_switch:
                            self._logger.info("Skipping post-switch probe for %s (account changed)", aid)
                            continue
                        if cockpit is None:
                            raise RuntimeError("未找到 Cockpit CLI，无法切换检测非当前账号")
                        if self._has_running_codex_threads(cfg):
                            interrupted_reason = "检测到 Codex 正在执行任务，已暂停非当前账号巡检"
                            self._logger.warning(interrupted_reason)
                            break

                        self._logger.info(
                            "Degradation scan switching silently (no desktop relaunch) to %s (%s)",
                            aid,
                            label,
                        )
                        cockpit.switch_account(aid, launch=False)
                        active_bound_id = aid
                        switched_away = True
                        if self._probe_stop_event.wait(timeout=1.5):
                            interrupted_reason = "已手动停止巡检"
                            break

                    def _on_round(done_r: int, total_r: int, _aid: str = aid, _idx: int = idx, _lbl: str = label) -> None:
                        with self._lock:
                            self._probe_round_done = done_r
                            self._probe_round_total = total_r
                            self._probe_message = (
                                f"检测 ({_idx + 1}/{len(account_ids)}) {_lbl} · 探针第 {done_r}/{total_r} 轮…"
                            )
                            s_r = self._build_snapshot_locked()
                        self._notify_ui(s_r)

                    try:
                        probe_kwargs: dict[str, Any] = {
                            "target_model": cfg.degradation_target_model,
                            "reasoning_effort": cfg.degradation_reasoning_effort,
                            "source": mode,
                            "stop_event": self._probe_stop_event,
                            "on_progress": _on_round,
                        }
                        if _supports_kwarg(prober.probe_current_account, "probe_profile"):
                            probe_kwargs["probe_profile"] = probe_profile
                        res = prober.probe_current_account(**probe_kwargs)
                        state_store.record_account_health(aid, res)
                        done_count += 1
                        verdict = str(res.get("verdict") or "")
                        if verdict in ("match", "near"):
                            match_count += 1
                        elif verdict == "uncertain":
                            uncertain_count += 1
                        elif verdict == "mismatch":
                            degraded_count += 1
                        else:
                            err_count += 1
                        self._logger.info(
                            "Degradation probe finished for %s (%s): target=%s verdict=%s top1=%s rank=%s probes=%s/%s (%.1fs)",
                            aid,
                            label,
                            cfg.degradation_target_model,
                            verdict,
                            res.get("predicted_label") or "-",
                            res.get("target_rank"),
                            res.get("probes_used"),
                            res.get("probes_sent"),
                            float(res.get("elapsed_sec") or 0.0),
                        )
                    except InterruptedError:
                        interrupted_reason = "已手动停止巡检"
                        break
                    except Exception as exc:
                        err_count += 1
                        safe_err = _sanitize_text(str(exc))
                        self._logger.warning("Degradation probe failed for %s (%s): %s", aid, label, safe_err)
                        try:
                            state_store.record_account_health(
                                aid,
                                {
                                    "checked_at": float(self._time_fn()),
                                    "target_model": cfg.degradation_target_model,
                                    "verdict": "error",
                                    "error": safe_err,
                                    "source": mode,
                                },
                            )
                        except Exception:
                            pass

                    # Staggered anti-risk delay before next account
                    if idx + 1 < len(account_ids) and not self._probe_stop_event.is_set():
                        delay = max(2.0, float(cfg.degradation_scan_delay_sec)) + float(
                            self._random_fn(0.0, 5.0)
                        )
                        with self._lock:
                            self._probe_progress_done = idx + 1
                            self._probe_message = f"防风控间隔冷却 {delay:.0f}s 后继续下一账号…"
                            s_w = self._build_snapshot_locked()
                        self._notify_ui(s_w)
                        if self._probe_stop_event.wait(timeout=delay):
                            interrupted_reason = "已手动停止巡检"
                            break
            except Exception as exc:
                safe_err = _sanitize_text(str(exc))
                interrupted_reason = f"检测失败：{safe_err}"
                self._logger.error("Degradation probe worker error: %s", safe_err)
            finally:
                # CRITICAL: Always restore the originally bound account if we switched during scan,
                # but NEVER attempt to switch back to a pseudo/placeholder ID like `__api_service__`!
                if switched_away and cockpit is not None:
                    if is_real_account_id(original_bound_id):
                        try:
                            self._logger.info(
                                "Restoring originally bound account %s after degradation scan",
                                original_bound_id,
                            )
                            cockpit.switch_account(str(original_bound_id), launch=False)
                        except Exception as exc:
                            self._logger.error(
                                "Failed to restore original account %s after scan: %s",
                                original_bound_id,
                                _sanitize_text(str(exc)),
                            )
                    else:
                        self._logger.warning(
                            "Skipped restoring original account after degradation scan: initial bound ID was non-real/placeholder (%r)",
                            raw_original_bound_id,
                        )

                summary_parts = [f"已完成 {done_count}/{len(account_ids)}"]
                if match_count:
                    summary_parts.append(f"满血/相近 {match_count}")
                if uncertain_count:
                    summary_parts.append(f"边界待复核 {uncertain_count}")
                if degraded_count:
                    summary_parts.append(f"疑似降智 {degraded_count}")
                if err_count:
                    summary_parts.append(f"异常 {err_count}")
                if interrupted_reason:
                    summary_parts.append(interrupted_reason)
                summary_text = " · ".join(summary_parts)

                with self._lock:
                    self._probe_busy = False
                    self._probe_mode = "idle"
                    self._probe_current_account_id = None
                    self._probe_progress_done = done_count
                    self._probe_round_done = 0
                    self._probe_round_total = 0
                    self._probe_message = ""
                    self._probe_last_summary = summary_text
                    final_snap = self._build_snapshot_locked()
                synced = self._reconcile_api_service_pool(cfg, force=False, reason="probe_complete")
                if synced is not None:
                    final_snap = synced
                self._notify_ui(final_snap)

        thread = threading.Thread(target=_worker, name=f"codex-degradation-{mode}", daemon=True)
        with self._lock:
            self._probe_thread = thread
        thread.start()
        return True, "started"

    def _is_api_gateway_mode(self, cfg: AppConfig) -> bool:
        try:
            mode_st = self._detect_cockpit_mode(cfg)
            with self._lock:
                self._cockpit_mode_status = mode_st
            return mode_st.mode == "api_gateway"
        except Exception:
            with self._lock:
                return self._cockpit_mode_status.mode == "api_gateway"

    def _start_api_gateway_probe_worker(
        self,
        *,
        mode: str,
        only_untested: bool = False,
        target_accounts_goal: Optional[int] = None,
    ) -> tuple[bool, str]:
        """Run non-disruptive probes through Cockpit's active local API gateway.

        Does not switch accounts, does not interrupt running API tasks, attributes each
        probe turn via read-only `codex_local_access_logs.sqlite`, and automatically
        evicts any newly detected degraded (`mismatch`) account from Cockpit's API pool.
        """
        with self._lock:
            if self._probe_busy:
                return False, "当前已有降智检测正在进行，请等待完成或先停止测试"
            cfg = AppConfig.from_dict(self._config.to_dict())
            api_members = list(self._api_service_members)

        cockpit = self._make_cockpit(cfg)
        if cockpit is not None:
            list_fn = getattr(cockpit, "list_api_service_members", None)
            if callable(list_fn):
                try:
                    api_members = list(list_fn())
                    with self._lock:
                        self._api_service_members = list(api_members)
                except Exception:
                    pass

        if not api_members:
            return False, "当前 Cockpit API 号池为空，请先同步至少 1 个账号进 API 号池再执行网关抽检"

        attributor = self._make_attributor(cfg)
        if not attributor.is_available():
            return (
                False,
                "未找到 Cockpit 本地 API 网关日志数据库（codex_local_access_logs.sqlite），请确认 Cockpit 本地 API 网关已启用",
            )

        skip_ids: set[str] = set()
        if only_untested:
            now = float(self._time_fn())
            ttl_sec = _degradation_ttl_sec(cfg)
            target_model = str(cfg.degradation_target_model or "gpt-6.3-astra")
            try:
                health_map = self._make_state_store(cfg).get_all_account_health()
            except Exception:
                health_map = {}
            for aid in api_members:
                h_obj = _format_account_health(
                    health_map.get(aid),
                    now=now,
                    ttl_sec=ttl_sec,
                    target_model=target_model,
                )
                if h_obj["is_fresh"]:
                    skip_ids.add(aid)
            if set(api_members).issubset(skip_ids):
                return (
                    False,
                    "当前 API 号池内所有账号均已有有效检测结果，暂无未测账号（可点「API 池全量抽检」重新抽检）",
                )

        if target_accounts_goal == 1:
            max_rounds = 6
        else:
            remaining_target_count = max(1, len(api_members) - len(skip_ids))
            max_rounds = min(24, max(6, remaining_target_count * 3))

        with self._lock:
            if self._probe_busy:
                return False, "当前已有降智检测正在进行，请等待完成或先停止测试"
            self._probe_stop_event.clear()
            self._probe_busy = True
            self._probe_mode = mode
            self._probe_current_account_id = None
            self._probe_progress_done = 0
            self._probe_progress_total = max_rounds
            self._probe_round_done = 0
            self._probe_round_total = max_rounds
            self._probe_message = f"准备通过本地 API 网关无干扰抽检（最多 {max_rounds} 轮，不影响正在进行的任务）…"
            snap = self._build_snapshot_locked()
        self._notify_ui(snap)

        def _worker() -> None:
            scored_count = 0
            match_count = 0
            uncertain_count = 0
            degraded_count = 0
            err_count = 0
            evicted_count = 0
            rounds_sent = 0
            stop_note: Optional[str] = None

            try:
                prober = self._make_prober(cfg)
                if prober is None:
                    raise RuntimeError("未找到 codex.exe，无法运行 API 网关无干扰抽检")
                state_store = self._make_state_store(cfg)
                probe_profile = str(getattr(cfg, "degradation_probe_profile", "review") or "review")

                def _on_turn(ev: dict[str, Any]) -> None:
                    phase = str(ev.get("phase") or "")
                    rnd = int(ev.get("round") or 0)
                    cap = int(ev.get("max_rounds") or max_rounds)
                    aid = ev.get("account_id")
                    with self._lock:
                        self._probe_current_account_id = str(aid) if aid else None
                        self._probe_progress_done = max(0, rnd - (1 if phase == "probing" else 0))
                        self._probe_progress_total = cap
                        self._probe_round_done = rnd
                        self._probe_round_total = cap
                        lbl = self._account_label_locked(str(aid)) if aid else ""
                        if phase == "probing":
                            self._probe_message = f"API 网关无干扰抽检 · 发送第 {rnd}/{cap} 轮探针…"
                        elif phase == "attributed":
                            bc = int(ev.get("bucket_count") or 1)
                            self._probe_message = f"API 网关抽检 ({rnd}/{cap}) · 日志归因至 {lbl}（已采集 {bc} 轮样本）"
                        elif phase == "redundant":
                            self._probe_message = f"API 网关抽检 ({rnd}/{cap}) · 路由至已测账号 {lbl}"
                        elif phase == "unattributed":
                            self._probe_message = f"API 网关抽检 ({rnd}/{cap}) · 等待本地日志归因…"
                        elif phase == "scored":
                            v = str(ev.get("verdict") or "")
                            if v == "mismatch":
                                v_txt = "疑似降智"
                            elif v in ("match", "near"):
                                v_txt = "满血/相近"
                            elif v == "uncertain":
                                v_txt = "边界待复核"
                            else:
                                v_txt = "异常"
                            self._probe_message = f"API 网关抽检 ({rnd}/{cap}) · {lbl} 结论：{v_txt}"
                        s_t = self._build_snapshot_locked()
                    self._notify_ui(s_t)

                def _on_account_scored(aid: str, rec: dict[str, Any]) -> None:
                    nonlocal scored_count, match_count, uncertain_count, degraded_count, err_count, evicted_count
                    state_store.record_account_health(aid, rec)
                    scored_count += 1
                    verdict = str(rec.get("verdict") or "")
                    if verdict in ("match", "near"):
                        match_count += 1
                    elif verdict == "uncertain":
                        uncertain_count += 1
                    elif verdict == "mismatch":
                        degraded_count += 1
                    else:
                        err_count += 1

                    with self._lock:
                        label = self._account_label_locked(aid)
                        was_in_api = aid in set(self._api_service_members)
                    self._logger.info(
                        "API gateway probe attributed & scored %s (%s): target=%s verdict=%s top1=%s upstream=%s probes=%s/%s (%.1fs)",
                        aid,
                        label,
                        cfg.degradation_target_model,
                        verdict,
                        rec.get("predicted_label") or "-",
                        rec.get("gateway_upstream_model") or "-",
                        rec.get("probes_used"),
                        rec.get("probes_sent"),
                        float(rec.get("elapsed_sec") or 0.0),
                    )
                    # Immediately reconcile API pool so newly detected degraded accounts are evicted right away!
                    synced_now = self._reconcile_api_service_pool(cfg, force=False, reason="api_gateway_probe")
                    with self._lock:
                        still_in_api = aid in set(self._api_service_members)
                        if verdict == "mismatch" and was_in_api and not still_in_api:
                            evicted_count += 1
                            self._logger.warning(
                                "Auto-evicted suspected degraded account %s (%s) from live Cockpit API pool",
                                aid,
                                label,
                            )
                        snap_now = synced_now if synced_now is not None else self._build_snapshot_locked()
                    self._notify_ui(snap_now)

                gw_kwargs: dict[str, Any] = {
                    "target_model": cfg.degradation_target_model,
                    "reasoning_effort": cfg.degradation_reasoning_effort,
                    "source": mode,
                    "max_rounds": max_rounds,
                    "target_accounts_goal": target_accounts_goal,
                    "known_pool_ids": api_members,
                    "skip_already_tested_ids": skip_ids,
                    "inter_turn_delay_sec": min(4.0, max(1.0, float(cfg.degradation_scan_delay_sec) * 0.25)),
                    "stop_event": self._probe_stop_event,
                    "on_turn": _on_turn,
                    "on_account_scored": _on_account_scored,
                }
                if _supports_kwarg(prober.probe_via_api_gateway, "probe_profile"):
                    gw_kwargs["probe_profile"] = probe_profile
                sweep = prober.probe_via_api_gateway(attributor, **gw_kwargs)
                rounds_sent = int(sweep.get("rounds_sent") or 0)
                stop_note = sweep.get("error") or sweep.get("stop_reason")
            except Exception as exc:
                safe_err = _sanitize_text(str(exc))
                stop_note = f"抽检失败：{safe_err}"
                self._logger.error("API gateway probe worker error: %s", safe_err)
            finally:
                parts = [f"API 网关抽检：已测 {scored_count} 个（共 {rounds_sent} 轮）"]
                if match_count:
                    parts.append(f"满血/相近 {match_count}")
                if uncertain_count:
                    parts.append(f"边界待复核 {uncertain_count}")
                if degraded_count:
                    evict_txt = f"（已自动移出 API 池 {evicted_count} 个）" if evicted_count else ""
                    parts.append(f"疑似降智 {degraded_count}{evict_txt}")
                if err_count:
                    parts.append(f"异常 {err_count}")
                if stop_note:
                    parts.append(str(stop_note))
                summary_text = " · ".join(parts)

                with self._lock:
                    self._probe_busy = False
                    self._probe_mode = "idle"
                    self._probe_current_account_id = None
                    self._probe_progress_done = rounds_sent
                    self._probe_round_done = 0
                    self._probe_round_total = 0
                    self._probe_message = ""
                    self._probe_last_summary = summary_text
                    final_snap = self._build_snapshot_locked()
                synced = self._reconcile_api_service_pool(cfg, force=False, reason="api_gateway_probe_complete")
                if synced is not None:
                    final_snap = synced
                self._notify_ui(final_snap)

        thread = threading.Thread(target=_worker, name=f"codex-degradation-{mode}", daemon=True)
        with self._lock:
            self._probe_thread = thread
        thread.start()
        return True, "started"

    def _start_pool_scan_internal(
        self,
        *,
        only_untested: bool,
        mode: str,
    ) -> tuple[bool, str]:
        with self._lock:
            cfg = AppConfig.from_dict(self._config.to_dict())
            current_id = self._current_account_id
        if self._is_api_gateway_mode(cfg):
            return self._start_api_gateway_probe_worker(
                mode="api_gateway_untested" if only_untested else "api_gateway_sweep",
                only_untested=only_untested,
                target_accounts_goal=None,
            )
        targets = self._build_scan_targets(
            cfg,
            only_untested=only_untested,
        )
        if not targets:
            if only_untested:
                return False, "当前池内所有可用账号均已有有效测试结果，暂无未测账号"
            return False, "当前池内没有可用（5h 额度 > 0%）账号可测试"
        has_non_current = any(aid != current_id for aid in targets)
        if has_non_current and self._has_running_codex_threads(cfg):
            return (
                False,
                "检测到 Codex 正在执行任务，为避免中断当前对话，请等待任务空闲后再执行多号批量测试（可先点「测当前号」）",
            )
        return self._start_probe_worker(account_ids=targets, mode=mode, allow_switch=True)

    def refresh_modeldial_status(self, force: bool = True) -> dict[str, Any]:
        """Fetch latest ModelDial Live Status summary (read-only, 60s min force cooldown)."""
        try:
            now = float(self._time_fn())
            with self._lock:
                cfg = AppConfig.from_dict(self._config.to_dict())
                if force and self._modeldial_last_force_at > 0.0 and (now - self._modeldial_last_force_at) < 60.0:
                    if self._modeldial_status is not None:
                        return _ok(self._build_snapshot_locked())
                self._modeldial_refreshing = True
            try:
                client = self._make_status_client(cfg)
                ttl_sec = max(5, int(cfg.modeldial_status_interval_min)) * 60.0
                st = client.get_status(ttl_sec=ttl_sec, force=bool(force))
                with self._lock:
                    self._modeldial_status = st
                    self._modeldial_refreshing = False
                    if force:
                        self._modeldial_last_force_at = float(self._time_fn())
                    snapshot = self._build_snapshot_locked()
                self._notify_ui(snapshot)
                return _ok(snapshot)
            except Exception:
                with self._lock:
                    self._modeldial_refreshing = False
                raise
        except Exception as exc:
            return _err(exc)

    def probe_account(self, account_id: Optional[str] = None, force: bool = True) -> dict[str, Any]:
        """Trigger a local offline degradation fingerprint probe for one account (async).

        In Cockpit API gateway mode:
        - When `account_id` is omitted/None, runs a non-disruptive single-account
          gateway probe with read-only SQLite attribution & auto-eviction.
        - When a specific `account_id` is passed, explains cleanly why per-account
          targeted switching is disabled during API mode and points to gateway probing.
        """
        try:
            with self._lock:
                cfg = AppConfig.from_dict(self._config.to_dict())
                current_id = self._current_account_id
                explicit_id = str(account_id or "").strip()

            if self._is_api_gateway_mode(cfg):
                if explicit_id:
                    return _err(
                        "当前处于 Cockpit API 网关模式，无法点名切测单个指定账号（以免打断正在运行的 API 任务）；"
                        "请点击上方「网关抽检」或「API 池抽检」无干扰在线抽检，发现降智将自动移出 API 池。"
                    )
                ok, msg = self._start_api_gateway_probe_worker(
                    mode="api_gateway_single",
                    only_untested=False,
                    target_accounts_goal=1,
                )
                if not ok:
                    return _err(msg)
                with self._lock:
                    snapshot = self._build_snapshot_locked()
                return _ok(snapshot)

            aid = explicit_id or (current_id or "")
            if not aid:
                return _err("未指定账号且当前未检测到绑定账号")
            if not is_real_account_id(aid):
                return _err("当前绑定状态为系统占位 ID，无法直接单号探测")

            if not force:
                rec = self._make_state_store(cfg).get_account_health(aid)
                h = _format_account_health(
                    rec,
                    now=float(self._time_fn()),
                    ttl_sec=_degradation_ttl_sec(cfg),
                    target_model=cfg.degradation_target_model,
                )
                if h["is_fresh"]:
                    with self._lock:
                        return _ok(self._build_snapshot_locked())

            is_non_current = bool(current_id and aid != current_id)
            if is_non_current and self._has_running_codex_threads(cfg):
                return _err(
                    "检测到 Codex 正在执行任务，为避免中断当前对话，暂不切换测试非当前账号；可先测当前号或等待空闲"
                )

            ok, msg = self._start_probe_worker(
                account_ids=[aid],
                mode="single",
                allow_switch=True,
            )
            if not ok:
                return _err(msg)
            with self._lock:
                snapshot = self._build_snapshot_locked()
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def scan_all_degradation(self) -> dict[str, Any]:
        """One-click manual test of ALL usable in-pool accounts (forces re-test)."""
        try:
            ok, msg = self._start_pool_scan_internal(
                only_untested=False,
                mode="scan_all",
            )
            if not ok:
                return _err(msg)
            with self._lock:
                snapshot = self._build_snapshot_locked()
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def scan_untested_degradation(self) -> dict[str, Any]:
        """One-click manual test of all untested / expired / failed usable in-pool accounts."""
        try:
            ok, msg = self._start_pool_scan_internal(
                only_untested=True,
                mode="scan_untested",
            )
            if not ok:
                return _err(msg)
            with self._lock:
                snapshot = self._build_snapshot_locked()
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def cancel_degradation_scan(self) -> dict[str, Any]:
        """Request immediate cancellation of the active degradation probe/scan."""
        try:
            self._probe_stop_event.set()
            with self._lock:
                if self._probe_busy:
                    if str(self._probe_mode or "").startswith("api_gateway"):
                        self._probe_message = "正在停止 API 网关抽检…"
                    else:
                        self._probe_message = "正在停止检测并恢复原绑定账号…"
                snapshot = self._build_snapshot_locked()
            self._notify_ui(snapshot)
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def clear_degradation_cache(self, account_id: Optional[str] = None) -> dict[str, Any]:
        """Clear persisted degradation fingerprint cache for one account or all accounts."""
        try:
            with self._lock:
                cfg = AppConfig.from_dict(self._config.to_dict())
            aid = str(account_id).strip() if account_id else None
            self._make_state_store(cfg).clear_account_health(aid)
            with self._lock:
                snapshot = self._build_snapshot_locked()
            synced = self._reconcile_api_service_pool(cfg, force=False, reason="health_cleared")
            if synced is not None:
                snapshot = synced
            self._notify_ui(snapshot)
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def _reconcile_api_service_pool(
        self,
        cfg: AppConfig,
        *,
        force: bool = False,
        reason: str = "auto",
    ) -> Optional[dict[str, Any]]:
        """Synchronize Cockpit's local API Service pool with all checked, non-degraded accounts.

        When `force=False`, executes ONLY when Cockpit is detected in `api_gateway` mode
        and `cfg.api_pool_auto_sync` is enabled.
        """
        with self._api_pool_sync_lock:
            with self._lock:
                connected = self._cockpit_connected
                mode_st = self._cockpit_mode_status
                accounts = list(self._accounts)

            if not connected or not accounts:
                return None

            if not force:
                if mode_st.mode != "api_gateway" or not cfg.api_pool_auto_sync:
                    return None

            cockpit = self._make_cockpit(cfg)
            if cockpit is None:
                return None
            list_fn = getattr(cockpit, "list_api_service_members", None)
            add_fn = getattr(cockpit, "add_api_service_members", None)
            rem_fn = getattr(cockpit, "remove_api_service_members", None)
            if not (callable(list_fn) and callable(add_fn) and callable(rem_fn)):
                return None

            now = float(self._time_fn())
            ttl_sec = _degradation_ttl_sec(cfg)
            target_model = str(cfg.degradation_target_model or "gpt-6.3-astra")
            try:
                health_map = self._make_state_store(cfg).get_all_account_health()
            except Exception:
                health_map = {}

            degraded_ids: set[str] = set()
            verified_ok_ids: set[str] = set()
            for acc in accounts:
                h_obj = _format_account_health(
                    health_map.get(acc.id),
                    now=now,
                    ttl_sec=ttl_sec,
                    target_model=target_model,
                )
                if h_obj["is_fresh"]:
                    if h_obj["verdict"] == "mismatch":
                        degraded_ids.add(acc.id)
                    elif h_obj["verdict"] in ("match", "near"):
                        verified_ok_ids.add(acc.id)

            desired_ids = compute_desired_api_pool_ids(
                accounts,
                cfg,
                degraded_ids,
                verified_ok_ids=verified_ok_ids,
            )
            desired_set = set(desired_ids)

            try:
                current_members = list(list_fn())
                current_set = set(current_members)
                to_add = [aid for aid in desired_ids if aid not in current_set]
                to_remove = (
                    [aid for aid in current_members if aid not in desired_set]
                    if cfg.api_pool_remove_excluded
                    else []
                )

                avalanche_guard_summary: Optional[str] = None
                if (
                    cfg.api_pool_remove_excluded
                    and to_remove
                    and len((current_set | set(to_add)) - set(to_remove)) == 0
                    and len(desired_ids) == 0
                    and len(current_members) > 0
                    and len(degraded_ids) > 0
                ):
                    kept = [aid for aid in current_members if self._is_account_in_pool(aid, cfg)]
                    if kept:
                        kept_set = set(kept)
                        to_remove = [aid for aid in to_remove if aid not in kept_set]
                        avalanche_guard_summary = (
                            f"防雪崩保护：所有勾选账号均疑似降智，已保留现有 {len(kept)} 个池内号避免 API 池清空"
                        )
                        if to_remove:
                            avalanche_guard_summary += f"（仅移出非池内号 {len(to_remove)} 个）"
                        self._logger.warning(
                            "API pool anti-avalanche guard triggered (%s): keeping %d in-pool member(s) to avoid emptying pool (removing %d non-pool member(s))",
                            reason,
                            len(kept),
                            len(to_remove),
                        )

                if not to_add and not to_remove:
                    with self._lock:
                        self._api_service_members = current_members
                        self._api_pool_last_sync_error = None
                        if avalanche_guard_summary is not None:
                            self._api_pool_last_sync_at = now
                            self._api_pool_last_sync_summary = avalanche_guard_summary
                        elif force:
                            self._api_pool_last_sync_at = now
                            self._api_pool_last_sync_summary = (
                                f"API 号池已是最新（共 {len(current_members)} 个健康入池账号）"
                            )
                        return self._build_snapshot_locked()

                if to_add:
                    add_fn(to_add)
                if to_remove:
                    rem_fn(to_remove)

                updated_members = list(list_fn())
                if avalanche_guard_summary is not None:
                    summary = avalanche_guard_summary
                else:
                    parts = []
                    if to_add:
                        parts.append(f"新增 {len(to_add)}")
                    if to_remove:
                        parts.append(f"移出 {len(to_remove)}")
                    parts.append(f"当前池内 {len(updated_members)} 个")
                    summary = " · ".join(parts)
                self._logger.info(
                    "Synced Cockpit API service pool (%s): +%d / -%d -> %d member(s)",
                    reason,
                    len(to_add),
                    len(to_remove),
                    len(updated_members),
                )
                with self._lock:
                    self._api_service_members = updated_members
                    self._api_pool_last_sync_at = float(self._time_fn())
                    self._api_pool_last_sync_summary = summary
                    self._api_pool_last_sync_error = None
                    return self._build_snapshot_locked()
            except Exception as exc:
                safe_err = _sanitize_text(str(exc))
                self._logger.warning("Failed to sync Cockpit API service pool (%s): %s", reason, safe_err)
                with self._lock:
                    self._api_pool_last_sync_error = safe_err
                    if force:
                        raise
                    return self._build_snapshot_locked()

    def sync_api_pool_now(self) -> dict[str, Any]:
        """Manually sync all checked & non-degraded accounts to Cockpit's local API Service pool."""
        try:
            with self._lock:
                cfg = AppConfig.from_dict(self._config.to_dict())
                connected = self._cockpit_connected
            if not connected:
                return _err("Cockpit Tools 未连接，无法同步 API 号池")
            # Refresh mode detection first
            try:
                fresh_mode = self._detect_cockpit_mode(cfg)
                with self._lock:
                    self._cockpit_mode_status = fresh_mode
            except Exception:
                pass
            snapshot = self._reconcile_api_service_pool(cfg, force=True, reason="manual")
            if snapshot is None:
                return _err("当前没有可同步的账号或 Cockpit CLI 不支持 api-service")
            self._notify_ui(snapshot)
            return _ok(snapshot)
        except Exception as exc:
            return _err(exc)

    def open_totp_helper(self) -> dict[str, Any]:
        """Open or focus the always-on-top pure-memory 2FA stream-copy helper window."""
        try:
            with self._lock:
                cb = self._on_open_totp_helper
            if cb is None:
                return _err("当前运行环境不支持弹出 2FA 置顶录入窗口（请通过桌面助手启动）")
            cb()
            return _ok({"opened": True})
        except Exception as exc:
            return _err(exc)
