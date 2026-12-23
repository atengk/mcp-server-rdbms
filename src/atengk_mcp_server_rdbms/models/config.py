"""
mcp-server-rdbms: 服务器运行时配置数据契约模型.

@author Ateng
@since 2026-10-04
"""

from typing import NamedTuple


class ServerRuntimeConfig(NamedTuple):
    """服务器运行时解析配置载荷.

    @author Ateng
    @since 2026-10-04
    """

    config_file: str | None
    db_url: str | None
    allow_dml: bool
    allow_ddl: bool
    transport: str
    host: str
    port: int
    multi_db_urls: dict[str, str] | None = None
    default_db: str | None = None
    audit_log_file: str = "rdbms_mcp_audit.log"
    audit_mode: str = "mutation"
    audit_max_bytes: int = 10 * 1024 * 1024
    audit_backup_count: int = 5
    server_name: str = "mcp-server-rdbms"
    server_instructions: str | None = None
    auth_token: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    cors_origins: tuple[str, ...] = ()
    slow_query_threshold_ms: float = 1000.0
    strict_functions: bool = False
    mask_enabled: bool = True
    mask_columns: tuple[str, ...] = ()
    max_text_length: int = 2048
    max_rows: int = 1000
    default_timeout: float = 30.0
    max_affected_rows: int = 1000
    pool_size: int = 5
    max_overflow: int = 10
    pool_timeout: int = 30
    pool_recycle: int = 3600
    connect_timeout: int = 10
    readonly_dbs: tuple[str, ...] = ()
    allowed_schemas: tuple[str, ...] = ()
    denied_schemas: tuple[str, ...] = ()
    allowed_tables: tuple[str, ...] = ()
    denied_tables: tuple[str, ...] = ()
    require_auth: bool = False
    allow_query_token: bool = True
