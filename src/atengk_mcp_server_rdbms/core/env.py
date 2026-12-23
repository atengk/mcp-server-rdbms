"""
mcp-server-rdbms: 环境变量分层解析与连接串自动拼装器.

@author Ateng
@since 2026-10-04
"""

import argparse
import os
import urllib.parse
from collections.abc import Mapping

from atengk_mcp_server_rdbms.models.config import ServerRuntimeConfig

# 推荐方言与核心驱动映射表（与 dialect.py 保持同步）
DEFAULT_DIALECT_DRIVERS: dict[str, str] = {
    "mysql": "mysql+pymysql",
    "postgres": "postgresql+psycopg",
    "postgresql": "postgresql+psycopg",
    "oracle": "oracle+oracledb",
    "mssql": "mssql+pyodbc",
    "sqlserver": "mssql+pyodbc",
    "sqlite": "sqlite",
    "dm": "dm+dmPython",
    "kingbase": "kingbase8+ksycopg2",
}

# 默认端口映射表
DEFAULT_DIALECT_PORTS: dict[str, int] = {
    "mysql": 3306,
    "postgresql": 5432,
    "postgres": 5432,
    "oracle": 1521,
    "mssql": 1433,
    "sqlserver": 1433,
    "dm": 5236,
    "kingbase": 54321,
}

TRUE_BOOLEAN_STRINGS: frozenset[str] = frozenset({"1", "true", "yes", "on", "t"})
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def is_loopback_host(host: str) -> bool:
    """判断监听主机地址是否为本地回环地址."""
    return host.strip().lower() in LOOPBACK_HOSTS
DEFAULT_SLOW_QUERY_THRESHOLD_MS: float = 1000.0
DEFAULT_MAX_TEXT_LENGTH: int = 2048
DEFAULT_MAX_ROWS: int = 1000
DEFAULT_TIMEOUT_SECONDS: float = 30.0
DEFAULT_MAX_AFFECTED_ROWS: int = 1000
DEFAULT_POOL_SIZE: int = 5
DEFAULT_MAX_OVERFLOW: int = 10
DEFAULT_POOL_TIMEOUT: int = 30
DEFAULT_POOL_RECYCLE: int = 3600
DEFAULT_CONNECT_TIMEOUT: int = 10


def _parse_int_env(
    key: str,
    default: int,
    *,
    arg_value: int | None = None,
    min_value: int | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """解析整型配置项（CLI 参数优先，非法或缺失时安全回退默认值）."""
    val: int
    if arg_value is not None:
        val = arg_value
    else:
        raw = get_env(key, env=env)
        if raw is None:
            val = default
        else:
            try:
                val = int(raw)
            except (ValueError, TypeError):
                val = default
    if min_value is not None:
        return max(min_value, val)
    return val


def _parse_float_env(
    key: str,
    default: float,
    *,
    arg_value: float | None = None,
    min_value: float | None = None,
    env: Mapping[str, str] | None = None,
) -> float:
    """解析浮点配置项（CLI 参数优先，非法或缺失时安全回退默认值）."""
    val: float
    if arg_value is not None:
        val = arg_value
    else:
        raw = get_env(key, env=env)
        if raw is None:
            val = default
        else:
            try:
                val = float(raw)
            except (ValueError, TypeError):
                val = default
    if min_value is not None:
        return max(min_value, val)
    return val


def get_slow_query_threshold_ms(env: Mapping[str, str] | None = None) -> float:
    """获取慢操作自愈判定阈值（毫秒）.

    从 MCP_RDBMS_SLOW_QUERY_THRESHOLD_MS 读取，缺省或格式非法时回退到 1000.0ms.

    @param env: 环境变量映射源，缺省时使用 os.environ
    @return: 慢操作阈值毫秒数
    """
    raw = get_env("MCP_RDBMS_SLOW_QUERY_THRESHOLD_MS", env=env)
    if raw is None:
        return DEFAULT_SLOW_QUERY_THRESHOLD_MS
    try:
        val = float(raw)
        return max(0.0, val)
    except (ValueError, TypeError):
        return DEFAULT_SLOW_QUERY_THRESHOLD_MS


def get_max_text_length(env: Mapping[str, str] | None = None) -> int:
    """获取单字段文本自适应截断字符长度阈值.

    从专属环境变量 MCP_RDBMS_MAX_TEXT_LENGTH 读取，缺省或非数字时回退到 2048.
    若配置为 <= 0，则代表关闭截断限制（全量输出完整文本）.

    @param env: 环境变量映射源，缺省时使用 os.environ
    @return: 单字段最大截断字符数（<=0 表示关闭截断）
    """
    raw = get_env("MCP_RDBMS_MAX_TEXT_LENGTH", env=env)
    if raw is None:
        return DEFAULT_MAX_TEXT_LENGTH
    try:
        return int(raw)
    except (ValueError, TypeError):
        return DEFAULT_MAX_TEXT_LENGTH


def load_dotenv_if_exists(dotenv_path: str = ".env") -> dict[str, str]:
    """自适应加载本地 .env 文件（轻量零第三方依赖）.

    遵循安全防御原则：仅在系统环境中不存在同名键时注入，不覆盖既有环境变量。

    @param dotenv_path: .env 相对或绝对路径，默认当前工作目录下的 .env
    @return: 成功从文件中解析并载入的键值字典
    """
    loaded: dict[str, str] = {}
    if not os.path.isfile(dotenv_path):
        return loaded

    try:
        with open(dotenv_path, encoding="utf-8") as f:
            for line in f:
                raw_line = line.strip()
                if not raw_line or raw_line.startswith("#"):
                    continue
                if "=" not in raw_line:
                    continue
                key, _, val = raw_line.partition("=")
                key = key.strip()
                val = val.strip()
                if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = val
                    loaded[key] = val
    except (OSError, UnicodeDecodeError):
        return loaded

    return loaded


def parse_bool_env(value: str | None) -> bool:
    """宽容布尔值转换器.

    支持 1, true, yes, on, t（不区分大小写与首尾空格）解析为 True.

    @param value: 环境变量原始字符串
    @return: 解析后的布尔值
    """
    if not value:
        return False
    return value.strip().lower() in TRUE_BOOLEAN_STRINGS


def get_env(key: str, env: Mapping[str, str] | None = None) -> str | None:
    """按单一标准键获取环境变量（严格专属命名空间，无兼容别名）.

    @param key: 环境变量名（必须为 MCP_RDBMS_* 前缀规范键）
    @param env: 环境变量映射源，缺省时使用 os.environ
    @return: 命中且非空的值，未命中或空白时返回 None
    """
    source = os.environ if env is None else env
    val = source.get(key)
    if val is not None and val.strip() != "":
        return val.strip()
    return None


def assemble_db_url_from_env(env: Mapping[str, str] | None = None) -> str | None:
    """环境自动拼装器：从环境变量自动组合数据库连接串.

    优先级与规则：
    1. 完整连接串：优先 MCP_RDBMS_DB_URL；
    2. 原子字段拼装：当提供了方言、主机、端口、用户名、密码或库名等任意明确线索时触发组合。
       针对密码中的特殊字符（@, #, :, /, 空格等）自动执行 RFC 1738 安全转义（空格转为 %20），避免手动编码。

    @param env: 环境变量映射源，缺省时使用 os.environ
    @return: 组合完成的 RFC 1738 连接串，若无任何相关配置返回 None
    """
    source = os.environ if env is None else env

    # 1. 优先提取完整 URL（严格限定专属命名空间 MCP_RDBMS_DB_URL）
    full_url = get_env("MCP_RDBMS_DB_URL", env=source)
    if full_url:
        return full_url

    # 2. 提取原子字段（严格限定专属命名空间 MCP_RDBMS_*，杜绝通用无前缀变量）
    dialect_raw = get_env("MCP_RDBMS_DIALECT", env=source)
    host = get_env("MCP_RDBMS_DB_HOST", env=source)
    port_str = get_env("MCP_RDBMS_DB_PORT", env=source)
    user = get_env("MCP_RDBMS_USER", env=source)
    password = get_env("MCP_RDBMS_PASSWORD", env=source)
    database = get_env("MCP_RDBMS_DATABASE", env=source)
    params = get_env("MCP_RDBMS_PARAMS", env=source)

    # 若没有任何字段线索，直接返回 None
    if not any([dialect_raw, host, port_str, user, password, database]):
        return None

    # 规范化方言与驱动
    dialect_clean = dialect_raw.strip().lower() if dialect_raw else ""
    if not dialect_clean:
        # 若未指定方言，若端口为 5432 则推导为 postgresql，否则默认 mysql
        if port_str == "5432":
            dialect_clean = "postgresql"
        else:
            dialect_clean = "mysql"

    driver = DEFAULT_DIALECT_DRIVERS.get(dialect_clean, dialect_raw if dialect_raw else "mysql+pymysql")

    # SQLite 特殊处理
    if dialect_clean == "sqlite" or driver.startswith("sqlite"):
        if not database or database == ":memory:":
            return "sqlite:///:memory:"
        return f"sqlite:///{database}"

    # 处理主机与端口
    target_host = host or "127.0.0.1"
    if port_str:
        try:
            target_port = int(port_str)
        except ValueError:
            target_port = DEFAULT_DIALECT_PORTS.get(dialect_clean, 3306)
    else:
        target_port = DEFAULT_DIALECT_PORTS.get(dialect_clean, 3306)

    # 处理认证授权（核心：特殊字符安全 URL 编码防御，使用 quote 将空格安全转为 %20）
    auth_part = ""
    safe_password: str | None = None
    if password is not None:
        raw_password = urllib.parse.unquote(password)
        safe_password = urllib.parse.quote(raw_password, safe="")

    if user and safe_password is not None:
        auth_part = f"{user}:{safe_password}@"
    elif user:
        auth_part = f"{user}@"
    elif safe_password is not None:
        auth_part = f":{safe_password}@"

    db_part = database or ""
    query_part = f"?{params}" if params else ""

    return f"{driver}://{auth_part}{target_host}:{target_port}/{db_part}{query_part}"


RESERVED_DB_ENV_SUFFIXES: frozenset[str] = frozenset({
    "URL", "HOST", "PORT", "USER", "USERNAME", "PASSWORD", "PASS", "DATABASE", "NAME", "DIALECT", "PARAMS",
})


def extract_multi_db_urls_from_env(
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], str | None]:
    """从环境变量中动态提取多数据库连接与默认库配置（零文件多环境支持）.

    匹配规范：
    1. 动态前缀规则：匹配形如 MCP_RDBMS_DB_<ALIAS>=<URL> 的环境变量（排除 HOST、PORT、USER 等原子保留词）；
    2. 键值列表规则：兼容 MCP_RDBMS_DBS="alias1=url1,alias2=url2" 逗号分隔配置；
    3. 默认库标识：读取 MCP_RDBMS_DEFAULT_DB 或 DEFAULT_DB。

    @param env: 环境变量映射源，缺省时使用 os.environ
    @return: (多连接字典 {alias: url}, 默认库别名 or None)
    """
    source = os.environ if env is None else env
    conns: dict[str, str] = {}

    # 1. 扫描动态前缀 MCP_RDBMS_DB_<ALIAS>
    prefix = "MCP_RDBMS_DB_"
    for key, val in source.items():
        if key.startswith(prefix) and val and val.strip():
            suffix = key[len(prefix):].strip()
            if suffix.upper() not in RESERVED_DB_ENV_SUFFIXES:
                alias = suffix.lower()
                conns[alias] = val.strip()

    # 2. 扫描聚合字符串 MCP_RDBMS_DBS
    dbs_agg = get_env("MCP_RDBMS_DBS", env=source)
    if dbs_agg:
        for item in dbs_agg.split(","):
            if "=" in item:
                k, _, v = item.partition("=")
                k_clean = k.strip().lower()
                v_clean = v.strip()
                if k_clean and v_clean:
                    conns[k_clean] = v_clean

    default_db = get_env("MCP_RDBMS_DEFAULT_DB", env=source)
    default_db_clean = default_db.strip().lower() if default_db else None

    return conns, default_db_clean


def resolve_runtime_config(
    args: argparse.Namespace | None = None,
    env: Mapping[str, str] | None = None,
) -> ServerRuntimeConfig:
    """分层解析服务器全量运行时配置.

    优先级契约：命令行参数 > 环境变量 (严格 MCP_RDBMS_* 单一命名空间) > 默认规范值.

    @param args: 命令行参数对象，若为 None 则全部由环境变量/默认值推导
    @param env: 环境变量映射源，缺省时使用 os.environ
    @return: 解析完成的 ServerRuntimeConfig 实体
    """
    if env is None:
        load_dotenv_if_exists()

    source = os.environ if env is None else env

    arg_config = getattr(args, "config", None) if args else None
    arg_db_url = getattr(args, "db_url", None) if args else None
    arg_allow_dml = bool(getattr(args, "allow_dml", False)) if args else False
    arg_allow_ddl = bool(getattr(args, "allow_ddl", False)) if args else False
    arg_strict_functions = bool(getattr(args, "strict_functions", False)) if args else False
    arg_transport = getattr(args, "transport", None) if args else None
    arg_host = getattr(args, "host", None) if args else None
    arg_port = getattr(args, "port", None) if args else None

    config_file = arg_config or get_env("MCP_RDBMS_CONFIG", env=source)
    db_url = arg_db_url or assemble_db_url_from_env(env=source)
    multi_db_urls, default_db = extract_multi_db_urls_from_env(env=source)

    allow_dml = arg_allow_dml or parse_bool_env(
        get_env("MCP_RDBMS_ALLOW_DML", env=source)
    )
    allow_ddl = arg_allow_ddl or parse_bool_env(
        get_env("MCP_RDBMS_ALLOW_DDL", env=source)
    )
    strict_functions = arg_strict_functions or parse_bool_env(
        get_env("MCP_RDBMS_STRICT_FUNCTIONS", env=source)
    )

    transport = (
        arg_transport
        or get_env("MCP_RDBMS_TRANSPORT", env=source)
        or "stdio"
    )

    host = (
        arg_host
        or get_env("MCP_RDBMS_SERVER_HOST", env=source)
        or "127.0.0.1"
    )

    port_env_str = get_env("MCP_RDBMS_SERVER_PORT", env=source)
    if arg_port is not None:
        port = arg_port
    elif port_env_str:
        try:
            port = int(port_env_str)
        except ValueError:
            port = 8000
    else:
        port = 8000

    arg_audit_log = getattr(args, "audit_log", None) if args else None
    arg_audit_mode = getattr(args, "audit_mode", None) if args else None
    arg_audit_max_bytes = getattr(args, "audit_max_bytes", None) if args else None
    arg_audit_backup_count = getattr(args, "audit_backup_count", None) if args else None

    audit_log_file = (
        arg_audit_log
        or get_env("MCP_RDBMS_AUDIT_LOG_FILE", env=source)
        or "rdbms_mcp_audit.log"
    )

    audit_mode_raw = (
        arg_audit_mode
        or get_env("MCP_RDBMS_AUDIT_MODE", env=source)
        or "mutation"
    )
    audit_mode_clean = str(audit_mode_raw).lower().strip()
    audit_mode = audit_mode_clean if audit_mode_clean in {"mutation", "all", "off"} else "mutation"

    audit_max_bytes_env = get_env("MCP_RDBMS_AUDIT_MAX_BYTES", env=source)
    if arg_audit_max_bytes is not None:
        audit_max_bytes = arg_audit_max_bytes
    elif audit_max_bytes_env:
        try:
            audit_max_bytes = int(audit_max_bytes_env)
        except ValueError:
            audit_max_bytes = 10 * 1024 * 1024
    else:
        audit_max_bytes = 10 * 1024 * 1024

    audit_backup_count_env = get_env("MCP_RDBMS_AUDIT_BACKUP_COUNT", env=source)
    if arg_audit_backup_count is not None:
        audit_backup_count = arg_audit_backup_count
    elif audit_backup_count_env:
        try:
            audit_backup_count = int(audit_backup_count_env)
        except ValueError:
            audit_backup_count = 5
    else:
        audit_backup_count = 5

    arg_server_name = getattr(args, "server_name", None) if args else None
    arg_server_instructions = getattr(args, "server_instructions", None) if args else None
    arg_auth_token = getattr(args, "auth_token", None) if args else None

    server_name = (
        arg_server_name
        or get_env("MCP_RDBMS_SERVER_NAME", env=source)
        or "mcp-server-rdbms"
    )

    server_instructions = (
        arg_server_instructions
        or get_env("MCP_RDBMS_SERVER_INSTRUCTIONS", env=source)
    )

    auth_token = (
        arg_auth_token
        or get_env("MCP_RDBMS_AUTH_TOKEN", env=source)
    )

    arg_allowed_hosts = getattr(args, "allowed_hosts", None) if args else None
    arg_allowed_origins = getattr(args, "allowed_origins", None) if args else None
    arg_cors_origins = getattr(args, "cors_origins", None) if args else None
    arg_no_mask = bool(getattr(args, "no_mask", False)) if args else False
    arg_mask_columns = getattr(args, "mask_columns", None) if args else None

    allowed_hosts = (
        parse_comma_list(arg_allowed_hosts)
        if arg_allowed_hosts
        else parse_comma_list(get_env("MCP_RDBMS_ALLOWED_HOSTS", env=source))
    )
    allowed_origins = (
        parse_comma_list(arg_allowed_origins)
        if arg_allowed_origins
        else parse_comma_list(get_env("MCP_RDBMS_ALLOWED_ORIGINS", env=source))
    )
    cors_origins = (
        parse_comma_list(arg_cors_origins)
        if arg_cors_origins
        else parse_comma_list(get_env("MCP_RDBMS_CORS_ORIGINS", env=source))
    )

    slow_query_threshold_ms = get_slow_query_threshold_ms(env=source)

    mask_enabled_env = get_env("MCP_RDBMS_MASK_ENABLED", env=source)
    if arg_no_mask:
        mask_enabled = False
    elif mask_enabled_env is not None:
        mask_enabled = parse_bool_env(mask_enabled_env)
    else:
        mask_enabled = True

    mask_columns = (
        parse_comma_list(arg_mask_columns)
        if arg_mask_columns
        else parse_comma_list(get_env("MCP_RDBMS_MASK_COLUMNS", env=source))
    )

    arg_max_text_length = getattr(args, "max_text_length", None) if args else None
    max_text_length = _parse_int_env(
        "MCP_RDBMS_MAX_TEXT_LENGTH",
        DEFAULT_MAX_TEXT_LENGTH,
        arg_value=arg_max_text_length,
        env=source,
    )

    arg_max_rows = getattr(args, "max_rows", None) if args else None
    max_rows = _parse_int_env(
        "MCP_RDBMS_MAX_ROWS",
        DEFAULT_MAX_ROWS,
        arg_value=arg_max_rows,
        min_value=1,
        env=source,
    )

    arg_default_timeout = getattr(args, "default_timeout", None) if args else None
    default_timeout = _parse_float_env(
        "MCP_RDBMS_DEFAULT_TIMEOUT",
        DEFAULT_TIMEOUT_SECONDS,
        arg_value=arg_default_timeout,
        min_value=0.001,
        env=source,
    )

    arg_max_affected_rows = getattr(args, "max_affected_rows", None) if args else None
    max_affected_rows = _parse_int_env(
        "MCP_RDBMS_MAX_AFFECTED_ROWS",
        DEFAULT_MAX_AFFECTED_ROWS,
        arg_value=arg_max_affected_rows,
        env=source,
    )

    pool_size = _parse_int_env(
        "MCP_RDBMS_POOL_SIZE", DEFAULT_POOL_SIZE, min_value=1, env=source
    )
    max_overflow = _parse_int_env(
        "MCP_RDBMS_MAX_OVERFLOW", DEFAULT_MAX_OVERFLOW, min_value=0, env=source
    )
    pool_timeout = _parse_int_env(
        "MCP_RDBMS_POOL_TIMEOUT", DEFAULT_POOL_TIMEOUT, min_value=1, env=source
    )
    pool_recycle = _parse_int_env(
        "MCP_RDBMS_POOL_RECYCLE", DEFAULT_POOL_RECYCLE, min_value=-1, env=source
    )
    connect_timeout = _parse_int_env(
        "MCP_RDBMS_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT, min_value=1, env=source
    )

    readonly_dbs = tuple(
        alias.lower()
        for alias in parse_comma_list(get_env("MCP_RDBMS_READONLY_DBS", env=source))
    )
    allowed_schemas = parse_comma_list(get_env("MCP_RDBMS_ALLOWED_SCHEMAS", env=source))
    denied_schemas = parse_comma_list(get_env("MCP_RDBMS_DENIED_SCHEMAS", env=source))
    allowed_tables = parse_comma_list(get_env("MCP_RDBMS_ALLOWED_TABLES", env=source))
    denied_tables = parse_comma_list(get_env("MCP_RDBMS_DENIED_TABLES", env=source))

    arg_require_auth = bool(getattr(args, "require_auth", False)) if args else False
    require_auth = arg_require_auth or parse_bool_env(
        get_env("MCP_RDBMS_REQUIRE_AUTH", env=source)
    )

    arg_no_query_token = bool(getattr(args, "no_query_token", False)) if args else False
    allow_query_token_env = get_env("MCP_RDBMS_ALLOW_QUERY_TOKEN", env=source)
    if arg_no_query_token:
        allow_query_token = False
    elif allow_query_token_env is not None:
        allow_query_token = parse_bool_env(allow_query_token_env)
    else:
        allow_query_token = True

    return ServerRuntimeConfig(
        config_file=config_file,
        db_url=db_url,
        allow_dml=allow_dml,
        allow_ddl=allow_ddl,
        transport=transport,
        host=host,
        port=port,
        multi_db_urls=multi_db_urls,
        default_db=default_db,
        audit_log_file=audit_log_file,
        audit_mode=audit_mode,
        audit_max_bytes=audit_max_bytes,
        audit_backup_count=audit_backup_count,
        server_name=server_name,
        server_instructions=server_instructions,
        auth_token=auth_token,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
        cors_origins=cors_origins,
        slow_query_threshold_ms=slow_query_threshold_ms,
        strict_functions=strict_functions,
        mask_enabled=mask_enabled,
        mask_columns=mask_columns,
        max_text_length=max_text_length,
        max_rows=max_rows,
        default_timeout=default_timeout,
        max_affected_rows=max_affected_rows,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        pool_recycle=pool_recycle,
        connect_timeout=connect_timeout,
        readonly_dbs=readonly_dbs,
        allowed_schemas=allowed_schemas,
        denied_schemas=denied_schemas,
        allowed_tables=allowed_tables,
        denied_tables=denied_tables,
        require_auth=require_auth,
        allow_query_token=allow_query_token,
    )


def parse_comma_list(val: str | None) -> tuple[str, ...]:
    """将逗号分隔的配置字符串解析为规范化的非空元组.

    @param val: 逗号分隔的原始字符串
    @return: 去除首尾空格且非空的不可变字符串元组
    """
    if not val:
        return ()
    items = [item.strip() for item in val.split(",") if item.strip()]
    return tuple(items)

