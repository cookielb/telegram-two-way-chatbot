import asyncio
import logging
import sys
from telegram import Update
from telegram.ext import Application, ContextTypes
from config import config
from handlers import register_handlers
from database.db_manager import DatabaseManager, db_manager
from services.telegram_commands import register_bot_commands

logger = logging.getLogger(__name__)


async def post_init(app: Application):
    config.BOT_ID = app.bot.id
    config.BOT_USERNAME = app.bot.username
    logger.info("Bot ID: %s 已设置", config.BOT_ID)
    logger.info("Bot Username: %s 已设置", config.BOT_USERNAME)
    await register_bot_commands(app)
    from services.ai_service import ai_service
    provider = await ai_service.get_provider()
    if config.ENABLE_AI_FILTER and provider is None:
        logger.error('AI 审查已启用但当前服务没有密钥；用户消息将直接放行，并在收到消息时通知管理员。请在 /panel 配置 AI 服务。')
    if config.VERIFICATION_ENABLED and provider is not None:
        ai_service.start_verification_pool(initial_warmup=True)


async def post_shutdown(app: Application):
    from handlers.user_handler import drain_background_autoreply_tasks
    from services.ai_service import ai_service

    await ai_service.stop_verification_pool()
    await drain_background_autoreply_tasks()
    await db_manager.close()


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    update_summary = "none"
    if isinstance(update, Update):
        chat_id = update.effective_chat.id if update.effective_chat else None
        user_id = update.effective_user.id if update.effective_user else None
        update_summary = f"update_id={update.update_id} chat_id={chat_id} user_id={user_id}"
    logger.error(
        "处理更新时发生未捕获异常 (%s)",
        update_summary,
        exc_info=context.error,
    )


def main():
    logging.basicConfig(
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        level=logging.INFO
    )
    # 避免 httpx 在 INFO 日志中输出包含 Bot Token 的完整请求 URL
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    config.validate()

    # Python 3.14 不再为主线程隐式创建事件循环，显式设置可兼容 PTB 的 run_polling。
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    manager = DatabaseManager(config.DATABASE_PATH)
    loop.run_until_complete(manager.initialize())

    app = (
        Application.builder()
        .token(config.BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    register_handlers(app)
    app.add_error_handler(error_handler)

    logger.info("Bot启动中...")
    app.run_polling(allowed_updates=[
        Update.MESSAGE,
        Update.EDITED_MESSAGE,
        Update.CALLBACK_QUERY,
    ])

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        logging.info("Bot已停止")
    except Exception as e:
        logging.error(f"启动失败: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
