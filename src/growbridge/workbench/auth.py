"""Operator credentials, sessions and the entry decision for the workbench (architecture §10).

Passkeys (WebAuthn) are a deployment item: they need a relying-party identity, an HTTPS origin
and a browser. Until they are set up, each operator has a separate secret that stands in for
the passkey: stored as a per-user salted ``hashlib.scrypt`` hash and compared in constant time.
The rest of the design (session bound to the recovery number, recent re-authentication, the
entry decided by the server) does not change when the credential type does.

Session tokens are random, are only ever stored as SHA-256 and expire. Failed logins are
rate-limited per operator name with the injected clock.

The web routes use the ``*_async`` methods: they derive the key in a small thread pool, so the
event loop that also runs the executor tick and times the pump hold never waits on scrypt. The
database is read and written on the event loop only.
"""

import asyncio
import hashlib
import hmac
import secrets
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.archive.models import Entry
from growbridge.config import Settings
from growbridge.ports import Actor, Denied

SESSION_SECONDS = 8 * 3600
MAX_FAILURES = 5  # failed attempts inside the window that lock one (name, source) pair
MAX_GLOBAL_FAILURES = 25  # failed attempts from all sources that lock a name for everyone
SESSION_SOURCE = "session:"  # prefix of the failure source used for re-authentication
FAILURE_WINDOW_SECONDS = 15 * 60
MIN_SECRET_LENGTH = 12
MAX_SECRET_LENGTH = 256
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
KEY_BYTES = 32
SALT_BYTES = 16
NAME_LIMIT = 64
MAX_DERIVATIONS = 2  # scrypt derivations that may run at once; more requests wait their turn
# Its own pool, not the default one that backups and e-mail delivery use.
_DERIVATIONS = ThreadPoolExecutor(MAX_DERIVATIONS, thread_name_prefix="growbridge-scrypt")
NAMESPACE = "workbench"

STEPS = (
    "CREATE TABLE operators(name TEXT PRIMARY KEY, salt BLOB NOT NULL, hash BLOB NOT NULL, "
    "n INTEGER NOT NULL, created_at REAL NOT NULL)",
    "CREATE TABLE operator_sessions(token_hash TEXT PRIMARY KEY, name TEXT NOT NULL, "
    "entry TEXT NOT NULL, recovery_number INTEGER, created_at REAL NOT NULL, "
    "expires_at REAL NOT NULL, reauth_at REAL NOT NULL)",
    "CREATE TABLE login_failures(name TEXT NOT NULL, at REAL NOT NULL)",
    "CREATE INDEX login_failures_name ON login_failures(name, at)",
    "ALTER TABLE login_failures ADD COLUMN source TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE operators ADD COLUMN role TEXT NOT NULL DEFAULT 'user'",
    "ALTER TABLE operators ADD COLUMN disabled_at REAL",
    # Who added, disabled or reset whose account, and when (append-only; actor NULL: the command
    # line). A secret reset lets an administrator sign in as that account, so it is never silent.
    "CREATE TABLE operator_events(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
    "action TEXT NOT NULL, actor TEXT, detail TEXT, at REAL NOT NULL)",
)
EVENT_LIMIT = 200  # the account history a listing shows, newest first
ROLES = ("user", "admin")

_NO_SALT = bytes(SALT_BYTES)  # stands in for an unknown name so the work done stays the same
_NO_HASH = bytes(KEY_BYTES)


async def _off_loop(derive: Callable[[str, bytes, int], bytes], *args) -> bytes:
    return await asyncio.get_running_loop().run_in_executor(_DERIVATIONS, derive, *args)


@dataclass(frozen=True)
class _Attempt:
    """A credential check that passed the lockout and was counted; its key is still to come."""

    name: str
    key: str  # the name as the failure count stores it
    source: str
    salt: bytes
    expected: bytes
    cost: int
    secret: str = field(repr=False)  # what is hashed: empty for an over-long secret
    refused: bool  # unknown name, disabled account or over-long secret: same work, then denied

    @property
    def derive_args(self) -> tuple[str, bytes, int]:
        return self.secret, self.salt, self.cost


def _token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


class AccountRefused(ValueError):
    """An account change ``Operators`` refuses; ``case`` names which one, so the workbench can say
    why (``workbench/admin.py``). Still a ``ValueError`` for the command line and older callers."""

    def __init__(self, case: str, message: str):
        super().__init__(message)
        self.case = case


class Operators:
    """Operator accounts and their workbench sessions."""

    def __init__(self, db: Database, clock: Clock, scrypt_n: int = SCRYPT_N):
        self.db = db
        self.clock = clock
        self.scrypt_n = scrypt_n
        db.migrate(NAMESPACE, STEPS)

    # --- accounts ------------------------------------------------------------------------------

    def add(self, name: str, secret: str, role: str = "user", *, by: str | None = None) -> None:
        """Register an operator; ``ValueError`` for a duplicate, empty name, weak secret or an
        unknown role."""
        name = self._new_name(name, role)
        self._insert(name, *self._hashed(secret), role, by)

    async def add_async(
        self,
        name: str,
        secret: str,
        role: str = "user",
        *,
        by: str | None = None,
        session: str | None = None,
        recovery: Callable[[], int] | None = None,
    ) -> None:
        """``add`` with the key derived off the event loop; ``by`` is checked again after it, and
        so is ``session``, the token the request came in on (``_require_acting_admin``)."""
        name = self._new_name(name, role)
        salt, key = await self._hashed_async(secret)
        self._insert(
            name, salt, key, role, by, lambda: self._require_acting_admin(by, session, recovery)
        )

    @staticmethod
    def _new_name(name: str, role: str) -> str:
        name = name.strip()
        if not name or len(name) > NAME_LIMIT:
            raise AccountRefused("name_length", f"an operator name is 1..{NAME_LIMIT} characters")
        if ":" in name:
            # The name goes into system triggers whose parts ":" separates; accounts stored
            # before this check keep working, only new names are refused.
            raise AccountRefused("name_characters", "an operator name cannot contain ':'")
        if role not in ROLES:
            raise AccountRefused("role", f"a role is one of {', '.join(ROLES)}")
        return name

    def _insert(
        self,
        name: str,
        salt: bytes,
        key: bytes,
        role: str,
        by: str | None,
        recheck: Callable[[], None] | None = None,
    ) -> None:
        with self.db.transaction():
            if recheck is not None:
                recheck()
            if self.db.one("SELECT 1 FROM operators WHERE name = ?", (name,)) is not None:
                raise AccountRefused("name_taken", f"operator {name!r} already exists")
            self.db.execute(
                "INSERT INTO operators(name, salt, hash, n, created_at, role) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (name, salt, key, self.scrypt_n, self.clock.now(), role),
            )
            self._record(name, "add", by, role)

    def _hashed(self, secret: str) -> tuple[bytes, bytes]:
        salt = self._new_salt(secret)
        return salt, self._derive(secret, salt, self.scrypt_n)

    async def _hashed_async(self, secret: str) -> tuple[bytes, bytes]:
        salt = self._new_salt(secret)
        return salt, await _off_loop(self._derive, secret, salt, self.scrypt_n)

    @staticmethod
    def _new_salt(secret: str) -> bytes:
        if not MIN_SECRET_LENGTH <= len(secret) <= MAX_SECRET_LENGTH:
            raise AccountRefused(
                "secret_length", f"a secret is {MIN_SECRET_LENGTH}..{MAX_SECRET_LENGTH} characters"
            )
        return secrets.token_bytes(SALT_BYTES)

    def role(self, name: str) -> str | None:
        row = self.db.one("SELECT role FROM operators WHERE name = ?", (name,))
        return None if row is None else row["role"]

    def active(self, name: str) -> bool:
        row = self.db.one("SELECT disabled_at FROM operators WHERE name = ?", (name,))
        return row is not None and row["disabled_at"] is None

    def disable(self, name: str, *, by: str | None = None) -> None:
        """Stop an operator from signing in and end their sessions; their locks stay. Nothing in
        the console enables an account again, so ``by`` (the administrator asking) cannot disable
        themselves and the last active administrator is never disabled (``ValueError``)."""
        with self.db.transaction():
            self._require_known(name)
            if by == name:
                raise AccountRefused(
                    "own_account", "an administrator cannot disable their own account"
                )
            if self.role(name) == "admin" and self.active(name):
                others = self.db.one(
                    "SELECT COUNT(*) AS n FROM operators"
                    " WHERE role = 'admin' AND disabled_at IS NULL AND name != ?",
                    (name,),
                )
                if others["n"] == 0:
                    raise AccountRefused(
                        "last_admin", "the last active administrator cannot be disabled"
                    )
            self.db.execute(
                "UPDATE operators SET disabled_at = ? WHERE name = ?", (self.clock.now(), name)
            )
            self.db.execute("DELETE FROM operator_sessions WHERE name = ?", (name,))
            self._record(name, "disable", by)

    def reset_secret(self, name: str, secret: str, *, by: str | None = None) -> None:
        """Replace an operator's secret and end their sessions; recorded with ``by``."""
        self._replace_secret(name, *self._hashed(secret), by)

    async def reset_secret_async(
        self,
        name: str,
        secret: str,
        *,
        by: str | None = None,
        session: str | None = None,
        recovery: Callable[[], int] | None = None,
    ) -> None:
        """``reset_secret`` with the key derived off the event loop; ``by`` and ``session`` are
        checked again after it (``_require_acting_admin``)."""
        salt, key = await self._hashed_async(secret)
        self._replace_secret(
            name, salt, key, by, lambda: self._require_acting_admin(by, session, recovery)
        )

    def _replace_secret(
        self,
        name: str,
        salt: bytes,
        key: bytes,
        by: str | None,
        recheck: Callable[[], None] | None = None,
    ) -> None:
        with self.db.transaction():
            if recheck is not None:
                recheck()
            self._require_known(name)
            self.db.execute(
                "UPDATE operators SET salt = ?, hash = ?, n = ? WHERE name = ?",
                (salt, key, self.scrypt_n, name),
            )
            self.db.execute("DELETE FROM operator_sessions WHERE name = ?", (name,))
            self._record(name, "reset_secret", by)

    def _record(self, name: str, action: str, by: str | None, detail: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO operator_events(name, action, actor, detail, at) VALUES (?, ?, ?, ?, ?)",
            (name, action, by, detail, self.clock.now()),
        )

    def events(self, limit: int = EVENT_LIMIT) -> list[dict]:
        """The account history, newest first: ``name``, ``action`` (add, disable, reset_secret),
        ``actor`` (``None``: the command line), ``detail`` (the role an account was added with)
        and ``at``."""
        rows = self.db.query(
            "SELECT name, action, actor, detail, at FROM operator_events ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return [dict(row) for row in rows]

    def listing(self) -> list[dict]:
        """Every account without its secret, oldest first."""
        rows = self.db.query(
            "SELECT name, role, created_at, disabled_at FROM operators ORDER BY created_at, name"
        )
        return [dict(row) for row in rows]

    def _require_acting_admin(
        self,
        by: str | None,
        session: str | None = None,
        recovery: Callable[[], int] | None = None,
    ) -> None:
        """Deny an account change whose administrator, while its key was derived, was disabled,
        lost the admin role or lost the session. With ``session`` (the token the request came in
        on) that very session must still exist, belong to ``by``, be unexpired and, as in
        ``actor``, be bound to the current recovery number ``recovery()`` (or not bound yet);
        without it, any unexpired session of ``by`` counts. A stale session is left for ``actor``
        to end: this runs inside the write's transaction, which a refusal rolls back. ``None`` for
        ``by`` is the command line: there is no one to check."""
        if by is None:
            return
        if session is None:
            live = self.db.one(
                "SELECT 1 FROM operator_sessions WHERE name = ? AND expires_at > ?",
                (by, self.clock.now()),
            )
        else:
            live = self._acting_session(by, session, recovery)
        if live is None or not self.active(by):
            raise Denied("session", "the session is no longer valid", reason="session_expired")
        if self.role(by) != "admin":
            raise Denied("admin_only", "only an administrator can do this", reason="admin_only")

    def _acting_session(self, by: str, session: str, recovery: Callable[[], int] | None):
        """The row of ``session`` when it is still ``by``'s, unexpired and not outdated."""
        row = self.db.one(
            "SELECT recovery_number FROM operator_sessions"
            " WHERE token_hash = ? AND name = ? AND expires_at > ?",
            (_token_hash(session), by, self.clock.now()),
        )
        if row is None or recovery is None or row["recovery_number"] is None:
            return row
        return row if row["recovery_number"] == recovery() else None

    def _require_known(self, name: str) -> None:
        if self.db.one("SELECT 1 FROM operators WHERE name = ?", (name,)) is None:
            raise AccountRefused("unknown_operator", f"no operator {name!r}")

    @staticmethod
    def _derive(secret: str, salt: bytes, n: int) -> bytes:
        return hashlib.scrypt(
            secret.encode(),
            salt=salt,
            n=n,
            r=SCRYPT_R,
            p=SCRYPT_P,
            maxmem=2 * 128 * SCRYPT_R * (n + SCRYPT_P + 1),
            dklen=KEY_BYTES,
        )

    # --- sessions ------------------------------------------------------------------------------

    def login(
        self,
        name: str,
        secret: str,
        entry: Entry,
        recovery_number: int | None = None,
        source: str = "",
    ) -> str:
        """Check the credential and open a session; returns the token (shown to the client once).

        ``recovery_number`` binds the session to the control service's current recovery number.
        When omitted, the session binds to the number it is first used with. ``source`` is the
        client address: failures are counted per (name, source), so one source cannot lock the
        operator out for the others; a higher per-name cap bounds distributed guessing.
        """
        self._verify(name, secret, source)
        return self._open_session(name, entry, recovery_number)

    async def login_async(
        self,
        name: str,
        secret: str,
        entry: Entry,
        recovery_number: int | None = None,
        source: str = "",
    ) -> str:
        """``login`` with the key derived off the event loop."""
        await self._verify_async(name, secret, source)
        return self._open_session(name, entry, recovery_number)

    def _open_session(self, name: str, entry: Entry, recovery_number: int | None) -> str:
        token = secrets.token_urlsafe(32)
        now = self.clock.now()
        with self.db.transaction():
            self.db.execute("DELETE FROM operator_sessions WHERE expires_at <= ?", (now,))
            self.db.execute(
                "INSERT INTO operator_sessions(token_hash, name, entry, recovery_number, "
                "created_at, expires_at, reauth_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    _token_hash(token),
                    name,
                    Entry(entry).value,
                    recovery_number,
                    now,
                    now + SESSION_SECONDS,
                    now,
                ),
            )
        return token

    def reauthenticate(self, token: str, secret: str) -> None:
        name, source = self._reauth_subject(token)
        self._verify(name, secret, source, session=True)
        self._mark_reauth(token)

    async def reauthenticate_async(self, token: str, secret: str) -> None:
        """``reauthenticate`` with the key derived off the event loop."""
        name, source = self._reauth_subject(token)
        await self._verify_async(name, secret, source, session=True)
        self._mark_reauth(token)

    def _reauth_subject(self, token: str) -> tuple[str, str]:
        """The operator of the session, and the source its failures count against: this session
        only, so logins from elsewhere do not block it."""
        return self._session(token)["name"], SESSION_SOURCE + _token_hash(token)[:16]

    def _mark_reauth(self, token: str) -> None:
        self.db.execute(
            "UPDATE operator_sessions SET reauth_at = ? WHERE token_hash = ?",
            (self.clock.now(), _token_hash(token)),
        )

    def actor(self, token: str, recovery_number: int) -> Actor:
        """The operator behind ``token``; an unknown, expired or outdated session is denied, and so
        is one whose account was disabled (a login racing the disable may outlive its delete)."""
        row = self._session(token)
        if not self.active(row["name"]):
            self.logout(token)
            raise Denied("session", "the session is no longer valid", reason="session_expired")
        bound = row["recovery_number"]
        if bound is None:
            self.db.execute(
                "UPDATE operator_sessions SET recovery_number = ? "
                "WHERE token_hash = ? AND recovery_number IS NULL",
                (recovery_number, _token_hash(token)),
            )
        elif bound != recovery_number:
            self.logout(token)
            raise Denied("session", "the session is no longer valid", reason="session_expired")
        return Actor(
            kind="operator",
            id=row["name"],
            entry=Entry(row["entry"]),
            reauth_at=row["reauth_at"],
            role=self.role(row["name"]),
        )

    def logout(self, token: str) -> None:
        self.db.execute("DELETE FROM operator_sessions WHERE token_hash = ?", (_token_hash(token),))

    def _session(self, token: str):
        row = self.db.one(
            "SELECT * FROM operator_sessions WHERE token_hash = ?", (_token_hash(token),)
        )
        if row is None:
            raise Denied("session", "the session is not valid", reason="session_expired")
        if row["expires_at"] <= self.clock.now():
            self.logout(token)
            raise Denied("session", "the session is not valid", reason="session_expired")
        return row

    # --- credential check and rate limit -------------------------------------------------------

    def _verify(self, name: str, secret: str, source: str, session: bool = False) -> None:
        attempt = self._prepare(name, secret, source, session)
        self._conclude(attempt, self._derive(*attempt.derive_args))

    async def _verify_async(
        self, name: str, secret: str, source: str, session: bool = False
    ) -> None:
        attempt = self._prepare(name, secret, source, session)
        self._conclude(attempt, await _off_loop(self._derive, *attempt.derive_args))

    def _prepare(self, name: str, secret: str, source: str, session: bool) -> _Attempt:
        """Check the lockout, count the attempt as a failure, and read the account.

        The attempt counts before its key is derived and stops counting when it succeeds: with
        the derivation off the event loop, concurrent attempts would otherwise all pass the
        lockout check before any of them had recorded its failure.
        """
        key = name[:NAME_LIMIT]
        source = source[: NAME_LIMIT * 2]
        now = self.clock.now()
        self._require_unlocked(key, source, now, session)
        self._record_failure(key, source, now)
        row = self._credential(name)
        if row is None:
            salt, expected, cost = _NO_SALT, _NO_HASH, self.scrypt_n
        else:
            salt, expected, cost = bytes(row["salt"]), bytes(row["hash"]), row["n"]
        fits = len(secret) <= MAX_SECRET_LENGTH
        refused = row is None or row["disabled_at"] is not None or not fits  # same work anyway
        secret = secret if fits else ""
        return _Attempt(name, key, source, salt, expected, cost, secret, refused)

    def _credential(self, name: str):
        return self.db.one(
            "SELECT salt, hash, n, disabled_at FROM operators WHERE name = ?", (name,)
        )

    def _changed(self, attempt: _Attempt) -> bool:
        """Whether the account was disabled, or its secret reset, while the key was derived."""
        row = self._credential(attempt.name)
        if row is None or row["disabled_at"] is not None:
            return True
        return (bytes(row["salt"]), bytes(row["hash"]), row["n"]) != (
            attempt.salt,
            attempt.expected,
            attempt.cost,
        )

    def _conclude(self, attempt: _Attempt, derived: bytes) -> None:
        """Compare the key, then read the account again: a session must not open on a secret
        that was reset, or for an account that was disabled, while the key was derived. Nothing
        awaits between this and the caller opening the session."""
        matches = not attempt.refused and hmac.compare_digest(derived, attempt.expected)
        if not matches or self._changed(attempt):
            raise Denied("session", "invalid credentials", reason="bad_credentials")
        pair = (attempt.key, attempt.source)
        self.db.execute("DELETE FROM login_failures WHERE name = ? AND source = ?", pair)

    def _failures(self, condition: str, params: tuple) -> int:
        row = self.db.one(
            f"SELECT COUNT(*) AS failures FROM login_failures WHERE {condition}", params
        )
        return 0 if row is None else row["failures"]

    def _require_unlocked(self, key: str, source: str, now: float, session: bool) -> None:
        since = now - FAILURE_WINDOW_SECONDS
        pair = self._failures("name = ? AND source = ? AND at > ?", (key, source, since))
        if pair >= MAX_FAILURES:
            raise Denied(
                "locked",
                "too many failed attempts; try again later",
                reason="login_locked",
                params={"window_seconds": FAILURE_WINDOW_SECONDS},
            )
        if session:
            return
        everywhere = self._failures(
            "name = ? AND source NOT LIKE ? AND at > ?", (key, SESSION_SOURCE + "%", since)
        )
        if everywhere >= MAX_GLOBAL_FAILURES:
            raise Denied(
                "locked",
                "too many failed attempts; try again later",
                reason="login_locked",
                params={"window_seconds": FAILURE_WINDOW_SECONDS},
            )

    def _record_failure(self, key: str, source: str, now: float) -> None:
        with self.db.transaction():
            self.db.execute(
                "DELETE FROM login_failures WHERE at <= ?", (now - FAILURE_WINDOW_SECONDS,)
            )
            self.db.execute(
                "INSERT INTO login_failures(name, at, source) VALUES (?, ?, ?)", (key, now, source)
            )


# --- entries ---------------------------------------------------------------------------------


def host_only(value: str) -> str:
    """The lower-cased host of a ``Host`` header or configured address, without any port."""
    host = value.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end != -1 else ""
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _hosts(values: list[str]) -> set[str]:
    return {host for host in (host_only(value) for value in values) if host}


def entry_for(host: str, settings: Settings, server_port: int | None) -> Entry | None:
    """Which entry a request arrived on: the listener that accepted it AND the Host it names.

    The LAN entry is a connection accepted on ``settings.lan_port`` with a Host in
    ``lan_hosts``; the overlay entry is one accepted on ``settings.port`` with a Host in
    ``overlay_hosts``. A client-supplied Host alone proves nothing (the daemon sits behind a
    proxy on its main port), so anything else has no entry, and with ``lan_port`` unset there
    is no LAN entry at all: fail closed.
    """
    name = host_only(host)
    on_lan = name in _hosts(settings.lan_hosts)
    on_overlay = name in _hosts(settings.overlay_hosts)
    if not name or server_port is None or on_lan == on_overlay:
        return None
    if on_lan and settings.lan_port is not None and server_port == settings.lan_port:
        return Entry.LAN
    if on_overlay and server_port == settings.port:
        return Entry.OVERLAY
    return None


def trusted_hosts(settings: Settings) -> list[str]:
    """The registered entry addresses; they join the daemon's trusted hosts."""
    return sorted(_hosts(settings.lan_hosts) | _hosts(settings.overlay_hosts))


def allowed_origins(settings: Settings) -> set[str]:
    """Origins a browser may send: the local ones plus each entry address (overlay is HTTPS)."""
    origins = {settings.url, f"http://localhost:{settings.port}"}
    for host in _hosts(settings.lan_hosts):
        origins.add(f"http://{host}")
        if settings.lan_port is not None:
            origins.add(f"http://{host}:{settings.lan_port}")
    for host in _hosts(settings.overlay_hosts):
        origins |= {f"https://{host}", f"https://{host}:{settings.port}"}
    return origins
