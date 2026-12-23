"""Creator profile regressions use disposable SQLite databases and sessions only."""

# ruff: noqa: F811
import httpx
import pytest
import sqlalchemy as sa
from app.models.dashboard import Permission
from app.models.db_models import User
from app.versions.blog_v1_1.avatar import serializer
from app.versions.blog_v1_1.creator_migrate import upgrade_schema
from main import app

from tests.test_app_authorization import AsyncAdapter
from tests.test_blog_v1_1 import BASE, dashboard, storage, v11  # noqa: F401


@pytest.fixture
def creator_apps(v11, monkeypatch):
    async def execute(self, statement, params=None):
        return self.session.execute(statement, params)

    monkeypatch.setattr(AsyncAdapter, "execute", execute)
    engines, _, _ = v11
    for engine in engines.values():
        with engine.begin() as connection:
            upgrade_schema(connection)
            connection.execute(sa.text(
                "INSERT INTO creators(slug,name,role,bio,avatar) VALUES "
                "('william','William','Founder','William biography','https://media.test/william.webp'),"
                "('other','Other author','Editor','Other biography',NULL)"
            ))
    return engines


@pytest.mark.asyncio
async def test_selected_creator_roundtrip_isolated_from_account_other_creators_and_apps(creator_apps, dashboard):
    central, member, headers = dashboard
    owner = central.session.get(User, member.user_id)
    account_before = (owner.name, member.name, member.designation, member.description, member.avatar_url)
    url = BASE + "/apps/azeemlab/creators/1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        profile = await client.get(url, headers=headers)
        assert profile.status_code == 200, profile.text
        assert profile.json()["creator"]["bio"] == "William biography"
        updated = await client.patch(url, headers=headers, json={
            "name": "William James", "role": "Founder, Nexesz.com", "bio": "Updated biography",
            "department": "Editorial",
        })
        assert updated.status_code == 200, updated.text
        saved = updated.json()["creator"]
        assert saved["id"] == 1
        assert saved["slug"] == "william"
        assert saved["avatar"] == "https://media.test/william.webp"
        assert saved["bio"] == "Updated biography"
        assert (await client.get(url, headers=headers)).json()["creator"] == saved
        assert (await client.get(BASE + "/apps/azeemlab/creators/2", headers=headers)).json()["creator"]["bio"] == "Other biography"
        assert (await client.get(BASE + "/apps/ailettergen/creators/1", headers=headers)).json()["creator"]["name"] == "William"
        listing = (await client.get(BASE + "/apps/azeemlab/creators", headers=headers)).json()["creators"]
        assert any(item["id"] == 1 and item["name"] == "William James" for item in listing)
        missing = await client.patch(BASE + "/apps/azeemlab/creators/99999", headers=headers,
                                     json={"name": "No match", "role": "Editor"})
        assert missing.status_code == 404
    assert (owner.name, member.name, member.designation, member.description, member.avatar_url) == account_before


@pytest.mark.asyncio
async def test_admin_creates_profiles_with_unique_server_owned_slugs_and_verified_avatar(creator_apps, dashboard):
    _, member, headers = dashboard
    url = BASE + "/apps/azeemlab/creators"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        one = await client.post(url, headers=headers, json={"name": "New creator", "role": "Writer", "bio": "Bio"})
        two = await client.post(url, headers=headers, json={"name": "New creator", "role": "Writer"})
        assert one.status_code == two.status_code == 201, (one.text, two.text)
        assert one.json()["creator"]["slug"] != two.json()["creator"]["slug"]
        assert one.json()["creator"]["avatar"] is None
        avatar = f"https://media.test/blogs/authors/{member.id}/new-{'b' * 64}.webp"
        token = serializer().dumps({"membership_id": member.id, "url": avatar})
        updated = await client.patch(url + "/1", headers=headers, json={
            "name": "William", "role": "Founder", "avatar_url": avatar, "avatar_upload_token": token,
        })
        assert updated.status_code == 200, updated.text
        assert updated.json()["creator"]["avatar"] == avatar
        assert "avatar_upload_token" not in updated.json()["creator"]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"name": " ", "role": "Writer"},
    {"name": "Name", "role": " "},
    {"name": "Name", "role": "Writer", "slug": "client-owned"},
    {"name": "Name", "role": "Writer", "bio": "a" * 2001},
    {"name": "Name", "role": "Writer", "avatar_url": "https://media.test/unverified.png"},
    {"name": "Name", "role": "Writer", "avatar_url": "data:image/png;base64,AAAA"},
    {"name": "Name", "role": "Writer", "avatar_upload_token": "orphan-token"},
])
async def test_invalid_creator_input_never_changes_saved_record(creator_apps, dashboard, payload):
    _, _, headers = dashboard
    url = BASE + "/apps/azeemlab/creators/1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        before = (await client.get(url, headers=headers)).json()
        result = await client.patch(url, headers=headers, json=payload)
        assert result.status_code == 422, result.text
        assert (await client.get(url, headers=headers)).json() == before


@pytest.mark.asyncio
async def test_creator_profile_requires_live_admin_and_session_even_with_blog_grants(creator_apps, dashboard):
    central, member, headers = dashboard
    member.role = "member"
    for kind, resource in [("page", "blog-editor"), ("component", "blog.app.azeemlab"),
                           ("component", "blog.create"), ("component", "blog.update")]:
        central.add(Permission(membership_id=member.id, resource_type=kind, resource_key=resource, action="view"))
    central.session.commit()
    url = BASE + "/apps/azeemlab/creators"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(url + "/1", headers=headers)).status_code == 403
        assert (await client.post(url, headers=headers, json={"name": "Not allowed", "role": "Writer"})).status_code == 403
        assert (await client.patch(url + "/1", headers=headers, json={"name": "Not allowed", "role": "Writer"})).status_code == 403
        assert (await client.get(url + "/1")).status_code == 401
    with creator_apps["azeemlab"].connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM creators")).scalar_one() == 2
        assert connection.execute(sa.text("SELECT name FROM creators WHERE id=1")).scalar_one() == "William"


@pytest.mark.asyncio
async def test_creator_routes_do_not_migrate_older_apps(v11, dashboard):
    engines, _, _ = v11
    _, _, headers = dashboard
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for method, suffix, body in [("GET", "/1", None), ("POST", "", {"name": "New", "role": "Writer"}),
                                     ("PATCH", "/1", {"name": "New", "role": "Writer"})]:
            result = await client.request(method, BASE + "/apps/azeemlab/creators" + suffix,
                                          headers=headers, json=body)
            assert result.status_code == 503, result.text
    with engines["azeemlab"].connect() as connection:
        assert "creators" not in sa.inspect(connection).get_table_names()



@pytest.mark.asyncio
async def test_optional_creator_fields_preserve_existing_socials(creator_apps, dashboard):
    import json
    from app.versions.blog_v1_1.creator_profiles import creators
    _, _, headers = dashboard
    original = {"twitter": "https://x.com/original", "emailDesk": "mailto:editor@example.test", "legacy": {"preserve": True}}
    with creator_apps["azeemlab"].begin() as connection:
        connection.execute(creators.update().where(creators.c.id == 1).values(socials=json.dumps(original), verified=True))
    url = BASE + "/apps/azeemlab/creators/1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        before = (await client.get(url, headers=headers)).json()["creator"]
        assert before["verified"] is True
        assert before["socials"]["emailDesk"] == original["emailDesk"]
        result = await client.patch(url, headers=headers, json={
            "name": "William", "role": "Founder", "website_url": "https://creator.test",
            "socials": {"linkedin": "https://linkedin.com/in/william"},
        })
        assert result.status_code == 200, result.text
        saved = result.json()["creator"]
        assert saved["website_url"] == "https://creator.test"
        assert saved["verified"] is True
        assert saved["socials"]["twitter"] == original["twitter"]
        assert saved["socials"]["emailDesk"] == original["emailDesk"]
        assert (await client.get(url, headers=headers)).json()["creator"] == saved
        removed = await client.patch(url, headers=headers, json={
            "name": "William", "role": "Founder", "website_url": None,
            "socials": {"linkedin": None}, "verified": False,
        })
        assert removed.status_code == 200, removed.text
        assert removed.json()["creator"]["website_url"] is None
        assert removed.json()["creator"]["verified"] is False
        assert "linkedin" not in removed.json()["creator"]["socials"]
    with creator_apps["azeemlab"].connect() as connection:
        stored = connection.execute(sa.select(creators.c.socials).where(creators.c.id == 1)).scalar_one()
        assert stored == original


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [
    {"website_url": "javascript:alert(1)"}, {"website_url": "https://name:password@example.test"},
    {"socials": {"linkedin": "data:text/html,evil"}}, {"socials": {"bad/platform": "https://example.test"}},
    {"verified": "true"},
])
async def test_optional_creator_fields_reject_unsafe_input(creator_apps, dashboard, extra):
    _, _, headers = dashboard
    url = BASE + "/apps/azeemlab/creators/1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        before = (await client.get(url, headers=headers)).json()
        result = await client.patch(url, headers=headers, json={"name": "William", "role": "Founder", **extra})
        assert result.status_code == 422, result.text
        assert (await client.get(url, headers=headers)).json() == before


@pytest.mark.asyncio
async def test_created_verified_profile_roundtrip_and_non_admin_denial(creator_apps, dashboard):
    _, member, headers = dashboard
    url = BASE + "/apps/azeemlab/creators"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post(url, headers=headers, json={
            "name": "Verified creator", "role": "Editor", "verified": True,
            "website_url": "https://creator.test", "socials": {"github": "https://github.com/creator"},
        })
        assert result.status_code == 201, result.text
        saved = result.json()["creator"]
        assert saved["verified"] is True
        assert saved["website_url"] == "https://creator.test"
        listed = (await client.get(url, headers=headers)).json()["creators"]
        assert next(row for row in listed if row["id"] == saved["id"])["verified"] is True
        member.role = "member"
        dashboard[0].session.commit()
        denied = await client.patch(url + f"/{saved['id']}", headers=headers,
                                    json={"name": "Hacked", "role": "Editor", "verified": True})
        assert denied.status_code == 403


@pytest.mark.asyncio
async def test_date_sort_is_global_before_pagination_and_nulls_stay_last(creator_apps, dashboard):
    from datetime import UTC, datetime, timedelta
    from app.versions.blog_v1_1.schema import posts
    from tests.test_blog_v1_1 import create
    _, _, headers = dashboard
    base = datetime(2026, 1, 1, tzinfo=UTC)
    rows = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for index in range(26):
            result = await create(client, headers, title=f"Sorting post {index}")
            assert result.status_code == 201, result.text
            rows.append({"id": result.json()["post"]["id"], "created_at": base + timedelta(days=index // 2),
                         "updated_at": base + timedelta(days=26-index),
                         "published_at": base + timedelta(days=index) if index % 3 else None})
        with creator_apps["azeemlab"].begin() as connection:
            for row in rows:
                connection.execute(posts.update().where(posts.c.id == row["id"]).values(**{k:v for k,v in row.items() if k != "id"}))
        for field in ("created_at", "updated_at", "published_at"):
            for direction in ("asc", "desc"):
                ordered = sorted(rows, key=lambda row: row["id"], reverse=True)
                expected = sorted([r for r in ordered if r[field] is not None], key=lambda row: row[field], reverse=direction == "desc")
                expected += [r for r in ordered if r[field] is None]
                for page in (1, 2):
                    result = await client.get(BASE + "/apps/azeemlab/posts", headers=headers,
                                              params={"sort_by": field, "sort_order": direction, "page": page, "page_size": 5})
                    assert result.status_code == 200, result.text
                    assert [r["id"] for r in result.json()["items"]] == [r["id"] for r in expected[(page-1)*5:page*5]]
                    assert result.json()["total"] == 26
        for params in ({"sort_by": "title"}, {"sort_order": "desc; DROP TABLE blog_posts"}):
            assert (await client.get(BASE + "/apps/azeemlab/posts", headers=headers, params=params)).status_code == 422


def test_optional_profile_migration_is_additive_and_idempotent():
    from app.versions.blog_v1_1.creator_profile_migrate import upgrade_schema, verify_schema
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE blog_schema_version(version_num VARCHAR(32))")
        connection.exec_driver_sql("INSERT INTO blog_schema_version VALUES('blog_0004')")
        connection.exec_driver_sql("CREATE TABLE creators(id INTEGER PRIMARY KEY, name TEXT)")
        connection.exec_driver_sql("INSERT INTO creators VALUES(1,'Preserved creator')")
        assert upgrade_schema(connection)["added"] == ["socials", "verified"]
        assert upgrade_schema(connection)["added"] == []
        assert verify_schema(connection)["ready"] is True
        assert connection.execute(sa.text("SELECT name FROM creators WHERE id=1")).scalar_one() == "Preserved creator"
        assert connection.execute(sa.text("SELECT version_num FROM blog_schema_version")).scalar_one() == "blog_0004"
    engine.dispose()
