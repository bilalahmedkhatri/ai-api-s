"""Explicit automation route catalog; unrelated routes keep their policy."""

PREFIX = "/api/v1/blog-automation"
APP_PATH = PREFIX + "/apps/{app_key}"
OPERATIONS = {
    f"GET {APP_PATH}/profile": "read",
    f"GET {APP_PATH}/creators": "read",
    f"GET {APP_PATH}/posts": "read",
    f"GET {APP_PATH}/posts/{{identifier}}": "read",
    f"POST {APP_PATH}/posts": "create",
    f"PATCH {APP_PATH}/posts/{{identifier}}": "update",
    f"POST {APP_PATH}/assets": "create",
}
SCOPES = frozenset({"read", "upload", "create", "update", "publish"})
