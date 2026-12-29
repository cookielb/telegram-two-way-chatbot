from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, filters
from .command_handler import start, help_command, block, unblock, getid, autoreply, panel, exempt
from .user_handler import handle_edited_message, handle_message, handle_unsupported_message
from .callback_handler import handle_callback
from .admin_handler import handle_admin_edit, handle_admin_reply
from config import config
from services.moderation_review import show_reviews, show_audit

def register_handlers(app: Application):
    new_message = filters.UpdateType.MESSAGE
    app.add_handler(CommandHandler("review", show_reviews, filters=new_message))
    app.add_handler(CommandHandler("audit", show_audit, filters=new_message))
    app.add_handler(CommandHandler("getid", getid, filters=new_message))
    app.add_handler(CommandHandler(
        "start",
        start,
        filters=new_message & filters.ChatType.PRIVATE,
    ))
    app.add_handler(CommandHandler(
        "help",
        help_command,
        filters=new_message & filters.ChatType.PRIVATE,
    ))
    
    if config.FORUM_GROUP_ID and config.ADMIN_IDS:
        relayable_content = (
            filters.TEXT
            | filters.ANIMATION
            | filters.AUDIO
            | filters.Document.ALL
            | filters.PHOTO
            | filters.Sticker.ALL
            | filters.VIDEO
            | filters.VIDEO_NOTE
            | filters.VOICE
        )
        unsupported_content = (
            filters.CONTACT
            | filters.Dice.ALL
            | filters.GAME
            | filters.LOCATION
            | filters.POLL
            | filters.STORY
            | filters.VENUE
        )
        admin_chat = filters.Chat(chat_id=config.FORUM_GROUP_ID)
        configured_admin = filters.User(user_id=config.ADMIN_IDS)

        app.add_handler(CommandHandler("block", block, filters=new_message))
        app.add_handler(CommandHandler("unblock", unblock, filters=new_message))
        app.add_handler(CommandHandler("panel", panel, filters=new_message))
        app.add_handler(CommandHandler("autoreply", autoreply, filters=new_message))
        app.add_handler(CommandHandler("exempt", exempt, filters=new_message))
        
        app.add_handler(MessageHandler(
            filters.UpdateType.MESSAGE & admin_chat & configured_admin &
            relayable_content,
            handle_admin_reply
        ))

        app.add_handler(MessageHandler(
            filters.UpdateType.EDITED_MESSAGE & admin_chat & configured_admin &
            relayable_content,
            handle_admin_edit
        ))
        
        app.add_handler(MessageHandler(
            filters.UpdateType.MESSAGE & relayable_content &
            filters.ChatType.PRIVATE,
            handle_message
        ))

        app.add_handler(MessageHandler(
            filters.UpdateType.MESSAGE & unsupported_content &
            filters.ChatType.PRIVATE,
            handle_unsupported_message
        ))

        app.add_handler(MessageHandler(
            filters.UpdateType.EDITED_MESSAGE & relayable_content &
            filters.ChatType.PRIVATE,
            handle_edited_message
        ))
        
        app.add_handler(CallbackQueryHandler(handle_callback))
    else:
        print("警告: FORUM_GROUP_ID 或 ADMIN_IDS 未设置。已禁用大部分功能。")
