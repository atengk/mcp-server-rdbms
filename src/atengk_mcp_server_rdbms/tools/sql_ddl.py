"""
mcp-server-rdbms: 表结构定义变更 (DDL) 安全执行、双层超时与权限门禁工具.

@author Ateng
@since 2026-10-04
"""

import threading
import time
from typing import Any

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from atengk_mcp_server_rdbms.core.audit import AuditLogger, audit_logger
from atengk_mcp_server_rdbms.core.connection import ConnectionRegistry
from atengk_mcp_server_rdbms.core.dialect import DialectTimeoutAdapter
from atengk_mcp_server_rdbms.core.env import get_slow_query_threshold_ms
from atengk_mcp_server_rdbms.core.exceptions import (
    ConnectionNotFoundError,
    DriverMissingError,
    QueryTimeoutError,
    SecurityViolationError,
)
from atengk_mcp_server_rdbms.core.guard import ASTGuard
from atengk_mcp_server_rdbms.models.audit import AuditEvent
from atengk_mcp_server_rdbms.models.ddl import DdlResult

DEFAULT_DDL_TIMEOUT_SECONDS: float = 60.0
MAX_DDL_TIMEOUT_SECONDS: float = 300.0


def _execute_ddl_sync(
    engine: Engine,
    statement: str,
    *,
    timeout_seconds: float | None = None,
    cancelled_event: threading.Event | None = None,
) -> None:
    """同步执行 DDL 语句并提交变更（带数据库原生语句超时护栏）.

    @param engine: 目标 SQLAlchemy 引擎
    @param statement: 经 AST 验证的 DDL 语句
    @param timeout_seconds: 原生语句超时秒数（可选）
    @param cancelled_event: 外层超时取消信号
    """
    dialect_name = engine.dialect.name
    with engine.connect() as conn:
        timeout_handle = (
            DialectTimeoutAdapter.apply_timeout(
                conn, dialect_name, timeout_seconds, is_read_only=False
            )
            if timeout_seconds is not None and timeout_seconds > 0
            else None
        )
        try:
            if cancelled_event is not None and cancelled_event.is_set():
                DialectTimeoutAdapter.safe_invalidate(conn)
                raise QueryTimeoutError("DDL 执行前检测到外层超时取消信号，已终止执行。")
            conn.execute(text(statement))
            if cancelled_event is not None and cancelled_event.is_set():
                conn.rollback()
                DialectTimeoutAdapter.safe_invalidate(conn)
                raise QueryTimeoutError("DDL 提交前检测到外层超时取消信号，已尝试回滚杜绝幽灵提交。")
            conn.commit()
        except SQLAlchemyError as exc:
            if DialectTimeoutAdapter.is_timeout_exception(exc):
                DialectTimeoutAdapter.safe_invalidate(conn)
                raise QueryTimeoutError(str(exc)) from exc
            raise
        finally:
            if cancelled_event is not None and cancelled_event.is_set():
                DialectTimeoutAdapter.restore_timeout(conn, timeout_handle)
                DialectTimeoutAdapter.safe_invalidate(conn)
            else:
                DialectTimeoutAdapter.restore_timeout(conn, timeout_handle)


def register_ddl_tools(
    server: MCPServer,
    registry: ConnectionRegistry,
    allow_ddl: bool = False,
    audit: AuditLogger | None = None,
    slow_query_threshold_ms: float | None = None,
    default_timeout: float = DEFAULT_DDL_TIMEOUT_SECONDS,
) -> None:
    """向 FastMCP 服务注册 sql_ddl 工具.

    @param server: FastMCP 服务实例
    @param registry: 数据库连接注册表
    @param allow_ddl: 是否允许执行 DDL 操作（默认 False）
    @param audit: 独立审计流水记录器
    @param slow_query_threshold_ms: 慢操作判定基准阈值（毫秒），缺省时由环境变量推导
    @param default_timeout: DDL 默认超时秒数（默认 60.0，上限 300.0）
    """
    active_audit = audit or audit_logger

    @server.tool(
        name="sql_ddl",
        description=(
            "执行表结构定义变更 (DDL)，包含建表、改表、删表与表截断。支持多数据库路由（通过 db 参数指定目标数据库连接别名，缺省时路由至默认库）。"
            "受 --allow-ddl 权限门禁、confirm=True 显式确认、连接只读策略、表级访问策略及双层超时熔断多重保护，并全量落盘独立审计流水。"
        ),
    )
    async def sql_ddl(
        sql: str,
        confirm: bool = False,
        db: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """执行表结构定义变更 (DDL).

        @param sql: 单条 DDL 语句（如 CREATE TABLE, ALTER TABLE, DROP TABLE）
        @param confirm: 破坏性操作显式二次确认（必须为 True 才能执行）
        @param db: 目标数据库连接别名，缺省时使用默认连接
        @param timeout: DDL 执行超时阈值（秒），默认 60 秒，最大 300 秒
        @return: 包含 success、statement、duration_ms、db、warning、message 的结果字典
        @throws ToolError: 只读保护拦截、未二次确认、安全校验失败、超时或执行报错时抛出
        """
        raw_timeout = default_timeout if timeout is None else timeout
        timeout_seconds = max(0.001, min(raw_timeout, MAX_DDL_TIMEOUT_SECONDS))
        start_time = time.perf_counter()
        target_db = db or registry.default_alias or "default"

        # 1. 默认权限门禁检查
        if not allow_ddl:
            duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
            error_msg = (
                "只读模式保护：当前服务未开启结构定义变更权限。若需执行建表、改表或删表 (DDL)，"
                "请在启动服务时显式传入 --allow-ddl 参数。"
            )
            event = AuditEvent(
                operation="sql_ddl",
                db=target_db,
                statements=[sql],
                status="FAILED",
                duration_ms=duration_ms,
                error=error_msg,
            )
            await active_audit.record_async(event)
            raise ToolError(error_msg)

        # 2. 显式破坏性操作二次确认保护
        if not confirm:
            duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
            error_msg = (
                "二次确认保护：执行结构定义变更 (DDL) 具有不可逆破坏性，"
                "请显式传入 confirm=True 以确认执行。"
            )
            event = AuditEvent(
                operation="sql_ddl",
                db=target_db,
                statements=[sql],
                status="FAILED",
                duration_ms=duration_ms,
                error=error_msg,
            )
            await active_audit.record_async(event)
            raise ToolError(error_msg)

        safe_sql: str = sql
        cancelled_event = threading.Event()

        try:
            # 3. 目标数据库连接独立只读策略检查（置于 try 内，保证未知别名被规范包装审计）
            if registry.is_read_only(db):
                error_msg = (
                    f"连接只读保护：目标数据库连接 '{target_db}' 处于配置的只读保护状态 (read_only=True)，"
                    "禁止执行结构定义变更 (DDL) 操作。"
                )
                raise SecurityViolationError(error_msg)

            # 4. 获取数据库引擎、表级访问策略与默认 Schema
            engine = registry.get_engine(db)
            policy = registry.get_effective_policy(db)
            default_schema = await anyio.to_thread.run_sync(
                lambda: ConnectionRegistry.resolve_default_schema(engine, policy=policy)
            )

            # 5. AST 语法树安全校验（纯 DDL + 副作用函数矩阵 + 表级访问策略）
            safe_sql = ASTGuard.validate_ddl_statement(
                sql,
                dialect=engine.dialect.name,
                policy=policy,
                default_schema=default_schema,
            )

            # 6. 线程池异步卸载执行 DDL 语句（带双层超时熔断）
            try:
                with anyio.fail_after(timeout_seconds):
                    await anyio.to_thread.run_sync(
                        lambda: _execute_ddl_sync(
                            engine,
                            safe_sql,
                            timeout_seconds=timeout_seconds,
                            cancelled_event=cancelled_event,
                        ),
                        abandon_on_cancel=True,
                    )
            except (TimeoutError, QueryTimeoutError) as exc:
                cancelled_event.set()
                raise ToolError(
                    f"DDL 结构定义变更执行超时（已超过 {timeout_seconds} 秒限制），已触发双层熔断保护。"
                ) from exc

            duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)

            # 7. 慢操作自愈预警分析
            warnings: list[str] = []
            slow_threshold_ms = (
                slow_query_threshold_ms
                if slow_query_threshold_ms is not None
                else get_slow_query_threshold_ms()
            )
            if duration_ms >= slow_threshold_ms:
                warnings.append(
                    f"当前结构变更耗时较长 ({duration_ms} ms)，请留意潜在的长事务锁表风险。"
                )
            warning_msg = "\n".join(warnings) if warnings else None

            # 8. 成功审计日志落盘
            success_event = AuditEvent(
                operation="sql_ddl",
                db=target_db,
                statements=[safe_sql],
                status="SUCCESS",
                rows_affected=0,
                duration_ms=duration_ms,
            )
            await active_audit.record_async(success_event)

            return DdlResult(
                success=True,
                statement=safe_sql,
                duration_ms=duration_ms,
                db=target_db,
                warning=warning_msg,
                message="DDL 结构定义变更执行成功。",
            ).to_dict()

        except Exception as exc:
            duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
            failed_event = AuditEvent(
                operation="sql_ddl",
                db=target_db,
                statements=[safe_sql],
                status="FAILED",
                rows_affected=0,
                duration_ms=duration_ms,
                error=str(exc),
            )
            await active_audit.record_async(failed_event)

            if isinstance(exc, (SecurityViolationError, DriverMissingError, ConnectionNotFoundError)):
                raise ToolError(str(exc)) from exc
            if isinstance(exc, SQLAlchemyError):
                clean_err = registry.sanitize_error_for_db(str(exc), db)
                raise ToolError(f"DDL 结构定义变更执行失败: {clean_err}") from exc
            raise
