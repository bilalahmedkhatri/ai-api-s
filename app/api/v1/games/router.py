"""Authenticated server-to-server read API and safe public comment submission."""

from uuid import uuid4

import sqlalchemy as sa
from app.core.auth import get_current_api_key
from app.api.v1.games.contracts import CommentInput, GameCommentResponse, GameResponse, SimilarGameResponse, VoteInput
from app.api.v1.games.database import games_session
from app.api.v1.games.schema import game_comments, games
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import SQLAlchemyError

router = APIRouter(prefix="/games", tags=["BondsGame"])


async def database():
    try:
        async with games_session() as session:
            yield session
    except SQLAlchemyError:
        raise HTTPException(503, "Games database is temporarily unavailable.") from None
    except ValueError:
        raise HTTPException(503, "Games database is not configured.") from None


def row_dict(row):
    return dict(row._mapping)


@router.get("", response_model=list[GameResponse], dependencies=[Depends(get_current_api_key)])
async def list_games(
    limit: int = Query(default=24, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10000),
    genre: str | None = Query(default=None, max_length=64),
    platform: str | None = Query(default=None, max_length=64),
    status: str | None = Query(default=None, pattern="^(released|upcoming|early_access)$"),
    min_rating: float | None = Query(default=None, ge=0, le=10),
    query: str | None = Query(default=None, max_length=128),
    sort: str = Query(default="popular", pattern="^(popular|rating|newest)$"),
    session=Depends(database),
):
    statement = sa.select(games).where(games.c.publish_status == "published")
    if genre:
        statement = statement.where(games.c.genres.overlap([genre]))
    if platform:
        statement = statement.where(games.c.platforms.overlap([platform]))
    if status:
        statement = statement.where(games.c.release_status == status)
    if min_rating is not None:
        statement = statement.where(games.c.rating >= min_rating)
    if query:
        search = f"%{query.strip()}%"
        statement = statement.where(sa.or_(
            games.c.title.ilike(search), games.c.excerpt.ilike(search),
            games.c.developer.ilike(search), games.c.publisher.ilike(search),
        ))
    if sort == "rating":
        statement = statement.order_by(games.c.rating.desc().nullslast(), games.c.title)
    elif sort == "newest":
        statement = statement.order_by(games.c.release_date.desc().nullslast(), games.c.title)
    else:
        statement = statement.order_by(games.c.metacritic_score.desc().nullslast(), games.c.rating.desc().nullslast())
    statement = statement.limit(limit).offset(offset)
    return [row_dict(row) for row in (await session.execute(statement)).all()]


@router.get("/{slug}", response_model=GameResponse, dependencies=[Depends(get_current_api_key)])
async def get_game(slug: str, session=Depends(database)):
    row = (await session.execute(sa.select(games).where(
        games.c.slug == slug, games.c.publish_status == "published"
    ))).one_or_none()
    if row is None:
        raise HTTPException(404, "Game not found.")
    return row_dict(row)


@router.get("/{slug}/similar", response_model=list[SimilarGameResponse], dependencies=[Depends(get_current_api_key)])
async def similar_games(
    slug: str,
    limit: int = Query(default=4, ge=1, le=4),
    session=Depends(database),
):
    source = (await session.execute(sa.select(games.c.id, games.c.genres).where(
        games.c.slug == slug, games.c.publish_status == "published"
    ))).mappings().one_or_none()
    if source is None:
        raise HTTPException(404, "Game not found.")
    if not source["genres"]:
        return []
    statement = (
        sa.select(
            games.c.id, games.c.slug, games.c.title, games.c.excerpt,
            games.c.cover_image, games.c.hero_image, games.c.genres,
            games.c.platforms, games.c.release_date, games.c.release_status,
            games.c.rating,
        )
        .where(games.c.publish_status == "published", games.c.id != source["id"], games.c.genres.overlap(source["genres"]))
        .order_by(games.c.is_featured.desc(), games.c.rating.desc().nullslast(), games.c.title)
        .limit(limit)
    )
    return [row_dict(row) for row in (await session.execute(statement)).all()]


@router.get("/{game_identifier}/comments", response_model=list[GameCommentResponse], dependencies=[Depends(get_current_api_key)])
async def list_comments(
    game_identifier: str,
    limit: int = Query(default=20, ge=1, le=100),
    before: str | None = Query(default=None, max_length=64),
    session=Depends(database),
):
    game_id = (await session.execute(sa.select(games.c.id).where(
        sa.or_(games.c.slug == game_identifier, games.c.id == game_identifier), games.c.publish_status == "published"
    ))).scalar_one_or_none()
    if game_id is None:
        raise HTTPException(404, "Game not found.")
    statement = sa.select(game_comments).where(
        game_comments.c.game_id == game_id, game_comments.c.moderation_status == "approved"
    )
    if before:
        cursor = (await session.execute(sa.select(game_comments.c.created_at, game_comments.c.id).where(
            game_comments.c.id == before, game_comments.c.game_id == game_id
        ))).one_or_none()
        if cursor:
            statement = statement.where(sa.tuple_(game_comments.c.created_at, game_comments.c.id) < (cursor.created_at, cursor.id))
    statement = statement.order_by(game_comments.c.created_at.desc(), game_comments.c.id.desc()).limit(limit)
    return [row_dict(row) for row in (await session.execute(statement)).all()]


@router.post("/{game_identifier}/comments", status_code=202, response_model=GameCommentResponse)
async def submit_comment(
    game_identifier: str,
    body: CommentInput,
    _api_key=Depends(get_current_api_key),
    session=Depends(database),
):
    game_id = (await session.execute(sa.select(games.c.id).where(
        sa.or_(games.c.slug == game_identifier, games.c.id == game_identifier), games.c.publish_status == "published"
    ))).scalar_one_or_none()
    if game_id is None:
        raise HTTPException(404, "Game not found.")
    values = body.model_dump()
    values.update(id=f"gc-{uuid4().hex}", game_id=game_id, moderation_status="pending")
    row = (await session.execute(sa.insert(game_comments).values(**values).returning(game_comments))).one()
    await session.commit()
    return row_dict(row)


@router.post("/comments/{comment_id}/vote", response_model=GameCommentResponse)
async def vote_comment(
    comment_id: str,
    body: VoteInput,
    _api_key=Depends(get_current_api_key),
    session=Depends(database),
):
    column = game_comments.c.upvotes if body.vote == "up" else game_comments.c.downvotes
    row = (await session.execute(
        sa.update(game_comments)
        .where(
            game_comments.c.id == comment_id,
            game_comments.c.moderation_status == "approved",
            sa.exists(sa.select(games.c.id).where(
                games.c.id == game_comments.c.game_id,
                games.c.publish_status == "published",
            )),
        )
        .values({column.key: column + 1})
        .returning(game_comments)
    )).one_or_none()
    if row is None:
        raise HTTPException(404, "Comment not found.")
    await session.commit()
    return row_dict(row)
