"""Environment-variable fallback for Lytrize cloud connector credentials.

Used automatically when the developer-local ``app_credentials.py`` module is
not present (for example in clean open-source checkouts or CI environments).
"""

from __future__ import annotations

import os

DEFAULT_GOOGLE_CLIENT_ID: str = ""
DEFAULT_GOOGLE_CLIENT_SECRET: str = ""
DEFAULT_GOOGLE_PICKER_API_KEY: str = ""
DEFAULT_MS_CLIENT_ID: str = ""


def get_google_client_id() -> str:
    """Return Google OAuth client ID from environment."""
    return (os.environ.get("LYTRIZE_GOOGLE_CLIENT_ID") or DEFAULT_GOOGLE_CLIENT_ID).strip()


def get_google_client_secret() -> str:
    """Return Google OAuth client secret from environment."""
    return (os.environ.get("LYTRIZE_GOOGLE_CLIENT_SECRET") or DEFAULT_GOOGLE_CLIENT_SECRET).strip()


def get_google_picker_api_key() -> str:
    """Return Google Picker API key from environment."""
    return (os.environ.get("LYTRIZE_GOOGLE_PICKER_API_KEY") or DEFAULT_GOOGLE_PICKER_API_KEY).strip()


def get_google_app_id() -> str:
    """Derive the numeric Google Cloud project number from the OAuth Client ID."""
    cid = get_google_client_id()
    if "-" in cid:
        prefix = cid.split("-", 1)[0].strip()
        if prefix.isdigit():
            return prefix
    return ""


def get_ms_client_id() -> str:
    """Return Microsoft Entra client ID from environment."""
    return (os.environ.get("LYTRIZE_MS_CLIENT_ID") or DEFAULT_MS_CLIENT_ID).strip()


def is_google_configured() -> bool:
    """Return whether Google Drive credentials are configured."""
    return bool(get_google_client_id() and get_google_picker_api_key())


def is_microsoft_configured() -> bool:
    """Return whether Microsoft OneDrive/SharePoint credentials are configured."""
    return bool(get_ms_client_id())
