"""Windows Desktop Application host (pywebview Edge WebView2 + pystray System Tray)."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from pathlib import Path
from typing import Any, Optional, Union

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


def _resolve_web_index() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "codex_autoswitch" / "gui" / "web" / "index.html"
        if bundled.is_file():
            return bundled
    return Path(__file__).resolve().parent / "web" / "index.html"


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


class DesktopAppHost:
    """Coordinates pywebview Window, AppBackend, and pystray System Tray."""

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
        self.backend.attach_window(window, on_state_change=self._on_backend_state_change)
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
