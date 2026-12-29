import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config import config
from handlers import callback_handler, user_handler
from services import ai_service as ai_service_module
from services import media_group_buffer, verification


class _TaskRecordingApplication:
    def __init__(self):
        self.tasks = []

    def create_task(self, coro, **kwargs):
        task = asyncio.create_task(coro, name=kwargs.get("name"))
        self.tasks.append(task)
        return task


def _make_update(message_id: int, user_id: int = 42, text: str = "hello"):
    user = SimpleNamespace(
        id=user_id,
        username=f"user{user_id}",
        first_name=f"User{user_id}",
        last_name=None,
        language_code="zh-hans",
    )
    message = SimpleNamespace(
        message_id=message_id,
        chat_id=user_id,
        text=text,
        caption=None,
        entities=[],
        caption_entities=[],
        photo=[],
        sticker=None,
        media_group_id=None,
        is_topic_message=False,
        message_thread_id=None,
        reply_text=AsyncMock(
            return_value=SimpleNamespace(
                message_id=5000 + message_id,
                text="autoreply",
                entities=(),
            )
        ),
    )
    return SimpleNamespace(
        message=message,
        edited_message=None,
        effective_message=message,
        effective_user=user,
    )


@pytest.mark.asyncio
async def test_unverified_pending_batches_capped_per_user(monkeypatch):
    monkeypatch.setattr(config, "VERIFICATION_ENABLED", True)
    monkeypatch.setattr(config, "MAX_PENDING_BATCHES", 3)
    monkeypatch.setattr(config, "VERIFICATION_TIMEOUT", 300)
    monkeypatch.setattr(user_handler.rate_limiter, "check_user_rate_limit", AsyncMock(return_value=(False, False)))
    monkeypatch.setattr(user_handler.db, "is_blacklisted", AsyncMock(return_value=(False, False)))
    monkeypatch.setattr(user_handler.db, "get_user", AsyncMock(return_value={"is_verified": False}))
    monkeypatch.setattr(user_handler.db, "update_user_profile", AsyncMock())
    monkeypatch.setattr(user_handler, "is_verification_pending", lambda uid: (True, False))
    monkeypatch.setattr(user_handler, "get_pending_verification_message", lambda uid: ("q?", object()))
    monkeypatch.setattr("services.moderation.check_batch", AsyncMock(return_value=True))

    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    updates = [_make_update(i, user_id=1001, text=f"msg-{i}") for i in range(1, 6)]
    for upd in updates:
        await user_handler._handle_new_messages([upd], context)

    pending = context.user_data["pending_updates"]
    assert [[u.effective_message.message_id for u in batch] for batch in pending] == [[3], [4], [5]]
    assert "最早的未验证消息已被丢弃" in updates[3].effective_message.reply_text.await_args.args[0]
    assert "最早的未验证消息已被丢弃" in updates[4].effective_message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_expired_pending_batches_pruned_and_cleared_on_timeout(monkeypatch):
    monkeypatch.setattr(config, "VERIFICATION_TIMEOUT", 10)
    monkeypatch.setattr(config, "MAX_PENDING_BATCHES", 5)

    # 1) Expiring batches older than VERIFICATION_TIMEOUT.
    ctx = SimpleNamespace(user_data={})
    old_update = _make_update(1, user_id=2001)
    fresh_update = _make_update(2, user_id=2001)
    media_group_buffer.append_pending_batch(ctx, [old_update], user_id=2001)
    ctx.user_data[media_group_buffer._PENDING_TIMESTAMPS_KEY] = [time.monotonic() - 20]
    media_group_buffer.append_pending_batch(ctx, [fresh_update], user_id=2001)
    assert media_group_buffer.get_pending_batches(ctx) == [[fresh_update]]

    # 2) Global LRU registry evicts oldest user when exceeding _MAX_PENDING_USERS.
    monkeypatch.setattr(media_group_buffer, "_MAX_PENDING_USERS", 2)
    media_group_buffer._pending_user_buffers.clear()
    ctxs = {uid: SimpleNamespace(user_data={}) for uid in (1, 2, 3)}
    for uid in (1, 2, 3):
        media_group_buffer.append_pending_batch(ctxs[uid], [_make_update(uid, user_id=uid)], user_id=uid)
    assert list(media_group_buffer._pending_user_buffers.keys()) == [2, 3]
    assert "pending_updates" not in ctxs[1].user_data

    # 3) Verification timeout clears pending_updates immediately.
    timeout_ctx = SimpleNamespace(user_data={}, bot_data={})
    media_group_buffer.append_pending_batch(timeout_ctx, [_make_update(10, user_id=2002)], user_id=2002)
    verification.pending_verifications[2002] = {
        "challenge_id": "cid",
        "answer": "A",
        "question": "q",
        "options": ["A", "B"],
        "attempts": 0,
        "created_at": time.time() - 60,
        "source": "local",
    }
    query = SimpleNamespace(
        answer=AsyncMock(),
        data="verify:cid:0",
        from_user=SimpleNamespace(id=2002),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await callback_handler.handle_callback(SimpleNamespace(callback_query=query), timeout_ctx)
    assert "pending_updates" not in timeout_ctx.user_data
    query.edit_message_text.assert_awaited_once_with(text="验证超时，请重新发送消息。")


def test_openai_and_gemini_providers_configure_sdk_timeouts(monkeypatch):
    monkeypatch.setattr(config, "AI_TIMEOUT_SECONDS", 12)
    gemini_captured = {}
    openai_captured = {}

    class FakeGeminiClient:
        def __init__(self, **kwargs):
            gemini_captured.update(kwargs)

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            openai_captured.update(kwargs)

    monkeypatch.setattr(ai_service_module, "GeminiClient", FakeGeminiClient)
    monkeypatch.setattr(ai_service_module, "AsyncOpenAI", FakeAsyncOpenAI)

    ai_service_module.GeminiProvider("g-key", None)
    ai_service_module.OpenAIProvider("o-key", "https://api.example.com/v1")

    assert gemini_captured["http_options"].timeout == 12000
    assert openai_captured["timeout"] == 12.0
    assert openai_captured["max_retries"] == 0


@pytest.mark.asyncio
async def test_ai_service_enforces_timeouts_on_autoreply_verification_and_models(monkeypatch):
    monkeypatch.setattr(config, "AI_TIMEOUT_SECONDS", 0.05)

    class HangingProvider:
        provider_name = "gemini"

        async def _get_model_name(self, feature):
            return "mock-model"

        async def generate_autoreply(self, user_message, knowledge_base_content):
            await asyncio.sleep(10)
            return "never"

        async def generate_verification_challenge(self):
            await asyncio.sleep(10)
            return {}

        async def get_models(self):
            await asyncio.sleep(10)
            return ["m1"]

    service = ai_service_module.ai_service
    monkeypatch.setattr(service, "get_provider", AsyncMock(return_value=HangingProvider()))
    monkeypatch.setattr(service, "_get_or_create_provider", lambda provider_type: HangingProvider())

    start = time.monotonic()
    reply = await service.generate_autoreply("hi", "kb")
    challenge = await service.generate_verification_challenge()
    models = await service.get_available_models("gemini")
    elapsed = time.monotonic() - start

    assert reply is None
    assert challenge["source"] == "local"
    assert challenge.get("fallback_reason")
    assert models == []
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_autoreply_runs_asynchronously_without_blocking_worker_semaphore(monkeypatch):
    monkeypatch.setattr(config, "MAX_WORKERS", 1)
    monkeypatch.setattr(media_group_buffer, "_SETTLE_SECONDS", 0)
    monkeypatch.setattr(user_handler.rate_limiter, "check_user_rate_limit", AsyncMock(return_value=(False, False)))
    monkeypatch.setattr(user_handler.db, "is_blacklisted", AsyncMock(return_value=(False, False)))
    monkeypatch.setattr(user_handler.db, "get_user", AsyncMock(return_value={"is_verified": True}))
    monkeypatch.setattr(user_handler.db, "update_user_profile", AsyncMock())
    monkeypatch.setattr(user_handler.db, "get_autoreply_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(user_handler.db, "get_all_knowledge_content", AsyncMock(return_value="kb"))
    save_mapping = AsyncMock()
    monkeypatch.setattr(user_handler.db, "save_message_mapping", save_mapping)
    monkeypatch.setattr("services.moderation.check_batch", AsyncMock(return_value=True))
    monkeypatch.setattr(
        user_handler,
        "get_or_create_thread",
        AsyncMock(side_effect=lambda upd, ctx: (upd.effective_user.id + 1000, False)),
    )
    relayed = []

    async def fake_relay_message(*, message, **kwargs):
        relayed.append(message.chat_id)
        return SimpleNamespace(message_id=900 + message.message_id)

    monkeypatch.setattr(user_handler, "relay_message", fake_relay_message)

    user_a_autoreply_started = asyncio.Event()
    release_user_a_autoreply = asyncio.Event()

    async def fake_generate_autoreply(text, kb):
        if text == "from-A":
            user_a_autoreply_started.set()
            await release_user_a_autoreply.wait()
            return "reply-to-A"
        return "reply-to-B"

    monkeypatch.setattr(user_handler.ai_service, "generate_autoreply", fake_generate_autoreply)

    app = _TaskRecordingApplication()
    context = SimpleNamespace(
        bot=SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=777)),
            delete_message=AsyncMock(),
        ),
        bot_data={},
        user_data={},
        application=app,
    )

    update_a = _make_update(1, user_id=101, text="from-A")
    update_b = _make_update(2, user_id=102, text="from-B")

    await user_handler.handle_message(update_a, context)
    await asyncio.wait_for(user_a_autoreply_started.wait(), timeout=1.0)
    assert relayed == [101]

    # User B must finish relaying while user A's autoreply is still blocked (MAX_WORKERS=1).
    await user_handler.handle_message(update_b, context)
    for _ in range(50):
        if 102 in relayed:
            break
        await asyncio.sleep(0.01)
    assert 102 in relayed
    assert not release_user_a_autoreply.is_set()

    release_user_a_autoreply.set()
    await user_handler.drain_background_autoreply_tasks()
    assert save_mapping.await_count == 2


@pytest.mark.asyncio
async def test_verification_challenge_pool_prefills_serves_instantly_and_invalidates(monkeypatch):
    monkeypatch.setattr(config, "VERIFICATION_POOL_SIZE", 3)
    service = ai_service_module.ai_service
    await service.stop_verification_pool()

    counter = {"n": 0}

    class PooledProvider:
        provider_name = "gemini"

        async def _get_model_name(self, feature):
            return "pool-model"

        async def _generate_challenge_raw(self):
            counter["n"] += 1
            return {
                "source": "ai",
                "provider": "gemini",
                "model": "pool-model",
                "question": f"Q{counter['n']}",
                "correct_answer": "A",
                "incorrect_answers": ["B", "C", "D"],
            }

        async def generate_verification_challenge(self):
            raise AssertionError("Should be served from pre-generated pool")

    monkeypatch.setattr(service, "get_provider", AsyncMock(return_value=PooledProvider()))
    service.start_verification_pool()
    for _ in range(50):
        if len(service._verification_pool) == 3:
            break
        await asyncio.sleep(0.01)
    assert len(service._verification_pool) == 3

    item = await service.generate_verification_challenge()
    assert item["source"] == "ai"
    assert item["provider"] == "gemini"
    assert item["model"] == "pool-model"
    assert set(item["options"]) == {"A", "B", "C", "D"}

    service.invalidate_settings_cache()
    assert len(service._verification_pool) == 0
    await service.stop_verification_pool()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_cls", [ai_service_module.GeminiProvider, ai_service_module.OpenAIProvider])
async def test_structured_autoreply_preserves_polite_apology_when_answerable(monkeypatch, provider_cls):
    answer_text = "抱歉给您带来不便，香港节点将于 22:00 恢复。"
    payload = json.dumps({"answerable": True, "answer": answer_text}, ensure_ascii=False)

    if provider_cls is ai_service_module.GeminiProvider:
        provider = provider_cls("fake-key")
        provider.client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(
                    generate_content=AsyncMock(return_value=SimpleNamespace(text=payload, candidates=None))
                )
            )
        )
    else:
        provider = provider_cls("fake-key", "https://api.example.com/v1")
        provider.client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        return_value=SimpleNamespace(
                            choices=[SimpleNamespace(message=SimpleNamespace(content=payload))]
                        )
                    )
                )
            )
        )

    monkeypatch.setattr(provider, "_get_model_name", AsyncMock(return_value="test-model"))
    result = await provider.generate_autoreply("节点什么时候恢复？", "香港节点维护至 22:00")
    assert result == answer_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload_dict",
    [
        {"answerable": False, "answer": "无法回答"},
        {"answerable": "false", "answer": "不应返回"},
        {"answerable": True, "answer": "   "},
    ],
)
async def test_structured_autoreply_returns_none_when_unanswerable(monkeypatch, payload_dict):
    provider = ai_service_module.OpenAIProvider("fake-key", "https://api.example.com/v1")
    payload = json.dumps(payload_dict, ensure_ascii=False)
    provider.client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content=payload))]
                    )
                )
            )
        )
    )
    monkeypatch.setattr(provider, "_get_model_name", AsyncMock(return_value="test-model"))
    assert await provider.generate_autoreply("无关问题", "知识库") is None


@pytest.mark.asyncio
async def test_unsupported_value_error_does_not_poison_pending_updates(monkeypatch):
    monkeypatch.setattr(user_handler.rate_limiter, "check_user_rate_limit", AsyncMock(return_value=(False, False)))
    monkeypatch.setattr(user_handler.db, "is_blacklisted", AsyncMock(return_value=(False, False)))
    monkeypatch.setattr(user_handler.db, "get_user", AsyncMock(return_value={"is_verified": True}))
    monkeypatch.setattr(user_handler.db, "update_user_profile", AsyncMock())
    monkeypatch.setattr(user_handler.db, "get_autoreply_enabled", AsyncMock(return_value=False))
    monkeypatch.setattr("services.moderation.check_batch", AsyncMock(return_value=True))
    monkeypatch.setattr(user_handler, "get_or_create_thread", AsyncMock(return_value=(777, False)))

    bad_update = _make_update(1, user_id=3001, text=None)
    good_update = _make_update(2, user_id=3001, text="normal follow-up")
    relay = AsyncMock(
        side_effect=[
            ValueError("unsupported media combination"),
            SimpleNamespace(message_id=901),
        ]
    )
    monkeypatch.setattr(user_handler, "relay_message", relay)

    ctx = SimpleNamespace(user_data={}, bot=AsyncMock())
    await user_handler._handle_new_messages([bad_update], ctx)
    assert "pending_updates" not in ctx.user_data
    assert "暂不支持" in bad_update.effective_message.reply_text.await_args.args[0]

    await user_handler._handle_new_messages([good_update], ctx)
    assert relay.await_count == 2
    assert "pending_updates" not in ctx.user_data
