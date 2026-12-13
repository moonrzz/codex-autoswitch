"""Windows Desktop GUI package for codex_autoswitch (pywebview WebView2 + pystray)."""

from .bridge import AppBackend, RingBufferLogHandler

__all__ = ["AppBackend", "RingBufferLogHandler"]
