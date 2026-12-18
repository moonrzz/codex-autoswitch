"""Cockpit Tools CLI wrapper and quota-aware candidate selection."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Union

from .config import AppConfig

if sys.platform == "win32":
    _CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
else:
    _CREATE_NO_WINDOW = 0

_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+\-]+)@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})")


class CockpitError(RuntimeError):
    """Raised when `cockpit-cli-bundled.exe` fails or returns invalid data."""


def mask_email(email: Optional[str]) -> str:
    """Return a privacy-preserving masked email address (e.g., `al***@example.com`)."""
    if not email:
        return "<unknown>"
    cleaned = str(email).strip()
    if not cleaned:
        return "<unknown>"
    if "@" not in cleaned:
        if len(cleaned) <= 2:
            return "*" * len(cleaned)
        return f"{cleaned[:2]}***"
    local, domain = cleaned.split("@", 1)
    if len(local) <= 1:
        masked_local = "*"
    elif len(local) == 2:
        masked_local = f"{local[0]}***"
    else:
        masked_local = f"{local[:2]}***"
    return f"{masked_local}@{domain}"


def _sanitize_text(text: str) -> str:
    """Mask any email addresses in error strings before raising/logging."""
    if not text:
        return ""
    return _EMAIL_RE.sub(lambda m: mask_email(m.group(0)), text)


@dataclass(frozen=True)
class QuotaWindow:
    remaining_percent: Optional[int]
    reset_at: Optional[int]
    window_minutes: Optional[int]


@dataclass(frozen=True)
class AccountQuota:
    account_id: str
    platform: str
    status: str
    updated_at: Optional[int]
    hourly: Optional[QuotaWindow]
    weekly: Optional[QuotaWindow]
    reset_credits_available: int = 0

    @property
    def hourly_remaining(self) -> Optional[int]:
        return self.hourly.remaining_percent if self.hourly is not None else None

    @property
    def weekly_remaining(self) -> Optional[int]:
        return self.weekly.remaining_percent if self.weekly is not None else None

    @property
    def is_usable(self) -> bool:
        return self.status in ("available", "stale") and self.hourly is not None


@dataclass(frozen=True)
class CockpitAccount:
    id: str
    email: Optional[str] = None
    name: Optional[str] = None
    plan: Optional[str] = None
    tags: list[str] = field(default_factory=list)

    @property
    def masked_email(self) -> str:
        return mask_email(self.email)


@dataclass(frozen=True)
class CodexStatus:
    bound_account_id: Optional[str]
    instance_id: str
    launch_mode: str
    running: bool


@dataclass(frozen=True)
class SwitchResult:
    effect: str
    warnings: list[str] = field(default_factory=list)


def _as_int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _parse_quota_window(raw: Any) -> Optional[QuotaWindow]:
    if not isinstance(raw, dict):
        return None
    return QuotaWindow(
        remaining_percent=_as_int_or_none(raw.get("remainingPercent")),
        reset_at=_as_int_or_none(raw.get("resetAt")),
        window_minutes=_as_int_or_none(raw.get("windowMinutes")),
    )


class CockpitClient:
    """Thin subprocess wrapper around official `cockpit-cli-bundled.exe`."""

    def __init__(
        self,
        cli_path: Union[Path, str],
        timeout_sec: float = 30.0,
        runner: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
        *,
        cli_override: str = "",
        cli_resolver: Optional[Callable[[str], Optional[Path]]] = None,
    ) -> None:
        self.cli_path = Path(cli_path)
        self.timeout_sec = max(1.0, float(timeout_sec))
        self._runner = runner or subprocess.run
        self._cli_override = str(cli_override or "")
        self._cli_resolver = cli_resolver

    def _try_resolve_cli(self) -> Path:
        resolver = self._cli_resolver
        if resolver is None:
            from .discovery import find_cockpit_cli

            resolver = find_cockpit_cli
        try:
            resolved = resolver(self._cli_override)
        except Exception:
            return self.cli_path
        if resolved is not None:
            resolved_path = Path(resolved)
            if resolved_path != self.cli_path:
                self.cli_path = resolved_path
        return self.cli_path

    def _run_json(self, args: list[str], timeout_sec: Optional[float] = None) -> Any:
        if self._runner is subprocess.run and not self.cli_path.is_file():
            self._try_resolve_cli()
        cmd = [str(self.cli_path), *args]
        effective_timeout = self.timeout_sec if timeout_sec is None else max(1.0, float(timeout_sec))
        try:
            proc = self._runner(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=effective_timeout,
                creationflags=_CREATE_NO_WINDOW,
            )
        except FileNotFoundError as exc:
            old_path = self.cli_path
            new_path = self._try_resolve_cli()
            if new_path != old_path:
                try:
                    proc = self._runner(
                        [str(new_path), *args],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        stdin=subprocess.DEVNULL,
                        timeout=effective_timeout,
                        creationflags=_CREATE_NO_WINDOW,
                    )
                except FileNotFoundError as retry_exc:
                    raise CockpitError(f"Cockpit CLI not found: {new_path}") from retry_exc
            else:
                raise CockpitError(f"Cockpit CLI not found: {self.cli_path}") from exc
        except subprocess.TimeoutExpired as exc:
            raise CockpitError(
                f"Cockpit CLI timed out after {effective_timeout:.1f}s: {' '.join(args)}"
            ) from exc
        except OSError as exc:
            raise CockpitError(f"Failed to invoke Cockpit CLI: {exc}") from exc

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            detail = _sanitize_text(stderr or stdout or f"exit code {proc.returncode}")
            raise CockpitError(
                f"Cockpit CLI failed (rc={proc.returncode}) for {' '.join(args)}: {detail[:400]}"
            )
        if not stdout:
            raise CockpitError(f"Cockpit CLI returned empty output for {' '.join(args)}")

        try:
            return json.loads(stdout)
        except json.JSONDecodeError as exc:
            snippet = _sanitize_text(stdout[:200])
            raise CockpitError(
                f"Invalid JSON from Cockpit CLI for {' '.join(args)}: {snippet}"
            ) from exc

    def doctor(self) -> dict[str, Any]:
        data = self._run_json(["doctor", "--json"])
        if not isinstance(data, dict):
            raise CockpitError("Unexpected doctor payload (expected JSON object)")
        return {
            "connected": bool(data.get("connected", False)),
            "protocolVersion": _as_int_or_none(data.get("protocolVersion")) or 0,
            "targets": data.get("targets") if isinstance(data.get("targets"), list) else [],
        }

    def codex_status(self) -> CodexStatus:
        data = self._run_json(["account", "codex-status", "--json"])
        if not isinstance(data, dict):
            raise CockpitError("Unexpected codex-status payload (expected JSON object)")
        bound = data.get("boundAccountId")
        return CodexStatus(
            bound_account_id=str(bound) if bound else None,
            instance_id=str(data.get("instanceId") or "__default__"),
            launch_mode=str(data.get("launchMode") or "app"),
            running=bool(data.get("running", False)),
        )

    def list_accounts(self) -> list[CockpitAccount]:
        data = self._run_json(["account", "list", "codex", "--json"])
        if not isinstance(data, list):
            raise CockpitError("Unexpected account list payload (expected JSON array)")
        accounts: list[CockpitAccount] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            acc_id = str(item.get("id") or "").strip()
            if not acc_id:
                continue
            raw_tags = item.get("tags")
            tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
            accounts.append(
                CockpitAccount(
                    id=acc_id,
                    email=str(item["email"]) if item.get("email") else None,
                    name=str(item["name"]) if item.get("name") else None,
                    plan=str(item["plan"]) if item.get("plan") else None,
                    tags=tags,
                )
            )
        return accounts

    def get_quota(self, account_id: str, refresh: bool = False) -> AccountQuota:
        args = ["account", "quota", "codex", account_id]
        if refresh:
            args.append("--refresh")
        args.append("--json")
        data = self._run_json(args)
        if not isinstance(data, dict):
            raise CockpitError("Unexpected quota payload (expected JSON object)")
        quota_obj = data.get("quota") if isinstance(data.get("quota"), dict) else {}
        quota_data = quota_obj.get("data") if isinstance(quota_obj.get("data"), dict) else {}
        return AccountQuota(
            account_id=str(data.get("accountId") or account_id),
            platform=str(data.get("platform") or "codex"),
            status=str(quota_obj.get("status") or "unavailable"),
            updated_at=_as_int_or_none(quota_obj.get("updatedAt")),
            hourly=_parse_quota_window(quota_data.get("hourly")),
            weekly=_parse_quota_window(quota_data.get("weekly")),
            reset_credits_available=_as_int_or_none(quota_data.get("resetCreditsAvailable")) or 0,
        )

    def switch_account(self, account_id: str, launch: bool = True) -> SwitchResult:
        args = ["account", "switch", "codex", account_id]
        if launch:
            args.append("--launch")
        args.append("--json")
        data = self._run_json(args, timeout_sec=max(self.timeout_sec, 60.0))
        if not isinstance(data, dict):
            raise CockpitError("Unexpected switch payload (expected JSON object)")
        raw_warnings = data.get("warnings")
        warnings = [str(w) for w in raw_warnings] if isinstance(raw_warnings, list) else []
        return SwitchResult(
            effect=str(data.get("effect") or ""),
            warnings=warnings,
        )


def _meets_quota_threshold(
    quota: Optional[AccountQuota],
    config: AppConfig,
    *,
    allow_stale: bool = True,
) -> bool:
    if quota is None:
        return False
    allowed_statuses = ("available", "stale") if allow_stale else ("available",)
    if quota.status not in allowed_statuses:
        return False
    if quota.hourly is None or quota.hourly.remaining_percent is None:
        return False
    if quota.hourly.remaining_percent < config.min_candidate_hourly_percent:
        return False
    if quota.weekly is not None and quota.weekly.remaining_percent is not None:
        if quota.weekly.remaining_percent < config.min_candidate_weekly_percent:
            return False
    return True


def _candidate_rank_key(
    account: CockpitAccount,
    quota: AccountQuota,
    *,
    prefer_reset_credits: bool = True,
    is_degraded: bool = False,
) -> tuple[int, int, int, int, int, int, str]:
    not_degraded = 0 if is_degraded else 1
    hourly_pct = quota.hourly.remaining_percent if quota.hourly and quota.hourly.remaining_percent is not None else -1
    weekly_pct = quota.weekly.remaining_percent if quota.weekly and quota.weekly.remaining_percent is not None else -1
    credits = int(quota.reset_credits_available or 0)
    reset_at = quota.hourly.reset_at if quota.hourly and quota.hourly.reset_at is not None else 0
    if prefer_reset_credits:
        # Healthy/non-degraded accounts ALWAYS outrank suspected-degraded accounts;
        # within the same health tier, eligible accounts with reset credits (>0) outrank 0-credit accounts,
        # then higher 5h quota, more reset credits, and higher 7d quota.
        has_reset_credits = 1 if credits > 0 else 0
        return (not_degraded, has_reset_credits, hourly_pct, credits, weekly_pct, reset_at, account.id)
    # Fallback: non-degraded first, then higher 5h/7d percentages, then reset credits.
    return (not_degraded, 0, hourly_pct, weekly_pct, credits, reset_at, account.id)


def is_quota_eligible(
    quota: Optional[AccountQuota],
    config: AppConfig,
    *,
    allow_stale: bool = True,
) -> bool:
    """Return True if an account's quota satisfies configured 5h/7d thresholds."""
    return _meets_quota_threshold(quota, config, allow_stale=allow_stale)


def select_best_candidate(
    accounts: list[CockpitAccount],
    quotas: dict[str, AccountQuota],
    current_account_id: Optional[str],
    config: AppConfig,
    refresh_fn: Optional[Callable[[str], AccountQuota]] = None,
    degraded_account_ids: Optional[set[str]] = None,
) -> Optional[tuple[CockpitAccount, AccountQuota]]:
    """Select the highest-quota eligible target account, deprioritizing suspected-degraded accounts."""
    pool_mode = str(getattr(config, "pool_mode", "all") or "all").strip().lower()
    allowed = set(config.allowed_account_ids)
    excluded = set(config.excluded_account_ids)
    avoid_degraded = bool(getattr(config, "degradation_avoid_degraded", True))
    degraded_set = set(degraded_account_ids or ()) if avoid_degraded else set()

    pool: list[CockpitAccount] = []
    for acc in accounts:
        if current_account_id and acc.id == current_account_id:
            continue
        if pool_mode == "manual":
            if acc.id not in allowed:
                continue
        else:
            if allowed and acc.id not in allowed:
                continue
        if acc.id in excluded:
            continue
        pool.append(acc)

    if not pool:
        return None

    cached_eligible: list[tuple[CockpitAccount, AccountQuota]] = []
    for acc in pool:
        q = quotas.get(acc.id)
        if _meets_quota_threshold(q, config, allow_stale=True):
            assert q is not None
            cached_eligible.append((acc, q))

    prefer_reset = bool(getattr(config, "prefer_reset_credits", True))
    cached_eligible.sort(
        key=lambda pair: _candidate_rank_key(
            pair[0],
            pair[1],
            prefer_reset_credits=prefer_reset,
            is_degraded=(pair[0].id in degraded_set),
        ),
        reverse=True,
    )

    # Fast path: no on-demand refresh requested.
    if refresh_fn is None or config.refresh_top_candidates <= 0:
        return cached_eligible[0] if cached_eligible else None

    # Build bounded shortlist for on-demand refresh (capped at config.refresh_top_candidates).
    shortlist: list[CockpitAccount] = [acc for acc, _ in cached_eligible[: config.refresh_top_candidates]]

    if not shortlist:
        # Fallback: if cached quotas are stale or past resetAt, refresh up to refresh_top_candidates.
        now_sec = time.time()
        recoverable: list[tuple[int, int, CockpitAccount]] = []
        for acc in pool:
            q = quotas.get(acc.id)
            not_deg = 0 if acc.id in degraded_set else 1
            if q is None or q.status in ("stale", "unavailable"):
                recoverable.append((not_deg, 1, acc))
            elif (
                q.hourly is not None
                and q.hourly.reset_at is not None
                and q.hourly.reset_at <= now_sec
            ):
                recoverable.append((not_deg, 2, acc))
        recoverable.sort(key=lambda item: (item[0], item[1], item[2].id), reverse=True)
        shortlist = [acc for _, _, acc in recoverable[: config.refresh_top_candidates]]

    refreshed_eligible: list[tuple[CockpitAccount, AccountQuota]] = []
    for acc in shortlist:
        try:
            fresh = refresh_fn(acc.id)
        except Exception:
            continue
        if _meets_quota_threshold(fresh, config, allow_stale=False):
            refreshed_eligible.append((acc, fresh))

    if not refreshed_eligible:
        return None

    refreshed_eligible.sort(
        key=lambda pair: _candidate_rank_key(
            pair[0],
            pair[1],
            prefer_reset_credits=prefer_reset,
            is_degraded=(pair[0].id in degraded_set),
        ),
        reverse=True,
    )
    return refreshed_eligible[0]
