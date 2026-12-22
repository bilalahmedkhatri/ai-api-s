"""Add a missing creator to one configured blog DB (dry-run unless --apply)."""

import argparse
import asyncio
import json
import re
from urllib.parse import urlsplit

import sqlalchemy as sa

from app.blog.content import clean_text, slug_base
from app.versions.blog_v1_1.config import APP_KEYS, load_registry
from app.versions.blog_v1_1.creator_migrate import creators_table
from app.versions.blog_v1_1.migrate import current_revision
from app.versions.blog_v1_1.database import session_for_app


def creator_values(args):
    name = " ".join(clean_text(args.name, 160).split())
    slug = args.slug if args.slug is not None else slug_base(name)
    if not slug or len(slug) > 180 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
        raise ValueError("Provide a valid lowercase ASCII creator slug.")
    avatar = args.avatar
    if avatar:
        url = urlsplit(avatar)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or len(avatar) > 512 or re.search(r"\s", avatar)):
            raise ValueError("Avatar must be an approved HTTPS URL without credentials.")
    return {
        "name": name, "slug": slug, "role": clean_text(args.role, 160),
        "bio": clean_text(args.bio, 2000, empty=True) or None if args.bio is not None else None,
        "department": clean_text(args.department, 160, empty=True) or None
        if args.department is not None else None,
        "avatar": avatar,
    }


def verify_creator_target(connection):
    if connection.dialect.name != "postgresql" or current_revision(connection) != "blog_0004":
        raise ValueError("Creator management requires a PostgreSQL blog at blog_0004.")
    inspector = sa.inspect(connection)
    if not inspector.has_table("creators", schema="public"):
        raise ValueError("The configured blog is missing its creators table.")
    columns = {c["name"]: c["type"] for c in inspector.get_columns("creators", schema="public")}
    if not {"id", "slug", "name", "role", "bio", "department", "avatar"} <= columns.keys():
        raise ValueError("The configured creators table is missing required fields.")
    if (not isinstance(columns["id"], sa.Integer)
            or inspector.get_pk_constraint("creators", schema="public")["constrained_columns"] != ["id"]):
        raise ValueError("The configured creators table has an incompatible primary key.")


async def save_creator(db, table, values, apply):
    rows = (await db.execute(sa.select(table.c.id, table.c.name, table.c.slug).where(sa.or_(
        table.c.slug == values["slug"],
        sa.func.lower(sa.func.regexp_replace(sa.func.trim(table.c.name), r"\s+", " ", "g"))
        == sa.func.lower(values["name"]),
    )))).mappings().all()
    if len(rows) > 1:
        raise ValueError("Multiple matching creator records. Review them before saving.")
    result = {"slug": values["slug"], "creator_id": None, "action": "would_create"}
    if rows:
        row = rows[0]
        if " ".join(row["name"].split()).casefold() != values["name"].casefold():
            raise ValueError("The requested slug belongs to another creator.")
        return {"slug": row["slug"], "creator_id": row["id"], "action": "existing"}
    if apply:
        result["creator_id"] = (await db.execute(
            table.insert().values(**values).returning(table.c.id)
        )).scalar_one()
        result["action"] = "created"
    return result


async def run(args, values):
    async with session_for_app(load_registry(), args.app_key) as db:
        if not args.apply:
            await db.execute(sa.text("SET TRANSACTION READ ONLY"))
        else:
            await db.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
            await db.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext('ai-gateway-blog-schema'))"))
            await db.execute(sa.text("LOCK TABLE public.creators IN SHARE ROW EXCLUSIVE MODE"))
        conn = await db.connection()
        await conn.run_sync(verify_creator_target)
        result = await save_creator(db, creators_table("public"), values, args.apply)
        if args.apply:
            await db.commit()
        return {"app_key": args.app_key, "applied": result["action"] == "created", **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-key", choices=APP_KEYS, required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--role", required=True)
    parser.add_argument("--slug")
    parser.add_argument("--department")
    parser.add_argument("--bio")
    parser.add_argument("--avatar", help="Approved HTTPS avatar URL; no image is uploaded.")
    parser.add_argument("--apply", action="store_true", help="Commit a new creator if none exists.")
    args = parser.parse_args()
    try:
        values = creator_values(args)
    except ValueError:
        parser.error("Invalid creator fields. Check name, role, slug and avatar URL.")
    try:
        print(json.dumps(asyncio.run(run(args, values)), ensure_ascii=False))
    except ValueError as error:
        print(json.dumps({"error": str(error)}))
        return 1
    except Exception as error:
        print(json.dumps({"error": type(error).__name__, "hint": "Check the target DB and blog_0004 schema; reconnect and verify before retrying an uncertain commit."}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

