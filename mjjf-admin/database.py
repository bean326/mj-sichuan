import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlsplit

from werkzeug.security import generate_password_hash


USERNAME = re.compile(r'[a-z0-9_.-]{3,40}')
ACCOUNT_PASSWORD_MIN = 6
NEW_ACCOUNT_PASSWORD_MAX = 12
LEGACY_ACCOUNT_PASSWORD_MAX = 128
HANDS_PER_ROUND_TYPE = 'INTEGER NULL CHECK (hands_per_round BETWEEN 1 AND 32)'
EVENT_TIME_COLUMNS = ('planned_start_at', 'planned_end_at', 'started_at')


class MySQLConnection:
    def __init__(self, url):
        import pymysql
        from pymysql.constants import FIELD_TYPE
        from pymysql.converters import conversions
        from pymysql.cursors import DictCursor

        address = urlsplit(url)
        schema = address.path.removeprefix('/')
        if (not address.hostname or not address.username or address.query or address.fragment
                or not re.fullmatch(r'[a-zA-Z0-9_]{1,64}', schema)):
            raise ValueError('MySQL 连接须使用 mysql://账号:密码@主机:端口/数据库。')
        self.connection = pymysql.connect(host=address.hostname, port=address.port or 3306,
            user=unquote(address.username), password=unquote(address.password or ''), database=schema,
            charset='utf8mb4', cursorclass=DictCursor, conv={**conversions, FIELD_TYPE.DATETIME: str},
            connect_timeout=5, read_timeout=12, write_timeout=12, autocommit=True)
        try:
            self.execute("SET SESSION time_zone = '+00:00', innodb_lock_wait_timeout = 10")
            self.execute('SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED')
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        self.connection.begin()
        return self

    def __exit__(self, error_type, *_):
        if error_type is None:
            self.connection.commit()
        else:
            self.connection.rollback()

    def execute(self, statement, values=()):
        with self.connection.cursor() as cursor:
            cursor.execute(statement.replace('?', '%s'), values or None)
            return cursor

    def executemany(self, statement, rows):
        with self.connection.cursor() as cursor:
            cursor.executemany(statement.replace('?', '%s'), rows)

    def executescript(self, ddl):
        for statement in ddl.split(';'):
            if statement.strip():
                self.execute(statement)

    def close(self):
        self.connection.close()


def is_mysql(source):
    return isinstance(source, str) and source.startswith('mysql://')


def connect(path):
    if is_mysql(path):
        return closing(MySQLConnection(path))
    if isinstance(path, str) and '://' in path:
        raise ValueError('云端数据库连接须使用 mysql://。')
    database = sqlite3.connect(path, timeout=10)
    database.row_factory = sqlite3.Row
    database.execute('PRAGMA foreign_keys = ON')
    return closing(database)


def initialize(path):
    if is_mysql(path):
        from pymysql import MySQLError

        with connect(path) as database:
            database.executescript(Path(__file__).with_name('mysql_schema.sql').read_text(encoding='utf-8'))
            types = {'hands_per_round': HANDS_PER_ROUND_TYPE, **dict.fromkeys(EVENT_TIME_COLUMNS, 'DATETIME NULL')}
            existing = {column['Field'] for column in database.execute('SHOW COLUMNS FROM events')}
            for name in types.keys() - existing:
                try:
                    database.execute(f'ALTER TABLE events ADD COLUMN {name} {types[name]}')
                except MySQLError as error:
                    if error.args[0] != 1060:
                        raise
            if not database.execute('SELECT 1 FROM instance_admin').fetchone():
                database.execute('''INSERT IGNORE INTO instance_admin(singleton, account_id)
                    SELECT 1, id FROM accounts ORDER BY id LIMIT 1''')
        return
    if isinstance(path, str) and '://' in path:
        raise ValueError('云端数据库连接须使用 mysql://。')
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as database:
        database.execute('PRAGMA journal_mode = WAL')
        database.executescript(f'''
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS instance_admin (
                singleton INTEGER NOT NULL PRIMARY KEY CHECK (singleton = 1),
                account_id INTEGER NOT NULL REFERENCES accounts(id)
            );
            CREATE TABLE IF NOT EXISTS events (
                id TEXT NOT NULL PRIMARY KEY,
                owner_id INTEGER NOT NULL REFERENCES accounts(id),
                name TEXT NOT NULL,
                ruleset TEXT NOT NULL,
                round_count INTEGER NOT NULL CHECK (round_count BETWEEN 1 AND 100),
                hands_per_round {HANDS_PER_ROUND_TYPE},
                status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'running', 'finished')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                planned_start_at TEXT NULL,
                planned_end_at TEXT NULL,
                started_at TEXT NULL
            );
            CREATE INDEX IF NOT EXISTS events_owner ON events(owner_id, created_at DESC);
        ''')
        with database:
            database.execute('BEGIN IMMEDIATE')
            types = {'hands_per_round': HANDS_PER_ROUND_TYPE, **dict.fromkeys(EVENT_TIME_COLUMNS, 'TEXT NULL')}
            existing = {column['name'] for column in database.execute('PRAGMA table_info(events)')}
            for name in types.keys() - existing:
                database.execute(f'ALTER TABLE events ADD COLUMN {name} {types[name]}')
            database.execute('''INSERT OR IGNORE INTO instance_admin(singleton, account_id)
                SELECT 1, id FROM accounts ORDER BY id LIMIT 1''')


def account_is_admin(database, account_id):
    return database.execute('SELECT 1 FROM instance_admin WHERE singleton = 1 AND account_id = ?', (account_id,)).fetchone() is not None


def account_password_hash(password):
    if not isinstance(password, str) or not ACCOUNT_PASSWORD_MIN <= len(password) <= NEW_ACCOUNT_PASSWORD_MAX:
        raise ValueError(f'密码须为 {ACCOUNT_PASSWORD_MIN}–{NEW_ACCOUNT_PASSWORD_MAX} 个字符。')
    if any(character in password for character in ('\r', '\n', '\0')):
        raise ValueError('密码不能含换行或空字符。')
    return generate_password_hash(password)


def create_account(path, username, password, *, first_only=False, administrator_id=None):
    if not isinstance(username, str) or not USERNAME.fullmatch(username):
        raise ValueError('账号须为 3–40 位小写字母、数字、点、下划线或连字符。')
    password_hash = account_password_hash(password)
    with connect(path) as database, database:
        mysql = is_mysql(path)
        if not mysql:
            database.execute('BEGIN IMMEDIATE')
        if first_only and database.execute('SELECT 1 FROM accounts LIMIT 1').fetchone():
            raise ValueError('本系统已有管理员；其他账号请登录管理后台创建。')
        if administrator_id is not None and not account_is_admin(database, administrator_id):
            raise PermissionError('只有系统管理员可以管理账号。')
        conflict = 'ON DUPLICATE KEY UPDATE id = id' if mysql else 'ON CONFLICT (username) DO NOTHING'
        inserted = database.execute(f'INSERT INTO accounts(username, password_hash) VALUES (?, ?) {conflict}', (username, password_hash))
        if inserted.rowcount != 1:
            raise ValueError('该账号已经存在。')
        if first_only:
            account = database.execute('SELECT id FROM accounts WHERE username = ?', (username,)).fetchone()
            conflict = 'ON DUPLICATE KEY UPDATE account_id = account_id' if mysql else 'ON CONFLICT (singleton) DO NOTHING'
            recorded = database.execute(f'INSERT INTO instance_admin(singleton, account_id) VALUES (1, ?) {conflict}', (account['id'],))
            if recorded.rowcount != 1:
                raise ValueError('本系统已有管理员；其他账号请登录管理后台创建。')


def reset_account_password(path, password, *, username=None, administrator_id=None):
    password_hash = account_password_hash(password)
    with connect(path) as database, database:
        if administrator_id is None:
            account = database.execute('''SELECT accounts.id, accounts.username FROM instance_admin
                JOIN accounts ON accounts.id = instance_admin.account_id WHERE singleton = 1''').fetchone()
            if account is None:
                raise ValueError('尚未设置系统管理员。')
        else:
            if not account_is_admin(database, administrator_id):
                raise PermissionError('只有系统管理员可以管理账号。')
            account = database.execute('SELECT id, username FROM accounts WHERE username = ?', (username,)).fetchone()
            if account is None:
                raise LookupError('账号不存在。')
            if account_is_admin(database, account['id']):
                raise PermissionError('系统管理员密码需在运行软件的电脑或服务器终端重置。')
        database.execute('UPDATE accounts SET password_hash = ? WHERE id = ?', (password_hash, account['id']))
        return account['username']
