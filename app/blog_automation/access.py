"""API key + per-target grant + live operator permissions; no session impersonation."""

from dataclasses import dataclass

import sqlalchemy as sa
from fastapi import Depends, HTTPException, Path, Request

from app.blog_automation.models import grants as grant_table
from app.core.auth import get_current_api_key
from app.db.database import get_db
from app.services.access_policy import app_membership
from app.services.dashboard import aware, grants, now
from app.versions.blog_v1_1.access import Access
from app.versions.blog_v1_1.config import APP_KEYS, BlogConfigurationError
from app.versions.blog_v1_1.router import BlogAccess, registry_dependency


@dataclass(frozen=True)
class ScopedPermissions:
    base: Access
    grant: dict

    def allows(self, kind, key):
        operation = {"blog.create": "create", "blog.update": "update", "blog.publish": "publish"}.get(key)
        return bool((operation is None or self.grant[f"can_{operation}"]) and self.base.allows(kind, key))

    def require(self, kind, key):
        if not self.allows(kind, key):
            raise HTTPException(403, "Blog automation permission denied")


def access_dependency(operation):
    async def access(
        request: Request, app_key: str = Path(max_length=40),
        key=Depends(get_current_api_key), central=Depends(get_db), registry=Depends(registry_dependency),
    ):
        if app_key not in APP_KEYS:
            raise HTTPException(404, "Unknown blog app.")
        membership = await app_membership(central, request.state.authorized_app)
        if membership is None:
            raise HTTPException(403, "An approved gateway operator must own this key.")
        grant = (await central.execute(sa.select(grant_table).where(
            grant_table.c.access_api_key_id == key.id, grant_table.c.app_key == app_key,
            grant_table.c.membership_id == membership.id,
        ))).mappings().one_or_none()
        if (grant is None or grant["revoked_at"] is not None
                or aware(grant["expires_at"]) <= now() or not grant[f"can_{operation}"]):
            raise HTTPException(403, "This key has no active grant for the selected blog operation.")
        rules = () if membership.role == "admin" else await grants(central, membership)
        base = Access(membership, frozenset((r.resource_type, r.resource_key, r.action) for r in rules))
        permissions = ScopedPermissions(base, dict(grant))
        permissions.require("page", "blog-editor")
        permissions.require("component", f"blog.app.{app_key}")
        if operation in {"create", "update"}:
            permissions.require("component", f"blog.{operation}")
        if operation == "upload" and not (base.allows("component", "blog.create") or base.allows("component", "blog.update")):
            raise HTTPException(403, "Blog create or update permission is required for uploads.")
        try:
            target = registry.for_app(app_key)
        except BlogConfigurationError:
            raise HTTPException(503, "Blog database is not configured for this app.") from None
        return BlogAccess(app_key, target, registry, membership, central, permissions)

    return access
