import sys
from pathlib import Path

import pytest_asyncio


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))


@pytest_asyncio.fixture(autouse=True)
async def _close_db_connection_after_test():
    yield
    from database.db_manager import db_manager
    from handlers import user_handler
    from services import media_group_buffer
    from services.ai_service import ai_service

    await ai_service.stop_verification_pool()
    await user_handler.drain_background_autoreply_tasks()
    media_group_buffer._pending_user_buffers.clear()
    await db_manager.close()
