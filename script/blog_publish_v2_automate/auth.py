"""Long-lived, revocable automation keys; never dashboard session cookies."""

import base64
import getpass
import os
import re
from pathlib import Path


def save_key(path: Path, key: str | None = None):
    # Reuse the tested Windows DPAPI helper, without invoking the V1 CLI.
    from scripts.test_blog_v11_post import dpapi

    secret = key or getpass.getpass("Automation API key (hidden): ").strip()
    if not re.fullmatch(r"gw_live_[A-Za-z0-9_-]{1,256}", secret):
        raise ValueError("Provide an issued automation API key, not a dashboard cookie.")
    protected = base64.b64encode(dpapi(secret.encode(), decrypt=False)).decode("ascii")
    with path.open("x", encoding="utf-8") as handle:
        handle.write("DPAPI1:" + protected)


def load_key(path: Path | None = None):
    secret = os.getenv("BLOG_AUTOMATION_KEY", "").strip()
    if not secret and path:
        from scripts.test_blog_v11_post import dpapi

        stored = path.read_text(encoding="utf-8").strip()
        if not stored.startswith("DPAPI1:"):
            raise ValueError("Expected a DPAPI1 key file. Use --store-key.")
        try:
            secret = dpapi(base64.b64decode(stored[7:], validate=True), decrypt=True).decode()
        except (ValueError, OSError, UnicodeError):
            raise ValueError("Cannot decrypt key for this Windows user. Store a new key file.") from None
    if not re.fullmatch(r"gw_live_[A-Za-z0-9_-]{1,256}", secret):
        raise ValueError("Set BLOG_AUTOMATION_KEY or supply an encrypted --key-file.")
    return secret
