"""
mcp-server-rdbms: 拒绝优先的表级与模式级访问控制策略 (Table Access Policy).

@author Ateng
@since 2026-12-23
"""

import fnmatch
from dataclasses import dataclass

from atengk_mcp_server_rdbms.core.exceptions import SecurityViolationError


def _normalize_patterns(patterns: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    """规整化通配符规则元组（去除首尾空白、过滤空串并去重保序）."""
    if not patterns:
        return ()
    cleaned = [str(p).strip() for p in patterns if str(p).strip()]
    return tuple(dict.fromkeys(cleaned))


def _matches_table_pattern(
    table_lower: str,
    schema_lower: str | None,
    pattern_lower: str,
) -> bool:
    """判断表名（及可选模式名）是否命中单条通配符规则.

    支持两类规则：
    1. 限定模式写法（如 ``sales.orders*``）：要求同时匹配 schema 与 table；
    2. 裸表名写法（如 ``user_*``）：仅匹配表名，不区分所属 schema。
    """
    if "." in pattern_lower:
        pat_schema, pat_table = pattern_lower.split(".", 1)
        if not schema_lower:
            return False
        return fnmatch.fnmatchcase(schema_lower, pat_schema) and fnmatch.fnmatchcase(
            table_lower, pat_table
        )
    return fnmatch.fnmatchcase(table_lower, pattern_lower)


@dataclass(frozen=True)
class TableAccessPolicy:
    """拒绝优先双端表级访问策略：约束 Schema 与数据表的元数据探查及 SQL 读写访问.

    合并语义：
    - 黑名单（``denied_*``）取全局与连接级并集，确保全局安全红线不可被单库绕过；
    - 白名单（``allowed_*``）采用连接级覆盖全局，未配置时继承全局，适配多库异构表名。

    @author Ateng
    @since 2026-12-23
    """

    allowed_schemas: tuple[str, ...] = ()
    denied_schemas: tuple[str, ...] = ()
    allowed_tables: tuple[str, ...] = ()
    denied_tables: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed_schemas", _normalize_patterns(self.allowed_schemas))
        object.__setattr__(self, "denied_schemas", _normalize_patterns(self.denied_schemas))
        object.__setattr__(self, "allowed_tables", _normalize_patterns(self.allowed_tables))
        object.__setattr__(self, "denied_tables", _normalize_patterns(self.denied_tables))

    def is_empty(self) -> bool:
        """判断策略是否未配置任何白/黑名单限制."""
        return not (
            self.allowed_schemas
            or self.denied_schemas
            or self.allowed_tables
            or self.denied_tables
        )

    def merge_with(self, override: "TableAccessPolicy") -> "TableAccessPolicy":
        """将连接级策略合并至当前全局策略（黑名单取并集、白名单连接级覆盖）.

        @param override: 连接级局部策略
        @return: 最终生效的 TableAccessPolicy 实例
        """
        return TableAccessPolicy(
            allowed_schemas=override.allowed_schemas or self.allowed_schemas,
            denied_schemas=tuple(dict.fromkeys((*self.denied_schemas, *override.denied_schemas))),
            allowed_tables=override.allowed_tables or self.allowed_tables,
            denied_tables=tuple(dict.fromkeys((*self.denied_tables, *override.denied_tables))),
        )

    def is_schema_allowed(self, schema: str | None) -> bool:
        """校验目标 Schema 是否被当前访问策略放行（拒绝优先）."""
        if not schema:
            return True
        schema_lower = schema.strip().lower()
        if not schema_lower:
            return True

        for pat in self.denied_schemas:
            if fnmatch.fnmatchcase(schema_lower, pat.lower()):
                return False

        if self.allowed_schemas:
            return any(fnmatch.fnmatchcase(schema_lower, pat.lower()) for pat in self.allowed_schemas)

        return True

    def is_table_allowed(self, table: str, schema: str | None = None) -> bool:
        """校验目标数据表（及所属 Schema）是否被当前访问策略放行（拒绝优先）."""
        if self.is_empty():
            return True

        table_lower = table.strip().lower()
        schema_lower = schema.strip().lower() if schema and schema.strip() else None

        # 1. Schema 级拒绝优先校验（若显式配置了 allowed_schemas 但无法解析 Schema，遵循 Fail-Closed 拦截）
        if schema_lower:
            if not self.is_schema_allowed(schema_lower):
                return False
        elif self.allowed_schemas:
            return False

        # 2. 表级黑名单（拒绝优先）
        for pat in self.denied_tables:
            if _matches_table_pattern(table_lower, schema_lower, pat.lower()):
                return False

        # 3. 表级白名单（配置时必须命中至少一项）
        if self.allowed_tables:
            return any(
                _matches_table_pattern(table_lower, schema_lower, pat.lower())
                for pat in self.allowed_tables
            )

        return True

    def check_table_access(self, table: str, schema: str | None = None) -> None:
        """强制校验表访问权限，违规时抛出携带自愈指引的 SecurityViolationError."""
        if self.is_table_allowed(table, schema=schema):
            return

        target_label = f"{schema}.{table}" if schema else table
        raise SecurityViolationError(
            f"表级访问策略拦截：当前连接策略禁止访问目标对象 '{target_label}'。"
            "💡 自愈指引：请通过 schema_list_tables 或 rdbms://{db}/schema 查看当前策略允许访问的业务表清单。"
        )
