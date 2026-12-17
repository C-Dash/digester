"""
Persistent user settings (QSettings)

Application-wide preferences that outlive a batch. Kept in the GUI layer:
core code (Digester, services, validator) only ever receives plain values, so
it stays free of Qt.
"""

from typing import Optional

from PySide6.QtCore import QSettings

_ORG = "CDASH"
_APP = "CDASH Presort Digester"
_KEY_API_BASE = "remote/api_base"


def _settings() -> QSettings:
    return QSettings(_ORG, _APP)


def get_api_base() -> Optional[str]:
    """The saved Omeka S API root, or None if the user has never chosen one."""
    value = _settings().value(_KEY_API_BASE)
    return str(value) if value else None


def set_api_base(url: str) -> None:
    """Remember the Omeka S API root as the default for future batches."""
    s = _settings()
    s.setValue(_KEY_API_BASE, url)
    s.sync()
