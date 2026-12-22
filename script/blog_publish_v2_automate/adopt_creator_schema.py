"""Explicit marker-only adoption of pre-existing creator schemas; default read-only."""

import argparse
import asyncio
import hashlib
import json

import sqlalchemy as sa
from app.versions.blog_v1_1.config import load_registry
from app.versions.blog_v1_1.database import session_for_app
from app.versions.blog_v1_1.migrate import current_revision
from app.versions.blog_v1_1.migrate import verify_schema as verify_details
from app.versions.blog_v1_1.schema import metadata

TARGETS = ("azeemlab", "e_sahulat", "genzee_video")
TABLES = ("blog_posts", "blog_categories", "blog_assets", "creators")


def fingerprints(connection):
    result = {}
    for table in TABLES:
        rows = connection.execute(sa.text(f"SELECT to_jsonb(t) FROM public.{table} t ORDER BY id")).scalars().all()
        result[table] = {"count": len(rows), "sha256": hashlib.sha256(
            json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}
    return result


def validate(connection):
    if connection.dialect.name != "postgresql":
        raise ValueError("This adoption tool requires PostgreSQL.")
    revision = current_revision(connection)
    if revision not in {"blog_0003", "blog_0004"}:
        raise ValueError("Unexpected schema revision; adoption refused.")
    verify_details(connection)
    inspector = sa.inspect(connection)
    for table in metadata.sorted_tables:
        columns = {c["name"]: c for c in inspector.get_columns(table.name, schema="public")}
        if not set(table.c.keys()) <= columns.keys():
            raise ValueError("Required V1.1 columns are missing.")
        for column in table.c:
            if not isinstance(columns[column.name]["type"], column.type._type_affinity):
                raise ValueError("Required V1.1 column types are incompatible.")
    post_columns = {c["name"]: c for c in inspector.get_columns("blog_posts", schema="public")}
    if ("creator_id" not in post_columns or not isinstance(post_columns["creator_id"]["type"], sa.Integer)
            or not post_columns["creator_id"]["nullable"]):
        raise ValueError("Expected a nullable integer creator_id.")
    creators = {c["name"]: c for c in inspector.get_columns("creators", schema="public")}
    if not {"id", "slug", "name", "role", "department", "bio", "avatar"} <= creators.keys():
        raise ValueError("Creator columns are incompatible.")
    if not isinstance(creators["id"]["type"], sa.Integer):
        raise ValueError("Creator ID must be integer.")
    if inspector.get_pk_constraint("creators", schema="public")["constrained_columns"] != ["id"]:
        raise ValueError("Creator primary key is incompatible.")
    fks = inspector.get_foreign_keys("blog_posts", schema="public")
    fk = next((f for f in fks if f["constrained_columns"] == ["creator_id"]), None)
    if (not fk or fk["referred_table"] != "creators" or fk["referred_schema"] not in {None, "public"}
            or fk["referred_columns"] != ["id"]
            or fk.get("options", {}).get("ondelete") not in {None, "SET NULL", "RESTRICT", "NO ACTION"}):
        raise ValueError("Missing or destructive creator FK; adoption refused.")
    invalid = connection.execute(sa.text(
        "SELECT count(*) FROM public.blog_posts p LEFT JOIN public.creators c ON c.id=p.creator_id "
        "WHERE p.creator_id IS NOT NULL AND c.id IS NULL"
    )).scalar_one()
    bad_profiles = connection.execute(sa.text(
        "SELECT count(*) FROM public.creators WHERE name IS NULL OR trim(name)='' OR role IS NULL OR trim(role)=''"
    )).scalar_one()
    if invalid or bad_profiles:
        raise ValueError("Invalid creator references or profiles found.")
    # Preserve the entire existing schema/constraints; only the marker may change.
    schema_rows = connection.execute(sa.text(
        "SELECT table_name,column_name,data_type,is_nullable,column_default FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name IN ('blog_posts','blog_assets','blog_categories','creators') "
        "ORDER BY table_name,ordinal_position"
    )).mappings().all()
    constraint_rows = connection.execute(sa.text(
        "SELECT c.relname,k.conname,pg_get_constraintdef(k.oid) AS definition,k.convalidated "
        "FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relname IN ('blog_posts','blog_assets','blog_categories','creators') "
        "ORDER BY c.relname,k.conname"
    )).mappings().all()
    if any(not c["convalidated"] for c in constraint_rows):
        raise ValueError("Unvalidated existing constraints found.")
    return {"revision": revision, "creator_fk_ondelete": fk.get("options", {}).get("ondelete", "NO ACTION"),
            "schema_sha256": hashlib.sha256(json.dumps(
                [list(map(dict, schema_rows)), list(map(dict, constraint_rows))], sort_keys=True, default=str
            ).encode()).hexdigest()}


async def run_target(key, apply=False):
    if key not in TARGETS:
        raise ValueError("App is outside this explicit adoption scope.")
    async with asyncio.timeout(120):
        async with session_for_app(load_registry(), key) as db:
            if apply:
                await db.execute(sa.text("SET LOCAL lock_timeout='5s'"))
                await db.execute(sa.text("SET LOCAL statement_timeout='30s'"))
                await db.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext('ai-gateway-blog-schema'))"))
                await db.execute(sa.text(
                    "LOCK TABLE public.blog_posts,public.blog_assets,public.blog_categories,public.creators,"
                    "public.blog_schema_version IN SHARE ROW EXCLUSIVE MODE"))
            else:
                await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            conn = await db.connection()
            before = await conn.run_sync(validate)
            data_before = await conn.run_sync(fingerprints)
            if apply and before["revision"] == "blog_0003":
                result = await db.execute(sa.text(
                    "UPDATE public.blog_schema_version SET version_num='blog_0004' WHERE version_num='blog_0003'"))
                if result.rowcount != 1:
                    raise ValueError("Unexpected version inventory; transaction rolled back.")
            after = await conn.run_sync(validate)
            data_after = await conn.run_sync(fingerprints)
            if before["schema_sha256"] != after["schema_sha256"] or data_before != data_after:
                raise ValueError("Existing schema/data changed; transaction rolled back.")
            if apply:
                await db.commit()
            return {"app": key, "applied": apply, "before_revision": before["revision"],
                    "after_revision": after["revision"], "creator_fk_ondelete": after["creator_fk_ondelete"],
                    "existing_schema_preserved": True, "existing_data_preserved": True, "fingerprints": data_after}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", choices=TARGETS, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(run_target(args.app, args.apply))))
        return 0
    except Exception as error:
        print(json.dumps({"app": args.app, "error_type": type(error).__name__,
                          "detail": "Adoption failed; no transaction committed."}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
