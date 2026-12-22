"""Thin automation adapters reuse the V1.1 handlers and services without editing them."""

import logging
from typing import Literal

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.exc import SQLAlchemyError

from app.blog_automation.access import access_dependency
from app.blog_automation.policy import PREFIX
from app.versions.blog_v1_1 import router as existing
from app.versions.blog_v1_1.contracts import (
    CreatorListResponse,
    PostCreate,
    PostEnvelope,
    PostListResponse,
    PostUpdate,
    ProfileResponse,
    UploadEnvelope,
)
from app.versions.blog_v1_1.http import MAX_BODY_BYTES

logger = logging.getLogger(__name__)


class AutomationHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith(PREFIX + "/"):
            return await self.app(scope, receive, send)

        async def no_store(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"]
                message = {**message, "headers": headers + [(b"cache-control", b"no-store")]}
            await send(message)

        await self.app(scope, receive, no_store)


class AutomationRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request):
            try:
                if request.method in {"POST", "PATCH"} and not self.path.endswith("/assets"):
                    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                        raise HTTPException(415, "Send blog data as application/json.")
                    chunks, size = [], 0
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > MAX_BODY_BYTES:
                            raise HTTPException(413, "Blog request is too large.")
                        chunks.append(chunk)
                    request._body = b"".join(chunks)
                response = await original(request)
            except (RequestValidationError, RecursionError, UnicodeError):
                raise HTTPException(422, "Invalid blog data or document structure.") from None
            except (SQLAlchemyError, BotoCoreError, ClientError, TimeoutError) as error:
                logger.warning("Blog automation unavailable error_type=%s", type(error).__name__)
                raise HTTPException(503, "Blog automation unavailable. Verify write outcome before retrying.") from None
            response.headers["Cache-Control"] = "no-store"
            return response

        return handler


router = APIRouter(prefix=PREFIX, tags=["Blog automation V2"], route_class=AutomationRoute)
read_access = access_dependency("read")
create_access = access_dependency("create")
update_access = access_dependency("update")
upload_access = access_dependency("upload")
read_db = existing.session_dependency(read_access)
create_db = existing.session_dependency(create_access)
update_db = existing.session_dependency(update_access)
upload_db = existing.session_dependency(upload_access, timeout=150)


@router.get("/apps/{app_key}/profile", response_model=ProfileResponse)
async def profile(scope=Depends(read_access)):
    return await existing.profile_data(scope.central, scope.membership)


@router.get("/apps/{app_key}/creators", response_model=CreatorListResponse)
async def creators(request: Request, scope=Depends(read_access), db=Depends(read_db)):
    return await existing.creators(request, scope, db)


@router.get("/apps/{app_key}/posts", response_model=PostListResponse)
async def posts(request: Request, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
                status: Literal["draft", "published", "archived"] | None = None,
                locale: str | None = Query(None, max_length=35), search: str | None = Query(None, max_length=200),
                scope=Depends(read_access), db=Depends(read_db)):
    return await existing.posts(request, page, page_size, status, locale, search, scope, db)


@router.get("/apps/{app_key}/posts/{identifier}", response_model=PostEnvelope)
async def post(request: Request, identifier: int = Path(gt=0, le=2147483647),
               scope=Depends(read_access), db=Depends(read_db)):
    return await existing.post(request, identifier, scope, db)


@router.post("/apps/{app_key}/posts", status_code=201, response_model=PostEnvelope)
async def create(request: Request, body: PostCreate, scope=Depends(create_access), db=Depends(create_db)):
    return await existing.create_post(request, body, scope, db)


@router.patch("/apps/{app_key}/posts/{identifier}", response_model=PostEnvelope)
async def update(request: Request, body: PostUpdate, identifier: int = Path(gt=0, le=2147483647),
                 scope=Depends(update_access), db=Depends(update_db)):
    return await existing.update_post(request, body, identifier, scope, db)


@router.post("/apps/{app_key}/assets", status_code=201, response_model=UploadEnvelope)
async def upload(request: Request, filename: str = Query(min_length=1, max_length=255),
                 title: str = Query(min_length=1, max_length=70),
                 token: str = Header(alias="Idempotency-Key", min_length=36, max_length=36),
                 scope=Depends(upload_access), db=Depends(upload_db), storage=Depends(existing.storage_dependency)):
    return await existing.upload_asset(request, filename, title, token, scope, db, storage)
