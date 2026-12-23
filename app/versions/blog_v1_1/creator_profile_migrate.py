"""Explicit additive optional-creator-fields migration. Never runs during requests."""

import argparse
import asyncio
import json

import sqlalchemy as sa
from app.blog.migrate import BlogMigrationError
from sqlalchemy.dialects.postgresql import JSONB

from .config import APP_KEYS, load_registry
from .database import session_for_app
from .migrate import current_revision


def columns(connection):
    schema = "public" if connection.dialect.name == "postgresql" else None
    if current_revision(connection) != "blog_0004":
        raise BlogMigrationError("Creator schema blog_0004 is required.")
    return {
        column["name"]: column
        for column in sa.inspect(connection).get_columns("creators", schema=schema)
    }


def verify_schema(connection):
    found = columns(connection)
    if "socials" not in found or not isinstance(found["socials"]["type"], (sa.JSON, JSONB)):
        raise BlogMigrationError("Creator socials JSON column is missing or incompatible.")
    if "verified" not in found or not isinstance(found["verified"]["type"], sa.Boolean):
        raise BlogMigrationError("Creator verified boolean column is missing or incompatible.")
    return {"ready": True, "columns": ["socials", "verified"]}


def upgrade_schema(connection):
    found = columns(connection)
    prefix = "public." if connection.dialect.name == "postgresql" else ""
    if connection.dialect.name == "postgresql":
        connection.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
        connection.execute(sa.text("SET LOCAL statement_timeout = '30s'"))
    added = []
    if "socials" not in found:
        kind = "JSONB" if connection.dialect.name == "postgresql" else "JSON"
        connection.execute(
            sa.text(f"ALTER TABLE {prefix}creators ADD COLUMN socials {kind} DEFAULT '{{}}'")
        )
        added.append("socials")
    if "verified" not in found:
        connection.execute(
            sa.text(f"ALTER TABLE {prefix}creators ADD COLUMN verified BOOLEAN DEFAULT false")
        )
        added.append("verified")
    return {**verify_schema(connection), "added": added}


async def run_target(key, action):
    async with asyncio.timeout(60):
        async with session_for_app(load_registry(), key) as session:
            if action == "verify":
                await session.execute(sa.text("SET TRANSACTION READ ONLY"))
            connection = await session.connection()
            result = await connection.run_sync(
                upgrade_schema if action == "upgrade" else verify_schema
            )
            if action == "upgrade":
                await session.commit()
            return {"app": key, **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, choices=APP_KEYS)
    parser.add_argument("--action", choices=("verify", "upgrade"), default="verify")
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(run_target(args.app, args.action))))
    except Exception as error:
        print(json.dumps({"app": args.app, "error_type": type(error).__name__}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
