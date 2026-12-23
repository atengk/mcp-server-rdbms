"""
mcp-server-rdbms: 数据增删改 (DML) 原子事务执行、演练预估、行数熔断与写权限门禁工具.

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
from atengk_mcp_server_rdbms.core.env import (
    DEFAULT_TIMEOUT_SECONDS,
    get_slow_query_threshold_ms,
)
from atengk_mcp_server_rdbms.core.exceptions import (
    AffectedRowsLimitExceededError,
    ConnectionNotFoundError,
    DriverMissingError,
    QueryTimeoutError,
    SecurityViolationError,
)
from atengk_mcp_server_rdbms.core.guard import ASTGuard
from atengk_mcp_server_rdbms.models.audit import AuditEvent
from atengk_mcp_server_rdbms.models.dml import DmlResult


def _execute_dml_sync(
    engine: Engine,
    statements: list[str],
    *,
    dry_run: bool = False,
    max_affected_rows: int = 1000,
    timeout_seconds: float | None = None,
    cancelled_event: threading.Event | None = None,
) -> tuple[int, bool]:
    """在单个数据库原子事务块中执行 DML 语句列表，支持演练回滚、行数熔断与双层超时.

    @param engine: 目标 SQLAlchemy 引擎
    @param statements: 经 AST 验证的 DML 语句列表
    @param dry_run: 是否演练模式（执行校验后无条件回滚）
    @param max_affected_rows: 最大允许累计影响行数（<=0 表示不限制）
    @param timeout_seconds: 原生语句超时秒数（可选）
    @param cancelled_event: 外层超时取消信号
    @return: (累计受影响行数, 是否存在驱动未上报精确行数 rowcount < 0)
    """
    dialect_name = engine.dialect.name
    total_rows = 0
    has_unknown_rowcount = False

    with engine.connect() as conn:
        trans = conn.begin()
        timeout_handle = (
            DialectTimeoutAdapter.apply_timeout(
                conn, dialect_name, timeout_seconds, is_read_only=False
            )
            if timeout_seconds is not None and timeout_seconds > 0
            else None
        )
        try:
            for stmt in statements:
                if cancelled_event is not None and cancelled_event.is_set():
                    trans.rollback()
                    DialectTimeoutAdapter.safe_invalidate(conn)
                    raise QueryTimeoutError("DML 执行前检测到外层超时取消信号，已终止并回滚。")
                res = conn.execute(text(stmt))
                if res.rowcount is None or res.rowcount < 0:
                    has_unknown_rowcount = True
                elif res.rowcount > 0:
                    total_rows += res.rowcount
                # 单步即刻校验熔断阈值，超限时立即回滚而不继续执行后续批量语句
                if max_affected_rows > 0 and total_rows > max_affected_rows and not dry_run:
                    trans.rollback()
                    raise AffectedRowsLimitExceededError(total_rows, max_affected_rows)

            if cancelled_event is not None and cancelled_event.is_set():
                trans.rollback()
                DialectTimeoutAdapter.safe_invalidate(conn)
                raise QueryTimeoutError("DML 提交前检测到外层超时取消信号，已强制回滚杜绝幽灵提交。")

            if dry_run:
                trans.rollback()
            else:
                trans.commit()
            return total_rows, has_unknown_rowcount
        except AffectedRowsLimitExceededError:
            raise
        except SQLAlchemyError as exc:
            if trans.is_active:
                trans.rollback()
            if DialectTimeoutAdapter.is_timeout_exception(exc):
                DialectTimeoutAdapter.safe_invalidate(conn)
                raise QueryTimeoutError(str(exc)) from exc
            raise
        except Exception:
            if trans.is_active:
                trans.rollback()
            raise
        finally:
            if cancelled_event is not None and cancelled_event.is_set():
                DialectTimeoutAdapter.restore_timeout(conn, timeout_handle)
                DialectTimeoutAdapter.safe_invalidate(conn)
            else:
                DialectTimeoutAdapter.restore_timeout(conn, timeout_handle)


def register_dml_tools(
    server: MCPServer,
    registry: ConnectionRegistry,
    allow_dml: bool = False,
    audit: AuditLogger | None = None,
    slow_query_threshold_ms: float | None = None,
    max_affected_rows: int | None = None,
    default_timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """向 FastMCP 服务注册 sql_dml 工具.

    @param server: FastMCP 服务实例
    @param registry: 数据库连接注册表
    @param allow_dml: 是否允许执行 DML 操作（默认 False）
    @param audit: 独立审计流水记录器
    @param slow_query_threshold_ms: 慢操作判定基准阈值（毫秒），缺省时由环境变量推导
    @param max_affected_rows: 可选覆盖最大允许影响行数（None 时从 registry/连接配置获取）
    @param default_timeout: DML 默认超时秒数（默认 30.0，上限 120.0）
    """
    active_audit = audit or audit_logger

    @server.tool(
        name="sql_dml",
        description=(
            "在单一数据库原子事务中执行单条或批量数据增删改 (DML) 操作。支持多数据库路由（通过 db 参数指定目标数据库连接别名，缺省时路由至默认库）。"
            "受 --allow-dml 权限门禁与连接只读策略保护，任何单步失败或超出服务端最大影响行数上限均全量自动回滚，"
            "并在 AST 语法树层强制拦截无 WHERE / 恒真条件的 UPDATE 与 DELETE、高危副作用函数及越权表访问。"
            "支持传入 dry_run=True 在事务内试跑测算精确影响行数并无条件回滚。"
        ),
    )
    async def sql_dml(
        sql: str | list[str],
        db: str | None = None,
        dry_run: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """执行数据增删改 (DML) 原子事务或演练预估.

        @param sql: 单条 SQL 或批量 SQL 语句列表
        @param db: 目标数据库连接别名，缺省时使用默认连接
        @param dry_run: 是否开启变更演练模式（默认 False；开启后在事务内执行并无条件回滚，仍受 --allow-dml 与非只读门禁约束）
        @param timeout: 执行超时阈值（秒），缺省使用服务端默认超时，最大 120 秒
        @return: 包含 success、statements_executed、rows_affected、duration_ms、db、warning、message、dry_run、committed 的结果字典
        @throws ToolError: 只读保护拦截、安全校验失败、超限熔断或执行回滚时抛出
        """
        raw_timeout = default_timeout if timeout is None else timeout
        timeout_seconds = max(0.001, min(raw_timeout, 120.0))
        start_time = time.perf_counter()
        raw_stmts = [sql] if isinstance(sql, str) else sql
        target_db = db or registry.default_alias or "default"

        # 1. 默认只读模式保护门禁检查（遵循 ADR-0003 与 ADR-0032，dry_run 亦不放行）
        if not allow_dml:
            duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
            error_msg = (
                "只读模式保护：当前服务未开启数据修改权限。若需执行数据增删改 (DML)，"
                "请在启动服务时显式传入 --allow-dml 参数。"
            )
            event = AuditEvent(
                operation="sql_dml",
                db=target_db,
                statements=raw_stmts,
                status="FAILED",
                duration_ms=duration_ms,
                error=error_msg,
                dry_run=dry_run,
            )
            await active_audit.record_async(event)
            raise ToolError(error_msg)

        safe_stmts: list[str] = raw_stmts
        cancelled_event = threading.Event()

        try:
            # 2. 目标数据库连接独立只读策略检查（置于 try 内，确保未知连接别名也被规范包装并落盘审计）
            if registry.is_read_only(db):
                error_msg = (
                    f"连接只读保护：目标数据库连接 '{target_db}' 处于配置的只读保护状态 (read_only=True)，"
                    "禁止执行增删改 (DML) 操作。"
                )
                raise SecurityViolationError(error_msg)

            # 3. 获取数据库引擎、表级访问策略与变更行数熔断上限
            engine = registry.get_engine(db)
            policy = registry.get_effective_policy(db)
            default_schema = await anyio.to_thread.run_sync(
                lambda: ConnectionRegistry.resolve_default_schema(engine, policy=policy)
            )
            effective_max_affected = (
                max_affected_rows
                if max_affected_rows is not None
                else registry.get_effective_max_affected_rows(db)
            )

            # 4. AST 安全守卫校验（WHERE 护栏 + 副作用函数矩阵 + 表级访问策略）
            safe_stmts = ASTGuard.validate_dml_statements(
                sql,
                dialect=engine.dialect.name,
                policy=policy,
                default_schema=default_schema,
            )

            # 5. 线程池异步卸载执行原子事务（带双层超时、演练回滚与影响行数熔断）
            try:
                with anyio.fail_after(timeout_seconds):
                    rows_affected, has_unknown_rowcount = await anyio.to_thread.run_sync(
                        lambda: _execute_dml_sync(
                            engine,
                            safe_stmts,
                            dry_run=dry_run,
                            max_affected_rows=effective_max_affected,
                            timeout_seconds=timeout_seconds,
                            cancelled_event=cancelled_event,
                        ),
                        abandon_on_cancel=True,
                    )
            except (TimeoutError, QueryTimeoutError) as exc:
                cancelled_event.set()
                raise ToolError(
                    f"DML 原子事务执行超时（已超过 {timeout_seconds} 秒限制），已触发双层熔断并回滚。"
                ) from exc

            duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)

            # 6. 慢变更、影响行数与未知 rowcount 自愈分析
            warnings: list[str] = []
            slow_threshold_ms = (
                slow_query_threshold_ms
                if slow_query_threshold_ms is not None
                else get_slow_query_threshold_ms()
            )
            if duration_ms >= slow_threshold_ms:
                warnings.append(
                    f"当前变更耗时较长 ({duration_ms} ms)，建议检查 WHERE 索引命中情况。"
                )
            if dry_run and effective_max_affected > 0 and rows_affected > effective_max_affected:
                warnings.append(
                    f"演练预估影响行数 ({rows_affected} 行) 已超过服务端熔断上限 ({effective_max_affected} 行)，"
                    "正式提交将会触发自动回滚，请缩小 WHERE 过滤范围或分批次执行。"
                )
            elif rows_affected > 1000:
                warnings.append(
                    f"当前变更影响行数较大 ({rows_affected} 行)，建议评估分批次提交以降低锁持有时间。"
                )
            if has_unknown_rowcount:
                warnings.append(
                    "目标数据库驱动返回未知受影响行数 (rowcount=-1)，已按 0 计入统计且未触发行数熔断，请结合只读查询二次核对。"
                )
            warning_msg = "\n".join(warnings) if warnings else None

            # 7. 成功审计日志落盘（异步卸载）
            success_event = AuditEvent(
                operation="sql_dml",
                db=target_db,
                statements=safe_stmts,
                status="SUCCESS",
                rows_affected=rows_affected,
                duration_ms=duration_ms,
                dry_run=dry_run,
            )
            await active_audit.record_async(success_event)

            msg = (
                f"演练模式 (dry_run) 执行完成并已自动回滚，未修改持久化数据；共预演 {len(safe_stmts)} 条语句，预计影响 {rows_affected} 行。"
                if dry_run
                else f"原子事务执行成功，共执行 {len(safe_stmts)} 条语句，累计影响 {rows_affected} 行。"
            )

            return DmlResult(
                success=True,
                statements_executed=len(safe_stmts),
                rows_affected=rows_affected,
                duration_ms=duration_ms,
                db=target_db,
                warning=warning_msg,
                message=msg,
                dry_run=dry_run,
                committed=not dry_run,
            ).to_dict()

        except Exception as exc:
            duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
            failed_rows = (
                exc.rows_affected if isinstance(exc, AffectedRowsLimitExceededError) else 0
            )
            failed_event = AuditEvent(
                operation="sql_dml",
                db=target_db,
                statements=safe_stmts,
                status="FAILED",
                rows_affected=failed_rows,
                duration_ms=duration_ms,
                error=str(exc),
                dry_run=dry_run,
            )
            await active_audit.record_async(failed_event)

            if isinstance(
                exc,
                (
                    SecurityViolationError,
                    AffectedRowsLimitExceededError,
                    DriverMissingError,
                    ConnectionNotFoundError,
                ),
            ):
                raise ToolError(str(exc)) from exc
            if isinstance(exc, SQLAlchemyError):
                clean_err = registry.sanitize_error_for_db(str(exc), db)
                raise ToolError(f"DML 原子事务执行失败，已自动全量回滚: {clean_err}") from exc
            raise
