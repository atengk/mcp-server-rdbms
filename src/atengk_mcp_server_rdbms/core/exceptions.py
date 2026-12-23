"""
mcp-server-rdbms: 核心领域自定义异常定义.

@author Ateng
@since 2026-10-04
"""


class RdbmsMcpError(Exception):
    """关系型数据库 MCP 服务通用基础异常."""


class DriverMissingError(RdbmsMcpError):
    """目标数据库驱动或方言扩展缺失异常."""

    def __init__(self, message: str, dialect: str | None = None, driver: str | None = None) -> None:
        super().__init__(message)
        self.dialect = dialect
        self.driver = driver


class ConnectionNotFoundError(RdbmsMcpError):
    """未找到指定的数据库连接配置异常.

    @author Ateng
    @since 2026-10-04
    """

    def __init__(
        self,
        connection_name: str,
        available_profiles: list[str] | None = None,
    ) -> None:
        self.connection_name = connection_name
        self.available_profiles = available_profiles or []
        avail_hint = (
            f"。当前已注册可用连接清单: {self.available_profiles}。💡 自愈指引：请通过 db 参数指定有效连接别名，或读取 MCP 只读资源 rdbms://connections 预先查看已配置连接。"
            if self.available_profiles
            else "。"
        )
        super().__init__(f"未找到指定的数据库连接配置: '{connection_name}'{avail_hint}")


class TableNotFoundError(RdbmsMcpError):
    """指定的数据表不存在异常.

    @author Ateng
    @since 2026-10-04
    """

    def __init__(self, table_name: str, schema: str | None = None) -> None:
        schema_hint = f"模式 '{schema}' 中的" if schema else ""
        super().__init__(f"未找到{schema_hint}数据表: '{table_name}'")
        self.table_name = table_name
        self.schema = schema


class SecurityViolationError(RdbmsMcpError):
    """SQL 安全守卫拦截违规异常.

    @author Ateng
    @since 2026-10-04
    """


class QueryTimeoutError(RdbmsMcpError):
    """慢查询执行超时熔断异常.

    @author Ateng
    @since 2026-10-04
    """


class AffectedRowsLimitExceededError(RdbmsMcpError):
    """DML 原子变更影响行数超出服务端熔断上限异常.

    @author Ateng
    @since 2026-12-23
    """

    def __init__(self, rows_affected: int, max_affected_rows: int) -> None:
        self.rows_affected = rows_affected
        self.max_affected_rows = max_affected_rows
        super().__init__(
            f"变更行数熔断保护：本次原子变更累计影响 {rows_affected} 行，"
            f"已超过服务端允许的最大影响行数上限 ({max_affected_rows} 行)，事务已全量自动回滚。"
            "💡 自愈指引：请缩小 WHERE 过滤范围、分批次执行变更，或先使用 dry_run=True 预估受影响行数；"
            "若确需大批量变更，请联系管理员调整 MCP_RDBMS_MAX_AFFECTED_ROWS 配置。"
        )


class ConfigurationError(RdbmsMcpError):
    """服务配置错误或连接串解析异常."""
