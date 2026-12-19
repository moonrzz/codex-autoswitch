"""Configuration loading and defaults for codex_autoswitch."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Optional, Union


def _dedupe_str_list(values: Any) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in values or []:
        cleaned = str(item).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


@dataclass
class AppConfig:
    """Runtime configuration for Plan B passive watcher and auto-switcher."""

    poll_interval_sec: float = 5.0
    cooldown_before_switch_sec: float = 15.0
    cooldown_jitter_sec: float = 10.0
    min_switch_interval_sec: float = 180.0
    max_switches_per_hour: int = 3
    min_candidate_hourly_percent: int = 15
    min_candidate_weekly_percent: int = 10
    prefer_reset_credits: bool = True
    refresh_top_candidates: int = 2
    continue_prompt: str = "继续"
    proactive_switch_only_percent: Optional[int] = None
    pool_mode: str = "all"
    allowed_account_ids: list[str] = field(default_factory=list)
    excluded_account_ids: list[str] = field(default_factory=list)
    cockpit_sync_interval_sec: float = 30.0
    minimize_to_tray: bool = True
    ui_theme: str = "dark"
    launch_desktop_on_switch: bool = True
    post_switch_settle_sec: float = 5.0
    desktop_ready_timeout_sec: float = 45.0
    wake_retries: int = 3
    wake_retry_interval_sec: float = 6.0
    queue_drain_timeout_sec: float = 20.0
    focus_thread_window: bool = True
    continue_all_interrupted_threads: bool = True
    codex_home: str = ""
    cockpit_cli_path: str = ""
    codex_cli_path: str = ""
    state_path: str = "data/state.json"
    log_path: str = "data/autoswitch.log"
    degradation_enabled: bool = True
    degradation_target_model: str = "gpt-6.3-astra"
    degradation_reasoning_effort: str = "low"
    degradation_probe_profile: str = "review"
    degradation_cache_ttl_min: int = 0
    degradation_check_after_switch: bool = True
    degradation_avoid_degraded: bool = True
    degradation_scan_delay_sec: float = 8.0
    modeldial_status_enabled: bool = True
    modeldial_status_interval_min: int = 10
    api_pool_auto_sync: bool = True
    api_pool_remove_excluded: bool = True
    api_pool_require_verified: bool = False

    def __post_init__(self) -> None:
        self.poll_interval_sec = max(0.5, float(self.poll_interval_sec))
        self.cooldown_before_switch_sec = max(0.0, float(self.cooldown_before_switch_sec))
        self.cooldown_jitter_sec = max(0.0, float(self.cooldown_jitter_sec))
        self.min_switch_interval_sec = max(0.0, float(self.min_switch_interval_sec))
        self.max_switches_per_hour = max(1, int(self.max_switches_per_hour))
        self.min_candidate_hourly_percent = max(0, min(100, int(self.min_candidate_hourly_percent)))
        self.min_candidate_weekly_percent = max(0, min(100, int(self.min_candidate_weekly_percent)))
        self.prefer_reset_credits = bool(self.prefer_reset_credits)
        self.refresh_top_candidates = max(0, int(self.refresh_top_candidates))
        self.continue_prompt = str(self.continue_prompt or "继续")
        if isinstance(self.proactive_switch_only_percent, str) and not self.proactive_switch_only_percent.strip():
            self.proactive_switch_only_percent = None
        if self.proactive_switch_only_percent is not None:
            self.proactive_switch_only_percent = max(
                0, min(100, int(self.proactive_switch_only_percent))
            )
        self.pool_mode = str(self.pool_mode or "all").strip().lower()
        if self.pool_mode not in ("all", "manual"):
            raise ValueError(f"Invalid pool_mode: {self.pool_mode!r} (expected 'all' or 'manual')")
        self.allowed_account_ids = _dedupe_str_list(self.allowed_account_ids)
        self.excluded_account_ids = _dedupe_str_list(self.excluded_account_ids)
        self.cockpit_sync_interval_sec = max(5.0, float(self.cockpit_sync_interval_sec))
        self.minimize_to_tray = bool(self.minimize_to_tray)
        self.ui_theme = str(self.ui_theme or "dark").strip().lower()
        if self.ui_theme not in ("dark", "light"):
            raise ValueError(f"Invalid ui_theme: {self.ui_theme!r} (expected 'dark' or 'light')")
        self.launch_desktop_on_switch = bool(self.launch_desktop_on_switch)
        self.post_switch_settle_sec = max(0.0, float(self.post_switch_settle_sec))
        self.desktop_ready_timeout_sec = max(1.0, float(self.desktop_ready_timeout_sec))
        self.wake_retries = max(1, int(self.wake_retries))
        self.wake_retry_interval_sec = max(0.5, float(self.wake_retry_interval_sec))
        self.queue_drain_timeout_sec = max(1.0, float(self.queue_drain_timeout_sec))
        self.focus_thread_window = bool(self.focus_thread_window)
        self.continue_all_interrupted_threads = bool(self.continue_all_interrupted_threads)
        self.codex_home = str(self.codex_home or "").strip()
        self.cockpit_cli_path = str(self.cockpit_cli_path or "").strip()
        self.codex_cli_path = str(self.codex_cli_path or "").strip()
        self.state_path = str(self.state_path or "data/state.json").strip()
        self.log_path = str(self.log_path or "data/autoswitch.log").strip()
        self.degradation_enabled = bool(self.degradation_enabled)
        self.degradation_target_model = (
            str(self.degradation_target_model or "gpt-6.3-astra").strip() or "gpt-6.3-astra"
        )
        effort = str(self.degradation_reasoning_effort or "low").strip().lower()
        self.degradation_reasoning_effort = (
            effort if effort in ("low", "medium", "high", "xhigh", "default", "none") else "low"
        )
        probe_profile = str(self.degradation_probe_profile or "review").strip().lower()
        self.degradation_probe_profile = (
            probe_profile if probe_profile in ("review", "quick128") else "review"
        )
        self.degradation_cache_ttl_min = max(0, min(43200, int(self.degradation_cache_ttl_min)))
        self.degradation_check_after_switch = bool(self.degradation_check_after_switch)
        self.degradation_avoid_degraded = bool(self.degradation_avoid_degraded)
        self.degradation_scan_delay_sec = max(2.0, min(120.0, float(self.degradation_scan_delay_sec)))
        self.modeldial_status_enabled = bool(self.modeldial_status_enabled)
        self.modeldial_status_interval_min = max(
            5, min(120, int(self.modeldial_status_interval_min))
        )
        self.api_pool_auto_sync = bool(self.api_pool_auto_sync)
        self.api_pool_remove_excluded = bool(self.api_pool_remove_excluded)
        self.api_pool_require_verified = bool(self.api_pool_require_verified)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        valid_names = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in valid_names}
        return cls(**filtered)


def load_config(path: Optional[Union[Path, str]] = None) -> AppConfig:
    """Load AppConfig from JSON file, falling back to defaults if path is None and no config.json exists."""
    if path is None:
        default_path = Path("config.json")
        if not default_path.is_file():
            return AppConfig()
        target = default_path
    else:
        target = Path(path)
        if not target.is_file():
            raise FileNotFoundError(f"Config file not found: {target}")

    raw_text = target.read_text(encoding="utf-8-sig")
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"Config file must contain a JSON object: {target}")
    return AppConfig.from_dict(data)


def save_config(config: AppConfig, path: Union[Path, str]) -> None:
    """Atomically write AppConfig as pretty UTF-8 JSON."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config.to_dict(), indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_default_config(path: Union[Path, str]) -> None:
    """Write default AppConfig as UTF-8 JSON."""
    save_config(AppConfig(), path)
