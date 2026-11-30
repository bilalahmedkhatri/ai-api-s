"""Creator FK on blog_posts; column already exists in bondsgame DB."""

import sqlalchemy as sa

from .schema_v3 import build_metadata as build_v3

REVISION = "blog_0004"


def build_metadata(schema=None):
    metadata = build_v3(schema)
    posts = metadata.tables[(schema + "." if schema else "") + "blog_posts"]
    posts.append_column(sa.Column("creator_id", sa.Integer, nullable=True))
    return metadata
