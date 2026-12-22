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
