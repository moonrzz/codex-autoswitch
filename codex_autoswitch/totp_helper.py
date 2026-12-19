"""Pure-memory, zero-persistence RFC 6238 TOTP generator and stream-copy helper.

Security design:
- 100% Python standard library (zero external dependencies, zero network access).
- Credentials (email, password, Base32 TOTP seed) live strictly in ephemeral RAM
  inside `TotpHelperSession` and are NEVER written to config.json, state.json,
  logs, or disk caches.
- Closing the helper window or clicking Clear wipes all in-memory entries and
  selectively clears the Windows clipboard only if it still holds the last
  sensitive value copied by this helper.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import re
import struct
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .cockpit import mask_email

_DEFAULT_DIGITS = 6
_DEFAULT_PERIOD = 30
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002

if sys.platform == "win32":
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wintypes.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = wintypes.BOOL
    _user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.GetClipboardData.restype = ctypes.c_void_p
    _user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    _user32.SetClipboardData.restype = ctypes.c_void_p

    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = ctypes.c_void_p
    _kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL
    _kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalFree.restype = ctypes.c_void_p
else:  # pragma: no cover - Windows-only desktop helper
    _user32 = None
    _kernel32 = None


def _open_clipboard_with_retry(attempts: int = 6, delay_sec: float = 0.02) -> bool:
    if sys.platform != "win32" or _user32 is None:
        return False
    for idx in range(max(1, attempts)):
        if _user32.OpenClipboard(None):
            return True
        if idx + 1 < attempts:
            time.sleep(delay_sec)
    return False


def copy_text_to_clipboard(text: str) -> bool:
    """Write Unicode text directly to the Windows clipboard via Win32 API."""
    if sys.platform != "win32" or _user32 is None or _kernel32 is None:
        return False
    raw = str(text or "")
    encoded = (raw + "\0").encode("utf-16-le")
    if not _open_clipboard_with_retry():
        return False
    hglobal = None
    try:
        if not _user32.EmptyClipboard():
            return False
        hglobal = _kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
        if not hglobal:
            return False
        locked = _kernel32.GlobalLock(hglobal)
        if not locked:
            _kernel32.GlobalFree(hglobal)
            hglobal = None
            return False
        try:
            ctypes.memmove(locked, encoded, len(encoded))
        finally:
            _kernel32.GlobalUnlock(hglobal)
        if not _user32.SetClipboardData(_CF_UNICODETEXT, hglobal):
            _kernel32.GlobalFree(hglobal)
            hglobal = None
            return False
        # Ownership transferred to Windows once SetClipboardData succeeds.
        hglobal = None
        return True
    finally:
        if hglobal:
            try:
                _kernel32.GlobalFree(hglobal)
            except Exception:
                pass
        try:
            _user32.CloseClipboard()
        except Exception:
            pass


def read_text_from_clipboard() -> Optional[str]:
    """Read current Unicode text from the Windows clipboard (None if empty/non-text)."""
    if sys.platform != "win32" or _user32 is None or _kernel32 is None:
        return None
    if not _user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
        return None
    if not _open_clipboard_with_retry():
        return None
    try:
        handle = _user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return None
        locked = _kernel32.GlobalLock(handle)
        if not locked:
            return None
        try:
            return ctypes.wstring_at(locked)
        finally:
            _kernel32.GlobalUnlock(handle)
    finally:
        try:
            _user32.CloseClipboard()
        except Exception:
            pass


def clear_clipboard_if_matches(expected: Optional[str]) -> bool:
    """Clear the Windows clipboard ONLY if its current content matches `expected`."""
    if not expected:
        return False
    if sys.platform != "win32" or _user32 is None or _kernel32 is None:
        return False
    if not _user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
        return False
    if not _open_clipboard_with_retry():
        return False
    try:
        handle = _user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return False
        locked = _kernel32.GlobalLock(handle)
        if not locked:
            return False
        try:
            current = ctypes.wstring_at(locked)
        finally:
            _kernel32.GlobalUnlock(handle)
        if current == expected:
            return bool(_user32.EmptyClipboard())
        return False
    finally:
        try:
            _user32.CloseClipboard()
        except Exception:
            pass


def normalize_totp_secret(raw: str) -> tuple[bytes, int, int]:
    """Parse a raw Base32 TOTP secret or `otpauth://totp/...` URI into `(key_bytes, digits, period)`.

    Never includes the raw secret in exception messages.
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("TOTP 密钥为空")

    digits = _DEFAULT_DIGITS
    period = _DEFAULT_PERIOD
    secret_b32 = text

    if text.lower().startswith("otpauth://"):
        parsed = urllib.parse.urlparse(text)
        params = urllib.parse.parse_qs(parsed.query)
        secret_vals = params.get("secret")
        if not secret_vals or not secret_vals[0].strip():
            raise ValueError("otpauth 链接缺少 secret 参数")
        secret_b32 = secret_vals[0].strip()
        if params.get("digits"):
            try:
                d_val = int(params["digits"][0])
                if d_val in (6, 7, 8):
                    digits = d_val
            except ValueError:
                pass
        if params.get("period"):
            try:
                p_val = int(params["period"][0])
                if 10 <= p_val <= 120:
                    period = p_val
            except ValueError:
                pass

    cleaned = re.sub(r"[\s\-]+", "", secret_b32).upper()
    if not cleaned:
        raise ValueError("TOTP 密钥格式无效（需要合法 Base32 密钥或 otpauth:// 链接）")

    pad_len = (-len(cleaned)) % 8
    padded = cleaned + ("=" * pad_len)
    try:
        key_bytes = base64.b32decode(padded, casefold=True)
    except Exception as exc:
        raise ValueError("TOTP 密钥格式无效（需要合法 Base32 密钥或 otpauth:// 链接）") from exc

    if not key_bytes:
        raise ValueError("TOTP 密钥格式无效（解码为空）")
    return key_bytes, digits, period


def _hotp(key_bytes: bytes, counter: int, digits: int = 6) -> str:
    msg = struct.pack(">Q", int(counter))
    digest = hmac.new(key_bytes, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code_int % (10**digits)).zfill(digits)


def generate_totp(
    secret: str,
    *,
    timestamp: Optional[float] = None,
    digits: Optional[int] = None,
    period: Optional[int] = None,
) -> dict[str, Any]:
    """Compute RFC 6238 HMAC-SHA1 TOTP code, next-window code, and remaining seconds."""
    key_bytes, parsed_digits, parsed_period = normalize_totp_secret(secret)
    eff_digits = int(digits) if digits is not None else parsed_digits
    eff_period = max(1, int(period) if period is not None else parsed_period)
    now_sec = int(time.time() if timestamp is None else float(timestamp))
    counter = now_sec // eff_period
    elapsed_in_step = now_sec % eff_period
    remaining = eff_period - elapsed_in_step
    valid_until = (counter + 1) * eff_period

    return {
        "code": _hotp(key_bytes, counter, eff_digits),
        "next_code": _hotp(key_bytes, counter + 1, eff_digits),
        "remaining_sec": int(remaining),
        "period": eff_period,
        "digits": eff_digits,
        "valid_until": int(valid_until),
    }


@dataclass
class CredentialEntry:
    """In-memory-only credential entry (never serialized to disk or logs)."""

    email: str
    password: str
    totp_secret: str = ""
    note: str = ""
    done: bool = False

    @property
    def has_password(self) -> bool:
        return bool(self.password)

    @property
    def has_totp(self) -> bool:
        return bool(self.totp_secret)

    def to_safe_dict(self, index: int) -> dict[str, Any]:
        """Return UI-safe metadata without exposing raw password or TOTP seed."""
        return {
            "index": int(index),
            "email": self.email,
            "email_masked": mask_email(self.email),
            "has_password": self.has_password,
            "has_totp": self.has_totp,
            "note": self.note,
            "done": bool(self.done),
        }


def _split_credential_line(line: str) -> list[str]:
    if "----" in line:
        return [part.strip() for part in line.split("----")]
    if "\t" in line:
        return [part.strip() for part in line.split("\t")]
    if "|" in line:
        return [part.strip() for part in line.split("|")]
    if "otpauth://" not in line.lower() and line.count(":") in (1, 2):
        parts = [part.strip() for part in line.split(":")]
        if "@" in parts[0]:
            return parts
    return [line.strip()]


def parse_account_lines(raw_text: str) -> dict[str, Any]:
    """Parse one or more `email----password----totp_secret` lines safely in memory.

    Supports `----`, Tab, `|`, or `:` delimiters; optional 3rd TOTP column and
    optional 4th+ note columns. Error messages never echo raw passwords or seeds.
    """
    items: list[CredentialEntry] = []
    errors: list[str] = []

    for line_no, raw_line in enumerate(str(raw_text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = _split_credential_line(line)
        if len(parts) < 2:
            errors.append(f"第 {line_no} 行格式不完整（至少需要 邮箱----密码）")
            continue

        email = parts[0]
        password = parts[1]
        totp_raw = parts[2] if len(parts) >= 3 else ""
        note = " · ".join(p for p in parts[3:] if p)[:60] if len(parts) >= 4 else ""

        if "@" not in email or any(ch.isspace() for ch in email):
            errors.append(f"第 {line_no} 行邮箱格式无效")
            continue
        if not password:
            errors.append(f"第 {line_no} 行密码为空")
            continue

        if totp_raw:
            try:
                normalize_totp_secret(totp_raw)
            except ValueError as exc:
                errors.append(f"第 {line_no} 行（{mask_email(email)}）：{exc}")
                continue

        items.append(
            CredentialEntry(
                email=email,
                password=password,
                totp_secret=totp_raw,
                note=note,
                done=False,
            )
        )

    return {"items": items, "errors": errors}


class TotpHelperSession:
    """Thread-safe pure-RAM session backing the always-on-top 2FA helper window."""

    def __init__(
        self,
        *,
        time_fn: Optional[Callable[[], float]] = None,
        clipboard_write_fn: Optional[Callable[[str], bool]] = None,
        clipboard_clear_match_fn: Optional[Callable[[Optional[str]], bool]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._time_fn = time_fn or time.time
        self._clipboard_write = clipboard_write_fn or copy_text_to_clipboard
        self._clipboard_clear_match = clipboard_clear_match_fn or clear_clipboard_if_matches
        self._items: list[CredentialEntry] = []
        self._last_copied_sensitive: Optional[str] = None

    def load_queue(self, raw_text: str, *, append: bool = False) -> dict[str, Any]:
        parsed = parse_account_lines(raw_text)
        new_items: list[CredentialEntry] = parsed["items"]
        errors: list[str] = parsed["errors"]

        with self._lock:
            if not append:
                self._wipe_items_locked()
            self._items.extend(new_items)
            safe_items = [item.to_safe_dict(i) for i, item in enumerate(self._items)]
            return {
                "items": safe_items,
                "added_count": len(new_items),
                "total_count": len(safe_items),
                "errors": errors,
            }

    def list_items(self) -> list[dict[str, Any]]:
        with self._lock:
            return [item.to_safe_dict(i) for i, item in enumerate(self._items)]

    def get_totp(self, index: int) -> dict[str, Any]:
        with self._lock:
            item = self._get_item_locked(index)
            if not item.has_totp:
                return {
                    "has_totp": False,
                    "code": None,
                    "next_code": None,
                    "remaining_sec": None,
                    "period": _DEFAULT_PERIOD,
                    "valid_until": None,
                }
            res = generate_totp(item.totp_secret, timestamp=float(self._time_fn()))
            res["has_totp"] = True
            return res

    def copy_field(self, index: int, field: str) -> dict[str, Any]:
        norm_field = str(field or "").strip().lower()
        if norm_field not in ("email", "password", "totp", "next_totp"):
            raise ValueError(f"不支持的复制字段: {field!r}")

        with self._lock:
            item = self._get_item_locked(index)
            remaining_sec: Optional[int] = None
            code_preview: Optional[str] = None
            is_sensitive = False

            if norm_field == "email":
                value = item.email
                label = "邮箱"
            elif norm_field == "password":
                value = item.password
                label = "密码"
                is_sensitive = True
            else:
                if not item.has_totp:
                    raise ValueError("该账号未配置 2FA TOTP 密钥")
                totp_info = generate_totp(item.totp_secret, timestamp=float(self._time_fn()))
                if norm_field == "next_totp":
                    value = str(totp_info["next_code"])
                    label = "下一周期 2FA 验证码"
                    remaining_sec = int(totp_info["remaining_sec"]) + int(totp_info["period"])
                else:
                    value = str(totp_info["code"])
                    label = "2FA 验证码"
                    remaining_sec = int(totp_info["remaining_sec"])
                code_preview = value
                is_sensitive = True

            copied = bool(self._clipboard_write(value))
            if not copied:
                raise RuntimeError("写入系统剪贴板失败，请重试")

            if is_sensitive:
                self._last_copied_sensitive = value

            return {
                "copied": True,
                "field": norm_field,
                "label": label,
                "remaining_sec": remaining_sec,
                "code": code_preview,
                "email_masked": mask_email(item.email),
            }

    def mark_done(
        self,
        index: int,
        done: bool = True,
        *,
        clear_sensitive_clipboard: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            item = self._get_item_locked(index)
            item.done = bool(done)
            cleared_clip = False
            if done and clear_sensitive_clipboard and self._last_copied_sensitive:
                cleared_clip = bool(self._clipboard_clear_match(self._last_copied_sensitive))
                if cleared_clip:
                    self._last_copied_sensitive = None
            next_pending = None
            for i in range(index + 1, len(self._items)):
                if not self._items[i].done:
                    next_pending = i
                    break
            if next_pending is None:
                for i in range(0, index):
                    if not self._items[i].done:
                        next_pending = i
                        break
            return {
                "items": [it.to_safe_dict(i) for i, it in enumerate(self._items)],
                "next_index": next_pending,
                "clipboard_cleared": cleared_clip,
            }

    def remove_item(self, index: int) -> dict[str, Any]:
        with self._lock:
            idx = int(index)
            if idx < 0 or idx >= len(self._items):
                raise IndexError("账号索引超出范围")
            entry = self._items.pop(idx)
            entry.password = ""
            entry.totp_secret = ""
            return {
                "items": [it.to_safe_dict(i) for i, it in enumerate(self._items)],
                "total_count": len(self._items),
            }

    def clear_all(self, *, clear_clipboard: bool = True) -> dict[str, Any]:
        with self._lock:
            count = len(self._items)
            self._wipe_items_locked()
            cleared_clip = False
            if clear_clipboard and self._last_copied_sensitive:
                cleared_clip = bool(self._clipboard_clear_match(self._last_copied_sensitive))
            self._last_copied_sensitive = None
            return {
                "cleared_count": count,
                "clipboard_cleared": cleared_clip,
                "items": [],
            }

    def _get_item_locked(self, index: int) -> CredentialEntry:
        idx = int(index)
        if idx < 0 or idx >= len(self._items):
            raise IndexError("账号索引超出范围")
        return self._items[idx]

    def _wipe_items_locked(self) -> None:
        for entry in self._items:
            entry.password = ""
            entry.totp_secret = ""
        self._items.clear()
