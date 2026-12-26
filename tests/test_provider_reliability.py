"""Phase 1 behavior using synthetic keys, controlled clocks and isolated transports."""

import datetime
import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
from email.utils import format_datetime
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.config import settings
from app.models.db_models import AIModel, ModelEndpoint, ProviderAPIKey
from app.services import generation, key_manager, model_router, replicate_chat
from main import app
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import Session

from tests import test_generation
from tests.test_app_authorization import AsyncAdapter
from tests.test_generation import result

setup_generation = test_generation.setup_generation

NOW = datetime.datetime(2026, 12, 26, 23, 58, tzinfo=datetime.UTC)
GEMINI = "gemini/gemini-3.5-flash-lite"
ADMIN = {"X-Cron-Secret": "test-only-admin"}


@pytest.fixture
def clock(monkeypatch):
    ticks = [NOW]
    monkeypatch.setattr(key_manager, "_utc_now", lambda: ticks[0])
    return ticks


def add_key(db, label, *, provider="gemini", **fields):
    row = ProviderAPIKey(
        provider=provider, label=label, encrypted_key=f"test-key-{label}", **fields
    )
    db.session.add(row)
    db.session.commit()
    return row


def rejection(status):
    req = httpx.Request("POST", "https://provider.test/generate")
    return httpx.HTTPStatusError(
        "private test error", request=req, response=httpx.Response(status, request=req)
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        ("25", 25),
        (None, 60),
        ("junk", 60),
        ("-4", 60),
        ("9999999999999999", 900),
        ("0", 0),
        (format_datetime(NOW + datetime.timedelta(seconds=55)), 55),
        (format_datetime(NOW - datetime.timedelta(seconds=1)), 60),
    ],
)
def test_retry_after(value, expected):
    assert key_manager.retry_after_seconds(value, NOW) == expected


@pytest.mark.parametrize(
    "hosted,expected",
    [
        (None, True),
        ({"mode": "chat"}, True),
        ({"mode": "chat", "max_input_tokens": 128000, "max_output_tokens": 512}, False),
        ({"mode": "chat", "max_input_tokens": 256, "max_output_tokens": 16384}, False),
    ],
)
def test_replicate_budget_uses_only_the_verified_base_mapping(monkeypatch, hosted, expected):
    if hosted is None:
        monkeypatch.delitem(
            model_router.litellm.model_cost, replicate_chat.HOSTED_GPT, raising=False
        )
    else:
        monkeypatch.setitem(model_router.litellm.model_cost, replicate_chat.HOSTED_GPT, hosted)
    known = AIModel(
        provider="replicate",
        name="openai/gpt-4o-mini",
    )
    unknown = AIModel(provider="replicate", name="unverified-owner/gpt-4o-mini")
    assert generation._fits_budget(known, "Hello") is expected
    assert generation._fits_budget(unknown, "Hello") is False


@pytest.mark.parametrize("daily_limit", [None, 3])
async def test_cooldown_persists_and_never_consumes_the_rest_of_quota(
    unit_db, clock, monkeypatch, daily_limit
):
    monkeypatch.setattr(key_manager, "decrypt_token", lambda value: value)
    first = add_key(unit_db, "first", daily_limit=daily_limit, quota_day=NOW.date())
    second = add_key(unit_db, "second", priority=2, quota_day=NOW.date())
    other = add_key(unit_db, "other", provider="groq", quota_day=NOW.date())
    assert (await key_manager.get_next_available_key(unit_db, "gemini", reserve=True))[
        0
    ] == first.id
    await key_manager.mark_key_quota_exceeded(unit_db, first.id, retry_after="90")
    await key_manager.mark_key_quota_exceeded(unit_db, first.id, retry_after="10")
    with Session(unit_db.get_bind()) as session:
        new_db = AsyncAdapter(session)
        assert (await key_manager.get_next_available_key(new_db, "gemini"))[0] == second.id
        assert (await key_manager.get_next_available_key(new_db, "groq"))[0] == other.id
        row = session.get(ProviderAPIKey, first.id)
        assert (row.is_active, row.requests_today, row.total_count) == (True, 1, 0)
        assert row.cooldown_until.replace(tzinfo=datetime.UTC) == NOW + datetime.timedelta(
            seconds=90
        )
        clock[0] += datetime.timedelta(seconds=90)
        assert (await key_manager.get_next_available_key(new_db, "gemini", reserve=True))[
            0
        ] == first.id
    await key_manager.mark_key_used(unit_db, first.id, reserved=True)
    unit_db.session.refresh(first)
    assert (first.requests_today, first.total_count) == (2, 0)
    assert first.last_used_at.replace(tzinfo=datetime.UTC) == clock[0]


async def test_missed_cron_and_explicit_daily_exhaustion_are_separate(unit_db, clock, monkeypatch):
    monkeypatch.setattr(key_manager, "decrypt_token", lambda value: value)
    active = add_key(
        unit_db, "exhausted", daily_limit=1, requests_today=1, total_count=8, quota_day=NOW.date()
    )
    disabled = add_key(unit_db, "disabled", is_active=False, requests_today=7, quota_day=NOW.date())
    zero = add_key(unit_db, "zero", daily_limit=0, quota_day=NOW.date())
    assert await key_manager.get_next_available_key(unit_db, "gemini", reserve=True) is None
    await key_manager.mark_key_quota_exceeded(
        unit_db, active.id, confirmed_daily_reset=NOW + datetime.timedelta(minutes=2)
    )
    assert await key_manager.reset_daily_counts(unit_db) == 0
    clock[0] += datetime.timedelta(minutes=2)
    assert (await key_manager.get_next_available_key(unit_db, "gemini", reserve=True))[
        0
    ] == active.id
    assert await key_manager.reset_daily_counts(unit_db) == 2
    assert await key_manager.reset_daily_counts(unit_db) == 0
    unit_db.session.expire_all()
    assert (active.requests_today, active.total_count, active.daily_limit) == (1, 8, 1)
    assert (disabled.is_active, disabled.requests_today) == (False, 0)
    assert zero.daily_limit == 0
    assert await key_manager.get_next_available_key(unit_db, "gemini", reserve=True) is None


async def test_force_reset_does_not_clear_cooldown_or_reenable(unit_db, clock, monkeypatch):
    monkeypatch.setattr(settings, "cron_secret", ADMIN["X-Cron-Secret"])
    row = add_key(unit_db, "disabled", requests_today=5, is_active=False, quota_day=NOW.date())
    await key_manager.mark_key_quota_exceeded(unit_db, row.id)
    path = "/api/v1/keys/provider/reset-daily"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.post(path)).status_code == 401
        assert (
            await client.post(path, headers=ADMIN, params={"provider": "x/y"})
        ).status_code == 422
        response = await client.post(path, headers=ADMIN)
    assert response.json() == {"status": "reset", "keys_affected": 1, "provider": "all"}
    unit_db.session.refresh(row)
    assert not row.is_active and row.requests_today == 0 and row.cooldown_until is not None


@pytest.mark.parametrize(
    "path", ["/api/v1/keys/provider/reset-daily", "/api/v1/cron/reset-daily-keys"]
)
async def test_reset_failure_is_sanitized(clock, monkeypatch, path, caplog):
    from app.api.v1 import cron
    from app.api.v1.keys import router

    monkeypatch.setattr(settings, "cron_secret", ADMIN["X-Cron-Secret"])
    module = cron if "/cron/" in path else router
    monkeypatch.setattr(
        module, "reset_daily_counts", AsyncMock(side_effect=RuntimeError("private db detail"))
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(path, headers=ADMIN)
    assert response.status_code == 500 and response.json() == {"detail": "Daily key reset failed"}
    assert "private db detail" not in caplog.text


@pytest.mark.parametrize("change", ["disable", "cooldown"])
async def test_selection_rechecks_admin_disable_or_cooldown_before_reservation(
    unit_db, clock, monkeypatch, change
):
    first = add_key(unit_db, "first", quota_day=NOW.date())
    second = add_key(unit_db, "second", quota_day=NOW.date(), priority=2)

    def decrypt(value):
        if value == "test-key-first":
            # Simulate a committed change in the selection-to-reservation gap.
            if change == "disable":
                first.is_active = False
            else:
                first.cooldown_until = NOW + datetime.timedelta(minutes=5)
            unit_db.session.commit()
        return value

    monkeypatch.setattr(key_manager, "decrypt_token", decrypt)
    assert (await key_manager.get_next_available_key(unit_db, "gemini", reserve=True))[
        0
    ] == second.id
    assert first.requests_today == 0


def test_rollover_and_reservation_race(tmp_path, clock, monkeypatch):
    import asyncio

    monkeypatch.setattr(key_manager, "decrypt_token", lambda value: value)
    engine = create_engine(
        "sqlite:///" + str(tmp_path / "rollover.sqlite"), connect_args={"timeout": 30}
    )
    ProviderAPIKey.__table__.create(engine)
    with Session(engine) as session:
        add_key(
            AsyncAdapter(session),
            "today",
            daily_limit=3,
            requests_today=3,
            quota_day=NOW.date() - datetime.timedelta(days=1),
        )
    barrier = Barrier(5)

    def run(index):
        with Session(engine) as session:
            db = AsyncAdapter(session)
            barrier.wait(timeout=10)
            if index == 0:
                asyncio.run(key_manager.reset_daily_counts(db))
                return False
            return (
                asyncio.run(key_manager.get_next_available_key(db, "gemini", reserve=True))
                is not None
            )

    try:
        with ThreadPoolExecutor(max_workers=5) as executor:
            assert sum(executor.map(run, range(5))) == 3
        with engine.connect() as connection:
            counts = connection.execute(
                select(
                    ProviderAPIKey.quota_day,
                    ProviderAPIKey.requests_today,
                    ProviderAPIKey.total_count,
                )
            ).one()
            assert counts == (NOW.date(), 3, 0)
    finally:
        engine.dispose()


def test_additive_migration_preserves_legacy_data():
    file = Path(__file__).parents[1] / "alembic/versions/b761ca2b01ef_provider_key_availability.py"
    spec = importlib.util.spec_from_file_location("test_provider_migration", file)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE provider_api_keys "
                "(id INTEGER PRIMARY KEY, encrypted_key TEXT, is_active BOOLEAN, "
                "requests_today INTEGER, total_count INTEGER)"
            )
        )
        connection.execute(
            text("INSERT INTO provider_api_keys VALUES (7, 'fake-ciphertext', 0, 4, 9)")
        )
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        row = connection.execute(text("SELECT * FROM provider_api_keys")).one()
        assert row[:5] == (7, "fake-ciphertext", 0, 4, 9)
        assert row.quota_day and row.cooldown_until is None
        migration.downgrade()
        assert len(inspect(connection).get_columns("provider_api_keys")) == 5
        assert connection.execute(text("SELECT * FROM provider_api_keys")).one() == row[:5]
    engine.dispose()


@pytest.mark.parametrize("failed_status", [401, 429])
async def test_direct_rotation_excludes_rejected_key(setup_generation, failed_status):
    client, headers, call, db, _ = setup_generation
    add_key(db, "alternate", provider="openai", priority=2)
    call.side_effect = [rejection(failed_status), result()]
    response = await client.post("/api/v1/generate/", headers=headers, json={"prompt": "Hello"})
    assert response.status_code == 200
    assert [request.kwargs["api_key"] for request in call.await_args_list] == [
        "fake-secret",
        "test-key-alternate",
    ]
    db.session.expire_all()
    keys = db.session.scalars(select(ProviderAPIKey).order_by(ProviderAPIKey.priority)).all()
    assert [(k.requests_today, k.total_count, k.is_active) for k in keys] == [
        (1, 0, True),
        (1, 0, True),
    ]
    assert keys[0].cooldown_until is not None and keys[1].last_used_at is not None


@pytest.mark.parametrize("hosted_status", [201, 402, 429])
async def test_hosted_replicate_wire_contract_and_gemini_fallback(
    setup_generation, monkeypatch, hosted_status
):
    client, headers, call, db, _ = setup_generation
    name = replicate_chat.HOSTED_GPT
    db.add(AIModel(provider="replicate", name=name))
    gemini = AIModel(provider="gemini", name=GEMINI)
    db.add(gemini)
    await db.flush()
    db.add(
        ModelEndpoint(ai_model_id=gemini.id, model_type="chat", adapter="litellm", is_active=True)
    )
    await db.commit()
    add_key(db, "hosted", provider="replicate")
    add_key(db, "google")
    monkeypatch.setitem(model_router.litellm.model_cost, name, {"mode": "chat"})
    call.side_effect = [rejection(503), result("Gemini answer")]
    posts = []
    prompt = "Bonjour\nمرحبا!\n" * 1000

    def provider(request):
        posts.append(request)
        return httpx.Response(
            hosted_status,
            headers={"Retry-After": "25"},
            json={"status": "succeeded", "output": ["Réponse\n", "مرحبا"]},
        )

    http_client = httpx.AsyncClient
    monkeypatch.setattr(
        replicate_chat,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: http_client(
                transport=httpx.MockTransport(provider), **kwargs
            ),
        ),
    )
    monkeypatch.setattr(replicate_chat.litellm, "token_counter", lambda **kwargs: 12)
    response = await client.post("/api/v1/generate/", headers=headers, json={"prompt": prompt})
    assert response.status_code == 200, response.text
    assert len(posts) == 1
    assert posts[0].url.path == "/v1/models/openai/gpt-4o-mini/predictions"
    assert posts[0].headers["authorization"] == "Token test-key-hosted"
    assert json.loads(posts[0].content) == {
        "input": {
            "system_prompt": generation.OUTPUT_INSTRUCTIONS,
            "prompt": prompt,
            "max_completion_tokens": settings.generation_max_output_tokens,
        },
    }
    if hosted_status == 201:
        assert (
            response.json()["answer"] == "Réponse\nمرحبا"
            and response.json()["finish_reason"] == "unknown"
        )
        assert call.await_count == 1
    else:
        assert response.json()["answer"] == "Gemini answer"
        assert [c.kwargs["model"] for c in call.await_args_list] == ["openai/gpt-4o-mini", GEMINI]


async def test_bookkeeping_failure_does_not_replace_success(setup_generation, monkeypatch):
    client, headers, call, _, _ = setup_generation
    monkeypatch.setattr(
        generation, "mark_key_used", AsyncMock(side_effect=RuntimeError("private DB"))
    )
    response = await client.post("/api/v1/generate/", headers=headers, json={"prompt": "Hello"})
    assert response.status_code == 200 and response.json()["answer"] == "Generated\ntext"
    assert call.await_count == 1


@pytest.mark.parametrize(
    "variant",
    ["inactive", "endpoint-disabled", "tts", "live", "budget", "missing", "exhausted", "cooldown"],
)
async def test_gemini_text_fallback_requires_compatible_catalog_endpoint_and_key(
    setup_generation, monkeypatch, variant
):
    client, headers, call, db, _ = setup_generation
    name = {
        "tts": "gemini/gemini-2.5-flash-preview-tts",
        "live": "gemini/gemini-2.5-flash-native-audio-latest",
    }.get(variant, GEMINI)
    row = AIModel(provider="gemini", name=name, is_active=variant != "inactive")
    db.add(row)
    await db.flush()
    db.add(
        ModelEndpoint(
            ai_model_id=row.id,
            model_type="chat",
            adapter="litellm",
            is_active=variant != "endpoint-disabled",
        )
    )
    await db.commit()
    if variant != "missing":
        key = add_key(db, "google", daily_limit=0 if variant == "exhausted" else None)
        if variant == "cooldown":
            await key_manager.mark_key_quota_exceeded(db, key.id)
    if variant == "budget":
        monkeypatch.setitem(
            model_router.litellm.model_cost,
            name,
            {
                "mode": "chat",
                "max_input_tokens": 10,
                "max_output_tokens": 10000,
            },
        )
    monkeypatch.setattr(settings, "gemini_api_key", "fake-environment-fallback-must-not-be-used")
    call.side_effect = rejection(503)
    response = await client.post(
        "/api/v1/generate/", headers=headers, json={"prompt": "Write a letter."}
    )
    assert (
        response.status_code == 503 and response.json()["detail"]["code"] == "provider_unavailable"
    )
    assert [c.kwargs["model"] for c in call.await_args_list] == [
        "openai/gpt-4o-mini",
        "openai/gpt-4o",
    ]


@pytest.mark.parametrize("phase", ["post", "poll", "poll-payment-required"])
async def test_replicate_uncertain_failure_is_never_resubmitted(
    setup_generation, monkeypatch, phase
):
    client, headers, call, db, _ = setup_generation
    db.add(AIModel(provider="replicate", name=replicate_chat.HOSTED_GPT))
    await db.commit()
    add_key(db, "hosted", provider="replicate")
    add_key(db, "google")
    db.add(AIModel(provider="gemini", name=GEMINI))
    await db.commit()
    call.side_effect = rejection(503)
    requests = []

    def provider(request):
        requests.append(request.method)
        if phase != "post" and request.method == "POST":
            return httpx.Response(201, json={"id": "fixture", "status": "processing"})
        if phase == "poll-payment-required":
            return httpx.Response(402)
        raise httpx.RemoteProtocolError("private protocol failure", request=request)

    http_client = httpx.AsyncClient
    monkeypatch.setattr(
        replicate_chat,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: http_client(
                transport=httpx.MockTransport(provider), **kwargs
            ),
        ),
    )
    response = await client.post(
        "/api/v1/generate/", headers=headers, json={"prompt": "Write a letter."}
    )
    expected = (
        (503, "generation_unavailable")
        if phase == "poll-payment-required"
        else (502, "provider_connection_error")
    )
    assert (response.status_code, response.json()["detail"]["code"]) == expected
    assert call.await_count == 1
    assert requests == (["POST"] if phase == "post" else ["POST", "GET"])


@pytest.mark.parametrize("broken_transport", [False, True])
async def test_gemini_adapter_submits_once_with_database_key(monkeypatch, broken_transport):
    requests = []

    def provider(request):
        requests.append(request)
        if broken_transport:
            raise httpx.RemoteProtocolError("synthetic protocol failure", request=request)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": "Gemini reply"}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 7,
                    "candidatesTokenCount": 2,
                    "totalTokenCount": 9,
                },
            },
        )

    monkeypatch.setattr(
        model_router.SingleSubmissionHTTPHandler,
        "create_client",
        lambda self, **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    )
    arguments = {
        "model": GEMINI,
        "api_key": "fixture-db-only-key",
        "max_tokens": 2048,
        "timeout": 2,
        "messages": [
            {"role": "system", "content": "System fixture"},
            {"role": "user", "content": "Bonjour\nمرحبا"},
        ],
    }
    if broken_transport:
        with pytest.raises(model_router.litellm.APIConnectionError):
            await model_router.complete_chat(**arguments)
    else:
        response = await model_router.complete_chat(**arguments)
        assert response.choices[0].message.content == "Gemini reply"
        assert response.usage.prompt_tokens == 7
    assert len(requests) == 1 and requests[0].method == "POST"
    assert requests[0].headers["x-goog-api-key"] == "fixture-db-only-key"
    payload = json.loads(requests[0].content)
    assert payload["generationConfig"]["max_output_tokens"] == 2048
    assert payload["system_instruction"]["parts"][0]["text"] == "System fixture"
    assert payload["contents"][0]["parts"][0]["text"] == "Bonjour\nمرحبا"


async def test_provider_key_crud_and_claim_remain_admin_only_and_confidential(
    unit_db, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "cron_secret", ADMIN["X-Cron-Secret"])
    monkeypatch.setattr(key_manager, "encrypt_token", lambda plain: "test-encrypted:" + plain[::-1])
    monkeypatch.setattr(key_manager, "decrypt_token", lambda cipher: cipher.split(":", 1)[1][::-1])
    root = "/api/v1/keys/provider"
    secret = "test-plain-provider-key"
    payload = {"provider": "gemini", "plain_key": secret, "label": "fixture", "daily_limit": 2}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.post(root, json=payload)).status_code == 401
        created = await client.post(root, json=payload, headers=ADMIN)
        assert created.status_code == 201 and secret not in created.text
        key_id = created.json()["id"]
        location = f"{root}/{key_id}"
        assert secret not in unit_db.session.get(ProviderAPIKey, key_id).encrypted_key
        listing = await client.get(f"{root}/gemini", headers=ADMIN)
        assert (
            listing.status_code == 200
            and listing.json()["count"] == 1
            and secret not in listing.text
        )
        changed = await client.patch(location, headers=ADMIN, json={"priority": 5})
        assert (
            changed.status_code == 200
            and changed.json()["priority"] == 5
            and secret not in changed.text
        )
        claimed = await client.post(f"{root}/gemini/claim", headers=ADMIN)
        assert claimed.status_code == 200 and claimed.json() == [secret]
        assert claimed.headers["cache-control"] == "no-store"
        assert (
            await client.patch(f"{location}/toggle", params={"is_active": "false"}, headers=ADMIN)
        ).status_code == 200
        assert (await client.post(f"{root}/gemini/claim", headers=ADMIN)).status_code == 409
        assert (await client.delete(location)).status_code == 401
        assert (await client.delete(location, headers=ADMIN)).status_code == 200
    assert secret not in caplog.text


@pytest.mark.parametrize(
    "variant", ["absent", "cooldown", "exhausted", "zero-limit", "inactive", "corrupt"]
)
async def test_direct_unusable_pools_never_call_a_provider(setup_generation, monkeypatch, variant):
    client, headers, call, db, _ = setup_generation
    row = db.session.scalars(select(ProviderAPIKey)).one()
    if variant == "absent":
        db.session.delete(row)
    elif variant == "cooldown":
        await key_manager.mark_key_quota_exceeded(db, row.id)
    elif variant == "exhausted":
        row.requests_today = row.daily_limit = 1
    elif variant == "zero-limit":
        row.daily_limit = 0
    elif variant == "inactive":
        row.is_active = False
    else:
        monkeypatch.setattr(
            key_manager, "decrypt_token", Mock(side_effect=ValueError("private ciphertext error"))
        )
    await db.commit()
    response = await client.post(
        "/api/v1/generate/", headers=headers, json={"prompt": "Write a letter."}
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "no_provider_key"
    call.assert_not_awaited()


async def test_other_catalog_provider_remains_reachable(setup_generation, monkeypatch):
    client, headers, call, db, _ = setup_generation
    name = "groq/test-chat"
    db.add(AIModel(provider="groq", name=name))
    await db.commit()
    add_key(db, "other", provider="groq")
    monkeypatch.setitem(
        model_router.litellm.model_cost,
        name,
        {
            "mode": "chat",
            "max_input_tokens": 20000,
            "max_output_tokens": 4000,
        },
    )
    call.side_effect = [rejection(503), rejection(503), result("Other provider reply")]
    response = await client.post(
        "/api/v1/generate/", headers=headers, json={"prompt": "Write a letter."}
    )
    assert response.status_code == 200 and response.json()["answer"] == "Other provider reply"
    assert call.await_args.kwargs["model"] == name
