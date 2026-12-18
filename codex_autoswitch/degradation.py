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
import os
import re
import shutil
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

    def list_supported_models(self) -> list[str]:
        primary_path = self.v1_dir / "data" / "primary.json"
        if not primary_path.is_file():
            return []
        try:
            data = json.loads(primary_path.read_text(encoding="utf-8"))
            models = data.get("models") if isinstance(data, dict) else []
            out: list[str] = []
            for item in models or []:
                if isinstance(item, dict) and item.get("id"):
                    out.append(str(item["id"]))
            return out
        except Exception:
            return []

    def get_info(self, target_model: str = "gpt-6.3-astra") -> dict[str, Any]:
        ready = self.is_ready(verify_hashes=False)
        models = self.list_supported_models() if ready else []
        canon_target = canonical_model_id(target_model)
        supported = any(canonical_model_id(m) == canon_target for m in models) if ready else None
        return {
            "ready": ready,
            "status": "ready" if ready else self._status,
            "cache_dir": str(self.cache_dir),
            "model_count": len(models),
            "target_model": target_model,
            "target_supported": supported,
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
        per_probe_timeout_sec: float = 90.0,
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
    ) -> ProbeTurnResult:
        if self._turn_runner is not None:
            return self._turn_runner(
                target_model=target_model,
                reasoning_effort=reasoning_effort,
                prompt=prompt,
                stop_event=stop_event,
            )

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
                "--ignore-user-config",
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
                "-o",
                str(out_file),
                "--json",
                prompt,
            ]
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

    def probe_current_account(
        self,
        *,
        target_model: str = "gpt-6.3-astra",
        reasoning_effort: str = "low",
        source: str = "manual",
        stop_event: Optional[threading.Event] = None,
        on_progress: Optional[Callable[[int, int], None]] = None,
    ) -> dict[str, Any]:
        """Run adaptive 2-to-3 probe sequence on the currently bound Codex account."""
        started_at = float(self._time_fn())
        target = str(target_model or "gpt-6.3-astra").strip()
        effort = str(reasoning_effort or "low").strip().lower()

        if self._scorer_fn is None:
            self.asset_manager.ensure_ready(force_update=False)

        turns: list[ProbeTurnResult] = []
        outputs: list[dict[str, Any]] = []
        total_output_tokens = 0
        total_reasoning_tokens = 0

        # Base 2 rounds (adaptive128-v2)
        for round_idx in range(2):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("降智检测已取消")
            if on_progress is not None:
                try:
                    on_progress(round_idx + 1, 2)
                except Exception:
                    pass
            turn = self._run_single_probe_turn(
                target_model=target,
                reasoning_effort=effort,
                prompt=PROBE_PROMPT_128,
                stop_event=stop_event,
            )
            if turn.error == "cancelled":
                raise InterruptedError("降智检测已取消")
            turns.append(turn)
            total_output_tokens += int(turn.output_tokens or 0)
            total_reasoning_tokens += int(turn.reasoning_tokens or 0)
            outputs.append({"text": turn.text, "expected_count": PROBE_EXPECTED_COUNT})

            # Bail early if first turn hit a hard API/auth/limit error with zero text
            if round_idx == 0 and turn.error and turn.parsed_count == 0:
                elapsed = round(max(0.0, float(self._time_fn()) - started_at), 2)
                return {
                    "checked_at": float(self._time_fn()),
                    "target_model": target,
                    "reasoning_effort": effort,
                    "verdict": "error",
                    "target_rank": None,
                    "predicted_model": None,
                    "predicted_label": None,
                    "top_candidates": [],
                    "supplemental_top1": None,
                    "margin": None,
                    "probes_used": 0,
                    "probes_sent": 1,
                    "parsed_counts": [turn.parsed_count],
                    "output_tokens": total_output_tokens,
                    "reasoning_tokens": total_reasoning_tokens,
                    "elapsed_sec": elapsed,
                    "engine_mode": None,
                    "source": source,
                    "error": turn.error,
                }

        scored = self._score(outputs, target)

        # Follow-up 3rd round if narrow margin, supplemental disagreement, or partial sample
        need_followup = bool(scored.get("followup_recommended", False)) or (
            scored.get("verdict") == "insufficient"
            and any(t.parsed_count >= PROBE_MIN_NUMBERS for t in turns)
        )
        if need_followup and (stop_event is None or not stop_event.is_set()):
            if on_progress is not None:
                try:
                    on_progress(3, 3)
                except Exception:
                    pass
            turn3 = self._run_single_probe_turn(
                target_model=target,
                reasoning_effort=effort,
                prompt=PROBE_PROMPT_128,
                stop_event=stop_event,
            )
            if turn3.error == "cancelled":
                raise InterruptedError("降智检测已取消")
            turns.append(turn3)
            total_output_tokens += int(turn3.output_tokens or 0)
            total_reasoning_tokens += int(turn3.reasoning_tokens or 0)
            outputs.append({"text": turn3.text, "expected_count": PROBE_EXPECTED_COUNT})
            scored = self._score(outputs, target)

        finished_at = float(self._time_fn())
        elapsed = round(max(0.0, finished_at - started_at), 2)

        turn_errors = [t.error for t in turns if t.error]
        verdict = str(scored.get("verdict") or "insufficient")
        error_out: Optional[str] = None
        if verdict == "insufficient" and turn_errors:
            error_out = turn_errors[0]
        elif verdict == "not_model":
            error_out = "序列形态不像模型直出（可能被工具/脚本干扰）"

        return {
            "checked_at": finished_at,
            "target_model": target,
            "reasoning_effort": effort,
            "verdict": verdict,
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
            "elapsed_sec": elapsed,
            "engine_mode": scored.get("engine_mode"),
            "source": source,
            "error": error_out,
        }
