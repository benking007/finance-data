"""Internal issuance and RFC 9421 verification for the personal data API."""

from __future__ import annotations

from base64 import b64decode, b64encode, urlsafe_b64decode, urlsafe_b64encode
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, time as wall_time, timedelta
import json
import os
from pathlib import Path
import re
from secrets import token_bytes, token_urlsafe
import sqlite3
import stat
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


SHANGHAI = ZoneInfo("Asia/Shanghai")
SIGNATURE_LIFETIME = 60
MAX_CLOCK_SKEW = 30
MAX_TARGET_BYTES = 16384
_APPLICATION_ID = 0x46444250
_TABLES = {"public_api_keys", "public_api_nonces", "public_api_state"}
_PROFILE = "financedb-ed25519-v1"
_KEY_ID = r"fdbp_[A-Za-z0-9_-]{22}"
_NONCE = r"[A-Za-z0-9_-]{22}"
_COMPONENTS = '("@method" "@authority" "@path" "@query")'
_INPUT_PATTERN = re.compile(
    r"fdb=" + re.escape(_COMPONENTS)
    + r';created=(?P<created>[1-9][0-9]{0,11});expires=(?P<expires>[1-9][0-9]{0,11})'
    + rf';nonce="(?P<nonce>{_NONCE})";keyid="(?P<key_id>{_KEY_ID})";alg="ed25519"'
)
_SIGNATURE_PATTERN = re.compile(r"fdb=:([A-Za-z0-9+/]{86}==):")
_FIELD = re.compile(r"[a-zA-Z0-9_]{1,128}")
_AUTHORITY = re.compile(r"(?:[A-Za-z0-9.-]+|\[[A-Fa-f0-9:.]+\])(?::[0-9]{1,5})?")
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class PublicAuthError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class PublicPolicy:
    key_id: str
    scopes: dict[str, tuple[str, ...] | None] | None
    csv: bool


def _invalid_signature():
    return PublicAuthError(401, "invalid_signature", "签名缺失、无效或已过期")


def _unavailable():
    return PublicAuthError(503, "auth_unavailable", "鉴权状态暂不可用", retry_after=2)


def normalize_authority(authority: str, *, scheme="https") -> str:
    """Use lowercase host and omit the scheme's default port."""
    if scheme not in {"https", "http"} or not isinstance(authority, str) or not _AUTHORITY.fullmatch(authority):
        raise ValueError("签名主机名无效")
    parsed = urlsplit(f"{scheme}://{authority}")
    host, port = parsed.hostname, parsed.port
    if not host or port == 0 or (scheme == "http" and host not in _LOOPBACK):
        raise ValueError("签名主机名无效")
    if ":" in host:
        host = f"[{host}]"
    return host if port in (None, 443 if scheme == "https" else 80) else f"{host}:{port}"


def _signature_base(method: str, authority: str, raw_path: bytes, query: bytes, signature_params: str, *, scheme: str) -> bytes:
    if (method != "GET" or not isinstance(raw_path, bytes) or not isinstance(query, bytes)
            or not raw_path.startswith(b"/") or b"?" in raw_path
            or len(raw_path) + len(query) > MAX_TARGET_BYTES
            or any(byte < 33 or byte > 126 or byte == 35 for byte in raw_path + query)):
        raise ValueError("签名请求目标无效")
    return b"\n".join((
        b'"@method": GET',
        b'"@authority": ' + normalize_authority(authority, scheme=scheme).encode("ascii"),
        b'"@path": ' + raw_path,
        b'"@query": ?' + query,
        b'"@signature-params": ' + signature_params.encode("ascii"),
    ))


def _url_token(value: bytes) -> str:
    return urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _token_bytes(value: str, size: int) -> bytes:
    raw = urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if len(raw) != size or _url_token(raw) != value:
        raise ValueError("无效编码")
    return raw


def _key_file(path) -> tuple[str, Ed25519PrivateKey]:
    try:
        fd = os.open(Path(path).expanduser(), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise ValueError("私钥文件必须只允许所有者访问")
            data = source.read(4097)
        if len(data) > 4096:
            raise ValueError("私钥文件过大")
        key = json.loads(data)
        if not isinstance(key, dict) or key.get("type") != _PROFILE or not re.fullmatch(_KEY_ID, key["key_id"]):
            raise ValueError("私钥文件格式无效")
        encoded = key["private_key"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", encoded):
            raise ValueError("私钥文件格式无效")
        return key["key_id"], Ed25519PrivateKey.from_private_bytes(_token_bytes(encoded, 32))
    except (KeyError, TypeError, ValueError, OSError):
        raise ValueError("无法读取权限受控的签名私钥文件") from None


def sign_headers(key_file, url: str, *, now: int | None = None, nonce: str | None = None) -> dict[str, str]:
    """Sign the exact encoded GET URL. Plain HTTP is only for local previews."""
    if (not isinstance(url, str) or len(url) > MAX_TARGET_BYTES + 1024
            or "#" in url or any(not 33 <= ord(character) <= 126 for character in url)):
        raise ValueError("请输入最终发送的 HTTPS URL，特殊字符须先编码")
    target = urlsplit(url)
    if target.scheme not in {"https", "http"} or not target.netloc:
        raise ValueError("公网只支持 HTTPS URL")
    created = int(time.time()) if now is None else now
    if type(created) is not int or not 1 <= created <= 999999999999 - SIGNATURE_LIFETIME:
        raise ValueError("签名时间无效")
    nonce = token_urlsafe(16) if nonce is None else nonce
    if not isinstance(nonce, str) or not re.fullmatch(_NONCE, nonce):
        raise ValueError("nonce 必须为 16 个随机字节的 Base64URL 编码")
    _token_bytes(nonce, 16)
    key_id, key = _key_file(key_file)
    params = f'{_COMPONENTS};created={created};expires={created + SIGNATURE_LIFETIME};nonce="{nonce}";keyid="{key_id}";alg="ed25519"'
    base = _signature_base("GET", target.netloc, (target.path or "/").encode("ascii"),
                           target.query.encode("ascii"), params, scheme=target.scheme)
    return {"Signature-Input": f"fdb={params}", "Signature": f"fdb=:{b64encode(key.sign(base)).decode('ascii')}:"}


def _scopes(scopes) -> dict[str, tuple[str, ...] | None] | None:
    if scopes is None:
        return None
    if not isinstance(scopes, dict) or not scopes:
        raise ValueError("凭证范围须使用数据集到字段列表的映射，省略范围时允许访问全量数据")
    result = {}
    for dataset, fields in scopes.items():
        if not isinstance(dataset, str) or not _FIELD.fullmatch(dataset):
            raise ValueError("凭证范围中的数据集 ID 无效")
        if fields is not None and (not isinstance(fields, (list, tuple)) or not fields
                                   or not all(isinstance(field, str) and _FIELD.fullmatch(field) for field in fields)
                                   or len(fields) != len(set(fields))):
            raise ValueError("凭证范围须包含有效的唯一字段，null 表示该数据集全部发布字段")
        result[dataset] = None if fields is None else tuple(fields)
    return result


def _key_metadata(row):
    return {
        "key_id": row["key_id"], "scopes": json.loads(row["scopes"]), "csv": bool(row["allow_csv"]),
        "per_minute": row["per_minute"], "per_day": row["per_day"], "issued_at": row["issued_at"],
        "expires_at": row["expires_at"], "revoked_at": row["revoked_at"],
    }


class PublicAuth:
    """Single-host shared SQLite state. Private signing keys are stored only in operator output files."""

    def __init__(self, path):
        self.path = Path(path).expanduser().absolute()
        self._uri = self.path.as_uri() + "?mode=rw"

    @contextmanager
    def _db(self, *, write=False):
        try:
            conn = sqlite3.connect(self._uri, uri=True, timeout=1, isolation_level=None)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
                if write:
                    conn.execute("PRAGMA synchronous = FULL")
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if write:
                    conn.commit()
            finally:
                conn.close()
        except sqlite3.Error:
            raise _unavailable() from None

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        state = self.path.lstat()
        if not stat.S_ISREG(state.st_mode) or state.st_mode & 0o077:
            raise ValueError("鉴权状态库须为仅所有者可访问的独立 SQLite 文件")
        with self._db(write=True) as conn:
            app = conn.execute("PRAGMA application_id").fetchone()[0]
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT GLOB 'sqlite_*'"
            )}
            if app not in (0, _APPLICATION_ID) or tables - _TABLES or (app == 0 and tables):
                raise ValueError("鉴权状态库须独立于业务库和账户库")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS public_api_state (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    cursor_secret BLOB NOT NULL CHECK (length(cursor_secret) = 32),
                    last_verified_at INTEGER NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS public_api_keys (
                    key_id TEXT PRIMARY KEY,
                    public_key BLOB NOT NULL CHECK (length(public_key) = 32),
                    scopes TEXT NOT NULL,
                    allow_csv INTEGER NOT NULL CHECK (allow_csv IN (0, 1)),
                    per_minute INTEGER NOT NULL CHECK (per_minute > 0),
                    per_day INTEGER NOT NULL CHECK (per_day > 0),
                    issued_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    revoked_at INTEGER,
                    quota_date TEXT NOT NULL DEFAULT '',
                    daily_used INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS public_api_nonces (
                    key_id TEXT NOT NULL REFERENCES public_api_keys(key_id),
                    nonce BLOB NOT NULL CHECK (length(nonce) = 16),
                    used_at INTEGER NOT NULL,
                    retain_until INTEGER NOT NULL,
                    PRIMARY KEY (key_id, nonce)
                ) WITHOUT ROWID
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS public_api_nonces_minute ON public_api_nonces (key_id, used_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS public_api_nonces_expiry ON public_api_nonces (retain_until)")
            conn.execute("INSERT OR IGNORE INTO public_api_state VALUES (1, ?, 0)", (token_bytes(32),))
            conn.execute(f"PRAGMA application_id = {_APPLICATION_ID}")

    def cursor_secret(self) -> bytes:
        with self._db() as conn:
            row = conn.execute("SELECT cursor_secret FROM public_api_state WHERE singleton = 1").fetchone()
            if row is None or not isinstance(row[0], bytes) or len(row[0]) != 32:
                raise _unavailable()
            return row[0]

    def issue(self, output_path, *, scopes=None, csv=False, per_minute=60, per_day=3000, valid_days=90):
        scopes = _scopes(scopes)
        if (type(csv) is not bool or type(per_minute) is not int or not 1 <= per_minute <= 10000
                or type(per_day) is not int or not 1 <= per_day <= 2147483647
                or type(valid_days) is not int or not 1 <= valid_days <= 365):
            raise ValueError("凭证期限或请求额度不符合有效范围")
        output_path = Path(output_path).expanduser()
        issued_at = int(time.time())
        expires_at = issued_at + valid_days * 86400
        key_id = "fdbp_" + token_urlsafe(16)
        private_key = Ed25519PrivateKey.generate()
        public = private_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        private = private_key.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption(),
        )
        created = False
        try:
            with self._db(write=True) as conn:
                fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                created = True
                with os.fdopen(fd, "w", encoding="ascii") as target:
                    json.dump({"type": _PROFILE, "key_id": key_id, "private_key": _url_token(private)}, target)
                    target.write("\n")
                    target.flush()
                    os.fsync(target.fileno())
                conn.execute("""
                    INSERT INTO public_api_keys
                        (key_id, public_key, scopes, allow_csv, per_minute, per_day, issued_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (key_id, public, json.dumps(scopes, sort_keys=True), csv, per_minute, per_day, issued_at, expires_at))
                row = conn.execute("SELECT * FROM public_api_keys WHERE key_id = ?", (key_id,)).fetchone()
        except BaseException:
            if created:
                output_path.unlink(missing_ok=True)
            raise
        return _key_metadata(row)

    def list_keys(self):
        with self._db() as conn:
            return [_key_metadata(row) for row in conn.execute(
                "SELECT * FROM public_api_keys ORDER BY issued_at DESC, key_id"
            )]

    def revoke(self, key_id: str):
        if not isinstance(key_id, str) or not re.fullmatch(_KEY_ID, key_id):
            raise ValueError("凭证 ID 无效")
        with self._db(write=True) as conn:
            result = conn.execute(
                "UPDATE public_api_keys SET revoked_at = COALESCE(revoked_at, ?) WHERE key_id = ?",
                (int(time.time()), key_id),
            )
            if not result.rowcount:
                raise ValueError("凭证不存在")
            row = conn.execute("SELECT * FROM public_api_keys WHERE key_id = ?", (key_id,)).fetchone()
        return _key_metadata(row)

    def authenticate(self, method, authority, raw_path, query, signature_input, signature, *, scheme="https", now: int | None = None):
        if not isinstance(signature_input, str) or not isinstance(signature, str):
            raise _invalid_signature()
        if len(signature_input) > 512 or len(signature) > 128:
            raise _invalid_signature()
        values = _INPUT_PATTERN.fullmatch(signature_input)
        proof = _SIGNATURE_PATTERN.fullmatch(signature)
        if values is None or proof is None:
            raise _invalid_signature()
        created, expires = int(values["created"]), int(values["expires"])
        clock = int(time.time()) if now is None else now
        if not self._valid_time(clock, created, expires):
            raise _invalid_signature()
        try:
            raw_signature = b64decode(proof[1], validate=True)
            if b64encode(raw_signature).decode("ascii") != proof[1]:
                raise ValueError("无效编码")
            nonce = _token_bytes(values["nonce"], 16)
            base = _signature_base(method, authority, raw_path, query,
                                   signature_input.removeprefix("fdb="), scheme=scheme)
        except (TypeError, ValueError):
            raise _invalid_signature() from None
        key_id = values["key_id"]
        with self._db() as conn:
            key = self._active_key(conn, key_id, clock)
        try:
            verifier = Ed25519PublicKey.from_public_bytes(key["public_key"])
        except (TypeError, ValueError):
            raise _unavailable() from None
        try:
            verifier.verify(raw_signature, base)
        except InvalidSignature:
            raise _invalid_signature() from None
        return self._consume(key_id, key["public_key"], nonce, created, expires, now)

    @staticmethod
    def _valid_time(clock, created, expires):
        return 0 < expires - created <= SIGNATURE_LIFETIME and created <= clock + MAX_CLOCK_SKEW and clock < expires

    @staticmethod
    def _active_key(conn, key_id, now):
        key = conn.execute("SELECT * FROM public_api_keys WHERE key_id = ?", (key_id,)).fetchone()
        if key is None or key["revoked_at"] is not None or not key["issued_at"] <= now < key["expires_at"]:
            raise _invalid_signature()
        return key

    def _consume(self, key_id, public_key, nonce, created, expires, now):
        with self._db(write=True) as conn:
            clock = int(time.time()) if now is None else now
            state = conn.execute("SELECT last_verified_at FROM public_api_state WHERE singleton = 1").fetchone()
            if state is None or clock < state[0]:
                # A backward clock jump must not make an already-pruned signature acceptable again.
                raise _unavailable()
            if not self._valid_time(clock, created, expires):
                raise _invalid_signature()
            key = self._active_key(conn, key_id, clock)
            if key["public_key"] != public_key:
                raise _invalid_signature()
            try:
                scopes = _scopes(json.loads(key["scopes"]))
            except (TypeError, ValueError):
                raise _unavailable() from None
            conn.execute("DELETE FROM public_api_nonces WHERE retain_until <= ?", (clock,))
            if conn.execute(
                "SELECT 1 FROM public_api_nonces WHERE key_id = ? AND nonce = ?", (key_id, nonce)
            ).fetchone() is not None:
                raise _invalid_signature()
            local = datetime.fromtimestamp(clock, SHANGHAI)
            quota_date = local.date().isoformat()
            used = key["daily_used"] if key["quota_date"] == quota_date else 0
            if used >= key["per_day"]:
                midnight = datetime.combine(local.date() + timedelta(days=1), wall_time.min, SHANGHAI)
                raise PublicAuthError(429, "quota_exceeded", "今日 API 额度已用完", int(midnight.timestamp()) - clock)
            count, oldest = conn.execute("""
                SELECT count(*), min(used_at) FROM public_api_nonces WHERE key_id = ? AND used_at > ?
            """, (key_id, clock - 60)).fetchone()
            if count >= key["per_minute"]:
                raise PublicAuthError(429, "quota_exceeded", "请求过快，请稍后重试", oldest + 60 - clock)
            conn.execute("INSERT INTO public_api_nonces VALUES (?, ?, ?, ?)",
                         (key_id, nonce, clock, max(expires, clock + 60)))
            conn.execute("UPDATE public_api_keys SET quota_date = ?, daily_used = ? WHERE key_id = ?",
                         (quota_date, used + 1, key_id))
            conn.execute("UPDATE public_api_state SET last_verified_at = ? WHERE singleton = 1", (clock,))
            return PublicPolicy(key_id, scopes, bool(key["allow_csv"]))
