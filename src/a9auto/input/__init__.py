"""Safe Windows PC virtual gamepad input package (ViGEmBus, Focus Guard, Kill Switch, Spend Guard)."""

from .base import (
    DEFAULT_GAP_S,
    DEFAULT_HOLD_S,
    PC_ACTION_MAP,
    ActionSpec,
    DryRunBackend,
    InputBackend,
    InputBackendProtocol,
    RecordedInputEvent,
    resolve_pc_action,
)
from .guard import ForegroundWindowGuard
from .hotkey import VK_CODES, KillSwitch
from .spend_guard import SpendBlockedError, SpendGuard
from .vigem import (
    VIGEM_DOWNLOAD_URL,
    ViGEmGamepad,
    check_vigem_installed,
    check_vigem_status,
    get_vigem_setup_guidance,
    locate_vigem_installer,
)

__all__ = [
    "DEFAULT_HOLD_S",
    "DEFAULT_GAP_S",
    "PC_ACTION_MAP",
    "ActionSpec",
    "resolve_pc_action",
    "InputBackend",
    "InputBackendProtocol",
    "RecordedInputEvent",
    "DryRunBackend",
    "VIGEM_DOWNLOAD_URL",
    "ViGEmGamepad",
    "check_vigem_installed",
    "check_vigem_status",
    "locate_vigem_installer",
    "get_vigem_setup_guidance",
    "ForegroundWindowGuard",
    "VK_CODES",
    "KillSwitch",
    "SpendBlockedError",
    "SpendGuard",
]
