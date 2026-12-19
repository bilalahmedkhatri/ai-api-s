"""Explicit additive migration. Never runs on startup or during an API request."""

import argparse
import asyncio
import json

import sqlalchemy as sa
from alembic.migration import MigrationContext
from sqlalchemy.dialects.postgresql import JSONB

from .config import APP_KEYS, load_registry
from .database import session_for_app

VERSION_TABLE = "blog_schema_version"
COLUMN = "blog_details_json"
BASE_REVISION = "blog_0003"
DETAILS_CONSTRAINT = "ck_blog_posts_details_v11"
SQL = """ALTER TABLE public.blog_posts
ADD COLUMN blog_details_json JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE public.blog_posts ADD CONSTRAINT ck_blog_posts_details_v11
CHECK (jsonb_typeof(blog_details_json) = 'object');"""

from app.blog.migrate import BlogMigrationError

def current_revision(connection):
    return MigrationContext.configure(
        connection,
        opts={
            "version_table": VERSION_TABLE,
            "version_table_schema": "public" if connection.dialect.name == "postgresql" else None,
        },
    ).get_current_revision()


def diagnose_schema(connection):
    """Return a credential-free, read-only V1.1 readiness report."""
    schema = "public" if connection.dialect.name == "postgresql" else None
    inspector = sa.inspect(connection)
    revision = current_revision(connection)
    tables = set(inspector.get_table_names(schema=schema))
    report = {
        "base_revision": revision,
        "expected_base_revision": BASE_REVISION,
        "blog_posts_exists": "blog_posts" in tables,
        "column": COLUMN,
        "column_exists": False,
        "column_type": None,
        "column_nullable": None,
        "column_has_default": False,
        "details_constraint_present": False,
        "ready": False,
        "problems": [],
    }
    if revision not in {BASE_REVISION, "blog_0004"}:
        report["problems"].append("base_revision")
    if not report["blog_posts_exists"]:
        report["problems"].append("blog_posts_missing")
        return report
    column = next(
        (item for item in inspector.get_columns("blog_posts", schema=schema) if item["name"] == COLUMN),
        None,
    )
    if column is None:
        report["problems"].append("details_column_missing")
        return report
    report.update(
        column_exists=True,
        column_type=str(column["type"].compile(dialect=connection.dialect)),
        column_nullable=column["nullable"],
        column_has_default=bool(column.get("default")),
    )
    if column["nullable"] or not column.get("default"):
        report["problems"].append("details_column_definition")
    if not isinstance(column["type"], (sa.JSON, JSONB)):
        report["problems"].append("details_column_type")
    if connection.dialect.name == "postgresql":
        report["details_constraint_present"] = any(
            item["name"] == DETAILS_CONSTRAINT
            for item in inspector.get_check_constraints("blog_posts", schema=schema)
        )
        if not report["details_constraint_present"]:
            report["problems"].append("details_constraint_missing")
    else:
        report["details_constraint_present"] = True
    report["ready"] = not report["problems"]
    return report


def verify_schema(connection):
    schema = "public" if connection.dialect.name == "postgresql" else None
    if current_revision(connection) not in {BASE_REVISION, "blog_0004"}:
        raise BlogMigrationError("V1.1 requires the existing blog_0003 base schema.")
    inspector = sa.inspect(connection)
    column = next(
        (
            item
            for item in inspector.get_columns("blog_posts", schema=schema)
            if item["name"] == COLUMN
        ),
        None,
    )
    if column is None or column["nullable"] or not column.get("default"):
        raise BlogMigrationError("V1.1 details column is missing or invalid.")
    if not isinstance(column["type"], (sa.JSON, JSONB)):
        raise BlogMigrationError("V1.1 details column must use JSON storage.")
    if connection.dialect.name == "postgresql" and not any(
        item["name"] == DETAILS_CONSTRAINT
        for item in inspector.get_check_constraints("blog_posts", schema=schema)
    ):
        raise BlogMigrationError("V1.1 details validation constraint is missing.")
    return {"base_revision": current_revision(connection), "extension": "blog_v1_1", "column": COLUMN}


def upgrade_schema(connection):
    if current_revision(connection) != BASE_REVISION:
        raise BlogMigrationError("Apply and verify the base blog_0003 migration first.")
    postgres = connection.dialect.name == "postgresql"
    if postgres:
        connection.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
        connection.execute(sa.text("SET LOCAL statement_timeout = '20s'"))
        connection.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtext('ai-gateway-blog-schema'))")
        )
    schema = "public" if postgres else None
    columns = sa.inspect(connection).get_columns("blog_posts", schema=schema)
    if not any(item["name"] == COLUMN for item in columns):
        if postgres:
            for statement in SQL.split(";"):
                if statement.strip():
                    connection.execute(sa.text(statement))
        else:
            connection.execute(
                sa.text(
                    "ALTER TABLE blog_posts ADD COLUMN blog_details_json JSON NOT NULL DEFAULT '{}'"
                )
            )
    return verify_schema(connection)


async def run_target(key, action):
    async with asyncio.timeout(60):
        async with session_for_app(load_registry(), key) as session:
            if action in {"verify", "diagnose"}:
                await session.execute(sa.text("SET TRANSACTION READ ONLY"))
            connection = await session.connection()
            result = await connection.run_sync(
                upgrade_schema
                if action == "upgrade"
                else diagnose_schema
                if action == "diagnose"
                else verify_schema
            )
            if action == "upgrade":
                await session.commit()
            return {"app": key, **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", choices=APP_KEYS)
    parser.add_argument("--action", choices=("diagnose", "verify", "upgrade"), default="verify")
    parser.add_argument("--sql", action="store_true")
    args = parser.parse_args()
    if args.sql:
        print(SQL)
        return 0
    if not args.app:
        parser.error("--app is required; no automatic all-app upgrades")
    try:
        print(json.dumps(asyncio.run(run_target(args.app, args.action))))
        return 0
    except Exception as error:
        result = {"app": args.app, "status": "failed", "error_type": type(error).__name__}
        if isinstance(error, BlogMigrationError):
            result["detail"] = str(error)
        print(json.dumps(result))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
