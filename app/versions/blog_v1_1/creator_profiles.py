"""App-scoped creator profile data. Schema changes run only via the explicit CLI."""

import json
import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError

from .content import slug_base

creators = sa.Table(
    "creators",
    sa.MetaData(),
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("slug", sa.String(180), nullable=False),
    sa.Column("name", sa.String(160), nullable=False),
    sa.Column("role", sa.String(160), nullable=False),
    sa.Column("department", sa.String(160)),
    sa.Column("bio", sa.Text),
    sa.Column("avatar", sa.Text),
    sa.Column("socials", sa.JSON().with_variant(JSONB(), "postgresql")),
    sa.Column("verified", sa.Boolean),
    sa.Column("updated_at", sa.DateTime(timezone=True)),
    schema="public",
)


def stored_socials(value):
    # Some existing apps store a JSON string inside JSONB. Decode without losing keys.
    for _ in range(2):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return dict(value) if isinstance(value, dict) else {}


def profile_response(row):
    result = {key: value for key, value in dict(row).items() if key != "updated_at"}
    socials = stored_socials(result.get("socials"))
    website = socials.pop("website", None)
    result["website_url"] = website if isinstance(website, str) else None
    result["socials"] = {key: value for key, value in socials.items() if isinstance(value, str)}
    result["verified"] = result.get("verified") is True
    return result


async def find_creator_profile(db, identifier):
    row = (
        (await db.execute(sa.select(creators).where(creators.c.id == identifier)))
        .mappings()
        .one_or_none()
    )
    return profile_response(row) if row is not None else None


async def list_creators(db):
    rows = (
        (
            await db.execute(
                sa.select(
                    creators.c.id,
                    creators.c.slug,
                    creators.c.name,
                    creators.c.role,
                    creators.c.department,
                    creators.c.avatar,
                    creators.c.verified,
                ).order_by(creators.c.name, creators.c.id)
            )
        )
        .mappings()
        .all()
    )
    return [{**dict(row), "verified": row["verified"] is True} for row in rows]


async def save_creator(db, body, identifier=None):
    existing = None
    if identifier is not None:
        existing = (
            (
                await db.execute(
                    sa.select(creators).where(creators.c.id == identifier).with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if existing is None:
            raise HTTPException(404, "Creator profile not found.")
    values = body.model_dump(
        exclude={"avatar_url", "avatar_upload_token", "socials", "website_url", "verified"}
    )
    values["updated_at"] = datetime.now(UTC)
    if "avatar_url" in body.model_fields_set:
        values["avatar"] = body.avatar_url
    if identifier is None or "verified" in body.model_fields_set:
        values["verified"] = body.verified
    if identifier is None or {"socials", "website_url"} & body.model_fields_set:
        socials = stored_socials(existing["socials"]) if existing else {}
        for platform, url in (body.socials or {}).items():
            if url is None:
                socials.pop(platform, None)
            else:
                socials[platform] = url
        if "website_url" in body.model_fields_set:
            if body.website_url:
                socials["website"] = body.website_url
            else:
                socials.pop("website", None)
        values["socials"] = socials
    if identifier is None:
        values["slug"] = f"{slug_base(body.name, limit=160)}-{uuid.uuid4().hex[:8]}"
        statement = creators.insert().values(**values)
    else:
        statement = creators.update().where(creators.c.id == identifier).values(**values)
    try:
        async with db.begin_nested():
            row = (await db.execute(statement.returning(*creators.c))).mappings().one()
    except IntegrityError:
        raise HTTPException(
            409, "Creator profile conflicted with existing data. Reload before retrying."
        ) from None
    return profile_response(row)
