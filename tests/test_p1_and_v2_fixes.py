import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, Message, Update, User
from telegram.constants import ParseMode
from telegram.error import Forbidden

from config import config
from database import models as db
from database import moderation_store as store
from database.db_manager import DatabaseManager
from handlers import admin_handler, callback_handler, command_handler, user_handler
from services import ai_service as ai_service_module
from services import blacklist, message_relay, moderation_review
from services.rate_limiter import RateLimiter, rate_limiter


def test_bot_enables_concurrent_updates():
    import pathlib

    source = (pathlib.Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
    assert ".concurrent_updates(True)" in source
    assert "sys.exit(1)" in source


@pytest.mark.asyncio
async def test_kb_view_and_edit_escape_special_chars_in_html(tmp_path, monkeypatch):
    manager = DatabaseManager(tmp_path / "kb-html.sqlite3")
    await manager.initialize()
    monkeypatch.setattr(config, "ADMIN_IDS", [9001])

    tricky_title = "hk_node_1 *promo* <tag>"
    tricky_content = "联系 @support_bot 或访问 https://example.com/a_b?x=1&y=2 `code` [unclosed"
    await db.add_knowledge_entry(tricky_title, tricky_content)
    entries = await db.get_all_knowledge_entries()
    entry_id = entries[0]["id"]

    for action in ("view", "edit"):
        raw_query = SimpleNamespace(
            data=f"panel_autoreply_kb_{action}_{entry_id}",
            from_user=SimpleNamespace(id=9001),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        await callback_handler.handle_callback(
            SimpleNamespace(callback_query=raw_query),
            SimpleNamespace(bot_data={}, user_data={}),
        )
        raw_query.edit_message_text.assert_awaited_once()
        call = raw_query.edit_message_text.await_args
        text = call.args[0] if call.args else call.kwargs["text"]
        assert call.kwargs["parse_mode"] == ParseMode.HTML
        assert "&lt;tag&gt;" in text
        assert "x=1&amp;y=2" in text
        assert "@support_bot" in text

    await db.add_to_blacklist(5001, "reason (with parens) & <angle>", 9001, permanent=True)
    bl_msg, _ = await blacklist.get_blacklist_keyboard(page=1)
    assert r"\(" not in bl_msg
    assert "(with parens) &amp; &lt;angle&gt;" in bl_msg


@pytest.mark.asyncio
async def test_help_hides_admin_commands_from_regular_users_and_blocks_blacklisted_commands(tmp_path, monkeypatch):
    manager = DatabaseManager(tmp_path / "cmd-acl.sqlite3")
    await manager.initialize()
    monkeypatch.setattr(config, "ADMIN_IDS", [9001])
    await rate_limiter.clear_user_warning(1001)
    await rate_limiter.clear_user_warning(1002)

    # Regular user gets user help only (no admin commands leaked).
    user_reply = AsyncMock()
    user_upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=1001, first_name="Alice", username=None, last_name=None, language_code="zh"),
        effective_chat=SimpleNamespace(id=1001, type="private"),
        message=SimpleNamespace(reply_text=user_reply),
        effective_message=SimpleNamespace(reply_text=user_reply),
    )
    await command_handler.help_command(user_upd, SimpleNamespace(args=[]))
    user_help_text = user_reply.await_args.args[0]
    assert "/panel" not in user_help_text
    assert "/block" not in user_help_text
    assert "/getid" in user_help_text

    # Admin gets admin commands section.
    admin_reply = AsyncMock()
    admin_upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=9001, first_name="Admin"),
        effective_chat=SimpleNamespace(id=9001, type="private"),
        message=SimpleNamespace(reply_text=admin_reply),
        effective_message=SimpleNamespace(reply_text=admin_reply),
    )
    await command_handler.help_command(admin_upd, SimpleNamespace(args=[]))
    assert "/panel" in admin_reply.await_args.args[0]

    # Blacklisted user calling /start, /help, /getid, /panel generates zero replies.
    await db.add_to_blacklist(1002, "spammer", 9001, permanent=True)
    banned_reply = AsyncMock()
    banned_upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=1002, first_name="Banned", username=None, last_name=None, language_code="zh"),
        effective_chat=SimpleNamespace(id=1002, type="private"),
        message=SimpleNamespace(reply_text=banned_reply),
        effective_message=SimpleNamespace(reply_text=banned_reply),
    )
    for handler_fn in (command_handler.start, command_handler.help_command, command_handler.getid, command_handler.panel):
        await handler_fn(banned_upd, SimpleNamespace(args=[]))
    banned_reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_reply_and_edit_handle_forbidden_gracefully(monkeypatch):
    monkeypatch.setattr(admin_handler.db, "get_user_by_thread_id", AsyncMock(return_value={"user_id": 42}))
    mark_replied = AsyncMock()
    monkeypatch.setattr(admin_handler.db, "mark_admin_replied", mark_replied)
    monkeypatch.setattr(
        admin_handler,
        "_send_reply_to_user",
        AsyncMock(side_effect=Forbidden("Forbidden: bot was blocked by the user")),
    )
    monkeypatch.setattr(
        admin_handler,
        "sync_edited_message",
        AsyncMock(side_effect=Forbidden("Forbidden: user is deactivated")),
    )

    bot = SimpleNamespace(send_message=AsyncMock())
    topic_msg = SimpleNamespace(chat_id=-100900, message_thread_id=77, message_id=555)
    await admin_handler._handle_admin_messages([SimpleNamespace(effective_message=topic_msg)], SimpleNamespace(bot=bot))
    await admin_handler._handle_admin_edits([SimpleNamespace(edited_message=topic_msg)], SimpleNamespace(bot=bot))

    assert bot.send_message.await_count == 2
    assert "停用/拉黑" in bot.send_message.await_args_list[0].kwargs["text"]
    assert "停用/拉黑" in bot.send_message.await_args_list[1].kwargs["text"]
    mark_replied.assert_not_awaited()


@pytest.mark.asyncio
async def test_autoreply_cli_preserves_multiline_and_chunks_long_list(tmp_path, monkeypatch):
    manager = DatabaseManager(tmp_path / "autoreply-cli.sqlite3")
    await manager.initialize()
    monkeypatch.setattr(config, "ADMIN_IDS", [9001])

    multiline_body = "第一行说明\n- 香港节点：20/月\n- 日本节点：25/月"
    reply_mock = AsyncMock()
    msg = SimpleNamespace(
        text=f"/autoreply add 拼车价格 {multiline_body}",
        reply_text=reply_mock,
    )
    upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=9001),
        message=msg,
        effective_message=msg,
    )
    await command_handler.autoreply(upd, SimpleNamespace(args=["add", "拼车价格", "第一行说明"]))
    entries = await db.get_all_knowledge_entries()
    assert entries[0]["content"] == multiline_body

    # Edit preserves multiline too.
    edited_body = "更新第一行\n更新第二行"
    edit_msg = SimpleNamespace(
        text=f"/autoreply edit {entries[0]['id']} 新标题 {edited_body}",
        reply_text=reply_mock,
    )
    edit_upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=9001),
        message=edit_msg,
        effective_message=edit_msg,
    )
    await command_handler.autoreply(edit_upd, SimpleNamespace(args=["edit", str(entries[0]["id"]), "新标题", "更新第一行"]))
    updated = await db.get_knowledge_entry(entries[0]["id"])
    assert updated["content"] == edited_body

    # Add 80 entries to exceed 4096 chars in list output and ensure chunking.
    for i in range(80):
        await db.add_knowledge_entry(f"条目标题_{i:02d}", "内容" * 30)
    list_reply = AsyncMock()
    list_msg = SimpleNamespace(text="/autoreply list", reply_text=list_reply)
    list_upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=9001),
        message=list_msg,
        effective_message=list_msg,
    )
    await command_handler.autoreply(list_upd, SimpleNamespace(args=["list"]))
    assert list_reply.await_count >= 2
    assert all(len(call.args[0]) <= 4096 for call in list_reply.await_args_list)


@pytest.mark.asyncio
async def test_review_closure_block_supersedes_saves_spam_guards_stale_edit_and_verifies(tmp_path, monkeypatch):
    manager = DatabaseManager(tmp_path / "review-closure.sqlite3")
    await manager.initialize()
    monkeypatch.setattr(config, "ADMIN_IDS", [9001])

    # 1) Blocking via /review saves filtered_message and supersedes sibling held reviews.
    await db.add_user(7001, "u7001", "SpamUser")
    snap1 = SimpleNamespace(
        effective_message=SimpleNamespace(message_id=1),
        to_dict=lambda: {"update_id": 1, "message": {"message_id": 1, "text": "spam ad 1"}},
    )
    snap2 = SimpleNamespace(
        effective_message=SimpleNamespace(message_id=2),
        to_dict=lambda: {"update_id": 2, "message": {"message_id": 2, "text": "spam ad 2"}},
    )
    r1 = await store.hold([snap1], 7001, {"status": "review", "reason": "可疑推广"})
    r2 = await store.hold([snap2], 7001, {"status": "review", "reason": "可疑推广2"})

    q_block = SimpleNamespace(
        data=f"review:block:{r1}",
        from_user=SimpleNamespace(id=9001),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    # Run without application/bot_data? moderation_review uses enqueue_serialized which needs bot_data & application.
    class _ImmediateApp:
        def __init__(self):
            self.tasks = []

        def create_task(self, coro, **kwargs):
            t = asyncio.create_task(coro)
            self.tasks.append(t)
            return t

    app = _ImmediateApp()
    ctx = SimpleNamespace(bot=SimpleNamespace(), bot_data={}, application=app)
    await moderation_review.handle_review_callback(q_block, ctx)
    await asyncio.gather(*app.tasks)

    assert (await store.get_review(r1))["status"] == "confirmed_ad"
    assert (await store.get_review(r2))["status"] == "superseded"
    assert await db.get_filtered_messages_count() == 1

    # 2) Stale held Edit 1 cannot overwrite already-synced newer Edit 2.
    await db.add_user(7002, "u7002", "EditUser")
    await db.update_user_verification(7002, True, "challenge_local")
    saved_map = await db.save_message_mapping(
        user_id=7002,
        user_chat_id=7002,
        user_message_id=10,
        admin_chat_id=-100900,
        admin_message_id=510,
        thread_id=77,
        origin_side="user",
    )
    await db.update_message_mapping_edit_date(saved_map["id"], 2000)

    stale_edit_msg = Message(
        message_id=10,
        date=datetime.fromtimestamp(900, tz=timezone.utc),
        edit_date=datetime.fromtimestamp(1000, tz=timezone.utc),
        chat=Chat(id=7002, type=Chat.PRIVATE),
        from_user=User(id=7002, first_name="EditUser", is_bot=False),
        text="old held edit",
    )
    stale_upd = Update(update_id=50, edited_message=stale_edit_msg)
    r_edit = await store.hold([stale_upd], 7002, {"status": "review", "reason": "待审编辑"}, operation="edit")

    edit_bot = SimpleNamespace(edit_message_text=AsyncMock())
    app2 = _ImmediateApp()
    q_edit = SimpleNamespace(
        data=f"review:allow:{r_edit}",
        from_user=SimpleNamespace(id=9001),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await moderation_review.handle_review_callback(q_edit, SimpleNamespace(bot=edit_bot, bot_data={}, application=app2))
    await asyncio.gather(*app2.tasks)

    assert (await store.get_review(r_edit))["status"] == "superseded"
    edit_bot.edit_message_text.assert_not_awaited()

    # Also direct sync_edited_message skips out-of-order older edit_date.
    synced = await message_relay.sync_edited_message(edit_bot, stale_edit_msg, 7002, "user")
    assert synced is True
    edit_bot.edit_message_text.assert_not_awaited()

    # 3) Approving new message for unverified user marks user verified as manual_review.
    await db.add_user(7003, "u7003", "UnverifiedUser")
    new_msg = Message(
        message_id=20,
        date=datetime.now(timezone.utc),
        chat=Chat(id=7003, type=Chat.PRIVATE),
        from_user=User(id=7003, first_name="UnverifiedUser", is_bot=False),
        text="legit inquiry",
    )
    r_new = await store.hold([Update(update_id=60, message=new_msg)], 7003, {"status": "review", "reason": "预检待审"})
    monkeypatch.setattr("handlers.user_handler._forward_verified_messages", AsyncMock(return_value=True))
    app3 = _ImmediateApp()
    q_new = SimpleNamespace(
        data=f"review:allow:{r_new}",
        from_user=SimpleNamespace(id=9001),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await moderation_review.handle_review_callback(q_new, SimpleNamespace(bot=SimpleNamespace(), bot_data={}, application=app3))
    await asyncio.gather(*app3.tasks)
    u7003 = await db.get_user(7003)
    assert u7003["is_verified"] == 1
    assert u7003["verification_method"] == "manual_review"


@pytest.mark.asyncio
async def test_pool_deduplication_and_initial_warmup_size(monkeypatch):
    monkeypatch.setattr(config, "VERIFICATION_POOL_SIZE", 6)
    service = ai_service_module.ai_service
    await service.stop_verification_pool()

    seq = iter(["同一道题", "同一道题", "第二道题", "第三道题", "第四道题", "第五道题", "第六道题", "第七道题"])

    class DupProvider:
        provider_name = "gemini"

        async def _get_model_name(self, feature):
            return "pool-m"

        async def _generate_challenge_raw(self):
            return {
                "source": "ai",
                "provider": "gemini",
                "model": "pool-m",
                "question": next(seq),
                "correct_answer": "A",
                "incorrect_answers": ["B", "C", "D"],
            }

    monkeypatch.setattr(service, "get_provider", AsyncMock(return_value=DupProvider()))
    service.start_verification_pool(initial_warmup=True)
    for _ in range(50):
        if service._pool_refill_task is None or service._pool_refill_task.done():
            break
        await asyncio.sleep(0.01)

    # Initial warmup caps at 3 unique questions despite duplicate output.
    questions = [item["question"] for item in service._verification_pool]
    assert len(questions) == 3
    assert len(set(questions)) == 3

    # Consuming a challenge unlocks full pool refill up to VERIFICATION_POOL_SIZE (6).
    await service.generate_verification_challenge()
    for _ in range(50):
        if len(service._verification_pool) == 6:
            break
        await asyncio.sleep(0.01)
    assert len(service._verification_pool) == 6
    await service.stop_verification_pool()


@pytest.mark.asyncio
async def test_unblock_in_topic_exempt_bounds_and_stepped_rate_limit(tmp_path, monkeypatch):
    manager = DatabaseManager(tmp_path / "p1-6.sqlite3")
    await manager.initialize()
    monkeypatch.setattr(config, "ADMIN_IDS", [9001])

    # 1) /unblock in topic without user_id argument.
    await db.add_user(8101, "u8101", "TopicBlocked")
    await db.update_user_thread_id(8101, 333)
    await db.add_to_blacklist(8101, "test", 9001, permanent=True)

    topic_reply = AsyncMock()
    topic_msg = SimpleNamespace(is_topic_message=True, message_thread_id=333, reply_text=topic_reply)
    await command_handler.unblock(
        SimpleNamespace(effective_user=SimpleNamespace(id=9001), message=topic_msg, effective_message=topic_msg),
        SimpleNamespace(args=[]),
    )
    assert (await db.is_blacklisted(8101))[0] is False

    # 2) /exempt temp rejects negative and huge overflow hours.
    for bad_hours in ("-5", "0", "999999999999"):
        ex_reply = AsyncMock()
        ex_msg = SimpleNamespace(is_topic_message=False, reply_text=ex_reply)
        await command_handler.exempt(
            SimpleNamespace(effective_user=SimpleNamespace(id=9001), message=ex_msg, effective_message=ex_msg),
            SimpleNamespace(args=["8101", "temp", bad_hours]),
        )
        assert "无效的小时数" in ex_reply.await_args.args[0]
    assert await db.is_exempted(8101) is False

    # 3) Stepped rate limiter: album counts as 1, warn -> 10m cooldown -> 60m cooldown -> permanent ban.
    local_limiter = RateLimiter()
    monkeypatch.setattr(config, "MAX_MESSAGES_PER_MINUTE", 1)
    monkeypatch.setattr(user_handler, "rate_limiter", local_limiter)
    monkeypatch.setattr(config, "VERIFICATION_ENABLED", False)
    monkeypatch.setattr("services.moderation.check_batch", AsyncMock(return_value=True))
    monkeypatch.setattr(user_handler, "_forward_verified_messages", AsyncMock(return_value=True))

    def _album_batch(base_id):
        u = SimpleNamespace(id=8200, username="u", first_name="U", last_name=None, language_code="zh")
        return [
            SimpleNamespace(
                effective_user=u,
                effective_message=SimpleNamespace(message_id=base_id + i, chat_id=8200, reply_text=AsyncMock()),
            )
            for i in range(3)
        ]

    ctx = SimpleNamespace(user_data={})
    # First 3-item album counts as 1 -> allowed!
    b1 = _album_batch(10)
    await user_handler._handle_new_messages(b1, ctx)
    b1[0].effective_message.reply_text.assert_not_awaited() if (await db.get_user(8200)) is None else None

    # Second send within same minute -> warning (not banned!).
    b2 = _album_batch(20)
    await user_handler._handle_new_messages(b2, ctx)
    assert "警告" in b2[0].effective_message.reply_text.await_args.args[0]
    assert (await db.is_blacklisted(8200))[0] is False

    # Third send -> 10-minute temporary cooldown (still not permanently banned!).
    b3 = _album_batch(30)
    await user_handler._handle_new_messages(b3, ctx)
    assert "10 分钟" in b3[0].effective_message.reply_text.await_args.args[0]
    assert (await db.is_blacklisted(8200))[0] is False

    # Fourth send during active cooldown -> silently dropped!
    b4 = _album_batch(40)
    await user_handler._handle_new_messages(b4, ctx)
    b4[0].effective_message.reply_text.assert_not_awaited()

    # Expire cooldown, warn again -> 60-minute cooldown -> expire, warn again -> permanent ban!
    local_limiter.user_cooldowns.clear()
    await user_handler._handle_new_messages(_album_batch(50), ctx)  # warn
    b6 = _album_batch(60)
    await user_handler._handle_new_messages(b6, ctx)  # 60m cooldown
    assert "60 分钟" in b6[0].effective_message.reply_text.await_args.args[0]
    assert (await db.is_blacklisted(8200))[0] is False

    local_limiter.user_cooldowns.clear()
    await user_handler._handle_new_messages(_album_batch(70), ctx)  # warn
    b8 = _album_batch(80)
    await user_handler._handle_new_messages(b8, ctx)  # permanent ban
    assert "永久封禁" in b8[0].effective_message.reply_text.await_args.args[0]
    assert (await db.is_blacklisted(8200)) == (True, True)
