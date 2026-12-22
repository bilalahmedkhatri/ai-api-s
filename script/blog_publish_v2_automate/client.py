"""Bounded API transport; no redirects or automatic retries for writes."""

from urllib.parse import urlsplit

import httpx
from app.blog_automation.policy import PREFIX


def backend_origin(value):
    parsed = urlsplit(value)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in {"", "/"} or parsed.scheme not in {"https", "http"}
            or (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"})):
        raise ValueError("Use an HTTPS backend origin, or HTTP loopback.")
    return value.rstrip("/")


def open_client(root, key):
    return httpx.Client(base_url=backend_origin(root) + PREFIX + "/", timeout=40,
                        follow_redirects=False, headers={"X-API-Key": key, "Accept": "application/json"})


def reply(response):
    try:
        data = response.json()
    except ValueError:
        raise ValueError(f"HTTP {response.status_code}: unexpected server response; verify any write before retrying.") from None
    if not response.is_success:
        detail = data.get("detail", "Request failed") if isinstance(data, dict) else "Request failed"
        raise ValueError(f"HTTP {response.status_code}: {detail}")
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON response object.")
    return data
