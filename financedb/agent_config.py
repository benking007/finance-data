"""Private configuration, credentials and metering for the dashboard assistant."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sqlite3
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .credential_vault import CredentialVault
from .public_transport import public_authority

BEIJING = ZoneInfo("Asia/Shanghai")
MAX_TOOL_CALLS = 128
MAX_TURN_SECONDS = 1800
PROVIDERS = {
    "deepseek": "https://api.deepseek.com/v1",
    "kimi": "https://api.moonshot.cn/v1",
    "glm": "https://open.bigmodel.cn/api/paas/v4",
}


def now():
    return datetime.now(BEIJING)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)
    name: str = Field("行情助手", min_length=1, max_length=20)
    avatar: Literal["blue", "jade", "amber"] = "blue"
    mode: Literal["off", "preview", "public"] = "preview"
    provider: Literal["deepseek", "kimi", "glm", "custom"] = "deepseek"
    base_url: str = Field(PROVIDERS["deepseek"], max_length=300)
    model: str = Field("", max_length=120)
    api_key: SecretStr | None = Field(None, max_length=1024, exclude=True)
    api_key_set: bool = False
    temperature: float = Field(0.2, ge=0, le=2)
    top_p: float | None = Field(None, gt=0, le=1)
    max_tokens: int = Field(2048, ge=128, le=16384)
    max_tools: int = Field(16, ge=1, le=MAX_TOOL_CALLS)
    timeout: int = Field(180, ge=5, le=MAX_TURN_SECONDS)
    persona: str = Field("你是熟悉跨市场数据的中文研究员。用简洁的中文解释行情，先说最重要的变化。", max_length=2000)
    work_prompt: str = Field("先核对用户选中的指标，需要比较时对齐日期、样本和单位。先给结论，再给关键数据和依据。", max_length=4000)
    hard_prompt: str = Field("关键数字随文注明日期和来源。按提问选用盘中成交、盘后申赎或已披露持仓。", max_length=4000)
    datasets: str = Field("", max_length=12000)
    visitor_limit: int = Field(20, ge=1, le=10000)
    daily_limit: int = Field(500, ge=1, le=1000000)
    daily_tokens: int = Field(1000000, ge=1, le=1000000000)

    def fields(self) -> dict[str, list[str]]:
        allowed = {}
        for line in self.datasets.splitlines():
            if not line.strip():
                continue
            name, _, raw = line.partition(":")
            name = name.strip()
            columns = list(dict.fromkeys(x.strip() for x in raw.split(",")))
            if (not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", name) or name in allowed
                    or len(columns) > 50 or len(allowed) >= 100
                    or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", c) for c in columns)):
                raise HTTPException(422, "每行填写一个数据集和可用字段，例如 daily:ts_code,trade_date,close")
            allowed[name] = columns
        return allowed


def validate_endpoint(config, custom_urls):
    url = config.base_url.rstrip("/")
    if config.provider == "custom":
        allowed = {x.strip().rstrip("/") for x in custom_urls if x.strip()}
        if url not in allowed:
            raise HTTPException(422, "请先将自定义模型地址加入助手服务的允许列表")
    elif url != PROVIDERS[config.provider]:
        raise HTTPException(422, "服务地址与模型提供商不匹配")
    try:
        parsed = urlsplit(url)
        public_authority(f"{parsed.scheme}://{parsed.netloc}")
        if not re.fullmatch(r"[\w./-]*", parsed.path) or parsed.query or parsed.fragment:
            raise ValueError
    except ValueError:
        raise HTTPException(422, "请填写有效的 HTTPS 模型服务地址") from None
    config.base_url = url


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _public_config(payload):
    if not payload:
        return None
    return Settings.model_validate(json.loads(payload)["settings"]).model_dump()


class AgentStore:
    """One SQLite file owned by the agent process. No business data or chat transcripts."""

    def __init__(self, path, custom_urls=()):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.touch(exist_ok=True, mode=0o600)
        self.vault = CredentialVault(path)
        self.custom_urls = tuple(custom_urls)
        with self.db() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS settings(
                  id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, version INTEGER NOT NULL,
                  draft TEXT NOT NULL, published TEXT, previous TEXT);
                CREATE TABLE IF NOT EXISTS turns(
                  trace TEXT PRIMARY KEY, stamp TEXT NOT NULL, visitor TEXT NOT NULL, version INTEGER,
                  ms INTEGER, tokens INTEGER NOT NULL, datasets TEXT DEFAULT '[]',
                  error TEXT DEFAULT '', warning TEXT DEFAULT '');
                CREATE INDEX IF NOT EXISTS turns_stamp ON turns(stamp);
            """)
            conn.execute("INSERT OR IGNORE INTO settings VALUES (1,0,0,?,NULL,NULL)",
                         (_encode({"settings": Settings().model_dump(), "sealed": None}),))

    @contextmanager
    def db(self, write=False):
        conn = sqlite3.connect(self.path, timeout=2)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            conn.close()

    def active(self):
        with self.db() as db:
            row = db.execute("SELECT version,published FROM settings WHERE id=1").fetchone()
            return row["version"], _public_config(row["published"])

    def state(self):
        with self.db() as db:
            row = db.execute("SELECT * FROM settings WHERE id=1").fetchone()
            usage = dict(db.execute("""SELECT count(*) AS requests,count(ms) AS completed,
                coalesce(sum(ms IS NOT NULL AND error=''),0) AS successes,coalesce(sum(error!=''),0) AS errors,
                coalesce(sum(tokens),0) AS tokens,coalesce(round(avg(ms)),0) AS avg_ms
                FROM turns WHERE stamp>=?""", (now().date().isoformat(),)).fetchone())
            logs = db.execute("""SELECT stamp AS time,trace AS trace_id,version,ms,tokens,datasets,error,warning
                FROM turns WHERE ms IS NOT NULL ORDER BY rowid DESC LIMIT 20""")
            usage["logs"] = [{**dict(log), "datasets": json.loads(log["datasets"])} for log in logs]
            return {"draft": _public_config(row["draft"]), "published": _public_config(row["published"]),
                    "revision": row["revision"], "version": row["version"],
                    "can_rollback": bool(row["previous"]), "usage": usage}

    @staticmethod
    def _current(db, revision):
        row = db.execute("SELECT * FROM settings WHERE id=1").fetchone()
        if revision is not None and row["revision"] != revision:
            raise HTTPException(409, "配置已有变更，请重新打开行情助手")
        return row

    def _runtime(self, payload):
        if not payload:
            raise HTTPException(409, "尚未发布配置")
        record = json.loads(payload)
        cfg = Settings.model_validate(record["settings"])
        validate_endpoint(cfg, self.custom_urls)
        key = self.vault.open(cfg.base_url, record["sealed"])
        if not cfg.model or not key:
            raise HTTPException(422, "请配置模型名称和密钥")
        return cfg, key

    def runtime(self, *, published=True, revision=None):
        with self.db() as db:
            row = self._current(db, revision)
            return row["version"] if published else 0, *self._runtime(row["published" if published else "draft"])

    def save(self, revision: int, cfg: Settings):
        validate_endpoint(cfg, self.custom_urls)
        cfg.fields()
        key = (cfg.api_key.get_secret_value() if cfg.api_key else "").strip()
        if key and (not key.isascii() or not key.isprintable()):
            raise HTTPException(422, "请检查模型密钥")
        with self.db(True) as db:
            previous = json.loads(self._current(db, revision)["draft"])
            sealed = None
            if key:
                sealed = self.vault.seal(cfg.base_url, key)
            elif all(previous["settings"][k] == getattr(cfg, k) for k in ("provider", "base_url")):
                sealed = previous["sealed"]
            cfg.api_key_set = bool(sealed)
            db.execute("UPDATE settings SET draft=?,revision=revision+1 WHERE id=1",
                       (_encode({"settings": cfg.model_dump(), "sealed": sealed}),))
        return self.state()

    def publish(self, revision, rollback=False):
        with self.db(True) as db:
            row = self._current(db, revision)
            target = row["previous" if rollback else "draft"]
            if not target:
                raise HTTPException(409, "没有可回退的版本")
            if _public_config(target)["mode"] != "off":
                self._runtime(target)
            db.execute("""UPDATE settings SET previous=published,published=?,draft=?,
                version=version+1,revision=revision+1 WHERE id=1""", (target, target))
        return self.state()

    def begin(self, cfg, visitor, trace, version):
        stamp = now()
        day = stamp.date().isoformat()
        with self.db(True) as db:
            db.execute("DELETE FROM turns WHERE stamp<?", ((stamp.date() - timedelta(days=30)).isoformat(),))
            total, per_user, used = db.execute("""SELECT count(*),sum(visitor=?),sum(tokens)
                FROM turns WHERE stamp>=?""", (visitor, day)).fetchone()
            if (total >= cfg.daily_limit or (used or 0) >= cfg.daily_tokens
                    or (visitor and (per_user or 0) >= cfg.visitor_limit)):
                raise HTTPException(429, "今天的提问额度已用完")
            db.execute("INSERT INTO turns(trace,stamp,visitor,version,tokens) VALUES (?,?,?,?,0)",
                       (trace, stamp.isoformat(timespec="seconds"), visitor, version))

    def reserve(self, trace, estimate, budget):
        # The estimate includes this turn's usage so far and its next model request.
        with self.db(True) as db:
            used = db.execute("SELECT sum(tokens) FROM turns WHERE stamp>=? AND trace<>?",
                              (now().date().isoformat(), trace)).fetchone()[0]
            if (used or 0) + estimate > budget:
                raise HTTPException(429, "今天的提问额度已用完")
            db.execute("UPDATE turns SET tokens=? WHERE trace=?", (estimate, trace))

    def finish(self, trace, ms, tokens, datasets, error, warning=""):
        with self.db(True) as db:
            db.execute("UPDATE turns SET ms=?,tokens=?,datasets=?,error=?,warning=? WHERE trace=?",
                       (ms, tokens, _encode(sorted(datasets)), error, warning, trace))
