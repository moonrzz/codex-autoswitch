"""Plan B: Zero-proxy Codex Desktop auto-switch and native continuation."""

from .config import AppConfig, load_config, save_default_config
from .daemon import AutoSwitchDaemon, run_doctor
from .native_continue import ContinueResult, NativeContinuer, validate_thread_uuid

__version__ = "0.3.0"

__all__ = [
    "__version__",
    "AppConfig",
    "AutoSwitchDaemon",
    "ContinueResult",
    "NativeContinuer",
    "load_config",
    "run_doctor",
    "save_default_config",
    "validate_thread_uuid",
]
