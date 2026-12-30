"""Studia accounts for the hosted mode: users, invites, sessions and login throttling."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from core.log import redact
from core.observability.findings import _headline
from core.observability.runs import TRAIL_HEAD, normalize_papers, normalize_trail, rerun_check

ITERATIONS = 600_000  # PBKDF2-SHA256, OWASP 2023; scrypt is missing from LibreSSL builds
USERNAME = re.compile(r"^[\w.\-]{2,32}$")
USERNAME_RULE = "用户名需 2–32 位，只能包含字母、数字、汉字、下划线、点或减号"
# No list separators or quoting: "a,b@x.com" would reach several mailboxes from one To header.
EMAIL = re.compile(r"^[^@\s,;<>\"()\[\]\\]+@[^@\s,;<>\"()\[\]\\]+\.[^@\s,;<>\"()\[\]\\]+$")
MIN_PASSWORD = 8
NO_PASSWORD = "!"  # sentinel for OAuth-only accounts; never matches check_password
SESSION_TTL = 7 * 86400
INVITE_TTL = 7 * 86400
RESET_TTL = 30 * 60
# 待处理 open → 处理中 fixing → 已修好 resolved; or 不支持 ignored (we won't adapt it), which always carries a
# note telling members what to do instead. Every change is kept in the report's timeline, which members see
# on their「适配进度」page.
ISSUE_REPORT_STATUSES = ("open", "fixing", "resolved", "ignored")
MAX_REPORT_TIMELINE = 30
# Timeline lines only administrators see: a deploy's replay now reads a report's data, and how a 回放 task went.
ADMIN_EVENTS = ("replay_passed", "replay_ok", "replay_failed", "replay_wait")
MAX_MEMBER_NOTE = 120
ISSUE_REPORT_SOURCES = ("auto", "manual")
MAX_REPORT_REPORTERS = 50
MAX_REPORT_ITEMS = 30
# Every finished task on the site is one row of runs, its 时间线 for RUN_DAYS. A run that fed a report also keeps
# its whole log and the questions of the papers that went wrong, for that report's latest MAX_REPORT_RUNS runs.
MAX_REPORT_RUNS = 12
RUN_DAYS = 30
MAX_TIMELINE = 3000
COURSE_REPORT_MIGRATION = "issue_reports_per_course_v1"


class AccountError(Exception):
    pass


def hash_password(password, salt=None, iterations=None):
    salt = salt or secrets.token_bytes(16)
    iterations = iterations or ITERATIONS
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "pbkdf2_sha256$%d$%s$%s" % (iterations, base64.b64encode(salt).decode(), base64.b64encode(digest).decode())


def check_password(password, stored):
    if not stored or stored == NO_PASSWORD:
        return False
    try:
        _, iterations, salt, digest = stored.split("$")
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), base64.b64decode(salt), int(iterations))
        return hmac.compare_digest(actual, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


def _oauth_username(username, external_id, provider="linuxdo"):
    """Turn an external OAuth handle into a valid Studia username."""
    cleaned = re.sub(r"[^\w.\-]", "_", (username or "").strip()).strip("_")
    if len(cleaned) < 2:
        cleaned = "%s_%s" % (provider, re.sub(r"[^\w.\-]", "", str(external_id)))
    if len(cleaned) < 2:
        cleaned = "%s_%s" % (provider, secrets.token_hex(3))
    return cleaned[:32]


# Verifying against a dummy hash keeps unknown usernames as slow as wrong passwords.
_DUMMY = hash_password(secrets.token_urlsafe(16))


def _validate(username, password):
    if not USERNAME.fullmatch(username or ""):
        raise AccountError(USERNAME_RULE)
    if len(password or "") < MIN_PASSWORD:
        raise AccountError("密码至少 %d 位" % MIN_PASSWORD)


class Accounts:
    """Users, invites and sessions in one SQLite file (mode 600) inside the data directory."""

    SCHEMA = """
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, password TEXT NOT NULL,
            role TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0, created REAL, last_login REAL);
        CREATE TABLE IF NOT EXISTS invites (
            code TEXT PRIMARY KEY, created REAL, created_by TEXT, expires REAL, used_by TEXT);
        CREATE TABLE IF NOT EXISTS sessions (
            key TEXT PRIMARY KEY, uid TEXT NOT NULL, csrf TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS resets (key TEXT PRIMARY KEY, uid TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS oauth_accounts (
            provider TEXT NOT NULL, external_id TEXT NOT NULL, uid TEXT NOT NULL,
            username TEXT, name TEXT, trust_level INTEGER, created REAL,
            PRIMARY KEY (provider, external_id), UNIQUE (provider, uid));
        CREATE TABLE IF NOT EXISTS issue_reports (
            id TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL UNIQUE,
            platform TEXT NOT NULL,
            course_id TEXT NOT NULL,
            course_name TEXT NOT NULL,
            course_type TEXT NOT NULL DEFAULT '',
            course_kind TEXT NOT NULL DEFAULT '',
            job_kind TEXT NOT NULL,
            headline TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            source TEXT NOT NULL DEFAULT 'manual',
            report_count INTEGER NOT NULL DEFAULT 1,
            reporters_json TEXT NOT NULL DEFAULT '[]',
            payload_json TEXT NOT NULL,
            created REAL NOT NULL,
            updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL DEFAULT '',
            uid TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL DEFAULT '',
            platform TEXT NOT NULL DEFAULT '',
            course_id TEXT NOT NULL DEFAULT '',
            course_name TEXT NOT NULL DEFAULT '',
            report_id TEXT NOT NULL DEFAULT '',
            problems INTEGER NOT NULL DEFAULT 0,
            at REAL NOT NULL,
            brief_json TEXT NOT NULL,
            story_json TEXT NOT NULL DEFAULT '{}',
            checks_json TEXT NOT NULL DEFAULT 'null',
            trail_json TEXT NOT NULL DEFAULT '[]',
            papers_json TEXT NOT NULL DEFAULT '[]');
        CREATE TABLE IF NOT EXISTS events (
            id TEXT PRIMARY KEY, at REAL NOT NULL, uid TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, platform TEXT NOT NULL DEFAULT '',
            course_id TEXT NOT NULL DEFAULT '', course_name TEXT NOT NULL DEFAULT '',
            job_id TEXT NOT NULL DEFAULT '', data_json TEXT NOT NULL DEFAULT '{}');
        CREATE INDEX IF NOT EXISTS events_at ON events (at);
        CREATE INDEX IF NOT EXISTS runs_at ON runs (at);
        CREATE INDEX IF NOT EXISTS runs_report ON runs (report_id, at);
    """

    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.directory / "studia.db"
        # Create the file 600 first: SQLite gives its journal the same mode as the database.
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        # ponytail: one connection behind one lock; fine for a handful of users, use a pool if it ever isn't.
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.db.executescript(self.SCHEMA)
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(users)")}
            if "max_jobs" not in columns:
                # A per-user override of the site's parallel-job limit; NULL means the default.
                self.db.execute("ALTER TABLE users ADD COLUMN max_jobs INTEGER")
            if "email" not in columns:
                # Verified by a mailed code; needed to change a password and to reset a forgotten one.
                self.db.execute("ALTER TABLE users ADD COLUMN email TEXT")
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users (email COLLATE NOCASE)")
            report_cols = {row[1] for row in self.db.execute("PRAGMA table_info(issue_reports)")}
            if "source" not in report_cols:
                self.db.execute("ALTER TABLE issue_reports ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
            if "timeline_json" not in report_cols:
                self.db.execute("ALTER TABLE issue_reports ADD COLUMN timeline_json TEXT NOT NULL DEFAULT '[]'")
            try:
                self._migrate_issue_report_courses()
            except Exception:
                # It runs at start-up: a bad legacy row must not keep the site down. Rolled back, retried next start.
                logging.getLogger(__name__).exception("适配上报按课程合并失败，已回滚，下次启动重试")
        self._import_json()

    def _import_json(self):
        """One-time move from the accounts.json used before the database."""
        legacy = self.directory / "accounts.json"
        if not legacy.exists():
            return
        data = json.loads(legacy.read_text(encoding="utf-8"))
        with self.transaction():
            for uid, u in (data.get("users") or {}).items():
                self.db.execute("INSERT OR IGNORE INTO users (id, username, password, role, disabled, created, last_login) "
                                "VALUES (?,?,?,?,?,?,?)",
                                (uid, u["username"], u["password"], u["role"], int(bool(u.get("disabled"))),
                                 u.get("created"), u.get("last_login")))
            for code, i in (data.get("invites") or {}).items():
                self.db.execute("INSERT OR IGNORE INTO invites VALUES (?,?,?,?,?)",
                                (code, i.get("created"), i.get("created_by"), i.get("expires"), i.get("used_by")))
        legacy.replace(legacy.with_name("accounts.json.migrated"))

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def _one(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchone()

    @staticmethod
    def _oauth_public(row):
        if row is None:
            return None
        return {"id": row["external_id"], "username": row["username"] or "", "name": row["name"] or "",
                "trust_level": row["trust_level"]}

    @staticmethod
    def public(row, oauth=None):
        return {"id": row["id"], "username": row["username"], "role": row["role"], "disabled": bool(row["disabled"]),
                "created": row["created"], "last_login": row["last_login"], "max_jobs": row["max_jobs"],
                "email": row["email"], "has_password": bool(row["password"] and row["password"] != NO_PASSWORD),
                "linuxdo": oauth}

    # ------------------------------------------------------------ site settings and limits

    def setting(self, key, default=None):
        row = self._one("SELECT value FROM settings WHERE key = ?", key)
        return json.loads(row["value"]) if row else default

    def set_setting(self, key, value):
        with self.transaction():
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))

    def set_job_limit(self, uid, limit):
        """A user's own parallel-job limit; None returns them to the site default."""
        with self.transaction():
            if self.db.execute("UPDATE users SET max_jobs = ? WHERE id = ?", (limit, uid)).rowcount == 0:
                raise AccountError("用户不存在")

    # ------------------------------------------------------------ users

    def create_user(self, username, password, role="user"):
        _validate(username, password)
        uid = secrets.token_hex(8)
        try:
            with self.transaction():
                self.db.execute("INSERT INTO users (id, username, password, role, created) VALUES (?,?,?,?,?)",
                                (uid, username, hash_password(password), role, time.time()))
        except sqlite3.IntegrityError:
            raise AccountError("用户名已被使用")
        return uid

    def setup_admin(self, username, password):
        """Create the first administrator; refused once any administrator exists."""
        _validate(username, password)
        uid = secrets.token_hex(8)
        with self.transaction():
            if self.db.execute("SELECT 1 FROM users WHERE role = 'admin'").fetchone():
                raise AccountError("管理员已经设置过了，请直接登录")
            self.db.execute("INSERT INTO users (id, username, password, role, created) VALUES (?,?,?,'admin',?)",
                            (uid, username, hash_password(password), time.time()))
        return uid

    def user(self, uid):
        with self.lock:
            row = self.db.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if row is None:
                return None
            oauth = self.db.execute("SELECT * FROM oauth_accounts WHERE uid = ? AND provider = 'linuxdo'", (uid,)).fetchone()
        return self.public(row, self._oauth_public(oauth))

    def users(self):
        with self.lock:
            rows = self.db.execute("SELECT * FROM users ORDER BY created").fetchall()
            links = {r["uid"]: self._oauth_public(r)
                     for r in self.db.execute("SELECT * FROM oauth_accounts WHERE provider = 'linuxdo'").fetchall()}
        return [self.public(row, links.get(row["id"])) for row in rows]

    def find(self, login):
        """A user by username or bound email (登录 and 忘记密码 take either)."""
        if not login:
            return None
        with self.lock:
            row = self.db.execute("SELECT * FROM users WHERE username = ? OR email = ? COLLATE NOCASE", (login, login)).fetchone()
            if row is None:
                return None
            oauth = self.db.execute("SELECT * FROM oauth_accounts WHERE uid = ? AND provider = 'linuxdo'", (row["id"],)).fetchone()
        return self.public(row, self._oauth_public(oauth))

    def has_admin(self):
        return self._one("SELECT 1 FROM users WHERE role = 'admin'") is not None

    def authenticate(self, login, password):
        row = self._one("SELECT * FROM users WHERE username = ? OR email = ? COLLATE NOCASE", login, login) if login else None
        stored = row["password"] if (row is not None and row["password"] != NO_PASSWORD) else _DUMMY
        if not check_password(password or "", stored) or row is None or row["password"] == NO_PASSWORD:
            return None
        if row["disabled"]:
            raise AccountError("这个账号已被停用，请联系管理员")
        with self.transaction():
            self.db.execute("UPDATE users SET last_login = ? WHERE id = ?", (time.time(), row["id"]))
        return self.user(row["id"])

    def password_ok(self, uid, password):
        row = self._one("SELECT password FROM users WHERE id = ?", uid)
        stored = row["password"] if (row is not None and row["password"] != NO_PASSWORD) else _DUMMY
        return check_password(password or "", stored) and row is not None and row["password"] != NO_PASSWORD

    def touch(self, uid, every=60):
        """Record activity: last_login is shown as "last seen", so a 7-day cookie or a fresh
        registration counts too, not only typing the password. Written at most once a minute."""
        now = time.time()
        with self.transaction():
            self.db.execute("UPDATE users SET last_login = ? WHERE id = ? AND (last_login IS NULL OR last_login < ?)",
                            (now, uid, now - every))

    def set_password(self, uid, password):
        if len(password or "") < MIN_PASSWORD:
            raise AccountError("密码至少 %d 位" % MIN_PASSWORD)
        hashed = hash_password(password)
        with self.transaction():
            if self.db.execute("UPDATE users SET password = ? WHERE id = ?", (hashed, uid)).rowcount == 0:
                raise AccountError("用户不存在")
            self.db.execute("DELETE FROM resets WHERE uid = ?", (uid,))  # a link mailed earlier must not undo this

    def set_initial_password(self, uid, password):
        """Set the first local password for an OAuth-only account; refused once a password exists."""
        if len(password or "") < MIN_PASSWORD:
            raise AccountError("密码至少 %d 位" % MIN_PASSWORD)
        hashed = hash_password(password)
        with self.transaction():
            row = self.db.execute("SELECT password FROM users WHERE id = ?", (uid,)).fetchone()
            if row is None:
                raise AccountError("用户不存在")
            if row["password"] and row["password"] != NO_PASSWORD:
                raise AccountError("当前账号已设置密码，请通过邮箱修改密码")
            self.db.execute("UPDATE users SET password = ? WHERE id = ?", (hashed, uid))
            self.db.execute("DELETE FROM resets WHERE uid = ?", (uid,))

    def set_username(self, uid, username):
        if not USERNAME.fullmatch(username or ""):
            raise AccountError(USERNAME_RULE)
        try:
            with self.transaction():
                if self.db.execute("UPDATE users SET username = ? WHERE id = ?", (username, uid)).rowcount == 0:
                    raise AccountError("用户不存在")
        except sqlite3.IntegrityError:
            raise AccountError("用户名已被使用") from None

    def email_taken(self, email, uid):
        return self._one("SELECT 1 FROM users WHERE email = ? COLLATE NOCASE AND id != ?", email, uid) is not None

    def set_email(self, uid, email):
        try:
            with self.transaction():
                self.db.execute("UPDATE users SET email = ? WHERE id = ?", (email, uid))
        except sqlite3.IntegrityError:
            raise AccountError("这个邮箱已经绑定了其他账号") from None

    def create_reset(self, uid, ttl=RESET_TTL):
        """Token for a mailed password link. Single use, kept hashed like sessions (so links outlive a restart);
        only the newest link of a user works."""
        token = secrets.token_urlsafe(32)
        with self.transaction():
            self.db.execute("DELETE FROM resets WHERE uid = ? OR expires < ?", (uid, time.time()))
            self.db.execute("INSERT INTO resets VALUES (?,?,?)", (Sessions._key(token), uid, time.time() + ttl))
        return token

    def reset_password(self, token, password):
        """Set the password a mailed link was sent for; returns that user's id."""
        if len(password or "") < MIN_PASSWORD:
            raise AccountError("密码至少 %d 位" % MIN_PASSWORD)
        hashed = hash_password(password)  # slow on purpose: outside the lock
        with self.transaction():
            row = self.db.execute("SELECT uid FROM resets WHERE key = ? AND expires >= ?",
                                  (Sessions._key(token or ""), time.time())).fetchone()
            if row is None:
                raise AccountError("链接无效或已过期，请重新发送")
            self.db.execute("DELETE FROM resets WHERE uid = ?", (row["uid"],))
            self.db.execute("UPDATE users SET password = ? WHERE id = ?", (hashed, row["uid"]))
        return row["uid"]

    def set_disabled(self, uid, disabled):
        with self.transaction():
            row = self.db.execute("SELECT role FROM users WHERE id = ?", (uid,)).fetchone()
            if row is None:
                raise AccountError("用户不存在")
            admins = self.db.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND disabled = 0").fetchone()[0]
            if disabled and row["role"] == "admin" and admins <= 1:
                raise AccountError("不能停用最后一个管理员")
            self.db.execute("UPDATE users SET disabled = ? WHERE id = ?", (int(bool(disabled)), uid))

    # ------------------------------------------------------------ invites

    def create_invite(self, created_by, ttl=INVITE_TTL):
        code = "-".join(secrets.token_hex(2).upper() for _ in range(3))
        with self.transaction():
            self.db.execute("INSERT INTO invites VALUES (?,?,?,?,NULL)", (code, time.time(), created_by, time.time() + ttl))
        return code

    def invites(self):
        now = time.time()
        with self.lock:
            rows = self.db.execute("SELECT * FROM invites ORDER BY created DESC").fetchall()
        return [{"code": r["code"], "created": r["created"], "expires": r["expires"], "used_by": r["used_by"],
                 "state": "used" if r["used_by"] else "expired" if r["expires"] < now else "open"} for r in rows]

    def revoke_invite(self, code):
        with self.transaction():
            if self.db.execute("DELETE FROM invites WHERE code = ?", (code,)).rowcount == 0:
                raise AccountError("邀请码不存在")

    def register(self, code, username, password, *, invite=True, email=None):
        """A new account. invite: the site wants an unused invite code, which this uses up. email: one already
        proven by a mailed code, bound from the start."""
        _validate(username, password)
        code = (code or "").strip().upper()
        uid = secrets.token_hex(8)
        hashed = hash_password(password)  # slow on purpose: not while holding the database lock
        with self.transaction():
            if invite:
                row = self.db.execute("SELECT * FROM invites WHERE code = ?", (code,)).fetchone()
                if row is None or row["used_by"] or row["expires"] < time.time():
                    raise AccountError("邀请码无效或已过期")
            try:
                self.db.execute("INSERT INTO users (id, username, password, role, created, email) VALUES (?,?,?,'user',?,?)",
                                (uid, username, hashed, time.time(), email))
            except sqlite3.IntegrityError as exc:
                raise AccountError("这个邮箱已经注册过了" if "email" in str(exc) else "用户名已被使用") from None
            if invite:
                self.db.execute("UPDATE invites SET used_by = ? WHERE code = ?", (uid, code))
        return uid

    # ------------------------------------------------------------ OAuth accounts

    def login_oauth(self, provider, external_id, *, username="", name="", trust_level=None):
        """Sign in via an OAuth identity, creating a passwordless user on first visit. Returns (uid, created)."""
        external_id = str(external_id or "").strip()
        if not external_id:
            raise AccountError("第三方账号标识无效")
        level = trust_level if isinstance(trust_level, int) and not isinstance(trust_level, bool) else None
        uname, display = str(username or "").strip()[:64], str(name or "").strip()[:64]
        now = time.time()
        with self.transaction():
            link = self.db.execute("SELECT uid FROM oauth_accounts WHERE provider = ? AND external_id = ?",
                                   (provider, external_id)).fetchone()
            if link is not None:
                row = self.db.execute("SELECT id, disabled FROM users WHERE id = ?", (link["uid"],)).fetchone()
                if row is not None:
                    if row["disabled"]:
                        raise AccountError("这个账号已被停用，请联系管理员")
                    self.db.execute("UPDATE oauth_accounts SET username = ?, name = ?, trust_level = ? "
                                    "WHERE provider = ? AND external_id = ?",
                                    (uname, display, level, provider, external_id))
                    self.db.execute("UPDATE users SET last_login = ? WHERE id = ?", (now, row["id"]))
                    return row["id"], False
                self.db.execute("DELETE FROM oauth_accounts WHERE provider = ? AND external_id = ?",
                                (provider, external_id))
            base = _oauth_username(uname, external_id, provider)
            uid = secrets.token_hex(8)
            candidates = [base] + ["%s_%d" % (base[:27], n) for n in range(2, 20)] + [
                "%s_%s" % (base[:25], secrets.token_hex(3)) for _ in range(10)
            ]
            inserted = False
            for candidate in candidates:
                try:
                    self.db.execute(
                        "INSERT INTO users (id, username, password, role, created, last_login) VALUES (?,?,?,'user',?,?)",
                        (uid, candidate, NO_PASSWORD, now, now),
                    )
                    inserted = True
                    break
                except sqlite3.IntegrityError:
                    continue
            if not inserted:
                raise AccountError("无法分配用户名，请稍后重试")
            self.db.execute(
                "INSERT INTO oauth_accounts (provider, external_id, uid, username, name, trust_level, created) "
                "VALUES (?,?,?,?,?,?,?)",
                (provider, external_id, uid, uname, display, level, now),
            )
            return uid, True

    def bind_oauth(self, uid, provider, external_id, *, username="", name="", trust_level=None):
        """Link an external OAuth identity to an existing Studia account."""
        external_id = str(external_id or "").strip()
        if not external_id:
            raise AccountError("第三方账号标识无效")
        level = trust_level if isinstance(trust_level, int) and not isinstance(trust_level, bool) else None
        uname, display = str(username or "").strip()[:64], str(name or "").strip()[:64]
        with self.transaction():
            if self.db.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone() is None:
                raise AccountError("用户不存在")
            existing = self.db.execute("SELECT uid FROM oauth_accounts WHERE provider = ? AND external_id = ?",
                                       (provider, external_id)).fetchone()
            if existing is not None:
                if existing["uid"] != uid:
                    raise AccountError("这个 Linux DO 账号已经绑定了其他 Studia 账号")
                self.db.execute("UPDATE oauth_accounts SET username = ?, name = ?, trust_level = ? "
                                "WHERE provider = ? AND external_id = ?",
                                (uname, display, level, provider, external_id))
                return
            if self.db.execute("SELECT 1 FROM oauth_accounts WHERE provider = ? AND uid = ?", (provider, uid)).fetchone():
                raise AccountError("当前账号已经绑定了其他 Linux DO 账号，请先解绑")
            self.db.execute(
                "INSERT INTO oauth_accounts (provider, external_id, uid, username, name, trust_level, created) "
                "VALUES (?,?,?,?,?,?,?)",
                (provider, external_id, uid, uname, display, level, time.time()),
            )

    def unbind_oauth(self, uid, provider):
        """Remove an OAuth link; refused when the account has no password to fall back on."""
        with self.transaction():
            row = self.db.execute("SELECT password FROM users WHERE id = ?", (uid,)).fetchone()
            if row is None:
                raise AccountError("用户不存在")
            if not row["password"] or row["password"] == NO_PASSWORD:
                raise AccountError("当前账号没有设置密码，不能解绑 Linux DO")
            if self.db.execute("DELETE FROM oauth_accounts WHERE provider = ? AND uid = ?", (provider, uid)).rowcount == 0:
                raise AccountError("当前账号尚未绑定 Linux DO")

    # ------------------------------------------------------------ course adaptation reports

    @staticmethod
    def _clean_note(note):
        if not isinstance(note, str):
            return ""
        text = " ".join(note.split()).strip()
        return redact(text)[:500]

    @staticmethod
    def _parse_json(raw, default):
        try:
            value = json.loads(raw) if raw else default
            return value if isinstance(value, type(default)) else default
        except (ValueError, TypeError):
            return default

    @classmethod
    def _timeline(cls, row):
        """Status changes after the report was found: [{"status", "at"[, "event"]}], oldest first."""
        raw = cls._parse_json(row["timeline_json"] if "timeline_json" in row.keys() else "[]", [])
        return [entry for entry in raw if isinstance(entry, dict) and entry.get("event") != "note"
                and entry.get("status") in ISSUE_REPORT_STATUSES
                and isinstance(entry.get("at"), (int, float))][-MAX_REPORT_TIMELINE:]

    @classmethod
    def _public_timeline(cls, row, *, member=False):
        """found, then each change. A member sees only where the report stands: not who moved it, nor the
        admin-side lines (replay_passed, and how an administrator's 回放 went)."""
        found = {"status": "open", "at": row["created"], "event": "found"}
        keys = ("status", "at", "event", "note") if member else ("status", "at", "event", "note", "by", "job_id")
        return [found] + [{key: entry[key] for key in keys if key in entry} for entry in cls._timeline(row)
                          if not (member and entry.get("event") in ADMIN_EVENTS)]

    @classmethod
    def _timeline_with(cls, row, status, at, event=None, note="", by="", job_id=""):
        entry = {"status": status, "at": at}
        if event:
            entry["event"] = event
        if note:
            entry["note"] = note
        if by:
            entry["by"] = str(by)[:64]
        if job_id and event in ("replay_ok", "replay_failed", "replay_wait"):
            entry["job_id"] = str(job_id)[:32]
        return json.dumps((cls._timeline(row) + [entry])[-MAX_REPORT_TIMELINE:], ensure_ascii=False)

    @classmethod
    def _member_note(cls, row):
        """The explanation members see for a 不支持 report: the latest one given with that status."""
        if row["status"] != "ignored":
            return ""
        return next((str(entry.get("note") or "") for entry in reversed(cls._timeline(row))
                     if entry.get("status") == "ignored"), "")

    @staticmethod
    def _reporter_key(entry):
        return str(entry.get("uid") or entry.get("username") or "")

    @staticmethod
    def _reporter_count(entry):
        try:
            return max(1, int(entry.get("count") or 1))
        except (TypeError, ValueError):
            return 1

    @staticmethod
    def _reporter_job_ids(entry):
        raw = entry.get("job_ids")
        ids = [str(x) for x in raw if x] if isinstance(raw, list) else []
        jid = str(entry.get("job_id") or "")
        if jid and jid not in ids:
            ids.append(jid)
        return ids[-20:]

    @classmethod
    def _merge_reporters(cls, reporters):
        """Keep at most one row per member: sticky manual flag, latest timestamp, summed hit count."""
        merged = []
        by_key = {}
        for raw in reporters or ():
            if not isinstance(raw, dict):
                continue
            key = cls._reporter_key(raw)
            if not key:
                continue
            count = cls._reporter_count(raw)
            source = str(raw.get("source") or "manual")
            if source not in ISSUE_REPORT_SOURCES:
                source = "manual"
            at = raw.get("at")
            note = str(raw.get("note") or "")
            job_ids = cls._reporter_job_ids(raw)
            existing = by_key.get(key)
            if existing is None:
                item = {
                    "uid": str(raw.get("uid") or ""),
                    "username": str(raw.get("username") or "成员")[:64],
                    "job_id": str(raw.get("job_id") or (job_ids[-1] if job_ids else "")),
                    "job_ids": job_ids,
                    "count": count,
                    "at": at,
                    "note": note,
                    "source": source,
                }
                by_key[key] = item
                merged.append(item)
            else:
                existing["count"] += count
                if source == "manual":
                    existing["source"] = "manual"
                if at is not None and (existing["at"] is None or float(at) > float(existing["at"])):
                    existing["at"] = at
                    if raw.get("job_id"):
                        existing["job_id"] = str(raw["job_id"])
                    if note:
                        existing["note"] = note
                elif not existing["note"] and note:
                    existing["note"] = note
                for jid in job_ids:
                    if jid not in existing["job_ids"]:
                        existing["job_ids"].append(jid)
                existing["job_ids"] = existing["job_ids"][-20:]
        return merged

    @classmethod
    def _report_public(cls, row):
        reporters = cls._merge_reporters(cls._parse_json(row["reporters_json"], []))
        payload = cls._parse_json(row["payload_json"], {})
        manual_uids = {
            cls._reporter_key(entry)
            for entry in reporters
            if (entry.get("source") or "manual") == "manual"
        }
        public_reporters = [
            {
                "username": str(entry.get("username") or "成员"),
                "at": entry.get("at"),
                "note": str(entry.get("note") or ""),
                "source": str(entry.get("source") or "manual"),
                "count": cls._reporter_count(entry),
            }
            for entry in reporters
        ]
        raw_source = row["source"] if "source" in row.keys() else None
        source = raw_source if raw_source in ISSUE_REPORT_SOURCES else ("manual" if manual_uids else "auto")
        return {
            "id": row["id"],
            "fingerprint": row["fingerprint"],
            "platform": row["platform"],
            "course_id": row["course_id"],
            "course_name": row["course_name"],
            "course_type": row["course_type"],
            "course_kind": row["course_kind"],
            "job_kind": row["job_kind"],
            "headline": row["headline"],
            "status": row["status"],
            "source": source,
            "manual_count": len(manual_uids),
            "report_count": int(row["report_count"] or 1),
            "reporter_count": max(1, len(reporters)),
            "reporters": public_reporters,
            "payload": payload,
            "timeline": cls._public_timeline(row),
            "created": row["created"],
            "updated": row["updated"],
        }

    @staticmethod
    def _course_key(platform, course_id):
        return str(platform or "")[:32], str(course_id or "")[:128]

    @classmethod
    def _course_fingerprint(cls, platform, course_id, fallback):
        """One archive row per course; checks without a course id retain their own grouping."""
        platform, course_id = cls._course_key(platform, course_id)
        if not course_id:
            return str(fallback or "")[:64]
        return hashlib.sha256(("course|%s|%s" % (platform, course_id)).encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _item_key(item):
        return tuple(str(item.get(key) or "") for key in ("code", "kind", "reason_key", "name"))

    @classmethod
    def _merged_items(cls, newer, older):
        """Newer evidence wins and moves first, while preserving older distinct problems."""
        merged, seen = [], set()
        for item in list(newer or ()) + list(older or ()):
            if not isinstance(item, dict):
                continue
            key = cls._item_key(item)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
            if len(merged) >= MAX_REPORT_ITEMS:
                break
        return merged

    @classmethod
    def _merged_payload(cls, newer, older, mixed_jobs=False, job_kind=""):
        payload = dict(newer) if isinstance(newer, dict) else {}
        old_payload = older if isinstance(older, dict) else {}
        items = cls._merged_items(payload.get("items"), old_payload.get("items"))
        payload["items"] = items
        counts = {"failed": 0, "skipped": 0, "unverified": 0, "unknown": 0, "total": len(items)}
        for item in items:
            bucket = item.get("bucket")
            if bucket in counts:
                counts[bucket] += 1
        payload["counts"] = counts
        if mixed_jobs:
            payload["headline"] = "有 %d 项未能自动完成的课程内容" % len(items)
        else:
            payload["headline"] = _headline(job_kind, counts, items)
        return payload

    def _migrate_issue_report_courses(self):
        """Collapse legacy per-finding rows into per-course rows, exactly once."""
        if self.setting(COURSE_REPORT_MIGRATION, False):
            return
        with self.transaction():
            rows = self.db.execute("SELECT * FROM issue_reports WHERE course_id != ''").fetchall()
            groups = {}
            for row in rows:
                groups.setdefault((row["platform"], row["course_id"]), []).append(row)
            for group in groups.values():
                group.sort(key=lambda row: (float(row["updated"] or 0), row["id"]), reverse=True)
                keeper = group[0]
                payloads = [self._parse_json(row["payload_json"], {}) for row in group]
                mixed_jobs = len({row["job_kind"] for row in group}) > 1 or any(
                    "未能自动完成的课程内容" in str(row["headline"] or "") for row in group
                )
                payload = payloads[0]
                for older in payloads[1:]:
                    payload = self._merged_payload(payload, older, mixed_jobs, keeper["job_kind"])
                if len(group) == 1:
                    payload = self._merged_payload(payload, {}, mixed_jobs, keeper["job_kind"])
                reporters = self._merge_reporters([
                    entry for row in group for entry in self._parse_json(row["reporters_json"], [])
                ])
                timeline = sorted(
                    [entry for row in group for entry in self._timeline(row)],
                    key=lambda entry: float(entry["at"]),
                )
                ignored_notes = [entry for entry in timeline
                                 if entry.get("status") == "ignored" and entry.get("note")]
                timeline = timeline[-MAX_REPORT_TIMELINE:]
                if ignored_notes and ignored_notes[-1] not in timeline:
                    timeline = sorted(
                        [ignored_notes[-1]] + [entry for entry in timeline if entry is not ignored_notes[-1]][1 - MAX_REPORT_TIMELINE:],
                        key=lambda entry: float(entry["at"]),
                    )
                statuses = {row["status"] for row in group}
                status = "open" if "open" in statuses else "fixing" if "fixing" in statuses else (
                    keeper["status"] if keeper["status"] in ISSUE_REPORT_STATUSES else "open"
                )
                fingerprint = self._course_fingerprint(keeper["platform"], keeper["course_id"], keeper["fingerprint"])
                for old in group[1:]:
                    self.db.execute("DELETE FROM issue_reports WHERE id = ?", (old["id"],))
                self.db.execute(
                    "UPDATE issue_reports SET fingerprint = ?, job_kind = ?, headline = ?, status = ?, source = 'auto', "
                    "reporters_json = ?, payload_json = ?, timeline_json = ?, report_count = ?, created = ?, "
                    "updated = ? WHERE id = ?",
                    (
                        fingerprint, keeper["job_kind"], payload.get("headline") or keeper["headline"], status,
                        json.dumps(reporters, ensure_ascii=False), json.dumps(payload, ensure_ascii=False),
                        json.dumps(timeline, ensure_ascii=False),
                        sum(int(row["report_count"] or 1) for row in group),
                        min(float(row["created"] or 0) for row in group),
                        max(float(row["updated"] or 0) for row in group), keeper["id"],
                    ),
                )
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)",
                            (COURSE_REPORT_MIGRATION, json.dumps(True)))

    def submit_issue_report(self, check, *, uid, username, note="", source="manual"):
        """Archive one task's findings in its course row; each job contributes one hit."""
        if not isinstance(check, dict) or not check.get("fingerprint"):
            raise AccountError("上报内容无效")
        source = source if source in ISSUE_REPORT_SOURCES else "manual"
        platform, course_id = self._course_key(check.get("platform"), check.get("course_id"))
        fingerprint = self._course_fingerprint(platform, course_id, check["fingerprint"])
        course_name = str(check.get("course_name") or "未知课程")[:160]
        course_type = str(check.get("course_type") or "")[:80]
        course_kind = str(check.get("course_kind") or "")[:40]
        job_kind = str(check.get("job_kind") or "")[:32]
        job_id = str(check.get("job_id") or "")[:32]
        clean_note = self._clean_note(note) if source == "manual" else ""
        now = time.time()
        entry = {
            "uid": str(uid or ""), "username": str(username or "成员")[:64],
            "job_id": job_id, "job_ids": [job_id] if job_id else [], "count": 1,
            "at": now, "note": clean_note, "source": source,
        }
        with self.transaction():
            existing = self.db.execute("SELECT * FROM issue_reports WHERE fingerprint = ?", (fingerprint,)).fetchone()
            if existing is None:
                report_id = secrets.token_hex(8)
                payload_json = json.dumps(check, ensure_ascii=False)
                self.db.execute(
                    "INSERT INTO issue_reports (id, fingerprint, platform, course_id, course_name, "
                    "course_type, course_kind, job_kind, headline, status, source, report_count, "
                    "reporters_json, payload_json, created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        report_id, fingerprint, platform, course_id, course_name, course_type, course_kind,
                        job_kind, str(check.get("headline") or "检测到未完成或跳过的课程内容")[:200],
                        "open", "auto", 1, json.dumps([entry], ensure_ascii=False), payload_json, now, now,
                    ),
                )
                return {"id": report_id, "fingerprint": fingerprint, "already_reported": False,
                        "report_count": 1, "reporter_count": 1, "status": "open", "source": "auto"}

            reporters = self._merge_reporters(self._parse_json(existing["reporters_json"], []))
            same_user = next((r for r in reporters if self._reporter_key(r) == self._reporter_key(entry)), None)
            known_job = job_id and any(job_id in reporter.get("job_ids", []) for reporter in reporters)
            same_job = bool(known_job) or (
                not job_id and same_user is not None and now - float(same_user.get("at") or 0) < 60
            )
            old_payload = self._parse_json(existing["payload_json"], {})
            old_items = old_payload.get("items") if isinstance(old_payload.get("items"), list) else []
            new_items = check.get("items") if isinstance(check.get("items"), list) else []
            old_keys = {self._item_key(item) for item in old_items if isinstance(item, dict)}
            has_new_problem = any(isinstance(item, dict) and self._item_key(item) not in old_keys for item in new_items)
            mixed_jobs = (
                "未能自动完成的课程内容" in str(existing["headline"] or "")
                or bool(job_kind and existing["job_kind"] and job_kind != existing["job_kind"])
            )
            payload = self._merged_payload(check, old_payload, mixed_jobs, job_kind or existing["job_kind"])
            headline = str(payload.get("headline") or check.get("headline") or existing["headline"])[:200]
            status = existing["status"]
            if not same_job and (status == "resolved" or status == "ignored" and has_new_problem):
                status = "open"
            report_count = int(existing["report_count"] or 1) + (0 if same_job else 1)
            if same_user is None:
                reporters.insert(0, entry)
                del reporters[MAX_REPORT_REPORTERS:]
            else:
                if not same_job:
                    same_user["count"] = self._reporter_count(same_user) + 1
                if job_id and job_id not in same_user["job_ids"]:
                    same_user["job_ids"] = (same_user["job_ids"] + [job_id])[-20:]
                    same_user["job_id"] = job_id
                same_user["at"] = now
                if clean_note:
                    same_user["note"] = clean_note
                if source == "manual":
                    same_user["source"] = "manual"
                reporters.remove(same_user)
                reporters.insert(0, same_user)
            timeline_json = (self._timeline_with(existing, status, now, "regressed")
                             if status != existing["status"] else json.dumps(self._timeline(existing), ensure_ascii=False))
            self.db.execute(
                "UPDATE issue_reports SET course_name = ?, course_type = ?, course_kind = ?, job_kind = ?, "
                "headline = ?, status = ?, source = 'auto', report_count = ?, reporters_json = ?, payload_json = ?, "
                "timeline_json = ?, updated = ? WHERE id = ?",
                (
                    course_name, course_type, course_kind, job_kind or existing["job_kind"], headline, status,
                    report_count, json.dumps(reporters, ensure_ascii=False), json.dumps(payload, ensure_ascii=False),
                    timeline_json, now, existing["id"],
                ),
            )
            return {"id": existing["id"], "fingerprint": fingerprint, "already_reported": same_job,
                    "report_count": report_count, "reporter_count": max(1, len(reporters)),
                    "status": status, "source": "auto"}

    # ------------------------------------------------------------ actions (the site's 时间线)

    def add_event(self, uid, event, *, username="", at=None):
        """One member, administrator, timer or system action; failures never reach the caller's task."""
        if not isinstance(event, dict) or not event.get("kind"):
            return None
        at = time.time() if at is None else at
        event_id = secrets.token_hex(8)
        data = {key: str(event.get(key) or "") for key in ("by", "job_kind", "job_title", "note")}
        with self.transaction():
            self.db.execute(
                "INSERT INTO events (id, at, uid, username, kind, platform, course_id, course_name, job_id, data_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (event_id, at, str(uid or ""), str(username or "成员")[:64], str(event["kind"])[:32],
                 str(event.get("platform") or "")[:32], str(event.get("course_id") or "")[:128],
                 str(event.get("course_name") or "")[:160], str(event.get("job_id") or "")[:32],
                 json.dumps(data, ensure_ascii=False)),
            )
            self.db.execute("DELETE FROM events WHERE at < ?", (at - RUN_DAYS * 86400,))
        return event_id

    def timeline_events(self, since, limit=MAX_TIMELINE):
        """Actions since a time, newest first, in the administrator timeline's field names."""
        with self.lock:
            rows = self.db.execute("SELECT * FROM events WHERE at >= ? ORDER BY at DESC, rowid DESC LIMIT ?",
                                   (since, limit)).fetchall()
        events = []
        for row in rows:
            data = self._parse_json(row["data_json"], {})
            events.append({"id": row["id"], "at": row["at"], "username": row["username"] or "成员",
                           "kind": row["kind"], "platform": row["platform"], "course_id": row["course_id"],
                           "course_name": row["course_name"], "job_id": row["job_id"],
                           **{key: str(data.get(key) or "") for key in ("by", "job_kind", "job_title", "note")}})
        return events

    # ------------------------------------------------------------ runs (the site's 时间线)

    def add_run(self, run, *, uid, username, report_id="", problems=0, checks=None, at=None):
        """One finished task (core/observability/runs.build_run), once per job. A run that fed a report also keeps
        its log and papers; older runs lose them beyond the report's latest MAX_REPORT_RUNS and go after RUN_DAYS."""
        if not isinstance(run, dict):
            return None
        at = time.time() if at is None else at
        job_id = str(run.get("job_id") or "")[:32]
        report_id = str(report_id or "")
        number = lambda value: value if isinstance(value, (int, float)) and not isinstance(value, bool) else None
        cut = run.get("cut")
        trail = normalize_trail(run.get("trail")) if report_id else []
        papers = normalize_papers(run.get("papers")) if report_id else []
        brief = {
            "job_kind": str(run.get("job_kind") or "")[:32],
            "job_title": str(run.get("job_title") or "")[:40],
            "state": str(run.get("state") or "")[:24],
            "summary": str(run.get("summary") or "")[:180],
            "started": number(run.get("started")),
            "ended": number(run.get("ended")),
            "lines": len(trail),
            "cut": cut if trail and isinstance(cut, int) and not isinstance(cut, bool) and cut > 0 else 0,
            "cut_at": TRAIL_HEAD,
            "papers": [{key: paper[key] for key in ("name", "kind", "status", "parser", "failed_then") if key in paper}
                       | {"total": len(paper["questions"])} for paper in papers],
        }
        story = run.get("story") if isinstance(run.get("story"), dict) else {}
        run_id = secrets.token_hex(8)
        with self.transaction():
            if job_id:
                known = self.db.execute("SELECT id FROM runs WHERE job_id = ?", (job_id,)).fetchone()
                if known is not None:
                    return known["id"]
            self.db.execute(
                "INSERT INTO runs (id, job_id, uid, username, platform, course_id, course_name, report_id, problems, at, "
                "brief_json, story_json, checks_json, trail_json, papers_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, job_id, str(uid or ""), str(username or "成员")[:64], str(run.get("platform") or "")[:32],
                 str(run.get("course_id") or "")[:128], str(run.get("course_name") or "")[:160], report_id,
                 max(0, int(problems or 0)), at, json.dumps(brief, ensure_ascii=False), json.dumps(story, ensure_ascii=False),
                 json.dumps(checks, ensure_ascii=False), json.dumps(trail, ensure_ascii=False),
                 json.dumps(papers, ensure_ascii=False)),
            )
            if report_id:
                stale = self.db.execute(
                    "SELECT id, brief_json FROM runs WHERE report_id = ? AND (trail_json != '[]' OR papers_json != '[]') "
                    "AND id NOT IN (SELECT id FROM runs WHERE report_id = ? ORDER BY at DESC, rowid DESC LIMIT ?)",
                    (report_id, report_id, MAX_REPORT_RUNS)).fetchall()
                for old in stale:
                    lean = dict(self._parse_json(old["brief_json"], {}), lines=0, cut=0, papers=[])
                    self.db.execute("UPDATE runs SET trail_json = '[]', papers_json = '[]', brief_json = ? WHERE id = ?",
                                    (json.dumps(lean, ensure_ascii=False), old["id"]))
            # Out of the 时间线 after RUN_DAYS, except what a report still replays and copies.
            self.db.execute(
                "DELETE FROM runs WHERE at < ? AND (report_id = '' OR id NOT IN (SELECT r.id FROM runs AS r "
                "WHERE r.report_id = runs.report_id ORDER BY r.at DESC, r.rowid DESC LIMIT ?))",
                (at - RUN_DAYS * 86400, MAX_REPORT_RUNS),
            )
        return run_id

    @classmethod
    def _run_brief(cls, row):
        brief = cls._parse_json(row["brief_json"], {})
        return dict(brief, id=row["id"], at=row["at"], username=row["username"] or "成员")

    def issue_run_briefs(self):
        """{report id: [run brief, newest first]}: the runs that fed each report, without their logs."""
        with self.lock:
            rows = self.db.execute("SELECT id, report_id, username, at, brief_json FROM runs WHERE report_id != '' "
                                   "ORDER BY at DESC, rowid DESC").fetchall()
        briefs = {}
        for row in rows:
            briefs.setdefault(row["report_id"], []).append(self._run_brief(row))
        return briefs

    def issue_runs(self, report_id):
        """The runs that fed one report, newest first, each with its whole log ("trail") and papers."""
        if not report_id:
            return []
        with self.lock:
            rows = self.db.execute("SELECT * FROM runs WHERE report_id = ? ORDER BY at DESC, rowid DESC",
                                   (str(report_id),)).fetchall()
        runs = [dict(self._run_brief(row), trail=self._parse_json(row["trail_json"], []),
                     papers=self._parse_json(row["papers_json"], [])) for row in rows]
        if not runs or runs[0]["job_kind"] != "answer" or not rows[0]["uid"]:
            return runs
        # A retry can have only eligibility errors. Keep the previous receipt separate, in the same account.
        for row, run in zip(rows[1:], runs[1:]):
            if row["uid"] != rows[0]["uid"] or run["job_kind"] != "answer" or not run["trail"]:
                continue
            evidence = [line for line in run["trail"] if line.get("paper_diagnostic") == "submission"]
            if not evidence and any(line["text"].startswith("资源库交卷响应：") for line in run["trail"]):
                # Older logs include raw responses. Only use their sanitized, confirmed paper outcomes.
                story = self._parse_json(row["story_json"], {})
                evidence = [{"text": "已交卷 · " + paper["name"]} for paper in story.get("papers", [])
                            if paper.get("status") == "submitted"]
            if evidence:
                runs[0]["previous_submission"] = {"at": run["at"], "trail": evidence}
                break
        return runs

    def issue_report(self, report_id):
        """One report as the admin list shows it (without its runs), or None."""
        row = self._one("SELECT * FROM issue_reports WHERE id = ?", str(report_id or ""))
        return self._report_public(row) if row is not None else None

    def issue_report_course(self, report_id):
        row = self._one("SELECT platform, course_id, course_name FROM issue_reports WHERE id = ?", str(report_id or ""))
        return {key: row[key] for key in ("platform", "course_id", "course_name")} if row is not None else None

    def issue_run_papers(self, run_id):
        row = self._one("SELECT papers_json FROM runs WHERE id = ?", str(run_id or ""))
        return self._parse_json(row["papers_json"], []) if row is not None else []

    def issue_job_papers(self, report_id, job_id):
        """A legacy grouped finding can only be expanded from the job that reported it."""
        if not report_id or not job_id:
            return []
        row = self._one("SELECT papers_json FROM runs WHERE report_id = ? AND job_id = ?", report_id, job_id)
        return self._parse_json(row["papers_json"], []) if row is not None else []

    def timeline_runs(self, since, limit=MAX_TIMELINE):
        """The site's runs since a time, newest first: who ran what, how it went, in words (story)."""
        with self.lock:
            rows = self.db.execute(
                "SELECT id, job_id, uid, username, platform, course_id, course_name, report_id, problems, at, brief_json, "
                "story_json, checks_json FROM runs WHERE at >= ? ORDER BY at DESC, rowid DESC LIMIT ?",
                (since, limit)).fetchall()
        runs = []
        for row in rows:
            brief = self._parse_json(row["brief_json"], {})
            runs.append({
                "id": row["id"], "job_id": row["job_id"], "at": row["at"], "username": row["username"] or "成员", "platform": row["platform"],
                "course_id": row["course_id"], "course_name": row["course_name"], "report_id": row["report_id"],
                "problems": row["problems"], "story": self._parse_json(row["story_json"], {}),
                "checks": self._parse_json(row["checks_json"], {}) or None,
                **{key: brief.get(key) for key in ("job_kind", "job_title", "state", "summary", "started", "ended")},
            })
        return runs

    def course_report_keys(self, platform, course_id):
        """The item keys of a course's report before a run files to it; None when the course has none."""
        platform, course_id = self._course_key(platform, course_id)
        if not course_id:
            return None
        row = self._one("SELECT payload_json FROM issue_reports WHERE fingerprint = ?",
                        self._course_fingerprint(platform, course_id, ""))
        if row is None:
            return None
        items = self._parse_json(row["payload_json"], {}).get("items")
        return {self._item_key(item) for item in items if isinstance(item, dict)} if isinstance(items, list) else set()

    def apply_rerun(self, run, *, found, before, at, username):
        """A later real run of a reported course checks the report's items it reached: passed, or hit again
        (in found, or reached and failed). Items new with this run aren't checked. Returns what it decided:
        {"pass": [names], "fail": [names]}, or None when it decided nothing."""
        platform, course_id = self._course_key(run.get("platform"), run.get("course_id"))
        if not course_id:
            return None
        fingerprint = self._course_fingerprint(platform, course_id, "")
        verdicts = {"pass": [], "fail": []}
        with self.transaction():
            row = self.db.execute("SELECT * FROM issue_reports WHERE fingerprint = ?", (fingerprint,)).fetchone()
            if row is None:
                return None
            payload = self._parse_json(row["payload_json"], {})
            items = payload.get("items") if isinstance(payload.get("items"), list) else []
            for item in items:
                if not isinstance(item, dict):
                    continue
                key = self._item_key(item)
                if key not in before:
                    continue
                verdict = False if key in found else rerun_check(item, run)
                if verdict is None:
                    continue
                state = "pass" if verdict else "fail"
                item["verify"] = {"state": state, "at": at, "by": str(username or "")[:64]}
                verdicts[state].append(str(item.get("name") or item.get("label") or "")[:60])
            if not verdicts["pass"] and not verdicts["fail"]:
                return None
            self.db.execute("UPDATE issue_reports SET payload_json = ? WHERE id = ?",
                            (json.dumps(payload, ensure_ascii=False), row["id"]))
        return verdicts

    def add_report_event(self, report_id, event, note="", by="", job_id=""):
        """A line in a report's timeline that isn't a status change (replay_passed, replay_ok / replay_failed with
        the administrator who ran the 回放), at its current status."""
        with self.transaction():
            row = self.db.execute("SELECT * FROM issue_reports WHERE id = ?", (str(report_id or ""),)).fetchone()
            if row is None:
                return
            self.db.execute("UPDATE issue_reports SET timeline_json = ? WHERE id = ?",
                            (self._timeline_with(row, row["status"], time.time(), event, note=str(note or "")[:120], by=by,
                                                 job_id=job_id),
                             row["id"]))

    def add_issue_note(self, check, *, uid, username, note):
        """Attach the member's latest explanation to an already archived course row."""
        if not isinstance(check, dict) or not check.get("fingerprint"):
            return None
        clean_note = self._clean_note(note)[:MAX_MEMBER_NOTE]
        if not clean_note:
            raise AccountError("请填写补充说明")
        platform, course_id = self._course_key(check.get("platform"), check.get("course_id"))
        fingerprint = self._course_fingerprint(platform, course_id, check["fingerprint"])
        with self.transaction():
            row = self.db.execute("SELECT * FROM issue_reports WHERE fingerprint = ?", (fingerprint,)).fetchone()
            if row is None:
                return None
            now = time.time()
            reporters = self._merge_reporters(self._parse_json(row["reporters_json"], []))
            key = str(uid or "")
            reporter = next((entry for entry in reporters if entry.get("uid") == key), None)
            if reporter is None:
                return None
            reporter.update(note=clean_note, at=now, source="manual")
            self.db.execute(
                "UPDATE issue_reports SET reporters_json = ?, updated = ? WHERE id = ?",
                (json.dumps(reporters, ensure_ascii=False), now, row["id"]),
            )
            return {"id": row["id"], "fingerprint": fingerprint, "already_reported": True,
                    "report_count": int(row["report_count"] or 1), "reporter_count": max(1, len(reporters)),
                    "status": row["status"], "source": "auto"}

    def issue_reports(self):
        with self.lock:
            rows = self.db.execute("SELECT * FROM issue_reports ORDER BY updated DESC").fetchall()
        runs = self.issue_run_briefs()
        items = [dict(self._report_public(row), runs=runs.get(row["id"], [])) for row in rows]
        rank = {"open": 0, "fixing": 1, "resolved": 2, "ignored": 3}
        items.sort(key=lambda r: (
            rank.get(r["status"], 3),
            -r["reporter_count"],
            0 if r["source"] == "manual" else 1,
            -r["report_count"],
            -float(r["updated"] or 0),
        ))
        return items

    def open_issue_report_count(self):
        """Reports nobody has looked at yet (待处理): the number on the console's 适配上报 tab."""
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM issue_reports WHERE status = 'open'").fetchone()[0]

    def set_issue_report_status(self, report_id, status, note="", by=""):
        """Move a report along; 不支持 needs a note for members (sending it again with a new note edits it)."""
        if status not in ISSUE_REPORT_STATUSES:
            raise AccountError("状态只能是待处理、处理中、已修好或不支持")
        note = self._clean_note(note)[:MAX_MEMBER_NOTE] if status == "ignored" else ""
        if status == "ignored" and not note:
            raise AccountError("设为不支持时，请写一句给成员的说明")
        with self.transaction():
            row = self.db.execute("SELECT * FROM issue_reports WHERE id = ?", (str(report_id or ""),)).fetchone()
            if row is None:
                raise AccountError("这条上报记录不存在")
            if row["status"] == status and note == self._member_note(row):
                return
            now = time.time()
            self.db.execute(
                "UPDATE issue_reports SET status = ?, timeline_json = ?, updated = ? WHERE id = ?",
                (status, self._timeline_with(row, status, now, note=note, by=by), now, row["id"]),
            )

    def member_issue_reports(self, uid):
        """The reports this person's own runs fed (reported by them or noticed automatically), newest first,
        with nothing about anyone else: no other members, notes, logs, fields or evidence."""
        key = str(uid or "")
        if not key:
            return []
        with self.lock:
            rows = self.db.execute("SELECT * FROM issue_reports ORDER BY updated DESC").fetchall()
        mine = []
        for row in rows:
            entry = next((r for r in self._merge_reporters(self._parse_json(row["reporters_json"], []))
                          if r.get("uid") == key), None)
            if entry is None:
                continue
            payload = self._parse_json(row["payload_json"], {})
            items = [{name: str(item.get(name) or "") for name in ("label", "name", "kind", "detail")}
                     for item in (payload.get("items") if isinstance(payload.get("items"), list) else [])
                     if isinstance(item, dict)][:30]
            mine.append({
                "id": row["id"],
                "fingerprint": row["fingerprint"],  # course key, unlike the task history's check fingerprint
                "platform": row["platform"],
                "course_id": row["course_id"],
                "course_name": row["course_name"],
                "status": row["status"],
                "note": self._member_note(row),  # what to do instead, for 不支持
                "timeline": self._public_timeline(row, member=True),
                "items": items,
                "reported": entry.get("source") == "manual",
            })
        return mine

    def delete_issue_report(self, report_id):
        with self.transaction():
            deleted = self.db.execute(
                "DELETE FROM issue_reports WHERE id = ?", (str(report_id or ""),)
            ).rowcount
            if deleted == 0:
                raise AccountError("这条上报记录不存在")
            # The runs stay in the 时间线; only what they kept for this report goes.
            self.db.execute("UPDATE runs SET report_id = '', trail_json = '[]', papers_json = '[]' WHERE report_id = ?",
                            (str(report_id or ""),))


class Sessions:
    """Sessions stored in the accounts database, keyed by the SHA-256 of the cookie value,
    so a restart (or a container update) does not sign everyone out."""

    def __init__(self, accounts, ttl=SESSION_TTL):
        self.accounts = accounts
        self.ttl = ttl

    @staticmethod
    def _key(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def create(self, uid):
        token = secrets.token_urlsafe(32)
        with self.accounts.transaction():
            self.accounts.db.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
            self.accounts.db.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                                     (self._key(token), uid, secrets.token_urlsafe(24), time.time() + self.ttl))
        return token

    def get(self, token):
        if not token:
            return None
        row = self.accounts._one("SELECT uid, csrf, expires FROM sessions WHERE key = ?", self._key(token))
        if row is None or row["expires"] < time.time():
            return None
        return {"uid": row["uid"], "csrf": row["csrf"], "expires": row["expires"]}

    def drop(self, token):
        with self.accounts.transaction():
            self.accounts.db.execute("DELETE FROM sessions WHERE key = ?", (self._key(token or ""),))

    def drop_user(self, uid):
        with self.accounts.transaction():
            self.accounts.db.execute("DELETE FROM sessions WHERE uid = ?", (uid,))


class Throttle:
    """Lock a key (IP or username) after repeated failures within a window."""

    def __init__(self, limit=5, window=900):
        self.limit, self.window = limit, window
        self.failures = {}
        self.lock = threading.Lock()

    def blocked(self, *keys):
        now = time.time()
        with self.lock:
            for key in keys:
                recent = [t for t in self.failures.get(key, []) if now - t < self.window]
                self.failures[key] = recent
                if len(recent) >= self.limit:
                    return int(self.window - (now - recent[0])) + 1
        return 0

    def take(self, *keys):
        """Check and count one attempt in one step: concurrent guesses can't all slip in before any is counted.
        Returns the seconds to wait (nothing counted) or 0; a success should clear() the keys afterwards."""
        now = time.time()
        with self.lock:
            for key in keys:
                recent = [t for t in self.failures.get(key, []) if now - t < self.window]
                self.failures[key] = recent
                if len(recent) >= self.limit:
                    return int(self.window - (now - recent[0])) + 1
            for key in keys:
                self.failures[key].append(now)
        return 0

    def fail(self, *keys):
        with self.lock:
            for key in keys:
                self.failures.setdefault(key, []).append(time.time())

    def clear(self, *keys):
        with self.lock:
            for key in keys:
                self.failures.pop(key, None)
