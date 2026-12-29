import asyncio
import html
import logging
import re
import secrets
from types import SimpleNamespace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from database import models as db
from services.media_group_buffer import (
    clear_pending_batches,
    enqueue_serialized,
    forward_pending_batches,
    get_pending_batches,
)
from services.thread_manager import build_user_info_card_keyboard
from services.verification import verify_answer
from .user_handler import _forward_verified_messages

PANEL_CACHE_KEY = "panel_reference_cache"
AI_MODELS_PER_PAGE = 5
ITEMS_PER_PAGE = 5
_PANEL_BACK_KEYBOARD = InlineKeyboardMarkup(
    [[InlineKeyboardButton("返回主面板", callback_data="panel_back")]]
)

logger = logging.getLogger(__name__)


def _cache_panel_reference(application, kind, payload):
    token = secrets.token_hex(6)
    cache = application.bot_data.setdefault(PANEL_CACHE_KEY, {})
    if len(cache) >= 500:
        cache.clear()
    cache[token] = (kind, payload)
    return token


def _resolve_panel_reference(application, token, expected_kind):
    cache = application.bot_data.get(PANEL_CACHE_KEY, {})
    value = cache.get(token)
    if not value:
        return None
    kind, payload = value
    if kind != expected_kind:
        return None
    return payload


async def _refresh_usercard_keyboard(query, target_user_id: int):
    keyboard = await build_user_info_card_keyboard(target_user_id)

    try:
        await query.edit_message_reply_markup(reply_markup=keyboard)
    except BadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            raise


def _build_ai_model_selection_view(application, provider_type: str, feature_type: str, models: list, page: int = 1):
    total = len(models)
    total_pages = max(1, (total + AI_MODELS_PER_PAGE - 1) // AI_MODELS_PER_PAGE)
    page = max(1, min(page, total_pages))
    start = (page - 1) * AI_MODELS_PER_PAGE
    page_models = models[start:start + AI_MODELS_PER_PAGE]

    feature_name_map = {
        'filter': '内容审查',
        'verification': '验证码生成',
        'autoreply': '自动回复',
    }
    feature_name = feature_name_map.get(feature_type, feature_type)

    keyboard = []
    for model in page_models:
        token = _cache_panel_reference(
            application,
            "ai_model",
            {
                "provider_type": provider_type,
                "feature_type": feature_type,
                "model_name": model,
            },
        )
        keyboard.append([InlineKeyboardButton(model, callback_data=f"setmref:{token}")])

    nav_buttons = []
    callback_prefix = f"ai_select_model_{provider_type}_{feature_type}"
    if page > 1:
        nav_buttons.append(InlineKeyboardButton("上一页", callback_data=f"{callback_prefix}_{page - 1}"))
    if page < total_pages:
        nav_buttons.append(InlineKeyboardButton("下一页", callback_data=f"{callback_prefix}_{page + 1}"))
    if nav_buttons:
        keyboard.append(nav_buttons)

    keyboard.append([InlineKeyboardButton("返回上一级", callback_data=f"ai_config_models_{provider_type}")])

    message = (
        f"请选择 {provider_type.upper()} {feature_name} 模型:\n"
        f"第 {page}/{total_pages} 页，共 {total} 个模型"
    )
    return message, InlineKeyboardMarkup(keyboard)


async def _render_ai_settings_view():
    async with db.db_manager.get_connection() as conn:
        cursor = await conn.execute("""
            SELECT key, value FROM settings
            WHERE key IN (
                'ai_provider',
                'gemini_model_filter', 'gemini_model_verification', 'gemini_model_autoreply',
                'openai_model_filter', 'openai_model_verification', 'openai_model_autoreply'
            )
        """)
        settings = {row[0]: row[1] for row in await cursor.fetchall()}

    current_provider = settings.get('ai_provider', 'gemini')
    provider_name = "Gemini" if current_provider == 'gemini' else "OpenAI"

    message = (
        f"🤖 <b>AI 模型设置</b>\n\n"
        f"当前提供商: <code>{html.escape(provider_name)}</code>\n\n"
        f"<b>Gemini 模型</b>:\n"
        f"• 审查: <code>{html.escape(settings.get('gemini_model_filter', 'N/A'))}</code>\n"
        f"• 验证: <code>{html.escape(settings.get('gemini_model_verification', 'N/A'))}</code>\n"
        f"• 回复: <code>{html.escape(settings.get('gemini_model_autoreply', 'N/A'))}</code>\n\n"
        f"<b>OpenAI 模型</b>:\n"
        f"• 审查: <code>{html.escape(settings.get('openai_model_filter', 'N/A'))}</code>\n"
        f"• 验证: <code>{html.escape(settings.get('openai_model_verification', 'N/A'))}</code>\n"
        f"• 回复: <code>{html.escape(settings.get('openai_model_autoreply', 'N/A'))}</code>\n\n"
        f"请选择要配置的项目:"
    )

    keyboard = [
        [
            InlineKeyboardButton(f"{'✅ ' if current_provider == 'gemini' else ''}使用 Gemini", callback_data="ai_set_provider_gemini"),
            InlineKeyboardButton(f"{'✅ ' if current_provider == 'openai' else ''}使用 OpenAI", callback_data="ai_set_provider_openai"),
        ],
        [
            InlineKeyboardButton("配置 Gemini 模型", callback_data="ai_config_models_gemini"),
            InlineKeyboardButton("配置 OpenAI 模型", callback_data="ai_config_models_openai"),
        ],
        [InlineKeyboardButton("返回主面板", callback_data="panel_back")],
    ]
    return message, InlineKeyboardMarkup(keyboard)


def _build_ai_feature_menu(provider_type: str):
    message = f"请选择要配置的 {provider_type.upper()} 功能模型:"
    keyboard = [
        [InlineKeyboardButton("内容审查模型", callback_data=f"ai_select_model_{provider_type}_filter")],
        [InlineKeyboardButton("验证码生成模型", callback_data=f"ai_select_model_{provider_type}_verification")],
        [InlineKeyboardButton("自动回复模型", callback_data=f"ai_select_model_{provider_type}_autoreply")],
        [InlineKeyboardButton("返回设置", callback_data="panel_ai_settings")],
    ]
    return message, InlineKeyboardMarkup(keyboard)


async def _render_autoreply_menu():
    is_enabled = await db.get_autoreply_enabled()
    status_text = "已启用" if is_enabled else "已禁用"
    message = (
        f"自动回复管理\n\n"
        f"当前状态: {status_text}\n\n"
        f"请选择操作："
    )
    keyboard = [
        [
            InlineKeyboardButton(
                "关闭自动回复" if is_enabled else "开启自动回复",
                callback_data="panel_autoreply_toggle",
            )
        ],
        [InlineKeyboardButton("管理知识库", callback_data="panel_autoreply_kb_list_page_1")],
        [InlineKeyboardButton("添加知识条目", callback_data="panel_autoreply_kb_add")],
        [InlineKeyboardButton("返回主面板", callback_data="panel_back")],
    ]
    return message, InlineKeyboardMarkup(keyboard)


async def _render_kb_list_view(page: int):
    entries = await db.get_all_knowledge_entries()
    if not entries:
        return "知识库为空", _PANEL_BACK_KEYBOARD

    total_pages = (len(entries) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
    page = max(1, min(page, total_pages))
    start_idx = (page - 1) * ITEMS_PER_PAGE
    page_entries = entries[start_idx:start_idx + ITEMS_PER_PAGE]

    message = f"知识库条目 (第 {page}/{total_pages} 页)\n\n"
    keyboard = []
    for entry in page_entries:
        title = entry['title'][:30] + "..." if len(entry['title']) > 30 else entry['title']
        keyboard.append([
            InlineKeyboardButton(title, callback_data=f"panel_autoreply_kb_view_{entry['id']}")
        ])
        keyboard.append([
            InlineKeyboardButton("编辑", callback_data=f"panel_autoreply_kb_edit_{entry['id']}"),
            InlineKeyboardButton("删除", callback_data=f"panel_autoreply_kb_delete_{entry['id']}"),
        ])

    nav_buttons = []
    if page > 1:
        nav_buttons.append(InlineKeyboardButton("上一页", callback_data=f"panel_autoreply_kb_list_page_{page - 1}"))
    if page < total_pages:
        nav_buttons.append(InlineKeyboardButton("下一页", callback_data=f"panel_autoreply_kb_list_page_{page + 1}"))
    if nav_buttons:
        keyboard.append(nav_buttons)

    keyboard.append([InlineKeyboardButton("返回主面板", callback_data="panel_back")])
    return message, InlineKeyboardMarkup(keyboard)


async def _render_exemptions_page(page: int):
    from services import blacklist

    message, keyboard = await blacklist.get_exemptions_keyboard(page=page)
    if keyboard:
        keyboard_buttons = [list(row) for row in keyboard.inline_keyboard]
        keyboard_buttons.append([InlineKeyboardButton("返回主面板", callback_data="panel_back")])
        return message, InlineKeyboardMarkup(keyboard_buttons)
    return message, _PANEL_BACK_KEYBOARD


def _extract_current_page(message_text: str) -> int:
    if "第" in message_text and "/" in message_text:
        match = re.search(r'第\s*(\d+)/', message_text)
        if match:
            return int(match.group(1))
    return 1


async def _forward_pending_batches(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
) -> bool:
    return await forward_pending_batches(context, user_id, _forward_verified_messages)


async def _process_verification_callback(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    challenge_id: str,
    option_index: int,
):
    result = await verify_answer(user_id, challenge_id, option_index)
    success, message, is_banned, new_question = result[:4]
    ignored = len(result) > 4 and result[4]

    if ignored:
        return

    if is_banned:
        clear_pending_batches(context, user_id)
        await query.edit_message_text(text=message, reply_markup=None)
        return

    if new_question:
        new_question_text, new_keyboard = new_question
        await query.edit_message_text(
            text=f"{message}\n\n{new_question_text}",
            reply_markup=new_keyboard,
        )
        return

    if not success:
        clear_pending_batches(context, user_id)

    try:
        await query.edit_message_text(text=message)
    except TelegramError:
        logger.exception("无法更新验证结果消息，继续处理待转发消息")
    if success:
        had_pending = bool(get_pending_batches(context))
        forwarded = await _forward_pending_batches(context, user_id)
        if not had_pending and not forwarded:
            await query.message.reply_text("现在您可以发送消息了！")
        elif had_pending and not forwarded:
            user_data = await db.get_user(user_id)
            if user_data and user_data.get("is_verified"):
                await query.message.reply_text(
                    "验证已完成，但待发送消息暂时传递失败；消息已保留，"
                    "您下次发送消息时会自动重试。"
                )


class _OnceAnswerQuery:
    def __init__(self, query):
        self._query = query
        self.answered = False

    async def answer(self, *args, **kwargs):
        if self.answered:
            return False
        self.answered = True
        return await self._query.answer(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._query, name)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw_query = update.callback_query
    if not raw_query:
        return
    query = _OnceAnswerQuery(raw_query)
    try:
        await _handle_callback_query(query, context)
    finally:
        if not query.answered:
            try:
                await query.answer()
            except TelegramError:
                pass


async def _require_admin(query, user_id: int, *, alert: bool = True) -> bool:
    if await db.is_admin(user_id):
        return True
    if alert:
        await query.answer("抱歉，您没有权限执行此操作。", show_alert=True)
    return False


async def _handle_callback_query(query, context: ContextTypes.DEFAULT_TYPE):
    data = query.data
    user_id = query.from_user.id

    if data.startswith('review:'):
        from services.moderation_review import handle_review_callback
        await handle_review_callback(query, context)
        return

    if data == 'panel_reviews':
        if not await _require_admin(query, user_id):
            return
        from services.moderation_review import show_reviews
        await show_reviews(
            SimpleNamespace(effective_user=query.from_user, effective_message=query.message),
            SimpleNamespace(args=[]),
        )
        return

    if data.startswith("verify:"):
        try:
            _, challenge_id, option_index_text = data.split(":", 2)
            option_index = int(option_index_text)
        except (TypeError, ValueError):
            return

        async def process_verification():
            try:
                return await _process_verification_callback(
                    query,
                    context,
                    user_id,
                    challenge_id,
                    option_index,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("后台处理用户 %s 的验证回调失败", user_id)
                try:
                    await query.message.reply_text(
                        "验证处理暂时失败，请重新点击当前验证按钮。"
                    )
                except TelegramError:
                    logger.exception("无法通知用户验证回调处理失败")
                return None

        if hasattr(context, "application") and hasattr(context, "bot_data"):
            accepted = enqueue_serialized(context, user_id, process_verification)
            if not accepted:
                await query.message.reply_text(
                    "当前消息队列繁忙，请稍后重新点击验证按钮。"
                )
        else:
            await process_verification()
        return

    if data == "panel_back":
        if not await _require_admin(query, user_id):
            return

        total_users = await db.get_total_users_count()
        blocked_users = await db.get_blocked_users_count()
        exempted_users = await db.get_exemptions_count()
        is_enabled = await db.get_autoreply_enabled()

        message = (
            f"管理面板\n\n"
            f"统计信息:\n\n"
            f"总用户数: {total_users}\n"
            f"黑名单用户数: {blocked_users}\n"
            f"豁免用户数: {exempted_users}\n"
            f"自动回复状态: {'已启用' if is_enabled else '已禁用'}\n\n"
            f"请选择要查看的功能："
        )
        keyboard = [
            [InlineKeyboardButton("黑名单管理", callback_data="panel_blacklist_page_1"), InlineKeyboardButton("所有用户信息", callback_data="panel_stats")],
            [InlineKeyboardButton("被过滤消息", callback_data="panel_filtered_page_1"), InlineKeyboardButton("自动回复管理", callback_data="panel_autoreply")],
            [InlineKeyboardButton("豁免名单管理", callback_data="panel_exemptions_page_1")],
            [InlineKeyboardButton("AI 模型设置", callback_data="panel_ai_settings")],
            [InlineKeyboardButton("待审核消息", callback_data="panel_reviews")],
        ]
        await query.edit_message_text(
            message,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.HTML,
        )

    elif data.startswith("panel_blacklist_page_"):
        from services import blacklist

        if not await _require_admin(query, user_id):
            return

        try:
            page = int(data.split("_")[3])
        except (ValueError, IndexError):
            await query.answer("无效的页码。", show_alert=True)
            return

        message, keyboard = await blacklist.get_blacklist_keyboard(page=page)
        await query.edit_message_text(
            text=message,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
        )

    elif data == "panel_stats":
        from services.blacklist import get_all_users_keyboard

        if not await _require_admin(query, user_id):
            return

        message, keyboard = await get_all_users_keyboard(page=1)
        await query.edit_message_text(
            text=message,
            reply_markup=keyboard or _PANEL_BACK_KEYBOARD,
            parse_mode=ParseMode.HTML,
        )

    elif data.startswith("panel_stats_all_users_page_"):
        from services.blacklist import get_all_users_keyboard

        if not await _require_admin(query, user_id):
            return

        try:
            page = int(data.split("_")[5])
        except (ValueError, IndexError):
            await query.answer("无效的页码。", show_alert=True)
            return

        message, keyboard = await get_all_users_keyboard(page=page)
        await query.edit_message_text(
            text=message,
            reply_markup=keyboard or _PANEL_BACK_KEYBOARD,
            parse_mode=ParseMode.HTML,
        )

    elif data.startswith("panel_filtered_page_"):
        from .admin_handler import _format_filtered_messages, _get_filtered_messages_keyboard

        if not await _require_admin(query, user_id):
            return

        try:
            page = int(data.split("_")[3])
        except (ValueError, IndexError):
            await query.answer("无效的页码。", show_alert=True)
            return

        total_count = await db.get_filtered_messages_count()
        if total_count == 0:
            await query.edit_message_text("没有找到被过滤的消息。", reply_markup=_PANEL_BACK_KEYBOARD)
            return

        total_pages = (total_count + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
        page = max(1, min(page, total_pages))
        offset = (page - 1) * ITEMS_PER_PAGE
        messages = await db.get_filtered_messages(ITEMS_PER_PAGE, offset)
        if not messages:
            await query.edit_message_text("没有找到被过滤的消息。", reply_markup=_PANEL_BACK_KEYBOARD)
            return

        response = await _format_filtered_messages(messages, page, total_pages)
        keyboard = await _get_filtered_messages_keyboard(page, total_pages)
        if keyboard:
            keyboard_buttons = [list(row) for row in keyboard.inline_keyboard]
            keyboard_buttons.append([InlineKeyboardButton("返回主面板", callback_data="panel_back")])
            keyboard = InlineKeyboardMarkup(keyboard_buttons)
        else:
            keyboard = _PANEL_BACK_KEYBOARD
        await query.edit_message_text(response, reply_markup=keyboard)

    elif data == "panel_autoreply":
        if not await _require_admin(query, user_id):
            return

        message, keyboard = await _render_autoreply_menu()
        await query.edit_message_text(message, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data == "panel_ai_settings":
        if not await _require_admin(query, user_id):
            return

        message, keyboard = await _render_ai_settings_view()
        await query.edit_message_text(message, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data.startswith("ai_set_provider_"):
        if not await _require_admin(query, user_id, alert=False):
            return

        new_provider = data.split("_")[3]
        async with db.db_manager.get_connection() as conn:
            await conn.execute("UPDATE settings SET value = ? WHERE key = 'ai_provider'", (new_provider,))
            await conn.commit()
        from services.ai_service import ai_service
        ai_service.invalidate_settings_cache()

        await query.answer(f"已切换 AI 提供商为 {new_provider.upper()}")
        message, keyboard = await _render_ai_settings_view()
        await query.edit_message_text(message, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data.startswith("ai_config_models_"):
        if not await _require_admin(query, user_id, alert=False):
            return

        provider_type = data.split("_")[3]
        message, keyboard = _build_ai_feature_menu(provider_type)
        await query.edit_message_text(message, reply_markup=keyboard)

    elif data.startswith("ai_select_model_"):
        if not await _require_admin(query, user_id, alert=False):
            return

        parts = data.split("_")
        provider_type = parts[3]
        feature_type = parts[4]
        page = 1
        if len(parts) > 5:
            try:
                page = int(parts[5])
            except ValueError:
                page = 1

        from services.ai_service import ai_service
        try:
            models = await ai_service.get_available_models(provider_type)
        except Exception as e:
            await query.answer(f"获取模型失败: {e}", show_alert=True)
            return

        if not models:
            await query.answer("未能获取到模型列表，请检查 API Key 配置。", show_alert=True)
            return

        message, keyboard = _build_ai_model_selection_view(
            context.application,
            provider_type,
            feature_type,
            models,
            page,
        )
        await query.edit_message_text(message, reply_markup=keyboard)

    elif data.startswith("setmref:"):
        if not await _require_admin(query, user_id, alert=False):
            return

        token = data.split(":", 1)[1]
        payload = _resolve_panel_reference(context.application, token, "ai_model")
        if not payload:
            await query.answer("模型选择已过期，请重新打开模型列表。", show_alert=True)
            return

        provider_type = payload["provider_type"]
        feature_type = payload["feature_type"]
        model_name = payload["model_name"]
        setting_key = f"{provider_type}_model_{feature_type}"

        async with db.db_manager.get_connection() as conn:
            await conn.execute("UPDATE settings SET value = ? WHERE key = ?", (model_name, setting_key))
            await conn.commit()
        from services.ai_service import ai_service
        ai_service.invalidate_settings_cache()

        await query.answer(f"已设置 {provider_type.upper()} {feature_type} 模型为 {model_name}")
        message, keyboard = _build_ai_feature_menu(provider_type)
        await query.edit_message_text(message, reply_markup=keyboard)

    elif data == "panel_autoreply_toggle":
        if not await _require_admin(query, user_id):
            return

        is_enabled = await db.get_autoreply_enabled()
        await db.set_autoreply_enabled(not is_enabled)
        new_status = "已启用" if not is_enabled else "已禁用"
        await query.answer(f"自动回复已{new_status}", show_alert=True)

        message, keyboard = await _render_autoreply_menu()
        await query.edit_message_text(message, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data.startswith("panel_autoreply_kb_list_page_"):
        if not await _require_admin(query, user_id):
            return

        try:
            page = int(data.split("_")[5])
        except (ValueError, IndexError):
            page = 1

        message, keyboard = await _render_kb_list_view(page)
        await query.edit_message_text(message, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data.startswith("panel_autoreply_kb_view_"):
        if not await _require_admin(query, user_id):
            return

        try:
            entry_id = int(data.split("_")[4])
        except (ValueError, IndexError):
            await query.answer("无效的条目ID", show_alert=True)
            return

        entry = await db.get_knowledge_entry(entry_id)
        if not entry:
            await query.answer("条目不存在", show_alert=True)
            return

        message = (
            f"<b>知识条目详情</b>\n\n"
            f"ID: <code>{entry['id']}</code>\n"
            f"标题: {html.escape(str(entry['title']))}\n"
            f"内容: {html.escape(str(entry['content']))}\n\n"
            f"创建时间: {html.escape(str(entry['created_at']))}\n"
            f"更新时间: {html.escape(str(entry['updated_at']))}"
        )
        keyboard = [
            [
                InlineKeyboardButton("编辑", callback_data=f"panel_autoreply_kb_edit_{entry_id}"),
                InlineKeyboardButton("删除", callback_data=f"panel_autoreply_kb_delete_{entry_id}"),
            ],
            [InlineKeyboardButton("返回列表", callback_data="panel_autoreply_kb_list_page_1")],
            [InlineKeyboardButton("返回主面板", callback_data="panel_back")],
        ]
        await query.edit_message_text(
            message,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.HTML,
        )

    elif data.startswith("panel_autoreply_kb_edit_"):
        if not await _require_admin(query, user_id):
            return

        try:
            entry_id = int(data.split("_")[4])
        except (ValueError, IndexError):
            await query.answer("无效的条目ID", show_alert=True)
            return

        entry = await db.get_knowledge_entry(entry_id)
        if not entry:
            await query.answer("条目不存在", show_alert=True)
            return

        await query.edit_message_text(
            f"<b>编辑知识条目</b>\n\n"
            f"ID: <code>{entry['id']}</code>\n"
            f"标题: {html.escape(str(entry['title']))}\n"
            f"内容: {html.escape(str(entry['content']))}\n\n"
            f"请使用以下格式发送编辑命令：\n"
            f"<code>/autoreply edit {entry_id} &lt;新标题&gt; &lt;新内容&gt;</code>\n\n"
            f"示例：\n"
            f"<code>/autoreply edit {entry_id} 新标题 新内容</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=_PANEL_BACK_KEYBOARD,
        )

    elif data.startswith("panel_autoreply_kb_delete_"):
        if not await _require_admin(query, user_id):
            return

        try:
            entry_id = int(data.split("_")[4])
        except (ValueError, IndexError):
            await query.answer("无效的条目ID", show_alert=True)
            return

        entry = await db.get_knowledge_entry(entry_id)
        if not entry:
            await query.answer("条目不存在", show_alert=True)
            return

        await db.delete_knowledge_entry(entry_id)
        await query.answer(f"已删除: {entry['title']}", show_alert=True)

        message, keyboard = await _render_kb_list_view(1)
        await query.edit_message_text(message, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    elif data == "panel_autoreply_kb_add":
        if not await _require_admin(query, user_id):
            return

        await query.edit_message_text(
            "<b>添加知识条目</b>\n\n"
            "请使用以下格式发送新条目：\n"
            "<code>/autoreply add &lt;标题&gt; &lt;内容&gt;</code>\n\n"
            "示例：\n"
            "<code>/autoreply add 常见问题 这是问题的答案</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=_PANEL_BACK_KEYBOARD,
        )

    elif data.startswith("usercard_block_"):
        from services.blacklist import block_user, unblock_user

        if not await _require_admin(query, user_id, alert=False):
            return

        try:
            user_id_to_block = int(data.split("_")[2])
        except (ValueError, IndexError):
            return

        is_blocked, _ = await db.is_blacklisted(user_id_to_block)
        if is_blocked:
            await unblock_user(user_id_to_block)
        else:
            await block_user(user_id_to_block, "用户信息卡片快捷封禁", user_id, permanent=True)

        await _refresh_usercard_keyboard(query, user_id_to_block)

    elif data.startswith("usercard_exempt_"):
        if not await _require_admin(query, user_id, alert=False):
            return

        try:
            user_id_to_exempt = int(data.split("_")[2])
        except (ValueError, IndexError):
            return

        if await db.is_exempted(user_id_to_exempt):
            await db.remove_exemption(user_id_to_exempt)
        else:
            await db.add_exemption(
                user_id_to_exempt,
                is_permanent=True,
                exempted_by=user_id,
                reason="用户信息卡片快捷豁免",
            )

        await _refresh_usercard_keyboard(query, user_id_to_exempt)

    elif data.startswith("admin_unblock_"):
        from services import blacklist

        if not await _require_admin(query, user_id):
            return

        try:
            user_id_to_unblock = int(data.split("_")[2])
        except (ValueError, IndexError):
            await query.answer("无效的用户ID。", show_alert=True)
            return

        response = await blacklist.unblock_user(user_id_to_unblock)
        await query.answer(response, show_alert=True)

        current_page = _extract_current_page(query.message.text or "")
        message, keyboard = await blacklist.get_blacklist_keyboard(page=current_page)
        await query.edit_message_text(
            text=message,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
        )

    elif data.startswith("panel_exemptions_page_"):
        if not await _require_admin(query, user_id):
            return

        try:
            page = int(data.split("_")[3])
        except (ValueError, IndexError):
            await query.answer("无效的页码。", show_alert=True)
            return

        message, keyboard = await _render_exemptions_page(page)
        await query.edit_message_text(
            text=message,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
        )

    elif data.startswith("admin_remove_exemption_"):
        if not await _require_admin(query, user_id):
            return

        try:
            user_id_to_remove = int(data.split("_")[3])
        except (ValueError, IndexError):
            await query.answer("无效的用户ID。", show_alert=True)
            return

        await db.remove_exemption(user_id_to_remove)
        await query.answer(f"已移除用户 {user_id_to_remove} 的豁免", show_alert=True)

        current_page = _extract_current_page(query.message.text or "")
        message, keyboard = await _render_exemptions_page(current_page)
        await query.edit_message_text(
            text=message,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
        )

    elif data.startswith(("autoreply_", "stats_", "blacklist_page_", "filtered_page_")):
        await query.answer("该菜单已合并至 /panel，请发送 /panel 打开管理面板。", show_alert=True)
