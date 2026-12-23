"""
mcp-server-rdbms: 基于 sqlglot 的 AST 语法树安全分析与 LIMIT 注入守卫.

@author Ateng
@since 2026-10-04
"""

import logging
import re
from dataclasses import dataclass
from typing import Any, ClassVar

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect as SqlglotDialect
from sqlglot.errors import ParseError

from atengk_mcp_server_rdbms.core.exceptions import SecurityViolationError
from atengk_mcp_server_rdbms.core.policy import TableAccessPolicy

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedQuery:
    """经 AST 校验、行集硬顶夹紧与访问策略校验后的可执行查询载荷.

    @author Ateng
    @since 2026-12-23
    """

    sql: str
    fetch_sql: str
    effective_limit: int | None
    clamped: bool = False
    auto_limited: bool = False
    probe_overflow: bool = False
    original_sql_limit: int | None = None


class ASTGuard:
    """AST 语法树安全守卫：只读性验证、防多语句拼接、自动 LIMIT 注入与 DML 条件防护.

    @author Ateng
    @since 2026-10-04
    """

    _EXPLAIN_PREFIX_PATTERN: ClassVar[re.Pattern[str]] = re.compile(
        r"^\s*explain(\s+query\s+plan|\s+plan\s+for)?\s+", re.IGNORECASE
    )
    _EXPLAIN_LEADING_PATTERN: ClassVar[re.Pattern[str]] = re.compile(
        r"^\s*explain\b", re.IGNORECASE
    )
    _EXPLAIN_PAREN_HEADER_PATTERN: ClassVar[re.Pattern[str]] = re.compile(
        r"^\s*explain\s*(?P<opts>\([^)]*\))\s*(?P<body>.+)$", re.IGNORECASE | re.DOTALL
    )
    _EXPLAIN_KEYWORD_HEADER_PATTERN: ClassVar[re.Pattern[str]] = re.compile(
        r"^\s*explain\b(?P<header>.*?)\b(?=(?:select|with|values|insert|update|delete|merge|create|alter|drop|truncate)\b)(?P<body>.+)$",
        re.IGNORECASE | re.DOTALL,
    )
    _DANGEROUS_EXPLAIN_MODIFIERS: ClassVar[re.Pattern[str]] = re.compile(
        r"\b(analyze|execute)\b", re.IGNORECASE
    )

    # 严禁在只读查询中出现的写入与破坏性 AST 节点类型（包含 SELECT INTO 等伪只读语句）
    _FORBIDDEN_MUTATION_NODES: ClassVar[tuple[type[exp.Expression], ...]] = (
        exp.Insert,
        exp.Update,
        exp.Delete,
        exp.Drop,
        exp.Create,
        exp.Alter,
        exp.TruncateTable,
        exp.Merge,
        exp.Command,
        exp.Transaction,
        exp.Into,
    )

    # 允许作为顶层只读查询的 AST 节点类型
    _ALLOWED_QUERY_ROOTS: ClassVar[tuple[type[exp.Expression], ...]] = (
        exp.Select,
        exp.Union,
        exp.Intersect,
        exp.Except,
    )

    # 方言别名映射：解决 SQLAlchemy/国产/兼容方言名与 sqlglot 方言名的命名差异
    _DIALECT_MAP: ClassVar[dict[str, str]] = {
        "postgresql": "postgres",
        "postgres": "postgres",
        "mssql": "tsql",
        "sqlserver": "tsql",
        "dm": "oracle",
        "kingbase": "postgres",
        "kingbase8": "postgres",
        "cockroachdb": "postgres",
        "mariadb": "mysql",
        "tidb": "mysql",
    }

    # 全 MCP 工具禁止使用排他或共享锁读修饰符的统一错误说明
    _LOCK_DISALLOWED_MESSAGE: ClassVar[str] = (
        "全 MCP 工具禁止包含排他或共享锁读修饰符（如 FOR UPDATE / FOR SHARE）。"
        "MCP 工具为无状态调用，请使用基于版本号的乐观并发控制（Optimistic Locking）。"
    )

    # 元信息探查语句自愈型重定向提示（延续 ADR-0022，不放宽白名单）
    _METADATA_TABLES_REMEDIATION: ClassVar[str] = (
        "💡 自愈指引：sql_query 仅支持标准只读 SELECT 查询；"
        "若需查看当前库的数据表或视图清单，请改用 schema_list_tables 工具。"
    )
    _METADATA_STRUCTURE_REMEDIATION: ClassVar[str] = (
        "💡 自愈指引：sql_query 仅支持标准只读 SELECT 查询；"
        "若需查看表列明细、主键、外键与索引结构，请改用 schema_describe_table 工具。"
    )
    _METADATA_SCHEMAS_REMEDIATION: ClassVar[str] = (
        "💡 自愈指引：sql_query 仅支持标准只读 SELECT 查询；"
        "若需查看实例下全部可见数据库/Schema，请改用标准 SQL 查询（如 MySQL/PostgreSQL: "
        "SELECT schema_name FROM information_schema.schemata；SQLite: "
        "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view')）。"
    )
    _SHOW_OTHER_REMEDIATION: ClassVar[str] = (
        "💡 自愈指引：出于安全与最小暴露原则，sql_query 不开放 SHOW 运维或权限类指令；"
        "查表清单请改用 schema_list_tables，查表结构请改用 schema_describe_table，"
        "查实例下全部可见数据库/Schema 请改用标准查询 SELECT schema_name FROM information_schema.schemata。"
    )
    _PRAGMA_OTHER_REMEDIATION: ClassVar[str] = (
        "💡 自愈指引：sql_query 不支持 SQLite PRAGMA 指令；"
        "查表清单请改用 schema_list_tables，查表结构与索引请改用 schema_describe_table，"
        "或改用标准查询 SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view')。"
    )

    # 严禁在只读查询中调用的高危系统函数与具有副作用函数（覆盖跨 9 大方言的敏感特征）
    _DANGEROUS_FUNCTIONS: ClassVar[frozenset[str]] = frozenset({
        # 1. 延时与拒绝服务
        "pg_sleep",
        "sleep",
        "waitfor",
        "benchmark",
        # 2. 序列与状态递增 / 会话参数修改 / 咨询锁
        "nextval",
        "setval",
        "lastval",
        "set_config",
        "pg_export_snapshot",
        "pg_advisory_lock",
        "pg_advisory_xact_lock",
        "pg_try_advisory_lock",
        "pg_advisory_unlock",
        "pg_advisory_unlock_all",
        "pg_advisory_lock_shared",
        "get_lock",
        "release_lock",
        "release_all_locks",
        "is_free_lock",
        "is_used_lock",
        # 3. 进程与连接中断运维与归档 / 动态 SQL 执行
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "pg_rotate_logfile",
        "pg_create_restore_point",
        "pg_switch_wal",
        "query_to_xml",
        "query_to_json",
        "query_to_xml_and_xmlschema",
        "table_to_xml",
        "database_to_xml",
        "cursor_to_xml",
        "schema_to_xml",
        # 4. 文件与目录 I/O (CWE-200)
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_ls_waldir",
        "pg_ls_logdir",
        "pg_stat_file",
        "pg_write_file",
        "load_file",
        "file",
        # 5. 大对象持久写入与状态操作 (CWE-863)
        "lo_import",
        "lo_export",
        "lo_put",
        "lo_unlink",
        "lo_create",
        # 6. 动态扩展与库加载
        "load_extension",
        "fts3_tokenizer",
        # 7. 远程执行与跨库/外部数据源表函数
        "dblink",
        "dblink_exec",
        "dblink_connect",
        "dblink_open",
        "dblink_close",
        "dblink_disconnect",
        "dblink_send_query",
        "openquery",
        "openrowset",
        "opendatasource",
        "remote",
        "remotesecure",
        "url",
        "s3",
        "s3cluster",
        "hdfs",
        "hdfscluster",
        "azureblobstorage",
        "mysql",
        "postgresql",
        "odbc",
        "jdbc",
        "input",
        "cluster",
        "clusterallreplicas",
        "executable",
        "executablepool",
        "mongodb",
        "redis",
        "httpuritype",
        # 8. 进程派生与操作系统交互
        "xp_cmdshell",
        "xp_dirtree",
        "xp_fileexist",
        "sp_makewebtask",
        "sys_eval",
        "sys_exec",
        "do_system",
    })

    # 严禁调用的高危存储过程与函数包前缀（Oracle / 达梦）
    _DANGEROUS_PACKAGES: ClassVar[frozenset[str]] = frozenset({
        "utl_file",
        "dbms_lob",
        "utl_http",
        "utl_tcp",
        "utl_inaddr",
        "utl_smtp",
        "dbms_pipe",
        "dbms_scheduler",
        "dbms_xmlgen",
        "dbms_ldap",
        "dbms_sql",
        "dbms_sys_sql",
        "ctxsys.driload",
    })

    # 纯只读计算函数白名单（供 --strict-functions 严格模式启用）
    _ALLOWED_PURE_FUNCTIONS: ClassVar[frozenset[str]] = frozenset({
        # 数学计算
        "abs", "ceil", "ceiling", "floor", "round", "trunc", "power", "sqrt",
        "mod", "exp", "ln", "log", "sign", "sin", "cos", "tan", "asin", "acos", "atan", "atan2",
        # 字符串处理
        "length", "len", "lower", "upper", "substr", "substring", "trim", "ltrim", "rtrim",
        "replace", "concat", "concat_ws", "instr", "position", "locate", "left", "right",
        "lpad", "rpad", "char", "chr", "ascii", "reverse", "format",
        # 日期与时间
        "now", "current_timestamp", "current_date", "current_time", "date", "time",
        "year", "month", "day", "hour", "minute", "second", "date_add", "date_sub",
        "datediff", "date_trunc", "extract", "strftime", "to_char", "to_date", "to_timestamp", "age",
        # 聚合与分析窗口
        "count", "sum", "avg", "min", "max", "group_concat", "string_agg", "array_agg",
        "row_number", "rank", "dense_rank", "ntile", "lead", "lag", "first_value", "last_value",
        # 转换与条件
        "coalesce", "nullif", "greatest", "least", "cast", "try_cast", "convert", "ifnull", "nvl",
        # JSON 提取
        "json_extract", "json_array", "json_object", "json_valid", "json_quote", "json_unquote",
    })

    # 允许作为 DML 数据操作的顶层 AST 节点类型（包含增删改及复合写 MERGE）
    _ALLOWED_DML_ROOTS: ClassVar[tuple[type[exp.Expression], ...]] = (
        exp.Insert,
        exp.Update,
        exp.Delete,
        exp.Merge,
    )

    # 严禁在 DML 数据操作中出现的 DDL 与控制节点类型
    _FORBIDDEN_DML_NODES: ClassVar[tuple[type[exp.Expression], ...]] = (
        exp.Drop,
        exp.Create,
        exp.Alter,
        exp.TruncateTable,
        exp.Command,
        exp.Transaction,
    )

    # 允许作为 DDL 结构定义变更的顶层 AST 节点类型
    _ALLOWED_DDL_ROOTS: ClassVar[tuple[type[exp.Expression], ...]] = (
        exp.Create,
        exp.Alter,
        exp.Drop,
        exp.TruncateTable,
    )

    @classmethod
    def _normalize_dialect(cls, dialect: str | None) -> str | None:
        """归一化方言名称至 sqlglot 兼容标识，未知第三方方言安全降级为通用 ANSI 方言."""
        if not dialect:
            return None
        base = dialect.lower().split("+")[0].strip()
        if not base:
            return None
        mapped = cls._DIALECT_MAP.get(base, base)
        if SqlglotDialect.get(mapped) is None:
            logger.debug("方言 '%s' 未内置于 sqlglot，降级为通用 ANSI 语法解析（仍执行 Fail-Closed 校验）。", dialect)
            return None
        return mapped

    @classmethod
    def _check_dangerous_calls(
        cls,
        expr: exp.Expression,
        *,
        strict_functions: bool = False,
        context_label: str = "SQL 操作",
    ) -> None:
        """全链路深度校验 AST 中是否存在高危副作用函数、包调用或外部数据源表函数."""
        for node in expr.walk():
            if isinstance(node, (exp.Anonymous, exp.Func)):
                raw_name, names = cls._resolve_call_names(node)

                matched = names.intersection(cls._DANGEROUS_FUNCTIONS) or names.intersection(
                    cls._DANGEROUS_PACKAGES
                )
                if matched:
                    target = next(iter(matched))
                    raise SecurityViolationError(
                        f"{context_label}中禁止调用具有副作用或高危系统函数（检测到高危函数或包调用: {target}）。"
                        "💡 自愈指引：严禁在 SQL 中调用涉及文件系统访问、大对象写操作、跨库执行、动态 SQL 或系统运维的高危函数。请在语句中剔除该调用。"
                    )

                if strict_functions and raw_name not in cls._ALLOWED_PURE_FUNCTIONS:
                    raise SecurityViolationError(
                        f"严格函数模式已开启：禁止调用未在白名单中的函数（检测到函数: {raw_name}）。"
                        "💡 自愈指引：当前服务运行在 --strict-functions 严格安全模式下，仅允许使用内置的纯标量、数学、字符串与聚合函数。"
                    )

            if isinstance(node, exp.Table):
                table_name = node.name.lower()
                if table_name in cls._DANGEROUS_FUNCTIONS:
                    alias = node.args.get("alias")
                    if isinstance(node.this, (exp.Anonymous, exp.Func)) or (
                        alias and getattr(alias, "columns", None)
                    ):
                        raise SecurityViolationError(
                            f"{context_label}中禁止调用具有副作用或高危系统函数（检测到高危函数或包调用: {table_name}）。"
                            "💡 自愈指引：严禁通过外部数据源表函数直接读取宿主机文件或外部网络资源。请改用已注册的物理业务表。"
                        )

    @staticmethod
    def _visible_cte_names_for_node(table_node: exp.Table) -> set[str]:
        """按 SQL 词法作用域计算对指定表引用节点真正可见的本地 CTE 别名集合（防子查询同名 CTE 绕过）."""
        visible: set[str] = set()
        curr: exp.Expression | None = table_node
        while curr is not None:
            parent = curr.parent
            if parent is None:
                break
            with_clause = parent.args.get("with_")
            if isinstance(with_clause, exp.With):
                is_recursive = bool(with_clause.args.get("recursive"))
                # 判断当前分支是否位于 WITH 子句内部的某个 CTE 定义体内
                if curr is with_clause:
                    # 找到 table_node 直接所在的 CTE 索引，仅其前置 CTE（递归时含自身）可见
                    enclosing_cte = table_node.find_ancestor(exp.CTE)
                    for cte in with_clause.expressions:
                        cte_name = getattr(cte, "alias_or_name", None)
                        if cte is enclosing_cte:
                            if is_recursive and cte_name:
                                visible.add(cte_name.lower())
                            break
                        if cte_name:
                            visible.add(cte_name.lower())
                else:
                    # 位于带 WITH 的主查询体中：该层全部 CTE 对当前节点可见
                    for cte in with_clause.expressions:
                        cte_name = getattr(cte, "alias_or_name", None)
                        if cte_name:
                            visible.add(cte_name.lower())
            curr = parent
        return visible

    @classmethod
    def _check_table_access_policy(
        cls,
        expr: exp.Expression,
        policy: TableAccessPolicy | None,
        default_schema: str | None = None,
    ) -> None:
        """基于 AST 提取全部真实表引用并按词法作用域精确区分 CTE 与物理表，执行拒绝优先策略校验."""
        if policy is None or policy.is_empty():
            return

        for table_node in expr.find_all(exp.Table):
            if isinstance(table_node.this, (exp.Anonymous, exp.Func)):
                continue
            tbl_name = table_node.name
            if not tbl_name:
                continue
            explicit_schema = table_node.db or None
            # 仅当目标无显式 Schema 限定且在当前词法作用域内存在可见 CTE 定义时才豁免
            if explicit_schema is None and tbl_name.lower() in cls._visible_cte_names_for_node(
                table_node
            ):
                continue
            effective_schema = explicit_schema or default_schema
            policy.check_table_access(tbl_name, schema=effective_schema)

    @staticmethod
    def _extract_static_limit(expr: exp.Expression) -> int | None:
        """从顶层查询 AST 中提取静态整型 LIMIT / FETCH 行数上限，非静态或缺失返回 None."""
        limit_node = expr.args.get("limit")
        if limit_node is None:
            return None
        val_node: exp.Expression | None = None
        if isinstance(limit_node, exp.Limit):
            val_node = limit_node.expression
        elif isinstance(limit_node, exp.Fetch):
            val_node = limit_node.args.get("count")
        if isinstance(val_node, exp.Literal) and val_node.is_int:
            try:
                return int(val_node.this)
            except (ValueError, TypeError):
                return None
        return None

    @staticmethod
    def _apply_limit_value(expr: exp.Expression, limit_val: int) -> exp.Expression:
        """安全设置或覆盖查询 AST 顶层 LIMIT / FETCH 行数并保留 OFFSET 等其余子句."""
        cloned = expr.copy()
        limit_node = cloned.args.get("limit")
        if isinstance(limit_node, exp.Limit):
            limit_node.set("expression", exp.Literal.number(limit_val))
            return cloned
        if isinstance(limit_node, exp.Fetch):
            limit_node.set("count", exp.Literal.number(limit_val))
            return cloned
        return cloned.limit(limit_val)

    @staticmethod
    def _unwrap_paren(node: exp.Expression | None) -> exp.Expression | None:
        """剥离外层嵌套括号表达式."""
        while isinstance(node, exp.Paren):
            node = node.this
        return node

    @classmethod
    def _is_trivial_true(cls, node: exp.Expression | None) -> bool:
        """判断表达式树是否在逻辑上完全退化为恒真表达式 (如 1=1, true, 1=1 OR 2=2).

        @param node: 待检测的 AST 表达式节点
        @return: 若完全退化为恒真返回 True，若包含真实列过滤约束返回 False
        """
        node = cls._unwrap_paren(node)
        if node is None:
            return True

        if isinstance(node, exp.Boolean):
            return bool(node.this)

        if isinstance(node, exp.Literal):
            try:
                val = int(node.this)
                return val != 0
            except (ValueError, TypeError):
                return False

        if isinstance(node, exp.EQ):
            left = cls._unwrap_paren(node.left)
            right = cls._unwrap_paren(node.right)
            return bool(left is not None and right is not None and left.sql() == right.sql())

        if isinstance(node, exp.NEQ):
            left = cls._unwrap_paren(node.left)
            right = cls._unwrap_paren(node.right)
            return bool(
                isinstance(left, exp.Literal)
                and isinstance(right, exp.Literal)
                and left.this != right.this
            )

        if isinstance(node, exp.Or):
            # 析取关系中，只要任意一侧完全恒真，整体即退化为恒真 (True OR Anything == True)
            return cls._is_trivial_true(node.left) or cls._is_trivial_true(node.right)

        if isinstance(node, exp.And):
            # 合取关系中，仅当两侧均为恒真时，整体才恒真；若包含真实列条件 (如 1=1 AND id=5) 则不为恒真
            return cls._is_trivial_true(node.left) and cls._is_trivial_true(node.right)

        return False


    @classmethod
    def _resolve_call_names(cls, node: exp.Expression) -> tuple[str, set[str]]:
        """从函数调用节点中解析标准函数名与全量包限定名集合."""
        if isinstance(node, exp.Anonymous):
            raw_name = node.name.lower()
        else:
            raw_name = (node.key or node.name).lower()

        names = {raw_name}
        curr = node
        while isinstance(curr.parent, exp.Dot):
            prefix = curr.parent.this.sql().lower()
            if prefix:
                names.add(prefix)
                names.add(f"{prefix}.{raw_name}")
                # 支持多层 Schema 包名解析（例如 sys.utl_file -> utl_file）
                for part in prefix.split("."):
                    if part:
                        names.add(part)
                        names.add(f"{part}.{raw_name}")
            curr = curr.parent
        return raw_name, names

    @classmethod
    def _classify_show_target(cls, target: str) -> str:
        """根据 SHOW 指令目标关键词返回对应的自愈重定向提示."""
        upper = target.strip().strip("'\"").upper()
        if upper == "TABLES" or upper.startswith(("TABLES ", "FULL TABLES")):
            return cls._METADATA_TABLES_REMEDIATION
        if upper in {"DATABASES", "SCHEMAS"} or upper.startswith(("DATABASES ", "SCHEMAS ")):
            return cls._METADATA_SCHEMAS_REMEDIATION
        if upper.startswith(("CREATE TABLE", "COLUMNS", "FIELDS", "INDEX", "KEYS", "TABLE STATUS")):
            return cls._METADATA_STRUCTURE_REMEDIATION
        return cls._SHOW_OTHER_REMEDIATION

    @classmethod
    def _get_metadata_remediation(cls, expr: exp.Expression) -> str | None:
        """为 SHOW/DESCRIBE/PRAGMA 等非破坏性元信息探查语句生成自愈重定向错误文案."""
        root_name = type(expr).__name__

        if isinstance(expr, exp.Show):
            raw_target = expr.this.sql() if isinstance(expr.this, exp.Expression) else str(expr.this or "")
            hint = cls._classify_show_target(raw_target)
            return f"当前操作不是支持的只读查询语句（检测到语句类型: {root_name}）。{hint}"

        if isinstance(expr, exp.Describe):
            if isinstance(expr.this, cls._ALLOWED_QUERY_ROOTS):
                return (
                    f"当前操作不是支持的只读查询语句（检测到语句类型: {root_name}）。"
                    "💡 自愈指引：若需查看 SQL 执行计划，请移除前置 EXPLAIN 并改用 sql_query(sql=..., explain=True)。"
                )
            return (
                f"当前操作不是支持的只读查询语句（检测到语句类型: {root_name}）。"
                f"{cls._METADATA_STRUCTURE_REMEDIATION}"
            )

        if isinstance(expr, exp.Pragma):
            pragma_sql = expr.sql().upper()
            if any(kw in pragma_sql for kw in ("TABLE_INFO", "TABLE_XINFO", "INDEX_LIST", "INDEX_INFO", "FOREIGN_KEY_LIST")):
                hint = cls._METADATA_STRUCTURE_REMEDIATION
            elif "DATABASE_LIST" in pragma_sql:
                hint = cls._METADATA_SCHEMAS_REMEDIATION
            else:
                hint = cls._PRAGMA_OTHER_REMEDIATION
            return f"当前操作不是支持的只读查询语句（检测到语句类型: {root_name}）。{hint}"

        # PostgreSQL 与无方言模式下，sqlglot 会将 SHOW / DESCRIBE 降级解析为 exp.Command
        if isinstance(expr, exp.Command):
            cmd_head = str(expr.this or "").strip().upper()
            if cmd_head == "SHOW":
                arg = expr.args.get("expression")
                arg_text = arg.name if isinstance(arg, exp.Expression) else str(arg or "")
                hint = cls._classify_show_target(arg_text)
                return f"当前操作不是支持的只读查询语句（检测到语句类型: Command/SHOW）。{hint}"
            if cmd_head in {"DESCRIBE", "DESC"}:
                return (
                    "当前操作不是支持的只读查询语句（检测到语句类型: Command/DESCRIBE）。"
                    f"{cls._METADATA_STRUCTURE_REMEDIATION}"
                )

        return None

    @classmethod
    def _parse_and_validate_ast(
        cls,
        sql: str,
        dialect: str | None = None,
        strict_functions: bool = False,
        policy: TableAccessPolicy | None = None,
        default_schema: str | None = None,
    ) -> exp.Expression:
        """内部方法：执行语法树解析、多语句拦截、纯只读性深度校验与表级访问策略检查.

        @param sql: 原始 SQL 文本
        @param dialect: 数据库方言标识（可选）
        @param strict_functions: 是否启用严格纯函数白名单模式（默认 False）
        @param policy: 表级访问策略（可选）
        @param default_schema: 连接默认 Schema（可选）
        @return: 校验合规的 AST 根表达式节点
        @throws SecurityViolationError: 违规时抛出
        """
        stripped = sql.strip().rstrip(";")
        if not stripped:
            raise SecurityViolationError("SQL 查询语句不能为空。")

        norm_dialect = cls._normalize_dialect(dialect)
        try:
            expressions = sqlglot.parse(sql, read=norm_dialect)
        except (ParseError, ValueError) as exc:
            raise SecurityViolationError(f"SQL 语法树解析失败: {exc}") from exc

        valid_expressions = [e for e in expressions if e is not None]
        if not valid_expressions:
            raise SecurityViolationError("SQL 语句未能解析为有效语法树。")

        if len(valid_expressions) > 1:
            raise SecurityViolationError("为防止注入风险，严禁拼接执行多条 SQL 语句。")

        expr = valid_expressions[0]

        # 1. 全链路高危函数与副作用函数校验
        cls._check_dangerous_calls(
            expr,
            strict_functions=strict_functions,
            context_label="只读查询",
        )

        for node in expr.walk():
            # 2. 深度检测锁读修饰符节点
            if isinstance(node, exp.Lock):
                raise SecurityViolationError(cls._LOCK_DISALLOWED_MESSAGE)

            # 3. 深度检测禁止的写入与 DDL 节点
            if isinstance(node, cls._FORBIDDEN_MUTATION_NODES):
                node_name = type(node).__name__
                if isinstance(node, (exp.Insert, exp.Update, exp.Delete, exp.Merge)):
                    raise SecurityViolationError(
                        f"只读查询中禁止包含修改操作（检测到非法节点: {node_name}）。"
                        "💡 自愈指引：sql_query 仅支持安全只读查询；若需执行数据变更，请在开启 --allow-dml 权限后改用 sql_dml 工具下发变更。"
                    )
                if isinstance(node, (exp.Create, exp.Alter, exp.Drop, exp.TruncateTable)):
                    raise SecurityViolationError(
                        f"只读查询中禁止包含结构定义操作（检测到非法节点: {node_name}）。"
                        "💡 自愈指引：若需变更数据表结构，请在开启 --allow-ddl 权限后改用 sql_ddl 工具执行（需开启 --allow-ddl 权限且传入 confirm=True）。"
                    )
                if node is expr and isinstance(node, exp.Command):
                    remediation = cls._get_metadata_remediation(node)
                    if remediation is not None:
                        raise SecurityViolationError(remediation)
                raise SecurityViolationError(
                    f"只读查询中禁止包含修改或结构定义操作（检测到非法节点: {node_name}）。"
                )

        if not isinstance(expr, cls._ALLOWED_QUERY_ROOTS):
            root_name = type(expr).__name__
            if isinstance(expr, (exp.Insert, exp.Update, exp.Delete, exp.Merge)):
                raise SecurityViolationError(
                    f"只读查询中禁止包含修改操作（检测到语句类型: {root_name}）。"
                    "💡 自愈指引：sql_query 仅支持安全只读查询；若需执行数据变更，请在开启 --allow-dml 权限后改用 sql_dml 工具下发变更。"
                )
            if isinstance(expr, (exp.Create, exp.Alter, exp.Drop, exp.TruncateTable)):
                raise SecurityViolationError(
                    f"只读查询中禁止包含结构定义操作（检测到语句类型: {root_name}）。"
                    "💡 自愈指引：若需变更数据表结构，请在开启 --allow-ddl 权限后改用 sql_ddl 工具执行（需开启 --allow-ddl 权限且传入 confirm=True）。"
                )
            remediation = cls._get_metadata_remediation(expr)
            if remediation is not None:
                raise SecurityViolationError(remediation)
            raise SecurityViolationError(
                f"当前操作不是支持的只读查询语句（检测到语句类型: {root_name}）。"
            )

        # 4. 表级与 Schema 级访问控制策略校验
        cls._check_table_access_policy(expr, policy, default_schema=default_schema)

        return expr

    @classmethod
    def validate_read_only(
        cls,
        sql: str,
        dialect: str | None = None,
        strict_functions: bool = False,
        policy: TableAccessPolicy | None = None,
        default_schema: str | None = None,
    ) -> str:
        """纯只读性验证（不追加 LIMIT，供 EXPLAIN 执行计划分析使用）.

        @param sql: 待校验的原始 SQL 文本
        @param dialect: 数据库方言标识（可选）
        @param strict_functions: 是否启用严格纯函数白名单模式（默认 False）
        @param policy: 表级访问策略（可选）
        @param default_schema: 连接默认 Schema（可选）
        @return: 经校验安全的原始 SQL 文本
        @throws SecurityViolationError: 包含写入操作、多语句拼接或语法错误时抛出
        """
        expr = cls._parse_and_validate_ast(
            sql,
            dialect=dialect,
            strict_functions=strict_functions,
            policy=policy,
            default_schema=default_schema,
        )
        norm_dialect = cls._normalize_dialect(dialect)
        return expr.sql(dialect=norm_dialect)

    @classmethod
    def validate_explain_query(
        cls,
        sql: str,
        dialect: str | None = None,
        strict_functions: bool = False,
        policy: TableAccessPolicy | None = None,
        default_schema: str | None = None,
    ) -> str:
        """执行计划语句安全校验：仅在 EXPLAIN 头部检查危险修饰符并强制内层只读性检验.

        防范大模型误用 EXPLAIN ANALYZE / EXPLAIN EXECUTE 造成伴随真实写操作的安全漏洞，
        同时不误杀查询正文中的普通表名、列名或字符串字面量。

        @param sql: 待校验的原始 SQL 文本（允许带或不带 EXPLAIN 前缀）
        @param dialect: 数据库方言标识（可选）
        @param strict_functions: 是否启用严格纯函数白名单模式（默认 False）
        @param policy: 表级访问策略（可选）
        @param default_schema: 连接默认 Schema（可选）
        @return: 剥离修饰符后经 AST 只读校验的安全 SQL 文本
        @throws SecurityViolationError: 包含 ANALYZE/EXECUTE 修饰或底层非只读操作时抛出
        """
        stripped = sql.strip().rstrip(";")
        if not stripped:
            raise SecurityViolationError("SQL 查询语句不能为空。")

        inner_sql = stripped
        if cls._EXPLAIN_LEADING_PATTERN.match(stripped):
            paren_match = cls._EXPLAIN_PAREN_HEADER_PATTERN.match(stripped)
            if paren_match:
                header_part = paren_match.group("opts")
                if cls._DANGEROUS_EXPLAIN_MODIFIERS.search(header_part):
                    raise SecurityViolationError(
                        "EXPLAIN 语句中严禁包含 ANALYZE 或 EXECUTE 等修饰符，防范意外触发真实写入变更。"
                    )
                inner_sql = paren_match.group("body").strip()
            else:
                kw_match = cls._EXPLAIN_KEYWORD_HEADER_PATTERN.match(stripped)
                if kw_match:
                    header_part = kw_match.group("header")
                    if cls._DANGEROUS_EXPLAIN_MODIFIERS.search(header_part):
                        raise SecurityViolationError(
                            "EXPLAIN 语句中严禁包含 ANALYZE 或 EXECUTE 等修饰符，防范意外触发真实写入变更。"
                        )
                    inner_sql = kw_match.group("body").strip()
                else:
                    if cls._DANGEROUS_EXPLAIN_MODIFIERS.search(stripped):
                        raise SecurityViolationError(
                            "EXPLAIN 语句中严禁包含 ANALYZE 或 EXECUTE 等修饰符，防范意外触发真实写入变更。"
                        )
                    inner_sql = cls._EXPLAIN_PREFIX_PATTERN.sub("", stripped).strip()

            if not inner_sql:
                raise SecurityViolationError("EXPLAIN 语句缺少待分析的底层查询内容。")

        return cls.validate_read_only(
            inner_sql,
            dialect=dialect,
            strict_functions=strict_functions,
            policy=policy,
            default_schema=default_schema,
        )

    @classmethod
    def prepare_query(
        cls,
        sql: str,
        limit: int = 100,
        max_rows: int | None = 1000,
        dialect: str | None = None,
        strict_functions: bool = False,
        policy: TableAccessPolicy | None = None,
        default_schema: str | None = None,
    ) -> PreparedQuery:
        """校验 SQL 查询安全性、应用行集硬顶夹紧，并生成含 +1 溢出探针的可执行 SQL.

        @param sql: 待校验的原始 SQL 文本
        @param limit: 缺省 LIMIT 时的默认截断行数（必须 >= 1）
        @param max_rows: 服务端查询行集硬上限（None 或 <=0 表示不额外夹紧）
        @param dialect: 数据库方言标识（可选）
        @param strict_functions: 是否启用严格纯函数白名单模式
        @param policy: 表级访问策略（可选）
        @param default_schema: 连接默认 Schema（可选）
        @return: PreparedQuery 结构体
        """
        if limit <= 0:
            raise SecurityViolationError("limit 参数必须为正整数（>= 1）。")

        expr = cls._parse_and_validate_ast(
            sql,
            dialect=dialect,
            strict_functions=strict_functions,
            policy=policy,
            default_schema=default_schema,
        )
        norm_dialect = cls._normalize_dialect(dialect)
        hard_cap = max_rows if (max_rows is not None and max_rows > 0) else None

        existing_limit_node = expr.args.get("limit")
        if existing_limit_node is None:
            effective_limit = min(limit, hard_cap) if hard_cap is not None else limit
            clamped = hard_cap is not None and limit > hard_cap
            display_expr = cls._apply_limit_value(expr, effective_limit)
            fetch_expr = cls._apply_limit_value(expr, effective_limit + 1)
            return PreparedQuery(
                sql=display_expr.sql(dialect=norm_dialect),
                fetch_sql=fetch_expr.sql(dialect=norm_dialect),
                effective_limit=effective_limit,
                clamped=clamped,
                auto_limited=True,
                probe_overflow=True,
                original_sql_limit=None,
            )

        static_limit = cls._extract_static_limit(expr)
        if static_limit is not None and hard_cap is not None and static_limit > hard_cap:
            display_expr = cls._apply_limit_value(expr, hard_cap)
            fetch_expr = cls._apply_limit_value(expr, hard_cap + 1)
            return PreparedQuery(
                sql=display_expr.sql(dialect=norm_dialect),
                fetch_sql=fetch_expr.sql(dialect=norm_dialect),
                effective_limit=hard_cap,
                clamped=True,
                auto_limited=False,
                probe_overflow=True,
                original_sql_limit=static_limit,
            )

        # 非静态 LIMIT 表达式（如 LIMIT 5000+5000 或子查询）启用硬上限截断探针，防止绕过硬顶
        if static_limit is None and hard_cap is not None:
            rendered = expr.sql(dialect=norm_dialect)
            return PreparedQuery(
                sql=rendered,
                fetch_sql=rendered,
                effective_limit=hard_cap,
                clamped=False,
                auto_limited=False,
                probe_overflow=True,
                original_sql_limit=None,
            )

        rendered = expr.sql(dialect=norm_dialect)
        effective_cap = static_limit if static_limit is not None else hard_cap
        return PreparedQuery(
            sql=rendered,
            fetch_sql=rendered,
            effective_limit=effective_cap,
            clamped=False,
            auto_limited=False,
            probe_overflow=False,
            original_sql_limit=static_limit,
        )

    @classmethod
    def validate_and_rewrite_query(
        cls,
        sql: str,
        limit: int = 100,
        dialect: str | None = None,
        strict_functions: bool = False,
        max_rows: int | None = None,
        policy: TableAccessPolicy | None = None,
        default_schema: str | None = None,
    ) -> str:
        """校验 SQL 查询的只读安全性，并在缺省或超出硬顶时注入/夹紧 LIMIT 截断限制.

        @param sql: 待校验的原始 SQL 文本
        @param limit: 默认追加的安全截断行数（默认 100）
        @param dialect: 数据库方言标识（可选）
        @param strict_functions: 是否启用严格纯函数白名单模式（默认 False）
        @param max_rows: 可选服务端行集硬上限
        @param policy: 表级访问策略（可选）
        @param default_schema: 连接默认 Schema（可选）
        @return: 经 AST 重写且注入 LIMIT 的安全 SQL 语句
        @throws SecurityViolationError: 包含写入操作、多语句拼接或语法错误时抛出
        """
        prepared = cls.prepare_query(
            sql,
            limit=limit,
            max_rows=max_rows,
            dialect=dialect,
            strict_functions=strict_functions,
            policy=policy,
            default_schema=default_schema,
        )
        return prepared.sql

    @classmethod
    def validate_dml_statements(
        cls,
        statements: str | list[str],
        dialect: str | None = None,
        policy: TableAccessPolicy | None = None,
        default_schema: str | None = None,
    ) -> list[str]:
        """校验单条或批量 DML 语句，强制拦截缺少 WHERE 条件、高危副作用函数及越权表访问.

        @param statements: 单条 SQL 或 SQL 语句列表
        @param dialect: 数据库方言标识（可选）
        @param policy: 表级访问策略（可选）
        @param default_schema: 连接默认 Schema（可选）
        @return: 经校验合规的 SQL 语句列表
        @throws SecurityViolationError: 语句缺少 WHERE 条件、非 DML 操作或语法错误时抛出
        """
        # 1. 规格化输入为语句列表
        raw_list = [statements] if isinstance(statements, str) else statements
        if not raw_list:
            raise SecurityViolationError("DML 语句列表不能为空。")

        norm_dialect = cls._normalize_dialect(dialect)
        parsed_exprs: list[exp.Expression] = []

        # 2. 逐条解析语法树（强制每条仅限单语句，严禁分号注入多语句）
        for item in raw_list:
            stripped = item.strip().rstrip(";")
            if not stripped:
                continue
            try:
                exprs = sqlglot.parse(item, read=norm_dialect)
            except (ParseError, ValueError) as exc:
                raise SecurityViolationError(f"DML 语法树解析失败: {exc}") from exc

            valid = [e for e in exprs if e is not None]
            if not valid:
                continue
            if len(valid) > 1:
                raise SecurityViolationError(
                    "为防止多语句注入，单条 SQL 字符串仅允许包含单条独立语句，批量执行请使用语句列表。"
                )
            parsed_exprs.extend(valid)

        if not parsed_exprs:
            raise SecurityViolationError("未能解析出任何有效的 DML 语句。")

        # 3. 校验每一条 DML 语句及其子节点
        for expr in parsed_exprs:
            # 校验顶层是否为合规的 DML 操作
            if not isinstance(expr, cls._ALLOWED_DML_ROOTS):
                raise SecurityViolationError(
                    f"sql_dml 仅允许执行数据增删改操作 (INSERT/UPDATE/DELETE/MERGE)，"
                    f"检测到非法语句类型: {type(expr).__name__}。"
                )

            # 全链路高危函数与副作用函数校验（防借道 DML 读文件/系统执行）
            cls._check_dangerous_calls(expr, strict_functions=False, context_label="DML 操作")

            # MERGE 语句专用守卫：校验 ON 关联条件非空且非恒真
            if isinstance(expr, exp.Merge):
                on_cond = expr.args.get("on")
                if on_cond is None or not on_cond:
                    raise SecurityViolationError("MERGE 语句必须显式指定 ON 关联条件！")
                if cls._is_trivial_true(on_cond):
                    raise SecurityViolationError(
                        "为防止灾难性全表覆写或误改，MERGE 语句的 ON 关联条件禁止为恒真表达式（如 ON 1=1）！"
                    )
                # 递归校验 WHEN 分支中可能附加的过滤条件
                for when in expr.find_all(exp.When):
                    when_cond = when.args.get("condition")
                    if when_cond is not None and cls._is_trivial_true(when_cond):
                        raise SecurityViolationError(
                            "MERGE 匹配分支的附加过滤条件禁止为恒真表达式（如 WHEN MATCHED AND 1=1）！"
                        )

            # 遍历子节点，杜绝任何嵌套 DDL 结构定义
            for node in expr.walk():
                if isinstance(node, cls._FORBIDDEN_DML_NODES):
                    raise SecurityViolationError(
                        f"DML 操作中禁止包含结构定义或破坏性 DDL 语句（检测到非法节点: {type(node).__name__}）。"
                    )

                if isinstance(node, exp.Lock):
                    raise SecurityViolationError(cls._LOCK_DISALLOWED_MESSAGE)

                # 核心防误删护栏：强制拦截缺少 WHERE 条件或退化为恒真条件的独立 UPDATE 与 DELETE
                # (MERGE 语句内部匹配分支由其外层的 ON 关联条件与 WHEN 过滤条件实施安全约束)
                if isinstance(node, (exp.Update, exp.Delete)) and node.find_ancestor(exp.Merge) is None:
                    where_clause = node.args.get("where")
                    op = "UPDATE" if isinstance(node, exp.Update) else "DELETE"
                    if where_clause is None:
                        raise SecurityViolationError(
                            f"为防止灾难性全表误改或误删，{op} 语句必须显式指定 WHERE 条件！"
                        )
                    if cls._is_trivial_true(where_clause.this):
                        raise SecurityViolationError(
                            f"为防止灾难性全表误改或误删，{op} 语句的 WHERE 条件禁止为恒真表达式（如 1=1、true 等）！"
                        )

            # 表级与 Schema 级访问控制策略校验
            cls._check_table_access_policy(expr, policy, default_schema=default_schema)

        return [e.sql(dialect=norm_dialect) for e in parsed_exprs]

    @classmethod
    def validate_ddl_statement(
        cls,
        sql: str,
        dialect: str | None = None,
        policy: TableAccessPolicy | None = None,
        default_schema: str | None = None,
    ) -> str:
        """校验单条 DDL 结构定义语句的安全性与合法性.

        @param sql: 待校验的 DDL 语句
        @param dialect: 数据库方言标识（可选）
        @param policy: 表级访问策略（可选）
        @param default_schema: 连接默认 Schema（可选）
        @return: 经校验安全的 DDL SQL 语句
        @throws SecurityViolationError: 语句非 DDL、拼接多语句或语法错误时抛出
        """
        stripped = sql.strip().rstrip(";")
        if not stripped:
            raise SecurityViolationError("DDL 语句不能为空。")

        norm_dialect = cls._normalize_dialect(dialect)
        try:
            expressions = sqlglot.parse(sql, read=norm_dialect)
        except (ParseError, ValueError) as exc:
            raise SecurityViolationError(f"DDL 语法树解析失败: {exc}") from exc

        valid_expressions = [e for e in expressions if e is not None]
        if not valid_expressions:
            raise SecurityViolationError("未能解析出任何有效的 DDL 语句。")

        if len(valid_expressions) > 1:
            raise SecurityViolationError("为防止多语句注入，严禁拼接执行多条 DDL 语句。")

        expr = valid_expressions[0]
        if not isinstance(expr, cls._ALLOWED_DDL_ROOTS):
            raise SecurityViolationError(
                f"sql_ddl 仅允许执行结构定义变更 (CREATE/ALTER/DROP/TRUNCATE)，"
                f"检测到非法语句类型: {type(expr).__name__}。"
            )

        # 全链路高危函数与副作用函数校验（防 CREATE TABLE AS SELECT pg_read_file(...)）
        cls._check_dangerous_calls(expr, strict_functions=False, context_label="DDL 操作")

        for node in expr.walk():
            if isinstance(node, exp.Lock):
                raise SecurityViolationError(cls._LOCK_DISALLOWED_MESSAGE)

        # 表级与 Schema 级访问控制策略校验
        cls._check_table_access_policy(expr, policy, default_schema=default_schema)

        return expr.sql(dialect=norm_dialect)

    @classmethod
    def detect_full_table_scan(cls, rows: list[dict[str, Any]]) -> bool:
        """启发式探测执行计划输出中是否存在全表扫描特征.

        @param rows: 执行计划行字典列表
        @return: True 若检测到疑似全表扫描，否则 False
        """
        scan_keywords = ("SCAN TABLE", "SEQ SCAN", "TABLE ACCESS FULL", "TABLE SCAN")
        for row in rows:
            row_str = " ".join(str(val) for val in row.values()).upper()
            if any(kw in row_str for kw in scan_keywords):
                return True
            # SQLite 现代语法：SCAN <table_name>
            if "SCAN " in row_str and "SCAN CONSTANT" not in row_str:
                return True
            # MySQL EXPLAIN 中的 type: ALL
            if str(row.get("type", "")).strip().upper() == "ALL":
                return True
        return False


