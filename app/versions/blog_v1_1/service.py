"""V1.1 writes use an additive column while reusing V1 business rules."""

import contextlib
import logging
import unicodedata
import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from app.blog import service as legacy
from app.models.dashboard import AuditLog
from app.services.dashboard import audit
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from .creator_profiles import list_creators as list_creators
from .details import bind_details
from .schema import blog_categories as categories
from .schema import posts

author_snapshot = legacy.author_snapshot
original_author_snapshot = legacy.original_author_snapshot
category_for_name = legacy.category_for_name
find_creator = legacy.find_creator
creator_snapshot_from_row = legacy.creator_snapshot_from_row

logger = logging.getLogger(__name__)


async def set_post_creator_id(db, post_id: int, creator_id: int):
    await db.execute(
        sa.text("UPDATE blog_posts SET creator_id = :cid WHERE id = :pid"),
        {"cid": creator_id, "pid": post_id},
    )


async def attach_creator_ids(db, rows: list[dict], *, enabled: bool = False):
    if not rows or not enabled:
        return
    ids = [row["id"] for row in rows]
    stmt = sa.text("SELECT id, creator_id FROM blog_posts WHERE id IN :ids").bindparams(
        sa.bindparam("ids", expanding=True)
    )
    mapping = {
        r["id"]: r["creator_id"]
        for r in (await db.execute(stmt, {"ids": ids})).mappings().all()
    }
    for row in rows:
        row["creator_id"] = mapping.get(row["id"])

def utcnow():
    return datetime.now(UTC)


async def owned_posts(central, app_key, membership_id):
    # Legacy ownership comes only from an unambiguous successful creation audit.
    prefix = f"{app_key}:post:"
    targets = (
        (
            await central.execute(
                sa.select(AuditLog.target)
                .where(
                    AuditLog.action == "BLOG_POST_CREATE",
                    AuditLog.status.between(200, 299),
                    AuditLog.actor_membership_id.is_not(None),
                    AuditLog.target.startswith(prefix, autoescape=True),
                )
                .group_by(AuditLog.target)
                .having(
                    sa.func.count(sa.distinct(AuditLog.actor_membership_id)) == 1,
                    sa.func.min(AuditLog.actor_membership_id) == membership_id,
                )
            )
        )
        .scalars()
        .all()
    )
    ids = [
        int(value)
        for target in targets
        if (value := target[len(prefix) :]).isascii()
        and value.isdecimal()
        and 0 < int(value) <= 2147483647
        and str(int(value)) == value
    ]
    owner = posts.c.metadata_json["created_by_membership_id"].as_string()
    return sa.or_(
        sa.cast(owner, sa.String) == str(membership_id),
        sa.and_(owner.is_(None), posts.c.id.in_(ids)),
    )


async def find_post(db, identifier, ownership=None):
    statement = sa.select(posts).where(posts.c.id == identifier)
    if ownership is not None:
        statement = statement.where(ownership)
    row = (await db.execute(statement)).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Blog post not found.")
    return dict(row)


async def prepare_details(db, values, body, uploader_id=None):
    supplied = body.blog_details.model_dump() if body.blog_details is not None else None
    if supplied is not None:
        featured = supplied["featured_image"]
        cover = featured["asset_id"] if featured else None
        if "cover_asset_id" in body.model_fields_set and body.cover_asset_id != cover:
            raise HTTPException(422, "Featured image and cover asset must match.")
        if "cover_image" in body.model_fields_set:
            raise HTTPException(422, "Use blog_details or legacy cover_image, not both.")
        values["cover_asset_id"] = cover
    return await bind_details(db, values, supplied, uploader_id=uploader_id)


def finalize(target, values, cover_url):
    legacy.finalize(target, values, cover_url)
    # SEO metadata stays derived; editorial details live only in the new column.
    values["metadata_json"].pop("cover_image", None)
    values["blog_details_json"]["author_image"] = {
        "url": values.get("author_avatar_url"),
        "alt_text": values["author_name"],
    }
    featured = values["blog_details_json"]["featured_image"]
    if featured:
        values["metadata_json"]["open_graph"]["image_alt"] = featured["alt_text"]
        values["metadata_json"]["twitter"]["image_alt"] = featured["alt_text"]
    seo = (values.get("blog_details_json") or {}).get("seo")
    if seo:
        if seo.get("seo_title"):
            values["metadata_json"]["seo_title"] = seo["seo_title"]
            values["metadata_json"]["open_graph"]["title"] = seo["seo_title"]
            values["metadata_json"]["twitter"]["title"] = seo["seo_title"]
        if seo.get("meta_description"):
            values["metadata_json"]["meta_description"] = seo["meta_description"]
            values["metadata_json"]["description"] = seo["meta_description"]
            values["metadata_json"]["open_graph"]["description"] = seo["meta_description"]
            values["metadata_json"]["twitter"]["description"] = seo["meta_description"]
        if seo.get("primary_keyword"):
            values["metadata_json"]["primary_keyword"] = seo["primary_keyword"]
        if seo.get("secondary_keywords"):
            values["metadata_json"]["secondary_keywords"] = seo["secondary_keywords"]
        json_ld = values["metadata_json"].get("json_ld")
        if json_ld and isinstance(json_ld, dict):
            all_kw = []
            if seo.get("primary_keyword"):
                all_kw.append(seo["primary_keyword"])
            if seo.get("secondary_keywords"):
                all_kw.extend(seo["secondary_keywords"])
            if all_kw:
                json_ld["keywords"] = ", ".join(all_kw)
            if seo.get("primary_keyword"):
                json_ld["about"] = {"@type": "Thing", "name": seo["primary_keyword"]}


async def create_post(
    db, target, body, snapshot, *, creator_membership_id=None, uploader_id=None, creator_id=None
):
    values = body.model_dump(exclude_unset=True, exclude={"blog_details", "creator_id"})
    cover_details = values.pop("cover_image", None)
    name = values.pop("category_name", None)
    values["category_id"] = await legacy.category_id(db, {**values, "category_name": name})
    values.setdefault("locale", body.locale)
    values.setdefault("status", body.status)
    values["excerpt"] = (
        body.excerpt
        if body.excerpt is not None
        else legacy.clip(legacy.plain_text(body.content_json), 280)
    )
    values.setdefault("cover_asset_id", None)
    legacy.apply_cover_details(values, cover_details)
    if creator_membership_id is not None:
        values["metadata_json"]["created_by_membership_id"] = creator_membership_id
    cover_url = await prepare_details(db, values, body, uploader_id)
    values.update(snapshot)
    values.pop("creator_id", None)
    now = legacy.utcnow()
    values.update(
        version=1, content_schema_version=1, created_at=now, updated_at=now, published_at=None
    )
    base = legacy.slug_base(values["title"])
    for attempt in range(8):
        values["slug"] = base if attempt == 0 else f"{base}-{uuid.uuid4().hex[:8]}"
        finalize(target, values, cover_url)
        try:
            async with db.begin_nested():
                row = (
                    (await db.execute(posts.insert().values(**values).returning(*posts.c)))
                    .mappings()
                    .one()
                )
            result = dict(row)
            if creator_id is not None:
                await set_post_creator_id(db, result["id"], creator_id)
                result["creator_id"] = creator_id
            return result
        except IntegrityError:
            if not (
                await db.execute(
                    sa.select(posts.c.id).where(
                        posts.c.locale == values["locale"], posts.c.slug == values["slug"]
                    )
                )
            ).first():
                raise
    raise HTTPException(409, "Post slug could not be allocated. Retry the operation.")


async def update_post(
    db,
    target,
    identifier,
    body,
    existing,
    *,
    author=None,
    uploader_id=None,
    allow_locale_change=False,
    creator_id=None,
    attach_creator=False,
):
    if existing["version"] != body.version:
        raise HTTPException(409, "This post changed. Reload it before saving.")
    changes = body.model_dump(
        exclude_unset=True, exclude={"version", "blog_details", "creator_id"}
    )
    cover_details = changes.pop("cover_image", ...)
    name = changes.pop("category_name", None)
    if (
        not allow_locale_change
        and existing["published_at"] is not None
        and "locale" in changes
        and changes["locale"] != existing["locale"]
    ):
        raise HTTPException(409, "A previously published post's locale cannot be changed.")
    values = {**existing, **changes}
    values.pop("creator_id", None)
    if author is not None:
        values.update({k: v for k, v in author.items() if k != "creator_id"})
    legacy.apply_cover_details(values, cover_details)
    if name is not None or "category_id" in changes:
        values["category_id"] = await legacy.category_id(db, {**changes, "category_name": name})
    cover_url = await prepare_details(db, values, body, uploader_id)
    values["version"] = existing["version"] + 1
    values["updated_at"] = legacy.utcnow()
    base = legacy.slug_base(values["title"])
    stable_slug = existing["published_at"] is not None or not ({"title", "locale"} & changes.keys())
    for attempt in range(8):
        values["slug"] = (
            existing["slug"]
            if stable_slug
            else base
            if attempt == 0
            else f"{base}-{uuid.uuid4().hex[:8]}"
        )
        finalize(target, values, cover_url)
        try:
            async with db.begin_nested():
                row = (
                    (
                        await db.execute(
                            posts.update()
                            .where(posts.c.id == identifier, posts.c.version == body.version)
                            .values(**{key: value for key, value in values.items() if key != "id"})
                            .returning(*posts.c)
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
            if row is None:
                raise HTTPException(409, "This post changed. Reload it before saving.")
            result = dict(row)
            if creator_id is not None:
                await set_post_creator_id(db, result["id"], creator_id)
                result["creator_id"] = creator_id
            else:
                await attach_creator_ids(db, [result], enabled=attach_creator)
            return result
        except IntegrityError:
            if stable_slug and values["locale"] != existing["locale"]:
                raise HTTPException(
                    409, "This slug is already used in the selected locale."
                ) from None
            if (
                stable_slug
                or not (
                    await db.execute(
                        sa.select(posts.c.id).where(
                            posts.c.locale == values["locale"],
                            posts.c.slug == values["slug"],
                            posts.c.id != identifier,
                        )
                    )
                ).first()
            ):
                raise
    raise HTTPException(409, "Post slug could not be allocated. Retry the operation.")

async def list_posts(
    db,
    *,
    page=1,
    page_size=20,
    status=None,
    locale=None,
    search=None,
    ownership=None,
    admin=True,
    attach_creator=False,
    sort_by="updated_at",
    sort_order="desc",
):
    if sort_by not in {"created_at", "updated_at", "published_at"} or sort_order not in {"asc", "desc"}:
        raise HTTPException(422, "Invalid blog sort order.")
    column = posts.c[sort_by]
    ordering = (column.desc() if sort_order == "desc" else column.asc()).nulls_last()
    conditions = []
    if status:
        conditions.append(posts.c.status == status)
    if locale:
        conditions.append(posts.c.locale == locale)
    if search:
        conditions.append(
            sa.or_(
                posts.c.title.icontains(search, autoescape=True),
                posts.c.slug.icontains(search, autoescape=True),
            )
        )
    mine = ownership if ownership is not None else sa.false()
    visible = sa.true() if admin else mine
    conditions.append(visible)
    counts = (
        (
            await db.execute(
                sa.select(
                    sa.func.count().filter(sa.and_(*conditions)).label("filtered"),
                    sa.func.count().filter(mine).label("mine"),
                    sa.func.count().label("total"),
                ).select_from(posts)
            )
        )
        .mappings()
        .one()
    )
    statement = (
        sa.select(*(column for column in posts.c if column.name != "content_json"))
        .where(*conditions)
        .order_by(ordering, posts.c.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    items = [dict(row) for row in (await db.execute(statement)).mappings().all()]
    await attach_creator_ids(db, items, enabled=attach_creator)
    return {
        "items": items,
        "total": counts["filtered"],
        "page": page,
        "page_size": page_size,
        "scope": "all" if admin else "own",
        "counts": {"mine": counts["mine"], "total": counts["total"]},
    }


async def list_categories(db, *, search=None, page=1, page_size=50):
    condition = []
    if search:
        condition.append(
            categories.c.normalized_name.contains(
                unicodedata.normalize("NFKC", search).casefold(), autoescape=True
            )
        )
    total = (
        await db.execute(sa.select(sa.func.count()).select_from(categories).where(*condition))
    ).scalar_one()
    rows = (
        (
            await db.execute(
                sa.select(categories)
                .where(*condition)
                .order_by(categories.c.normalized_name, categories.c.id)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .mappings()
        .all()
    )
    return {
        "items": [dict(row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


async def record_audit(central, membership, action, target):
    # The app transaction is already committed. Audit failure must not turn success into a retry.
    try:
        await audit(central, membership, action, target)
        await central.commit()
        return True
    except Exception as error:
        with contextlib.suppress(Exception):
            await central.rollback()
        logger.warning(
            "Blog write committed; central audit unavailable error_type=%s", type(error).__name__
        )
        return False
