from __future__ import annotations

import contextlib
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Request, Response

SESSION_COOKIE = "jobassist_session"
CSRF_COOKIE = "jobassist_csrf"
CSRF_HEADER = "x-csrf-token"
_PBKDF2_ITERATIONS = 200_000
_RECOVERY_MAX_ATTEMPTS = 5
_RECOVERY_LOCK_SECONDS = 900
API_TOKEN_PREFIX = "jaa_"
MAX_API_TOKENS = 10


@dataclass(frozen=True)
class Account:
    id: str
    email: str
    created_at: str
    has_recovery_code: bool = False


@dataclass(frozen=True)
class ApiToken:
    id: str
    name: str
    hint: str
    created_at: str
    last_used_at: str | None = None


@dataclass(frozen=True)
class ModelKey:
    provider: str
    ciphertext: str
    hint: str
    created_at: str


@dataclass
class Session:
    id: str
    user_id: str
    email: str
    csrf_token: str
    expires_at: float
    workspace: Any = None

    @property
    def expired(self) -> bool:
        return time.time() >= self.expires_at


class AccountStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()
        self._secure_database()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def _secure_database(self) -> None:
        with contextlib.suppress(OSError):
            self.path.chmod(0o600)

    def _init(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    recovery_hash TEXT,
                    recovery_created_at TEXT,
                    recovery_attempts INTEGER NOT NULL DEFAULT 0,
                    recovery_locked_until REAL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS oauth_identities (
                    provider TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    email TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (provider, subject),
                    FOREIGN KEY (account_id) REFERENCES accounts(id)
                )
                """
            )
            # Integration tokens (for example a local JobScout agent). Only a SHA-256 of the
            # token is stored; tokens are 32 random bytes, so a fast hash is sufficient.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS api_tokens (
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    hint TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT,
                    FOREIGN KEY (account_id) REFERENCES accounts(id)
                )
                """
            )
            # A user's own model API key (one per account), encrypted by app.model_keys.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS model_keys (
                    account_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    ciphertext TEXT NOT NULL,
                    hint TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (account_id) REFERENCES accounts(id)
                )
                """
            )
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(accounts)")}
            if "recovery_hash" not in columns:
                connection.execute("ALTER TABLE accounts ADD COLUMN recovery_hash TEXT")
            if "recovery_created_at" not in columns:
                connection.execute("ALTER TABLE accounts ADD COLUMN recovery_created_at TEXT")
            if "recovery_attempts" not in columns:
                connection.execute(
                    "ALTER TABLE accounts ADD COLUMN recovery_attempts INTEGER NOT NULL DEFAULT 0"
                )
            if "recovery_locked_until" not in columns:
                connection.execute("ALTER TABLE accounts ADD COLUMN recovery_locked_until REAL")

    @staticmethod
    def normalize_email(value: str) -> str:
        return value.strip().casefold()

    @staticmethod
    def hash_password(password: str) -> str:
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
        return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"

    @staticmethod
    def verify_password(password: str, encoded: str) -> bool:
        parts = encoded.split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        try:
            iterations = int(parts[1])
            salt = bytes.fromhex(parts[2])
            expected = bytes.fromhex(parts[3])
        except (ValueError, TypeError):
            return False
        supplied = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(supplied, expected)

    @staticmethod
    def normalize_recovery_code(value: str) -> str:
        return re.sub(r"[^A-Z0-9]", "", value.upper())

    @staticmethod
    def generate_recovery_code() -> str:
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        groups = ["".join(secrets.choice(alphabet) for _ in range(5)) for _ in range(4)]
        return "-".join(groups)

    @staticmethod
    def _account_from_row(row: sqlite3.Row) -> Account:
        return Account(
            id=row["id"],
            email=row["email"],
            created_at=row["created_at"],
            has_recovery_code=bool(row["recovery_hash"]),
        )

    def create_with_recovery(self, email: str, password: str) -> tuple[Account | None, str]:
        normalized = self.normalize_email(email)
        if not normalized or "@" not in normalized or len(password) < 8:
            return None, ""
        account_id = secrets.token_urlsafe(18)
        created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        recovery_code = self.generate_recovery_code()
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO accounts (
                        id, email, password_hash, created_at, recovery_hash, recovery_created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id,
                        normalized,
                        self.hash_password(password),
                        created_at,
                        self.hash_password(self.normalize_recovery_code(recovery_code)),
                        created_at,
                    ),
                )
        except sqlite3.IntegrityError:
            return None, ""
        self._secure_database()
        return (
            Account(
                id=account_id,
                email=normalized,
                created_at=created_at,
                has_recovery_code=True,
            ),
            recovery_code,
        )

    def create(self, email: str, password: str) -> Account | None:
        account, _ = self.create_with_recovery(email, password)
        return account

    def create_social(self, email: str) -> Account | None:
        normalized = self.normalize_email(email)
        if not normalized or "@" not in normalized:
            return None
        account_id = secrets.token_urlsafe(18)
        created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO accounts (id, email, password_hash, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        account_id,
                        normalized,
                        self.hash_password(secrets.token_urlsafe(48)),
                        created_at,
                    ),
                )
        except sqlite3.IntegrityError:
            return None
        return Account(
            id=account_id,
            email=normalized,
            created_at=created_at,
            has_recovery_code=False,
        )

    def find_by_email(self, email: str) -> Account | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, email, created_at, recovery_hash
                FROM accounts WHERE email = ?
                """,
                (self.normalize_email(email),),
            ).fetchone()
        return self._account_from_row(row) if row else None

    def find_oauth_account(self, provider: str, subject: str) -> Account | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT a.id, a.email, a.created_at, a.recovery_hash
                FROM oauth_identities AS o
                JOIN accounts AS a ON a.id = o.account_id
                WHERE o.provider = ? AND o.subject = ?
                """,
                (provider, subject),
            ).fetchone()
        return self._account_from_row(row) if row else None

    def link_oauth(self, provider: str, subject: str, account_id: str, email: str) -> bool:
        created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO oauth_identities
                    (provider, subject, account_id, email, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (provider, subject, account_id, self.normalize_email(email), created_at),
            )
        return cursor.rowcount > 0

    def delete(self, account_id: str) -> bool:
        with self._connect() as connection:
            connection.execute("DELETE FROM oauth_identities WHERE account_id = ?", (account_id,))
            connection.execute("DELETE FROM api_tokens WHERE account_id = ?", (account_id,))
            connection.execute("DELETE FROM model_keys WHERE account_id = ?", (account_id,))
            cursor = connection.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        return cursor.rowcount > 0

    def set_model_key(self, account_id: str, provider: str, ciphertext: str, hint: str) -> ModelKey:
        record = ModelKey(
            provider=provider,
            ciphertext=ciphertext,
            hint=hint,
            created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO model_keys (account_id, provider, ciphertext, hint, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET provider = excluded.provider,
                    ciphertext = excluded.ciphertext, hint = excluded.hint,
                    created_at = excluded.created_at
                """,
                (account_id, provider, ciphertext, hint, record.created_at),
            )
        return record

    def get_model_key(self, account_id: str) -> ModelKey | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT provider, ciphertext, hint, created_at FROM model_keys WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        if row is None:
            return None
        return ModelKey(
            provider=row["provider"],
            ciphertext=row["ciphertext"],
            hint=row["hint"],
            created_at=row["created_at"],
        )

    def delete_model_key(self, account_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM model_keys WHERE account_id = ?", (account_id,)
            )
        return cursor.rowcount > 0

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_api_token(self, account_id: str, name: str) -> tuple[ApiToken, str] | None:
        """Create a token and return it with its plaintext, which is never stored."""
        label = " ".join(name.split())[:60]
        if not label:
            return None
        token = API_TOKEN_PREFIX + secrets.token_urlsafe(32)
        record = ApiToken(
            id=secrets.token_urlsafe(9),
            name=label,
            hint=token[-4:],
            created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        )
        with self._connect() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM api_tokens WHERE account_id = ?", (account_id,)
            ).fetchone()[0]
            if count >= MAX_API_TOKENS:
                return None
            connection.execute(
                """
                INSERT INTO api_tokens (id, account_id, name, token_hash, hint, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    account_id,
                    record.name,
                    self._token_hash(token),
                    record.hint,
                    record.created_at,
                ),
            )
        return record, token

    def list_api_tokens(self, account_id: str) -> list[ApiToken]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, name, hint, created_at, last_used_at
                FROM api_tokens WHERE account_id = ? ORDER BY created_at
                """,
                (account_id,),
            ).fetchall()
        return [
            ApiToken(
                id=row["id"],
                name=row["name"],
                hint=row["hint"],
                created_at=row["created_at"],
                last_used_at=row["last_used_at"],
            )
            for row in rows
        ]

    def revoke_api_token(self, account_id: str, token_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM api_tokens WHERE id = ? AND account_id = ?", (token_id, account_id)
            )
        return cursor.rowcount > 0

    def authenticate_api_token(self, token: str) -> Account | None:
        if not token.startswith(API_TOKEN_PREFIX) or len(token) > 200:
            return None
        token_hash = self._token_hash(token)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT a.id, a.email, a.created_at, a.recovery_hash
                FROM api_tokens AS t
                JOIN accounts AS a ON a.id = t.account_id
                WHERE t.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE api_tokens SET last_used_at = ? WHERE token_hash = ?",
                (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), token_hash),
            )
        return self._account_from_row(row)

    def set_recovery_code(self, account_id: str) -> str:
        recovery_code = self.generate_recovery_code()
        created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE accounts
                SET recovery_hash = ?, recovery_created_at = ?,
                    recovery_attempts = 0, recovery_locked_until = NULL
                WHERE id = ?
                """,
                (
                    self.hash_password(self.normalize_recovery_code(recovery_code)),
                    created_at,
                    account_id,
                ),
            )
        return recovery_code if cursor.rowcount else ""

    def needs_recovery_code(self, account_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT recovery_hash FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
        return bool(row and row["recovery_hash"])

    def authenticate(self, email: str, password: str) -> Account | None:
        normalized = self.normalize_email(email)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, email, password_hash, created_at, recovery_hash
                FROM accounts WHERE email = ?
                """,
                (normalized,),
            ).fetchone()
        if row is None or not self.verify_password(password, row["password_hash"]):
            return None
        return self._account_from_row(row)

    def reset_password(
        self, email: str, recovery_code: str, new_password: str
    ) -> tuple[Account | None, str]:
        normalized = self.normalize_email(email)
        normalized_code = self.normalize_recovery_code(recovery_code)
        if (
            not normalized
            or "@" not in normalized
            or len(normalized_code) < 16
            or len(new_password) < 8
        ):
            return None, ""
        now = time.time()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, email, created_at, recovery_hash, recovery_attempts,
                       recovery_locked_until
                FROM accounts WHERE email = ?
                """,
                (normalized,),
            ).fetchone()
            if row is None or not row["recovery_hash"]:
                return None, ""
            locked_until = row["recovery_locked_until"] or 0
            if locked_until and locked_until > now:
                return None, ""
            if not self.verify_password(normalized_code, row["recovery_hash"]):
                attempts = int(row["recovery_attempts"] or 0) + 1
                new_lock = now + _RECOVERY_LOCK_SECONDS if attempts >= _RECOVERY_MAX_ATTEMPTS else 0
                connection.execute(
                    "UPDATE accounts SET recovery_attempts = ?, recovery_locked_until = ? WHERE id = ?",
                    (attempts, new_lock or None, row["id"]),
                )
                return None, ""
            next_code = self.generate_recovery_code()
            created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            connection.execute(
                """
                UPDATE accounts
                SET password_hash = ?, recovery_hash = ?, recovery_created_at = ?,
                    recovery_attempts = 0, recovery_locked_until = NULL
                WHERE id = ?
                """,
                (
                    self.hash_password(new_password),
                    self.hash_password(next_code),
                    created_at,
                    row["id"],
                ),
            )
            account = Account(
                id=row["id"],
                email=row["email"],
                created_at=row["created_at"],
                has_recovery_code=True,
            )
        return account, next_code


class SessionManager:
    def __init__(self, ttl_minutes: int) -> None:
        self.ttl_seconds = ttl_minutes * 60
        self._sessions: dict[str, Session] = {}

    def create(self, account: Account, workspace: Any = None) -> Session:
        self.prune()
        session = Session(
            id=secrets.token_urlsafe(32),
            user_id=account.id,
            email=account.email,
            csrf_token=secrets.token_urlsafe(24),
            expires_at=time.time() + self.ttl_seconds,
            workspace=workspace,
        )
        self._sessions[session.id] = session
        return session

    def get(self, session_id: str) -> Session | None:
        session = self._sessions.get(session_id)
        if session is None:
            return None
        if session.expired:
            self._sessions.pop(session_id, None)
            return None
        return session

    def delete(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def delete_for_user(self, user_id: str) -> None:
        expired = [key for key, session in self._sessions.items() if session.user_id == user_id]
        for key in expired:
            self._sessions.pop(key, None)

    def all(self) -> list[Session]:
        self.prune()
        return list(self._sessions.values())

    def prune(self) -> None:
        now = time.time()
        expired = [key for key, value in self._sessions.items() if now >= value.expires_at]
        for key in expired:
            self.delete(key)

    @staticmethod
    def from_request(request: Request, manager: SessionManager) -> Session | None:
        session_id = request.cookies.get(SESSION_COOKIE, "")
        return manager.get(session_id) if session_id else None


def set_session_cookies(
    response: Response, session: Session, *, secure: bool, max_age: int | None = None
) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        session.id,
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=max_age,
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        session.csrf_token,
        httponly=False,
        samesite="lax",
        secure=secure,
        max_age=max_age,
        path="/",
    )


def clear_session_cookies(response: Response, *, secure: bool) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", secure=secure, samesite="lax")
    response.delete_cookie(CSRF_COOKIE, path="/", secure=secure, samesite="lax")


@dataclass
class PrefillPayload:
    fields: dict[str, str] = field(default_factory=dict)
    resume_markdown: str = ""
    expires_at: float = 0.0
