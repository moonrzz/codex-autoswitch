"""Read-only passive monitoring of ~/.codex SQLite databases and rollout JSONL files."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Union


@dataclass(frozen=True)
class RateLimitSnapshot:
    limit_id: str
    primary_used_percent: Optional[float]
    primary_window_minutes: Optional[int]
    primary_resets_at: Optional[int]
    secondary_used_percent: Optional[float]
    secondary_window_minutes: Optional[int]
    secondary_resets_at: Optional[int]
    plan_type: Optional[str] = None
    observed_at: Optional[float] = None

    @property
    def primary_remaining_percent(self) -> Optional[float]:
        if self.primary_used_percent is None:
            return None
        return max(0.0, min(100.0, 100.0 - self.primary_used_percent))

    @property
    def secondary_remaining_percent(self) -> Optional[float]:
        if self.secondary_used_percent is None:
            return None
        return max(0.0, min(100.0, 100.0 - self.secondary_used_percent))


@dataclass(frozen=True)
class LimitEvent:
    thread_id: str
    turn_id: str
    rollout_path: Path
    cwd: str
    title: str
    completed_at: float
    error_code: str
    error_message: str
    rate_limits: Optional[RateLimitSnapshot] = None
    source: str = "rollout"


@dataclass(frozen=True)
class ThreadActivity:
    thread_id: str
    rollout_path: Path
    cwd: str
    title: str
    updated_at: float
    model: Optional[str] = None
    creator_account_id: Optional[str] = None
    is_running: bool = False
    last_turn_id: Optional[str] = None
    last_started_turn_id: Optional[str] = None
    last_completed_turn_id: Optional[str] = None
    last_error_code: Optional[str] = None
    last_error_message: Optional[str] = None
    last_event_at: Optional[float] = None
    rate_limits: Optional[RateLimitSnapshot] = None


def normalize_windows_path(raw: str) -> str:
    """Strip Windows extended-length path prefixes (`\\\\?\\`, `\\\\?\\UNC\\`)."""
    if not raw:
        return ""
    text = str(raw).strip()
    if text.startswith("\\\\?\\UNC\\"):
        return "\\\\" + text[8:]
    if text.startswith("\\\\?\\"):
        return text[4:]
    if text.startswith("//?/UNC/"):
        return "//" + text[8:]
    if text.startswith("//?/"):
        return text[4:]
    return text


def _parse_iso_timestamp(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        return ts / 1000.0 if ts > 1e12 else ts
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _is_usage_limit_error(code: Optional[str]) -> bool:
    if not code:
        return False
    normalized = str(code).strip().lower().replace("_", "")
    return normalized == "usagelimitexceeded"


def _extract_error_info(error_obj: Any) -> tuple[Optional[str], str]:
    if not isinstance(error_obj, dict):
        return None, ""
    code = error_obj.get("codex_error_info") or error_obj.get("codexErrorInfo")
    msg = str(error_obj.get("message") or "")
    return (str(code) if code is not None else None), msg


def _extract_rate_limit_snapshot(
    rate_limits: Any, observed_at: Optional[float]
) -> Optional[RateLimitSnapshot]:
    if not isinstance(rate_limits, dict):
        return None
    limit_id = rate_limits.get("limit_id")
    # Strictly filter to `codex` (ignore `premium` where `primary` is null).
    if limit_id != "codex":
        return None
    primary = rate_limits.get("primary") if isinstance(rate_limits.get("primary"), dict) else {}
    secondary = rate_limits.get("secondary") if isinstance(rate_limits.get("secondary"), dict) else {}
    return RateLimitSnapshot(
        limit_id="codex",
        primary_used_percent=_as_float(primary.get("used_percent")),
        primary_window_minutes=_as_int(primary.get("window_minutes")),
        primary_resets_at=_as_int(primary.get("resets_at")),
        secondary_used_percent=_as_float(secondary.get("used_percent")),
        secondary_window_minutes=_as_int(secondary.get("window_minutes")),
        secondary_resets_at=_as_int(secondary.get("resets_at")),
        plan_type=str(rate_limits["plan_type"]) if rate_limits.get("plan_type") else None,
        observed_at=observed_at,
    )


def parse_rollout_tail(
    rollout_path: Union[Path, str],
    max_bytes: int = 524288,
    *,
    active_mtime_window_sec: float = 600.0,
    now: Optional[float] = None,
    max_expand_bytes: int = 8 * 1024 * 1024,
) -> dict[str, Any]:
    """Read the tail of a rollout JSONL file and extract rate limits, active status, and limit events.

    Starts at `max_bytes` (default 512KB) and adaptively doubles up to `max_expand_bytes` (default 8MB)
    when a large single line (e.g. multi-MB `compacted` entry) or long tool-output burst hides
    lifecycle events or `rate_limits`.
    """
    path = Path(rollout_path)
    result: dict[str, Any] = {
        "exists": False,
        "file_mtime": None,
        "rate_limits": None,
        "last_task_started": None,
        "last_task_complete": None,
        "last_turn_aborted": None,
        "last_limit_event": None,
        "started_turns": [],
        "completed_turns": [],
        "closed_turn_ids": set(),
        "is_running": False,
        "last_event_at": None,
        "last_turn_id": None,
    }
    if not path.is_file():
        return result

    stat = path.stat()
    file_mtime = float(stat.st_mtime)
    file_size = stat.st_size
    result["exists"] = True
    result["file_mtime"] = file_mtime

    initial_window = max(1024, int(max_bytes))
    cap_window = max(initial_window, int(max_expand_bytes))
    window = min(file_size, initial_window) if file_size > 0 else initial_window

    rate_limits: Optional[RateLimitSnapshot] = None
    last_task_started: Optional[dict[str, Any]] = None
    last_task_complete: Optional[dict[str, Any]] = None
    last_turn_aborted: Optional[dict[str, Any]] = None
    last_limit_event: Optional[dict[str, Any]] = None
    started_turns: list[dict[str, Any]] = []
    completed_turns: list[dict[str, Any]] = []
    closed_turn_ids: set[str] = set()
    last_event_at: Optional[float] = None
    last_turn_id: Optional[str] = None
    last_lifecycle_kind: Optional[str] = None

    while True:
        seek_offset = max(0, file_size - window)
        with path.open("rb") as handle:
            if seek_offset > 0:
                handle.seek(seek_offset)
            raw_bytes = handle.read()

        newline_idx = 0
        if seek_offset > 0:
            # Discard the first partial line when reading from mid-file.
            newline_idx = raw_bytes.find(b"\n")
            raw_bytes = raw_bytes[newline_idx + 1 :] if newline_idx != -1 else b""

        text = raw_bytes.decode("utf-8", errors="replace")

        rate_limits = None
        last_task_started = None
        last_task_complete = None
        last_turn_aborted = None
        last_limit_event = None
        started_turns = []
        completed_turns = []
        closed_turn_ids = set()
        last_event_at = None
        last_turn_id = None
        last_lifecycle_kind = None

        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue

            ts = _parse_iso_timestamp(obj.get("timestamp"))
            if ts is not None and (last_event_at is None or ts >= last_event_at):
                last_event_at = ts

            if obj.get("type") != "event_msg":
                continue
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                continue
            ptype = payload.get("type")

            if ptype == "token_count":
                snap = _extract_rate_limit_snapshot(payload.get("rate_limits"), ts)
                if snap is not None:
                    rate_limits = snap

            elif ptype == "task_started":
                turn_id = payload.get("turn_id")
                if not turn_id and isinstance(payload.get("turn_attribution"), dict):
                    turn_id = payload["turn_attribution"].get("turn_id")
                turn_id_str = str(turn_id) if turn_id else ""
                entry = {"turn_id": turn_id_str, "timestamp": ts}
                last_task_started = entry
                started_turns.append(entry)
                if turn_id_str:
                    last_turn_id = turn_id_str
                last_lifecycle_kind = "task_started"

            elif ptype == "task_complete":
                turn_id_str = str(payload.get("turn_id") or "")
                error_code, error_message = _extract_error_info(payload.get("error"))
                # Prefer fractional ISO `timestamp` over integer `payload.completed_at` to preserve sub-second ordering.
                completed_ts = (
                    ts if ts is not None else _parse_iso_timestamp(payload.get("completed_at"))
                )
                entry = {
                    "turn_id": turn_id_str,
                    "timestamp": completed_ts,
                    "error_code": error_code,
                    "error_message": error_message,
                }
                last_task_complete = entry
                completed_turns.append(entry)
                if turn_id_str:
                    closed_turn_ids.add(turn_id_str)
                    last_turn_id = turn_id_str
                last_lifecycle_kind = "task_complete"
                if _is_usage_limit_error(error_code):
                    last_limit_event = entry

            elif ptype == "turn_aborted":
                turn_id_str = str(payload.get("turn_id") or "")
                entry = {"turn_id": turn_id_str, "timestamp": ts}
                last_turn_aborted = entry
                if turn_id_str:
                    closed_turn_ids.add(turn_id_str)
                    last_turn_id = turn_id_str
                last_lifecycle_kind = "turn_aborted"

        has_lifecycle = (
            last_task_started is not None
            or last_task_complete is not None
            or last_turn_aborted is not None
        )
        need_expand = seek_offset > 0 and (
            newline_idx == -1 or not has_lifecycle or rate_limits is None
        )
        if not need_expand or window >= min(file_size, cap_window):
            break
        window = min(file_size, cap_window, window * 2)

    current_time = float(time.time() if now is None else now)
    is_recent = (current_time - file_mtime) <= active_mtime_window_sec
    is_running = False
    if last_task_started is not None and is_recent:
        started_tid = last_task_started.get("turn_id") or ""
        if started_tid:
            is_running = started_tid not in closed_turn_ids and last_lifecycle_kind == "task_started"
        else:
            is_running = last_lifecycle_kind == "task_started"

    result.update(
        {
            "rate_limits": rate_limits,
            "last_task_started": last_task_started,
            "last_task_complete": last_task_complete,
            "last_turn_aborted": last_turn_aborted,
            "last_limit_event": last_limit_event,
            "started_turns": started_turns,
            "completed_turns": completed_turns,
            "closed_turn_ids": closed_turn_ids,
            "is_running": is_running,
            "last_event_at": last_event_at,
            "last_turn_id": last_turn_id,
        }
    )
    return result


def _collect_json_strings(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_json_strings(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_json_strings(item, out)


class CodexMonitor:
    """Strictly read-only monitor for `~/.codex/` SQLite DBs and rollout logs."""

    def __init__(
        self,
        codex_home: Union[Path, str],
        *,
        active_mtime_window_sec: float = 600.0,
        rollout_tail_bytes: int = 524288,
    ) -> None:
        self.codex_home = Path(codex_home)
        self.active_mtime_window_sec = float(active_mtime_window_sec)
        self.rollout_tail_bytes = int(rollout_tail_bytes)

    @property
    def state_db_path(self) -> Path:
        return self.codex_home / "state_5.sqlite"

    @property
    def thread_history_db_path(self) -> Path:
        return self.codex_home / "thread_history_1.sqlite"

    @property
    def queue_db_path(self) -> Path:
        return self.codex_home / "queue_1.sqlite"

    @staticmethod
    def _connect_ro(db_path: Path) -> sqlite3.Connection:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=5.0)

    def _query_latest_history_turn(self, thread_id: str) -> Optional[dict[str, Any]]:
        if not self.thread_history_db_path.is_file():
            return None
        try:
            con = self._connect_ro(self.thread_history_db_path)
        except sqlite3.Error:
            return None
        try:
            row = con.execute(
                """
                SELECT turn_id, status, error_json, started_at, completed_at
                FROM thread_turns
                WHERE thread_id = ?
                ORDER BY COALESCE(started_at, 0) DESC, rollout_ordinal DESC
                LIMIT 1
                """,
                (thread_id,),
            ).fetchone()
            if not row:
                return None
            turn_id, status, error_json, started_at, completed_at = row
            error_code: Optional[str] = None
            error_message = ""
            if error_json:
                try:
                    parsed_err = json.loads(error_json)
                    error_code, error_message = _extract_error_info(parsed_err)
                except json.JSONDecodeError:
                    error_message = str(error_json)
            return {
                "turn_id": str(turn_id),
                "status": str(status or ""),
                "error_code": error_code,
                "error_message": error_message,
                "started_at": _parse_iso_timestamp(started_at),
                "completed_at": _parse_iso_timestamp(completed_at),
            }
        except sqlite3.Error:
            return None
        finally:
            con.close()

    def _list_thread_rows(self, limit: int = 10) -> list[dict[str, Any]]:
        if not self.state_db_path.is_file():
            return []
        try:
            con = self._connect_ro(self.state_db_path)
        except sqlite3.Error:
            return []
        try:
            rows = con.execute(
                """
                SELECT id, rollout_path, cwd, title, updated_at, model, creator_account_id
                FROM threads
                WHERE thread_source = 'user' AND archived = 0
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            items: list[dict[str, Any]] = []
            for row in rows:
                tid, rollout_raw, cwd_raw, title, updated_at, model, creator_account_id = row
                items.append(
                    {
                        "thread_id": str(tid),
                        "rollout_path": Path(normalize_windows_path(str(rollout_raw or ""))),
                        "cwd": normalize_windows_path(str(cwd_raw or "")),
                        "title": str(title or ""),
                        "updated_at": _parse_iso_timestamp(updated_at) or 0.0,
                        "model": str(model) if model else None,
                        "creator_account_id": str(creator_account_id) if creator_account_id else None,
                    }
                )
            return items
        except sqlite3.Error:
            return []
        finally:
            con.close()

    def _is_thread_running(
        self,
        tail: dict[str, Any],
        hist: Optional[dict[str, Any]],
        now: Optional[float],
    ) -> bool:
        if tail.get("is_running"):
            return True
        file_mtime = tail.get("file_mtime")
        if file_mtime is None or hist is None or hist.get("status") != "inProgress":
            return False
        current_time = float(time.time() if now is None else now)
        if (current_time - float(file_mtime)) > self.active_mtime_window_sec:
            return False
        hist_tid = str(hist.get("turn_id") or "")
        closed_ids = tail.get("closed_turn_ids") or set()
        if hist_tid and hist_tid in closed_ids:
            return False
        last_complete = tail.get("last_task_complete")
        hist_started = hist.get("started_at")
        if (
            isinstance(last_complete, dict)
            and last_complete.get("timestamp") is not None
            and hist_started is not None
            and float(last_complete["timestamp"]) >= float(hist_started)
        ):
            return False
        return True

    def list_recent_user_threads(
        self, limit: int = 10, *, now: Optional[float] = None
    ) -> list[ThreadActivity]:
        """List recent non-archived user threads with rollout activity & rate-limit state."""
        rows = self._list_thread_rows(limit=limit)
        activities: list[ThreadActivity] = []
        for row in rows:
            tail = parse_rollout_tail(
                row["rollout_path"],
                max_bytes=self.rollout_tail_bytes,
                active_mtime_window_sec=self.active_mtime_window_sec,
                now=now,
            )
            hist = self._query_latest_history_turn(row["thread_id"])
            is_running = self._is_thread_running(tail, hist, now)
            last_started = tail.get("last_task_started") or {}
            last_complete = tail.get("last_task_complete") or {}
            started_tid = last_started.get("turn_id") or (
                hist["turn_id"] if is_running and hist else None
            )
            last_turn_id = tail.get("last_turn_id") or (
                hist["turn_id"] if hist else None
            )
            activities.append(
                ThreadActivity(
                    thread_id=row["thread_id"],
                    rollout_path=row["rollout_path"],
                    cwd=row["cwd"],
                    title=row["title"],
                    updated_at=row["updated_at"],
                    model=row["model"],
                    creator_account_id=row["creator_account_id"],
                    is_running=is_running,
                    last_turn_id=last_turn_id,
                    last_started_turn_id=started_tid,
                    last_completed_turn_id=last_complete.get("turn_id") or None,
                    last_error_code=last_complete.get("error_code"),
                    last_error_message=last_complete.get("error_message") or None,
                    last_event_at=tail.get("last_event_at"),
                    rate_limits=tail.get("rate_limits"),
                )
            )
        return activities

    def find_new_limit_events(
        self,
        since_epoch: float,
        processed_turn_keys: set[str],
        *,
        limit: int = 10,
        now: Optional[float] = None,
    ) -> list[LimitEvent]:
        """Find unprocessed `usage_limit_exceeded` events on user threads since `since_epoch`."""
        rows = self._list_thread_rows(limit=limit)
        events: list[LimitEvent] = []

        for row in rows:
            tid = row["thread_id"]
            rollout_path: Path = row["rollout_path"]
            tail = parse_rollout_tail(
                rollout_path,
                max_bytes=self.rollout_tail_bytes,
                active_mtime_window_sec=self.active_mtime_window_sec,
                now=now,
            )
            hist = self._query_latest_history_turn(tid)

            # Skip threads that already have a newer turn actively running.
            if self._is_thread_running(tail, hist, now):
                continue

            detected: Optional[LimitEvent] = None
            last_complete = tail.get("last_task_complete")
            last_started = tail.get("last_task_started")

            # Primary detection: latest completed turn in rollout tail failed with usage_limit_exceeded.
            if isinstance(last_complete, dict) and _is_usage_limit_error(
                last_complete.get("error_code")
            ):
                turn_id = str(last_complete.get("turn_id") or "")
                completed_at = last_complete.get("timestamp")
                if completed_at is None:
                    completed_at = tail.get("file_mtime") or row["updated_at"]
                completed_ts = float(completed_at)

                # Ensure no newer turn was started after this limit failure.
                superseded = False
                if isinstance(last_started, dict):
                    started_tid = str(last_started.get("turn_id") or "")
                    started_ts = last_started.get("timestamp")
                    if started_tid and started_tid != turn_id:
                        if started_ts is None or float(started_ts) >= completed_ts:
                            superseded = True

                turn_key = f"{tid}:{turn_id}"
                if (
                    not superseded
                    and turn_id
                    and completed_ts >= since_epoch
                    and turn_key not in processed_turn_keys
                ):
                    detected = LimitEvent(
                        thread_id=tid,
                        turn_id=turn_id,
                        rollout_path=rollout_path,
                        cwd=row["cwd"],
                        title=row["title"],
                        completed_at=completed_ts,
                        error_code="usage_limit_exceeded",
                        error_message=str(last_complete.get("error_message") or ""),
                        rate_limits=tail.get("rate_limits"),
                        source="rollout",
                    )

            # Secondary confirmation: thread_history_1.sqlite latest turn (if rollout missed it).
            if detected is None:
                if (
                    hist is not None
                    and hist["status"] == "failed"
                    and _is_usage_limit_error(hist["error_code"])
                ):
                    turn_id = hist["turn_id"]
                    completed_ts = float(
                        hist["completed_at"] or hist["started_at"] or row["updated_at"]
                    )
                    turn_key = f"{tid}:{turn_id}"
                    # Also verify rollout hasn't moved past this turn.
                    rollout_moved_on = False
                    if isinstance(last_complete, dict):
                        lc_tid = str(last_complete.get("turn_id") or "")
                        lc_ts = last_complete.get("timestamp")
                        if lc_tid and lc_tid != turn_id and lc_ts is not None and float(lc_ts) > completed_ts:
                            rollout_moved_on = True
                    if (
                        not rollout_moved_on
                        and turn_id
                        and completed_ts >= since_epoch
                        and turn_key not in processed_turn_keys
                    ):
                        detected = LimitEvent(
                            thread_id=tid,
                            turn_id=turn_id,
                            rollout_path=rollout_path,
                            cwd=row["cwd"],
                            title=row["title"],
                            completed_at=completed_ts,
                            error_code="usage_limit_exceeded",
                            error_message=hist["error_message"],
                            rate_limits=tail.get("rate_limits"),
                            source="thread_history",
                        )

            if detected is not None:
                events.append(detected)

        events.sort(key=lambda ev: ev.completed_at, reverse=True)
        return events

    def count_queued_items(self, thread_id: str) -> Optional[int]:
        """Count pending rows in `queue_1.sqlite -> queued_items` for a thread (read-only).

        Returns `None` on transient SQLite errors (e.g. `SQLITE_BUSY`) so callers do not
        misinterpret a lock error as an empty/drained queue.
        """
        if not self.queue_db_path.is_file():
            return 0
        try:
            con = self._connect_ro(self.queue_db_path)
        except sqlite3.Error:
            return None
        try:
            row = con.execute(
                "SELECT COUNT(*) FROM queued_items WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return 0
            return None
        except sqlite3.Error:
            return None
        finally:
            con.close()

    def has_queued_message(self, thread_id: str, message: Optional[str] = None) -> bool:
        """Check whether `queue_1.sqlite -> queued_items` contains a queued item (matching `message` if given)."""
        if not self.queue_db_path.is_file():
            return False
        try:
            con = self._connect_ro(self.queue_db_path)
        except sqlite3.Error:
            return False
        try:
            rows = con.execute(
                "SELECT payload_json FROM queued_items WHERE thread_id = ? ORDER BY queue_order ASC",
                (thread_id,),
            ).fetchall()
            if not rows:
                return False
            if message is None:
                return True
            needle = message.strip()
            for (payload_raw,) in rows:
                if not isinstance(payload_raw, str):
                    continue
                try:
                    parsed = json.loads(payload_raw)
                    strings: list[str] = []
                    _collect_json_strings(parsed, strings)
                    if any(s.strip() == needle for s in strings):
                        return True
                except json.JSONDecodeError:
                    if needle and needle in payload_raw:
                        return True
            return False
        except sqlite3.Error:
            return False
        finally:
            con.close()

    def has_turn_started_after(
        self,
        rollout_path: Optional[Union[Path, str]],
        previous_turn_id: Optional[str],
        since_epoch: float,
    ) -> bool:
        """Return True if a new turn (different from `previous_turn_id`) started at/after `since_epoch`."""
        if not rollout_path:
            return False
        tail = parse_rollout_tail(
            Path(rollout_path),
            max_bytes=self.rollout_tail_bytes,
            active_mtime_window_sec=self.active_mtime_window_sec,
        )
        for entry in tail.get("started_turns", []):
            if not isinstance(entry, dict):
                continue
            turn_id = str(entry.get("turn_id") or "")
            ts = entry.get("timestamp")
            if previous_turn_id and turn_id == previous_turn_id:
                continue
            if ts is not None and float(ts) >= since_epoch:
                return True
        return False
