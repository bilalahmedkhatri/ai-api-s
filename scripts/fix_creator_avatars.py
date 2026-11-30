"""One-off: replace relative creator avatars with public B2 URLs.

Only rows whose `creators.avatar` starts with "/" are touched. Each image is
validated, uploaded to the blog B2 bucket using the existing key convention
(blogs/authors/<id>/<sha256>.<ext>), then the row is updated to the public URL.

Run from D:\\AIModels_SearchAPIS with the backend venv:

    .venv\\Scripts\\python.exe scripts\\fix_creator_avatars.py --files "D:\\bondgame\\public\\teams"
    .venv\\Scripts\\python.exe scripts\\fix_creator_avatars.py --files "D:\\bondgame\\public\\teams" --apply

Default is a dry run (no upload, no DB write).
"""

import argparse
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from sqlalchemy import text

from app.blog import media
from app.blog.config import load_registry
from app.blog.database import session_for_app
from app.blog.storage import storage_configuration

MAX_BYTES = 2 * 1024 * 1024
EXT_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _mime_for(name: str) -> str:
    mime = EXT_MIME.get(Path(name).suffix.lower())
    if mime is None:
        raise ValueError(f"Unsupported image extension: {name}")
    return mime


async def _load_image(origin: str, rel: str, local_dir: Path):
    name = rel.rsplit("/", 1)[-1]
    mime = _mime_for(name)
    local = local_dir / name
    if local.is_file():
        data, source = local.read_bytes(), f"file:{local}"
    else:
        if not origin:
            raise ValueError(f"{name}: not in folder and no public origin to fetch from")
        url = origin.rstrip("/") + "/" + rel.lstrip("/")
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
            data = response.content
        source = f"http:{url}"
    if not data:
        raise ValueError(f"{name}: empty file")
    if len(data) > MAX_BYTES:
        raise ValueError(f"{name}: {len(data)} bytes exceeds {MAX_BYTES}")
    if not media.signature(data[:32], mime):
        raise ValueError(f"{name}: content is not valid {mime}")
    return data, mime, source


async def _validate(data: bytes, mime: str) -> None:
    fd, path = tempfile.mkstemp(prefix="creator-avatar-", suffix="." + media.FORMATS[mime][0])
    try:
        os.close(fd)
        Path(path).write_bytes(data)
        await media.probe(path, mime)
    finally:
        with suppress(OSError):
            os.unlink(path)


def _origin(value: str | None) -> str:
    if not value:
        return ""
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


async def run(args) -> int:
    registry = load_registry()
    target = registry.for_app(args.app)
    storage = storage_configuration()
    origin = args.public_origin or _origin(target.public_blog_url)
    local_dir = Path(args.files)
    if not local_dir.is_dir():
        raise SystemExit(f"Files folder not found: {local_dir}")

    rows = []
    results = []
    async with session_for_app(registry, args.app) as session:
        rows = (
            await session.execute(
                text("SELECT id, slug, avatar FROM creators WHERE avatar LIKE '/%' ORDER BY id")
            )
        ).mappings().all()
        if not rows:
            print("No relative creator avatars found. Nothing to do.")
            return 0

        async with storage.client() as client:
            for row in rows:
                rel = row["avatar"]
                data, mime, source = await _load_image(origin, rel, local_dir)
                await _validate(data, mime)
                ext = media.FORMATS[mime][0]
                key = f"blogs/authors/{row['id']}/{hashlib.sha256(data).hexdigest()}.{ext}"
                url = storage.url(key)
                result = {
                    "id": row["id"],
                    "slug": row["slug"],
                    "before": rel,
                    "after": url,
                    "source": source,
                    "bytes": len(data),
                    "key": key,
                }
                if args.apply:
                    await client.put_object(
                        Bucket=storage.bucket,
                        Key=key,
                        Body=data,
                        ContentLength=len(data),
                        ContentType=mime,
                        CacheControl="public, max-age=31536000, immutable",
                    )
                    await session.execute(
                        text(
                            "UPDATE creators SET avatar=:url, updated_at=CURRENT_TIMESTAMP "
                            "WHERE id=:id AND avatar LIKE '/%'"
                        ),
                        {"url": url, "id": row["id"]},
                    )
                results.append(result)
            if args.apply:
                await session.commit()

    if args.apply:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            for result in results:
                response = await client.head(result["after"])
                result["verify_status"] = response.status_code

    print(f"{'id':>3}  {'slug':<20} {'status':<8} before -> after")
    for result in results:
        status = "ok" if result.get("verify_status") in (200, 206) else (
            "dry-run" if not args.apply else f"HTTP {result.get('verify_status')}"
        )
        print(f"{result['id']:>3}  {result['slug']:<20} {status:<8} {result['before']} -> {result['after']}")
    print(json.dumps(results, indent=2))
    if not args.apply:
        print("\nDRY RUN: no upload, no DB write. Re-run with --apply to commit.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", default="bondsgame", help="Blog app key (default: bondsgame)")
    parser.add_argument("--files", required=True, help="Folder with team avatar images")
    parser.add_argument("--public-origin", default=None, help="Override public site origin")
    parser.add_argument("--apply", action="store_true", help="Upload to B2 and update the DB")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
