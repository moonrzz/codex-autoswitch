"""Windows Desktop Application host (pywebview Edge WebView2 + pystray System Tray)."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Optional, Union

from ..totp_helper import TotpHelperSession
from .bridge import AppBackend
from .icons import create_tray_icon, default_assets_dir, ensure_icon_assets


def _set_windows_app_id(app_id: str = "CodexAutoSwitch.Desktop.App") -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def _default_runtime_dir() -> Path:
    """Directory for user-writable runtime files (config.json, data/)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd()


def _resolve_web_asset(filename: str) -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "codex_autoswitch" / "gui" / "web" / filename
        if bundled.is_file():
            return bundled
    return Path(__file__).resolve().parent / "web" / filename


def _resolve_web_index() -> Path:
    return _resolve_web_asset("index.html")


def _ensure_ico_file() -> Optional[Path]:
    assets_dir = default_assets_dir()
    ico_path = assets_dir / "app_icon.ico"
    png_path = assets_dir / "app_icon.png"
    if not ico_path.is_file() or not png_path.is_file():
        try:
            _, ico_path = ensure_icon_assets(assets_dir)
        except Exception:
            return None
    return ico_path if ico_path.is_file() else None


def _set_window_on_top_safe(win: Any, enabled: bool) -> bool:
    """Thread-safe always-on-top toggle for WinForms/Edge WebView2 pywebview windows."""
    if win is None:
        return False
    flag = bool(enabled)
    if sys.platform == "win32":
        try:
            from webview.platforms import winforms as _wf  # type: ignore[import-not-found]

            form = _wf.BrowserView.instances.get(win.uid)
            if form is not None:
                hwnd = int(form.Handle.ToInt64())
                if hwnd:
                    HWND_TOPMOST = -1
                    HWND_NOTOPMOST = -2
                    SWP_NOSIZE = 0x0001
                    SWP_NOMOVE = 0x0002
                    SWP_NOACTIVATE = 0x0010
                    user32 = ctypes.WinDLL("user32", use_last_error=True)
                    user32.SetWindowPos.argtypes = [
                        ctypes.c_void_p,
                        ctypes.c_void_p,
                        ctypes.c_int,
                        ctypes.c_int,
                        ctypes.c_int,
                        ctypes.c_int,
                        ctypes.c_uint,
                    ]
                    user32.SetWindowPos.restype = ctypes.c_bool
                    if user32.SetWindowPos(
                        ctypes.c_void_p(hwnd),
                        ctypes.c_void_p(HWND_TOPMOST if flag else HWND_NOTOPMOST),
                        0,
                        0,
                        0,
                        0,
                        SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE,
                    ):
                        return True
        except Exception:
            pass
    try:
        win.on_top = flag
        return True
    except Exception:
        return False


class TotpHelperApi:
    """Isolated pure-memory pywebview JS API for the always-on-top 2FA helper window.

    All internal attributes start with `_` so pywebview never introspects them.
    Zero credentials are persisted to disk or logged.
    """

    def __init__(
        self,
        session: TotpHelperSession,
        *,
        get_theme_fn: Callable[[], str],
        get_account_count_fn: Callable[[], Optional[int]],
        sync_cockpit_fn: Callable[[], Optional[int]],
        set_on_top_fn: Callable[[bool], bool],
    ) -> None:
        self._session = session
        self._get_theme = get_theme_fn
        self._get_account_count = get_account_count_fn
        self._sync_cockpit = sync_cockpit_fn
        self._set_on_top = set_on_top_fn
        self._on_top = True
        self._any_marked_done = False

    def get_init_state(self) -> dict[str, Any]:
        try:
            return {
                "ok": True,
                "data": {
                    "theme": self._get_theme(),
                    "on_top": bool(self._on_top),
                    "items": self._session.list_items(),
                    "cockpit_account_count": self._get_account_count(),
                },
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def load_queue(self, raw_text: str, append: bool = False) -> dict[str, Any]:
        try:
            data = self._session.load_queue(raw_text, append=bool(append))
            return {"ok": True, "data": data}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_totp(self, index: int) -> dict[str, Any]:
        try:
            data = self._session.get_totp(int(index))
            return {"ok": True, "data": data}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def copy_field(self, index: int, field: str) -> dict[str, Any]:
        try:
            data = self._session.copy_field(int(index), str(field))
            return {"ok": True, "data": data}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def mark_done(self, index: int, done: bool = True) -> dict[str, Any]:
        try:
            data = self._session.mark_done(int(index), bool(done), clear_sensitive_clipboard=True)
            if done:
                self._any_marked_done = True
            return {"ok": True, "data": data}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def clear_all(self, clear_clipboard: bool = True) -> dict[str, Any]:
        try:
            data = self._session.clear_all(clear_clipboard=bool(clear_clipboard))
            return {"ok": True, "data": data}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_on_top(self, enabled: bool = True) -> dict[str, Any]:
        try:
            flag = bool(enabled)
            ok = bool(self._set_on_top(flag))
            if ok:
                self._on_top = flag
            return {"ok": True, "data": {"on_top": bool(self._on_top)}}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def sync_cockpit_now(self) -> dict[str, Any]:
        try:
            count = self._sync_cockpit()
            return {"ok": True, "data": {"account_count": count}}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


class DesktopAppHost:
    """Coordinates pywebview Window, AppBackend, 2FA helper window, and pystray System Tray."""

    def __init__(
        self,
        config_path: Optional[Union[Path, str]] = None,
        *,
        debug: bool = False,
    ) -> None:
        if config_path:
            self.config_path = Path(config_path)
        else:
            self.config_path = _default_runtime_dir() / "config.json"
        self.debug = bool(debug)
        self.backend = AppBackend(config_path=self.config_path, auto_start_sync=False)
        self.logger = logging.getLogger("codex_autoswitch")

        self.window: Any = None
        self.tray_icon: Any = None
        self._quitting = threading.Event()
        self._tray_lock = threading.Lock()
        self._last_tray_state: Optional[tuple[bool, bool]] = None

        # Pure-memory always-on-top 2FA helper window state
        self._totp_lock = threading.Lock()
        self._totp_window: Any = None
        self._totp_session = TotpHelperSession()
        self._totp_api: Optional[TotpHelperApi] = None

    def _show_window(self, *_args: Any) -> None:
        win = self.window
        if win is None:
            return
        try:
            win.show()
        except Exception:
            pass
        try:
            win.restore()
        except Exception:
            pass

    def _get_cockpit_account_count(self) -> Optional[int]:
        try:
            snap_res = self.backend.get_snapshot()
            if snap_res.get("ok") and isinstance(snap_res.get("data"), dict):
                pool = snap_res["data"].get("pool") or {}
                if "total_count" in pool:
                    return int(pool["total_count"])
        except Exception:
            pass
        return None

    def _sync_cockpit_from_helper(self) -> Optional[int]:
        res = self.backend.sync_now()
        if res.get("ok") and isinstance(res.get("data"), dict):
            pool = res["data"].get("pool") or {}
            if "total_count" in pool:
                return int(pool["total_count"])
        return self._get_cockpit_account_count()

    def _on_totp_window_closed(self) -> None:
        should_sync = False
        with self._totp_lock:
            api = self._totp_api
            should_sync = bool(api is not None and api._any_marked_done)
            self._totp_window = None
            self._totp_api = None
        # Wipe all in-memory passwords/TOTP secrets & sensitive clipboard immediately
        try:
            self._totp_session.clear_all(clear_clipboard=True)
        except Exception:
            pass
        if should_sync and not self._quitting.is_set():
            threading.Thread(
                target=self.backend.sync_now,
                name="totp-helper-close-sync",
                daemon=True,
            ).start()

    def _open_totp_helper(self, *_args: Any) -> None:
        import webview

        with self._totp_lock:
            existing = self._totp_window
        if existing is not None:
            try:
                existing.show()
            except Exception:
                pass
            try:
                existing.restore()
            except Exception:
                pass
            _set_window_on_top_safe(existing, True)
            return

        helper_html = _resolve_web_asset("totp_helper.html")
        if not helper_html.is_file():
            raise FileNotFoundError(f"2FA 录入助手页面不存在: {helper_html}")

        cfg = self.backend.get_config_copy()
        bg_color = "#F6F8FB" if cfg.ui_theme == "light" else "#0B0F17"

        def _toggle_top(flag: bool) -> bool:
            with self._totp_lock:
                w = self._totp_window
            return _set_window_on_top_safe(w, flag)

        api = TotpHelperApi(
            self._totp_session,
            get_theme_fn=lambda: self.backend.get_config_copy().ui_theme,
            get_account_count_fn=self._get_cockpit_account_count,
            sync_cockpit_fn=self._sync_cockpit_from_helper,
            set_on_top_fn=_toggle_top,
        )

        win = webview.create_window(
            title="2FA 置顶录入助手 · Codex",
            url=str(helper_html),
            js_api=api,
            width=420,
            height=660,
            min_size=(360, 520),
            resizable=True,
            on_top=True,
            background_color=bg_color,
        )
        if win is None:
            raise RuntimeError("创建 2FA 置顶录入助手窗口失败")

        with self._totp_lock:
            self._totp_window = win
            self._totp_api = api
        win.events.closed += self._on_totp_window_closed

    def _open_totp_helper_from_tray(self, *_args: Any) -> None:
        threading.Thread(
            target=self._open_totp_helper,
            name="tray-open-totp-helper",
            daemon=True,
        ).start()

    def _toggle_watcher_from_tray(self, *_args: Any) -> None:
        def _worker() -> None:
            if self.backend.is_watcher_running():
                self.backend.stop_watcher()
            else:
                self.backend.start_watcher(dry_run=False)

        threading.Thread(target=_worker, name="tray-toggle-watcher", daemon=True).start()

    def _sync_from_tray(self, *_args: Any) -> None:
        threading.Thread(target=self.backend.sync_now, name="tray-sync-now", daemon=True).start()

    def _quit_app(self, *_args: Any) -> None:
        if self._quitting.is_set():
            return
        self._quitting.set()
        self.logger.info("Shutting down Codex AutoSwitch Desktop App...")

        try:
            self._totp_session.clear_all(clear_clipboard=True)
        except Exception:
            pass

        with self._totp_lock:
            totp_win = self._totp_window
            self._totp_window = None
            self._totp_api = None
        if totp_win is not None:
            try:
                totp_win.destroy()
            except Exception:
                pass

        try:
            self.backend.shutdown()
        except Exception:
            pass

        with self._tray_lock:
            icon = self.tray_icon
            self.tray_icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass

        win = self.window
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def _on_window_closing(self) -> Optional[bool]:
        if self._quitting.is_set():
            return True

        cfg = self.backend.get_config_copy()
        if cfg.minimize_to_tray and self.tray_icon is not None:
            try:
                self.window.hide()
            except Exception:
                pass
            return False

        self._quit_app()
        return True

    def _on_window_closed(self) -> None:
        if not self._quitting.is_set():
            self._quit_app()

    def _on_backend_state_change(self, snapshot: dict[str, Any]) -> None:
        watcher = snapshot.get("watcher") or {}
        running = bool(watcher.get("running", False))
        dry_run = bool(watcher.get("dry_run", False))
        new_state = (running, dry_run)

        with self._tray_lock:
            icon = self.tray_icon
            if icon is None or new_state == self._last_tray_state:
                return
            self._last_tray_state = new_state

        try:
            icon.icon = create_tray_icon(watcher_running=running, dry_run=dry_run, size=64)
            if running:
                icon.title = (
                    "Codex 自动切号助手 · 演练守护中"
                    if dry_run
                    else "Codex 自动切号助手 · 自动守护中"
                )
            else:
                icon.title = "Codex 自动切号助手 · 待机"
            icon.update_menu()
        except Exception:
            pass

    def _start_tray(self) -> None:
        try:
            import pystray
        except Exception as exc:
            self.logger.warning("pystray unavailable; system tray disabled: %s", exc)
            return

        def _watcher_label(_item: Any) -> str:
            return "停止自动守护" if self.backend.is_watcher_running() else "启动自动守护"

        menu = pystray.Menu(
            pystray.MenuItem("打开主界面", self._show_window, default=True),
            pystray.MenuItem("2FA 置顶录入助手", self._open_totp_helper_from_tray),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(_watcher_label, self._toggle_watcher_from_tray),
            pystray.MenuItem("立即同步 Cockpit", self._sync_from_tray),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出程序", self._quit_app),
        )
        icon = pystray.Icon(
            name="codex_autoswitch",
            icon=create_tray_icon(watcher_running=False, dry_run=False, size=64),
            title="Codex 自动切号助手",
            menu=menu,
        )
        with self._tray_lock:
            self.tray_icon = icon
            self._last_tray_state = (False, False)

        try:
            icon.run_detached()
        except Exception as exc:
            self.logger.warning("Failed to start system tray icon: %s", exc)
            with self._tray_lock:
                self.tray_icon = None

    def _on_webview_started(self) -> None:
        self._start_tray()
        self.backend.start_background_sync()

    def run(self) -> int:
        import webview

        _set_windows_app_id()
        ico_path = _ensure_ico_file()
        web_index = _resolve_web_index()
        if not web_index.is_file():
            raise FileNotFoundError(f"Desktop UI entrypoint not found: {web_index}")

        cfg = self.backend.get_config_copy()
        bg_color = "#F6F8FB" if cfg.ui_theme == "light" else "#0B0F17"

        window = webview.create_window(
            title="Codex 自动切号助手",
            url=str(web_index),
            js_api=self.backend,
            width=1180,
            height=780,
            min_size=(940, 620),
            resizable=True,
            background_color=bg_color,
        )
        if window is None:
            raise RuntimeError("Failed to create pywebview window")

        self.window = window
        self.backend.attach_window(
            window,
            on_state_change=self._on_backend_state_change,
            on_open_totp_helper=self._open_totp_helper,
        )
        window.events.closing += self._on_window_closing
        window.events.closed += self._on_window_closed

        start_kwargs: dict[str, Any] = {
            "func": self._on_webview_started,
            "gui": "edgechromium",
            "debug": self.debug,
        }
        if ico_path is not None:
            start_kwargs["icon"] = str(ico_path)

        try:
            webview.start(**start_kwargs)
        finally:
            self._quit_app()

        return 0


def run_desktop_app(
    config_path: Optional[Union[Path, str]] = None,
    *,
    debug: bool = False,
) -> int:
    """Launch the Codex AutoSwitch Windows Desktop Application."""
    host = DesktopAppHost(config_path=config_path, debug=debug)
    return host.run()
