"""
mcp-server-rdbms: 数据库连接注册表与引擎生命周期管理.

@author Ateng
@since 2026-10-04
"""

import logging
import threading
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, NoSuchModuleError, SQLAlchemyError

from atengk_mcp_server_rdbms.core.dialect import DialectRegistry
from atengk_mcp_server_rdbms.core.exceptions import ConnectionNotFoundError
from atengk_mcp_server_rdbms.core.policy import TableAccessPolicy
from atengk_mcp_server_rdbms.models.connection import ConnectionProfile

logger = logging.getLogger(__name__)


class ConnectionRegistry:
    """连接注册表：管理数据库连接配置、引擎生命周期与多库路由定位.

    @author Ateng
    @since 2026-10-04
    """

    def __init__(
        self,
        profiles: list[ConnectionProfile] | None = None,
        mask_enabled: bool = True,
        mask_columns: tuple[str, ...] | list[str] = (),
        pool_size: int = 5,
        max_overflow: int = 10,
        pool_timeout: int = 30,
        pool_recycle: int = 3600,
        connect_timeout: int = 10,
        max_affected_rows: int = 1000,
        access_policy: TableAccessPolicy | None = None,
    ) -> None:
        self._profiles: dict[str, ConnectionProfile] = {}
        self._engines: dict[str, Engine] = {}
        self._lock = threading.Lock()
        self._default_alias: str | None = None
        self.mask_enabled: bool = mask_enabled
        self.mask_columns: tuple[str, ...] = tuple(mask_columns)
        self.pool_size: int = max(1, pool_size)
        self.max_overflow: int = max(0, max_overflow)
        self.pool_timeout: int = max(1, pool_timeout)
        self.pool_recycle: int = pool_recycle
        self.connect_timeout: int = max(1, connect_timeout)
        self.max_affected_rows: int = max_affected_rows
        self.access_policy: TableAccessPolicy = access_policy or TableAccessPolicy()

        if profiles:
            for profile in profiles:
                self.register(profile)

    @property
    def default_alias(self) -> str:
        """返回当前默认连接别名."""
        return self._default_alias or "default"

    def register(self, profile: ConnectionProfile) -> None:
        """注册一个数据库连接配置.

        @param profile: 连接配置模型
        """
        self._profiles[profile.name] = profile
        if profile.is_default or self._default_alias is None:
            self._default_alias = profile.name

    def register_url(
        self,
        url: str,
        name: str = "default",
        is_default: bool = True,
        read_only: bool = False,
        mask_enabled: bool | None = None,
        mask_columns: tuple[str, ...] | list[str] = (),
    ) -> ConnectionProfile:
        """通过 URL 便捷注册单个数据库连接.

        @param url: 数据库连接串
        @param name: 连接别名
        @param is_default: 是否设为默认连接
        @param read_only: 是否只读模式
        @param mask_enabled: 是否单独覆盖脱敏开关状态
        @param mask_columns: 连接专属脱敏列配置
        @return: 注册后的 ConnectionProfile
        """
        profile = ConnectionProfile(
            name=name,
            url=url,
            read_only=read_only,
            is_default=is_default,
            mask_enabled=mask_enabled,
            mask_columns=tuple(mask_columns),
        )
        self.register(profile)
        return profile

    @classmethod
    def from_file(
        cls,
        path: str | Path,
        mask_enabled: bool = True,
        mask_columns: tuple[str, ...] | list[str] = (),
        pool_size: int = 5,
        max_overflow: int = 10,
        pool_timeout: int = 30,
        pool_recycle: int = 3600,
        connect_timeout: int = 10,
        max_affected_rows: int = 1000,
        access_policy: TableAccessPolicy | None = None,
    ) -> "ConnectionRegistry":
        """从 YAML 或 JSON 配置文件加载并构建连接注册表.

        @param path: 配置文件路径
        @param mask_enabled: 全局动态数据脱敏开关
        @param mask_columns: 全局敏感列模式
        @param pool_size: 全局默认连接池核心容量
        @param max_overflow: 全局默认连接池最大溢出数
        @param pool_timeout: 全局默认获取连接等待超时（秒）
        @param pool_recycle: 全局默认空闲连接回收周期（秒）
        @param connect_timeout: 全局默认建连超时（秒）
        @param max_affected_rows: 全局默认单次 DML 最大允许影响行数
        @param access_policy: 全局表级访问策略
        @return: 初始化就绪的 ConnectionRegistry 实例
        @throws FileNotFoundError: 配置文件不存在时抛出
        @throws TypeError: 配置文件格式不合法时抛出
        """
        config_path = Path(path)
        if not config_path.exists():
            raise FileNotFoundError(f"数据库配置文件不存在: {config_path}")

        text_content = config_path.read_text(encoding="utf-8")
        try:
            import yaml

            data = yaml.safe_load(text_content)
        except ImportError:
            import json

            data = json.loads(text_content)

        if not isinstance(data, dict):
            raise TypeError(f"配置文件顶层格式必须为映射字典，当前为: {type(data).__name__}")

        registry = cls(
            mask_enabled=mask_enabled,
            mask_columns=mask_columns,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
            pool_recycle=pool_recycle,
            connect_timeout=connect_timeout,
            max_affected_rows=max_affected_rows,
            access_policy=access_policy,
        )
        default_name = data.get("default")
        raw_conns = data.get("connections", {})

        # 支持字典格式：connections: { name: { url: ... } }
        if isinstance(raw_conns, dict):
            for name, item in raw_conns.items():
                if isinstance(item, dict) and "url" in item:
                    registry.register(cls._build_profile_from_item(name, item, default_name))
        # 支持列表格式：connections: [ { name: ..., url: ... } ]
        elif isinstance(raw_conns, list):
            for item in raw_conns:
                if isinstance(item, dict) and "name" in item and "url" in item:
                    registry.register(cls._build_profile_from_item(str(item["name"]), item, default_name))

        # 若配置文件顶层显式指定了 default，则以其为准
        if default_name and default_name in registry._profiles:
            registry._default_alias = default_name

        return registry

    @staticmethod
    def _parse_str_tuple(raw: Any) -> tuple[str, ...]:
        """将配置项中的字符串或列表统一规整为非空元组."""
        if isinstance(raw, str):
            return tuple(c.strip() for c in raw.split(",") if c.strip())
        if isinstance(raw, (list, tuple)):
            return tuple(str(c).strip() for c in raw if str(c).strip())
        return ()

    @staticmethod
    def _parse_optional_int(raw: Any) -> int | None:
        """解析可选整型配置字段."""
        if raw is None or isinstance(raw, bool):
            return None
        try:
            return int(raw)
        except (ValueError, TypeError):
            return None

    @classmethod
    def _build_profile_from_item(
        cls,
        name: str,
        item: dict[str, Any],
        default_name: str | None,
    ) -> ConnectionProfile:
        """从配置项字典中抽取并构建 ConnectionProfile 实例."""
        raw_mask_enabled = item.get("mask_enabled")
        mask_enabled = bool(raw_mask_enabled) if raw_mask_enabled is not None else None
        mask_cols = cls._parse_str_tuple(item.get("mask_columns"))

        return ConnectionProfile(
            name=name,
            url=str(item["url"]),
            read_only=bool(item.get("read_only", True)),
            is_default=(name == default_name) or bool(item.get("is_default", False)),
            mask_enabled=mask_enabled,
            mask_columns=mask_cols,
            pool_size=cls._parse_optional_int(item.get("pool_size")),
            max_overflow=cls._parse_optional_int(item.get("max_overflow")),
            pool_timeout=cls._parse_optional_int(item.get("pool_timeout")),
            pool_recycle=cls._parse_optional_int(item.get("pool_recycle")),
            connect_timeout=cls._parse_optional_int(item.get("connect_timeout")),
            max_affected_rows=cls._parse_optional_int(item.get("max_affected_rows")),
            allowed_schemas=cls._parse_str_tuple(item.get("allowed_schemas")),
            denied_schemas=cls._parse_str_tuple(item.get("denied_schemas")),
            allowed_tables=cls._parse_str_tuple(item.get("allowed_tables")),
            denied_tables=cls._parse_str_tuple(item.get("denied_tables")),
        )

    def _resolve_name(self, name: str | None) -> str:
        """解析目标连接别名，缺省时使用默认连接."""
        if name is None or name == "":
            return self.default_alias
        return name

    def get_profile(self, name: str | None = None) -> ConnectionProfile:
        """获取指定名称的连接配置.

        @param name: 连接别名，为 None 时获取默认连接
        @return: ConnectionProfile
        @throws ConnectionNotFoundError: 未找到对应连接
        """
        target_name = self._resolve_name(name)
        if target_name not in self._profiles:
            raise ConnectionNotFoundError(
                target_name,
                available_profiles=list(self._profiles.keys()),
            )
        return self._profiles[target_name]

    def is_read_only(self, name: str | None = None) -> bool:
        """检查目标数据库连接是否处于独立只读保护状态.

        @param name: 连接别名
        @return: True 为只读保护，False 为允许修改
        """
        profile = self.get_profile(name)
        return profile.read_only

    def get_effective_masking(self, name: str | None = None) -> tuple[bool, tuple[str, ...]]:
        """获取目标数据库连接实际生效的脱敏状态与脱敏列配置.

        @param name: 连接别名，为 None 时获取默认连接
        @return: (是否启用脱敏, 脱敏列元组)
        """
        profile = self.get_profile(name)
        enabled = profile.mask_enabled if profile.mask_enabled is not None else self.mask_enabled
        merged_cols = tuple(dict.fromkeys((*self.mask_columns, *profile.mask_columns)))
        return enabled, merged_cols

    def get_effective_policy(self, name: str | None = None) -> TableAccessPolicy:
        """获取目标数据库连接实际生效的表级访问策略（黑名单并集、白名单连接级覆盖）.

        @param name: 连接别名，为 None 时获取默认连接
        @return: 合并后的 TableAccessPolicy 实例
        """
        profile = self.get_profile(name)
        conn_policy = TableAccessPolicy(
            allowed_schemas=profile.allowed_schemas,
            denied_schemas=profile.denied_schemas,
            allowed_tables=profile.allowed_tables,
            denied_tables=profile.denied_tables,
        )
        return self.access_policy.merge_with(conn_policy)

    def get_effective_max_affected_rows(self, name: str | None = None) -> int:
        """获取目标数据库连接实际生效的变更影响行数熔断上限（<=0 表示关闭限制）."""
        profile = self.get_profile(name)
        if profile.max_affected_rows is not None:
            return profile.max_affected_rows
        return self.max_affected_rows

    def sanitize_error_for_db(self, err_text: str, name: str | None = None) -> str:
        """结合目标连接脱敏策略统一净化返回给调用方的底层报错文案（始终强制剥离 URL/密钥凭据）."""
        from atengk_mcp_server_rdbms.core.masker import DynamicDataMasker

        try:
            mask_en, mask_cols = self.get_effective_masking(name)
        except ConnectionNotFoundError:
            mask_en, mask_cols = self.mask_enabled, self.mask_columns
        return DynamicDataMasker.sanitize_error_text(
            err_text, mask_enabled=mask_en, mask_columns=mask_cols
        )

    @staticmethod
    def resolve_default_schema(
        engine: Engine,
        *,
        policy: TableAccessPolicy | None = None,
    ) -> str | None:
        """推导引擎默认 Schema，用于表级访问策略的隐式模式校验（冷启动含 Schema 策略时按需探查）."""
        default_schema = engine.dialect.default_schema_name
        if default_schema:
            return str(default_schema)
        dialect_lower = engine.dialect.name.lower()
        if dialect_lower in {"mysql", "mariadb", "tidb"} and engine.url.database:
            return str(engine.url.database)
        if dialect_lower == "sqlite":
            return "main"

        needs_schema = policy is not None and (
            bool(policy.allowed_schemas)
            or bool(policy.denied_schemas)
            or any("." in p for p in (*policy.allowed_tables, *policy.denied_tables))
        )
        if needs_schema:
            try:
                from sqlalchemy import inspect as sa_inspect

                inspected_schema = sa_inspect(engine).default_schema_name
                if inspected_schema:
                    return str(inspected_schema)
            except SQLAlchemyError as exc:
                logger.debug("冷启动探测默认 Schema 降级: %s", exc)
        return None

    @staticmethod
    def _is_sqlite_memory_url(url_str: str) -> bool:
        """判断连接串是否为 SQLite 内存数据库（兼容 sqlite:// 与 sqlite+pysqlite:///:memory:）."""
        try:
            parsed = make_url(url_str)
            if parsed.get_backend_name() != "sqlite":
                return False
            db = parsed.database
            if db in (None, "", ":memory:"):
                return True
            return db.startswith("file:") and "mode=memory" in db
        except (ArgumentError, ValueError):
            return url_str.strip() in {"sqlite://", "sqlite:///:memory:"}

    @staticmethod
    def _build_connect_args(url_str: str, connect_timeout: int) -> dict[str, Any]:
        """按方言安全构造底层驱动建连超时参数（URL 已显式指定时不覆盖）."""
        try:
            parsed = make_url(url_str)
            backend = parsed.get_backend_name().lower()
            query_keys = {k.lower() for k in parsed.query}
        except (ArgumentError, ValueError):
            return {}

        if backend == "sqlite":
            args: dict[str, Any] = {"check_same_thread": False}
            if "timeout" not in query_keys:
                args["timeout"] = connect_timeout
            return args

        if backend in {
            "postgresql",
            "postgres",
            "kingbase",
            "kingbase8",
            "cockroachdb",
            "mysql",
            "mariadb",
            "tidb",
            "clickhouse",
        }:
            if "connect_timeout" not in query_keys:
                return {"connect_timeout": connect_timeout}
            return {}

        if backend == "mssql":
            if "timeout" not in query_keys and "connection timeout" not in query_keys:
                return {"timeout": connect_timeout}
            return {}

        if backend == "oracle":
            if "tcp_connect_timeout" not in query_keys:
                return {"tcp_connect_timeout": connect_timeout}
            return {}

        return {}

    def get_engine(self, name: str | None = None) -> Engine:
        """获取目标数据库连接的同步 SQLAlchemy 引擎（线程安全懒加载缓存模式）.

        @param name: 连接别名，为 None 时使用默认连接
        @return: Engine 实例
        @throws ConnectionNotFoundError: 未找到指定别名
        @throws DriverMissingError: 缺少数据库驱动时拦截并抛出安装指引
        """
        target_name = self._resolve_name(name)
        existing = self._engines.get(target_name)
        if existing is not None:
            return existing

        with self._lock:
            existing = self._engines.get(target_name)
            if existing is not None:
                return existing

            profile = self.get_profile(target_name)
            eff_pool_size = max(1, profile.pool_size if profile.pool_size is not None else self.pool_size)
            eff_max_overflow = max(
                0, profile.max_overflow if profile.max_overflow is not None else self.max_overflow
            )
            eff_pool_timeout = max(
                1, profile.pool_timeout if profile.pool_timeout is not None else self.pool_timeout
            )
            eff_pool_recycle = (
                profile.pool_recycle if profile.pool_recycle is not None else self.pool_recycle
            )
            eff_connect_timeout = max(
                1,
                profile.connect_timeout
                if profile.connect_timeout is not None
                else self.connect_timeout,
            )

            # 尝试创建引擎，捕获模块/驱动缺失异常并提供友好指引
            try:
                engine_kwargs: dict[str, Any] = {
                    "pool_pre_ping": True,
                }
                if self._is_sqlite_memory_url(profile.url):
                    # SQLite 内存库使用 StaticPool 避免多线程并发隔离丢失数据
                    from sqlalchemy.pool import StaticPool

                    engine_kwargs["poolclass"] = StaticPool
                    engine_kwargs["connect_args"] = {"check_same_thread": False}
                else:
                    engine_kwargs["pool_size"] = eff_pool_size
                    engine_kwargs["max_overflow"] = eff_max_overflow
                    engine_kwargs["pool_timeout"] = eff_pool_timeout
                    if eff_pool_recycle >= 0:
                        engine_kwargs["pool_recycle"] = eff_pool_recycle
                    connect_args = self._build_connect_args(profile.url, eff_connect_timeout)
                    if connect_args:
                        engine_kwargs["connect_args"] = connect_args

                engine = create_engine(profile.url, **engine_kwargs)
                self._engines[target_name] = engine
                return engine
            except (NoSuchModuleError, ModuleNotFoundError) as exc:
                DialectRegistry.intercept(profile.url, exc)
                raise  # intercept 内部会抛出异常，此处防御保留

    def list_profiles(self) -> list[ConnectionProfile]:
        """返回全部已注册连接配置列表（无连接时返回空列表 []）.

        @return: list[ConnectionProfile]
        """
        return list(self._profiles.values())

    def get_summaries(self) -> list[dict[str, Any]]:
        """返回全部已注册连接的只读脱敏清单摘要字典列表.

        @return: 连接摘要字典列表，无连接时返回空列表 []
        """
        profiles = self.list_profiles()
        if not profiles:
            return []
        default_alias = self.default_alias
        from atengk_mcp_server_rdbms.models.connection import ConnectionSummary

        return [
            ConnectionSummary(
                name=p.name,
                dialect=p.dialect,
                url=p.masked_url,
                read_only=p.read_only,
                is_default=(p.name == default_alias),
                mask_enabled=self.get_effective_masking(p.name)[0],
            ).to_dict()
            for p in profiles
        ]

    def close_all(self) -> None:
        """释放并关闭全部已创建的数据库引擎与连接池."""
        with self._lock:
            for engine in self._engines.values():
                try:
                    engine.dispose()
                except SQLAlchemyError as exc:
                    logger.warning("释放数据库引擎连接时发生异常: %s", exc)
            self._engines.clear()
