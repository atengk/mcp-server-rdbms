"""
mcp-server-rdbms: 数据库模式探查、表清单与全息表结构工具（批量反射与表级访问策略）.

@author Ateng
@since 2026-10-04
"""

import fnmatch
import logging
from typing import Any

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import inspect
from sqlalchemy.engine.reflection import Inspector, ObjectKind
from sqlalchemy.exc import SQLAlchemyError

from atengk_mcp_server_rdbms.core.connection import ConnectionRegistry
from atengk_mcp_server_rdbms.core.exceptions import (
    ConnectionNotFoundError,
    DriverMissingError,
    SecurityViolationError,
    TableNotFoundError,
)
from atengk_mcp_server_rdbms.core.schema_filter import SchemaFilter
from atengk_mcp_server_rdbms.models.schema import (
    ColumnDetail,
    ForeignKeyTopology,
    IndexDetail,
    TableDetail,
    TableListResult,
    TableSummary,
)

logger = logging.getLogger(__name__)


def _get_table_comment(inspector: Inspector, table_name: str, schema: str | None) -> str | None:
    """安全读取单张数据表或视图注释文本，出错时静默降级并记录调试日志."""
    try:
        comment_dict = inspector.get_table_comment(table_name, schema=schema)
        return comment_dict.get("text") if comment_dict else None
    except (SQLAlchemyError, NotImplementedError) as exc:
        logger.debug("获取目标 %s 注释失败: %s", table_name, exc)
        return None


def _get_multi_table_comments(
    inspector: Inspector,
    names: list[str],
    schema: str | None,
    *,
    is_view: bool = False,
) -> dict[str, str | None]:
    """优先使用 SQLAlchemy 2.x 批量反射一次获取多表/多视图注释，消除 N+1 网络往返."""
    if not names:
        return {}
    if hasattr(inspector, "get_multi_table_comment"):
        try:
            kwargs: dict[str, Any] = {"schema": schema, "filter_names": names}
            if is_view:
                kwargs["kind"] = ObjectKind.VIEW
            raw_map = inspector.get_multi_table_comment(**kwargs)
            return {
                tbl_name: (comment_dict.get("text") if comment_dict else None)
                for (_, tbl_name), comment_dict in raw_map.items()
            }
        except (NotImplementedError, AttributeError, TypeError):
            logger.debug("当前方言不支持批量注释反射 get_multi_table_comment，降级逐表读取。")
        except SQLAlchemyError as exc:
            logger.debug("批量读取表注释降级: %s", exc)
            return {}

    return {tbl: _get_table_comment(inspector, tbl, schema=schema) for tbl in names}


def _get_multi_foreign_keys(
    inspector: Inspector,
    tables: list[str],
    schema: str | None,
) -> list[ForeignKeyTopology]:
    """优先使用 SQLAlchemy 2.x 批量反射一次获取全库外键拓扑，不支持时平滑回退."""
    if not tables:
        return []
    fk_list: list[ForeignKeyTopology] = []
    if hasattr(inspector, "get_multi_foreign_keys"):
        try:
            raw_fks = inspector.get_multi_foreign_keys(schema=schema, filter_names=tables)
            for (_, tbl_name), fks in raw_fks.items():
                for fk in fks:
                    fk_list.append(_convert_foreign_key(fk, tbl_name))
            return fk_list
        except (NotImplementedError, AttributeError):
            logger.debug("当前方言不支持批量外键反射 get_multi_foreign_keys，降级逐表读取。")
        except SQLAlchemyError as exc:
            logger.debug("批量获取外键拓扑失败，降级逐表读取: %s", exc)

    for tbl in tables:
        try:
            fks = inspector.get_foreign_keys(tbl, schema=schema)
            for fk in fks:
                fk_list.append(_convert_foreign_key(fk, tbl))
        except (SQLAlchemyError, AttributeError, NotImplementedError) as exc:
            logger.debug("获取表 %s 外键拓扑失败: %s", tbl, exc)
    return fk_list


def _convert_foreign_key(fk_dict: dict[str, Any], constrained_table: str) -> ForeignKeyTopology:
    """将 SQLAlchemy 反射外键字典转换为领域 ForeignKeyTopology 模型."""
    return ForeignKeyTopology(
        constrained_table=constrained_table,
        constrained_columns=fk_dict.get("constrained_columns", []) or [],
        referred_table=str(fk_dict.get("referred_table") or ""),
        referred_columns=fk_dict.get("referred_columns", []) or [],
        referred_schema=fk_dict.get("referred_schema"),
        name=fk_dict.get("name"),
    )


def fetch_tables_summary(
    registry: ConnectionRegistry,
    schema: str | None,
    include_views: bool,
    include_foreign_keys: bool,
    pattern: str | None,
    db: str | None,
    limit: int | None = None,
) -> dict[str, Any]:
    """同步获取数据表/视图清单及全库外键拓扑关系（批量反射消除 N+1 + 表级访问策略过滤）.

    @param registry: 数据库连接注册表
    @param schema: 目标模式名称（可选）
    @param include_views: 是否包含视图
    @param include_foreign_keys: 是否包含外键拓扑（默认 False，防大库开销）
    @param pattern: 表名通配符过滤模式（基于 fnmatch，大小写不敏感）
    @param db: 数据库连接别名（可选）
    @param limit: 可选最多返回表/视图条目数（默认 None 不截断）
    @return: 包含 schema、tables 与 foreign_keys 的字典载荷
    """
    engine = registry.get_engine(db)
    policy = registry.get_effective_policy(db)
    inspector = inspect(engine)
    dialect_name = engine.dialect.name

    target_schema = schema or inspector.default_schema_name
    if target_schema is None:
        try:
            available_schemas = [
                s
                for s in inspector.get_schema_names()
                if not SchemaFilter.is_system_schema(s) and policy.is_schema_allowed(s)
            ]
            if available_schemas:
                target_schema = available_schemas[0]
            else:
                return TableListResult(schema=None, tables=[], foreign_keys=[]).to_dict()
        except (SQLAlchemyError, AttributeError, NotImplementedError) as exc:
            logger.debug("探测可用 schema 失败: %s", exc)
            return TableListResult(schema=None, tables=[], foreign_keys=[]).to_dict()

    # 1. 系统模式与表级访问策略 Schema 门禁校验
    if SchemaFilter.is_system_schema(target_schema) or not policy.is_schema_allowed(target_schema):
        return TableListResult(schema=target_schema, tables=[], foreign_keys=[]).to_dict()

    # 2. 获取并过滤业务数据表列表
    try:
        raw_tables = inspector.get_table_names(schema=target_schema)
    except (SQLAlchemyError, AttributeError, NotImplementedError) as exc:
        logger.debug("获取表名列表降级: %s", exc)
        raw_tables = []
    tables = [
        t
        for t in SchemaFilter.filter_tables(raw_tables, dialect=dialect_name)
        if policy.is_table_allowed(t, schema=target_schema)
    ]

    if pattern and pattern.strip():
        pat = pattern.strip().lower()
        tables = [t for t in tables if fnmatch.fnmatchcase(t.lower(), pat)]

    # 3. 按需探测并过滤视图清单
    views: list[str] = []
    if include_views:
        try:
            raw_views = inspector.get_view_names(schema=target_schema)
            views = [
                v
                for v in SchemaFilter.filter_tables(raw_views, dialect=dialect_name)
                if policy.is_table_allowed(v, schema=target_schema)
            ]
            if pattern and pattern.strip():
                pat = pattern.strip().lower()
                views = [v for v in views if fnmatch.fnmatchcase(v.lower(), pat)]
        except (SQLAlchemyError, AttributeError, NotImplementedError) as exc:
            logger.debug("获取视图清单失败: %s", exc)

    # 若指定 limit，在拉取注释与外键前先行收敛集合以减少元数据开销
    if limit is not None and limit > 0:
        if len(tables) >= limit:
            tables = tables[:limit]
            views = []
        else:
            remaining = limit - len(tables)
            views = views[:remaining]

    # 4. 批量获取表/视图注释（单次查询消除 N+1 瓶颈）
    table_comments = _get_multi_table_comments(inspector, tables, schema=target_schema)
    tables_list: list[TableSummary] = [
        TableSummary(name=tbl, type="table", comment=table_comments.get(tbl))
        for tbl in tables
    ]
    if views:
        view_comments = _get_multi_table_comments(
            inspector, views, schema=target_schema, is_view=True
        )
        for view_name in views:
            tables_list.append(
                TableSummary(name=view_name, type="view", comment=view_comments.get(view_name))
            )

    # 5. 按需批量聚合外键拓扑关系（未显式开启时零外键查询）
    fk_list: list[ForeignKeyTopology] = []
    if include_foreign_keys:
        raw_fk_list = _get_multi_foreign_keys(inspector, tables, schema=target_schema)
        fk_list = [
            fk
            for fk in raw_fk_list
            if policy.is_table_allowed(
                fk.referred_table, schema=fk.referred_schema or target_schema
            )
        ]

    return TableListResult(schema=target_schema, tables=tables_list, foreign_keys=fk_list).to_dict()


def fetch_table_detail(
    registry: ConnectionRegistry,
    table_name: str,
    schema: str | None,
    db: str | None,
) -> dict[str, Any]:
    """同步获取指定表的列明细、主键、外键与索引列表（快速存在性探查 + 表级访问策略）.

    @param registry: 数据库连接注册表
    @param table_name: 数据表名称
    @param schema: 目标模式名称（可选）
    @param db: 数据库连接别名（可选）
    @return: TableDetail 字典载荷
    @throws TableNotFoundError: 数据表不存在
    @throws SecurityViolationError: 目标表被表级访问策略拒绝
    """
    if SchemaFilter.is_system_schema(schema):
        raise TableNotFoundError(table_name, schema)

    engine = registry.get_engine(db)
    policy = registry.get_effective_policy(db)
    inspector = inspect(engine)
    dialect_name = engine.dialect.name

    lookup_schema = schema
    if lookup_schema is None and dialect_name == "mysql" and inspector.default_schema_name is None:
        try:
            available_schemas = [
                s
                for s in inspector.get_schema_names()
                if not SchemaFilter.is_system_schema(s) and policy.is_schema_allowed(s)
            ]
            if available_schemas:
                lookup_schema = available_schemas[0]
            else:
                raise TableNotFoundError(table_name, schema)
        except (SQLAlchemyError, AttributeError, NotImplementedError) as exc:
            raise TableNotFoundError(table_name, schema) from exc

    effective_schema = lookup_schema or inspector.default_schema_name
    if SchemaFilter.is_system_table(table_name, dialect=dialect_name):
        raise TableNotFoundError(table_name, schema)

    # 表级与 Schema 级访问策略强拦截
    policy.check_table_access(table_name, schema=effective_schema)

    # 1. 快速验证目标表或视图是否存在（优先 has_table 避免全库表扫描）
    exists = False
    try:
        exists = bool(inspector.has_table(table_name, schema=lookup_schema))
    except (SQLAlchemyError, AttributeError, NotImplementedError) as exc:
        logger.debug("has_table 快速探测降级: %s", exc)
        try:
            raw_tables = inspector.get_table_names(schema=lookup_schema)
            exists = table_name in SchemaFilter.filter_tables(raw_tables, dialect=dialect_name)
        except (SQLAlchemyError, AttributeError, NotImplementedError) as fallback_exc:
            logger.debug("表名列表降级探测失败: %s", fallback_exc)
            exists = False

    if not exists:
        try:
            raw_views = inspector.get_view_names(schema=lookup_schema)
            all_views = SchemaFilter.filter_tables(raw_views, dialect=dialect_name)
            exists = table_name in all_views
        except (SQLAlchemyError, NotImplementedError) as exc:
            logger.debug("获取视图名称失败: %s", exc)

    if not exists:
        raise TableNotFoundError(table_name, schema)

    # 2. 提取主键约束列
    pk_cols: list[str] = []
    try:
        pk = inspector.get_pk_constraint(table_name, schema=lookup_schema)
        pk_cols = pk.get("constrained_columns", []) or []
    except (SQLAlchemyError, NotImplementedError) as exc:
        logger.debug("获取表 %s 主键约束失败: %s", table_name, exc)

    # 3. 提取列字段定义明细
    col_details: list[ColumnDetail] = []
    try:
        cols = inspector.get_columns(table_name, schema=lookup_schema)
        for col in cols:
            is_pk = bool(col.get("primary_key", False)) or (col["name"] in pk_cols)
            col_details.append(
                ColumnDetail(
                    name=col["name"],
                    type=str(col["type"]),
                    nullable=bool(col.get("nullable", True)),
                    default=str(col["default"]) if col.get("default") is not None else None,
                    primary_key=is_pk,
                    comment=col.get("comment"),
                )
            )
    except (SQLAlchemyError, NotImplementedError) as exc:
        logger.debug("获取表 %s 列明细失败: %s", table_name, exc)

    # 4. 提取外键约束明细（同步按表级访问策略过滤被禁止的目标引用表）
    fk_details: list[ForeignKeyTopology] = []
    try:
        fks = inspector.get_foreign_keys(table_name, schema=lookup_schema)
        for fk in fks:
            topo = _convert_foreign_key(fk, table_name)
            if policy.is_table_allowed(
                topo.referred_table, schema=topo.referred_schema or effective_schema
            ):
                fk_details.append(topo)
    except (SQLAlchemyError, NotImplementedError) as exc:
        logger.debug("获取表 %s 外键约束失败: %s", table_name, exc)

    # 5. 提取索引明细
    idx_details: list[IndexDetail] = []
    try:
        idxs = inspector.get_indexes(table_name, schema=lookup_schema)
        for idx in idxs:
            idx_details.append(
                IndexDetail(
                    name=idx["name"],
                    columns=idx.get("column_names", []) or [],
                    unique=bool(idx.get("unique", False)),
                )
            )
    except (SQLAlchemyError, NotImplementedError) as exc:
        logger.debug("获取表 %s 索引明细失败: %s", table_name, exc)

    # 6. 读取数据表注释
    table_comment = _get_table_comment(inspector, table_name, schema=lookup_schema)

    return TableDetail(
        table_name=table_name,
        schema=lookup_schema,
        columns=col_details,
        primary_key=pk_cols,
        foreign_keys=fk_details,
        indexes=idx_details,
        comment=table_comment,
    ).to_dict()


def register_schema_tools(server: MCPServer, registry: ConnectionRegistry) -> None:
    """向 FastMCP 服务注册 schema_ 命名空间核心探查工具.

    @param server: FastMCP 服务实例
    @param registry: 数据库连接注册表
    """

    @server.tool(
        name="schema_list_tables",
        description=(
            "获取指定模式下的数据表/视图清单与表注释。支持多数据库路由（通过 db 参数指定连接别名，缺省时路由至默认库）；"
            "支持基于通配符（如 user_*）的 pattern 过滤与可选 limit 数量限制；采用批量反射消除 N+1 瓶颈，"
            "默认不加载外键以保障大库极速响应，显式指定 include_foreign_keys=True 时聚合全库外键拓扑。"
        ),
    )
    async def schema_list_tables(
        schema: str | None = None,
        include_views: bool = False,
        include_foreign_keys: bool = False,
        pattern: str | None = None,
        db: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """获取数据表清单与外键拓扑关系.

        @param schema: 目标 Schema 模式名称，缺省时探测默认模式
        @param include_views: 是否包含视图，默认 False
        @param include_foreign_keys: 是否聚合全库外键拓扑关系，默认 False
        @param pattern: 表名通配符过滤模式（例如 order_*、*_log），大小写不敏感
        @param db: 目标数据库连接别名，缺省时使用默认连接
        @param limit: 可选最多返回的条目数，缺省不截断
        @return: 包含 schema、tables 与 foreign_keys 的结果字典
        """
        try:
            return await anyio.to_thread.run_sync(
                fetch_tables_summary,
                registry,
                schema,
                include_views,
                include_foreign_keys,
                pattern,
                db,
                limit,
            )
        except (DriverMissingError, ConnectionNotFoundError, SecurityViolationError) as exc:
            raise ToolError(str(exc)) from exc
        except SQLAlchemyError as exc:
            raise ToolError(
                f"获取数据表清单失败: {registry.sanitize_error_for_db(str(exc), db)}"
            ) from exc

    @server.tool(
        name="schema_describe_table",
        description="一站式获取指定数据表的列定义明细（类型、可空性、默认值）、主键约束、外键约束与全部索引。支持多数据库路由（通过 db 参数指定目标数据库连接别名，缺省时路由至默认库）。",
    )
    async def schema_describe_table(
        table_name: str,
        schema: str | None = None,
        db: str | None = None,
    ) -> dict[str, Any]:
        """一站式全息探查数据表结构.

        @param table_name: 待探查的数据表名
        @param schema: 目标 Schema 模式名称，缺省时探测默认模式
        @param db: 目标数据库连接别名，缺省时使用默认连接
        @return: 包含 columns、primary_key、foreign_keys、indexes 的结果字典
        """
        try:
            return await anyio.to_thread.run_sync(
                fetch_table_detail, registry, table_name, schema, db
            )
        except (
            TableNotFoundError,
            DriverMissingError,
            ConnectionNotFoundError,
            SecurityViolationError,
        ) as exc:
            raise ToolError(str(exc)) from exc
        except SQLAlchemyError as exc:
            raise ToolError(
                f"获取数据表结构失败: {registry.sanitize_error_for_db(str(exc), db)}"
            ) from exc
