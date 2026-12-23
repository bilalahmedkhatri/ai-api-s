"""Explicit per-app creator migration. Never imported by startup or request handlers."""

import argparse
import asyncio
import hashlib
import json

import sqlalchemy as sa
from app.blog.content import clean_text, safe_url, slug_base
from app.blog.migrate import BlogMigrationError
from app.versions.blog_v1_1.config import APP_KEYS, load_registry
from app.versions.blog_v1_1.database import session_for_app
from app.versions.blog_v1_1.migrate import current_revision
from app.versions.blog_v1_1.migrate import verify_schema as verify_details

REVISION = "blog_0004"


def creators_table(schema=None):
    return sa.Table(
        "creators", sa.MetaData(),
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("slug", sa.String(180), nullable=False, unique=True),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("role", sa.String(160), nullable=False),
        sa.Column("department", sa.String(160)),
        sa.Column("bio", sa.Text),
        sa.Column("avatar", sa.Text),
        sa.Column("socials", sa.JSON, server_default=sa.text("'{}'")),
        sa.Column("verified", sa.Boolean, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("length(trim(name)) > 0", name="ck_creators_name"),
        sa.CheckConstraint("length(trim(role)) > 0", name="ck_creators_role"),
        schema=schema,
    )


def fingerprint(connection):
    """Detect any modification of pre-existing blog data during DDL/seed."""
    result = {}
    for name in ("blog_posts", "blog_categories", "blog_assets"):
        table = sa.Table(name, sa.MetaData(), autoload_with=connection,
                         schema="public" if connection.dialect.name == "postgresql" else None)
        rows = [dict(row) for row in connection.execute(sa.select(table).order_by(table.c.id)).mappings()]
        for row in rows:
            if name == "blog_posts":
                row.pop("creator_id", None)
        result[name] = {"count": len(rows), "sha256": hashlib.sha256(
            json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()}
    return result


def verify_schema(connection):
    schema = "public" if connection.dialect.name == "postgresql" else None
    if current_revision(connection) != REVISION:
        raise BlogMigrationError("Creator schema revision is not blog_0004.")
    verify_details(connection)
    inspector = sa.inspect(connection)
    if "creators" not in inspector.get_table_names(schema=schema):
        raise BlogMigrationError("Creators table is missing.")
    required = {column.name for column in creators_table().c}
    columns = {column["name"]: column for column in inspector.get_columns("creators", schema=schema)}
    if not required <= columns.keys():
        raise BlogMigrationError("Creator table columns are incompatible.")
    post_columns = {column["name"]: column for column in inspector.get_columns("blog_posts", schema=schema)}
    if "creator_id" not in post_columns or not post_columns["creator_id"]["nullable"]:
        raise BlogMigrationError("Nullable post creator column is missing.")
    valid_fk = any(item["constrained_columns"] == ["creator_id"]
               and item["referred_table"] == "creators" and item["referred_columns"] == ["id"]
               and item.get("options", {}).get("ondelete") == "RESTRICT"
               for item in inspector.get_foreign_keys("blog_posts", schema=schema))
    if connection.dialect.name == "sqlite":
        # SQLite's reflected CREATE SQL can omit options for an ALTER-added FK.
        valid_fk = any(row["from"] == "creator_id" and row["table"] == "creators"
                       and row["to"] == "id" and row["on_delete"] == "RESTRICT"
                       for row in connection.execute(sa.text("PRAGMA foreign_key_list(blog_posts)")).mappings())
    if not valid_fk:
        raise BlogMigrationError("Creator foreign key is missing or incompatible.")
    count = connection.execute(sa.select(sa.func.count()).select_from(creators_table(schema))).scalar_one()
    return {"revision": REVISION, "creator_count": count}


def upgrade_schema(connection, seed_post=None):
    postgres = connection.dialect.name == "postgresql"
    schema = "public" if postgres else None
    if postgres:
        connection.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
        connection.execute(sa.text("SET LOCAL statement_timeout = '30s'"))
        connection.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext('ai-gateway-blog-schema'))"))
        connection.execute(sa.text("LOCK TABLE public.blog_posts, public.blog_categories, public.blog_assets IN SHARE ROW EXCLUSIVE MODE"))
    revision = current_revision(connection)
    if revision not in {"blog_0003", REVISION}:
        raise BlogMigrationError("Requires a verified V1.1 blog_0003 or blog_0004 database.")
    verify_details(connection)
    before = fingerprint(connection)
    table = creators_table(schema)
    inspector = sa.inspect(connection)
    if revision == "blog_0003":
        if "creators" in inspector.get_table_names(schema=schema) or any(
            c["name"] == "creator_id" for c in inspector.get_columns("blog_posts", schema=schema)
        ):
            raise BlogMigrationError("Partial/external creator schema found; inspect before adoption.")
        table.create(connection)
        prefix = "public." if postgres else ""
        connection.execute(sa.text(
            f"ALTER TABLE {prefix}blog_posts ADD COLUMN creator_id INTEGER "
            f"REFERENCES {prefix}creators(id) ON DELETE RESTRICT"
        ))
        connection.execute(sa.text(f"CREATE INDEX ix_blog_posts_creator_id ON {prefix}blog_posts(creator_id)"))
        connection.execute(sa.text(
            f"UPDATE {prefix}blog_schema_version SET version_num = 'blog_0004' WHERE version_num = 'blog_0003'"
        ))
    seeded = None
    if seed_post is not None:
        posts = sa.Table("blog_posts", sa.MetaData(), autoload_with=connection, schema=schema)
        row = connection.execute(sa.select(posts).where(posts.c.id == seed_post)).mappings().one()
        # Copy only the chosen existing author snapshot. Do not assign old posts or gateway user FKs.
        values = {"name": clean_text(row["author_name"], 160),
                  "role": clean_text(row["author_designation"], 160),
                  "bio": row["author_description"], "avatar": safe_url(row["author_avatar_url"])}
        slug = slug_base(values["name"], 140) + f"-post-{seed_post}"
        seeded = connection.execute(sa.select(table.c.id).where(table.c.slug == slug)).scalar_one_or_none()
        if seeded is None:
            seeded = connection.execute(table.insert().values(slug=slug, **values).returning(table.c.id)).scalar_one()
    verified = verify_schema(connection)
    if fingerprint(connection) != before:
        raise BlogMigrationError("Existing blog data changed; roll back this transaction.")
    return {**verified, "seeded_creator_id": seeded, "existing_data_preserved": True, "before": before}


async def run_target(key, action, seed_post=None):
    async with asyncio.timeout(60):
        async with session_for_app(load_registry(), key) as session:
            if action == "verify":
                await session.execute(sa.text("SET TRANSACTION READ ONLY"))
            connection = await session.connection()
            result = await connection.run_sync(
                (lambda c: upgrade_schema(c, seed_post)) if action == "upgrade" else verify_schema)
            if action == "upgrade":
                await session.commit()
            return {"app": key, **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, choices=APP_KEYS)
    parser.add_argument("--action", choices=("verify", "upgrade"), default="verify")
    parser.add_argument("--seed-post", type=int, help="Copy this post's existing author into one selectable profile")
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(run_target(args.app, args.action, args.seed_post))))
    except Exception as error:
        print(json.dumps({"app": args.app, "error_type": type(error).__name__,
                          "detail": str(error) if isinstance(error, BlogMigrationError) else "Migration failed; transaction rolled back."}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
