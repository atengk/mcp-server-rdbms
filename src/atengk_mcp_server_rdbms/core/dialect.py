"""
mcp-server-rdbms: 方言识别与缺失驱动智能拦截注册表.

@author Ateng
@since 2026-10-04
"""

import logging
import math
import time
from dataclasses import dataclass
from typing import Any, ClassVar

from sqlalchemy import Connection, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from atengk_mcp_server_rdbms.core.audit import AuditLogger, audit_logger
from atengk_mcp_server_rdbms.core.exceptions import DriverMissingError

logger = logging.getLogger(__name__)


@dataclass
class TimeoutHandle:
    """数据库原生语句超时状态句柄，用于安全对称复位或销毁受损连接.

    @author Ateng
    @since 2026-12-23
    """

    dialect: str
    applied: bool = False
    reset_sql: str | None = None
    dbapi_conn: Any = None
    reset_kind: str | None = None  # "sqlite_progress" | "oracle_call_timeout" | "mssql_timeout" | "sql" | None
    previous_value: Any = None


class DialectTimeoutAdapter:
    """跨方言原生语句超时适配器：下发引擎层超时保护并支持异常识别与安全复位.

    @author Ateng
    @since 2026-12-23
    """

    _TIMEOUT_ERROR_MARKERS: ClassVar[tuple[str, ...]] = (
        "interrupted",
        "statement timeout",
        "canceling statement due to statement timeout",
        "querycanceled",
        "maximum statement execution time exceeded",
        "max_statement_time exceeded",
        "lock wait timeout exceeded",
        "timeout_exceeded",
        "ora-01013",
        "dpy-4024",
        "hyt00",
        "query timeout expired",
    )

    @staticmethod
    def _get_dbapi_conn(conn: Connection) -> Any:
        """安全获取 SQLAlchemy 连接底层的原始 DBAPI 连接对象."""
        try:
            fairy = conn.connection
            return getattr(fairy, "dbapi_connection", None) or getattr(fairy, "connection", None)
        except Exception as exc:  # noqa: BLE001
            logger.debug("提取底层 DBAPI 连接对象失败，跳过原生驱动属性设置: %s", exc)
            return None

    @classmethod
    def apply_timeout(
        cls,
        conn: Connection,
        dialect: str,
        timeout_seconds: float,
        *,
        is_read_only: bool = True,
    ) -> TimeoutHandle:
        """在活跃连接上应用数据库原生语句超时约束，不支持时优雅降级.

        @param conn: 活跃 SQLAlchemy 数据库连接
        @param dialect: 数据库方言标识
        @param timeout_seconds: 超时时限（秒）
        @param is_read_only: 是否为只读查询场景
        @return: TimeoutHandle 句柄，供 finally 阶段复位
        """
        base = dialect.lower().split("+")[0]
        timeout_ms = max(1, int(timeout_seconds * 1000))
        timeout_sec_int = max(1, math.ceil(timeout_seconds))

        if base == "sqlite":
            dbapi_conn = cls._get_dbapi_conn(conn)
            if dbapi_conn is not None and hasattr(dbapi_conn, "set_progress_handler"):
                deadline = time.monotonic() + timeout_seconds

                def _progress_handler() -> int:
                    return 1 if time.monotonic() >= deadline else 0

                try:
                    dbapi_conn.set_progress_handler(_progress_handler, 10000)
                    return TimeoutHandle(
                        dialect=base,
                        applied=True,
                        dbapi_conn=dbapi_conn,
                        reset_kind="sqlite_progress",
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("SQLite 注入 progress_handler 超时守卫失败，降级外层超时: %s", exc)
            return TimeoutHandle(dialect=base, applied=False)

        if base in {"postgresql", "postgres", "kingbase", "kingbase8", "cockroachdb"}:
            sql = f"SET LOCAL statement_timeout = {timeout_ms}"
            try:
                conn.execute(text(sql))
                return TimeoutHandle(dialect=base, applied=True, reset_kind=None)
            except SQLAlchemyError as exc:
                logger.warning("方言 '%s' 下发原生语句超时 ('%s') 失败，降级为外层超时熔断: %s", dialect, sql, exc)
                return TimeoutHandle(dialect=base, applied=False)

        if base in {"mysql", "tidb"}:
            if is_read_only:
                sql = f"SET SESSION max_execution_time = {timeout_ms}"
                reset_sql = "SET SESSION max_execution_time = 0"
            else:
                sql = f"SET SESSION innodb_lock_wait_timeout = {timeout_sec_int}"
                reset_sql = "SET SESSION innodb_lock_wait_timeout = DEFAULT"
            try:
                conn.execute(text(sql))
                return TimeoutHandle(
                    dialect=base,
                    applied=True,
                    reset_sql=reset_sql,
                    reset_kind="sql",
                )
            except SQLAlchemyError as exc:
                logger.warning("方言 '%s' 下发原生语句超时 ('%s') 失败，降级为外层超时熔断: %s", dialect, sql, exc)
                return TimeoutHandle(dialect=base, applied=False)

        if base == "mariadb":
            sql = f"SET SESSION max_statement_time = {round(timeout_seconds, 3)}"
            try:
                conn.execute(text(sql))
                return TimeoutHandle(
                    dialect=base,
                    applied=True,
                    reset_sql="SET SESSION max_statement_time = 0",
                    reset_kind="sql",
                )
            except SQLAlchemyError as exc:
                logger.warning("MariaDB 下发原生语句超时失败，降级为外层超时熔断: %s", exc)
                return TimeoutHandle(dialect=base, applied=False)

        if base == "clickhouse":
            sql = f"SET max_execution_time = {timeout_sec_int}"
            try:
                conn.execute(text(sql))
                return TimeoutHandle(
                    dialect=base,
                    applied=True,
                    reset_sql="SET max_execution_time = 0",
                    reset_kind="sql",
                )
            except SQLAlchemyError as exc:
                logger.warning("ClickHouse 下发原生语句超时失败，降级为外层超时熔断: %s", exc)
                return TimeoutHandle(dialect=base, applied=False)

        if base == "oracle":
            dbapi_conn = cls._get_dbapi_conn(conn)
            if dbapi_conn is not None and hasattr(dbapi_conn, "call_timeout"):
                try:
                    prev = getattr(dbapi_conn, "call_timeout", 0)
                    dbapi_conn.call_timeout = timeout_ms
                    return TimeoutHandle(
                        dialect=base,
                        applied=True,
                        dbapi_conn=dbapi_conn,
                        reset_kind="oracle_call_timeout",
                        previous_value=prev,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Oracle 设置 call_timeout 失败，降级为外层超时熔断: %s", exc)
            return TimeoutHandle(dialect=base, applied=False)

        if base == "mssql":
            dbapi_conn = cls._get_dbapi_conn(conn)
            if dbapi_conn is not None and hasattr(dbapi_conn, "timeout"):
                try:
                    prev = getattr(dbapi_conn, "timeout", 0)
                    dbapi_conn.timeout = timeout_sec_int
                    return TimeoutHandle(
                        dialect=base,
                        applied=True,
                        dbapi_conn=dbapi_conn,
                        reset_kind="mssql_timeout",
                        previous_value=prev,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("MSSQL 设置 timeout 失败，降级为外层超时熔断: %s", exc)
            return TimeoutHandle(dialect=base, applied=False)

        logger.debug("方言 '%s' 暂无内置原生语句超时指令，依赖外层超时熔断器兜底。", dialect)
        return TimeoutHandle(dialect=base, applied=False)

    @classmethod
    def restore_timeout(cls, conn: Connection, handle: TimeoutHandle | None) -> None:
        """复位连接级超时配置；复位失败时销毁物理连接防止污染连接池."""
        if handle is None or not handle.applied:
            return
        if conn.closed or conn.invalidated:
            return

        if handle.reset_kind == "sqlite_progress" and handle.dbapi_conn is not None:
            try:
                handle.dbapi_conn.set_progress_handler(None, 0)
            except Exception as exc:  # noqa: BLE001
                logger.warning("复位 SQLite progress_handler 失败，销毁连接: %s", exc)
                conn.invalidate()
            return

        if handle.reset_kind == "oracle_call_timeout" and handle.dbapi_conn is not None:
            try:
                handle.dbapi_conn.call_timeout = handle.previous_value or 0
            except Exception as exc:  # noqa: BLE001
                logger.warning("复位 Oracle call_timeout 失败，销毁连接: %s", exc)
                conn.invalidate()
            return

        if handle.reset_kind == "mssql_timeout" and handle.dbapi_conn is not None:
            try:
                handle.dbapi_conn.timeout = handle.previous_value or 0
            except Exception as exc:  # noqa: BLE001
                logger.warning("复位 MSSQL timeout 失败，销毁连接: %s", exc)
                conn.invalidate()
            return

        if handle.reset_kind == "sql" and handle.reset_sql:
            try:
                conn.execute(text(handle.reset_sql))
            except SQLAlchemyError as exc:
                logger.warning(
                    "复位方言 '%s' 超时配置 ('%s') 失败，销毁物理连接防止污染连接池: %s",
                    handle.dialect,
                    handle.reset_sql,
                    exc,
                )
                conn.invalidate()

    @classmethod
    def safe_invalidate(cls, conn: Connection) -> None:
        """销毁受损物理连接防止污染连接池（对 SQLite 纯内存库豁免销毁，改为安全回滚避免清空内存表）."""
        if conn.closed or conn.invalidated:
            return
        url = conn.engine.url
        if conn.engine.dialect.name == "sqlite" and url.database in (None, "", ":memory:"):
            try:
                conn.rollback()
            except SQLAlchemyError as exc:
                logger.debug("SQLite 内存库超时回滚异常: %s", exc)
            return
        conn.invalidate()

    @classmethod
    def is_timeout_exception(cls, exc: Exception) -> bool:
        """判断底层数据库异常是否由原生语句超时熔断触发."""
        msg = str(exc).lower()
        orig = getattr(exc, "orig", None)
        orig_msg = str(orig).lower() if orig is not None else ""
        combined = f"{msg} {orig_msg}"
        return any(marker in combined for marker in cls._TIMEOUT_ERROR_MARKERS)


class DialectReadOnlyAdapter:
    """跨方言只读会话适配器：在底层数据库连接执行只读约束并在不支持时优雅降级.

    @author Ateng
    @since 2026-11-04
    """

    _READONLY_COMMANDS: ClassVar[dict[str, str]] = {
        "sqlite": "PRAGMA query_only = ON",
        "postgresql": "SET TRANSACTION READ ONLY",
        "postgres": "SET TRANSACTION READ ONLY",
        "kingbase": "SET TRANSACTION READ ONLY",
        "kingbase8": "SET TRANSACTION READ ONLY",
        "cockroachdb": "SET TRANSACTION READ ONLY",
        "mysql": "START TRANSACTION READ ONLY",
        "mariadb": "START TRANSACTION READ ONLY",
        "tidb": "START TRANSACTION READ ONLY",
        "oracle": "SET TRANSACTION READ ONLY",
        "dm": "SET TRANSACTION READ ONLY",
        "clickhouse": "SET readonly = 1",
    }

    # 需要显式 SQL 对称恢复读写状态的会话/连接级方言指令
    _RESET_READWRITE_COMMANDS: ClassVar[dict[str, str]] = {
        "sqlite": "PRAGMA query_only = OFF",
    }

    # 只读模式不可在同一会话内回退的方言（例如 ClickHouse 在 readonly=1 下执行 SET readonly=0 必报 Code 164），
    # 退出只读查询时直接销毁物理连接以防污染连接池
    _INVALIDATE_AFTER_READONLY_DIALECTS: ClassVar[frozenset[str]] = frozenset({
        "clickhouse",
    })

    @classmethod
    def get_readonly_sql(cls, dialect: str) -> str | None:
        """根据方言名称获取原生只读会话 SQL 指令.

        @param dialect: 数据库方言标识（如 postgresql, mysql, sqlite 等）
        @return: 对应的原生只读会话指令，若无直接映射则返回 None
        """
        base_dialect = dialect.lower().split("+")[0]
        return cls._READONLY_COMMANDS.get(base_dialect)

    @classmethod
    def get_reset_sql(cls, dialect: str) -> str | None:
        """根据方言名称获取退出只读后需对称执行的读写恢复 SQL 指令.

        事务级方言（PostgreSQL、MySQL、Oracle 等）随回滚自动解除只读，无需额外 SQL，返回 None。

        @param dialect: 数据库方言标识
        @return: 对应的读写恢复指令，无需显式恢复则返回 None
        """
        base_dialect = dialect.lower().split("+")[0]
        return cls._RESET_READWRITE_COMMANDS.get(base_dialect)

    @classmethod
    def should_invalidate_on_release(cls, dialect: str) -> bool:
        """判断方言在应用只读状态后是否必须通过销毁物理连接避免污染连接池.

        @param dialect: 数据库方言标识
        @return: True 表示释放时需调用 conn.invalidate()，False 表示可安全复用
        """
        base_dialect = dialect.lower().split("+")[0]
        return base_dialect in cls._INVALIDATE_AFTER_READONLY_DIALECTS

    @classmethod
    def restore_readwrite(cls, conn: Connection, dialect: str) -> None:
        """在只读查询结束时恢复连接读写状态，或销毁不可逆/异常的物理连接以防污染连接池.

        @param conn: 活跃 SQLAlchemy 数据库连接
        @param dialect: 数据库方言标识
        """
        if conn.closed or conn.invalidated:
            return

        if cls.should_invalidate_on_release(dialect):
            conn.invalidate()
            return

        reset_sql = cls.get_reset_sql(dialect)
        if not reset_sql:
            return

        try:
            # 先回滚可能因查询报错而中断的当前事务，确保连接级复位语句可靠执行
            conn.rollback()
            conn.execute(text(reset_sql))
            conn.commit()
        except SQLAlchemyError as exc:
            logger.warning(
                "数据库方言 '%s' 恢复读写会话状态 ('%s') 失败，已销毁物理连接防止污染连接池: %s",
                dialect,
                reset_sql,
                exc,
            )
            conn.invalidate()

    @classmethod
    def apply_readonly(
        cls,
        conn: Connection,
        dialect: str,
        audit: AuditLogger | None = None,
    ) -> bool:
        """在活跃数据库连接上应用只读会话声明，异常时优雅降级并记录审计流水.

        @param conn: 活跃 SQLAlchemy 数据库连接
        @param dialect: 数据库方言标识
        @param audit: 独立审计记录器实例（可选，缺省时使用全局单例）
        @return: 是否成功应用底层只读会话约束
        """
        sql = cls.get_readonly_sql(dialect)
        if not sql:
            # 未知方言尝试标准通用指令
            sql = "SET TRANSACTION READ ONLY"

        try:
            conn.execute(text(sql))
            return True
        except SQLAlchemyError as exc:
            logger.warning(
                "数据库方言 '%s' 执行只读会话声明 ('%s') 失败，已优雅降级并依赖 AST 语法守卫防御: %s",
                dialect,
                sql,
                exc,
            )
            active_audit = audit or audit_logger
            try:
                active_audit.record(
                    operation="readonly_session_fallback",
                    db=dialect,
                    statements=[sql],
                    status="FAILED",
                    error=f"只读会话声明失败降级: {exc}",
                )
            except (OSError, RuntimeError, ValueError) as audit_exc:
                logger.warning("记录只读降级审计日志时发生异常: %s", audit_exc)
            return False


class DialectRegistry:
    """方言与驱动关系注册表，负责驱动缺失检测与安装指引生成.

    @author Ateng
    @since 2026-10-04
    """

    # 已知方言及其对应的 uv 可选依赖名和驱动包名
    _KNOWN_DIALECTS: ClassVar[dict[str, dict[str, str]]] = {
        "oracle": {
            "extra": "oracle",
            "package": "oracledb",
        },
        "mssql": {
            "extra": "mssql",
            "package": "pyodbc",
        },
        "clickhouse": {
            "extra": "clickhouse",
            "package": "clickhouse-connect",
        },
        "postgresql": {
            "extra": "postgres",
            "package": "psycopg[binary]",
        },
        "postgres": {
            "extra": "postgres",
            "package": "psycopg[binary]",
        },
        "mysql": {
            "extra": "mysql",
            "package": "pymysql",
        },
        "mariadb": {
            "extra": "mysql",
            "package": "pymysql",
        },
    }

    @classmethod
    def parse_dialect_and_driver(cls, url_or_dialect: str) -> tuple[str, str | None]:
        """从连接串或方言字符串中解析方言名称与驱动名称.

        @param url_or_dialect: 数据库 URL 字符串或方言 Scheme
        @return: (dialect_name, driver_name) 二元组
        """
        if "://" in url_or_dialect:
            try:
                parsed_url = make_url(url_or_dialect)
                driver_name = parsed_url.get_driver_name()
                parts = parsed_url.drivername.split("+", 1)
                dialect_name = parts[0]
                driver = parts[1] if len(parts) > 1 else driver_name
                return dialect_name, driver
            except (ArgumentError, ValueError):
                scheme = url_or_dialect.split("://", 1)[0]
                parts = scheme.split("+", 1)
                return parts[0], parts[1] if len(parts) > 1 else None
        else:
            parts = url_or_dialect.split("+", 1)
            return parts[0], parts[1] if len(parts) > 1 else None

    @classmethod
    def get_install_hint(cls, url_or_dialect: str) -> str:
        """生成友好的缺失驱动安装指引信息.

        @param url_or_dialect: 数据库 URL 字符串或方言标识
        @return: 结构化安装提示字符串
        """
        dialect_name, driver_name = cls.parse_dialect_and_driver(url_or_dialect)
        known_info = cls._KNOWN_DIALECTS.get(dialect_name.lower())

        if known_info:
            extra = known_info["extra"]
            pkg = known_info["package"]
            return (
                f"缺少数据库驱动支持: 方言 '{dialect_name}' (驱动: '{driver_name or pkg}') 尚未安装。\n"
                f"推荐执行以下命令安装可选依赖：\n"
                f"  uv pip install \"atengk-mcp-server-rdbms[{extra}]\"\n"
                f"或者直接安装驱动包：\n"
                f"  uv pip install {pkg}\n"
                f"如果使用 uvx 运行，可通过 --with 挂载：\n"
                f"  uvx --with {pkg} atengk-mcp-server-rdbms ..."
            )

        return (
            f"缺少数据库驱动支持: 未找到方言或驱动 '{dialect_name}'。\n"
            f"如果这是自定义或专有数据库驱动，请先安装该驱动包：\n"
            f"  uv pip install <驱动包>\n"
            f"如果使用 uvx 运行，可通过 --with 挂载：\n"
            f"  uvx --with <驱动包> atengk-mcp-server-rdbms ..."
        )

    @classmethod
    def intercept(cls, url: str, exc: Exception) -> None:
        """拦截底层的模块缺失异常，直接抛出携带友好指引的 DriverMissingError.

        @param url: 数据库连接串
        @param exc: 原始异常（如 NoSuchModuleError 或 ModuleNotFoundError）
        @throws DriverMissingError: 携带结构化安装指引的自定义异常
        """
        dialect_name, driver_name = cls.parse_dialect_and_driver(url)
        hint = cls.get_install_hint(url)
        err = DriverMissingError(hint, dialect=dialect_name, driver=driver_name)
        err.__cause__ = exc
        raise err

    @classmethod
    def get_explain_prefix(cls, dialect: str) -> str:
        """根据数据库方言返回对应的 EXPLAIN 前缀语法.

        @param dialect: 数据库方言标识
        @return: 对应的 EXPLAIN 语句前缀
        """
        lower = dialect.lower()
        if lower == "sqlite":
            return "EXPLAIN QUERY PLAN"
        if lower == "oracle":
            return "EXPLAIN PLAN FOR"
        return "EXPLAIN"
