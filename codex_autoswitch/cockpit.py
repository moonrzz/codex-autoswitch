"""Cockpit Tools CLI wrapper and quota-aware candidate selection."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Union
from urllib.parse import urlparse

from .config import AppConfig

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:  # Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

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


def is_real_account_id(account_id: Optional[str]) -> bool:
    """Return True if `account_id` is a real account ID rather than an empty string
    or a Cockpit internal placeholder (e.g. `__api_service__`, `__default__`)."""
    if account_id is None:
        return False
    cleaned = str(account_id).strip()
    if not cleaned or cleaned.startswith("__"):
        return False
    return True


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


@dataclass(frozen=True)
class CockpitModeStatus:
    """Detected operating mode of Cockpit Tools for Codex (`single_account` vs `api_gateway`)."""

    mode: str  # "single_account" | "api_gateway"
    api_takeover_active: bool = False
    api_service_enabled: bool = False
    api_service_port: Optional[int] = None
    api_gateway_mode: Optional[str] = None
    codex_model_provider: Optional[str] = None
    codex_base_url: Optional[str] = None
    codex_auth_mode: Optional[str] = None
    reason: str = ""


def _parse_toml_minimal(text: str) -> dict[str, Any]:
    """Read non-secret top-level strings and `[model_providers.*]` sections cleanly."""
    if tomllib is not None:
        try:
            parsed = tomllib.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

    # Lightweight regex fallback for Python 3.10 or partially non-standard TOML
    out: dict[str, Any] = {"model_providers": {}}
    current_provider: Optional[str] = None
    in_top = True
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            in_top = False
            m_prov = re.match(r'^\[model_providers\.([^\]]+)\]$', line)
            if m_prov:
                current_provider = m_prov.group(1).strip().strip('"').strip("'")
                out["model_providers"].setdefault(current_provider, {})
            else:
                current_provider = None
            continue
        m_kv = re.match(r'^([A-Za-z0-9_.-]+)\s*=\s*"([^"]*)"', line)
        if not m_kv:
            m_kv = re.match(r"^([A-Za-z0-9_.-]+)\s*=\s*'([^']*)'", line)
        if not m_kv:
            continue
        k, v = m_kv.group(1), m_kv.group(2)
        if in_top and k in ("model_provider", "openai_base_url", "experimental_realtime_ws_base_url"):
            out[k] = v
        elif current_provider and k == "base_url":
            out["model_providers"][current_provider]["base_url"] = v
    return out


def _is_local_gateway_url(url: str, *, expected_port: Optional[int], extra_host: str = "") -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
    except Exception:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    local_hosts = {"localhost", "127.0.0.1", "::1"}
    if extra_host:
        local_hosts.add(extra_host.strip().lower())
    if host not in local_hosts:
        return False
    if expected_port is not None and parsed.port is not None:
        return int(parsed.port) == int(expected_port)
    return True


def detect_cockpit_mode(
    codex_home: Union[Path, str],
    cockpit_data_dir: Optional[Union[Path, str]] = None,
) -> CockpitModeStatus:
    """Detect whether Codex is currently using Cockpit's single-account mode or local API gateway mode.

    100% read-only local inspection; NEVER reads or stores API keys or OAuth token values.
    """
    codex_dir = Path(codex_home)
    cockpit_dir = Path(cockpit_data_dir) if cockpit_data_dir else (Path.home() / ".antigravity_cockpit")

    api_service_enabled = False
    api_service_port: Optional[int] = None
    api_gateway_mode: Optional[str] = None
    client_host = ""

    local_access_path = cockpit_dir / "codex_local_access.json"
    if local_access_path.is_file():
        try:
            la = json.loads(local_access_path.read_text(encoding="utf-8"))
            if isinstance(la, dict):
                api_service_enabled = bool(la.get("enabled", False))
                port_val = _as_int_or_none(la.get("port"))
                if port_val and port_val > 0:
                    api_service_port = port_val
                gw = la.get("gatewayMode")
                if isinstance(gw, str) and gw.strip():
                    api_gateway_mode = gw.strip()
                ch = la.get("clientBaseUrlHost")
                if isinstance(ch, str) and ch.strip():
                    client_host = ch.strip()
        except Exception:
            pass

    model_provider: Optional[str] = None
    base_url: Optional[str] = None
    ws_base_url: Optional[str] = None
    config_toml = codex_dir / "config.toml"
    if config_toml.is_file():
        try:
            parsed = _parse_toml_minimal(config_toml.read_text(encoding="utf-8", errors="replace"))
            mp = parsed.get("model_provider")
            if isinstance(mp, str) and mp.strip():
                model_provider = mp.strip()
            ob = parsed.get("openai_base_url")
            if isinstance(ob, str) and ob.strip():
                base_url = ob.strip()
            wsb = parsed.get("experimental_realtime_ws_base_url")
            if isinstance(wsb, str) and wsb.strip():
                ws_base_url = wsb.strip()
            providers = parsed.get("model_providers")
            if model_provider and isinstance(providers, dict):
                prov_cfg = providers.get(model_provider)
                if isinstance(prov_cfg, dict):
                    pb = prov_cfg.get("base_url")
                    if isinstance(pb, str) and pb.strip():
                        base_url = pb.strip()
        except Exception:
            pass

    auth_mode: Optional[str] = None
    has_api_key = False
    has_oauth_tokens = False
    auth_json = codex_dir / "auth.json"
    if auth_json.is_file():
        try:
            auth_data = json.loads(auth_json.read_text(encoding="utf-8"))
            if isinstance(auth_data, dict):
                am = auth_data.get("auth_mode")
                if isinstance(am, str) and am.strip():
                    auth_mode = am.strip().lower()
                has_api_key = bool(auth_data.get("OPENAI_API_KEY"))
                tokens_obj = auth_data.get("tokens")
                has_oauth_tokens = isinstance(tokens_obj, dict) and bool(tokens_obj)
        except Exception:
            pass

    # Determine whether Codex is actively routed through Cockpit's local API gateway proxy
    provider_lower = (model_provider or "").lower()
    provider_is_cockpit = any(tag in provider_lower for tag in ("cockpit", "local_access", "codex_api", "gateway"))
    url_is_local_gw = _is_local_gateway_url(
        base_url or "", expected_port=api_service_port, extra_host=client_host
    ) or _is_local_gateway_url(
        ws_base_url or "", expected_port=api_service_port, extra_host=client_host
    )
    auth_is_apikey = (auth_mode in ("apikey", "api_key")) or (has_api_key and not has_oauth_tokens)

    effective_url = base_url or ws_base_url
    if url_is_local_gw or (provider_is_cockpit and api_service_enabled) or (auth_is_apikey and api_service_enabled):
        port_hint = f":{api_service_port}" if api_service_port else ""
        if url_is_local_gw and effective_url:
            reason = f"Codex 已指向本地网关代理 ({effective_url})"
        elif provider_is_cockpit:
            reason = f"Codex provider 已切换为 {model_provider}（本地网关{port_hint}）"
        else:
            reason = f"Codex 当前为 API Key 模式且 Cockpit 本地网关已启用 ({port_hint or 'localhost'})"
        return CockpitModeStatus(
            mode="api_gateway",
            api_takeover_active=True,
            api_service_enabled=api_service_enabled,
            api_service_port=api_service_port,
            api_gateway_mode=api_gateway_mode,
            codex_model_provider=model_provider,
            codex_base_url=effective_url,
            codex_auth_mode=auth_mode,
            reason=reason,
        )

    if api_service_enabled and api_service_port:
        reason = f"Codex 当前使用单账号直连模式（Cockpit 本地 API 服务后台开启于 :{api_service_port}）"
    else:
        reason = "Codex 当前使用单账号切换模式（官方直连 OpenAI）"
    return CockpitModeStatus(
        mode="single_account",
        api_takeover_active=False,
        api_service_enabled=api_service_enabled,
        api_service_port=api_service_port,
        api_gateway_mode=api_gateway_mode,
        codex_model_provider=model_provider,
        codex_base_url=effective_url,
        codex_auth_mode=auth_mode,
        reason=reason,
    )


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
        if not is_real_account_id(account_id):
            raise CockpitError(f"Refusing to switch to pseudo account ID: {account_id!r}")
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

    def list_api_service_members(self) -> list[str]:
        """Return account IDs currently enrolled in Cockpit's local Codex API Service pool."""
        data = self._run_json(["api-service", "members", "--json"])
        items: Any = data
        if isinstance(data, dict):
            for key in ("members", "accountIds", "accounts", "items"):
                if isinstance(data.get(key), list):
                    items = data[key]
                    break
        if not isinstance(items, list):
            raise CockpitError("Unexpected api-service members payload (expected JSON array)")
        out: list[str] = []
        seen: set[str] = set()
        for item in items:
            acc_id = ""
            if isinstance(item, str):
                acc_id = item.strip()
            elif isinstance(item, dict):
                for key in ("accountId", "account_id", "id"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        acc_id = val.strip()
                        break
            if acc_id and acc_id not in seen:
                seen.add(acc_id)
                out.append(acc_id)
        return out

    def add_api_service_members(self, account_ids: Sequence[str]) -> dict[str, Any]:
        """Add one or more Codex accounts to Cockpit's local API Service pool."""
        ids = [str(aid).strip() for aid in account_ids if str(aid or "").strip()]
        if not ids:
            return {"added": [], "skipped": []}
        data = self._run_json(["api-service", "add", *ids, "--json"])
        return data if isinstance(data, dict) else {"result": data}

    def remove_api_service_members(self, account_ids: Sequence[str]) -> dict[str, Any]:
        """Remove one or more Codex accounts from Cockpit's local API Service pool."""
        ids = [str(aid).strip() for aid in account_ids if str(aid or "").strip()]
        if not ids:
            return {"removed": [], "skipped": []}
        data = self._run_json(["api-service", "remove", *ids, "--json"])
        return data if isinstance(data, dict) else {"result": data}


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


def compute_desired_api_pool_ids(
    accounts: Sequence[CockpitAccount],
    config: AppConfig,
    degraded_account_ids: Optional[set[str]] = None,
    *,
    verified_ok_ids: Optional[set[str]] = None,
) -> list[str]:
    """Compute accounts that should be in Cockpit's local API Service pool:
    all checked (in-pool) accounts that are NOT suspected-degraded.
    """
    pool_mode = str(getattr(config, "pool_mode", "all") or "all").strip().lower()
    allowed = set(config.allowed_account_ids)
    excluded = set(config.excluded_account_ids)
    degraded = set(degraded_account_ids or ())
    require_verified = bool(getattr(config, "api_pool_require_verified", False))
    verified = set(verified_ok_ids or ())

    desired: list[str] = []
    seen: set[str] = set()
    for acc in accounts:
        aid = acc.id
        if not aid or aid in seen:
            continue
        if aid in excluded:
            continue
        if pool_mode == "manual":
            if aid not in allowed:
                continue
        elif allowed and aid not in allowed:
            continue
        if aid in degraded:
            continue
        if require_verified and aid not in verified:
            continue
        seen.add(aid)
        desired.append(aid)
    return desired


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
