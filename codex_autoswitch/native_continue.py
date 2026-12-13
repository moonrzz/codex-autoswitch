"""100% native Codex Desktop continuation via `codex queue` + `codex://threads/wake/<UUID>`."""

from __future__ import annotations

import inspect
import logging
import os
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Mapping, Optional, Sequence

from .discovery import find_codex_cli, get_running_codex_pids

if TYPE_CHECKING:
    from .cockpit import CockpitClient
    from .codex_monitor import CodexMonitor
    from .config import AppConfig


@dataclass
class ContinueResult:
    """Outcome of a native thread continuation attempt."""

    success: bool
    enqueued: bool
    wake_attempts: int
    drained: bool
    turn_started: bool
    detail: str


def validate_thread_uuid(thread_id: str) -> str:
    """Validate that thread_id is a strict canonical UUID for `codex://threads/wake/<UUID>`.

    Codex Desktop's `app.asar` URI parser strictly requires exact 2 path segments
    (`threads`, `wake/<UUID>`), a valid UUID, and empty query/hash components.
    """
    if not isinstance(thread_id, str):
        raise ValueError("thread_id must be a string")
    if not thread_id or thread_id != thread_id.strip():
        raise ValueError(f"Invalid thread UUID (unexpected whitespace): {thread_id!r}")
    if any(ch in thread_id for ch in ("/", "\\", "?", "#", " ")):
        raise ValueError(f"Invalid thread UUID (disallowed URI characters): {thread_id!r}")
    try:
        parsed = uuid.UUID(thread_id)
    except ValueError as exc:
        raise ValueError(f"Invalid thread UUID: {thread_id!r}") from exc
    canonical = str(parsed)
    if thread_id.lower() != canonical:
        raise ValueError(f"Thread UUID must use canonical hyphenated format: {thread_id!r}")
    return canonical


def _default_run_cmd(
    cmd: Sequence[str],
    timeout: float = 30.0,
    env: Optional[Mapping[str, str]] = None,
) -> subprocess.CompletedProcess[str]:
    kwargs: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if env is not None:
        kwargs["env"] = dict(env)
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if create_no_window:
        kwargs["creationflags"] = create_no_window
    return subprocess.run(list(cmd), **kwargs)


def _default_open_uri(uri: str) -> None:
    startfile = getattr(os, "startfile", None)
    if startfile is None:
        raise RuntimeError("os.startfile is only available on Windows")
    startfile(uri)


class NativeContinuer:
    """Continues a Codex Desktop thread natively without UI clicking or local proxies."""

    def __init__(
        self,
        codex_cli: Path,
        monitor: CodexMonitor,
        config: AppConfig,
        logger: logging.Logger,
        *,
        run_cmd: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
        open_uri: Optional[Callable[[str], None]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        time_fn: Optional[Callable[[], float]] = None,
        get_pids_fn: Optional[Callable[[], dict[str, list[int]]]] = None,
        codex_cli_resolver: Optional[Callable[[str], Optional[Path]]] = None,
    ) -> None:
        self.codex_cli = Path(codex_cli)
        self.monitor = monitor
        self.config = config
        self.logger = logger
        self._run_cmd = run_cmd or _default_run_cmd
        self._open_uri = open_uri or _default_open_uri
        self._sleep_fn = sleep_fn or time.sleep
        self._time_fn = time_fn or time.monotonic
        self._get_pids_fn = get_pids_fn or get_running_codex_pids
        self._codex_cli_resolver = codex_cli_resolver or find_codex_cli

    def _resolve_codex_cli(self, force: bool = False) -> Path:
        """Re-discover codex.exe if the cached MSIX path was removed by an update."""
        if not force and self.codex_cli.is_file():
            return self.codex_cli
        override = str(getattr(self.config, "codex_cli_path", "") or "")
        try:
            resolved = self._codex_cli_resolver(override)
        except Exception as exc:
            self.logger.warning("Failed to re-resolve codex CLI path: %s", exc)
            return self.codex_cli
        if resolved is not None:
            resolved_path = Path(resolved)
            if resolved_path != self.codex_cli:
                self.logger.info(
                    "Re-resolved codex CLI path (likely MSIX auto-update): %s -> %s",
                    self.codex_cli,
                    resolved_path,
                )
                self.codex_cli = resolved_path
        return self.codex_cli

    def wait_for_desktop_ready(
        self,
        cockpit: CockpitClient,
        expected_account_id: str,
        old_app_server_pids: set[int],
    ) -> bool:
        """Wait until Codex Desktop is bound to expected_account_id with a fresh app-server PID."""
        timeout = max(0.0, float(self.config.desktop_ready_timeout_sec))
        deadline = self._time_fn() + timeout
        old_pids = set(old_app_server_pids)

        self.logger.info(
            "Waiting up to %.1fs for Codex Desktop to bind account %s (old app-server PIDs: %s)",
            timeout,
            expected_account_id,
            sorted(old_pids),
        )

        while True:
            status = None
            try:
                status = cockpit.codex_status()
            except Exception as exc:
                self.logger.debug("Transient error querying cockpit codex_status: %s", exc)

            try:
                pids_info = self._get_pids_fn() or {}
            except Exception as exc:
                self.logger.debug("Transient error querying running Codex PIDs: %s", exc)
                pids_info = {}

            current_app_pids = set(pids_info.get("app_server_pids", []) or [])
            if old_pids:
                fresh_pids = current_app_pids - old_pids
            else:
                fresh_pids = current_app_pids

            bound_ok = (
                status is not None
                and status.bound_account_id == expected_account_id
                and bool(status.running)
            )
            if bound_ok and fresh_pids:
                self.logger.info(
                    "Codex Desktop ready on account %s (new app-server PIDs: %s); settling %.1fs",
                    expected_account_id,
                    sorted(fresh_pids),
                    float(self.config.post_switch_settle_sec),
                )
                settle = max(0.0, float(self.config.post_switch_settle_sec))
                if settle > 0:
                    self._sleep_fn(settle)
                return True

            remaining = deadline - self._time_fn()
            if remaining <= 0:
                break
            self._sleep_fn(min(1.0, remaining))

        self.logger.warning(
            "Timed out after %.1fs waiting for Codex Desktop to become ready on account %s",
            timeout,
            expected_account_id,
        )
        return False

    def enqueue_continue(
        self,
        thread_id: str,
        prompt: Optional[str] = None,
        dry_run: bool = False,
    ) -> bool:
        """Enqueue a continuation prompt into `~/.codex/queue_1.sqlite` via `codex.exe queue`."""
        canonical_id = validate_thread_uuid(thread_id)
        message = self.config.continue_prompt if prompt is None else prompt
        if not isinstance(message, str) or not message.strip():
            raise ValueError("Continuation prompt must be a non-empty string")

        if self.monitor.has_queued_message(canonical_id, message):
            self.logger.info(
                "Thread %s already has matching queued message; skipping duplicate enqueue.",
                canonical_id,
            )
            return True

        if dry_run:
            self.logger.info(
                "[DRY-RUN] Would run: %s queue --thread %s --message %r",
                self.codex_cli.name,
                canonical_id,
                message,
            )
            return True

        # Handle Windows Store MSIX auto-updates where the cached versioned folder was removed.
        if self._run_cmd is _default_run_cmd and not self.codex_cli.is_file():
            self._resolve_codex_cli(force=True)

        # Omit --resume: Codex Desktop runs a private app-server, not a shared local daemon.
        cmd = [str(self.codex_cli), "queue", "--thread", canonical_id, "--message", message]

        self.logger.info("Enqueueing continuation message for thread %s via codex queue", canonical_id)
        env = dict(os.environ)
        codex_home = getattr(self.monitor, "codex_home", None)
        if codex_home is not None:
            env["CODEX_HOME"] = str(codex_home)

        sig = inspect.signature(self._run_cmd)
        accepts_env = "env" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )

        def _invoke(invoke_cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if accepts_env:
                return self._run_cmd(invoke_cmd, env=env)
            return self._run_cmd(invoke_cmd)

        try:
            proc = _invoke(cmd)
        except FileNotFoundError as exc:
            old_path = self.codex_cli
            new_path = self._resolve_codex_cli(force=True)
            if new_path != old_path:
                retry_cmd = [str(new_path), *cmd[1:]]
                try:
                    proc = _invoke(retry_cmd)
                except Exception as retry_exc:
                    self.logger.error(
                        "Failed to execute codex queue for thread %s after re-resolving path: %s",
                        canonical_id,
                        retry_exc,
                    )
                    return False
            else:
                self.logger.error("Failed to execute codex queue for thread %s: %s", canonical_id, exc)
                return False
        except Exception as exc:
            self.logger.error("Failed to execute codex queue for thread %s: %s", canonical_id, exc)
            return False

        if proc.returncode != 0:
            err_preview = (proc.stderr or proc.stdout or "").strip()[:300]
            self.logger.error(
                "codex queue failed (rc=%s) for thread %s: %s",
                proc.returncode,
                canonical_id,
                err_preview,
            )
            return False

        confirmed = self.monitor.has_queued_message(canonical_id, message)
        if not confirmed:
            queued_count = self.monitor.count_queued_items(canonical_id)
            confirmed = queued_count is not None and queued_count > 0
        if not confirmed:
            self.logger.warning(
                "codex queue returned 0 for thread %s, but no queued item was observed in queue_1.sqlite",
                canonical_id,
            )
            return False

        self.logger.info("Confirmed queued continuation item in queue_1.sqlite for thread %s", canonical_id)
        return True

    def trigger_wake_uri(
        self,
        thread_id: str,
        focus: bool = False,
        dry_run: bool = False,
    ) -> None:
        """Trigger native Codex Desktop deep-link `codex://threads/wake/<UUID>`."""
        canonical_id = validate_thread_uuid(thread_id)
        wake_uri = f"codex://threads/wake/{canonical_id}"
        focus_uri = f"codex://threads/{canonical_id}"

        if dry_run:
            self.logger.info("[DRY-RUN] Would open native wake URI: %s", wake_uri)
            if focus:
                self.logger.info("[DRY-RUN] Would open native focus URI: %s", focus_uri)
            return

        self.logger.info("Opening native wake URI: %s", wake_uri)
        self._open_uri(wake_uri)
        if focus:
            # Brief gap prevents Electron single-instance deep-link handler from racing two URIs.
            self._sleep_fn(0.6)
            self.logger.info("Opening native thread focus URI: %s", focus_uri)
            self._open_uri(focus_uri)

    def continue_thread(
        self,
        thread_id: str,
        rollout_path: Optional[Path],
        previous_turn_id: Optional[str],
        since_epoch: float,
        dry_run: bool = False,
        prompt: Optional[str] = None,
        focus: Optional[bool] = None,
    ) -> ContinueResult:
        """Enqueue continuation prompt and wake Codex Desktop until drained or new turn starts."""
        canonical_id = validate_thread_uuid(thread_id)
        use_focus = self.config.focus_thread_window if focus is None else focus

        enqueued = self.enqueue_continue(canonical_id, prompt=prompt, dry_run=dry_run)
        if not enqueued:
            return ContinueResult(
                success=False,
                enqueued=False,
                wake_attempts=0,
                drained=False,
                turn_started=False,
                detail="Failed to enqueue continuation message via codex queue",
            )

        if dry_run:
            self.trigger_wake_uri(canonical_id, focus=use_focus, dry_run=True)
            return ContinueResult(
                success=True,
                enqueued=True,
                wake_attempts=1,
                drained=False,
                turn_started=False,
                detail="Dry-run: simulated codex queue + codex://threads/wake/<UUID>",
            )

        max_attempts = max(1, int(self.config.wake_retries))
        retry_interval = max(0.0, float(self.config.wake_retry_interval_sec))
        drain_timeout = max(0.0, float(self.config.queue_drain_timeout_sec))
        overall_deadline = self._time_fn() + drain_timeout
        last_wake_error = ""
        attempts_made = 0

        for attempt in range(1, max_attempts + 1):
            if attempt > 1 and self._time_fn() >= overall_deadline:
                break
            attempts_made = attempt
            try:
                self.trigger_wake_uri(
                    canonical_id,
                    focus=(use_focus and attempt == 1),
                    dry_run=False,
                )
            except Exception as exc:
                last_wake_error = str(exc)
                self.logger.warning(
                    "Wake URI attempt %d/%d failed for thread %s: %s",
                    attempt,
                    max_attempts,
                    canonical_id,
                    exc,
                )

            attempt_deadline = min(overall_deadline, self._time_fn() + retry_interval)
            while True:
                queued_count = self.monitor.count_queued_items(canonical_id)
                # Only treat explicit 0 as drained; None indicates transient SQLite lock/error.
                drained = queued_count is not None and queued_count == 0
                turn_started = bool(
                    rollout_path is not None
                    and self.monitor.has_turn_started_after(
                        rollout_path,
                        previous_turn_id,
                        since_epoch,
                    )
                )
                if drained or turn_started:
                    reasons = []
                    if drained:
                        reasons.append("queue drained")
                    if turn_started:
                        reasons.append("new turn started")
                    detail = f"Continuation verified on wake attempt {attempt}: {' & '.join(reasons)}"
                    self.logger.info("Thread %s: %s", canonical_id, detail)
                    return ContinueResult(
                        success=True,
                        enqueued=True,
                        wake_attempts=attempt,
                        drained=drained,
                        turn_started=turn_started,
                        detail=detail,
                    )

                remaining = attempt_deadline - self._time_fn()
                if remaining <= 0:
                    break
                self._sleep_fn(min(1.0, remaining))

        detail = (
            f"Queued item was not drained and no new turn started after {attempts_made} wake attempt(s)"
        )
        if last_wake_error:
            detail = f"{detail} (last wake error: {last_wake_error})"
        self.logger.warning("Thread %s: %s", canonical_id, detail)
        return ContinueResult(
            success=False,
            enqueued=True,
            wake_attempts=attempts_made,
            drained=False,
            turn_started=False,
            detail=detail,
        )
