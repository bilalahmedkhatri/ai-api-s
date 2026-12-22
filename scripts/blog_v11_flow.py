"""One-article V1.1 operator workflow; all writes use the existing HTTP API."""

import copy
import hashlib
import json
import mimetypes
import uuid
from pathlib import Path

import httpx
from app.versions.blog_v1_1.config import APP_KEYS
from app.versions.blog_v1_1.contracts import PostCreate, PostUpdate


def reply(response):
    try:
        data = response.json()
    except ValueError:
        raise ValueError(f"HTTP {response.status_code}: expected a JSON response") from None
    if not response.is_success:
        raise ValueError(f"HTTP {response.status_code}: {data.get('detail', 'Request failed')}")
    return data


def replace_assets(value, assets):
    if isinstance(value, dict):
        result = {key: replace_assets(item, assets) for key, item in value.items()}
        reference = value.get("asset_id")
        if isinstance(reference, str) and reference.startswith("$"):
            if reference[1:] not in assets:
                raise ValueError(f"Unknown image reference: {reference}")
            result["asset_id"] = assets[reference[1:]]
        return result
    if isinstance(value, list):
        return [replace_assets(item, assets) for item in value]
    return value


def load_article(path):
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("Provide exactly one article object, not an array.")
    app = raw.pop("app_key", None)
    if app not in APP_KEYS:
        raise ValueError("Invalid app_key.")
    post_id = raw.pop("post_id", None)
    if post_id is not None and (type(post_id) is not int or post_id <= 0):
        raise ValueError("post_id must be a positive integer or null (create).")
    uploads = raw.pop("uploads", {})
    if not isinstance(uploads, dict):
        raise ValueError("uploads must be an object keyed by image reference.")
    files = {}
    for ref, item in uploads.items():
        if not ref or not isinstance(item, dict) or set(item) != {"path"}:
            raise ValueError("Each uploads entry must contain only path.")
        local = (path.parent / item["path"]).resolve()
        if not local.is_file():
            raise ValueError(f"Image file not found for reference {ref}: {local}")
        mime = mimetypes.guess_type(local.name)[0]
        if mime not in {"image/png", "image/jpeg", "image/webp"}:
            raise ValueError(f"Unsupported image type for {ref}.")
        if not 0 < local.stat().st_size <= 10 * 1024**2:
            raise ValueError(f"Image {ref} must be non-empty and at most 10 MiB.")
        files[ref] = (local, mime)
    preview = replace_assets(raw, {ref: index + 1 for index, ref in enumerate(files)})
    if post_id is None:
        PostCreate.model_validate(preview)
    else:
        PostUpdate.model_validate({"version": 1, **preview})
    return app, post_id, raw, files


def execute(client, root, app, post_id, template, files, state_path):
    """Persist upload receipts and fence ambiguous writes; never auto-repeat POST."""
    root = root.rstrip("/")
    base = f"{root}/api/v1.1/dashboard/blog"
    selected = f"{base}/apps/{app}"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock = state_path.with_suffix(".lock")
    with lock.open("x"):
        pass
    try:
        state = json.loads(state_path.read_text()) if state_path.exists() else {"uploads": {}}

        def save():
            temporary = state_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
            temporary.replace(state_path)

        if state.get("write_started"):
            raise ValueError("Previous write has an uncertain outcome. Check the posts API before retrying; "
                             f"receipt: {state_path}")
        if state.get("post_id"):
            return {"post": reply(client.get(f"{selected}/posts/{state['post_id']}"))["post"],
                    "already_processed": True}
        existing = reply(client.get(f"{selected}/posts/{post_id}"))["post"] if post_id else None
        if existing and template.get("version", existing["version"]) != existing["version"]:
            raise ValueError("The supplied version is stale. Reload the draft before editing.")
        creator = template.get("creator_id")
        if creator is not None:
            creators = reply(client.get(f"{selected}/creators"))["creators"]
            if creator not in {item["id"] for item in creators}:
                raise ValueError("Selected creator is unavailable for this app/account. Use --list-creators.")
        if template.get("status", existing["status"] if existing else "draft") == "published":
            profile = reply(client.get(f"{base}/profile"))
            if not profile["complete"]:
                raise ValueError("Complete the dashboard author profile first: " + ", ".join(profile["missing_fields"]))
        title = template.get("title") or (existing["title"] if existing else None)
        assets = {}
        for ref, (local, mime) in files.items():
            data = local.read_bytes()
            signature = hashlib.sha256(data).hexdigest()
            receipt = state["uploads"].setdefault(ref, {"token": str(uuid.uuid4()), "sha256": signature})
            if receipt["sha256"] != signature:
                raise ValueError(f"Image {ref} changed since upload. Use a new payload file.")
            save()
            if "asset_id" not in receipt:
                uploaded = reply(client.post(
                    f"{selected}/assets", params={"filename": local.name, "title": title},
                    headers={"Content-Type": mime, "Idempotency-Key": receipt["token"]},
                    content=data, timeout=httpx.Timeout(max(155, timeout), connect=10),
                ))
                receipt["asset_id"] = uploaded["asset"]["id"]
                save()
            assets[ref] = receipt["asset_id"]
        body = replace_assets(copy.deepcopy(template), assets)
        if existing:
            body["version"] = existing["version"]
            body = PostUpdate.model_validate(body).model_dump(mode="json", exclude_unset=True)
        else:
            body = PostCreate.model_validate(body).model_dump(mode="json", exclude_unset=True)
        state["write_started"] = True
        save()
        # A timeout/503 may happen after commit: leave the fence in place.
        response = client.request("PATCH" if existing else "POST",
                                  f"{selected}/posts/{post_id}" if existing else f"{selected}/posts",
                                  json=body)
        if response.status_code in {400, 401, 403, 404, 409, 413, 415, 422, 429}:
            state["write_started"] = False
            save()
        result = reply(response)
        state.update(post_id=result["post"]["id"], write_started=False)
        save()
        verified = reply(client.get(f"{selected}/posts/{state['post_id']}"))["post"]
        if verified["status"] != result["post"]["status"] or verified["version"] != result["post"]["version"]:
            raise ValueError("Post changed during read-back. Inspect it before another write.")
        result["verified"] = True
        return result
    finally:
        lock.unlink()


def run(args, token):
    timeout = getattr(args, "timeout", 120)
    with httpx.Client(timeout=httpx.Timeout(timeout, connect=10), follow_redirects=False, headers={
        "Authorization": f"Bearer {token}", "Origin": args.origin, "Accept": "application/json",
    }) as client:
        if args.list_creators:
            if args.list_creators not in APP_KEYS:
                raise ValueError("Invalid app key.")
            print(json.dumps(reply(client.get(
                f"{args.base_url.rstrip('/')}/api/v1.1/dashboard/blog/apps/{args.list_creators}/creators"
            )), indent=2))
            return 0
        app, post_id, template, files = load_article(args.payload)
        identity = json.dumps([str(args.payload.resolve()), args.base_url, args.payload.read_text(encoding="utf-8-sig")])
        name = hashlib.sha256(identity.encode()).hexdigest()
        state = Path(__file__).parent / ".blog-receipts" / f"{name}.json"
        result = execute(client, args.base_url, app, post_id, template, files, state)
        post = result["post"]
        print(json.dumps({"app": app, "id": post["id"], "status": post["status"],
                          "version": post["version"], "verified": result.get("verified", False),
                          "already_processed": result.get("already_processed", False),
                          "audit_recorded": result.get("audit_recorded")}))
        return 0
