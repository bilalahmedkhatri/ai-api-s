"""Publish exactly one JSON article using multi-app automation credentials."""

import argparse
import json
from pathlib import Path

import httpx
from app.versions.blog_v1_1.config import APP_KEYS
from scripts.blog_v11_flow import load_article

from .auth import load_key, save_key
from .client import open_client, reply
from .publisher import publish


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--payload", type=Path)
    group.add_argument("--list-creators", choices=APP_KEYS)
    group.add_argument("--store-key", type=Path, help="Save a key to a NEW encrypted Windows file")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--receipt-dir", type=Path, default=Path(__file__).parent / ".receipts")
    args = parser.parse_args()
    try:
        if args.store_key:
            save_key(args.store_key)
            print("Encrypted automation key stored. No article was sent.")
            return 0
        if args.dry_run:
            if args.payload is None:
                parser.error("--dry-run requires --payload")
            app, post_id, body, files = load_article(args.payload)
            print(json.dumps({"valid": True, "app_key": app, "post_id": post_id,
                              "status": body.get("status", "preserve" if post_id else "draft"),
                              "upload_count": len(files)}))
            return 0
        with open_client(args.base_url, load_key(args.key_file)) as client:
            if args.list_creators:
                print(json.dumps(reply(client.get(f"apps/{args.list_creators}/creators")), indent=2))
            else:
                result = publish(client, args.payload, args.receipt_dir)
                post = result["post"]
                print(json.dumps({"id": post["id"], "status": post["status"], "version": post["version"],
                                  "creator_id": post.get("creator_id"), "verified": result.get("verified", False),
                                  "already_processed": result.get("already_processed", False),
                                  "audit_recorded": result.get("audit_recorded"), "receipt": result["receipt"]}))
        return 0
    except (ValueError, OSError, httpx.HTTPError) as error:
        print(json.dumps({"error": str(error), "hint": "Do not repeat an uncertain write; check the article and receipt."}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
