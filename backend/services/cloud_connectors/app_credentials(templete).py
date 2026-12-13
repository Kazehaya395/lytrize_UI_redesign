"""Developer-configured OAuth app identifiers for Lytrize cloud connectors.

End users NEVER see or enter API keys or Client IDs — they only click
"Sign in with Google" or "Sign in with Microsoft".

As the Lytrize developer, paste your one-time public app identifiers below
before building the Linux .deb / Windows installer, OR set the matching
environment variables during local development:

  - LYTRIZE_GOOGLE_CLIENT_ID
  - LYTRIZE_GOOGLE_CLIENT_SECRET
  - LYTRIZE_GOOGLE_PICKER_API_KEY
  - LYTRIZE_MS_CLIENT_ID
"""

from __future__ import annotations

import os

# ---------------------------------------------------------------------------
# Google Cloud (Desktop App OAuth Client + Picker API Key)
# ---------------------------------------------------------------------------
# Paste your one-time Google Cloud Desktop OAuth credentials here before
# packaging Lytrize, or supply them via environment variables during dev.
DEFAULT_GOOGLE_CLIENT_ID: str = ""
DEFAULT_GOOGLE_CLIENT_SECRET: str = ""
DEFAULT_GOOGLE_PICKER_API_KEY: str = ""

# ---------------------------------------------------------------------------
# Microsoft Entra ID (Public Client / PKCE — no secret used)
# ---------------------------------------------------------------------------
# Paste your one-time Microsoft Entra Application (Client) ID here (Phase 2).
DEFAULT_MS_CLIENT_ID: str = ""


def get_google_client_id() -> str:
    """Return google client id."""
    return (os.environ.get("LYTRIZE_GOOGLE_CLIENT_ID") or DEFAULT_GOOGLE_CLIENT_ID).strip()


def get_google_client_secret() -> str:
    """Return google client secret."""
    return (os.environ.get("LYTRIZE_GOOGLE_CLIENT_SECRET") or DEFAULT_GOOGLE_CLIENT_SECRET).strip()


def get_google_picker_api_key() -> str:
    """Return google picker api key."""
    return (os.environ.get("LYTRIZE_GOOGLE_PICKER_API_KEY") or DEFAULT_GOOGLE_PICKER_API_KEY).strip()


def get_google_app_id() -> str:
    """Derive the numeric Google Cloud project number from the OAuth Client ID.

    Google OAuth Client IDs have the form ``<project_number>-<hash>.apps.googleusercontent.com``.
    Google Picker uses ``setAppId(<project_number>)`` so files selected under
    the non-sensitive ``drive.file`` scope are granted to this OAuth app.
    """
    cid = get_google_client_id()
    if "-" in cid:
        prefix = cid.split("-", 1)[0].strip()
        if prefix.isdigit():
            return prefix
    return ""


def get_ms_client_id() -> str:
    """Return ms client id."""
    return (os.environ.get("LYTRIZE_MS_CLIENT_ID") or DEFAULT_MS_CLIENT_ID).strip()


def is_google_configured() -> bool:
    """Return whether google configured."""
    return bool(get_google_client_id() and get_google_picker_api_key())


def is_microsoft_configured() -> bool:
    """Return whether microsoft configured."""
    return bool(get_ms_client_id())
