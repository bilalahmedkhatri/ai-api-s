"""app/services/key_manager.py — DB-backed provider API key rotation service."""

import datetime
import logging
import math
from email.utils import parsedate_to_datetime

from sqlalchemy import case, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import decrypt_token, encrypt_token
from app.models.db_models import ProviderAPIKey

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# CRUD helpers
# ---------------------------------------------------------------------------


async def add_provider_key(
    db: AsyncSession,
    provider: str,
    plain_key: str,
    label: str,
    priority: int = 1,
    daily_limit: int | None = None,
) -> ProviderAPIKey:
    """
    Encrypt and save a new provider API key.
    Use label to differentiate multiple keys for the same provider
    (e.g. label='account-1', 'account-2').
    """
    encrypted = encrypt_token(plain_key)
    key_obj = ProviderAPIKey(
        provider=provider.lower().strip(),
        label=label.strip(),
        encrypted_key=encrypted,
        priority=priority,
        is_active=True,
        daily_limit=daily_limit,
        requests_today=0,
    )
    db.add(key_obj)
    await db.commit()
    await db.refresh(key_obj)
    logger.info("Added API key for provider=%s label=%s priority=%d", provider, label, priority)
    return key_obj


async def list_provider_keys(db: AsyncSession, provider: str) -> list[dict]:
    """Return all keys for a provider (decrypted key NOT included — only metadata)."""
    result = await db.execute(
        select(ProviderAPIKey)
        .where(ProviderAPIKey.provider == provider.lower())
        .order_by(ProviderAPIKey.priority.asc())
    )
    keys = result.scalars().all()
    today = _utc_now().date()
    return [_key_metadata(key, today) for key in keys]


async def toggle_key(db: AsyncSession, key_id: int, is_active: bool) -> bool:
    """Enable or disable a key by its ID."""
    result = await db.execute(
        update(ProviderAPIKey).where(ProviderAPIKey.id == key_id).values(is_active=is_active)
    )
    await db.commit()
    return result.rowcount > 0


async def delete_provider_key(db: AsyncSession, key_id: int) -> bool:
    """Permanently delete a key by its ID."""
    from sqlalchemy import delete as sql_delete

    result = await db.execute(sql_delete(ProviderAPIKey).where(ProviderAPIKey.id == key_id))
    await db.commit()
    return result.rowcount > 0


async def update_provider_key(
    db: AsyncSession,
    key_id: int,
    provider: str | None = None,
    label: str | None = None,
    plain_key: str | None = None,
    priority: int | None = None,
    daily_limit: int | None = None,
) -> dict | None:
    """
    Partially update a provider API key's metadata.
    - If plain_key is provided it will be re-encrypted before saving.
    - Only fields explicitly passed (non-None) will be updated.
    Returns the updated row as a dict, or None if key_id not found.
    """
    result = await db.execute(select(ProviderAPIKey).where(ProviderAPIKey.id == key_id))
    key = result.scalar_one_or_none()
    if not key:
        return None

    if provider is not None:
        key.provider = provider.strip().lower()
    if label is not None:
        key.label = label.strip()
    if plain_key is not None:
        key.encrypted_key = encrypt_token(plain_key)
        key.cooldown_until = None
    if priority is not None:
        key.priority = priority
    if daily_limit is not None:
        key.daily_limit = daily_limit

    await db.commit()
    await db.refresh(key)
    logger.info(
        "Updated provider key id=%d (provider=%s, label=%s)", key_id, key.provider, key.label
    )
    return _key_metadata(key, _utc_now().date())


def _key_metadata(key, today):
    count = key.requests_today if key.quota_day and key.quota_day >= today else 0
    return {
        "id": key.id,
        "provider": key.provider,
        "label": key.label,
        "priority": key.priority,
        "is_active": key.is_active,
        "daily_limit": key.daily_limit,
        "requests_today": count,
        "is_within_limit": key.daily_limit is None or count < key.daily_limit,
        "last_used_at": key.last_used_at.isoformat() if key.last_used_at else None,
        "created_at": key.created_at.isoformat(),
    }


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _stale_day(day):
    return (ProviderAPIKey.quota_day.is_(None)) | (ProviderAPIKey.quota_day < day)


def _daily_count(day):
    return case((_stale_day(day), 0), else_=ProviderAPIKey.requests_today)


def _daily_slot(day):
    return {
        "requests_today": _daily_count(day) + 1,
        "quota_day": case((_stale_day(day), day), else_=ProviderAPIKey.quota_day),
    }


def _eligible(provider, now):
    return (
        ProviderAPIKey.provider == provider,
        ProviderAPIKey.is_active.is_(True),
        or_(ProviderAPIKey.cooldown_until.is_(None), ProviderAPIKey.cooldown_until <= now),
        or_(
            ProviderAPIKey.daily_limit.is_(None),
            _daily_count(now.date()) < ProviderAPIKey.daily_limit,
        ),
    )


async def reset_daily_counts(db: AsyncSession, provider: str | None = None, *, force=False) -> int:
    """Advance only older UTC counters unless an admin explicitly requests a reset."""
    today = _utc_now().date()
    statement = update(ProviderAPIKey)
    if provider:
        statement = statement.where(ProviderAPIKey.provider == provider.lower())
    if not force:
        statement = statement.where(_stale_day(today))
    result = await db.execute(statement.values(requests_today=0, quota_day=today))
    await db.commit()
    logger.info(
        "Reset daily counters for %d keys (provider=%s)", result.rowcount, provider or "all"
    )
    return result.rowcount


def _provider_key_claim_statement(provider: str, *, excluded=()):
    now = _utc_now()
    eligible = _eligible(provider, now)
    selected = (
        select(ProviderAPIKey.id)
        .where(*eligible, ProviderAPIKey.id.not_in(excluded))
        .order_by(
            ProviderAPIKey.total_count,
            _daily_count(now.date()),
            ProviderAPIKey.priority,
            ProviderAPIKey.id.desc(),
        )
        .limit(2)
        .with_for_update(skip_locked=True)
    )
    return (
        update(ProviderAPIKey)
        .where(ProviderAPIKey.id.in_(selected), *eligible)
        .values(total_count=ProviderAPIKey.total_count + 1, **_daily_slot(now.date()))
        .returning(
            ProviderAPIKey.id,
            ProviderAPIKey.encrypted_key,
            ProviderAPIKey.total_count,
            ProviderAPIKey.requests_today,
            ProviderAPIKey.priority,
        )
        .execution_options(synchronize_session=False)
    )


async def claim_provider_keys(db: AsyncSession, provider: str) -> list[str]:
    """Atomically allocate up to two least-used decryptable keys."""
    excluded = set()
    provider = provider.strip().lower()
    try:
        while True:
            rows = (
                await db.execute(_provider_key_claim_statement(provider, excluded=excluded))
            ).all()
            rows.sort(key=lambda row: (row.total_count, row.requests_today, row.priority, -row.id))
            keys = []
            for row in rows:
                plain = _decrypt_key(row.id, row.encrypted_key)
                if plain is None:
                    excluded.add(row.id)
                else:
                    keys.append(plain)
            if len(keys) == len(rows):
                if excluded and not keys:
                    raise ValueError("No stored credential could be decrypted")
                await db.commit()
                return keys
            # Undo the entire allocation before reselecting without corrupt rows.
            await db.rollback()
    except Exception:
        await db.rollback()
        raise


def _decrypt_key(key_id, ciphertext):
    try:
        plaintext = decrypt_token(ciphertext)
        if plaintext:
            return plaintext
    except Exception:
        pass
    logger.warning("Provider key decryption failed key_id=%d", key_id)
    return None


async def get_next_available_key(
    db: AsyncSession,
    provider: str,
    after_id: int | None = None,
    *,
    reserve: bool = False,
    exclude_ids=(),
    only_id: int | None = None,
) -> tuple[int, str] | None:
    """Select by priority (or TTS cursor) and optionally reserve exactly one slot."""
    provider = provider.strip().lower()
    statement = (
        select(ProviderAPIKey.id, ProviderAPIKey.encrypted_key)
        .where(*_eligible(provider, _utc_now()), ProviderAPIKey.id.not_in(exclude_ids))
        .order_by(ProviderAPIKey.priority, ProviderAPIKey.id)
    )
    if only_id is not None:
        statement = statement.where(ProviderAPIKey.id == only_id)
    result = await db.execute(statement)
    keys = result.all()
    if after_id is not None:
        keys.sort(key=lambda key: (key.id <= after_id, key.id))
    for key_id, ciphertext in keys:
        plain = _decrypt_key(key_id, ciphertext)
        if plain is None:
            continue
        if not reserve:
            return key_id, plain
        now = _utc_now()
        result = await db.execute(
            update(ProviderAPIKey)
            .where(
                ProviderAPIKey.id == key_id,
                ProviderAPIKey.encrypted_key == ciphertext,
                *_eligible(provider, now),
            )
            .values(**_daily_slot(now.date()))
            .returning(ProviderAPIKey.id)
            .execution_options(synchronize_session=False)
        )
        selected = result.scalar_one_or_none()
        await db.commit()
        if selected is not None:
            return key_id, plain
    if reserve:
        await db.commit()
    return None


async def mark_key_used(db: AsyncSession, key_id: int, *, reserved: bool = False) -> None:
    """Record successful use; only legacy non-reserving callers increment here."""
    now = _utc_now()
    values = {} if reserved else _daily_slot(now.date())
    await db.execute(
        update(ProviderAPIKey)
        .where(ProviderAPIKey.id == key_id)
        .values(last_used_at=now, **values)
        .execution_options(synchronize_session=False)
    )
    await db.commit()


def retry_after_seconds(value, now, *, default: int = 60) -> int:
    """Use HTTP delta-seconds or an HTTP-date, with a 15-minute ceiling."""
    if not isinstance(value, str):
        return default
    value = value.strip()
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0")
        return min(int(digits or "0"), 900) if len(digits) <= 3 else 900
    try:
        until = parsedate_to_datetime(value)
        if until.tzinfo is None:
            until = until.replace(tzinfo=datetime.UTC)
        seconds = math.ceil((until - now).total_seconds())
        return min(seconds, 900) if seconds >= 0 else default
    except (TypeError, ValueError, OverflowError):
        return default


def provider_status(error):
    response = getattr(error, "response", None)
    for value in (getattr(response, "status_code", None), getattr(error, "status_code", None)):
        if type(value) is int and 400 <= value <= 599:
            return value
    return None


def provider_retry_after(source):
    response = getattr(source, "response", None)
    for candidate in (response, source):
        headers = getattr(candidate, "headers", None)
        if headers:
            for name, value in headers.items():
                if name.lower() == "retry-after":
                    return value
    return None


async def cool_rejected_key(db, key_id, error) -> bool:
    """Record a key rejection while keeping generic service errors model-scoped."""
    status = provider_status(error)
    if status not in {401, 403, 429}:
        return False
    try:
        await mark_key_quota_exceeded(
            db,
            key_id,
            retry_after=provider_retry_after(error),
            default_seconds=60 if status == 429 else 300,
        )
    except Exception as exc:
        await db.rollback()
        logger.warning("Provider cooldown persistence failed error_type=%s", type(exc).__name__)
    return True


async def mark_key_quota_exceeded(
    db: AsyncSession,
    key_id: int,
    *,
    retry_after=None,
    confirmed_daily_reset: datetime.datetime | None = None,
    default_seconds=60,
) -> None:
    """Exclude the key temporarily without changing quota counters or activation.

    Pass an explicit reset instant only for a trusted signal identifying a
    key-wide daily exhaustion. The upstream quota day need not be UTC.
    """
    now = _utc_now()
    seconds = retry_after_seconds(retry_after, now, default=default_seconds)
    until = now + datetime.timedelta(seconds=seconds)
    if confirmed_daily_reset is not None and confirmed_daily_reset.utcoffset() is not None:
        until = max(until, confirmed_daily_reset.astimezone(datetime.UTC))
    await db.execute(
        update(ProviderAPIKey)
        .where(
            ProviderAPIKey.id == key_id,
            or_(ProviderAPIKey.cooldown_until.is_(None), ProviderAPIKey.cooldown_until < until),
        )
        .values(cooldown_until=until)
        .execution_options(synchronize_session=False)
    )
    await db.commit()


async def get_key_for_model(
    db: AsyncSession, model_name: str, *, reserve=False
) -> tuple[int, str] | None:
    """
    Look up an AIModel in DB to determine its provider, then fetch the
    highest-priority available decrypted ProviderAPIKey for that provider.
    """
    from app.models.db_models import AIModel

    result = await db.execute(
        select(AIModel).where(AIModel.name == model_name, AIModel.is_active.is_(True))
    )
    model = result.scalar_one_or_none()
    if not model and "/" in model_name:
        # Fallback to search without provider prefix
        clean_name = model_name.rsplit("/", maxsplit=1)[-1]
        result = await db.execute(
            select(AIModel).where(
                AIModel.name.ilike(f"%{clean_name}%"), AIModel.is_active.is_(True)
            )
        )
        model = result.scalars().first()

    provider = (
        model.provider
        if model
        else (model_name.split("/", maxsplit=1)[0] if "/" in model_name else "groq")
    )
    return await get_next_available_key(db, provider, reserve=reserve)
