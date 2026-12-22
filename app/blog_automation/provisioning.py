"""Explicit operator CLI. Defaults to a plan; --apply is required for changes."""

import argparse
import asyncio
import json
from datetime import timedelta
from pathlib import Path

import sqlalchemy as sa

from app.blog_automation.models import grants
from app.blog_automation.policy import OPERATIONS, SCOPES
from app.db.database import AsyncSessionLocal
from app.models.db_models import AccessAPIKey, AuthorizedApp, User
from app.services.access_policy import app_membership
from app.services.api_key_service import generate_api_key
from app.services.dashboard import audit, aware, now
from app.versions.blog_v1_1.config import APP_KEYS


async def configure_grant(db, key_id, app_key, permissions, days=90, revoke=False):
    if app_key not in APP_KEYS or not set(permissions) <= SCOPES or not 1 <= days <= 365:
        raise ValueError("Invalid blog app, permissions or grant duration.")
    key = await db.get(AccessAPIKey, key_id)
    app = await db.get(AuthorizedApp, key.authorized_app_id) if key else None
    owner = await db.get(User, app.owner_user_id) if app else None
    membership = await app_membership(db, app) if app else None
    if (not key or not key.is_active or not app or not app.is_active or not app.is_approved
            or not owner or not owner.is_active or not owner.api_access_enabled or not membership
            or membership.status != "approved" or membership.role not in {"admin", "operator", "viewer"}
            or (membership.access_expires_at and aware(membership.access_expires_at) <= now())):
        raise ValueError("Key must belong to an active app, API-enabled owner and approved dashboard membership.")
    condition = (grants.c.access_api_key_id == key_id) & (grants.c.app_key == app_key)
    existing = (await db.execute(sa.select(grants.c.id).where(condition))).scalar_one_or_none()
    if revoke:
        if existing is not None:
            await db.execute(grants.update().where(condition).values(revoked_at=now()))
    else:
        values = {f"can_{name}": name in permissions for name in SCOPES}
        values.update(membership_id=membership.id, expires_at=now() + timedelta(days=days), revoked_at=None)
        if existing is None:
            await db.execute(grants.insert().values(access_api_key_id=key_id, app_key=app_key, **values))
        else:
            await db.execute(grants.update().where(condition).values(**values))
        # Route availability does not grant target access: the per-key table is still required.
        current = json.loads(app.allowed_endpoints_json or "[]")
        app.allowed_endpoints_json = json.dumps(sorted(set(current) | set(OPERATIONS)))
    await audit(db, membership, "BLOG_AUTOMATION_REVOKE" if revoke else "BLOG_AUTOMATION_GRANT",
                f"key:{key_id}:blog:{app_key}")
    return {"key_id": key_id, "app_key": app_key, "permissions": sorted(permissions), "revoked": revoke}


async def run(args):
    if args.issue_for_app and (not args.key_file or args.key_file.exists()):
        raise ValueError("Issuing requires a NEW --key-file path (encrypted with Windows DPAPI).")
    if not args.apply:
        return {"applied": False, "key_id": args.key_id, "issue_for_app": args.issue_for_app,
                "apps": args.app_key, "permissions": args.permissions, "days": args.days, "revoke": args.revoke}
    async with AsyncSessionLocal() as db:
        raw = None
        if args.issue_for_app:
            raw, key = await generate_api_key(db, "Blog automation V2", args.issue_for_app, commit=False)
            key_id = key.id
        else:
            key_id = args.key_id
        result = [await configure_grant(db, key_id, target, args.permissions, args.days, args.revoke)
                  for target in args.app_key]
        if raw:
            from script.blog_publish_v2_automate.auth import save_key

            save_key(args.key_file, raw)
        await db.commit()
        return {"applied": True, "grants": result, "key_file_created": bool(raw)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    identity = parser.add_mutually_exclusive_group(required=True)
    identity.add_argument("--key-id", type=int)
    identity.add_argument("--issue-for-app", type=int, help="Existing gateway AuthorizedApp ID; not a blog target")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--app-key", choices=APP_KEYS, action="append", required=True)
    parser.add_argument("--permissions", choices=sorted(SCOPES), nargs="+", default=["read"])
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--revoke", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.revoke and args.issue_for_app:
        parser.error("--revoke requires an existing --key-id")
    try:
        print(json.dumps(asyncio.run(run(args))))
    except Exception as error:
        # No raw credentials, DB URLs, exception messages or tracebacks in operator output.
        print(json.dumps({"error_type": type(error).__name__, "message": "Provisioning failed. Check configuration; no key was printed."}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
