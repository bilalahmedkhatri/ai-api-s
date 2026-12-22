"""App-scoped creator writes; existing schema only, no startup DDL."""

import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from .content import slug_base

# Separate metadata: importing these routes must not alter migration metadata.
creators = sa.Table(
    "creators", sa.MetaData(),
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("slug", sa.String(180), nullable=False),
    sa.Column("name", sa.String(160), nullable=False),
    sa.Column("role", sa.String(160), nullable=False),
    sa.Column("department", sa.String(160)),
    sa.Column("bio", sa.Text),
    sa.Column("avatar", sa.Text),
    sa.Column("updated_at", sa.DateTime(timezone=True)),
    schema="public",
)


async def save_creator(db, body, identifier=None):
    values = body.model_dump(exclude={"avatar_url", "avatar_upload_token"})
    values["updated_at"] = datetime.now(UTC)
    if "avatar_url" in body.model_fields_set:
        values["avatar"] = body.avatar_url
    if identifier is None:
        # Same-name people are allowed; allocate an immutable server-owned slug.
        values["slug"] = f"{slug_base(body.name, limit=160)}-{uuid.uuid4().hex[:8]}"
        statement = creators.insert().values(**values)
    else:
        statement = creators.update().where(creators.c.id == identifier).values(**values)
    try:
        async with db.begin_nested():
            row = (await db.execute(statement.returning(*creators.c))).mappings().one_or_none()
    except IntegrityError:
        raise HTTPException(409, "Creator profile conflicted with existing data. Reload before retrying.") from None
    if row is None:
        raise HTTPException(404, "Creator profile not found.")
    return {key: value for key, value in dict(row).items() if key != "updated_at"}
