"""
mcp-server-rdbms: FastMCP 服务装配与生命周期协调器.

@author Ateng
@since 2026-10-04
"""

from typing import Any

import anyio
from mcp.server.mcpserver import MCPServer
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from atengk_mcp_server_rdbms.core.audit import AuditLogger
from atengk_mcp_server_rdbms.core.connection import ConnectionRegistry
from atengk_mcp_server_rdbms.core.env import (
    DEFAULT_MAX_ROWS,
    DEFAULT_TIMEOUT_SECONDS,
)
from atengk_mcp_server_rdbms.core.exceptions import RdbmsMcpError
from atengk_mcp_server_rdbms.core.masker import DynamicDataMasker
from atengk_mcp_server_rdbms.resources.provider import register_resources
from atengk_mcp_server_rdbms.tools.db_info import register_db_info_tool
from atengk_mcp_server_rdbms.tools.schema_info import register_schema_tools
from atengk_mcp_server_rdbms.tools.sql_ddl import (
    DEFAULT_DDL_TIMEOUT_SECONDS,
    register_ddl_tools,
)
from atengk_mcp_server_rdbms.tools.sql_dml import register_dml_tools
from atengk_mcp_server_rdbms.tools.sql_query import register_query_tools

DEFAULT_INSTRUCTIONS: str = (
    "通用关系型数据库 MCP 服务，提供只读探查与受控操作。"
    "支持多数据库路由，可通过 rdbms://connections 资源或 db_info 工具查看已配置连接清单；"
    "在多数据库环境下，请在调用工具时显式传入 db 参数指定目标数据库连接别名。"
)


def create_server(
    registry: ConnectionRegistry | None = None,
    allow_dml: bool = False,
    allow_ddl: bool = False,
    audit: AuditLogger | None = None,
    name: str = "mcp-server-rdbms",
    instructions: str | None = None,
    slow_query_threshold_ms: float | None = None,
    strict_functions: bool = False,
    max_text_length: int | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    default_timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_affected_rows: int | None = None,
) -> MCPServer:
    """创建并装配 FastMCP 服务实例.

    @param registry: 数据库连接注册表，若为空则创建新实例
    @param allow_dml: 是否激活 DML 数据修改操作（默认 False 保护）
    @param allow_ddl: 是否激活 DDL 结构定义操作（默认 False 保护）
    @param audit: 独立审计记录器实例
    @param name: 服务名称（支持通过 --server-name 或 MCP_RDBMS_SERVER_NAME 定制）
    @param instructions: 面向大模型的系统指令（支持通过 --server-instructions 或 MCP_RDBMS_SERVER_INSTRUCTIONS 定制）
    @param slow_query_threshold_ms: 慢操作判定基准阈值（毫秒）
    @param strict_functions: 是否启用严格纯函数白名单模式（默认 False）
    @param max_text_length: 单字段长文本最大截断字符数（<=0 关闭截断）
    @param max_rows: 服务端查询行集硬上限（默认 1000）
    @param default_timeout: 默认语句超时秒数（默认 30.0；DDL 缺省采用 60.0）
    @param max_affected_rows: 单次 DML 最大允许影响行数（None 时采用连接注册表/单库策略）
    @return: 已装配领域工具的 MCPServer 实例
    """
    if registry is None:
        registry = ConnectionRegistry()

    server = MCPServer(
        name=name,
        instructions=instructions or DEFAULT_INSTRUCTIONS,
    )

    ddl_default_timeout = (
        DEFAULT_DDL_TIMEOUT_SECONDS
        if default_timeout == DEFAULT_TIMEOUT_SECONDS
        else default_timeout
    )

    # 1. 装配 db_ 命名空间核心探测工具 (db_info)
    register_db_info_tool(server, registry)

    # 2. 装配 schema_ 命名空间表与结构全息探查工具 (schema_list_tables, schema_describe_table)
    register_schema_tools(server, registry)

    # 3. 装配 sql_ 命名空间只读查询与分析工具 (sql_query，含 explain 模式)
    register_query_tools(
        server,
        registry,
        audit=audit,
        slow_query_threshold_ms=slow_query_threshold_ms,
        strict_functions=strict_functions,
        max_text_length=max_text_length,
        max_rows=max_rows,
        default_timeout=default_timeout,
    )

    # 4. 装配 sql_ 命名空间 DML 变更工具（受 allow_dml 门禁控制）(sql_dml)
    register_dml_tools(
        server,
        registry,
        allow_dml=allow_dml,
        audit=audit,
        slow_query_threshold_ms=slow_query_threshold_ms,
        max_affected_rows=max_affected_rows,
        default_timeout=default_timeout,
    )

    # 5. 装配 sql_ 命名空间 DDL 结构变更工具（受 allow_ddl 门禁控制）(sql_ddl)
    register_ddl_tools(
        server,
        registry,
        allow_ddl=allow_ddl,
        audit=audit,
        slow_query_threshold_ms=slow_query_threshold_ms,
        default_timeout=ddl_default_timeout,
    )

    # 6. 装配 MCP 只读模式资源暴露器 (rdbms://connections, rdbms://{db}/schema, rdbms://audit/recent)
    register_resources(server, registry, audit=audit)

    # 7. 装配通用存活与就绪探活路由 (/health, /ping, /ready)
    register_health_endpoints(server, registry=registry)

    return server


def _ping_connection_sync(registry: ConnectionRegistry, alias: str) -> None:
    """在工作线程池中对单个连接执行轻量探活查询."""
    profile = registry.get_profile(alias)
    engine = registry.get_engine(alias)
    ping_sql = "SELECT 1 FROM DUAL" if profile.dialect.lower() in {"oracle", "dm"} else "SELECT 1"
    with engine.connect() as conn:
        conn.execute(text(ping_sql))


def register_health_endpoints(
    server: MCPServer,
    registry: ConnectionRegistry | None = None,
) -> None:
    """注册存活探针 (/health, /ping) 与就绪探针 (/ready) 免认证公开路由.

    @param server: FastMCP 服务实例
    @param registry: 数据库连接注册表（供 /ready 执行短超时连通性探活）
    """
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    @server.custom_route("/health", methods=["GET"])
    async def health_endpoint(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": server.name})

    @server.custom_route("/ping", methods=["GET"])
    async def ping_endpoint(request: Request) -> JSONResponse:
        return JSONResponse({"status": "pong"})

    @server.custom_route("/ready", methods=["GET"])
    async def ready_endpoint(request: Request) -> JSONResponse:
        if registry is None or not registry.list_profiles():
            return JSONResponse(
                {
                    "status": "ready",
                    "mode": "standby",
                    "service": server.name,
                    "databases": {},
                },
                status_code=200,
            )

        databases: dict[str, dict[str, Any]] = {}
        all_ok = True

        async def _probe_one(alias: str, dialect: str) -> None:
            nonlocal all_ok
            try:
                with anyio.fail_after(3.0):
                    await anyio.to_thread.run_sync(
                        _ping_connection_sync,
                        registry,
                        alias,
                        abandon_on_cancel=True,
                    )
                databases[alias] = {"status": "ok", "dialect": dialect}
            except TimeoutError:
                all_ok = False
                databases[alias] = {
                    "status": "error",
                    "dialect": dialect,
                    "error": "数据库连通性探活超时 (> 3.0s)",
                }
            except (SQLAlchemyError, RdbmsMcpError, OSError) as exc:
                all_ok = False
                # /ready 为免认证公开路由，无论全局是否开启 --no-mask 均强制脱敏报错信息
                databases[alias] = {
                    "status": "error",
                    "dialect": dialect,
                    "error": DynamicDataMasker.sanitize_error_text(str(exc), mask_enabled=True),
                }

        # 并发探活全部连接，总延迟收敛至单次短超时上限而非 N*3s 串行叠加
        async with anyio.create_task_group() as tg:
            for profile in registry.list_profiles():
                tg.start_soon(_probe_one, profile.name, profile.dialect)

        return JSONResponse(
            {
                "status": "ready" if all_ok else "degraded",
                "service": server.name,
                "databases": databases,
            },
            status_code=200 if all_ok else 503,
        )
