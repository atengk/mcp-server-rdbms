"""
mcp-server-rdbms: 数据库表清单与表结构一站式探查测试.

@author Ateng
@since 2026-10-04
"""

from unittest.mock import patch

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import text

from atengk_mcp_server_rdbms.core.connection import ConnectionRegistry
from atengk_mcp_server_rdbms.tools.schema_info import register_schema_tools


@pytest.fixture
def schema_setup():
    registry = ConnectionRegistry()
    registry.register_url("sqlite:///:memory:", name="default")
    engine = registry.get_engine("default")

    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                email TEXT
            );
        """))
        conn.execute(text("""
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                total REAL NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id)
            );
        """))
        conn.execute(text("CREATE INDEX idx_orders_user ON orders(user_id);"))
        conn.execute(text("""
            CREATE VIEW v_user_orders AS
            SELECT u.username, o.total
            FROM users u
            JOIN orders o ON u.id = o.user_id;
        """))
        conn.commit()

    server = MCPServer(name="test-server")
    register_schema_tools(server, registry)
    return server, registry


@pytest.mark.asyncio
async def test_schema_list_tables_basic(schema_setup):
    server, _ = schema_setup
    result = await server.call_tool("schema_list_tables", {})
    data = result.structured_content

    table_names = [t["name"] for t in data["tables"]]
    assert "users" in table_names
    assert "orders" in table_names
    # 验证系统内部表 sqlite_sequence 被自动过滤
    assert "sqlite_sequence" not in table_names
    # 默认不包含视图
    assert "v_user_orders" not in table_names

    # 验证外键拓扑关系：默认 include_foreign_keys 为 False，返回空列表
    assert data["foreign_keys"] == []


@pytest.mark.asyncio
async def test_schema_list_tables_include_foreign_keys(schema_setup):
    server, _ = schema_setup
    result = await server.call_tool("schema_list_tables", {"include_foreign_keys": True})
    data = result.structured_content

    # 显式传入 include_foreign_keys=True 时聚合全库外键
    fks = data["foreign_keys"]
    assert len(fks) >= 1
    fk = next(f for f in fks if f["constrained_table"] == "orders")
    assert fk["constrained_columns"] == ["user_id"]
    assert fk["referred_table"] == "users"
    assert fk["referred_columns"] == ["id"]


@pytest.mark.asyncio
async def test_schema_list_tables_no_fk_queries_by_default(schema_setup):
    server, _ = schema_setup
    from sqlalchemy.engine.reflection import Inspector

    with patch.object(Inspector, "get_foreign_keys") as spy_fks:
        await server.call_tool("schema_list_tables", {})
        assert not spy_fks.called


@pytest.mark.asyncio
async def test_schema_list_tables_pattern_matching(schema_setup):
    server, _ = schema_setup

    # 1. 通配符前缀过滤 "user*"
    res1 = await server.call_tool("schema_list_tables", {"pattern": "user*"})
    names1 = [t["name"] for t in res1.structured_content["tables"]]
    assert "users" in names1
    assert "orders" not in names1

    # 2. 大小写不敏感 "ORDER*"
    res2 = await server.call_tool("schema_list_tables", {"pattern": "ORDER*"})
    names2 = [t["name"] for t in res2.structured_content["tables"]]
    assert "orders" in names2
    assert "users" not in names2

    # 3. 视图通配过滤 "v_*" (需配合 include_views=True)
    res3 = await server.call_tool(
        "schema_list_tables",
        {"include_views": True, "pattern": "v_*"},
    )
    names3 = [t["name"] for t in res3.structured_content["tables"]]
    assert "v_user_orders" in names3
    assert "users" not in names3
    assert "orders" not in names3

    # 4. 无匹配模式返回空列表
    res4 = await server.call_tool("schema_list_tables", {"pattern": "not_exist_*"})
    assert res4.structured_content["tables"] == []



@pytest.mark.asyncio
async def test_schema_list_tables_include_views(schema_setup):
    server, _ = schema_setup
    result = await server.call_tool("schema_list_tables", {"include_views": True})
    data = result.structured_content

    names = [t["name"] for t in data["tables"]]
    assert "v_user_orders" in names
    view_item = next(t for t in data["tables"] if t["name"] == "v_user_orders")
    assert view_item["type"] == "view"


@pytest.mark.asyncio
async def test_schema_list_tables_system_schema_filtered(schema_setup):
    server, _ = schema_setup
    result = await server.call_tool("schema_list_tables", {"schema": "information_schema"})
    data = result.structured_content
    # 系统模式应被过滤，返回空表列表与空外键列表
    assert data["tables"] == []
    assert data["foreign_keys"] == []


@pytest.mark.asyncio
async def test_schema_describe_table_orders(schema_setup):
    server, _ = schema_setup
    result = await server.call_tool("schema_describe_table", {"table_name": "orders"})
    data = result.structured_content

    assert data["table_name"] == "orders"
    col_names = [c["name"] for c in data["columns"]]
    assert "id" in col_names
    assert "user_id" in col_names
    assert "total" in col_names

    # 主键断言
    assert "id" in data["primary_key"]

    # 外键约束断言
    assert len(data["foreign_keys"]) == 1
    fk = data["foreign_keys"][0]
    assert fk["constrained_columns"] == ["user_id"]
    assert fk["referred_table"] == "users"
    assert fk["referred_columns"] == ["id"]

    # 索引断言
    idx_names = [idx["name"] for idx in data["indexes"]]
    assert "idx_orders_user" in idx_names


@pytest.mark.asyncio
async def test_schema_describe_table_not_found(schema_setup):
    server, _ = schema_setup
    with pytest.raises(ToolError) as exc_info:
        await server.call_tool("schema_describe_table", {"table_name": "non_existent"})

    assert "未找到数据表" in str(exc_info.value)
    assert "non_existent" in str(exc_info.value)


@pytest.mark.asyncio
async def test_schema_tools_offloaded_to_threadpool(schema_setup):
    server, _ = schema_setup
    with patch("anyio.to_thread.run_sync", wraps=__import__("anyio").to_thread.run_sync) as spy_run_sync:
        await server.call_tool("schema_list_tables", {})
        assert spy_run_sync.called

    with patch("anyio.to_thread.run_sync", wraps=__import__("anyio").to_thread.run_sync) as spy_run_sync:
        await server.call_tool("schema_describe_table", {"table_name": "users"})
        assert spy_run_sync.called


@pytest.mark.asyncio
async def test_schema_tools_enforce_table_access_policy_and_limit():
    """测试 schema_list_tables 与 schema_describe_table 强制执行表级访问策略及 limit 限制."""
    from atengk_mcp_server_rdbms.core.policy import TableAccessPolicy

    policy = TableAccessPolicy(
        allowed_tables=("users", "orders"),
        denied_tables=("orders",),
    )
    registry = ConnectionRegistry(access_policy=policy)
    registry.register_url("sqlite:///:memory:", name="default")
    engine = registry.get_engine("default")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE orders (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE secret_keys (id INTEGER PRIMARY KEY)"))

    server = MCPServer(name="test-acl-schema")
    register_schema_tools(server, registry)

    # 1. schema_list_tables 仅暴露策略允许的表（orders 被拒绝优先剔除，secret_keys 不在白名单）
    res = await server.call_tool("schema_list_tables", {})
    names = [t["name"] for t in res.structured_content["tables"]]
    assert names == ["users"]

    # 2. schema_describe_table 拦截黑名单与未授权表
    with pytest.raises(ToolError) as exc_denied:
        await server.call_tool("schema_describe_table", {"table_name": "orders"})
    assert "访问策略" in str(exc_denied.value)

    # 3. 验证 limit 参数收敛表清单返回数量
    reg2 = ConnectionRegistry()
    reg2.register_url("sqlite:///:memory:", name="default")
    with reg2.get_engine("default").begin() as conn:
        for i in range(5):
            conn.execute(text(f"CREATE TABLE t_{i} (id INTEGER PRIMARY KEY)"))
    srv2 = MCPServer(name="test-limit-schema")
    register_schema_tools(srv2, reg2)
    limited = await srv2.call_tool("schema_list_tables", {"limit": 2})
    assert len(limited.structured_content["tables"]) == 2

