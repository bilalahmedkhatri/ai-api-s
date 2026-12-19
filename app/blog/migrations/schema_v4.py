"""Creator FK on blog_posts; column already exists in live DBs - mapping only."""

import sqlalchemy as sa

from app.blog.migrations.schema_v3 import build_metadata as build_v3

REVISION = "blog_0004"

# NOTE: The creator_id column and its FK (blog_posts_creator_id_fkey -> creators.id)
# were added directly to the bondsgame DB outside the migration chain.
# This schema_v4 adds the column to the SQLAlchemy table definition so the ORM
# can read and write it. No DDL migration is emitted for bondsgame; for any new
# app DB that hasn't had the column added yet, use the explicit per-app
# app.versions.blog_v1_1.creator_migrate CLI after its V1.1 details migration.


def build_metadata(schema=None):
    metadata = build_v3(schema)
    posts = metadata.tables[(schema + "." if schema else "") + "blog_posts"]
    posts.append_column(
        sa.Column("creator_id", sa.Integer, nullable=True)
    )
    return metadata
