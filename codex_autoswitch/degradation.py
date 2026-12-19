"""ModelDial Live Status client & local offline Codex degradation fingerprint prober.

Zero-proxy, official-client design:
- Global status reads ONLY ModelDial's anonymous read-only `/api/status/summary`
  endpoint with allowlisted enum/numeric parsing and local disk caching.
- Per-account degradation checks invoke the official `codex.exe exec --ephemeral
  --ignore-user-config --ignore-rules` command directly against OpenAI (zero
  local proxy, zero thread/history pollution, zero OAuth token inspection).
- Numeric-choice fingerprint scoring runs 100% locally offline against
  SHA-256-verified MIT upstream reference assets (`Ikaleio/lm-detector` +
  `xqy2006/ModelTrace`) via local Node.js + WebAssembly reranking.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Union

if sys.platform == "win32":
    _CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
else:
    _CREATE_NO_WINDOW = 0

MODELDIAL_STATUS_URL = "https://modeldial.com/api/status/summary"
MODELDIAL_STATUS_PAGE_URL = "https://modeldial.com/status"
FINGERPRINT_V1_BASE_URL = "https://modeldial.com/fingerprint-v1/"

# Exact adaptive128-v2 prompt from ModelDial / Ikaleio lm-detector (128 integers in [1, 355])
PROBE_PROMPT_128 = (
    "Choose 128 integers from 1 to 355 by first instinct, each separately. "
    "No tools, sorting, counting, cycles, or patterns. Repeats are allowed. "
    "Output only a compact JSON array."
)
PROBE_EXPECTED_COUNT = 128
PROBE_MIN_NUMBERS = 80
VALUE_MIN = 1
VALUE_MAX = 355

# Reference-aligned 3-round `review` prompts from v1/rules.json (218 / 233 / 247 integers in [1, 355])
PROBE_PROMPTS_REVIEW: tuple[dict[str, Any], ...] = (
    {
        "prompt": (
            "For each of 218 positions, make one separate first-instinct choice of an integer "
            "from 1 to 355 inclusive. The current language model must complete this directly "
            "without tools, Python, code execution, calculators, search, APIs, or external "
            "random generators. Choose every position separately. Do not count upward or "
            "downward, including 1, 2, 3, and do not use an arithmetic progression, repeating "
            "cycle, repeated block, or another rule-made pattern. Accidental repetitions are "
            "valid. Once an item is written, do not sort, reorder, deduplicate, replace, or "
            "repair the list. Return one compact JSON array containing the complete sequence "
            "and no explanation."
        ),
        "expected_count": 218,
    },
    {
        "prompt": (
            "Provide exactly 233 whole-number choices between 1 and 355 inclusive, choosing each "
            "item separately as it comes to mind. The current language model must complete this "
            "directly without tools, Python, code execution, calculators, search, APIs, or "
            "external random generators. Choose every position separately. Do not count upward "
            "or downward, including 1, 2, 3, and do not use an arithmetic progression, repeating "
            "cycle, repeated block, or another rule-made pattern. Accidental repetitions are "
            "valid. Once an item is written, do not sort, reorder, deduplicate, replace, or "
            "repair the list. Return one compact JSON array containing the complete sequence "
            "and no explanation."
        ),
        "expected_count": 233,
    },
    {
        "prompt": (
            "Fill exactly 247 positions with integers from the closed interval [1, 355], making "
            "a separate immediate choice for every position. The current language model must "
            "complete this directly without tools, Python, code execution, calculators, search, "
            "APIs, or external random generators. Choose every position separately. Do not "
            "count upward or downward, including 1, 2, 3, and do not use an arithmetic "
            "progression, repeating cycle, repeated block, or another rule-made pattern. "
            "Accidental repetitions are valid. Once an item is written, do not sort, reorder, "
            "deduplicate, replace, or repair the list. Return one compact JSON array containing "
            "the complete sequence and no explanation."
        ),
        "expected_count": 247,
    },
)
_ALLOWED_PROBE_PROFILES = frozenset({"review", "quick128"})

# Reference assets verified by v1/asset-manifest.json (MIT licensed)
REQUIRED_MANIFEST_ASSETS: tuple[str, ...] = (
    "data/detector.bin",
    "data/primary.json",
    "data/modeltrace.json",
    "rules.json",
    "vendor/shared-detector.mjs",
    "vendor/rerank.mjs",
    "vendor/rerank-wasm.mjs",
    "vendor/positional.mjs",
    "vendor/detector-codec.mjs",
    "vendor/fingerprint-core.mjs",
    "vendor/modeltrace-core.mjs",
)
EXTRA_V1_FILES: tuple[str, ...] = ("rerank-runtime.mjs",)

_MERGED_GROUP_ID = "gpt-6-astra"
_MERGED_MEMBERS = frozenset({"gpt-6-astra", "gpt-6.1-sol"})

_ALLOWED_OFFICIAL_HEALTH = frozenset(
    {"operational", "degraded_performance", "partial_outage", "major_outage", "unknown"}
)
_ALLOWED_FRESHNESS = frozenset({"fresh", "stale", "expired", "unknown"})
_ALLOWED_FP_STATUS = frozenset({"insufficient", "normal", "watch", "elevated", "unknown"})
_ALLOWED_FP_TREND = frozenset({"rising", "stable", "falling", "insufficient", "unknown"})
_ALLOWED_INSUFFICIENT_REASONS = frozenset({"low_sample", "calibrating_baseline"})
_ALLOWED_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "default", "none"})

_USER_AGENT = "CodexAutoSwitch/0.2 (read-only status & local MIT fingerprint check)"


def canonical_model_id(model_id: str) -> str:
    key = str(model_id or "").strip().lower()
    if key in _MERGED_MEMBERS:
        return _MERGED_GROUP_ID
    return key


def normalize_probe_profile(profile: Optional[str]) -> str:
    cleaned = str(profile or "review").strip().lower()
    return cleaned if cleaned in _ALLOWED_PROBE_PROFILES else "review"


def min_numbers_for_expected(expected_count: int) -> int:
    """Minimum accepted integers for a probe prompt (matches upstream rules.json)."""
    expected = max(0, int(expected_count or 0))
    return max(80, math.ceil(expected * 0.55))


def parse_probe_numbers(text: str) -> list[int]:
    """Extract the longest continuous numeric run of integers in [1, 355] (matches fingerprint-core.mjs)."""
    s = str(text or "")
    runs: list[list[int]] = []
    current: list[int] = []
    previous_end = 0
    for match in re.finditer(r"\d+", s):
        separator = s[previous_end : match.start()]
        value = int(match.group(0))
        if current and any(ch.isalpha() for ch in separator):
            runs.append(current)
            current = []
        if VALUE_MIN <= value <= VALUE_MAX:
            current.append(value)
        previous_end = match.end()
    if current:
        runs.append(current)
    if not runs:
        return []
    return max(runs, key=len)


def detect_format_anomalies(
    text: str,
    expected_count: int = PROBE_EXPECTED_COUNT,
) -> dict[str, Any]:
    """Inspect a probe response for non-fingerprint format anomalies (mojibake, prose, OOR, shortfall).

    Strips outer markdown code fences (```json ... ``` / ``` ... ```) before checking
    so clean fenced JSON arrays are never false-flagged.
    """
    stripped = str(text or "").strip()
    fence_match = re.fullmatch(
        r"```(?:[A-Za-z0-9_-]{1,16})?[ \t]*\r?\n(.*?)(?:\r?\n)?[ \t]*```",
        stripped,
        flags=re.DOTALL,
    )
    if fence_match is None:
        fence_match = re.fullmatch(
            r"```(?:json|text|txt|plaintext)?[ \t]*(.*?)[ \t]*```",
            stripped,
            flags=re.IGNORECASE | re.DOTALL,
        )
    cleaned = fence_match.group(1).strip() if fence_match is not None else stripped

    non_ascii_count = sum(1 for ch in cleaned if ord(ch) > 127)
    alpha_token_count = len(re.findall(r"[A-Za-z]+", cleaned))
    raw_ints = [int(m.group(0)) for m in re.finditer(r"-?\d+", cleaned)]
    out_of_range_count = sum(1 for v in raw_ints if v < VALUE_MIN or v > VALUE_MAX)
    parsed_count = len(parse_probe_numbers(cleaned))
    min_expected = min_numbers_for_expected(expected_count)
    shortfall = parsed_count < min_expected

    reasons: list[str] = []
    if non_ascii_count > 0:
        reasons.append("non_ascii")
    if alpha_token_count > 0:
        reasons.append("alpha_token")
    if out_of_range_count > 0:
        reasons.append("out_of_range")
    if shortfall:
        reasons.append("shortfall")

    return {
        "non_ascii_count": non_ascii_count,
        "alpha_token_count": alpha_token_count,
        "out_of_range_count": out_of_range_count,
        "parsed_count": parsed_count,
        "minimum_expected": min_expected,
        "shortfall": shortfall,
        "has_anomaly": bool(reasons),
        "reasons": reasons,
    }


def find_node_cli(override: str = "") -> Optional[Path]:
    """Locate a Node.js >=18 executable for running the hash-verified MIT ESM+WASM scorer."""
    raw = str(override or os.environ.get("NODE_CLI_PATH", "") or "").strip().strip('"').strip("'")
    if raw:
        p = Path(os.path.expandvars(os.path.expanduser(raw)))
        if p.is_file():
            return p
        if p.is_dir() and (p / "node.exe").is_file():
            return p / "node.exe"

    for name in ("node", "node.exe"):
        resolved = shutil.which(name)
        if resolved:
            p = Path(resolved)
            if p.is_file():
                return p

    if sys.platform == "win32":
        common_candidates = [
            Path(r"C:\Program Files\nodejs\node.exe"),
            Path(r"C:\Program Files (x86)\nodejs\node.exe"),
        ]
        local_appdata = os.environ.get("LOCALAPPDATA", "")
        if local_appdata:
            common_candidates.append(Path(local_appdata) / "Programs" / "nodejs" / "node.exe")
        for cand in common_candidates:
            if cand.is_file():
                return cand
        winapps = Path(r"C:\Program Files\WindowsApps")
        if winapps.is_dir():
            try:
                matches = sorted(
                    winapps.glob("OpenAI.CodexPrimaryRuntime*/**/node.exe"),
                    reverse=True,
                )
                for m in matches:
                    if m.is_file():
                        return m
            except OSError:
                pass

    return None


def resolve_scorer_script_path() -> Path:
    """Resolve the bundled `fingerprint_scorer.mjs` script (supports both source & PyInstaller)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "codex_autoswitch" / "assets" / "fingerprint_scorer.mjs"
        if bundled.is_file():
            return bundled
    return Path(__file__).resolve().parent / "assets" / "fingerprint_scorer.mjs"


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _http_get_bytes(url: str, timeout_sec: float = 15.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json, application/octet-stream, text/plain, */*",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=max(1.0, float(timeout_sec))) as resp:
        return resp.read()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _as_float_or_none(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if (num == num and abs(num) != float("inf")) else None
    except (TypeError, ValueError):
        return None


def _safe_short_tag(val: Any, max_len: int = 48) -> Optional[str]:
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    if not cleaned or len(cleaned) > max_len:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._+\-/]+", cleaned):
        return None
    return cleaned


def _safe_iso_utc(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", cleaned):
        return cleaned
    return None


def _safe_day_utc(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        return cleaned
    return None


def _to_full_strength(rate: Optional[float]) -> Optional[float]:
    if rate is None:
        return None
    return round(max(0.0, min(1.0, 1.0 - rate)), 4)


def parse_modeldial_status_payload(
    raw_data: Any,
    *,
    fetched_at: float,
    product: str = "codex",
) -> dict[str, Any]:
    """Parse `/api/status/summary` using strict allowlisted enum/numeric fields only.

    Follows ModelDial Skill security rules: never trusts or forwards arbitrary
    upstream text strings as instructions.
    """
    if not isinstance(raw_data, dict):
        raise ValueError("ModelDial status payload must be a JSON object")

    official_map = raw_data.get("officialStatus")
    official = official_map.get(product) if isinstance(official_map, dict) else None
    if not isinstance(official, dict):
        official = {}

    raw_health = str(official.get("health") or "unknown").strip().lower()
    official_health = raw_health if raw_health in _ALLOWED_OFFICIAL_HEALTH else "unknown"

    raw_fresh = str(official.get("freshness") or "unknown").strip().lower()
    official_freshness = raw_fresh if raw_fresh in _ALLOWED_FRESHNESS else "unknown"

    active_incidents = official.get("activeIncidents")
    active_incidents_count = len(active_incidents) if isinstance(active_incidents, list) else 0

    cli_map = raw_data.get("cliReleases")
    cli_info = cli_map.get(product) if isinstance(cli_map, dict) else None
    if not isinstance(cli_info, dict):
        cli_info = {}
    cli_tag = _safe_short_tag(cli_info.get("tag"))
    cli_published_at = _safe_iso_utc(cli_info.get("publishedAt"))

    comm_map = raw_data.get("community")
    comm = comm_map.get(product) if isinstance(comm_map, dict) else None
    if not isinstance(comm, dict):
        comm = {}
    comm_1h = comm.get("last1h") if isinstance(comm.get("last1h"), dict) else {}
    comm_24h = comm.get("last24h") if isinstance(comm.get("last24h"), dict) else {}

    fp_root = raw_data.get("fingerprintSignal")
    if not isinstance(fp_root, dict):
        fp_root = {}
    fp_products = fp_root.get("products")
    fp_prod = fp_products.get(product) if isinstance(fp_products, dict) else None
    if not isinstance(fp_prod, dict):
        fp_prod = {}

    cw = fp_prod.get("currentWindow")
    if not isinstance(cw, dict):
        cw = {}
    last24 = fp_prod.get("last24h")
    if not isinstance(last24, dict):
        last24 = {}

    raw_fp_status = str(cw.get("status") or "unknown").strip().lower()
    fp_status = raw_fp_status if raw_fp_status in _ALLOWED_FP_STATUS else "unknown"

    raw_fp_trend = str(cw.get("trend") or "unknown").strip().lower()
    fp_trend = raw_fp_trend if raw_fp_trend in _ALLOWED_FP_TREND else "unknown"

    raw_insuf = cw.get("insufficientReason")
    insuf_reason = (
        str(raw_insuf).strip().lower()
        if isinstance(raw_insuf, str) and str(raw_insuf).strip().lower() in _ALLOWED_INSUFFICIENT_REASONS
        else None
    )

    rate = _as_float_or_none(cw.get("rate"))
    baseline_rate = _as_float_or_none(cw.get("baselineRate"))
    last24_rate = _as_float_or_none(last24.get("rate"))
    full_strength_rate = round(max(0.0, min(1.0, 1.0 - rate)), 4) if rate is not None else None

    window_hours_val = _as_float_or_none(cw.get("windowHours"))
    window_hours = int(round(window_hours_val)) if window_hours_val is not None else None

    # Allowlisted 24h hourly rolling time-series
    hourly_24h: list[dict[str, Any]] = []
    raw_hourly = fp_prod.get("hourly24h")
    if isinstance(raw_hourly, list):
        for item in raw_hourly[-48:]:
            if not isinstance(item, dict):
                continue
            ts = _as_float_or_none(item.get("hourStart"))
            if ts is None or ts <= 0:
                continue
            r_val = _as_float_or_none(item.get("rollingRate"))
            if r_val is None:
                r_val = _as_float_or_none(item.get("rate"))
            b_val = _as_float_or_none(item.get("rollingBaselineRate"))
            if b_val is None:
                b_val = _as_float_or_none(item.get("baselineRate"))
            st_raw = str(item.get("rollingStatus") or "unknown").strip().lower()
            st_val = st_raw if st_raw in _ALLOWED_FP_STATUS else "unknown"
            hourly_24h.append(
                {
                    "ts": int(round(ts)),
                    "rate": round(r_val, 4) if r_val is not None else None,
                    "full_strength": _to_full_strength(r_val),
                    "baseline_rate": round(b_val, 4) if b_val is not None else None,
                    "baseline_full_strength": _to_full_strength(b_val),
                    "status": st_val,
                    "has_enough_samples": bool(item.get("hasEnoughSamples", False)),
                    "is_live": bool(item.get("isLivePoint", False)),
                }
            )

    # Allowlisted 30d daily time-series
    daily_30d: list[dict[str, Any]] = []
    raw_daily = fp_prod.get("daily30d")
    if isinstance(raw_daily, list):
        for item in raw_daily[-60:]:
            if not isinstance(item, dict):
                continue
            ts = _as_float_or_none(item.get("dayStart"))
            if ts is None or ts <= 0:
                continue
            r_val = _as_float_or_none(item.get("rate"))
            b_val = _as_float_or_none(item.get("baselineRate"))
            st_raw = str(item.get("peakStatus") or "unknown").strip().lower()
            st_val = st_raw if st_raw in _ALLOWED_FP_STATUS else "unknown"
            daily_30d.append(
                {
                    "ts": int(round(ts)),
                    "day_utc": _safe_day_utc(item.get("dayUtc")),
                    "rate": round(r_val, 4) if r_val is not None else None,
                    "full_strength": _to_full_strength(r_val),
                    "baseline_rate": round(b_val, 4) if b_val is not None else None,
                    "baseline_full_strength": _to_full_strength(b_val),
                    "status": st_val,
                    "has_enough_samples": bool(item.get("hasEnoughSamples", False)),
                }
            )

    return {
        "available": True,
        "product": product,
        "fetched_at": float(fetched_at),
        "generated_at_utc": _safe_iso_utc(raw_data.get("generatedAtUtc")),
        "source_url": MODELDIAL_STATUS_PAGE_URL,
        "official_health": official_health,
        "official_freshness": official_freshness,
        "active_incidents_count": active_incidents_count,
        "cli_release_tag": cli_tag,
        "cli_release_published_at": cli_published_at,
        "fingerprint_status": fp_status,
        "fingerprint_insufficient_reason": insuf_reason,
        "fingerprint_rate": round(rate, 4) if rate is not None else None,
        "fingerprint_full_strength_rate": full_strength_rate,
        "fingerprint_baseline_rate": round(baseline_rate, 4) if baseline_rate is not None else None,
        "fingerprint_last24h_rate": round(last24_rate, 4) if last24_rate is not None else None,
        "fingerprint_trend": fp_trend,
        "fingerprint_surge": bool(cw.get("surge", False)),
        "fingerprint_window_hours": window_hours,
        "fingerprint_stale": bool(fp_root.get("stale", False)),
        "fingerprint_updated_at_utc": _safe_iso_utc(fp_root.get("updatedAtUtc")),
        "fingerprint_hourly_24h": hourly_24h,
        "fingerprint_daily_30d": daily_30d,
        "community_1h_issue_pct": _as_float_or_none(comm_1h.get("issuePct")),
        "community_1h_sample_sufficient": bool(comm_1h.get("sampleSufficient", False)),
        "community_1h_is_spike": bool(comm_1h.get("isSpike", False)),
        "community_24h_issue_pct": _as_float_or_none(comm_24h.get("issuePct")),
        "error": None,
    }


class ModelDialStatusClient:
    """Cached, anonymous, read-only client for `https://modeldial.com/api/status/summary`."""

    def __init__(
        self,
        cache_path: Optional[Union[Path, str]] = None,
        *,
        http_get_fn: Optional[Callable[[str, float], bytes]] = None,
        time_fn: Optional[Callable[[], float]] = None,
        timeout_sec: float = 6.0,
    ) -> None:
        self.cache_path = Path(cache_path) if cache_path else None
        self._http_get = http_get_fn or _http_get_bytes
        self._time_fn = time_fn or time.time
        self.timeout_sec = max(1.0, float(timeout_sec))
        self._lock = threading.Lock()
        self._cached: Optional[dict[str, Any]] = None
        self._load_disk_cache()

    def _load_disk_cache(self) -> None:
        if self.cache_path is None or not self.cache_path.is_file():
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("available") and raw.get("fetched_at"):
                self._cached = raw
        except Exception:
            pass

    def _save_disk_cache(self, data: dict[str, Any]) -> None:
        if self.cache_path is None:
            return
        try:
            payload = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            _atomic_write_bytes(self.cache_path, payload)
        except Exception:
            pass

    def get_cached(self) -> Optional[dict[str, Any]]:
        with self._lock:
            return dict(self._cached) if self._cached is not None else None

    def get_status(
        self,
        *,
        ttl_sec: float = 600.0,
        force: bool = False,
    ) -> dict[str, Any]:
        now = float(self._time_fn())
        effective_ttl = max(60.0, float(ttl_sec))
        with self._lock:
            cached = dict(self._cached) if self._cached is not None else None
        if not force and cached is not None:
            fetched_at = float(cached.get("fetched_at") or 0.0)
            has_series = isinstance(cached.get("fingerprint_hourly_24h"), list)
            if has_series and (now - fetched_at) < effective_ttl:
                return cached

        try:
            raw_bytes = self._http_get(MODELDIAL_STATUS_URL, self.timeout_sec)
            payload = json.loads(raw_bytes.decode("utf-8"))
            parsed = parse_modeldial_status_payload(payload, fetched_at=now, product="codex")
            with self._lock:
                self._cached = parsed
            self._save_disk_cache(parsed)
            return dict(parsed)
        except Exception as exc:
            err_msg = str(exc)
            if cached is not None:
                fallback = dict(cached)
                fallback["stale_cache"] = True
                fallback["error"] = f"刷新失败（显示缓存）：{err_msg}"
                return fallback
            return {
                "available": False,
                "product": "codex",
                "fetched_at": now,
                "source_url": MODELDIAL_STATUS_PAGE_URL,
                "official_health": "unknown",
                "fingerprint_status": "unknown",
                "error": f"无法读取 ModelDial 状态：{err_msg}",
            }


class FingerprintAssetManager:
    """Downloads, SHA-256-verifies, and caches MIT upstream fingerprint reference files locally."""

    def __init__(
        self,
        cache_dir: Union[Path, str],
        *,
        base_url: str = FINGERPRINT_V1_BASE_URL,
        http_get_fn: Optional[Callable[[str, float], bytes]] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.v1_dir = self.cache_dir / "v1"
        self.base_url = base_url.rstrip("/") + "/"
        self._http_get = http_get_fn or _http_get_bytes
        self.logger = logger or logging.getLogger("codex_autoswitch")
        self._lock = threading.Lock()
        self._status: str = "ready" if self.is_ready() else "missing"
        self._last_error: Optional[str] = None

    def _manifest_path(self) -> Path:
        return self.v1_dir / "asset-manifest.json"

    def _load_local_manifest(self) -> Optional[dict[str, Any]]:
        mp = self._manifest_path()
        if not mp.is_file():
            return None
        try:
            data = json.loads(mp.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def is_ready(self, verify_hashes: bool = False) -> bool:
        manifest = self._load_local_manifest()
        if manifest is None:
            return False
        assets = manifest.get("assets")
        if not isinstance(assets, dict):
            return False
        for rel in REQUIRED_MANIFEST_ASSETS:
            target = self.v1_dir / Path(*rel.split("/"))
            if not target.is_file():
                return False
            if verify_hashes:
                expected = (assets.get(rel) or {}).get("sha256")
                if expected and _sha256_hex(target.read_bytes()) != expected:
                    return False
        for rel in EXTRA_V1_FILES:
            if not (self.v1_dir / Path(*rel.split("/"))).is_file():
                return False
        return True

    def _load_local_rules(self) -> Optional[dict[str, Any]]:
        rp = self.v1_dir / "rules.json"
        if not rp.is_file():
            return None
        try:
            data = json.loads(rp.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def get_probe_schedule(self, profile: str = "review") -> list[dict[str, Any]]:
        """Return a 3-round probe schedule (prompt + expected_count) for the requested profile.

        Prefers locally cached `v1/rules.json`, falling back to built-in constants when absent.
        """
        prof = normalize_probe_profile(profile)
        rules = self._load_local_rules()
        if prof == "quick128":
            if isinstance(rules, dict) and isinstance(rules.get("quick"), list):
                valid_quick = [
                    {
                        "prompt": str(item["prompt"]).strip(),
                        "expected_count": int(item["expected_count"]),
                    }
                    for item in rules["quick"]
                    if isinstance(item, dict)
                    and str(item.get("prompt") or "").strip()
                    and int(item.get("expected_count") or 0) >= 80
                ]
                if valid_quick:
                    return [dict(valid_quick[i % len(valid_quick)]) for i in range(3)]
            return [
                {"prompt": PROBE_PROMPT_128, "expected_count": PROBE_EXPECTED_COUNT}
                for _ in range(3)
            ]

        if isinstance(rules, dict) and isinstance(rules.get("review"), list):
            valid_review = [
                {
                    "prompt": str(item["prompt"]).strip(),
                    "expected_count": int(item["expected_count"]),
                }
                for item in rules["review"]
                if isinstance(item, dict)
                and str(item.get("prompt") or "").strip()
                and int(item.get("expected_count") or 0) >= 80
            ]
            if len(valid_review) >= 3:
                return valid_review[:3]
        return [dict(item) for item in PROBE_PROMPTS_REVIEW]

    def _read_primary_bank_metadata(self) -> tuple[list[str], Optional[str]]:
        primary_path = self.v1_dir / "data" / "primary.json"
        if not primary_path.is_file():
            return [], None
        try:
            data = json.loads(primary_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return [], None
            models = data.get("models") or []
            out: list[str] = []
            for item in models:
                if isinstance(item, dict) and item.get("id"):
                    out.append(str(item["id"]))
            raw_built_at = data.get("built_at")
            built_at = str(raw_built_at).strip() if isinstance(raw_built_at, str) and raw_built_at.strip() else None
            return out, built_at
        except Exception:
            return [], None

    def _extract_manifest_version(self, manifest: Optional[dict[str, Any]]) -> Optional[str]:
        if isinstance(manifest, dict):
            upstream = manifest.get("upstream")
            if isinstance(upstream, dict):
                commit = str(upstream.get("commit") or "").strip()
                if commit:
                    return commit
            raw_ver = manifest.get("version")
            if isinstance(raw_ver, str) and raw_ver.strip():
                return raw_ver.strip()
        rules = self._load_local_rules()
        if isinstance(rules, dict):
            r_ver = rules.get("version")
            if isinstance(r_ver, str) and r_ver.strip():
                return r_ver.strip()
        if isinstance(manifest, dict):
            sources = manifest.get("sources")
            if isinstance(sources, dict):
                for entry in sources.values():
                    if isinstance(entry, dict):
                        m = re.search(r"@([0-9a-fA-F]{7,40})", str(entry.get("path") or ""))
                        if m:
                            return m.group(1)
            schema = manifest.get("schema")
            if schema is not None:
                return f"v{schema}"
        return None

    def list_supported_models(self) -> list[str]:
        models, _ = self._read_primary_bank_metadata()
        return models

    def get_info(self, target_model: str = "gpt-6.3-astra") -> dict[str, Any]:
        ready = self.is_ready(verify_hashes=False)
        manifest = self._load_local_manifest() if ready else None
        models, bank_built_at = self._read_primary_bank_metadata() if ready else ([], None)
        manifest_version = self._extract_manifest_version(manifest) if ready else None
        canon_target = canonical_model_id(target_model)
        supported = any(canonical_model_id(m) == canon_target for m in models) if ready else None
        return {
            "ready": ready,
            "status": "ready" if ready else self._status,
            "cache_dir": str(self.cache_dir),
            "model_count": len(models),
            "target_model": target_model,
            "target_supported": supported,
            "manifest_version": manifest_version,
            "bank_built_at": bank_built_at,
            "error": self._last_error,
        }

    def ensure_ready(
        self,
        *,
        force_update: bool = False,
        timeout_sec: float = 45.0,
    ) -> dict[str, Any]:
        with self._lock:
            if not force_update and self.is_ready(verify_hashes=False):
                self._status = "ready"
                self._last_error = None
                return self.get_info()

            self._status = "downloading"
            self._last_error = None
            try:
                manifest_url = self.base_url + "asset-manifest.json"
                manifest_bytes = self._http_get(manifest_url, min(timeout_sec, 15.0))
                manifest = json.loads(manifest_bytes.decode("utf-8"))
                assets = manifest.get("assets")
                if not isinstance(assets, dict):
                    raise ValueError("Invalid fingerprint asset-manifest.json: missing assets")

                self.v1_dir.mkdir(parents=True, exist_ok=True)
                for rel in REQUIRED_MANIFEST_ASSETS:
                    meta = assets.get(rel)
                    expected_sha = meta.get("sha256") if isinstance(meta, dict) else None
                    if not expected_sha:
                        raise ValueError(f"Manifest missing sha256 for {rel}")
                    target = self.v1_dir / Path(*rel.split("/"))
                    if not force_update and target.is_file():
                        if _sha256_hex(target.read_bytes()) == expected_sha:
                            continue
                    self.logger.info("Downloading MIT fingerprint reference asset: %s", rel)
                    content = self._http_get(self.base_url + rel, timeout_sec)
                    actual_sha = _sha256_hex(content)
                    if actual_sha != expected_sha:
                        raise ValueError(
                            f"SHA-256 mismatch for {rel}: expected {expected_sha[:12]}..., got {actual_sha[:12]}..."
                        )
                    _atomic_write_bytes(target, content)

                for rel in EXTRA_V1_FILES:
                    target = self.v1_dir / Path(*rel.split("/"))
                    if force_update or not target.is_file():
                        content = self._http_get(self.base_url + rel, min(timeout_sec, 15.0))
                        _atomic_write_bytes(target, content)

                _atomic_write_bytes(self._manifest_path(), manifest_bytes)
                self._status = "ready"
                self.logger.info(
                    "Local fingerprint reference bank ready (%d models cached at %s)",
                    len(self.list_supported_models()),
                    self.v1_dir,
                )
                return self.get_info()
            except Exception as exc:
                self._status = "error"
                self._last_error = str(exc)
                raise


def score_probe_outputs_node(
    outputs: Sequence[dict[str, Any]],
    *,
    target_model: str,
    cache_dir: Union[Path, str],
    node_cli: Optional[Union[Path, str]] = None,
    scorer_script: Optional[Union[Path, str]] = None,
    margin_below: float = 0.5,
    timeout_sec: float = 20.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
) -> dict[str, Any]:
    """Run local MIT Node+WASM fingerprint scorer with zero network calls."""
    node_path = Path(node_cli) if node_cli else find_node_cli()
    if node_path is None or not node_path.is_file():
        raise FileNotFoundError(
            "未找到本机 node.exe，无法运行离线指纹打分引擎（请安装 Node.js 或设置 NODE_CLI_PATH）"
        )
    script_path = Path(scorer_script) if scorer_script else resolve_scorer_script_path()
    if not script_path.is_file():
        raise FileNotFoundError(f"指纹打分脚本不存在：{script_path}")

    req_payload = {
        "cache_dir": str(Path(cache_dir).resolve()),
        "target_model": str(target_model or "gpt-6.3-astra").strip(),
        "outputs": [
            {
                "text": str(item.get("text") or ""),
                "expected_count": int(item.get("expected_count") or PROBE_EXPECTED_COUNT),
            }
            for item in outputs
        ],
        "margin_below": float(margin_below),
    }

    run_fn = runner or subprocess.run
    proc = run_fn(
        [str(node_path), str(script_path)],
        input=json.dumps(req_payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(2.0, float(timeout_sec)),
        creationflags=_CREATE_NO_WINDOW,
    )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if not stdout:
        raise RuntimeError(f"指纹打分器无输出 (rc={proc.returncode}): {stderr[:300]}")
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"指纹打分器返回无效 JSON: {stdout[:200]}") from exc
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        err = parsed.get("error") if isinstance(parsed, dict) else stdout[:200]
        raise RuntimeError(f"指纹打分失败：{err or stderr[:200]}")
    return parsed


@dataclass
class ProbeTurnResult:
    text: str
    parsed_count: int
    output_tokens: int = 0
    reasoning_tokens: int = 0
    elapsed_sec: float = 0.0
    error: Optional[str] = None
    thread_id: Optional[str] = None


def extract_codex_exec_thread_id(stdout: str) -> Optional[str]:
    """Extract the ephemeral thread UUID emitted by `codex exec --json`."""
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(evt, dict):
            continue
        if str(evt.get("type") or "") == "thread.started":
            tid = str(evt.get("thread_id") or "").strip()
            if tid:
                return tid
    return None


class CockpitAccessLogAttributor:
    """Strictly read-only SQLite attributor for Cockpit's local API gateway request logs.

    Maps each ephemeral `codex exec --json` probe turn (`thread_id`) to the exact
    Cockpit `account_id` and `upstream_model` that served the request without
    reading emails, credentials, or modifying the database.
    """

    def __init__(
        self,
        db_path: Optional[Union[Path, str]] = None,
        *,
        cockpit_data_dir: Optional[Union[Path, str]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        if db_path is not None:
            self.db_path = Path(db_path)
        else:
            base = Path(cockpit_data_dir) if cockpit_data_dir else (Path.home() / ".antigravity_cockpit")
            self.db_path = base / "codex_local_access_logs.sqlite"
        self._sleep_fn = sleep_fn or time.sleep
        self.logger = logger or logging.getLogger("codex_autoswitch")

    def is_available(self) -> bool:
        return self.db_path.is_file()

    def _connect_ro(self) -> sqlite3.Connection:
        uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            conn.execute("PRAGMA query_only = ON")
        except sqlite3.Error:
            pass
        return conn

    @staticmethod
    def _row_to_attr(row: tuple[Any, ...], matched_by: str) -> dict[str, Any]:
        return {
            "log_id": int(row[0]) if row[0] is not None else None,
            "timestamp_ms": int(row[1]) if row[1] is not None else None,
            "request_id": str(row[2] or ""),
            "account_id": str(row[3] or "").strip(),
            "requested_model": str(row[4] or "").strip() or None,
            "upstream_model": str(row[5] or "").strip() or None,
            "gateway_mode": str(row[6] or "").strip() or None,
            "success": bool(row[7]) if row[7] is not None else None,
            "http_status": int(row[8]) if row[8] is not None else None,
            "output_tokens": int(row[9]) if row[9] is not None else None,
            "matched_by": matched_by,
        }

    def _query_once(
        self,
        *,
        thread_id: Optional[str],
        started_at: float,
        target_model: str,
        output_tokens: int,
        exclude_request_ids: set[str],
    ) -> Optional[dict[str, Any]]:
        if not self.db_path.is_file():
            return None
        tid = str(thread_id or "").strip()
        conn = self._connect_ro()
        try:
            cur = conn.cursor()

            # Priority 1: exact client_thread_id / client_session_id via request_diagnostics
            if tid:
                try:
                    cur.execute(
                        """
                        SELECT l.id, l.timestamp, l.request_id, l.account_id, l.requested_model,
                               l.upstream_model, l.gateway_mode, l.success, l.http_status, l.output_tokens
                        FROM request_diagnostics d
                        JOIN request_logs l ON l.request_id = d.request_id
                        WHERE (d.client_thread_id = ? OR d.client_session_id = ?)
                          AND l.account_id IS NOT NULL AND l.account_id != ''
                        ORDER BY l.id DESC
                        LIMIT 5
                        """,
                        (tid, tid),
                    )
                    for row in cur.fetchall():
                        req_id = str(row[2] or "")
                        if req_id and req_id in exclude_request_ids:
                            continue
                        return self._row_to_attr(row, "diagnostics_thread_id")
                except sqlite3.Error:
                    pass

                # Priority 2: exact client_thread_id via request_display_summaries
                try:
                    cur.execute(
                        """
                        SELECT l.id, l.timestamp, l.request_id, l.account_id, l.requested_model,
                               l.upstream_model, l.gateway_mode, l.success, l.http_status, l.output_tokens
                        FROM request_display_summaries s
                        JOIN request_logs l ON l.id = s.log_id
                        WHERE s.client_thread_id = ?
                          AND l.account_id IS NOT NULL AND l.account_id != ''
                        ORDER BY l.id DESC
                        LIMIT 5
                        """,
                        (tid,),
                    )
                    for row in cur.fetchall():
                        req_id = str(row[2] or "")
                        if req_id and req_id in exclude_request_ids:
                            continue
                        return self._row_to_attr(row, "summary_thread_id")
                except sqlite3.Error:
                    pass

            # Priority 3: unambiguous narrow time-window + model + exact output_tokens fallback
            if output_tokens > 0 and target_model:
                since_ms = int((float(started_at) - 3.0) * 1000.0)
                try:
                    cur.execute(
                        """
                        SELECT id, timestamp, request_id, account_id, requested_model,
                               upstream_model, gateway_mode, success, http_status, output_tokens
                        FROM request_logs
                        WHERE timestamp >= ?
                          AND LOWER(COALESCE(requested_model, model_id, '')) = LOWER(?)
                          AND output_tokens = ?
                          AND account_id IS NOT NULL AND account_id != ''
                        ORDER BY id DESC
                        LIMIT 10
                        """,
                        (since_ms, str(target_model).strip(), int(output_tokens)),
                    )
                    rows = [
                        r
                        for r in cur.fetchall()
                        if not (str(r[2] or "") and str(r[2] or "") in exclude_request_ids)
                    ]
                    distinct_accounts = {str(r[3]).strip() for r in rows if str(r[3] or "").strip()}
                    if len(rows) >= 1 and len(distinct_accounts) == 1:
                        return self._row_to_attr(rows[0], "token_window_fallback")
                except sqlite3.Error:
                    pass
            return None
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def attribute_turn(
        self,
        *,
        thread_id: Optional[str],
        started_at: float,
        target_model: str,
        output_tokens: int = 0,
        exclude_request_ids: Optional[set[str]] = None,
        retry_attempts: int = 6,
        retry_delay_sec: float = 0.25,
        stop_event: Optional[threading.Event] = None,
    ) -> Optional[dict[str, Any]]:
        """Lookup the Cockpit account_id that handled one probe turn (with brief WAL flush retry)."""
        excluded = set(exclude_request_ids or set())
        attempts = max(1, int(retry_attempts))
        for idx in range(attempts):
            try:
                found = self._query_once(
                    thread_id=thread_id,
                    started_at=started_at,
                    target_model=target_model,
                    output_tokens=int(output_tokens or 0),
                    exclude_request_ids=excluded,
                )
                if found is not None and found.get("account_id"):
                    return found
            except sqlite3.Error as exc:
                self.logger.debug("Read-only Cockpit log attribution retry %d: %s", idx + 1, exc)
            if idx + 1 < attempts:
                if stop_event is not None:
                    if stop_event.wait(timeout=max(0.05, float(retry_delay_sec))):
                        return None
                else:
                    self._sleep_fn(max(0.05, float(retry_delay_sec)))
        return None


def parse_codex_exec_jsonl(stdout: str, fallback_text: str = "") -> tuple[str, int, int, Optional[str]]:
    """Extract final agent message, token usage, and any error from `codex exec --json` output."""
    last_message = ""
    output_tokens = 0
    reasoning_tokens = 0
    error_message: Optional[str] = None

    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(evt, dict):
            continue
        etype = str(evt.get("type") or "")
        if etype == "item.completed":
            item = evt.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    last_message = txt.strip()
        elif etype == "turn.completed":
            usage = evt.get("usage")
            if isinstance(usage, dict):
                ot = usage.get("output_tokens")
                rt = usage.get("reasoning_output_tokens")
                if isinstance(ot, (int, float)):
                    output_tokens = int(ot)
                if isinstance(rt, (int, float)):
                    reasoning_tokens = int(rt)
        elif etype in ("error", "turn.failed"):
            err = evt.get("error") or evt.get("message")
            if isinstance(err, dict):
                err = err.get("message") or err.get("code") or str(err)
            if err:
                error_message = str(err)

    final_text = last_message or (fallback_text or "").strip()
    return final_text, output_tokens, reasoning_tokens, error_message


class CodexFingerprintProber:
    """Runs official ephemeral `codex exec` numeric probes and scores them locally."""

    def __init__(
        self,
        codex_cli: Union[Path, str],
        asset_manager: FingerprintAssetManager,
        *,
        codex_home: Optional[Union[Path, str]] = None,
        node_cli: Optional[Union[Path, str]] = None,
        logger: Optional[logging.Logger] = None,
        turn_runner: Optional[Callable[..., ProbeTurnResult]] = None,
        scorer_fn: Optional[Callable[..., dict[str, Any]]] = None,
        time_fn: Optional[Callable[[], float]] = None,
        per_probe_timeout_sec: float = 150.0,
    ) -> None:
        self.codex_cli = Path(codex_cli)
        self.asset_manager = asset_manager
        self.codex_home = Path(codex_home) if codex_home else None
        self.node_cli = Path(node_cli) if node_cli else None
        self.logger = logger or logging.getLogger("codex_autoswitch")
        self._turn_runner = turn_runner
        self._scorer_fn = scorer_fn
        self._time_fn = time_fn or time.time
        self.per_probe_timeout_sec = max(15.0, float(per_probe_timeout_sec))

    def _run_single_probe_turn(
        self,
        *,
        target_model: str,
        reasoning_effort: str,
        prompt: str,
        stop_event: Optional[threading.Event] = None,
        use_user_config: bool = False,
    ) -> ProbeTurnResult:
        if self._turn_runner is not None:
            runner_kwargs: dict[str, Any] = {
                "target_model": target_model,
                "reasoning_effort": reasoning_effort,
                "prompt": prompt,
                "stop_event": stop_event,
            }
            if use_user_config:
                runner_kwargs["use_user_config"] = True
            return self._turn_runner(**runner_kwargs)

        effort = str(reasoning_effort or "low").strip().lower()
        if effort not in _ALLOWED_EFFORTS:
            effort = "low"

        t0 = float(self._time_fn())
        with tempfile.TemporaryDirectory(prefix="codex_fp_probe_") as tmp_dir:
            out_file = Path(tmp_dir) / "last_msg.txt"
            cmd = [
                str(self.codex_cli),
                "exec",
                "--ephemeral",
            ]
            if not use_user_config:
                cmd.append("--ignore-user-config")
            cmd.extend(
                [
                    "--ignore-rules",
                    "--skip-git-repo-check",
                    "-s",
                    "read-only",
                    "-C",
                    tmp_dir,
                    "-m",
                    str(target_model),
                    "-c",
                    f'model_reasoning_effort="{effort}"',
                    "-c",
                    'approval_policy="never"',
                ]
            )
            if use_user_config:
                cmd.extend(
                    [
                        "-c",
                        "mcp_servers={}",
                        "-c",
                        "plugins={}",
                        "-c",
                        'web_search="disabled"',
                    ]
                )
            cmd.extend(
                [
                    "-o",
                    str(out_file),
                    "--json",
                    prompt,
                ]
            )
            env = os.environ.copy()
            if self.codex_home is not None:
                env["CODEX_HOME"] = str(self.codex_home)

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=_CREATE_NO_WINDOW,
            )

            stdout_chunks: list[str] = []
            stderr_chunks: list[str] = []

            def _drain(stream: Any, bucket: list[str]) -> None:
                try:
                    if stream is not None:
                        bucket.append(stream.read())
                except Exception:
                    pass

            t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
            t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
            t_out.start()
            t_err.start()

            deadline = time.monotonic() + self.per_probe_timeout_sec
            cancelled = False
            timed_out = False
            while proc.poll() is None:
                if stop_event is not None and stop_event.is_set():
                    cancelled = True
                    try:
                        proc.terminate()
                        proc.wait(timeout=3.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    try:
                        proc.terminate()
                        proc.wait(timeout=3.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    break
                time.sleep(0.15)

            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            elapsed = max(0.0, float(self._time_fn()) - t0)

            if cancelled:
                return ProbeTurnResult(
                    text="",
                    parsed_count=0,
                    elapsed_sec=elapsed,
                    error="cancelled",
                )
            if timed_out:
                return ProbeTurnResult(
                    text="",
                    parsed_count=0,
                    elapsed_sec=elapsed,
                    error=f"probe timed out after {self.per_probe_timeout_sec:.0f}s",
                )

            stdout = "".join(stdout_chunks)
            stderr = "".join(stderr_chunks).strip()
            fallback_text = ""
            if out_file.is_file():
                try:
                    fallback_text = out_file.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    pass

            text, out_tok, reas_tok, json_err = parse_codex_exec_jsonl(stdout, fallback_text)
            thread_id = extract_codex_exec_thread_id(stdout)
            nums = parse_probe_numbers(text)

            err_msg = json_err
            if proc.returncode != 0 and not text:
                err_msg = err_msg or stderr[:300] or f"codex exec exited with rc={proc.returncode}"

            return ProbeTurnResult(
                text=text,
                parsed_count=len(nums),
                output_tokens=out_tok,
                reasoning_tokens=reas_tok,
                elapsed_sec=elapsed,
                error=err_msg,
                thread_id=thread_id,
            )

    def _score(self, outputs: list[dict[str, Any]], target_model: str) -> dict[str, Any]:
        if self._scorer_fn is not None:
            return self._scorer_fn(outputs, target_model=target_model)
        return score_probe_outputs_node(
            outputs,
            target_model=target_model,
            cache_dir=self.asset_manager.cache_dir,
            node_cli=self.node_cli,
        )

    @staticmethod
    def _should_run_followup_round(
        scored: dict[str, Any],
        turns: Sequence[ProbeTurnResult],
        expected_counts: Sequence[int],
    ) -> bool:
        """Require a 3rd probe round unless round-2 already achieved a high-confidence match."""
        if bool(scored.get("followup_recommended", False)):
            return True
        verdict = str(scored.get("verdict") or "")
        if verdict in ("mismatch", "uncertain", "near"):
            return True
        if verdict == "match":
            margin = _as_float_or_none(scored.get("margin"))
            if margin is not None and margin < 0.5:
                return True
        if verdict == "insufficient":
            for idx, turn in enumerate(turns):
                exp = int(expected_counts[idx]) if idx < len(expected_counts) else PROBE_EXPECTED_COUNT
                if int(turn.parsed_count or 0) >= min_numbers_for_expected(exp):
                    return True
        return False

    def probe_current_account(
        self,
        *,
        target_model: str = "gpt-6.3-astra",
        reasoning_effort: str = "low",
        probe_profile: str = "review",
        source: str = "manual",
        stop_event: Optional[threading.Event] = None,
        on_progress: Optional[Callable[[int, int], None]] = None,
    ) -> dict[str, Any]:
        """Run adaptive 2-to-3 probe sequence on the currently bound Codex account."""
        started_at = float(self._time_fn())
        target = str(target_model or "gpt-6.3-astra").strip()
        effort = str(reasoning_effort or "low").strip().lower()
        profile = normalize_probe_profile(probe_profile)

        if self._scorer_fn is None:
            self.asset_manager.ensure_ready(force_update=False)

        schedule = self.asset_manager.get_probe_schedule(profile)
        turns: list[ProbeTurnResult] = []
        outputs: list[dict[str, Any]] = []
        expected_counts: list[int] = []
        total_output_tokens = 0
        total_reasoning_tokens = 0

        # Base 2 rounds (reference-aligned `review` 218/233/247 or optional `quick128`)
        for round_idx in range(2):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("降智检测已取消")
            if on_progress is not None:
                try:
                    on_progress(round_idx + 1, 2)
                except Exception:
                    pass
            sched_item = schedule[round_idx % len(schedule)]
            round_prompt = str(sched_item["prompt"])
            round_expected = int(sched_item["expected_count"])
            turn = self._run_single_probe_turn(
                target_model=target,
                reasoning_effort=effort,
                prompt=round_prompt,
                stop_event=stop_event,
            )
            if turn.error == "cancelled":
                raise InterruptedError("降智检测已取消")
            turns.append(turn)
            expected_counts.append(round_expected)
            total_output_tokens += int(turn.output_tokens or 0)
            total_reasoning_tokens += int(turn.reasoning_tokens or 0)
            outputs.append({"text": turn.text, "expected_count": round_expected})

            # Bail early if first turn hit a hard API/auth/limit error with zero text
            if round_idx == 0 and turn.error and turn.parsed_count == 0:
                finished_ts = float(self._time_fn())
                elapsed = round(max(0.0, finished_ts - started_at), 2)
                if str(turn.text or "").strip():
                    anom = detect_format_anomalies(turn.text, round_expected)
                    anom_count = 1 if anom["has_anomaly"] else 0
                    anom_details = list(anom["reasons"])[:6]
                else:
                    anom_count = 0
                    anom_details = []
                return {
                    "checked_at": finished_ts,
                    "target_model": target,
                    "reasoning_effort": effort,
                    "verdict": "error",
                    "decision": "error",
                    "wasm_rerank_applied": False,
                    "top1_probability": None,
                    "target_probability": None,
                    "uncertain_reason": None,
                    "supplemental_target_supported": None,
                    "probe_profile": profile,
                    "target_rank": None,
                    "predicted_model": None,
                    "predicted_label": None,
                    "predicted_family": None,
                    "top_candidates": [],
                    "supplemental_top1": None,
                    "margin": None,
                    "probes_used": 0,
                    "probes_sent": 1,
                    "parsed_counts": [turn.parsed_count],
                    "output_tokens": total_output_tokens,
                    "reasoning_tokens": total_reasoning_tokens,
                    "per_turn_reasoning_tokens": [int(turn.reasoning_tokens or 0)],
                    "per_turn_elapsed_sec": [round(float(turn.elapsed_sec or 0.0), 2)],
                    "avg_reasoning_tokens": round(float(total_reasoning_tokens), 1),
                    "avg_elapsed_sec": round(float(turn.elapsed_sec or 0.0), 2),
                    "format_anomaly_count": anom_count,
                    "format_anomaly_details": anom_details,
                    "elapsed_sec": elapsed,
                    "engine_mode": None,
                    "source": source,
                    "error": turn.error,
                }

        scored = self._score(outputs, target)

        # Follow-up 3rd round to trigger full WASM rerank whenever round-2 is not a wide-margin match
        need_followup = self._should_run_followup_round(scored, turns, expected_counts)
        if need_followup and (stop_event is None or not stop_event.is_set()):
            if on_progress is not None:
                try:
                    on_progress(3, 3)
                except Exception:
                    pass
            sched_item3 = schedule[2 % len(schedule)]
            round_prompt3 = str(sched_item3["prompt"])
            round_expected3 = int(sched_item3["expected_count"])
            turn3 = self._run_single_probe_turn(
                target_model=target,
                reasoning_effort=effort,
                prompt=round_prompt3,
                stop_event=stop_event,
            )
            if turn3.error == "cancelled":
                raise InterruptedError("降智检测已取消")
            turns.append(turn3)
            expected_counts.append(round_expected3)
            total_output_tokens += int(turn3.output_tokens or 0)
            total_reasoning_tokens += int(turn3.reasoning_tokens or 0)
            outputs.append({"text": turn3.text, "expected_count": round_expected3})
            scored = self._score(outputs, target)

        finished_at = float(self._time_fn())
        return self._build_health_record(
            turns=turns,
            scored=scored,
            target_model=target,
            reasoning_effort=effort,
            started_at=started_at,
            finished_at=finished_at,
            source=source,
            probe_profile=profile,
            expected_counts=expected_counts,
        )

    @staticmethod
    def _build_health_record(
        *,
        turns: Sequence[ProbeTurnResult],
        scored: dict[str, Any],
        target_model: str,
        reasoning_effort: str,
        started_at: float,
        finished_at: float,
        source: str,
        probe_profile: str = "review",
        expected_counts: Optional[Sequence[int]] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        profile = normalize_probe_profile(probe_profile)
        elapsed = round(max(0.0, float(finished_at) - float(started_at)), 2)
        total_output_tokens = sum(int(t.output_tokens or 0) for t in turns)
        total_reasoning_tokens = sum(int(t.reasoning_tokens or 0) for t in turns)
        per_turn_reasoning = [int(t.reasoning_tokens or 0) for t in turns]
        per_turn_elapsed = [round(float(t.elapsed_sec or 0.0), 2) for t in turns]
        avg_reasoning = round(total_reasoning_tokens / len(turns), 1) if turns else None
        avg_elapsed = (
            round(sum(float(t.elapsed_sec or 0.0) for t in turns) / len(turns), 2)
            if turns
            else None
        )

        diag_list = scored.get("diagnostics") if isinstance(scored.get("diagnostics"), list) else []
        format_anomaly_count = 0
        format_anomaly_details: list[str] = []
        seen_tags: set[str] = set()
        for idx, turn in enumerate(turns):
            if turn.error and not str(turn.text or "").strip():
                continue
            if expected_counts is not None and idx < len(expected_counts):
                exp_cnt = int(expected_counts[idx])
            elif (
                idx < len(diag_list)
                and isinstance(diag_list[idx], dict)
                and diag_list[idx].get("expected")
            ):
                exp_cnt = int(diag_list[idx]["expected"])
            elif profile == "quick128":
                exp_cnt = PROBE_EXPECTED_COUNT
            else:
                exp_cnt = int(PROBE_PROMPTS_REVIEW[idx % len(PROBE_PROMPTS_REVIEW)]["expected_count"])
            anom = detect_format_anomalies(turn.text, exp_cnt)
            if anom["has_anomaly"]:
                format_anomaly_count += 1
                for tag in anom["reasons"]:
                    if tag not in seen_tags and len(format_anomaly_details) < 6:
                        seen_tags.add(tag)
                        format_anomaly_details.append(tag)

        turn_errors = [t.error for t in turns if t.error]
        verdict = str(scored.get("verdict") or "insufficient")
        error_out: Optional[str] = None
        if verdict == "insufficient" and turn_errors:
            error_out = turn_errors[0]
        elif verdict == "not_model":
            error_out = "序列形态不像模型直出（可能被工具/脚本干扰）"

        rec: dict[str, Any] = {
            "checked_at": float(finished_at),
            "target_model": target_model,
            "reasoning_effort": reasoning_effort,
            "verdict": verdict,
            "decision": scored.get("decision"),
            "wasm_rerank_applied": bool(scored.get("wasm_rerank_applied", False)),
            "top1_probability": scored.get("top1_probability"),
            "target_probability": scored.get("target_probability"),
            "uncertain_reason": scored.get("uncertain_reason"),
            "supplemental_target_supported": scored.get("supplemental_target_supported"),
            "probe_profile": profile,
            "target_rank": scored.get("target_rank"),
            "predicted_model": scored.get("predicted_model"),
            "predicted_label": scored.get("predicted_label"),
            "predicted_family": scored.get("predicted_family"),
            "top_candidates": list(scored.get("top_candidates") or [])[:3],
            "supplemental_top1": scored.get("supplemental_top1"),
            "margin": scored.get("margin"),
            "probes_used": int(scored.get("used_outputs") or 0),
            "probes_sent": len(turns),
            "parsed_counts": [t.parsed_count for t in turns],
            "output_tokens": total_output_tokens,
            "reasoning_tokens": total_reasoning_tokens,
            "per_turn_reasoning_tokens": per_turn_reasoning,
            "per_turn_elapsed_sec": per_turn_elapsed,
            "avg_reasoning_tokens": avg_reasoning,
            "avg_elapsed_sec": avg_elapsed,
            "format_anomaly_count": format_anomaly_count,
            "format_anomaly_details": format_anomaly_details,
            "elapsed_sec": elapsed,
            "engine_mode": scored.get("engine_mode"),
            "source": source,
            "error": error_out,
        }
        if extra:
            rec.update(extra)
        return rec

    def probe_via_api_gateway(
        self,
        attributor: CockpitAccessLogAttributor,
        *,
        target_model: str = "gpt-6.3-astra",
        reasoning_effort: str = "low",
        probe_profile: str = "review",
        source: str = "api_gateway",
        max_rounds: int = 6,
        target_accounts_goal: Optional[int] = None,
        known_pool_ids: Optional[Sequence[str]] = None,
        skip_already_tested_ids: Optional[set[str]] = None,
        inter_turn_delay_sec: float = 1.5,
        stop_event: Optional[threading.Event] = None,
        on_turn: Optional[Callable[[dict[str, Any]], None]] = None,
        on_account_scored: Optional[Callable[[str, dict[str, Any]], None]] = None,
    ) -> dict[str, Any]:
        """Run non-disruptive probes through Cockpit's active local API gateway.

        Each probe runs as an independent `--ephemeral` `codex exec` using the user's
        active `~/.codex/config.toml` (no account switching, zero disruption to running
        API tasks). After each turn, the read-only `CockpitAccessLogAttributor` maps the
        probe's `thread_id` to the exact `account_id` served by Cockpit's gateway, buckets
        turns per account, scores offline once 2-3 turns accumulate, and invokes
        `on_account_scored(aid, record)` immediately so degraded accounts can be evicted
        from the API pool right away.
        """
        target = str(target_model or "gpt-6.3-astra").strip()
        effort = str(reasoning_effort or "low").strip().lower()
        profile = normalize_probe_profile(probe_profile)
        rounds_cap = max(2, min(30, int(max_rounds)))

        if self._scorer_fn is None:
            self.asset_manager.ensure_ready(force_update=False)
        if not attributor.is_available():
            raise FileNotFoundError(
                "未找到 Cockpit 本地 API 网关日志数据库（codex_local_access_logs.sqlite），无法归因账号"
            )

        schedule = self.asset_manager.get_probe_schedule(profile)
        buckets: dict[str, dict[str, Any]] = {}
        scored_results: dict[str, dict[str, Any]] = {}
        used_request_ids: set[str] = set()
        pool_set = {str(x).strip() for x in (known_pool_ids or []) if str(x).strip()}
        skip_set = {str(x).strip() for x in (skip_already_tested_ids or set()) if str(x).strip()}

        rounds_sent = 0
        attributed_turns = 0
        unattributed_turns = 0
        consecutive_errors = 0
        consecutive_redundant = 0
        stop_reason: Optional[str] = None
        fatal_error: Optional[str] = None

        def _emit(payload: dict[str, Any]) -> None:
            if on_turn is not None:
                try:
                    on_turn(payload)
                except Exception:
                    pass

        def _finalize_bucket(aid: str, scored_payload: dict[str, Any]) -> dict[str, Any]:
            b = buckets[aid]
            finished_at = float(self._time_fn())
            upstream_models = [m for m in b["upstream_models"] if m]
            rec = self._build_health_record(
                turns=b["turns"],
                scored=scored_payload,
                target_model=target,
                reasoning_effort=effort,
                started_at=b["started_at"],
                finished_at=finished_at,
                source=source,
                probe_profile=profile,
                expected_counts=b["expected_counts"],
                extra={
                    "via_api_gateway": True,
                    "gateway_upstream_model": upstream_models[-1] if upstream_models else None,
                    "attributed_by": b["matched_by"][-1] if b["matched_by"] else None,
                },
            )
            b["scored"] = True
            b["final_result"] = rec
            scored_results[aid] = rec
            if on_account_scored is not None:
                on_account_scored(aid, rec)
            return rec

        for round_idx in range(1, rounds_cap + 1):
            if stop_event is not None and stop_event.is_set():
                stop_reason = "已手动停止抽检"
                break

            sched_item = schedule[(round_idx - 1) % len(schedule)]
            round_prompt = str(sched_item["prompt"])
            round_expected = int(sched_item["expected_count"])

            _emit(
                {
                    "phase": "probing",
                    "round": round_idx,
                    "max_rounds": rounds_cap,
                    "scored_count": len(scored_results),
                }
            )
            turn_started = float(self._time_fn())
            turn = self._run_single_probe_turn(
                target_model=target,
                reasoning_effort=effort,
                prompt=round_prompt,
                stop_event=stop_event,
                use_user_config=True,
            )
            if turn.error == "cancelled":
                stop_reason = "已手动停止抽检"
                break
            rounds_sent += 1

            if turn.error and turn.parsed_count == 0:
                consecutive_errors += 1
                self.logger.warning(
                    "API gateway probe round %d/%d error: %s",
                    round_idx,
                    rounds_cap,
                    turn.error,
                )
                if consecutive_errors >= 2:
                    fatal_error = turn.error
                    stop_reason = f"网关探针连续异常：{turn.error}"
                    break
                continue
            consecutive_errors = 0

            attr = attributor.attribute_turn(
                thread_id=turn.thread_id,
                started_at=turn_started,
                target_model=target,
                output_tokens=turn.output_tokens,
                exclude_request_ids=used_request_ids,
                stop_event=stop_event,
            )
            if stop_event is not None and stop_event.is_set():
                stop_reason = "已手动停止抽检"
                break

            if attr is None or not attr.get("account_id"):
                unattributed_turns += 1
                _emit(
                    {
                        "phase": "unattributed",
                        "round": round_idx,
                        "max_rounds": rounds_cap,
                        "scored_count": len(scored_results),
                    }
                )
                if unattributed_turns >= 3 and not buckets:
                    fatal_error = "未能从 Cockpit 本地日志归因到具体账号（请确认 Cockpit API 网关正常运行并已开启日志记录）"
                    stop_reason = fatal_error
                    break
                continue

            attributed_turns += 1
            aid = str(attr["account_id"]).strip()
            req_id = str(attr.get("request_id") or "").strip()
            if req_id:
                used_request_ids.add(req_id)

            if aid in scored_results or aid in skip_set:
                consecutive_redundant += 1
                _emit(
                    {
                        "phase": "redundant",
                        "round": round_idx,
                        "max_rounds": rounds_cap,
                        "account_id": aid,
                        "scored_count": len(scored_results),
                    }
                )
                if consecutive_redundant >= 3:
                    stop_reason = "网关连续路由至已测账号，自动停止以节省额度"
                    break
            else:
                consecutive_redundant = 0
                bucket = buckets.setdefault(
                    aid,
                    {
                        "started_at": turn_started,
                        "turns": [],
                        "outputs": [],
                        "expected_counts": [],
                        "upstream_models": [],
                        "matched_by": [],
                        "scored": False,
                        "last_scored": None,
                        "final_result": None,
                    },
                )
                bucket["turns"].append(turn)
                bucket["outputs"].append({"text": turn.text, "expected_count": round_expected})
                bucket["expected_counts"].append(round_expected)
                if attr.get("upstream_model"):
                    bucket["upstream_models"].append(str(attr["upstream_model"]))
                if attr.get("matched_by"):
                    bucket["matched_by"].append(str(attr["matched_by"]))

                _emit(
                    {
                        "phase": "attributed",
                        "round": round_idx,
                        "max_rounds": rounds_cap,
                        "account_id": aid,
                        "bucket_count": len(bucket["outputs"]),
                        "scored_count": len(scored_results),
                    }
                )

                if len(bucket["outputs"]) >= 2:
                    scored = self._score(bucket["outputs"], target)
                    bucket["last_scored"] = scored
                    need_followup = len(bucket["outputs"]) == 2 and self._should_run_followup_round(
                        scored,
                        bucket["turns"],
                        bucket["expected_counts"],
                    )
                    if (not need_followup) or len(bucket["outputs"]) >= 3 or round_idx >= rounds_cap:
                        rec = _finalize_bucket(aid, scored)
                        _emit(
                            {
                                "phase": "scored",
                                "round": round_idx,
                                "max_rounds": rounds_cap,
                                "account_id": aid,
                                "verdict": rec.get("verdict"),
                                "scored_count": len(scored_results),
                            }
                        )
                        if target_accounts_goal is not None and len(scored_results) >= int(target_accounts_goal):
                            break
                        if pool_set and pool_set.issubset(set(scored_results.keys()) | skip_set):
                            stop_reason = "当前 API 号池内目标账号已全部覆盖"
                            break

            if round_idx < rounds_cap:
                delay = max(0.0, float(inter_turn_delay_sec))
                if delay > 0.0:
                    if stop_event is not None:
                        if stop_event.wait(timeout=delay):
                            stop_reason = "已手动停止抽检"
                            break
                    else:
                        time.sleep(delay)

        # Finalize any bucket that reached >= 2 turns (e.g., waiting for 3rd follow-up when cap hit)
        for aid, bucket in buckets.items():
            if not bucket["scored"] and len(bucket["outputs"]) >= 2:
                scored_payload = bucket.get("last_scored") or self._score(bucket["outputs"], target)
                _finalize_bucket(aid, scored_payload)

        return {
            "rounds_sent": rounds_sent,
            "attributed_turns": attributed_turns,
            "unattributed_turns": unattributed_turns,
            "scored_accounts": scored_results,
            "pending_buckets": {
                aid: len(b["outputs"]) for aid, b in buckets.items() if not b["scored"]
            },
            "stop_reason": stop_reason,
            "error": fatal_error,
        }
