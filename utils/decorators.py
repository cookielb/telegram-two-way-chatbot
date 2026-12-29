from functools import wraps

from telegram import Update
from telegram.ext import ContextTypes

from config import config
from database.models import is_admin, is_blacklisted
from services.rate_limiter import rate_limiter


async def allow_public_command(user_id: int) -> bool:
    if config.ADMIN_IDS and await is_admin(user_id):
        return True
    blocked, _ = await is_blacklisted(user_id)
    if blocked:
        return False
    over_limit, _ = await rate_limiter.check_user_rate_limit(user_id, scope="command")
    return not over_limit


def admin_only(func):
    @wraps(func)
    async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user = update.effective_user
        message = update.effective_message
        if not user or not message:
            return
        if not config.ADMIN_IDS:
            if await allow_public_command(user.id):
                await message.reply_text("抱歉，管理员功能尚未启用。")
            return
        if not await is_admin(user.id):
            if await allow_public_command(user.id):
                await message.reply_text("抱歉，此功能仅限管理员使用。")
            return
        return await func(update, context, *args, **kwargs)
    return wrapped
