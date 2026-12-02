"""Общие функции: настройки, база SQLite и её копии, даты, ошибки домена."""
import datetime as dt
import json
import os
import re
import sqlite3
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
DB_PATH = os.path.join(DATA_DIR, "360.sqlite")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
BACKUP_KEEP_DAYS = 14
_BACKUP_NAME = re.compile(r"^360-(\d{4}-\d{2}-\d{2})\.sqlite(\.tmp)?$")

_db_lock = threading.RLock()


class BadRequest(Exception):
    """Неверный запрос (HTTP 400). Текст — сообщение пользователю."""


class Forbidden(Exception):
    """Нет прав (HTTP 403). Текст — сообщение пользователю."""


class NotFound(Exception):
    """Не найдено (HTTP 404). Текст — сообщение пользователю."""


class Conflict(Exception):
    """Конфликт состояния (HTTP 409). Текст — сообщение пользователю."""


def load_config():
    path = os.path.join(ROOT, "config.json")
    if not os.path.exists(path):
        path = os.path.join(ROOT, "config.example.json")
    with open(path, encoding="utf-8") as f:
        config = json.load(f)
    apply_timezone(config.get("timezone"))
    return config


def apply_timezone(name):
    """Часовой пояс процесса: от него зависят отметки времени, «сегодня» и сроки сессий.
    Нужен, когда сервер работает в UTC. На Windows не применяется — там берётся пояс системы."""
    if name and hasattr(time, "tzset") and os.environ.get("TZ") != name:
        os.environ["TZ"] = name
        time.tzset()


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, fio TEXT NOT NULL, position TEXT NOT NULL DEFAULT '',
  login TEXT NOT NULL UNIQUE, pwd_hash TEXT NOT NULL, salt TEXT NOT NULL, is_admin INTEGER NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 1, b24_user_id INTEGER, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS assessments (id INTEGER PRIMARY KEY, subject_id INTEGER NOT NULL, is_manager INTEGER NOT NULL,
  deadline TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', created_by INTEGER NOT NULL, created_at TEXT NOT NULL,
  closed_at TEXT);                                   -- status: active | finished | cancelled
CREATE TABLE IF NOT EXISTS b24_projects (
  assessment_id INTEGER PRIMARY KEY REFERENCES assessments(id),
  name TEXT NOT NULL, marker TEXT NOT NULL UNIQUE, project_id INTEGER UNIQUE,
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
  creation_started INTEGER NOT NULL DEFAULT 0);
-- AUTOINCREMENT: номер удалённой анкеты не достаётся новой — он стоит в названии задачи Битрикс24
CREATE TABLE IF NOT EXISTS assignments (id INTEGER PRIMARY KEY AUTOINCREMENT, assessment_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft', sent_at TEXT NOT NULL,
  submitted_at TEXT, returned_at TEXT, b24_task_id INTEGER, UNIQUE (assessment_id, user_id));
                                                     -- status: draft | submitted | closed
CREATE TABLE IF NOT EXISTS answers (assignment_id INTEGER NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
  updated_at TEXT NOT NULL, PRIMARY KEY (assignment_id, key));
CREATE TABLE IF NOT EXISTS b24_ops (id INTEGER PRIMARY KEY AUTOINCREMENT, assignment_id INTEGER NOT NULL,
  op TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
  done_at TEXT, created_at TEXT NOT NULL);           -- op: create | deadline | comment | complete | renew
CREATE TABLE IF NOT EXISTS reminders (assignment_id INTEGER NOT NULL, day INTEGER NOT NULL, sent_at TEXT NOT NULL,
  PRIMARY KEY (assignment_id, day));
"""


def connect(path=None):
    if path is None:
        os.makedirs(DATA_DIR, exist_ok=True)
        path = DB_PATH
    con = sqlite3.connect(path, check_same_thread=False, timeout=30)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def db_lock():
    return _db_lock


def backup_db(con, folder=BACKUP_DIR, day=None):
    """Копия базы за день: folder/360-ГГГГ-ММ-ДД.sqlite через SQLite backup API, под общей блокировкой.
    Если копия за этот день уже есть, новая не снимается. Копии старше BACKUP_KEEP_DAYS дней удаляются,
    как и временные файлы оборванных копий за прошлые дни. Возвращает путь новой копии или None."""
    day = day or today()
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"360-{day.isoformat()}.sqlite")
    made = None
    if not os.path.exists(path):
        # сначала во временный файл: оборванная копия не займёт место дневной
        tmp = path + ".tmp"
        if os.path.exists(tmp):
            os.remove(tmp)
        dest = sqlite3.connect(tmp)
        try:
            with db_lock():
                con.backup(dest)
        finally:
            dest.close()
        os.replace(tmp, path)
        made = path
    oldest = day - dt.timedelta(days=BACKUP_KEEP_DAYS)
    for name in os.listdir(folder):
        m = _BACKUP_NAME.match(name)
        try:
            # временный файл прошлого дня — копия, оборванная выключением или сбоем: её уже не закончат
            old = m is not None and dt.date.fromisoformat(m.group(1)) < (day if m.group(2) else oldest)
        except ValueError:  # имя похоже, но это не дата — файл не наш
            old = False
        if old:
            os.remove(os.path.join(folder, name))
    return made


def now():
    return dt.datetime.now().isoformat(timespec="seconds")


def today():
    return dt.date.today()
