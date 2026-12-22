"""One-article workflow reuses existing JSON validation and image-reference binding."""

import hashlib
import json
import uuid
from pathlib import Path

from app.versions.blog_v1_1.contracts import PostCreate, PostUpdate
from scripts.blog_v11_flow import load_article, replace_assets

from .client import reply

REJECTED = {400, 401, 403, 404, 409, 413, 415, 422, 429}


def publish(client, payload: Path, receipt_dir: Path):
    app, post_id, template, files = load_article(payload)
    target = f"apps/{app}"
    # Keep the same fence across credential rotation. A replay still requires
    # server authorization to read the recorded post before returning success.
    identity = json.dumps([str(payload.resolve()), payload.read_text(encoding="utf-8-sig"),
                           str(client.base_url)])
    name = hashlib.sha256(identity.encode()).hexdigest()
    receipt_dir.mkdir(parents=True, exist_ok=True)
    path = receipt_dir / (name + ".json")
    lock = receipt_dir / (name + ".lock")
    with lock.open("x"):
        pass
    try:
        state = json.loads(path.read_text()) if path.exists() else {"uploads": {}}

        def save():
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
            temporary.replace(path)

        if state.get("pending"):
            raise ValueError(f"Uncertain previous write. Inspect the post before resolving receipt {path}.")
        if state.get("post_id"):
            got = reply(client.get(f"{target}/posts/{state['post_id']}"))["post"]
            return {"post": got, "already_processed": True, "receipt": str(path)}
        existing = reply(client.get(f"{target}/posts/{post_id}"))["post"] if post_id else None
        if existing and template.get("version", existing["version"]) != existing["version"]:
            raise ValueError("Stale version. Reload the article before saving.")
        if template.get("creator_id") is not None:
            profiles = reply(client.get(f"{target}/creators"))["creators"]
            if template["creator_id"] not in {profile["id"] for profile in profiles}:
                raise ValueError("Creator is not available in this app for this account.")
        if template.get("status", existing["status"] if existing else "draft") == "published":
            profile = reply(client.get(f"{target}/profile"))
            if not profile["complete"]:
                raise ValueError("Complete the automation owner's author profile before publishing.")
        title = template.get("title") or existing["title"]
        assets = {}
        for ref, (local, mime) in files.items():
            data = local.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            upload = state["uploads"].setdefault(ref, {"token": str(uuid.uuid4()), "sha256": sha})
            if upload["sha256"] != sha:
                raise ValueError(f"Image {ref} changed since upload; provide a new payload file.")
            save()
            if "asset_id" not in upload:
                result = reply(client.post(f"{target}/assets", content=data, timeout=155,
                    params={"filename": local.name, "title": title},
                    headers={"Content-Type": mime, "Idempotency-Key": upload["token"]}))
                upload["asset_id"] = result["asset"]["id"]
                save()
            assets[ref] = upload["asset_id"]
        body = replace_assets(template, assets)
        if existing:
            body["version"] = existing["version"]
        model = PostUpdate if existing else PostCreate
        body = model.model_validate(body).model_dump(mode="json", exclude_unset=True)
        state["pending"] = True
        save()
        response = client.request("PATCH" if existing else "POST",
                                  f"{target}/posts/{post_id}" if existing else f"{target}/posts", json=body)
        if response.status_code in REJECTED:
            state["pending"] = False
            save()
        result = reply(response)
        post = result["post"]
        state.update(post_id=post["id"], pending=False)
        save()
        got = reply(client.get(f"{target}/posts/{post['id']}"))["post"]
        if any(got.get(key) != post.get(key) for key in ("version", "status", "creator_id", "content_json", "cover_asset_id")):
            raise ValueError("Post changed during verification; inspect it before another write.")
        return {**result, "verified": True, "receipt": str(path)}
    finally:
        lock.unlink()
