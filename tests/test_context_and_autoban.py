from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config import Config, config
from database import models as db
from database import moderation_store as store
from database.db_manager import DatabaseManager
from services import ai_service as ai_service_module
from services import blacklist, moderation, verification
from services.moderation_rules import new_user_bare_contact_check


def _make_message(message_id: int, text: str, chat_id: int = 1001):
    return SimpleNamespace(
        message_id=message_id,
        chat_id=chat_id,
        text=text,
        caption=None,
        entities=[],
        caption_entities=[],
        photo=[],
        sticker=None,
        reply_text=AsyncMock(),
    )


def test_removed_auto_unblock_and_queue_timeout_configs():
    assert not hasattr(Config, "AUTO_UNBLOCK_ENABLED")
    assert not hasattr(Config, "QUEUE_TIMEOUT")
    assert hasattr(Config, "AUTO_BLOCK_STRIKES")
    assert not hasattr(ai_service_module.AIService, "generate_unblock_question")
    assert not hasattr(blacklist, "start_unblock_process")
    assert not hasattr(blacklist, "verify_unblock_answer")


@pytest.mark.asyncio
async def test_unused_settings_keys_are_cleaned_on_initialize(tmp_path):
    manager = DatabaseManager(tmp_path / "clean-settings.sqlite3")
    await manager.initialize()
    async with manager.get_connection() as conn:
        cursor = await conn.execute("SELECT key FROM settings")
        keys = {row[0] for row in await cursor.fetchall()}

    for removed_key in (
        "welcome_message",
        "verification_enabled",
        "ai_filter_enabled",
        "max_message_length",
        "queue_max_size",
    ):
        assert removed_key not in keys


@pytest.mark.parametrize(
    "contact_text",
    [
        "@spam_channel_888",
        "加微信 abc123456",
        "https://t.me/+AbCdEf12345",
        "私聊 tg: promo_user99",
    ],
)
def test_bare_contact_rule_quarantines_unproven_new_user_contacts(contact_text):
    verdict = new_user_bare_contact_check(contact_text)
    assert verdict is not None
    assert verdict["status"] == "review"


@pytest.mark.parametrize(
    "normal_text",
    [
        "你好，请问还有香港 VPS 车位吗？",
        "我的服务器连不上了，报错截图 https://example.com/err.png",
        "节点测试 IP 可以发一下吗？我 TG 是 @real_customer",
    ],
)
def test_bare_contact_rule_allows_legitimate_business_messages(normal_text):
    assert new_user_bare_contact_check(normal_text) is None


@pytest.mark.asyncio
async def test_split_ad_contact_after_prior_block_receives_context_and_cannot_auto_pass(
    tmp_path,
    monkeypatch,
):
    manager = DatabaseManager(tmp_path / "split-ad.sqlite3")
    await manager.initialize()
    user_id = 5001
    await db.add_user(user_id, "spammer", "Spammer")

    monkeypatch.setattr(config, "ENABLE_AI_FILTER", True)
    monkeypatch.setattr(config, "NEW_USER_STRICT_MESSAGES", 3)
    monkeypatch.setattr(config, "AUTO_BLOCK_STRIKES", 3)

    # First two messages are high-confidence blocked ads.
    monkeypatch.setattr(
        moderation.gemini_service,
        "analyze_message",
        AsyncMock(
            return_value={
                "status": "blocked",
                "is_spam": True,
                "risk_score": 95,
                "category": "advertising",
                "reason": "高风险推广文案",
            }
        ),
    )
    ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), user_data={})

    for idx in (1, 2):
        msg = _make_message(idx, f"高额返利项目第{idx}条", chat_id=user_id)
        allowed = await moderation.check_batch(
            [SimpleNamespace(effective_message=msg)],
            ctx,
            user_id,
        )
        assert allowed is False

    assert await store.blocked_message_count(user_id) == 2
    assert (await db.is_blacklisted(user_id))[0] is False

    # 3rd message is just a bare contact handle; even if AI mistakenly returns 'passed',
    # prior-block protection MUST downgrade it to 'review' and pass prior context to AI!
    captured_contexts = []

    async def lenient_ai(message, image_bytes=None, **kwargs):
        captured_contexts.append(kwargs.get("context_summary", ""))
        return {
            "status": "passed",
            "is_spam": False,
            "risk_score": 10,
            "category": "safe",
            "reason": "仅包含账号",
        }

    monkeypatch.setattr(moderation.gemini_service, "analyze_message", lenient_ai)
    monkeypatch.setattr(
        "services.moderation_review.notify_review",
        AsyncMock(),
    )

    contact_msg = _make_message(3, "@contact_me_here", chat_id=user_id)
    contact_update = SimpleNamespace(
        effective_message=contact_msg,
        to_dict=lambda: {"update_id": 3, "message": {"message_id": 3, "text": "@contact_me_here"}},
    )
    allowed_third = await moderation.check_batch(
        [contact_update],
        ctx,
        user_id,
    )

    assert allowed_third is False
    assert len(captured_contexts) == 1
    assert "高额返利项目第1条" in captured_contexts[0]
    assert "status=blocked" in captured_contexts[0]
    events = await store.recent_events(user_id, limit=1)
    assert events[0]["status"] == "review"


@pytest.mark.asyncio
async def test_three_blocked_strikes_auto_ban_permanently_and_unblock_resets_strikes(
    tmp_path,
    monkeypatch,
):
    manager = DatabaseManager(tmp_path / "autoban.sqlite3")
    await manager.initialize()
    user_id = 6001
    await db.add_user(user_id, "repeat_ad", "RepeatAd")

    monkeypatch.setattr(config, "ENABLE_AI_FILTER", True)
    monkeypatch.setattr(config, "NEW_USER_STRICT_MESSAGES", 3)
    monkeypatch.setattr(config, "AUTO_BLOCK_STRIKES", 3)
    monkeypatch.setattr(config, "ADMIN_IDS", [9001])

    # Create a held review first to ensure auto-ban supersedes dangling held reviews.
    held_msg = _make_message(99, "uncertain text", chat_id=user_id)
    held_update = SimpleNamespace(
        effective_message=held_msg,
        to_dict=lambda: {"update_id": 99, "message": {"message_id": 99, "text": "uncertain text"}},
    )
    review_id = await store.hold(
        [held_update],
        user_id,
        {"status": "review", "reason": "待审"},
    )

    monkeypatch.setattr(
        moderation.gemini_service,
        "analyze_message",
        AsyncMock(
            return_value={
                "status": "blocked",
                "is_spam": True,
                "risk_score": 92,
                "category": "scam",
                "reason": "诈骗引流",
            }
        ),
    )

    admin_bot = SimpleNamespace(send_message=AsyncMock())
    ctx = SimpleNamespace(
        bot=admin_bot,
        user_data={"pending_updates": [["dummy"]]},
    )

    for idx in (1, 2, 3):
        msg = _make_message(idx, f"诈骗广告 {idx}", chat_id=user_id)
        allowed = await moderation.check_batch(
            [SimpleNamespace(effective_message=msg)],
            ctx,
            user_id,
        )
        assert allowed is False
        if idx < 3:
            assert await db.is_blacklisted(user_id) == (False, False)

    # After 3rd blocked message: permanently blacklisted, pending cleared, held review superseded, admin notified.
    assert await db.is_blacklisted(user_id) == (True, True)
    assert "pending_updates" not in ctx.user_data
    review = await store.get_review(review_id)
    assert review["status"] == "superseded"
    admin_bot.send_message.assert_awaited_once()

    # When admin unblocks the user, their session blocked strike count resets to 0!
    await blacklist.unblock_user(user_id)
    assert await db.is_blacklisted(user_id) == (False, False)
    assert await store.blocked_message_count(user_id) == 0

    # A single subsequent block after admin unblock is strike 1 (not instant re-ban).
    msg4 = _make_message(4, "再次误触 4", chat_id=user_id)
    await moderation.check_batch([SimpleNamespace(effective_message=msg4)], ctx, user_id)
    assert await store.blocked_message_count(user_id) == 1
    assert await db.is_blacklisted(user_id) == (False, False)


@pytest.mark.asyncio
async def test_verification_max_attempts_sets_cooldown_without_blacklisting(monkeypatch):
    verification.pending_verifications.clear()
    verification.verification_cooldowns.clear()
    monkeypatch.setattr(config, "MAX_VERIFICATION_ATTEMPTS", 2)
    monkeypatch.setattr(verification.store, "record_verification", AsyncMock())
    monkeypatch.setattr(
        verification.gemini_service,
        "generate_verification_challenge",
        AsyncMock(
            return_value={
                "source": "local",
                "question": "1+1=?",
                "correct_answer": "2",
                "options": ["1", "2"],
            }
        ),
    )
    add_blacklist = AsyncMock()
    monkeypatch.setattr(verification.db, "add_to_blacklist", add_blacklist)

    _, kb1 = await verification.create_verification(7001)
    _, cid1, _ = kb1.inline_keyboard[0][0].callback_data.split(":")
    res1 = await verification.verify_answer(7001, cid1, 0)  # wrong ("1")
    assert res1[0] is False and res1[2] is False

    _, kb2 = res1[3]
    _, cid2, _ = kb2.inline_keyboard[0][0].callback_data.split(":")
    res2 = await verification.verify_answer(7001, cid2, 0)  # wrong ("1") -> triggers cooldown
    assert res2[0] is False and res2[2] is True
    assert verification.get_verification_cooldown_remaining(7001) > 0
    add_blacklist.assert_not_awaited()
    verification.verification_cooldowns.clear()
