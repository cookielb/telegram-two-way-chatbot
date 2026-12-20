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
    await db_manager.close()
