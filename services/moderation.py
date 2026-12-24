import asyncio
import logging

from config import config
from database import models as db
from database import moderation_store as store
from services.gemini_service import gemini_service
from services.ai_alerts import notify_ai_failure, classify_error
from services.moderation_rules import (
    format_moderation_context,
    message_text,
    new_user_bare_contact_check,
    quick_advertising_check,
)
from utils.media_converter import sticker_to_image

logger = logging.getLogger(__name__)


async def _notify_admins_auto_ban(context, user_id: int, strikes: int, reason: str) -> None:
    bot = getattr(context, "bot", None)
    if not bot or not config.ADMIN_IDS:
        return
    notice = (
        f"🚫 自动封禁通知\n\n"
        f"用户 {user_id} 因本轮累计 {strikes} 次触发明确违规/广告拦截，已被系统自动永久封禁。\n"
        f"末次拦截原因：{reason}\n\n"
        f"如属误判，可发送 /unblock {user_id} 解封并重置本轮计数。"
    )
    for admin_id in config.ADMIN_IDS:
        try:
            await bot.send_message(chat_id=admin_id, text=notice)
        except Exception:
            logger.warning("无法私聊通知管理员 %s 自动封禁事件（用户 %s）", admin_id, user_id)


async def assess(
    message,
    user_id,
    *,
    precheck=False,
    _exempted=None,
    _admin_replied=None,
    _passed_count=None,
    _blocked_count=None,
    _context_summary=None,
):
    if _exempted is None:
        _exempted = await db.is_exempted(user_id)
    if _exempted:
        return {'status': 'skipped', 'is_spam': False, 'reason': '管理员设置的内容审查豁免'}
    if not config.ENABLE_AI_FILTER:
        return {'status': 'skipped', 'is_spam': False, 'reason': '管理员关闭了 AI 审查'}
    text = message_text(message)
    local = quick_advertising_check(text)
    if local:
        return local
    if precheck:
        return {'status': 'precheck_passed', 'reason': '快速广告规则未命中，不等于 AI 审查通过'}
    if _admin_replied is None:
        _admin_replied = await db.has_admin_replied(user_id)
    if _admin_replied:
        return {'status': 'bypassed_after_admin_reply', 'is_spam': False,
                'category': 'safe', 'reason': '管理员已成功回复，本轮后续消息跳过 AI 审查'}
    # Only the first N delivered messages start AI moderation. Later messages
    # remain subject to blacklist, rate limits and local safety checks.
    if _passed_count is None:
        _passed_count = await store.passed_message_count(user_id)
    if _passed_count >= config.NEW_USER_STRICT_MESSAGES:
        return {'status': 'bypassed_after_initial_review', 'is_spam': False,
                'category': 'safe', 'reason': '用户已完成前几条消息审查，按配置跳过 AI 审核'}

    if _blocked_count is None:
        _blocked_count = await store.blocked_message_count(user_id)

    # For brand-new users with no prior passed or blocked messages, quarantine
    # bare referral/contact messages locally without spending AI tokens.
    # If _blocked_count > 0, let AI evaluate with prior-block context so split
    # ad campaigns can be scored as 'blocked' and count toward auto-ban strikes.
    if _passed_count == 0 and _blocked_count == 0 and not getattr(message, 'photo', None) and not getattr(message, 'sticker', None):
        bare_contact = new_user_bare_contact_check(text)
        if bare_contact:
            return bare_contact

    if _context_summary is None:
        recent_events = await store.recent_session_context(user_id)
        _context_summary = format_moderation_context(recent_events)

    try:
        image_bytes = None
        if message.photo:
            photo_file = await asyncio.wait_for(message.photo[-1].get_file(), config.AI_TIMEOUT_SECONDS)
            image_bytes = await asyncio.wait_for(photo_file.download_as_bytearray(), config.AI_TIMEOUT_SECONDS)
        elif message.sticker and not message.sticker.is_animated and not message.sticker.is_video:
            sticker_file = await asyncio.wait_for(message.sticker.get_file(), config.AI_TIMEOUT_SECONDS)
            sticker_bytes = await asyncio.wait_for(sticker_file.download_as_bytearray(), config.AI_TIMEOUT_SECONDS)
            image_bytes = await sticker_to_image(sticker_bytes)
        # No claim that video/audio/documents are scanned: quarantine them for human review.
        unsupported = any(getattr(message, kind, None) for kind in
                          ('video', 'animation', 'video_note', 'voice', 'audio', 'document', 'story'))
        unsupported = unsupported or bool(message.sticker and
                                           (message.sticker.is_animated or message.sticker.is_video))
        if unsupported or (not text.strip() and not image_bytes):
            return {'status': 'review', 'is_spam': False, 'category': 'uncertain',
                    'reason': '该媒体内容尚无法完整自动审查，需要人工审核'}
        call_kwargs = {"context_summary": _context_summary} if _context_summary else {}
        verdict = await gemini_service.analyze_message(message, image_bytes, **call_kwargs)
        # Never allow a user with recent blocked messages in the same session
        # to silently slip a follow-up message (e.g. bare contact info) past review.
        if _blocked_count > 0 and verdict.get('status') == 'passed':
            verdict = {
                **verdict,
                'status': 'review',
                'reason': f"该用户本轮已有 {_blocked_count} 次违规拦截记录，后续消息需人工确认：" + verdict.get('reason', ''),
            }
        return verdict
    except Exception as error:
        logger.warning('内容审查预处理失败: %s', type(error).__name__)
        kind, detail = classify_error(error)
        return {'status': 'error', 'is_spam': False, 'reason': '审查异常，直接放行并通知管理员',
                'error': kind, 'error_detail': detail}


async def check_batch(updates, context, user_id, *, operation='new', precheck=False):
    from services.moderation_review import notify_review
    messages = [update.effective_message for update in updates]
    exempted = await db.is_exempted(user_id)
    skip_session_queries = bool(exempted or precheck or not config.ENABLE_AI_FILTER)
    admin_replied = None if skip_session_queries else await db.has_admin_replied(user_id)
    passed_count = (
        None
        if (skip_session_queries or admin_replied)
        else await store.passed_message_count(user_id)
    )
    need_ai_context = (
        not skip_session_queries
        and not admin_replied
        and (passed_count is not None and passed_count < config.NEW_USER_STRICT_MESSAGES)
    )
    blocked_count = await store.blocked_message_count(user_id) if need_ai_context else 0
    context_summary = (
        format_moderation_context(await store.recent_session_context(user_id))
        if need_ai_context
        else ""
    )

    if len(messages) > 1:
        verdicts = await asyncio.gather(
            *(
                assess(
                    message,
                    user_id,
                    precheck=precheck,
                    _exempted=exempted,
                    _admin_replied=admin_replied,
                    _passed_count=passed_count,
                    _blocked_count=blocked_count,
                    _context_summary=context_summary,
                )
                for message in messages
            )
        )
    else:
        verdicts = [
            await assess(
                message,
                user_id,
                precheck=precheck,
                _exempted=exempted,
                _admin_replied=admin_replied,
                _passed_count=passed_count,
                _blocked_count=blocked_count,
                _context_summary=context_summary,
            )
            for message in messages
        ]

    for message, verdict in zip(messages, verdicts):
        if verdict['status'] == 'error':
            try:
                await notify_ai_failure(context, verdict)
            except Exception:
                logger.exception('AI 异常通知失败')
            if blocked_count > 0:
                verdict = {
                    **verdict,
                    'status': 'review',
                    'reason': f"AI 审查异常，且该用户本轮已有 {blocked_count} 次拦截记录，转人工确认",
                }
            else:
                verdict = {**verdict, 'status': 'error_allowed'}
        await store.audit(user_id, message, verdict, 'precheck' if precheck else 'delivery')
        if verdict['status'] == 'blocked':
            reason = verdict.get('reason', '广告内容')
            await db.save_filtered_message(
                user_id, message.message_id,
                message.text or message.caption,
                reason,
            )
            strikes = await store.blocked_message_count(user_id)
            if config.AUTO_BLOCK_STRIKES > 0 and strikes >= config.AUTO_BLOCK_STRIKES:
                await db.add_to_blacklist(
                    user_id,
                    reason=f"本轮累计 {strikes} 次触发违规/广告拦截自动封禁（末次：{reason[:120]}）",
                    blocked_by=config.BOT_ID or 0,
                    permanent=True,
                )
                await store.supersede_held_reviews(
                    user_id,
                    f"用户累计 {strikes} 次拦截已被自动封禁",
                )
                user_data = getattr(context, "user_data", None)
                if isinstance(user_data, dict):
                    user_data.pop("pending_updates", None)
                    user_data.pop("pending_update", None)
                try:
                    await messages[0].reply_text(
                        "您的消息多次违反规则被拦截，账号已被封禁。\n\n如有疑问请联系管理员。"
                    )
                except Exception:
                    logger.exception('通知用户自动封禁结果失败')
                await _notify_admins_auto_ban(context, user_id, strikes, reason)
                return False

            try:
                await messages[0].reply_text('您的消息已被系统拦截，未传递给管理员。\n\n原因：' + reason)
            except Exception:
                logger.exception('通知用户拦截结果失败，消息已保存')
            return False
        if verdict['status'] not in {'passed', 'skipped', 'precheck_passed', 'error_allowed', 'bypassed_after_initial_review', 'bypassed_after_admin_reply'}:
            review_id = await store.hold(updates, user_id, verdict, operation)
            try:
                await messages[0].reply_text('消息已保存，等待管理员审核；请勿重复发送。')
            except Exception:
                logger.exception('通知用户审核结果失败，消息已保存')
            await notify_review(context, review_id)
            return False
    return True
