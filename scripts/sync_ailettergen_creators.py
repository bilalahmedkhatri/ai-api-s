"""Explicit AILetterGen profile consolidation; dry-run unless --apply is passed."""

import argparse
import asyncio
import json

import sqlalchemy as sa
from app.blog.content import safe_url, slug_base
from app.versions.blog_v1_1.config import load_registry
from app.versions.blog_v1_1.creator_migrate import creators_table, fingerprint, verify_schema
from app.versions.blog_v1_1.database import session_for_app

BIO = (
    "Alexender John writes about cover letters, job applications, and professional communication. "
    "His articles explain how to organize ideas, describe transferable skills, and tailor applications to different roles. "
    "Through AILetterGen, he offers practical writing guidance focused on clarity, honest presentation, "
    "and helping readers express their strengths with confidence throughout their search."
)


async def run(apply=False):
    assert len(BIO.split()) == 50
    async with session_for_app(load_registry(), "ailettergen") as db:
        await db.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
        await db.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext('ai-gateway-blog-schema'))"))
        await db.execute(sa.text("LOCK TABLE public.creators, public.blog_posts IN SHARE ROW EXCLUSIVE MODE"))
        connection = await db.connection()
        await connection.run_sync(verify_schema)
        before = await connection.run_sync(fingerprint)
        table = creators_table("public")
        result = []
        for name in ("Ashaaz Ahmed", "Bidz Pak"):
            source = (await db.execute(sa.text(
                "SELECT author_name,author_designation,author_description,author_avatar_url FROM public.blog_posts "
                "WHERE lower(trim(author_name))=lower(:name) ORDER BY updated_at DESC,id DESC LIMIT 1"
            ), {"name": name})).mappings().one()
            rows = (await db.execute(sa.select(table).where(sa.func.lower(table.c.name) == name.lower()))).mappings().all()
            if len(rows) > 1:
                raise ValueError("Duplicate creator names need manual reconciliation.")
            if rows:
                creator_id = rows[0]["id"]
            else:
                creator_id = (await db.execute(table.insert().values(
                    slug=slug_base(name), name=source["author_name"], role=source["author_designation"],
                    bio=source["author_description"], avatar=safe_url(source["author_avatar_url"])
                ).returning(table.c.id))).scalar_one()
            changed = await db.execute(sa.text(
                "UPDATE public.blog_posts SET creator_id=:cid WHERE lower(trim(author_name))=lower(:name) "
                "AND creator_id IS NULL"
            ), {"cid": creator_id, "name": name})
            result.append({"id": creator_id, "name": name, "linked_posts": changed.rowcount})
        alex = (await db.execute(sa.select(table).where(table.c.id == 1))).mappings().one()
        assert alex["name"] == "Alexender John"
        await db.execute(table.update().where(table.c.id == 1).values(bio=BIO, updated_at=sa.func.now()))
        await db.execute(sa.text(
            "UPDATE public.blog_posts SET creator_id=1 WHERE author_name='Alexender John' AND creator_id IS NULL"
        ))
        after = await connection.run_sync(fingerprint)
        assert before == after, "Post snapshots/content changed unexpectedly"
        if apply:
            await db.commit()
        else:
            await db.rollback()
        return {"applied": apply, "profiles": result, "alex_bio_words": len(BIO.split()),
                "post_snapshots_preserved": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(run(args.apply))))
    except Exception as error:
        print(json.dumps({"error_type": type(error).__name__, "message": "No profile changes committed."}))
        raise SystemExit(1) from None
