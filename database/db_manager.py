import asyncio
import aiosqlite
import os
import logging
from contextlib import asynccontextmanager


DEFAULT_SETTINGS = (
    ('autoreply_enabled', '0', '是否启用自动回复功能 (1=是, 0=否)'),
    ('ai_provider', 'gemini', '当前使用的AI提供商 (gemini, openai)'),
    ('gemini_model_filter', 'gemini-2.5-flash', 'Gemini 内容审查模型'),
    ('gemini_model_verification', 'gemini-2.5-flash-lite', 'Gemini 验证码生成模型'),
    ('gemini_model_autoreply', 'gemini-2.5-flash', 'Gemini 自动回复模型'),
    ('openai_model_filter', 'gpt-4.1', 'OpenAI 内容审查模型'),
    ('openai_model_verification', 'gpt-4.1-mini', 'OpenAI 验证码生成模型'),
    ('openai_model_autoreply', 'gpt-4.1', 'OpenAI 自动回复模型'),
)

OBSOLETE_INDEXES = (
    'idx_users_blacklisted',
    'idx_users_username',
    'idx_knowledge_base_title',
)

OBSOLETE_TABLES = (
    'messages',
    'statistics',
    'admins',
    'verification_sessions',
)

OBSOLETE_USER_COLUMNS = (
    'is_blacklisted',
    'verification_attempts',
)

OBSOLETE_BLACKLIST_COLUMNS = (
    'unblock_question',
    'unblock_answer',
    'unblock_attempts',
    'last_unblock_attempt',
)

OBSOLETE_SETTINGS_KEYS = (
    'bot_version',
    'openai_model',
    'gemini_model',
    'welcome_message',
    'verification_enabled',
    'ai_filter_enabled',
    'max_message_length',
    'queue_max_size',
)

class DatabaseManager:
    _instance = None

    def __new__(cls, db_path=None):
        if cls._instance is None:
            cls._instance = super(DatabaseManager, cls).__new__(cls)
            cls._instance.db_path = './data/bot.db'
            cls._instance._conn = None
            cls._instance._conn_db_path = None
            cls._instance._conn_loop = None
            cls._instance._lock = None
            cls._instance._lock_loop = None

        if db_path is not None:
            cls._instance.db_path = os.fspath(db_path)

        if db_path is not None or not getattr(cls._instance, '_data_directory_ready', False):
            cls._instance.ensure_data_directory()
        return cls._instance

    def ensure_data_directory(self):
        directory = os.path.dirname(self.db_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._data_directory_ready = True

    def _get_lock(self, loop):
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def _ensure_connection(self, loop):
        current_path = os.fspath(self.db_path)
        if (
            self._conn is not None
            and self._conn_db_path == current_path
            and self._conn_loop is loop
            and getattr(self._conn, "_running", True)
        ):
            return self._conn

        if self._conn is not None:
            old_conn = self._conn
            old_loop = self._conn_loop
            self._conn = None
            self._conn_db_path = None
            self._conn_loop = None
            if old_loop is loop:
                try:
                    await old_conn.close()
                except Exception:
                    pass

        self.ensure_data_directory()
        conn = await aiosqlite.connect(current_path)
        await conn.execute('PRAGMA journal_mode = WAL')
        await conn.execute('PRAGMA synchronous = NORMAL')
        await conn.execute('PRAGMA foreign_keys = ON')
        await conn.execute('PRAGMA busy_timeout = 5000')
        self._conn = conn
        self._conn_db_path = current_path
        self._conn_loop = loop
        return conn

    async def close(self):
        if self._conn is not None:
            conn = self._conn
            conn_loop = self._conn_loop
            self._conn = None
            self._conn_db_path = None
            self._conn_loop = None
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if conn_loop is running_loop:
                try:
                    await conn.close()
                except Exception:
                    pass

    @asynccontextmanager
    async def get_connection(self):
        loop = asyncio.get_running_loop()
        async with self._get_lock(loop):
            db = await self._ensure_connection(loop)
            try:
                yield db
            except Exception:
                if db.in_transaction:
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                raise

    async def initialize(self):
        async with self.get_connection() as db:
            await self.create_users_table(db)
            await self.create_message_mappings_table(db)
            await self.create_blacklist_table(db)
            await self.create_settings_table(db)
            await self.create_filtered_messages_table(db)
            await self.create_knowledge_base_table(db)
            await self.create_exemptions_table(db)
            await self.create_moderation_tables(db)
            await self.migrate_database(db)
            await db.commit()
        logging.info("数据库初始化完成。")

    async def create_users_table(self, db):
        await db.execute('''
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT NOT NULL,
                last_name TEXT,
                language_code TEXT,
                is_verified INTEGER DEFAULT 0,
                blacklist_strikes INTEGER DEFAULT 0 NOT NULL,
                thread_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_active TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                message_count INTEGER DEFAULT 0
            )
        ''')
        await db.execute('CREATE INDEX IF NOT EXISTS idx_users_verified ON users(is_verified)')
        await db.execute('CREATE INDEX IF NOT EXISTS idx_users_thread ON users(thread_id)')

    async def create_message_mappings_table(self, db):
        await db.execute('''
            CREATE TABLE IF NOT EXISTS message_mappings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                user_chat_id INTEGER NOT NULL,
                user_message_id INTEGER NOT NULL,
                admin_chat_id INTEGER NOT NULL,
                admin_message_id INTEGER NOT NULL,
                thread_id INTEGER NOT NULL,
                origin_side TEXT NOT NULL CHECK (origin_side IN ('user', 'admin')),
                last_edit_date INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (user_chat_id, user_message_id),
                UNIQUE (admin_chat_id, admin_message_id),
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
        ''')
        await db.execute(
            'CREATE INDEX IF NOT EXISTS idx_message_mappings_user ON message_mappings(user_id)'
        )
        await db.execute(
            'CREATE INDEX IF NOT EXISTS idx_message_mappings_thread ON message_mappings(thread_id)'
        )

    async def create_blacklist_table(self, db):
        await db.execute('''
            CREATE TABLE IF NOT EXISTS blacklist (
                user_id INTEGER PRIMARY KEY,
                reason TEXT NOT NULL,
                blocked_by INTEGER NOT NULL,
                blocked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                permanent INTEGER DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
        ''')
        await db.execute('CREATE INDEX IF NOT EXISTS idx_blacklist_blocked_at ON blacklist(blocked_at)')

    async def create_settings_table(self, db):
        await db.execute('''
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                description TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        await db.executemany(
            'INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)',
            DEFAULT_SETTINGS,
        )

    async def create_filtered_messages_table(self, db):
        await db.execute('''
            CREATE TABLE IF NOT EXISTS filtered_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                content TEXT,
                reason TEXT,
                media_type TEXT,
                media_file_id TEXT,
                filtered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
        ''')
        await db.execute('CREATE INDEX IF NOT EXISTS idx_filtered_messages_user_id ON filtered_messages(user_id)')

    async def create_knowledge_base_table(self, db):
        await db.execute('''
            CREATE TABLE IF NOT EXISTS knowledge_base (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

    async def create_exemptions_table(self, db):
        await db.execute('''
            CREATE TABLE IF NOT EXISTS exemptions (
                user_id INTEGER PRIMARY KEY,
                is_permanent INTEGER DEFAULT 0,
                expires_at TIMESTAMP,
                exempted_by INTEGER NOT NULL,
                reason TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
        ''')
        await db.execute('CREATE INDEX IF NOT EXISTS idx_exemptions_expires ON exemptions(expires_at)')
        await db.execute('CREATE INDEX IF NOT EXISTS idx_exemptions_permanent ON exemptions(is_permanent)')

    async def migrate_database(self, db):
        # Drop obsolete indexes before dropping any columns they reference.
        for index_name in OBSOLETE_INDEXES:
            await db.execute(f'DROP INDEX IF EXISTS {index_name}')

        for table_name in OBSOLETE_TABLES:
            await db.execute(f'DROP TABLE IF EXISTS {table_name}')

        cursor = await db.execute('PRAGMA table_info(users)')
        user_columns = {row[1] for row in await cursor.fetchall()}
        if 'blacklist_strikes' not in user_columns:
            await db.execute('ALTER TABLE users ADD COLUMN blacklist_strikes INTEGER DEFAULT 0 NOT NULL')
            logging.info("数据库迁移：成功为 'users' 表添加 'blacklist_strikes' 列。")
        for column_name in OBSOLETE_USER_COLUMNS:
            if column_name in user_columns:
                await db.execute(f'ALTER TABLE users DROP COLUMN {column_name}')

        cursor = await db.execute('PRAGMA table_info(blacklist)')
        blacklist_columns = {row[1] for row in await cursor.fetchall()}
        if 'permanent' not in blacklist_columns:
            await db.execute('ALTER TABLE blacklist ADD COLUMN permanent INTEGER DEFAULT 0')
            logging.info("数据库迁移：成功为 'blacklist' 表添加 'permanent' 列。")
        for column_name in OBSOLETE_BLACKLIST_COLUMNS:
            if column_name in blacklist_columns:
                await db.execute(f'ALTER TABLE blacklist DROP COLUMN {column_name}')

        cursor = await db.execute('PRAGMA table_info(message_mappings)')
        mapping_columns = {row[1] for row in await cursor.fetchall()}
        if 'last_edit_date' not in mapping_columns:
            await db.execute('ALTER TABLE message_mappings ADD COLUMN last_edit_date INTEGER NOT NULL DEFAULT 0')

        placeholders = ', '.join('?' for _ in OBSOLETE_SETTINGS_KEYS)
        await db.execute(
            f'DELETE FROM settings WHERE key IN ({placeholders})',
            OBSOLETE_SETTINGS_KEYS,
        )

    async def create_moderation_tables(self, db):
        await db.executescript('''
            CREATE TABLE IF NOT EXISTS moderation_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                stage TEXT NOT NULL,
                status TEXT NOT NULL,
                risk_score REAL,
                category TEXT,
                reason TEXT,
                provider TEXT,
                model TEXT,
                error TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_moderation_events_user ON moderation_events(user_id, id);
            CREATE TABLE IF NOT EXISTS moderation_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT UNIQUE NOT NULL,
                user_id INTEGER NOT NULL,
                operation TEXT NOT NULL,
                snapshot TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'held',
                verdict TEXT NOT NULL,
                reviewed_by INTEGER,
                resolution TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_moderation_reviews_status ON moderation_reviews(status, id);
        ''')
        cursor = await db.execute('PRAGMA table_info(users)')
        columns = {row[1] for row in await cursor.fetchall()}
        for name in ('verified_at', 'verification_method'):
            if name not in columns:
                await db.execute(f'ALTER TABLE users ADD COLUMN {name} TEXT')
        if 'ai_review_reset_id' not in columns:
            await db.execute('ALTER TABLE users ADD COLUMN ai_review_reset_id INTEGER NOT NULL DEFAULT 0')
        if 'admin_replied' not in columns:
            await db.execute('ALTER TABLE users ADD COLUMN admin_replied INTEGER NOT NULL DEFAULT 0')
        await db.execute('''CREATE TABLE IF NOT EXISTS verification_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            provider TEXT,
            model TEXT,
            fallback_reason TEXT,
            event TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )''')
        # A crash during an API send cannot be retried automatically without risking duplicates.
        await db.execute("UPDATE moderation_reviews SET status = 'uncertain', resolution = '进程退出时发送未确认，请核对话题' WHERE status = 'sending'")

db_manager = DatabaseManager()
