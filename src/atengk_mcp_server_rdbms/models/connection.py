"""
mcp-server-rdbms: 数据库连接配置与元数据契约定义.

@author Ateng
@since 2026-10-04
"""

from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


@dataclass
class ConnectionProfile:
    """单一目标数据库连接配置声明.

    @author Ateng
    @since 2026-10-04
    """

    name: str
    url: str
    read_only: bool = True
    is_default: bool = False
    mask_enabled: bool | None = None
    mask_columns: tuple[str, ...] = ()
    pool_size: int | None = None
    max_overflow: int | None = None
    pool_timeout: int | None = None
    pool_recycle: int | None = None
    connect_timeout: int | None = None
    max_affected_rows: int | None = None
    allowed_schemas: tuple[str, ...] = ()
    denied_schemas: tuple[str, ...] = ()
    allowed_tables: tuple[str, ...] = ()
    denied_tables: tuple[str, ...] = ()

    @property
    def masked_url(self) -> str:
        """返回密码强脱敏（***）后的安全连接串."""
        try:
            return make_url(self.url).render_as_string(hide_password=True)
        except (ArgumentError, ValueError):
            # 降级防御：贪婪匹配同令牌内最后一个 @ 之前的全部密码字符（兼容密码含 / 或 @），杜绝明文凭据泄露
            import re

            if "@" in self.url and "://" in self.url:
                return re.sub(
                    r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+):([^\s]+)@",
                    r"\1:***@",
                    self.url,
                )
            return self.url

    @property
    def dialect(self) -> str:
        """返回连接所属的方言标识."""
        try:
            return make_url(self.url).get_backend_name()
        except (ArgumentError, ValueError):
            if "://" in self.url:
                scheme = self.url.split("://", 1)[0]
                return scheme.split("+", 1)[0]
            return self.url.split("+", 1)[0]


@dataclass
class ConnectionSummary:
    """已注册数据库连接脱敏清单摘要项契约.

    @author Ateng
    @since 2026-10-04
    """

    name: str
    dialect: str
    url: str
    read_only: bool
    is_default: bool
    mask_enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        """转换为标准字典载荷."""
        return asdict(self)


@dataclass
class DatabaseInfo:
    """数据库运行环境元数据探测结果契约.

    @author Ateng
    @since 2026-10-04
    """

    database: str
    dialect: str
    driver: str
    server_version: str
    current_schema: str
    current_user: str
    connection: str = "default"
    status: str = "connected"

    def to_dict(self) -> dict[str, Any]:
        """转换为标准字典载荷."""
        return asdict(self)

