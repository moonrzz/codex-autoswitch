"""Plan B auto-switch and native continuation watcher daemon."""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import asdict
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .cockpit import (
    AccountQuota,
    CockpitAccount,
    CockpitClient,
    CockpitError,
    mask_email,
    select_best_candidate,
)
from .codex_monitor import CodexMonitor, LimitEvent, ThreadActivity
from .config import AppConfig
from .discovery import (
    check_codex_uri_registered,
    find_cockpit_cli,
    find_codex_cli,
    get_running_codex_pids,
    resolve_codex_home,
)
from .native_continue import ContinueResult, NativeContinuer, validate_thread_uuid
from .state import AlreadyRunningError, SingleInstanceLock, StateStore


def configure_logging(
    log_path: Optional[Path] = None,
    verbose: bool = False,
    logger_name: str = "codex_autoswitch",
) -> logging.Logger:
    """Configure UTF-8 console + optional rotating file logging."""
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False

    # Avoid duplicate handlers if called multiple times in the same process.
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    if log_path is not None:
        resolved = Path(log_path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            resolved,
            maxBytes=2 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    return logger


def _quota_to_dict(quota: Optional[AccountQuota]) -> dict[str, Any]:
    if quota is None:
        return {"status": "unavailable", "hourly_remaining": None, "weekly_remaining": None}
    hourly = getattr(quota, "hourly", None)
    weekly = getattr(quota, "weekly", None)
    return {
        "status": getattr(quota, "status", "unknown"),
        "updated_at": getattr(quota, "updated_at", None),
        "hourly_remaining": getattr(hourly, "remaining_percent", None) if hourly else None,
        "hourly_reset_at": getattr(hourly, "reset_at", None) if hourly else None,
        "weekly_remaining": getattr(weekly, "remaining_percent", None) if weekly else None,
        "weekly_reset_at": getattr(weekly, "reset_at", None) if weekly else None,
    }


def _thread_to_dict(thread: ThreadActivity) -> dict[str, Any]:
    rl = getattr(thread, "rate_limits", None)
    return {
        "thread_id": thread.thread_id,
        "cwd": getattr(thread, "cwd", ""),
        "title": getattr(thread, "title", ""),
        "updated_at": getattr(thread, "updated_at", None),
        "is_running": bool(getattr(thread, "is_running", False)),
        "last_turn_id": getattr(thread, "last_turn_id", None),
        "primary_used_percent": getattr(rl, "primary_used_percent", None) if rl else None,
        "primary_resets_at": getattr(rl, "primary_resets_at", None) if rl else None,
        "secondary_used_percent": getattr(rl, "secondary_used_percent", None) if rl else None,
    }


def run_doctor(config: AppConfig) -> dict[str, Any]:
    """Run 100% read-only diagnostics covering Cockpit, Codex CLI, URI scheme, and local DBs."""
    checks: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "ok": True,
        "checks": checks,
        "cockpit": {},
        "accounts": [],
        "codex": {},
        "recent_threads": [],
        "pids": {},
    }

    # 1. Cockpit CLI & daemon connectivity
    cockpit_path = find_cockpit_cli(config.cockpit_cli_path)
    if cockpit_path is None or not cockpit_path.exists():
        checks.append(
            {
                "name": "cockpit_cli",
                "ok": False,
                "detail": "cockpit-cli-bundled.exe not found (install/start Cockpit Tools or set cockpit_cli_path)",
            }
        )
        report["ok"] = False
    else:
        checks.append({"name": "cockpit_cli", "ok": True, "detail": str(cockpit_path)})
        client = CockpitClient(cockpit_path)
        try:
            doc = client.doctor()
            connected = bool(doc.get("connected")) if isinstance(doc, dict) else bool(getattr(doc, "connected", False))
            checks.append(
                {
                    "name": "cockpit_connection",
                    "ok": connected,
                    "detail": "connected" if connected else "Cockpit Tools is not connected",
                }
            )
            if not connected:
                report["ok"] = False
            else:
                status = client.codex_status()
                report["cockpit"] = {
                    "bound_account_id": status.bound_account_id,
                    "instance_id": status.instance_id,
                    "launch_mode": status.launch_mode,
                    "running": status.running,
                }
                accounts = client.list_accounts()
                for acc in accounts:
                    try:
                        quota = client.get_quota(acc.id, refresh=False)
                    except Exception:
                        quota = None
                    report["accounts"].append(
                        {
                            "id": acc.id,
                            "email": mask_email(acc.email),
                            "plan": acc.plan,
                            "active": acc.id == status.bound_account_id,
                            "quota": _quota_to_dict(quota),
                        }
                    )
                checks.append(
                    {
                        "name": "cockpit_accounts",
                        "ok": len(accounts) >= 2,
                        "detail": f"{len(accounts)} Codex account(s) found (cached quotas read-only)",
                    }
                )
        except Exception as exc:
            checks.append({"name": "cockpit_connection", "ok": False, "detail": str(exc)})
            report["ok"] = False

    # 2. codex.exe discovery
    codex_cli = find_codex_cli(config.codex_cli_path)
    if codex_cli is None or not codex_cli.exists():
        checks.append({"name": "codex_cli", "ok": False, "detail": "codex.exe not found"})
        report["ok"] = False
    else:
        checks.append({"name": "codex_cli", "ok": True, "detail": str(codex_cli)})
        report["codex"]["cli_path"] = str(codex_cli)

    # 3. codex:// URI registration
    uri_info = check_codex_uri_registered()
    uri_ok = bool(uri_info.get("registered"))
    checks.append(
        {
            "name": "codex_uri_scheme",
            "ok": uri_ok,
            "detail": uri_info.get("command") or ("registered" if uri_ok else "HKCU\\Software\\Classes\\codex not registered"),
        }
    )
    if not uri_ok:
        report["ok"] = False

    # 4. ~/.codex databases & latest user threads
    codex_home = resolve_codex_home(config.codex_home)
    report["codex"]["home"] = str(codex_home)
    db_files = ["state_5.sqlite", "thread_history_1.sqlite", "queue_1.sqlite"]
    missing_dbs = [name for name in db_files if not (codex_home / name).exists()]
    checks.append(
        {
            "name": "codex_databases",
            "ok": len(missing_dbs) == 0,
            "detail": "all present" if not missing_dbs else f"missing: {', '.join(missing_dbs)}",
        }
    )
    if "state_5.sqlite" in missing_dbs:
        report["ok"] = False

    try:
        monitor = CodexMonitor(codex_home)
        threads = monitor.list_recent_user_threads(limit=5)
        report["recent_threads"] = [_thread_to_dict(t) for t in threads]
        checks.append(
            {
                "name": "recent_user_threads",
                "ok": True,
                "detail": f"{len(threads)} recent user thread(s) readable",
            }
        )
    except Exception as exc:
        checks.append({"name": "recent_user_threads", "ok": False, "detail": str(exc)})
        report["ok"] = False

    # 5. Running processes
    try:
        report["pids"] = get_running_codex_pids()
    except Exception:
        report["pids"] = {"desktop_pids": [], "app_server_pids": []}

    return report


class AutoSwitchDaemon:
    """Passive watcher that auto-switches Codex Desktop accounts and continues natively."""

    def __init__(
        self,
        config: AppConfig,
        *,
        cockpit: Optional[CockpitClient] = None,
        monitor: Optional[CodexMonitor] = None,
        continuer: Optional[NativeContinuer] = None,
        state: Optional[StateStore] = None,
        logger: Optional[logging.Logger] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        time_fn: Optional[Callable[[], float]] = None,
        random_fn: Optional[Callable[[float, float], float]] = None,
        get_pids_fn: Optional[Callable[[], dict[str, list[int]]]] = None,
        doctor_fn: Optional[Callable[[AppConfig], dict[str, Any]]] = None,
    ) -> None:
        self.config = config
        self.logger = logger or configure_logging(Path(config.log_path) if config.log_path else None)
        self._sleep_fn = sleep_fn or time.sleep
        self._time_fn = time_fn or time.time
        self._random_fn = random_fn or random.uniform
        self._get_pids_fn = get_pids_fn or get_running_codex_pids
        self._doctor_fn = doctor_fn or run_doctor

        # Record startup time so historical usage_limit_exceeded events never trigger switches.
        self.started_at: float = float(self._time_fn())

        if cockpit is None:
            cockpit_cli = find_cockpit_cli(config.cockpit_cli_path)
            if cockpit_cli is None:
                raise CockpitError(
                    "Could not locate cockpit-cli-bundled.exe; start Cockpit Tools or set cockpit_cli_path"
                )
            cockpit = CockpitClient(cockpit_cli, cli_override=config.cockpit_cli_path)
        self.cockpit = cockpit

        if monitor is None:
            monitor = CodexMonitor(resolve_codex_home(config.codex_home))
        self.monitor = monitor

        if continuer is None:
            codex_cli = find_codex_cli(config.codex_cli_path)
            if codex_cli is None:
                raise FileNotFoundError(
                    "Could not locate codex.exe; install Codex Desktop or set codex_cli_path"
                )
            continuer = NativeContinuer(
                codex_cli=codex_cli,
                monitor=self.monitor,
                config=self.config,
                logger=self.logger,
            )
        self.continuer = continuer

        if state is None:
            state_file = Path(config.state_path) if config.state_path else Path("data/state.json")
            state = StateStore(state_file)
        self.state = state

        # In-memory guards for dry-run deduplication & temporary no-candidate backoff.
        self._dry_run_processed: set[str] = set()
        self._no_candidate_backoff: dict[str, float] = {}
        self._proactive_last_thread_turn: Optional[str] = None
        self.last_scan_at: Optional[float] = None
        self.last_action: Optional[dict[str, Any]] = None
        self._stop_event: Optional[threading.Event] = None

    def _get_degraded_account_ids(self, now: float) -> set[str]:
        if not getattr(self.config, "degradation_enabled", True):
            return set()
        if not getattr(self.config, "degradation_avoid_degraded", True):
            return set()
        reload_fn = getattr(self.state, "reload", None)
        if callable(reload_fn):
            try:
                reload_fn()
            except Exception:
                pass
        getter = getattr(self.state, "get_degraded_account_ids", None)
        if not callable(getter):
            return set()
        ttl_sec = max(5, int(getattr(self.config, "degradation_cache_ttl_min", 60))) * 60.0
        target_model = str(getattr(self.config, "degradation_target_model", "gpt-6.3-astra") or "gpt-6.3-astra")
        try:
            return set(getter(now, ttl_sec=ttl_sec, target_model=target_model))
        except Exception:
            return set()

    def update_config(self, new_config: AppConfig) -> None:
        """Hot-update runtime configuration (e.g. pool selection or cooldowns from GUI)."""
        self.config = new_config
        if self.continuer is not None:
            self.continuer.config = new_config

    def _wait_interruptible(self, seconds: float) -> bool:
        """Wait for up to `seconds`; returns True if interrupted by stop_event."""
        delay = max(0.0, float(seconds))
        stop_ev = self._stop_event
        if stop_ev is not None and stop_ev.is_set():
            return True
        if delay <= 0.0:
            return False
        if stop_ev is not None and self._sleep_fn is time.sleep:
            return bool(stop_ev.wait(timeout=delay))
        self._sleep_fn(delay)
        return bool(stop_ev is not None and stop_ev.is_set())

    def _load_cached_quotas(self, accounts: list[CockpitAccount]) -> dict[str, AccountQuota]:
        quotas: dict[str, AccountQuota] = {}
        for acc in accounts:
            try:
                quotas[acc.id] = self.cockpit.get_quota(acc.id, refresh=False)
            except Exception as exc:
                self.logger.debug("Could not read cached quota for %s: %s", acc.id, exc)
        return quotas

    def _apply_anti_risk_cooldown(self, dry_run: bool) -> float:
        base = max(0.0, float(self.config.cooldown_before_switch_sec))
        jitter = max(0.0, float(self.config.cooldown_jitter_sec))
        delay = base + (self._random_fn(0.0, jitter) if jitter > 0 else 0.0)
        if dry_run:
            self.logger.info("[DRY-RUN] Would wait %.1fs anti-risk-control cooldown before switch", delay)
            return delay
        if delay > 0:
            self.logger.info("Waiting %.1fs anti-risk-control cooldown before switching account...", delay)
            self._wait_interruptible(delay)
        return delay

    def _collect_continue_targets(
        self,
        primary_event: LimitEvent,
        sibling_events: Sequence[LimitEvent],
        *,
        dry_run: bool,
        max_threads: int = 5,
    ) -> tuple[list[dict[str, Any]], list[LimitEvent]]:
        """Collect all user threads that should receive a continuation message after switching.

        Captures:
        1. The triggering `primary_event` thread.
        2. Any `sibling_events` that also hit 5h limit on the old account.
        3. Any additional `usage_limit_exceeded` events that arrived during cooldown.
        4. Any other user threads still `is_running=True` right before Desktop restarts.
        """
        targets: list[dict[str, Any]] = [
            {
                "thread_id": primary_event.thread_id,
                "rollout_path": primary_event.rollout_path,
                "turn_id": primary_event.turn_id,
                "reason": "usage_limit_exceeded",
            }
        ]
        seen_threads: set[str] = {primary_event.thread_id}
        all_siblings: list[LimitEvent] = list(sibling_events or [])
        seen_event_keys: set[str] = {
            self.state.make_turn_key(primary_event.thread_id, primary_event.turn_id)
        }
        for sib in all_siblings:
            seen_event_keys.add(self.state.make_turn_key(sib.thread_id, sib.turn_id))

        # Re-scan after cooldown so sibling threads that hit 5h limit during cooldown are caught
        # both for suppression (preventing a second switch) and for multi-thread continuation.
        if not dry_run:
            try:
                processed_keys = self.state.get_processed_turn_keys() | seen_event_keys
                since_epoch = self._get_effective_since_epoch()
                extra_events = self.monitor.find_new_limit_events(since_epoch, processed_keys) or []
            except Exception as exc:
                self.logger.debug("Post-cooldown limit re-scan failed: %s", exc)
                extra_events = []
            for extra in extra_events:
                ek = self.state.make_turn_key(extra.thread_id, extra.turn_id)
                if ek not in seen_event_keys:
                    seen_event_keys.add(ek)
                    all_siblings.append(extra)

        if not bool(getattr(self.config, "continue_all_interrupted_threads", True)):
            return targets, all_siblings

        for sib in all_siblings:
            if len(targets) >= max_threads:
                break
            if sib.thread_id not in seen_threads:
                seen_threads.add(sib.thread_id)
                targets.append(
                    {
                        "thread_id": sib.thread_id,
                        "rollout_path": sib.rollout_path,
                        "turn_id": sib.turn_id,
                        "reason": "usage_limit_exceeded",
                    }
                )

        # Snapshot user threads still actively running right before Desktop is restarted.
        if len(targets) < max_threads:
            try:
                recent_threads = self.monitor.list_recent_user_threads(limit=10) or []
            except Exception as exc:
                self.logger.debug("Pre-switch running thread snapshot failed: %s", exc)
                recent_threads = []
            snapshot_now = float(self._time_fn())
            for th in recent_threads:
                if len(targets) >= max_threads:
                    break
                if not bool(getattr(th, "is_running", False)):
                    continue
                if th.thread_id in seen_threads:
                    continue
                # Guard against stale historical rows: only include recently active running threads.
                updated_at = getattr(th, "updated_at", None)
                if updated_at is not None and (snapshot_now - float(updated_at)) > 180.0:
                    continue
                seen_threads.add(th.thread_id)
                targets.append(
                    {
                        "thread_id": th.thread_id,
                        "rollout_path": getattr(th, "rollout_path", None),
                        "turn_id": getattr(th, "last_turn_id", None),
                        "reason": "interrupted_running",
                    }
                )

        return targets, all_siblings

    def _continue_affected_threads(
        self,
        targets: Sequence[dict[str, Any]],
        *,
        since_epoch: float,
        dry_run: bool,
    ) -> tuple[ContinueResult, list[dict[str, Any]]]:
        """Enqueue and natively wake all affected threads (focus primary only; wake siblings silently)."""
        if len(targets) > 1:
            self.logger.info(
                "%sContinuing %d affected threads after switch: %s",
                "[DRY-RUN] " if dry_run else "",
                len(targets),
                ", ".join(f"{t['thread_id']}({t['reason']})" for t in targets),
            )

        per_thread: list[dict[str, Any]] = []
        raw_results: list[ContinueResult] = []
        for idx, target in enumerate(targets):
            if idx > 0 and not dry_run:
                # Brief breather between consecutive thread wakes to avoid Desktop app-server contention.
                self._sleep_fn(0.8)
            focus_flag = bool(self.config.focus_thread_window) if idx == 0 else False
            res = self.continuer.continue_thread(
                target["thread_id"],
                target["rollout_path"],
                target["turn_id"],
                since_epoch=since_epoch,
                dry_run=dry_run,
                focus=focus_flag,
            )
            raw_results.append(res)
            per_thread.append(
                {
                    "thread_id": target["thread_id"],
                    "turn_id": target["turn_id"],
                    "reason": target["reason"],
                    "success": bool(res.success),
                    "detail": res.detail,
                }
            )

        if len(raw_results) == 1:
            return raw_results[0], per_thread

        ok_count = sum(1 for r in raw_results if r.success)
        total = len(raw_results)
        failed_ids = [item["thread_id"] for item in per_thread if not item["success"]]
        if ok_count == total:
            detail = f"All {total}/{total} affected threads continued successfully"
        else:
            detail = f"{ok_count}/{total} affected threads continued (failed: {', '.join(failed_ids)})"
        agg = ContinueResult(
            success=(ok_count == total),
            enqueued=any(r.enqueued for r in raw_results),
            wake_attempts=sum(r.wake_attempts for r in raw_results),
            drained=all(r.drained for r in raw_results),
            turn_started=all(r.turn_started for r in raw_results),
            detail=detail,
        )
        return agg, per_thread

    def _handle_limit_event(
        self,
        event: LimitEvent,
        now: float,
        dry_run: bool,
        sibling_events: Optional[list[LimitEvent]] = None,
    ) -> dict[str, Any]:
        turn_key = self.state.make_turn_key(event.thread_id, event.turn_id)

        backoff_until = self._no_candidate_backoff.get(turn_key, 0.0)
        if now < backoff_until:
            return {
                "action": "backoff",
                "thread_id": event.thread_id,
                "turn_id": event.turn_id,
                "reason": "waiting after previous no-candidate check",
            }

        allowed, reason = self.state.can_switch(now, self.config)
        if not allowed:
            self.logger.warning(
                "Limit event detected on thread %s (turn %s) but switch blocked: %s",
                event.thread_id,
                event.turn_id,
                reason,
            )
            return {
                "action": "blocked",
                "thread_id": event.thread_id,
                "turn_id": event.turn_id,
                "reason": reason,
            }

        status = self.cockpit.codex_status()
        accounts = self.cockpit.list_accounts()
        cached_quotas = self._load_cached_quotas(accounts)

        refresh_fn = None if dry_run else (lambda aid: self.cockpit.get_quota(aid, refresh=True))
        degraded_ids = self._get_degraded_account_ids(now)
        selected = select_best_candidate(
            accounts,
            cached_quotas,
            status.bound_account_id,
            self.config,
            refresh_fn=refresh_fn,
            degraded_account_ids=degraded_ids,
        )
        if selected is None:
            retry_delay = max(30.0, min(300.0, float(self.config.min_switch_interval_sec)))
            self._no_candidate_backoff[turn_key] = now + retry_delay
            self.logger.warning(
                "Limit hit on thread %s, but no eligible candidate account meets quota thresholds; "
                "re-checking after %.0fs",
                event.thread_id,
                retry_delay,
            )
            return {
                "action": "no_candidate",
                "thread_id": event.thread_id,
                "turn_id": event.turn_id,
                "current_account_id": status.bound_account_id,
            }

        target_acc, target_quota = selected
        target_label = f"{target_acc.id} ({mask_email(target_acc.email)})"
        if degraded_ids and target_acc.id in degraded_ids:
            self.logger.warning(
                "All eligible candidate accounts are currently marked suspected-degraded; falling back to %s",
                target_label,
            )
        elif degraded_ids:
            self.logger.info(
                "Candidate selection deprioritized %d suspected-degraded account(s) for %s",
                len(degraded_ids),
                getattr(self.config, "degradation_target_model", "gpt-6.3-astra"),
            )
        self.logger.info(
            "Detected 5h limit on thread %s (turn %s). Selected target %s (5h=%s%%, 7d=%s%%, reset_credits=%d)",
            event.thread_id,
            event.turn_id,
            target_label,
            getattr(target_quota.hourly, "remaining_percent", "?") if target_quota.hourly else "?",
            getattr(target_quota.weekly, "remaining_percent", "?") if target_quota.weekly else "?",
            int(getattr(target_quota, "reset_credits_available", 0) or 0),
        )

        cooldown_sec = self._apply_anti_risk_cooldown(dry_run=dry_run)
        if not dry_run and self._stop_event is not None and self._stop_event.is_set():
            self.logger.info("Watcher stop requested during cooldown; aborting switch to %s", target_label)
            return {"action": "cancelled", "reason": "watcher_stopped", "thread_id": event.thread_id}
        old_pids = set((self._get_pids_fn() or {}).get("app_server_pids", []) or [])
        continue_targets, all_siblings = self._collect_continue_targets(
            event,
            sibling_events or [],
            dry_run=dry_run,
        )

        if dry_run:
            self._dry_run_processed.add(turn_key)
            for sib in all_siblings:
                self._dry_run_processed.add(self.state.make_turn_key(sib.thread_id, sib.turn_id))
            cont_res, continued_threads = self._continue_affected_threads(
                continue_targets,
                since_epoch=now,
                dry_run=True,
            )
            self.logger.info(
                "[DRY-RUN] Would switch %s -> %s (launch=%s) and continue %d thread(s): %s",
                status.bound_account_id,
                target_label,
                self.config.launch_desktop_on_switch,
                len(continue_targets),
                ", ".join(t["thread_id"] for t in continue_targets),
            )
            return {
                "action": "dry_run_switch",
                "from_account_id": status.bound_account_id,
                "to_account_id": target_acc.id,
                "to_email": mask_email(target_acc.email),
                "thread_id": event.thread_id,
                "turn_id": event.turn_id,
                "cooldown_sec": cooldown_sec,
                "continue_result": asdict(cont_res),
                "continued_threads": continued_threads,
            }

        # Real switch path
        try:
            switch_res = self.cockpit.switch_account(
                target_acc.id,
                launch=bool(self.config.launch_desktop_on_switch),
            )
        except Exception as exc:
            self.logger.error("Account switch failed for target %s: %s", target_label, exc)
            self.state.record_switch(
                from_account_id=status.bound_account_id,
                to_account_id=target_acc.id,
                thread_id=event.thread_id,
                turn_id=event.turn_id,
                success=False,
                reason="usage_limit_exceeded",
                detail=f"switch_account failed: {exc}",
                timestamp=float(self._time_fn()),
                switch_succeeded=False,
                continue_succeeded=False,
            )
            return {
                "action": "switch_failed",
                "from_account_id": status.bound_account_id,
                "to_account_id": target_acc.id,
                "to_email": mask_email(target_acc.email),
                "thread_id": event.thread_id,
                "turn_id": event.turn_id,
                "error": str(exc),
            }

        # Mark this turn AND any sibling pre-switch limit events processed so stale
        # Account-1 failures on other threads cannot trigger a spurious second switch.
        self.state.mark_processed(turn_key)
        self._no_candidate_backoff.pop(turn_key, None)
        for sib in all_siblings:
            sib_key = self.state.make_turn_key(sib.thread_id, sib.turn_id)
            self.state.mark_processed(
                sib_key,
                metadata={"suppressed_by_switch_to": target_acc.id},
            )
            self._no_candidate_backoff.pop(sib_key, None)

        since_epoch = float(self._time_fn())
        switch_effect = getattr(switch_res, "effect", "")
        should_wait_desktop = bool(self.config.launch_desktop_on_switch) or (
            switch_effect == "client_started"
        )
        if should_wait_desktop:
            ready = self.continuer.wait_for_desktop_ready(self.cockpit, target_acc.id, old_pids)
        else:
            ready = True

        if ready:
            cont_res, continued_threads = self._continue_affected_threads(
                continue_targets,
                since_epoch=since_epoch,
                dry_run=False,
            )
        else:
            cont_res = ContinueResult(
                success=False,
                enqueued=False,
                wake_attempts=0,
                drained=False,
                turn_started=False,
                detail="Codex Desktop did not become ready before desktop_ready_timeout_sec",
            )
            continued_threads = [
                {
                    "thread_id": t["thread_id"],
                    "turn_id": t["turn_id"],
                    "reason": t["reason"],
                    "success": False,
                    "detail": cont_res.detail,
                }
                for t in continue_targets
            ]

        self.state.record_switch(
            from_account_id=status.bound_account_id,
            to_account_id=target_acc.id,
            thread_id=event.thread_id,
            turn_id=event.turn_id,
            success=bool(cont_res.success),
            reason="usage_limit_exceeded",
            detail=cont_res.detail,
            timestamp=float(self._time_fn()),
            switch_succeeded=True,
            continue_succeeded=bool(cont_res.success),
        )

        return {
            "action": "switched",
            "from_account_id": status.bound_account_id,
            "to_account_id": target_acc.id,
            "to_email": mask_email(target_acc.email),
            "effect": getattr(switch_res, "effect", None),
            "warnings": list(getattr(switch_res, "warnings", []) or []),
            "thread_id": event.thread_id,
            "turn_id": event.turn_id,
            "desktop_ready": ready,
            "continue_result": asdict(cont_res),
            "continued_threads": continued_threads,
        }

    def _get_effective_since_epoch(self) -> float:
        last_switch_at = getattr(self.state, "last_switch_at", None)
        if last_switch_at is None:
            summary = self.state.get_summary()
            last_switch_at = summary.get("last_switch_at")
        return max(self.started_at, float(last_switch_at or 0.0))

    def _maybe_proactive_switch(self, now: float, dry_run: bool) -> Optional[dict[str, Any]]:
        threshold_remaining = self.config.proactive_switch_only_percent
        if threshold_remaining is None:
            return None

        threads = self.monitor.list_recent_user_threads(limit=5)
        if not threads:
            return None

        # Never interrupt a running user thread in proactive mode.
        if any(bool(t.is_running) for t in threads):
            return None

        latest = threads[0]
        rl = getattr(latest, "rate_limits", None)
        if rl is None or rl.primary_used_percent is None:
            return None

        # Reject stale rollout snapshots from before startup / last switch or expired 5h windows.
        freshness_floor = self._get_effective_since_epoch()
        observed_at = getattr(rl, "observed_at", None)
        if observed_at is None or float(observed_at) < freshness_floor:
            return None
        if rl.primary_resets_at is not None and float(rl.primary_resets_at) <= now:
            return None

        used_threshold = 100.0 - float(threshold_remaining)
        if float(rl.primary_used_percent) < used_threshold:
            return None

        marker = f"{latest.thread_id}:{latest.last_turn_id or latest.updated_at}"
        if marker == self._proactive_last_thread_turn:
            return None

        allowed, reason = self.state.can_switch(now, self.config)
        if not allowed:
            self.logger.debug("Proactive switch skipped (%s)", reason)
            return None

        status = self.cockpit.codex_status()
        accounts = self.cockpit.list_accounts()
        cached_quotas = self._load_cached_quotas(accounts)

        # Cross-check bound account's cached quota so a stale rollout from a prior account
        # never causes a spurious switch off a healthy account.
        if status.bound_account_id and status.bound_account_id in cached_quotas:
            bound_q = cached_quotas[status.bound_account_id]
            if (
                bound_q.status in ("available", "stale")
                and bound_q.hourly is not None
                and bound_q.hourly.remaining_percent is not None
            ):
                if float(bound_q.hourly.remaining_percent) > float(threshold_remaining):
                    self.logger.debug(
                        "Proactive switch skipped: bound account %s cached 5h remaining=%s%% > threshold=%s%%",
                        status.bound_account_id,
                        bound_q.hourly.remaining_percent,
                        threshold_remaining,
                    )
                    return None
                if bound_q.hourly.reset_at is not None and float(bound_q.hourly.reset_at) <= now:
                    return None

        refresh_fn = None if dry_run else (lambda aid: self.cockpit.get_quota(aid, refresh=True))
        degraded_ids = self._get_degraded_account_ids(now)
        selected = select_best_candidate(
            accounts,
            cached_quotas,
            status.bound_account_id,
            self.config,
            refresh_fn=refresh_fn,
            degraded_account_ids=degraded_ids,
        )
        if selected is None:
            self._proactive_last_thread_turn = marker
            return None

        target_acc, _target_quota = selected
        target_label = f"{target_acc.id} ({mask_email(target_acc.email)})"
        self.logger.info(
            "Proactive idle switch triggered (5h used=%.1f%% >= %.1f%%, no active thread). "
            "Switching silently to %s without sending continue.",
            float(rl.primary_used_percent),
            used_threshold,
            target_label,
        )
        cooldown_sec = self._apply_anti_risk_cooldown(dry_run=dry_run)
        if not dry_run and self._stop_event is not None and self._stop_event.is_set():
            self.logger.info("Watcher stop requested during cooldown; aborting proactive switch to %s", target_label)
            return {"action": "cancelled", "reason": "watcher_stopped"}

        if dry_run:
            self._proactive_last_thread_turn = marker
            return {
                "action": "dry_run_proactive_switch",
                "from_account_id": status.bound_account_id,
                "to_account_id": target_acc.id,
                "to_email": mask_email(target_acc.email),
                "primary_used_percent": rl.primary_used_percent,
                "cooldown_sec": cooldown_sec,
            }

        try:
            switch_res = self.cockpit.switch_account(
                target_acc.id,
                launch=bool(self.config.launch_desktop_on_switch),
            )
        except Exception as exc:
            self.logger.error("Proactive switch failed for target %s: %s", target_label, exc)
            self.state.record_switch(
                from_account_id=status.bound_account_id,
                to_account_id=target_acc.id,
                thread_id=latest.thread_id,
                turn_id=latest.last_turn_id,
                success=False,
                reason="proactive_idle",
                detail=f"proactive switch_account failed: {exc}",
                timestamp=float(self._time_fn()),
                switch_succeeded=False,
                continue_succeeded=False,
            )
            return {
                "action": "proactive_switch_failed",
                "from_account_id": status.bound_account_id,
                "to_account_id": target_acc.id,
                "to_email": mask_email(target_acc.email),
                "error": str(exc),
            }

        self._proactive_last_thread_turn = marker
        self.state.record_switch(
            from_account_id=status.bound_account_id,
            to_account_id=target_acc.id,
            thread_id=latest.thread_id,
            turn_id=latest.last_turn_id,
            success=True,
            reason="proactive_idle",
            detail=f"Proactive silent switch at {rl.primary_used_percent:.1f}% 5h usage (no continue sent)",
            timestamp=float(self._time_fn()),
            switch_succeeded=True,
            continue_succeeded=True,
        )
        return {
            "action": "proactive_switch",
            "from_account_id": status.bound_account_id,
            "to_account_id": target_acc.id,
            "to_email": mask_email(target_acc.email),
            "effect": getattr(switch_res, "effect", None),
            "warnings": list(getattr(switch_res, "warnings", []) or []),
            "primary_used_percent": rl.primary_used_percent,
        }

    def run_once(self, dry_run: bool = False) -> Optional[dict[str, Any]]:
        """Execute one passive scan cycle."""
        now = float(self._time_fn())
        self.last_scan_at = now
        processed_keys = self.state.get_processed_turn_keys()
        if dry_run:
            processed_keys = processed_keys | self._dry_run_processed

        since_epoch = self._get_effective_since_epoch()
        events = self.monitor.find_new_limit_events(since_epoch, processed_keys)
        if events:
            # Handle the most recent new limit event first; pass sibling events for suppression on switch.
            result = self._handle_limit_event(
                events[0],
                now=now,
                dry_run=dry_run,
                sibling_events=events[1:],
            )
        else:
            result = self._maybe_proactive_switch(now=now, dry_run=dry_run)

        if result is not None:
            self.last_action = result
        return result

    def run_forever(
        self,
        dry_run: bool = False,
        stop_event: Optional[threading.Event] = None,
        on_cycle: Optional[Callable[[Optional[dict[str, Any]]], None]] = None,
        on_started: Optional[Callable[[], None]] = None,
    ) -> None:
        """Acquire single-instance lock, run read-only preflight, and watch continuously."""
        state_file = Path(self.config.state_path) if self.config.state_path else Path("data/state.json")
        lock_path = state_file.parent / "autoswitch.lock"

        self._stop_event = stop_event
        try:
            with SingleInstanceLock(lock_path):
                if on_started is not None:
                    try:
                        on_started()
                    except Exception:
                        pass
                self.logger.info(
                    "Starting codex_autoswitch Plan B watcher (dry_run=%s, poll=%.1fs, started_at=%.0f)",
                    dry_run,
                    float(self.config.poll_interval_sec),
                    self.started_at,
                )
                preflight = self._doctor_fn(self.config)
                if not preflight.get("ok"):
                    failed = [c["name"] for c in preflight.get("checks", []) if not c.get("ok")]
                    self.logger.warning("Preflight doctor reported issues: %s", ", ".join(failed))
                else:
                    self.logger.info("Preflight doctor OK (%d accounts discovered)", len(preflight.get("accounts", [])))

                try:
                    while True:
                        if stop_event is not None and stop_event.is_set():
                            self.logger.info("Watcher stop event set; shutting down cleanly.")
                            break
                        cycle_result: Optional[dict[str, Any]] = None
                        try:
                            cycle_result = self.run_once(dry_run=dry_run)
                        except Exception as exc:
                            self.logger.error(
                                "Error in watcher poll cycle: %s",
                                exc,
                                exc_info=self.logger.isEnabledFor(logging.DEBUG),
                            )
                        if on_cycle is not None:
                            try:
                                on_cycle(cycle_result)
                            except Exception:
                                pass
                        if stop_event is not None and stop_event.is_set():
                            self.logger.info("Watcher stop event set; shutting down cleanly.")
                            break
                        if self._wait_interruptible(max(0.5, float(self.config.poll_interval_sec))):
                            self.logger.info("Watcher stop event set; shutting down cleanly.")
                            break
                except KeyboardInterrupt:
                    self.logger.info("Received KeyboardInterrupt; shutting down codex_autoswitch watcher cleanly.")
        except AlreadyRunningError as exc:
            self.logger.error("Another codex_autoswitch watcher instance is already running: %s", exc)
            raise
        finally:
            self._stop_event = None

    def manual_switch_and_continue(
        self,
        thread_id: Optional[str],
        target_account_id: Optional[str],
        dry_run: bool = False,
        send_continue: bool = True,
    ) -> dict[str, Any]:
        """One-shot manual account switch plus optional native continuation."""
        now = float(self._time_fn())
        status = self.cockpit.codex_status()
        accounts = self.cockpit.list_accounts()

        target_acc: Optional[CockpitAccount] = None
        if target_account_id:
            for acc in accounts:
                if acc.id == target_account_id:
                    target_acc = acc
                    break
            if target_acc is None:
                raise ValueError(f"Target account not found in Cockpit pool: {target_account_id}")
        else:
            cached_quotas = self._load_cached_quotas(accounts)
            refresh_fn = None if dry_run else (lambda aid: self.cockpit.get_quota(aid, refresh=True))
            degraded_ids = self._get_degraded_account_ids(now)
            selected = select_best_candidate(
                accounts,
                cached_quotas,
                status.bound_account_id,
                self.config,
                refresh_fn=refresh_fn,
                degraded_account_ids=degraded_ids,
            )
            if selected is None:
                raise RuntimeError("No eligible target account found with sufficient 5h/7d quota")
            target_acc = selected[0]

        resolved_thread_id: Optional[str] = None
        rollout_path: Optional[Path] = None
        previous_turn_id: Optional[str] = None

        if send_continue:
            recent_threads = self.monitor.list_recent_user_threads(limit=10)
            if thread_id:
                resolved_thread_id = validate_thread_uuid(thread_id)
                for th in recent_threads:
                    if th.thread_id.lower() == resolved_thread_id:
                        rollout_path = th.rollout_path
                        previous_turn_id = th.last_turn_id
                        break
            elif recent_threads:
                resolved_thread_id = validate_thread_uuid(recent_threads[0].thread_id)
                rollout_path = recent_threads[0].rollout_path
                previous_turn_id = recent_threads[0].last_turn_id

        old_pids = set((self._get_pids_fn() or {}).get("app_server_pids", []) or [])

        if dry_run:
            cont_dict = None
            if send_continue and resolved_thread_id:
                cont_res = self.continuer.continue_thread(
                    resolved_thread_id,
                    rollout_path,
                    previous_turn_id,
                    since_epoch=now,
                    dry_run=True,
                )
                cont_dict = asdict(cont_res)
            return {
                "action": "dry_run_manual_switch",
                "from_account_id": status.bound_account_id,
                "to_account_id": target_acc.id,
                "to_email": mask_email(target_acc.email),
                "thread_id": resolved_thread_id,
                "send_continue": send_continue,
                "continue_result": cont_dict,
            }

        switch_res = self.cockpit.switch_account(
            target_acc.id,
            launch=bool(self.config.launch_desktop_on_switch),
        )
        since_epoch = float(self._time_fn())

        ready = True
        cont_res: Optional[ContinueResult] = None
        if send_continue and resolved_thread_id:
            switch_effect = getattr(switch_res, "effect", "")
            should_wait_desktop = bool(self.config.launch_desktop_on_switch) or (
                switch_effect == "client_started"
            )
            if should_wait_desktop:
                ready = self.continuer.wait_for_desktop_ready(self.cockpit, target_acc.id, old_pids)
            if ready:
                cont_res = self.continuer.continue_thread(
                    resolved_thread_id,
                    rollout_path,
                    previous_turn_id,
                    since_epoch=since_epoch,
                    dry_run=False,
                )
            else:
                cont_res = ContinueResult(
                    success=False,
                    enqueued=False,
                    wake_attempts=0,
                    drained=False,
                    turn_started=False,
                    detail="Codex Desktop did not become ready before desktop_ready_timeout_sec",
                )

        overall_ok = True if cont_res is None else bool(cont_res.success)
        detail = "Manual switch completed" if cont_res is None else cont_res.detail
        self.state.record_switch(
            from_account_id=status.bound_account_id,
            to_account_id=target_acc.id,
            thread_id=resolved_thread_id,
            turn_id=previous_turn_id,
            success=overall_ok,
            reason="manual_switch",
            detail=detail,
            timestamp=float(self._time_fn()),
            switch_succeeded=True,
            continue_succeeded=overall_ok,
        )

        return {
            "action": "manual_switched",
            "from_account_id": status.bound_account_id,
            "to_account_id": target_acc.id,
            "to_email": mask_email(target_acc.email),
            "effect": getattr(switch_res, "effect", None),
            "warnings": list(getattr(switch_res, "warnings", []) or []),
            "thread_id": resolved_thread_id,
            "desktop_ready": ready,
            "continue_result": asdict(cont_res) if cont_res is not None else None,
        }
