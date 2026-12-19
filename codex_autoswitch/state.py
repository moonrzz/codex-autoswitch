"""Persistent daemon state, switch rate-limiting, circuit breaker, and single-instance lock."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional, Union

from .config import AppConfig

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class AlreadyRunningError(RuntimeError):
    """Raised when another watcher instance already holds the single-instance lock."""


class StateStore:
    """Atomic JSON state store for processed limit turns, switch history, and circuit breaker."""

    MAX_PROCESSED_TURNS = 500
    MAX_SWITCH_HISTORY = 200

    def __init__(self, state_path: Union[Path, str]) -> None:
        self.state_path = Path(state_path)
        self._data: dict[str, Any] = self._default_state()
        self._load()

    @staticmethod
    def _default_state() -> dict[str, Any]:
        return {
            "version": 1,
            "processed_turns": {},
            "switch_history": [],
            "last_switch_at": None,
            "consecutive_failures": 0,
            "circuit_open_until": None,
            "account_health": {},
        }

    def _load(self) -> None:
        if not self.state_path.is_file():
            self._data = self._default_state()
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = self._default_state()
                merged.update(raw)
                if not isinstance(merged.get("processed_turns"), dict):
                    merged["processed_turns"] = {}
                if not isinstance(merged.get("switch_history"), list):
                    merged["switch_history"] = []
                if not isinstance(merged.get("account_health"), dict):
                    merged["account_health"] = {}
                self._data = merged
        except Exception:
            # Corrupted state file should not crash the daemon permanently; start fresh safely.
            self._data = self._default_state()

    def reload(self) -> None:
        """Reload state from disk (useful when GUI/daemon share the same state.json)."""
        self._load()

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, indent=2, ensure_ascii=False) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.state_path.name}.",
            suffix=".tmp",
            dir=str(self.state_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.state_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @staticmethod
    def make_turn_key(thread_id: str, turn_id: str) -> str:
        return f"{thread_id}:{turn_id}"

    def _resolve_key(self, thread_id_or_key: str, turn_id: Optional[str]) -> str:
        if turn_id is not None:
            return self.make_turn_key(thread_id_or_key, turn_id)
        return thread_id_or_key

    @property
    def last_switch_at(self) -> Optional[float]:
        val = self._data.get("last_switch_at")
        return float(val) if val is not None else None

    @property
    def processed_keys(self) -> set[str]:
        return set(self._data.get("processed_turns", {}).keys())

    def get_processed_turn_keys(self) -> set[str]:
        return self.processed_keys

    def is_processed(self, thread_id_or_key: str, turn_id: Optional[str] = None) -> bool:
        key = self._resolve_key(thread_id_or_key, turn_id)
        return key in self._data["processed_turns"]

    def mark_processed(
        self,
        thread_id_or_key: str,
        turn_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        timestamp: Optional[float] = None,
    ) -> str:
        key = self._resolve_key(thread_id_or_key, turn_id)
        entry: dict[str, Any] = {
            "processed_at": float(time.time() if timestamp is None else timestamp),
        }
        if metadata:
            entry.update(metadata)
        processed = self._data["processed_turns"]
        processed[key] = entry

        # Prune oldest entries if exceeding cap.
        if len(processed) > self.MAX_PROCESSED_TURNS:
            ordered = sorted(
                processed.items(),
                key=lambda item: float(
                    item[1].get("processed_at", 0.0) if isinstance(item[1], dict) else 0.0
                ),
            )
            excess = len(processed) - self.MAX_PROCESSED_TURNS
            for old_key, _ in ordered[:excess]:
                processed.pop(old_key, None)

        self._save()
        return key

    @staticmethod
    def _record_switched(rec: dict[str, Any]) -> bool:
        if "switch_succeeded" in rec:
            return bool(rec["switch_succeeded"])
        return bool(rec.get("success", True))

    def can_switch(self, now: float, config: AppConfig) -> tuple[bool, str]:
        """Check circuit breaker, minimum switch interval, and hourly switch cap."""
        circuit_until = self._data.get("circuit_open_until")
        if circuit_until is not None and now < float(circuit_until):
            remaining = int(max(1.0, float(circuit_until) - now))
            return False, f"circuit_breaker_open ({remaining}s remaining)"

        last_switch_at = self._data.get("last_switch_at")
        if last_switch_at is not None and config.min_switch_interval_sec > 0:
            elapsed = now - float(last_switch_at)
            if elapsed < config.min_switch_interval_sec:
                remaining = int(max(1.0, config.min_switch_interval_sec - elapsed))
                return False, f"min_switch_interval ({remaining}s remaining)"

        cutoff = now - 3600.0
        recent_switches = [
            rec
            for rec in self._data.get("switch_history", [])
            if isinstance(rec, dict)
            and float(rec.get("timestamp", 0.0)) >= cutoff
            and self._record_switched(rec)
        ]
        if len(recent_switches) >= config.max_switches_per_hour:
            return (
                False,
                f"max_switches_per_hour ({len(recent_switches)}/{config.max_switches_per_hour})",
            )

        return True, "ok"

    def record_switch(
        self,
        from_account_id: Optional[str] = None,
        to_account_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        success: bool = True,
        reason: str = "",
        detail: str = "",
        timestamp: Optional[float] = None,
        circuit_breaker_threshold: int = 3,
        circuit_breaker_cooldown_sec: float = 900.0,
        *,
        switch_succeeded: Optional[bool] = None,
        continue_succeeded: Optional[bool] = None,
    ) -> dict[str, Any]:
        ts = float(time.time() if timestamp is None else timestamp)
        effective_switch_ok = bool(success) if switch_succeeded is None else bool(switch_succeeded)
        effective_continue_ok = (
            bool(success) if continue_succeeded is None else bool(continue_succeeded)
        )
        record = {
            "timestamp": ts,
            "from_account_id": from_account_id,
            "to_account_id": to_account_id,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "success": bool(success),
            "switch_succeeded": effective_switch_ok,
            "continue_succeeded": effective_continue_ok,
            "reason": str(reason or ""),
            "detail": str(detail or ""),
        }
        history = self._data["switch_history"]
        history.append(record)
        if len(history) > self.MAX_SWITCH_HISTORY:
            del history[: len(history) - self.MAX_SWITCH_HISTORY]

        # Real account switches ALWAYS count toward min_switch_interval and hourly cap,
        # even if post-switch continuation failed.
        if effective_switch_ok:
            self._data["last_switch_at"] = ts

        if success:
            self._data["consecutive_failures"] = 0
            self._data["circuit_open_until"] = None
        else:
            failures = int(self._data.get("consecutive_failures", 0)) + 1
            self._data["consecutive_failures"] = failures
            if failures >= max(1, int(circuit_breaker_threshold)):
                self._data["circuit_open_until"] = ts + float(circuit_breaker_cooldown_sec)

        self._save()
        return record

    def record_account_health(
        self,
        account_id: str,
        health_record: dict[str, Any],
    ) -> dict[str, Any]:
        """Persist the latest degradation fingerprint check result for an account."""
        aid = str(account_id or "").strip()
        if not aid:
            raise ValueError("account_id must be non-empty")
        # Reload latest disk state before writing so concurrent switch history is preserved.
        if self.state_path.is_file():
            self._load()
        health_map = self._data.setdefault("account_health", {})
        if not isinstance(health_map, dict):
            health_map = {}
            self._data["account_health"] = health_map
        entry = dict(health_record)
        entry.setdefault("checked_at", float(time.time()))
        health_map[aid] = entry
        self._save()
        return dict(entry)

    def get_account_health(self, account_id: str) -> Optional[dict[str, Any]]:
        health_map = self._data.get("account_health")
        if not isinstance(health_map, dict):
            return None
        rec = health_map.get(str(account_id or "").strip())
        return dict(rec) if isinstance(rec, dict) else None

    def get_all_account_health(self) -> dict[str, dict[str, Any]]:
        health_map = self._data.get("account_health")
        if not isinstance(health_map, dict):
            return {}
        return {
            str(k): dict(v)
            for k, v in health_map.items()
            if isinstance(k, str) and isinstance(v, dict)
        }

    def get_degraded_account_ids(
        self,
        now: float,
        *,
        ttl_sec: float = 0.0,
        target_model: str = "gpt-6.3-astra",
    ) -> set[str]:
        """Return account IDs with an active confirmed suspected-degradation (`mismatch`) verdict.

        Only strictly confirmed `verdict == "mismatch"` entries are returned here.
        Borderline or low-confidence `uncertain` results (as well as `match`, `near`,
        `unchecked`, `error`, etc.) are intentionally excluded so they are never
        deprioritized during account selection or evicted from the API pool.

        When `ttl_sec <= 0` (the default), results remain valid indefinitely until
        the user manually re-tests the account or clears the health cache.
        """
        from .degradation import canonical_model_id

        want_canon = canonical_model_id(target_model)
        no_expiry = float(ttl_sec) <= 0.0
        max_age = max(60.0, float(ttl_sec)) if not no_expiry else 0.0
        degraded: set[str] = set()
        health_map = self._data.get("account_health")
        if not isinstance(health_map, dict):
            return degraded
        for aid, rec in health_map.items():
            if not isinstance(rec, dict):
                continue
            if str(rec.get("verdict") or "") != "mismatch":
                continue
            checked_at = rec.get("checked_at")
            if checked_at is None:
                continue
            if not no_expiry:
                try:
                    age = float(now) - float(checked_at)
                except (TypeError, ValueError):
                    continue
                if age < -300.0 or age > max_age:
                    continue
            rec_model = canonical_model_id(str(rec.get("target_model") or ""))
            if want_canon and rec_model and rec_model != want_canon:
                continue
            degraded.add(str(aid))
        return degraded

    def clear_account_health(self, account_id: Optional[str] = None) -> None:
        """Clear cached degradation fingerprint results for one or all accounts."""
        if self.state_path.is_file():
            self._load()
        health_map = self._data.setdefault("account_health", {})
        if not isinstance(health_map, dict):
            self._data["account_health"] = {}
        elif account_id:
            health_map.pop(str(account_id).strip(), None)
        else:
            health_map.clear()
        self._save()

    def get_summary(self, now: Optional[float] = None) -> dict[str, Any]:
        ts = float(time.time() if now is None else now)
        cutoff = ts - 3600.0
        history = [r for r in self._data.get("switch_history", []) if isinstance(r, dict)]
        switches_last_hour = sum(
            1
            for r in history
            if float(r.get("timestamp", 0.0)) >= cutoff and self._record_switched(r)
        )
        return {
            "processed_count": len(self._data.get("processed_turns", {})),
            "total_switches": len(history),
            "switches_last_hour": switches_last_hour,
            "last_switch_at": self._data.get("last_switch_at"),
            "consecutive_failures": int(self._data.get("consecutive_failures", 0)),
            "circuit_open_until": self._data.get("circuit_open_until"),
            "recent_switches": history[-10:],
        }


class SingleInstanceLock:
    """OS-level non-blocking file lock ensuring only one watcher runs at a time."""

    def __init__(self, lock_path: Union[Path, str]) -> None:
        self.lock_path = Path(lock_path)
        self._fp: Optional[Any] = None

    def acquire(self) -> None:
        if self._fp is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_path, "a+b")
        try:
            fp.seek(0)
            if sys.platform == "win32":
                try:
                    msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise AlreadyRunningError(
                        f"Another instance already holds lock: {self.lock_path}"
                    ) from exc
            else:
                try:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise AlreadyRunningError(
                        f"Another instance already holds lock: {self.lock_path}"
                    ) from exc

            # Write PID after acquiring lock (keep byte 0 locked for Windows msvcrt semantics).
            fp.seek(0)
            fp.truncate()
            fp.write(f"{os.getpid()}\n".encode("ascii"))
            fp.flush()
            self._fp = fp
        except Exception:
            fp.close()
            raise

    def release(self) -> None:
        fp = self._fp
        if fp is None:
            return
        self._fp = None
        try:
            fp.seek(0)
            if sys.platform == "win32":
                try:
                    msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                try:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            try:
                fp.close()
            except OSError:
                pass

    def __enter__(self) -> "SingleInstanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()
