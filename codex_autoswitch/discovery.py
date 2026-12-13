"""Discovery helpers for Codex Desktop, codex.exe, Cockpit CLI, and URI scheme."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

if sys.platform == "win32":
    import ctypes
    import winreg

    _CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
else:
    winreg = None  # type: ignore[assignment]
    _CREATE_NO_WINDOW = 0


_VERSION_RE = re.compile(r"OpenAI\.Codex_([0-9]+(?:\.[0-9]+)*)_", re.IGNORECASE)


def resolve_codex_home(override: str = "") -> Path:
    """Resolve the Codex home directory (`override` -> `CODEX_HOME` -> `~/.codex`)."""
    candidate = (override or "").strip()
    if not candidate:
        candidate = (os.environ.get("CODEX_HOME") or "").strip()
    if candidate:
        return Path(os.path.expandvars(os.path.expanduser(candidate)))
    return Path.home() / ".codex"


def _candidate_file(raw: str, default_filenames: tuple[str, ...]) -> Optional[Path]:
    text = (raw or "").strip().strip('"').strip("'")
    if not text:
        return None
    p = Path(os.path.expandvars(os.path.expanduser(text)))
    if p.is_file():
        return p
    if p.is_dir():
        for name in default_filenames:
            sub = p / name
            if sub.is_file():
                return sub
    return None


def _get_process_executable_by_pid(pid: int) -> Optional[Path]:
    """Resolve the full executable path of a running PID on Windows (read-only)."""
    if not isinstance(pid, int) or pid <= 0 or sys.platform != "win32":
        return None

    # Fast Win32 API path without spawning PowerShell.
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if handle:
            try:
                buf_len = ctypes.c_uint32(32768)
                buf = ctypes.create_unicode_buffer(buf_len.value)
                ok = kernel32.QueryFullProcessImageNameW(
                    handle, 0, buf, ctypes.byref(buf_len)
                )
                if ok and buf.value:
                    exe = Path(buf.value)
                    if exe.is_file():
                        return exe
            finally:
                kernel32.CloseHandle(handle)
    except Exception:
        pass

    # Fallback to PowerShell CIM query.
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"(Get-CimInstance Win32_Process -Filter \"ProcessId={int(pid)}\" | Select-Object -First 1).ExecutablePath",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=_CREATE_NO_WINDOW,
        )
        if proc.returncode == 0:
            line = proc.stdout.strip()
            if line:
                exe = Path(line)
                if exe.is_file():
                    return exe
    except Exception:
        pass
    return None


def _find_cockpit_from_server_json() -> Optional[Path]:
    server_json = Path.home() / ".antigravity_cockpit" / "server.json"
    if not server_json.is_file():
        return None
    try:
        data = json.loads(server_json.read_text(encoding="utf-8"))
    except Exception:
        return None
    pid = data.get("pid")
    if not isinstance(pid, int):
        return None
    exe = _get_process_executable_by_pid(pid)
    if exe is None:
        return None
    for name in ("cockpit-cli-bundled.exe", "cockpit-cli.exe"):
        sibling = exe.parent / name
        if sibling.is_file():
            return sibling
    return None


def _find_cockpit_from_registry() -> Optional[Path]:
    if winreg is None:
        return None
    roots = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)
    subkeys = (
        r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Cockpit Tools",
        r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Cockpit Tools",
    )
    for root in roots:
        for subkey in subkeys:
            try:
                with winreg.OpenKey(root, subkey) as key:
                    for value_name in ("InstallLocation", "DisplayIcon", "UninstallString"):
                        try:
                            val, _ = winreg.QueryValueEx(key, value_name)
                        except OSError:
                            continue
                        if not isinstance(val, str):
                            continue
                        cleaned = val.strip().strip('"').strip("'")
                        if not cleaned:
                            continue
                        p = Path(cleaned)
                        install_dir = p if value_name == "InstallLocation" else p.parent
                        for cli_name in ("cockpit-cli-bundled.exe", "cockpit-cli.exe"):
                            candidate = install_dir / cli_name
                            if candidate.is_file():
                                return candidate
            except OSError:
                continue
    return None


def find_cockpit_cli(override: str = "") -> Optional[Path]:
    """Locate `cockpit-cli-bundled.exe` following the verified discovery order."""
    cli_names = ("cockpit-cli-bundled.exe", "cockpit-cli.exe")

    found = _candidate_file(override, cli_names)
    if found is not None:
        return found

    found = _candidate_file(os.environ.get("COCKPIT_CLI_PATH", ""), cli_names)
    if found is not None:
        return found

    found = _find_cockpit_from_server_json()
    if found is not None:
        return found

    found = _find_cockpit_from_registry()
    if found is not None:
        return found

    for name in ("cockpit-cli-bundled", "cockpit-cli-bundled.exe", "cockpit-cli"):
        resolved = shutil.which(name)
        if resolved:
            p = Path(resolved)
            if p.is_file():
                return p
    return None


def _parse_windowsapps_version(path: Path) -> tuple[int, ...]:
    match = _VERSION_RE.search(str(path))
    if not match:
        return (0,)
    try:
        return tuple(int(part) for part in match.group(1).split("."))
    except ValueError:
        return (0,)


def _find_codex_from_appx() -> Optional[Path]:
    if sys.platform != "win32":
        return None
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=_CREATE_NO_WINDOW,
        )
        if proc.returncode == 0:
            loc = proc.stdout.strip()
            if loc:
                candidate = Path(loc) / "app" / "resources" / "codex.exe"
                if candidate.is_file():
                    return candidate
    except Exception:
        pass
    return None


def _find_codex_from_windowsapps_glob() -> Optional[Path]:
    winapps = Path(r"C:\Program Files\WindowsApps")
    if not winapps.is_dir():
        return None
    try:
        matches = list(winapps.glob("OpenAI.Codex_*/app/resources/codex.exe"))
    except OSError:
        return None
    files = [m for m in matches if m.is_file()]
    if not files:
        return None
    files.sort(key=_parse_windowsapps_version, reverse=True)
    return files[0]


def find_codex_cli(override: str = "") -> Optional[Path]:
    """Locate `codex.exe` across overrides, PATH, MSIX Appx package, and WindowsApps."""
    found = _candidate_file(override, ("codex.exe", "codex"))
    if found is not None:
        return found

    found = _candidate_file(os.environ.get("CODEX_CLI_PATH", ""), ("codex.exe", "codex"))
    if found is not None:
        return found

    for name in ("codex", "codex.exe"):
        resolved = shutil.which(name)
        if resolved:
            p = Path(resolved)
            if p.is_file():
                return p

    found = _find_codex_from_appx()
    if found is not None:
        return found

    found = _find_codex_from_windowsapps_glob()
    if found is not None:
        return found

    local_appdata = os.environ.get("LOCALAPPDATA", "")
    if local_appdata:
        alias = Path(local_appdata) / "Microsoft" / "WindowsApps" / "codex.exe"
        if alias.is_file():
            return alias

    return None


def check_codex_uri_registered() -> dict[str, Any]:
    """Check whether the `codex://` URI protocol is registered in Windows Registry."""
    result: dict[str, Any] = {
        "registered": False,
        "scheme": "codex",
        "registry_path": None,
        "command": None,
        "url_protocol": False,
        "handler_type": "none",
    }
    if winreg is None:
        return result

    # 1. Explicit classic shell\open\command handler (HKCU preferred, HKCR fallback).
    cmd_checks = (
        (winreg.HKEY_CURRENT_USER, r"Software\Classes\codex\shell\open\command", r"HKCU\Software\Classes\codex\shell\open\command"),
        (winreg.HKEY_CLASSES_ROOT, r"codex\shell\open\command", r"HKCR\codex\shell\open\command"),
    )
    for root, subkey, display_path in cmd_checks:
        try:
            with winreg.OpenKey(root, subkey) as key:
                cmd, _ = winreg.QueryValueEx(key, "")
                if isinstance(cmd, str) and cmd.strip():
                    result.update(
                        {
                            "registered": True,
                            "registry_path": display_path,
                            "command": cmd.strip(),
                            "url_protocol": True,
                            "handler_type": "shell_command",
                        }
                    )
                    return result
        except OSError:
            continue

    # 2. MSIX / Store Appx protocol registration (`URL Protocol` marker on Classes\codex).
    proto_checks = (
        (winreg.HKEY_CURRENT_USER, r"Software\Classes\codex", r"HKCU\Software\Classes\codex"),
        (winreg.HKEY_CLASSES_ROOT, r"codex", r"HKCR\codex"),
    )
    for root, subkey, display_path in proto_checks:
        try:
            with winreg.OpenKey(root, subkey) as key:
                try:
                    winreg.QueryValueEx(key, "URL Protocol")
                    has_url_proto = True
                except OSError:
                    has_url_proto = False
                if has_url_proto:
                    default_desc: Optional[str] = None
                    try:
                        val, _ = winreg.QueryValueEx(key, "")
                        if isinstance(val, str):
                            default_desc = val
                    except OSError:
                        pass
                    result.update(
                        {
                            "registered": True,
                            "registry_path": display_path,
                            "command": default_desc,
                            "url_protocol": True,
                            "handler_type": "msix_protocol",
                        }
                    )
                    return result
        except OSError:
            continue

    return result


def get_running_codex_pids() -> dict[str, list[int]]:
    """Return running Codex Desktop (`ChatGPT.exe`) and Desktop `app-server` (`codex.exe`) PIDs."""
    empty: dict[str, list[int]] = {"desktop_pids": [], "app_server_pids": []}
    if sys.platform != "win32":
        return empty

    ps_script = (
        "Get-CimInstance Win32_Process -Filter \"Name='ChatGPT.exe' OR Name='codex.exe'\" "
        "| Select-Object ProcessId, ParentProcessId, Name, ExecutablePath, CommandLine "
        "| ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=_CREATE_NO_WINDOW,
        )
    except Exception:
        return empty

    if proc.returncode != 0:
        return empty
    raw = proc.stdout.strip()
    if not raw:
        return empty

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return empty

    rows = [parsed] if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
    all_codex_chatgpt_pids: set[int] = set()
    main_desktop_pids: set[int] = set()
    codex_rows: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = row.get("ProcessId")
        if not isinstance(pid, int):
            continue
        name = str(row.get("Name") or "").lower()
        exe_path = str(row.get("ExecutablePath") or "")
        cmdline = str(row.get("CommandLine") or "")
        combined = f"{exe_path} {cmdline}".lower()

        if name == "chatgpt.exe":
            if "openai.codex" in combined:
                all_codex_chatgpt_pids.add(pid)
                if "--type=" not in cmdline.lower():
                    main_desktop_pids.add(pid)
        elif name == "codex.exe":
            codex_rows.append(row)

    desktop_pids = sorted(main_desktop_pids or all_codex_chatgpt_pids)
    app_server_pids: set[int] = set()

    for row in codex_rows:
        pid = row.get("ProcessId")
        parent_pid = row.get("ParentProcessId")
        cmdline = str(row.get("CommandLine") or "").lower()
        if not isinstance(pid, int):
            continue
        if "app-server" not in cmdline or "exec-server" in cmdline:
            continue
        # Distinguish Desktop's private app-server from external stdio servers (e.g. codex-swarm).
        is_desktop_child = isinstance(parent_pid, int) and parent_pid in all_codex_chatgpt_pids
        is_non_stdio = "--stdio" not in cmdline
        if is_desktop_child or is_non_stdio:
            app_server_pids.add(pid)

    return {
        "desktop_pids": desktop_pids,
        "app_server_pids": sorted(app_server_pids),
    }
