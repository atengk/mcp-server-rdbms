"""
mcp-server-rdbms: 只读 SQL 查询执行、多格式结果集与双层超时熔断工具.

@author Ateng
@since 2026-10-04
"""

import json
import threading
import time
from typing import Any, Literal

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from atengk_mcp_server_rdbms.core.audit import AuditLogger, audit_logger
from atengk_mcp_server_rdbms.core.connection import ConnectionRegistry
from atengk_mcp_server_rdbms.core.dialect import (
    DialectReadOnlyAdapter,
    DialectRegistry,
    DialectTimeoutAdapter,
)
from atengk_mcp_server_rdbms.core.env import (
    DEFAULT_MAX_ROWS,
    DEFAULT_TIMEOUT_SECONDS,
    get_max_text_length,
    get_slow_query_threshold_ms,
)
from atengk_mcp_server_rdbms.core.exceptions import (
    ConnectionNotFoundError,
    DriverMissingError,
    QueryTimeoutError,
    SecurityViolationError,
)
from atengk_mcp_server_rdbms.core.guard import ASTGuard
from atengk_mcp_server_rdbms.core.masker import DynamicDataMasker
from atengk_mcp_server_rdbms.core.serializer import SafeSerializer
from atengk_mcp_server_rdbms.models.query import QueryResult


def _execute_readonly_sql_sync(
    engine: Engine,
    safe_sql: str,
    *,
    timeout_seconds: float | None = None,
    max_fetch: int | None = None,
    audit: AuditLogger | None = None,
    cancelled_event: threading.Event | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """在工作线程池中同步应用只读会话与原生语句超时并执行 SQL 语句.

    @param engine: 目标 SQLAlchemy 引擎
    @param safe_sql: 经 AST 校验的安全 SQL
    @param timeout_seconds: 原生语句超时秒数（可选）
    @param max_fetch: 物理最多拉取行数（使用 fetchmany 防止 OOM）
    @param audit: 独立审计记录器实例（透传给只读会话降级审计）
    @param cancelled_event: 外层超时取消信号，触发后在清理阶段销毁物理连接
    @return: (列名列表, 行字典列表)
    """
    dialect_name = engine.dialect.name
    timeout_before_readonly = DialectReadOnlyAdapter.should_invalidate_on_release(dialect_name)
    with engine.connect() as conn:
        if timeout_before_readonly:
            # 针对 ClickHouse 等只读后禁止任何 SET 的方言，先设置超时再开启只读（避免 Code 164）
            timeout_handle = (
                DialectTimeoutAdapter.apply_timeout(
                    conn, dialect_name, timeout_seconds, is_read_only=True
                )
                if timeout_seconds is not None and timeout_seconds > 0
                else None
            )
            readonly_applied = DialectReadOnlyAdapter.apply_readonly(
                conn, dialect_name, audit=audit
            )
        else:
            readonly_applied = DialectReadOnlyAdapter.apply_readonly(
                conn, dialect_name, audit=audit
            )
            timeout_handle = (
                DialectTimeoutAdapter.apply_timeout(
                    conn, dialect_name, timeout_seconds, is_read_only=True
                )
                if timeout_seconds is not None and timeout_seconds > 0
                else None
            )
        try:
            result = conn.execute(text(safe_sql))
            if not result.returns_rows:
                return [], []
            cols = list(result.keys())
            raw_rows = (
                result.fetchmany(max_fetch)
                if max_fetch is not None and max_fetch > 0
                else result.fetchall()
            )
            rows = [dict(row._mapping) for row in raw_rows]
            return cols, rows
        except SQLAlchemyError as exc:
            if DialectTimeoutAdapter.is_timeout_exception(exc):
                DialectTimeoutAdapter.safe_invalidate(conn)
                raise QueryTimeoutError(str(exc)) from exc
            raise
        finally:
            if cancelled_event is not None and cancelled_event.is_set():
                DialectTimeoutAdapter.restore_timeout(conn, timeout_handle)
                DialectTimeoutAdapter.safe_invalidate(conn)
            elif timeout_before_readonly:
                if readonly_applied:
                    DialectReadOnlyAdapter.restore_readwrite(conn, dialect_name)
                DialectTimeoutAdapter.restore_timeout(conn, timeout_handle)
            else:
                DialectTimeoutAdapter.restore_timeout(conn, timeout_handle)
                if readonly_applied:
                    DialectReadOnlyAdapter.restore_readwrite(conn, dialect_name)


def _execute_query_sync(
    engine: Engine,
    safe_sql: str,
    timeout_seconds: float | None = None,
    max_fetch: int | None = None,
    audit: AuditLogger | None = None,
    cancelled_event: threading.Event | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """在工作线程池中同步执行只读 SQL 查询.

    @param engine: 目标 SQLAlchemy 引擎
    @param safe_sql: 经 AST 语法校验重写后的安全 SQL
    @param timeout_seconds: 原生语句超时秒数（可选）
    @param max_fetch: 物理拉取行数上限（可选）
    @param audit: 审计记录器实例
    @param cancelled_event: 外层超时取消信号
    @return: (列名列表, 行字典列表)
    """
    return _execute_readonly_sql_sync(
        engine,
        safe_sql,
        timeout_seconds=timeout_seconds,
        max_fetch=max_fetch,
        audit=audit,
        cancelled_event=cancelled_event,
    )


def _execute_explain_sync(
    engine: Engine,
    safe_sql: str,
    timeout_seconds: float | None = None,
    audit: AuditLogger | None = None,
    cancelled_event: threading.Event | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """在工作线程池中同步获取 SQL 执行计划.

    @param engine: 目标 SQLAlchemy 引擎
    @param safe_sql: 经 AST 纯只读校验的安全 SQL
    @param timeout_seconds: 原生语句超时秒数（可选）
    @param audit: 审计记录器实例
    @param cancelled_event: 外层超时取消信号
    @return: (列名列表, 执行计划行字典列表)
    """
    prefix = DialectRegistry.get_explain_prefix(engine.dialect.name)
    explain_sql = f"{prefix} {safe_sql}"
    return _execute_readonly_sql_sync(
        engine,
        explain_sql,
        timeout_seconds=timeout_seconds,
        max_fetch=None,
        audit=audit,
        cancelled_event=cancelled_event,
    )


def register_query_tools(
    server: MCPServer,
    registry: ConnectionRegistry,
    audit: AuditLogger | None = None,
    slow_query_threshold_ms: float | None = None,
    strict_functions: bool = False,
    max_text_length: int | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    default_timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """向 FastMCP 服务注册 sql_query 工具.

    @param server: FastMCP 服务实例
    @param registry: 数据库连接注册表
    @param audit: 独立审计流水记录器
    @param slow_query_threshold_ms: 慢查询判定基准阈值（毫秒），缺省时由环境变量推导
    @param strict_functions: 是否启用严格纯函数白名单模式（默认 False）
    @param max_text_length: 单字段长文本最大截断字符数，缺省时由环境变量推导（<=0 关闭截断）
    @param max_rows: 服务端查询行集硬上限（默认 1000）
    @param default_timeout: 查询默认超时秒数（默认 30.0）
    """
    active_audit = audit or audit_logger
    default_max_text_length = (
        max_text_length
        if max_text_length is not None
        else get_max_text_length()
    )
    hard_max_rows = max(1, max_rows)

    @server.tool(
        name="sql_query",
        description=(
            "安全执行只读 SQL 查询或获取执行计划。支持多数据库路由（通过 db 参数指定目标数据库连接别名，缺省时路由至默认库）。"
            "在初次探索未知业务表时，强烈建议显式指定 limit=3~5 获取结构样本；未显式指定 limit 时系统底层将安全截断至 100 行，"
            f"并受服务端最大行数硬上限 ({hard_max_rows} 行) 保护。支持 json、markdown 表格与 csv 格式输出，"
            "具备 AST 校验、表级访问策略、动态数据脱敏及双层慢查询超时熔断防护；支持 explain=True 获取执行计划分析慢查询。"
        ),
    )
    async def sql_query(
        sql: str,
        explain: bool = False,
        format: Literal["json", "markdown", "csv"] = "json",
        limit: int = 100,
        timeout: float | None = None,
        db: str | None = None,
    ) -> dict[str, Any]:
        """安全执行只读数据查询或执行计划分析.

        @param sql: 待执行的 SQL 查询语句
        @param explain: 是否以执行计划模式运行（默认 False），开启时不注入 LIMIT 且拦截头部 ANALYZE/EXECUTE 危险修饰符
        @param format: 结果集渲染格式（json / markdown / csv），默认 json
        @param limit: 缺省 LIMIT 时的安全截断行数，默认 100（仅在 explain=False 时生效，受服务端硬上限约束）
        @param timeout: 查询超时阈值（秒），缺省使用服务端默认超时，最大 120 秒
        @param db: 目标数据库连接别名，缺省时使用默认连接
        @return: 包含 row_count、format、data、columns、truncated、duration_ms、db、data_bytes、warning、masked_columns 的结果字典
        @throws ToolError: 安全违规、超时熔断或执行异常时抛出
        """
        raw_timeout = default_timeout if timeout is None else timeout
        timeout_seconds = max(0.001, min(raw_timeout, 120.0))
        start_time = time.perf_counter()
        target_db = db or registry.default_alias or "default"

        try:
            # 1. 获取数据库引擎、方言、表级访问策略与默认 Schema
            engine = registry.get_engine(db)
            policy = registry.get_effective_policy(db)
            default_schema = await anyio.to_thread.run_sync(
                lambda: ConnectionRegistry.resolve_default_schema(engine, policy=policy)
            )
            cancelled_event = threading.Event()
            clamped_by_hard_cap = False
            is_truncated = False

            # 2. 根据 explain 模式选择 AST 安全校验与执行通道
            if explain:
                safe_sql = ASTGuard.validate_explain_query(
                    sql,
                    dialect=engine.dialect.name,
                    strict_functions=strict_functions,
                    policy=policy,
                    default_schema=default_schema,
                )
                try:
                    with anyio.fail_after(timeout_seconds):
                        cols, rows = await anyio.to_thread.run_sync(
                            _execute_explain_sync,
                            engine,
                            safe_sql,
                            timeout_seconds,
                            active_audit,
                            cancelled_event,
                            abandon_on_cancel=True,
                        )
                except (TimeoutError, QueryTimeoutError) as exc:
                    cancelled_event.set()
                    raise ToolError(
                        f"执行计划生成超时（已超过 {timeout_seconds} 秒限制），已触发双层慢查询熔断保护。"
                    ) from exc
            else:
                prepared = ASTGuard.prepare_query(
                    sql,
                    limit=limit,
                    max_rows=hard_max_rows,
                    dialect=engine.dialect.name,
                    strict_functions=strict_functions,
                    policy=policy,
                    default_schema=default_schema,
                )
                clamped_by_hard_cap = prepared.clamped
                effective_limit = (
                    prepared.effective_limit
                    if prepared.effective_limit is not None
                    else hard_max_rows
                )
                max_fetch = max(1, effective_limit + 1)

                try:
                    with anyio.fail_after(timeout_seconds):
                        cols, rows = await anyio.to_thread.run_sync(
                            _execute_query_sync,
                            engine,
                            prepared.fetch_sql,
                            timeout_seconds,
                            max_fetch,
                            active_audit,
                            cancelled_event,
                            abandon_on_cancel=True,
                        )
                except (TimeoutError, QueryTimeoutError) as exc:
                    cancelled_event.set()
                    raise ToolError(
                        f"查询执行超时（已超过 {timeout_seconds} 秒限制），已触发双层慢查询熔断保护。"
                    ) from exc

                # 利用 +1 探针与 fetchmany 精确判定真实截断（兼容 LIMIT 0 与非静态 LIMIT 表达式）
                if effective_limit == 0:
                    rows = []
                    is_truncated = False
                elif len(rows) > effective_limit:
                    rows = rows[:effective_limit]
                    is_truncated = True
                    if (
                        not prepared.auto_limited
                        and prepared.original_sql_limit is None
                        and effective_limit == hard_max_rows
                    ):
                        clamped_by_hard_cap = True
                else:
                    is_truncated = False

            # 3. 动态数据脱敏与安全类型序列化渲染
            mask_enabled, mask_cols = registry.get_effective_masking(db)
            masker = DynamicDataMasker(enabled=mask_enabled, mask_columns=mask_cols)
            masked_rows, masked_columns = masker.mask_rows(rows, is_explain=explain)
            formatted_data = SafeSerializer.format_rows(
                masked_rows, format_type=format, max_text_length=default_max_text_length
            )
            duration_ms = round((time.perf_counter() - start_time) * 1000, 2)

            # 4. 序列化载荷字节大小统计
            if isinstance(formatted_data, str):
                data_bytes = len(formatted_data.encode("utf-8"))
            else:
                data_bytes = len(json.dumps(formatted_data, ensure_ascii=False).encode("utf-8"))

            # 5. 多维智能体自愈建议分析
            warnings: list[str] = []

            if clamped_by_hard_cap:
                warnings.append(
                    f"请求的查询行数上限已超过服务端查询行集硬顶 ({hard_max_rows} 行)，已自动夹紧至最多返回 {hard_max_rows} 行。"
                )

            base_threshold_ms = (
                slow_query_threshold_ms
                if slow_query_threshold_ms is not None
                else get_slow_query_threshold_ms()
            )
            effective_threshold_ms = min(base_threshold_ms, timeout_seconds * 1000.0 * 0.5)
            if not explain and duration_ms >= effective_threshold_ms:
                warnings.append(
                    f"当前查询耗时较长 ({duration_ms} ms)，建议传入 explain=True 获取执行计划分析慢查询原因，或补充更精确的 WHERE 索引过滤条件。"
                )

            payload_size_warning_bytes = 65536
            if data_bytes >= payload_size_warning_bytes:
                kb_size = round(data_bytes / 1024, 1)
                warnings.append(
                    f"返回数据体积较大 ({kb_size} KB)，建议在 SELECT 中仅投影必要字段，避免 SELECT * 以节省上下文开销。"
                )

            if explain and ASTGuard.detect_full_table_scan(rows):
                warnings.append(
                    "执行计划检测到疑似全表扫描 (Full Table Scan)，请检查关联列与过滤列的索引覆盖情况。"
                )

            warning_msg = "\n".join(warnings) if warnings else None

            await active_audit.record_async(
                operation="sql_query",
                db=target_db,
                statements=[sql],
                status="SUCCESS",
                rows_affected=len(rows),
                duration_ms=duration_ms,
            )

            return QueryResult(
                row_count=len(rows),
                format=format,
                data=formatted_data,
                columns=cols,
                truncated=is_truncated,
                duration_ms=duration_ms,
                db=target_db,
                data_bytes=data_bytes,
                warning=warning_msg,
                masked_columns=masked_columns,
            ).to_dict()

        except (SecurityViolationError, DriverMissingError, ConnectionNotFoundError) as exc:
            duration_ms = round((time.perf_counter() - start_time) * 1000, 2)
            await active_audit.record_async(
                operation="sql_query",
                db=target_db,
                statements=[sql],
                status="FAILED",
                rows_affected=0,
                duration_ms=duration_ms,
                error=str(exc),
            )
            raise ToolError(str(exc)) from exc
        except SQLAlchemyError as exc:
            duration_ms = round((time.perf_counter() - start_time) * 1000, 2)
            clean_err = registry.sanitize_error_for_db(str(exc), db)
            await active_audit.record_async(
                operation="sql_query",
                db=target_db,
                statements=[sql],
                status="FAILED",
                rows_affected=0,
                duration_ms=duration_ms,
                error=str(exc),
            )
            err_label = "执行计划生成失败" if explain else "SQL 查询执行失败"
            raise ToolError(f"{err_label}: {clean_err}") from exc
        except ToolError as exc:
            duration_ms = round((time.perf_counter() - start_time) * 1000, 2)
            await active_audit.record_async(
                operation="sql_query",
                db=target_db,
                statements=[sql],
                status="FAILED",
                rows_affected=0,
                duration_ms=duration_ms,
                error=str(exc),
            )
            raise
