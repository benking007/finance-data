"""Choose a collection database and restore encrypted operator credentials."""

from contextvars import ContextVar
import ipaddress
import json
import os
import re
import ssl
from dataclasses import asdict, dataclass
from pathlib import Path

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import SQLAlchemyError

from .credential_vault import CredentialVault
from .ops_settings import CollectionSettings
from .storage import DEFAULT_DATABASE_URL, SchemaMismatch, Store, mysql_timeouts, operations


TARGET_OPERATION = "database_target"
TOKEN_OPERATION = "tushare_token"
SYSTEM_DATABASES = {"information_schema", "mysql", "performance_schema", "sys"}


@dataclass(frozen=True)
class MysqlSettings:
    host: str
    port: int
    database: str
    username: str
    tls: bool

    @classmethod
    def from_values(cls, values):
        if any(not isinstance(values.get(field), str) for field in ("host", "database", "username")):
            raise ValueError("请填写 MySQL 主机名、数据库名称和用户名")
        host = values["host"].strip()
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        try:
            ipaddress.ip_address(host)
        except ValueError:
            try:
                host = host.encode("idna").decode("ascii")
            except UnicodeError:
                raise ValueError("请输入有效的 MySQL 主机名或 IP 地址") from None
            if not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.?", host) or len(host) > 253:
                raise ValueError("请输入有效的 MySQL 主机名或 IP 地址") from None
        port = values.get("port", 3306)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("MySQL 端口必须在 1 至 65535 之间")
        database = values["database"].strip()
        if not (1 <= len(database) <= 64 and database.lower() not in SYSTEM_DATABASES
                and all(ch not in "/\\." and ch.isprintable() and ord(ch) <= 0xFFFF for ch in database)):
            raise ValueError("请输入有效的 MySQL 业务数据库名称")
        username = values["username"].strip()
        if not (1 <= len(username) <= 128 and username.isprintable()):
            raise ValueError("请输入有效的 MySQL 用户名")
        tls = values.get("tls", False)
        if type(tls) is not bool:
            raise ValueError("MySQL TLS 设置无效")
        return cls(host, port, database, username, tls)

    @classmethod
    def from_url(cls, url):
        tls = any(
            (key == "ssl" or key.startswith("ssl_"))
            and key != "ssl_disabled"
            and str(url.query.get(key, "")).strip().lower() not in {"0", "false", "no", "off"}
            for key in url.query
        )
        return cls.from_values({"host": url.host or "localhost", "port": url.port or 3306,
                                "database": url.database, "username": url.username, "tls": tls})

    def url(self, password):
        timeouts = {name: str(value) for name, value in mysql_timeouts().items()}
        return URL.create("mysql+pymysql", username=self.username, password=password,
                          host=self.host, port=self.port, database=self.database,
                          query={"charset": "utf8mb4", **timeouts})

    def credential_context(self):
        return f"mysql:{json.dumps(asdict(self), sort_keys=True)}"


def _initialize_private(store):
    if inspect(store.engine).has_table(operations.name) and store.read_operation("release_manifest") is not None:
        raise ValueError("发布数据库不能作为采集目标")
    store.initialize()


WORKBENCH_STATE = (TARGET_OPERATION, TOKEN_OPERATION, "job_history", "schedule")
WORKBENCH_JOB = ContextVar("workbench_job", default=False)


class WorkbenchOnly(RuntimeError):
    def __init__(self, reason):
        super().__init__(
            f"这个库由数据运营工作台管理（{reason}），不能在工作台之外写入。"
            "生产上的采集、历史回刷、派生指标计算和库结构变更只在工作台 /operations 里做，工作台可见、可停、可续跑。"
            "命令行只用于本地开发库，请用 --database-url 指向单独的开发库。"
        )


def workbench_store_owner(store):
    """Return why an open store belongs to an operations workbench, or None."""
    engine = getattr(store, "engine", None)
    if engine is None or not callable(getattr(store, "read_operation", None)):
        return None
    try:
        if not inspect(engine).has_table(operations.name):
            return None
        saved = [name for name in WORKBENCH_STATE if store.read_operation(name) is not None]
    except SQLAlchemyError:
        return None
    if TARGET_OPERATION in saved:
        return "库里保存了运营工作台的目标数据库设置"
    if saved:
        return "库里有运营工作台的任务或计划记录"
    return None


def workbench_owner(database_url):
    """Return why a database belongs to an operations workbench, or None for a development database."""
    url = make_url(database_url)
    sqlite = url.get_backend_name() == "sqlite"
    if sqlite:
        if not url.database or url.database == ":memory:":
            return None
        path = Path(url.database).expanduser().resolve()
        if not path.exists():
            return None
        if Path(f"{path}.credentials.key").exists():
            return f"{path} 旁有运营工作台的凭据密钥"
    try:
        store = Store(url, read_only=sqlite)
    except ValueError:
        return None
    try:
        return workbench_store_owner(store)
    finally:
        store.close()


def _mysql_error_code(error):
    args = getattr(getattr(error, "orig", None), "args", ())
    return args[0] if args and isinstance(args[0], int) else None


def _mysql_failure(error):
    code = _mysql_error_code(error)
    if code in {1044, 1142, 1227}:
        return RuntimeError("MySQL 账户没有初始化该数据库的权限")
    if code in {1045, 1698, 3118}:
        return RuntimeError("MySQL 登录失败，请检查用户名、密码和账户访问范围")
    if code == 1049:
        return RuntimeError("MySQL 数据库不存在，请检查数据库名称")
    if code == 2026:
        return RuntimeError("MySQL TLS 验证失败，请检查服务器证书和主机名")
    if code in {2002, 2003, 2005, 2006, 2013}:
        return RuntimeError("无法连接 MySQL，请检查主机、端口和网络")
    if isinstance(error, ImportError):
        return RuntimeError("MySQL 驱动或认证依赖缺失，请安装项目依赖后重试")
    return RuntimeError("MySQL 初始化失败，请检查连接配置、权限和数据库表结构")


def _create_mysql_database(url, connect_args):
    admin_url = url.set(database="")
    admin = create_engine(admin_url, connect_args=connect_args)
    try:
        name = admin.dialect.identifier_preparer.quote_identifier(url.database)
        with admin.begin() as connection:
            connection.exec_driver_sql(f"CREATE DATABASE IF NOT EXISTS {name} CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
    finally:
        admin.dispose()


def open_mysql_store(url, *, verify_tls=False, create_missing=False, pool_options=None):
    """Open an initialized private destination, returning only sanitized errors."""
    if url.drivername == "mysql":
        url = url.set(drivername="mysql+pymysql")
    if "ssl" in url.query and str(url.query.get("ssl", "")).strip().lower() in {
        "1", "true", "yes", "on", "0", "false", "no", "off",
    }:
        url = url.set(query={key: value for key, value in url.query.items() if key != "ssl"})
    try:
        default_ssl = ssl.create_default_context() if verify_tls else None
        connect_args = {"ssl": default_ssl} if default_ssl is not None else {}
        for attempt in range(2 if create_missing else 1):
            store = Store(url, pool_options=pool_options)
            if default_ssl is not None:
                def verified_connect(dialect, record, args, params):
                    existing_ssl = params.get("ssl")
                    if isinstance(existing_ssl, dict) and any(
                        key in existing_ssl for key in ("ca", "capath", "cert", "key")
                    ):
                        existing_ssl.setdefault("check_hostname", True)
                    elif not isinstance(existing_ssl, ssl.SSLContext):
                        params["ssl"] = default_ssl

                for engine in store.engines:
                    event.listen(engine, "do_connect", verified_connect)
            try:
                _initialize_private(store)
            except Exception as error:
                store.close()
                if isinstance(error, SQLAlchemyError) and _mysql_error_code(error) == 1049 and create_missing and attempt == 0:
                    _create_mysql_database(url, connect_args)
                    continue
                raise
            return store
    except SchemaMismatch:
        raise
    except (SQLAlchemyError, ImportError, OSError, RuntimeError) as error:
        raise _mysql_failure(error) from None


class DatabaseTargets:
    def __init__(self, database_url):
        configured = make_url(database_url)
        backend = configured.get_backend_name()
        if backend not in {"sqlite", "mysql"}:
            raise ValueError("采集目标只支持 SQLite 和 MySQL")
        self.local = Store(configured if backend == "sqlite" else DEFAULT_DATABASE_URL)
        try:
            _initialize_private(self.local)
            # Pool sizes must be known before the MySQL target opens, so workbench values live in the private store.
            self.collection = CollectionSettings(self.local)
        except Exception:
            self.local.close()
            raise
        self._pools = self.collection.pool_options()
        self._vault = CredentialVault(self.local.engine.url.database)
        saved = self.local.read_operation(TARGET_OPERATION, {})
        self._encrypted_mysql = saved.get("encrypted_password")
        self.kind = saved.get("kind", backend)
        self.settings = None
        if saved.get("mysql"):
            self.settings = MysqlSettings.from_values(saved["mysql"])
        elif backend == "mysql":
            self.settings = MysqlSettings.from_url(configured)
        saved_password = self._saved_mysql_password(self.settings) if self.settings else None
        self._password_saved = saved_password is not None
        self.store = self.local
        self.status = "ready"
        self.error = None
        if self.kind != "mysql":
            return

        self.store = None
        if self.settings is None:
            self.status = "unavailable"
            return
        password = os.environ.get("FINANCEDB_MYSQL_PASSWORD")
        if password is None:
            password = saved_password
        if backend == "mysql" and self.settings == MysqlSettings.from_url(configured):
            # Keep socket and transport options for compatible CLI environments.
            explicit_url = configured if password is None else configured.set(password=password)
            try:
                self.store = open_mysql_store(explicit_url, verify_tls=self.settings.tls, pool_options=self._pools)
            except (RuntimeError, ValueError) as error:
                self.status = "unavailable"
                self.error = str(error)
            return
        if password is None:
            self.status = "needs_password"
            return
        try:
            self.store = open_mysql_store(self.settings.url(password), verify_tls=self.settings.tls, pool_options=self._pools)
        except (RuntimeError, ValueError) as error:
            self.status = "unavailable"
            self.error = str(error)

    def _saved_mysql_password(self, settings):
        return self._vault.open(settings.credential_context(), self._encrypted_mysql) if settings == self.settings else None

    def saved_token(self):
        return self._vault.open(TOKEN_OPERATION, self.local.read_operation(TOKEN_OPERATION))

    def save_token(self, token):
        if token is not None or self.local.read_operation(TOKEN_OPERATION) is not None:
            encrypted = self._vault.seal(TOKEN_OPERATION, token) if token is not None else None
            self.local.write_operation(TOKEN_OPERATION, encrypted)

    def prepare(self, kind, mysql):
        if kind == "sqlite":
            _initialize_private(self.local)
            return self.local, self.settings, self._encrypted_mysql
        if kind != "mysql" or not isinstance(mysql, dict):
            raise ValueError("请选择数据库类型并填写相应的连接信息")
        settings = MysqlSettings.from_values(mysql)
        password = mysql.get("password")
        if password is not None and (not isinstance(password, str) or len(password) > 1024 or "\x00" in password):
            raise ValueError("MySQL 密码格式无效")
        remember = mysql.get("remember_password", True)
        if type(remember) is not bool:
            raise ValueError("MySQL 密码保存选项无效")
        environment = os.environ.get("FINANCEDB_MYSQL_PASSWORD")
        saved = self._saved_mysql_password(settings)
        resolved = next((value for value in (password, environment, saved) if value is not None), "")
        store = open_mysql_store(settings.url(resolved), verify_tls=settings.tls, create_missing=True,
                                 pool_options=self._pools)
        try:
            if remember and (password is not None or (environment is None and saved is None)):
                encrypted = self._vault.seal(settings.credential_context(), resolved)
            else:
                encrypted = self._encrypted_mysql if remember and saved is not None else None
        except Exception:
            store.close()
            raise
        return store, settings, encrypted

    def activate(self, kind, store, settings, encrypted):
        self.local.write_operation(TARGET_OPERATION, {"kind": kind, "mysql": asdict(settings) if settings else None,
                                                      "encrypted_password": encrypted})
        previous = self.store
        self.kind, self.store, self.settings, self.status = kind, store, settings, "ready"
        self._encrypted_mysql, self.error = encrypted, None
        self._password_saved = self._saved_mysql_password(settings) is not None if settings else False
        return previous

    def state(self):
        return {"kind": self.kind, "status": self.status,
                "sqlite_path": self.local.engine.url.database or ":memory:",
                "mysql": asdict(self.settings) if self.settings else None,
                "password_saved": self._password_saved,
                "error": self.error}

    def close(self):
        if self.store is not None and self.store is not self.local:
            self.store.close()
        self.local.close()
