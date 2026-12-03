"""Standalone signed API client. Install cryptography to run this file."""

from __future__ import annotations

import argparse
from base64 import b64encode, urlsafe_b64decode, urlsafe_b64encode
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
from secrets import token_urlsafe
import stat
import sys
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


SIGNATURE_LIFETIME = 60
MAX_TARGET_BYTES = 16384
_PROFILE = "financedb-ed25519-v1"
_KEY_ID = r"fdbp_[A-Za-z0-9_-]{22}"
_NONCE = r"[A-Za-z0-9_-]{22}"
_COMPONENTS = '("@method" "@authority" "@path" "@query")'
_AUTHORITY = re.compile(r"(?:[A-Za-z0-9.-]+|\[[A-Fa-f0-9:.]+\])(?::[0-9]{1,5})?")
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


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


def _signed_url(url: str):
    if (not isinstance(url, str) or len(url) > MAX_TARGET_BYTES + 1024
            or "#" in url or any(not 33 <= ord(character) <= 126 for character in url)):
        raise ValueError("请输入最终发送的 HTTPS URL，特殊字符须先编码")
    target = urlsplit(url)
    if target.scheme not in {"https", "http"} or not target.netloc:
        raise ValueError("公网只支持 HTTPS URL")
    return target


def _sign(key_file, target, *, now: int | None = None, nonce: str | None = None) -> dict[str, str]:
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


def sign_headers(key_file, url: str, *, now: int | None = None, nonce: str | None = None) -> dict[str, str]:
    """Sign the exact encoded GET URL. Plain HTTP is only for local previews."""
    return _sign(key_file, _signed_url(url), now=now, nonce=nonce)


def get(key_file, url: str) -> bytes:
    """Send one signed GET with normal TLS verification and return its response body."""
    target = _signed_url(url)
    headers = _sign(key_file, target)
    path = target.path or "/"
    if target.query:
        path += f"?{target.query}"
    connection_type = HTTPSConnection if target.scheme == "https" else HTTPConnection
    connection = connection_type(target.hostname, target.port or connection_type.default_port, timeout=15)
    try:
        connection.request("GET", path, headers=headers)
        with connection.getresponse() as response:
            if not 200 <= response.status < 300:
                request_id = response.getheader("X-Request-ID", "无请求编号")
                raise RuntimeError(f"个人 API 返回 HTTP {response.status} · {request_id}")
            return response.read()
    except (OSError, HTTPException):
        raise RuntimeError("个人 API 请求失败，请检查服务地址、证书和连接") from None
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description="调用金融数据库签名 API")
    parser.add_argument("--key-file", type=Path, required=True, help="内部签发的签名私钥文件")
    parser.add_argument("--sign-only", action="store_true", help="只生成本次请求的签名头")
    parser.add_argument("url", help="最终发送的已编码 URL")
    args = parser.parse_args()
    try:
        if args.sign_only:
            print(json.dumps(sign_headers(args.key_file, args.url)))
        else:
            sys.stdout.buffer.write(get(args.key_file, args.url) + b"\n")
    except (RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
