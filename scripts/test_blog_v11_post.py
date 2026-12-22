"""Create a post from one JSON file through the V1.1 dashboard blog API.

Example:
  uv run python scripts/test_blog_v11_post.py --store-token
  uv run python scripts/test_blog_v11_post.py --payload scripts/examples/blog_v11_post.example.json --dry-run
  uv run python scripts/test_blog_v11_post.py --payload scripts/examples/blog_v11_post.example.json

The JSON file includes app_key, optional post_id and uploads, and all post fields.
Use --list-creators ailettergen to list selectable profiles.
The encrypted token can only be opened by the same Windows user account.
"""

import argparse
import base64
import ctypes
import getpass
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.versions.blog_v1_1.config import APP_KEYS
from scripts.blog_v11_flow import load_article, run

# Paste a plain token here, then run this script to encrypt it in place with Windows DPAPI.
ENCRYPTED_TOKEN = "AQAAANCMnd8BFdERjHoAwE/Cl+sBAAAAGaqAqvWeO0yw/I0jjgGF6wAAAAACAAAAAAAQZgAAAAEAACAAAAC7DaQXlUhnHJimbqYY8V7dDf4kBQEu4YHQTT0QGwOelAAAAAAOgAAAAAIAACAAAAA9Jf1X9EGZLR3GWIlo65lCU39CGOu+jSmMh5MLvuXYEVAAAACeucQRZu4RZTm7yiEaGajzJOMCJFU8jCLG9I979D6DG+mrYusJK1tJGhQ/IxKJ5gM3O85MW40DzfgTjKiA4TQMaShdWaATcfswF3n4z6QdWkAAAAABeZGAQjc2pibQdFR0yoXruYo73dh3N115Eg9yZe3XW1dxuFXkWIqgQFlqhH36nGg26QECgY2W6JNckz9gDCKX"


class DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def dpapi(data: bytes, *, decrypt: bool) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Encrypted token storage requires Windows DPAPI.")
    source = ctypes.create_string_buffer(data)
    input_blob = DataBlob(len(data), ctypes.cast(source, ctypes.POINTER(ctypes.c_ubyte)))
    output_blob = DataBlob()
    crypt32 = ctypes.windll.crypt32
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    operation.argtypes = [ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.POINTER(DataBlob),
                          ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(DataBlob)]
    operation.restype = ctypes.c_int
    if not operation(ctypes.byref(input_blob), None, None, None, None, 0x01,
                     ctypes.byref(output_blob)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        local_free = ctypes.windll.kernel32.LocalFree
        local_free.argtypes = [ctypes.c_void_p]
        local_free.restype = ctypes.c_void_p
        local_free(output_blob.pbData)


def store_token(token: str | None = None) -> None:
    global ENCRYPTED_TOKEN
    token = (getpass.getpass("Paste dashboard session token (hidden): ") if token is None else token).strip()
    if not token:
        raise ValueError("A non-empty session token is required.")
    # Browser storage shows a Base64-encoded JSON string, while the API needs
    # the underlying bearer token. Accept either form at this prompt.
    try:
        decoded = json.loads(base64.b64decode(token, validate=True))
        if isinstance(decoded, str) and len(decoded) >= 40:
            token = decoded
    except (ValueError, UnicodeError):
        pass
    ciphertext = base64.b64encode(dpapi(token.encode("utf-8"), decrypt=False)).decode("ascii")
    script = Path(__file__)
    source = script.read_text(encoding="utf-8")
    updated, count = re.subn(
        r'^ENCRYPTED_TOKEN = [^\r\n]+$',
        f'ENCRYPTED_TOKEN = "{ciphertext}"',
        source,
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise RuntimeError("Could not locate the encrypted-token slot in this script.")
    script.write_text(updated, encoding="utf-8")
    ENCRYPTED_TOKEN = ciphertext
    print("Encrypted token saved in this script for the current Windows user.")


def session_token() -> str:
    token = os.getenv("BLOG_DASHBOARD_TOKEN", "").strip()
    if token:
        return token
    if ENCRYPTED_TOKEN:
        return dpapi(base64.b64decode(ENCRYPTED_TOKEN), decrypt=True).decode("utf-8")
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--origin", default=os.getenv("DASHBOARD_ORIGIN", "http://localhost:3002"))
    parser.add_argument("--payload", type=Path, help="JSON file with app_key and post fields")
    parser.add_argument("--dry-run", action="store_true", help="Validate and print; do not send")
    parser.add_argument("--store-token", action="store_true", help="Encrypt a token into this script")
    parser.add_argument("--list-creators", choices=APP_KEYS, help="Read available author profiles for one app")
    parser.add_argument("--timeout", type=float, default=120, help="API response timeout in seconds (default: 120)")
    args = parser.parse_args()
    if not 0 < args.timeout < float("inf"):
        parser.error("--timeout must be a positive finite number.")

    if args.store_token:
        store_token()
        return 0
    if ENCRYPTED_TOKEN and not ENCRYPTED_TOKEN.startswith("AQAAANCMnd8BFdERjHoAwE/Cl+s"):
        store_token(ENCRYPTED_TOKEN)
        if args.list_creators is None and args.payload is None:
            return 0
    if args.list_creators is None and args.payload is None:
        parser.error("--payload or --list-creators is required.")
    if args.list_creators and args.payload:
        parser.error("Use --payload or --list-creators, not both.")
    if args.dry_run:
        if not args.payload:
            parser.error("--dry-run requires --payload.")
        app, post_id, body, files = load_article(args.payload)
        print(json.dumps({"app": app, "operation": "update" if post_id else "create",
                          "post_id": post_id, "body": body, "local_images": list(files)}, indent=2))
        return 0
    parsed = urlsplit(args.base_url)
    if (
        parsed.scheme not in {"https", "http"} or not parsed.hostname
        or parsed.username or parsed.password or parsed.query or parsed.fragment
        or parsed.path not in {"", "/"}
        or (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1"})
    ):
        parser.error("Use an HTTPS backend origin, or HTTP localhost.")
    try:
        token = session_token()
    except (OSError, ValueError):
        parser.error("Stored token is invalid for this Windows account. Run --store-token again.")
    if not token:
        parser.error("Set BLOG_DASHBOARD_TOKEN or run --store-token first.")
    return run(args, token)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except httpx.TimeoutException as error:
        request = error.request
        print(json.dumps({"error": type(error).__name__,
                          "request": f"{request.method} {request.url.scheme}://{request.url.netloc.decode()}{request.url.path}",
                          "hint": "Backend response timed out. Check the local receipt before retrying a write; --timeout controls API response waits."}))
        raise SystemExit(1) from None
    except (ValueError, OSError, httpx.HTTPError) as error:
        print(json.dumps({"error": str(error), "hint": "Check the post and local receipt before retrying a write."}))
        raise SystemExit(1) from None
