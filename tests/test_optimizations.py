import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config import Config
from database.db_manager import DatabaseManager
from handlers import callback_handler
from services import ai_service as ai_service_module
from services import moderation, thread_manager


def test_config_removed_unused_ai_review_threshold():
    assert not hasattr(Config, "AI_REVIEW_THRESHOLD")


@pytest.mark.asyncio
async def test_callback_answers_once_with_alert_for_unauthorized_user(monkeypatch):
    monkeypatch.setattr(callback_handler.db, "is_admin", AsyncMock(return_value=False))
    raw_query = SimpleNamespace(
        data="panel_back",
        from_user=SimpleNamespace(id=999),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(callback_query=raw_query)
    context = SimpleNamespace(bot_data={}, user_data={})

    await callback_handler.handle_callback(update, context)

    raw_query.answer.assert_awaited_once_with(
        "抱歉，您没有权限执行此操作。",
        show_alert=True,
    )
    raw_query.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_db_manager_reuses_persistent_wal_connection(tmp_path):
    manager = DatabaseManager(tmp_path / "wal.sqlite3")
    await manager.initialize()

    async with manager.get_connection() as conn1:
        cursor = await conn1.execute("PRAGMA journal_mode")
        mode = (await cursor.fetchone())[0]
        assert mode.lower() == "wal"

    async with manager.get_connection() as conn2:
        assert conn2 is conn1

    await manager.close()
    assert manager._conn is None


@pytest.mark.asyncio
async def test_thread_manager_caches_verified_topic_within_ttl(monkeypatch):
    thread_manager.invalidate_thread_cache()
    user = SimpleNamespace(id=42, first_name="Test", last_name=None, username=None)
    update = SimpleNamespace(effective_user=user)
    bot = SimpleNamespace(reopen_forum_topic=AsyncMock())
    context = SimpleNamespace(bot=bot)
    monkeypatch.setattr(
        thread_manager.db,
        "get_user",
        AsyncMock(return_value={"thread_id": 77}),
    )

    first = await thread_manager.get_or_create_thread(update, context)
    second = await thread_manager.get_or_create_thread(update, context)

    assert first == (77, False)
    assert second == (77, False)
    assert bot.reopen_forum_topic.await_count == 1

    thread_manager.invalidate_thread_cache(77)
    third = await thread_manager.get_or_create_thread(update, context)
    assert third == (77, False)
    assert bot.reopen_forum_topic.await_count == 2
    thread_manager.invalidate_thread_cache()


@pytest.mark.asyncio
async def test_ai_service_caches_provider_and_invalidates_settings(tmp_path, monkeypatch):
    manager = DatabaseManager(tmp_path / "ai_cache.sqlite3")
    await manager.initialize()

    service = ai_service_module.ai_service
    service._provider_cache.clear()
    service.invalidate_settings_cache()

    monkeypatch.setattr(ai_service_module.config, "GEMINI_API_KEY", "fake-key")
    monkeypatch.setattr(ai_service_module.config, "GEMINI_BASE_URL", None)

    created = []

    class FakeGeminiProvider:
        def __init__(self, api_key, base_url=None):
            created.append((api_key, base_url))

    monkeypatch.setattr(ai_service_module, "GeminiProvider", FakeGeminiProvider)

    p1 = await service.get_provider()
    p2 = await service.get_provider()
    assert p1 is p2
    assert len(created) == 1

    service._provider_cache.clear()
    service.invalidate_settings_cache()
    await manager.close()


@pytest.mark.asyncio
async def test_album_moderation_runs_concurrently_and_checks_user_state_once(monkeypatch):
    exempt_mock = AsyncMock(return_value=False)
    replied_mock = AsyncMock(return_value=False)
    count_mock = AsyncMock(return_value=0)
    audit_mock = AsyncMock()
    monkeypatch.setattr(moderation.db, "is_exempted", exempt_mock)
    monkeypatch.setattr(moderation.db, "has_admin_replied", replied_mock)
    monkeypatch.setattr(moderation.store, "passed_message_count", count_mock)
    monkeypatch.setattr(moderation.store, "audit", audit_mock)
    monkeypatch.setattr(moderation.config, "ENABLE_AI_FILTER", True)
    monkeypatch.setattr(moderation.config, "NEW_USER_STRICT_MESSAGES", 3)

    in_flight = 0
    max_in_flight = 0

    async def slow_analyze(message, image_bytes=None):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return {"status": "passed", "is_spam": False, "risk_score": 5, "category": "safe", "reason": "ok"}

    monkeypatch.setattr(moderation.gemini_service, "analyze_message", slow_analyze)

    updates = [
        SimpleNamespace(
            effective_message=SimpleNamespace(
                message_id=i,
                chat_id=42,
                text=f"hello {i}",
                caption=None,
                entities=[],
                caption_entities=[],
                photo=[],
                sticker=None,
            )
        )
        for i in range(3)
    ]

    allowed = await moderation.check_batch(updates, SimpleNamespace(), 42)
    assert allowed is True
    assert max_in_flight == 3
    assert exempt_mock.await_count == 1
    assert replied_mock.await_count == 1
    assert count_mock.await_count == 1
    assert audit_mock.await_count == 3


def test_gemini_provider_uses_v1beta_api_version(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(ai_service_module, "GeminiClient", FakeClient)

    ai_service_module.GeminiProvider("test-key", "https://proxy.example.com")

    assert captured["api_key"] == "test-key"
    http_options = captured["http_options"]
    assert http_options.api_version == "v1beta"
    assert http_options.base_url == "https://proxy.example.com"
