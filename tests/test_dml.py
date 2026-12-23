"""
mcp-server-rdbms: DML 数据操作、写权限门禁与原子事务回滚测试.

@author Ateng
@since 2026-10-04
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import text

from atengk_mcp_server_rdbms.core.audit import AuditLogger
from atengk_mcp_server_rdbms.core.connection import ConnectionRegistry
from atengk_mcp_server_rdbms.tools.sql_dml import register_dml_tools


@pytest.fixture
def dml_env(tmp_path: Path):
    registry = ConnectionRegistry()
    registry.register_url("sqlite:///:memory:", name="default")
    engine = registry.get_engine("default")

    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                price REAL NOT NULL
            );
        """))
        conn.execute(text("""
            INSERT INTO products (id, name, price) VALUES
            (1, 'apple', 5.0),
            (2, 'banana', 3.0);
        """))
        conn.commit()

    audit_file = tmp_path / "audit.log"
    audit = AuditLogger(log_file=str(audit_file))

    def make_server(allow_dml: bool = False, max_affected_rows: int | None = None):
        server = MCPServer(name="test-server")
        register_dml_tools(
            server,
            registry,
            allow_dml=allow_dml,
            audit=audit,
            max_affected_rows=max_affected_rows,
        )
        return server

    return make_server, registry, audit_file


@pytest.mark.asyncio
async def test_sql_dml_disabled_by_default(dml_env):
    make_server, _, audit_file = dml_env
    server = make_server(allow_dml=False)

    with pytest.raises(ToolError) as exc_info:
        await server.call_tool("sql_dml", {"sql": "INSERT INTO products (id, name, price) VALUES (3, 'orange', 4.0)"})

    err_text = str(exc_info.value)
    assert "只读模式保护" in err_text
    assert "--allow-dml" in err_text

    # 验证未授权尝试亦记录审计
    assert audit_file.exists()
    logs = audit_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(logs) >= 1
    last_log = json.loads(logs[-1])
    assert last_log["status"] == "FAILED"
    assert "duration_ms" in last_log
    assert last_log["duration_ms"] >= 0.0


@pytest.mark.asyncio
async def test_sql_dml_single_and_batch_success(dml_env):
    make_server, registry, audit_file = dml_env
    server = make_server(allow_dml=True)

    # 1. 单条 INSERT
    res1 = await server.call_tool("sql_dml", {"sql": "INSERT INTO products (id, name, price) VALUES (3, 'cherry', 8.0)"})
    data1 = res1.structured_content
    assert data1["success"] is True
    assert data1["statements_executed"] == 1
    assert data1["rows_affected"] == 1

    # 2. 批量 UPDATE 与 DELETE
    batch_sql = [
        "UPDATE products SET price = 5.5 WHERE id = 1",
        "DELETE FROM products WHERE id = 2",
    ]
    res2 = await server.call_tool("sql_dml", {"sql": batch_sql})
    data2 = res2.structured_content
    assert data2["success"] is True
    assert data2["statements_executed"] == 2

    # 验证数据库实际变更
    engine = registry.get_engine("default")
    with engine.connect() as conn:
        p1 = conn.execute(text("SELECT price FROM products WHERE id = 1")).scalar()
        assert p1 == 5.5
        p2 = conn.execute(text("SELECT COUNT(*) FROM products WHERE id = 2")).scalar()
        assert p2 == 0

    # 验证成功审计记录
    logs = audit_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(logs) >= 2
    last_log = json.loads(logs[-1])
    assert last_log["status"] == "SUCCESS"
    assert last_log["rows_affected"] >= 0


@pytest.mark.asyncio
async def test_sql_dml_atomic_batch_rollback_on_failure(dml_env):
    make_server, registry, _ = dml_env
    server = make_server(allow_dml=True)

    # 构造包含主键冲突的批量 SQL：第一条原本会成功，第二条必失败
    failing_batch = [
        "INSERT INTO products (id, name, price) VALUES (10, 'watermelon', 20.0)",
        "INSERT INTO products (id, name, price) VALUES (10, 'duplicate_key', 99.0)",
    ]

    with pytest.raises(ToolError) as exc_info:
        await server.call_tool("sql_dml", {"sql": failing_batch})

    assert "回滚" in str(exc_info.value)

    # 验证第一条操作是否全量回滚，未留脏数据
    engine = registry.get_engine("default")
    with engine.connect() as conn:
        cnt = conn.execute(text("SELECT COUNT(*) FROM products WHERE id = 10")).scalar()
        assert cnt == 0


@pytest.mark.asyncio
async def test_sql_dml_no_where_blocked(dml_env):
    make_server, _, _ = dml_env
    server = make_server(allow_dml=True)

    # UPDATE 无 WHERE 条件被拦截
    with pytest.raises(ToolError) as exc_info:
        await server.call_tool("sql_dml", {"sql": "UPDATE products SET price = 0"})
    assert "WHERE" in str(exc_info.value)

    # DELETE 无 WHERE 条件被拦截
    with pytest.raises(ToolError) as exc_info:
        await server.call_tool("sql_dml", {"sql": "DELETE FROM products"})
    assert "WHERE" in str(exc_info.value)


@pytest.mark.asyncio
async def test_sql_dml_offloaded_to_threadpool(dml_env):
    make_server, _, _ = dml_env
    server = make_server(allow_dml=True)

    with patch("anyio.to_thread.run_sync", wraps=__import__("anyio").to_thread.run_sync) as spy_run_sync:
        await server.call_tool("sql_dml", {"sql": "UPDATE products SET price = 9.9 WHERE id = 1"})
        assert spy_run_sync.called


@pytest.mark.asyncio
async def test_sql_dml_semicolon_injection_blocked(dml_env):
    make_server, _, _ = dml_env
    server = make_server(allow_dml=True)

    with pytest.raises(ToolError) as exc_info:
        await server.call_tool(
            "sql_dml",
            {"sql": "UPDATE products SET price = 1 WHERE id = 1; DELETE FROM products WHERE id = 2"},
        )
    assert "单条独立语句" in str(exc_info.value)


@pytest.mark.asyncio
async def test_sql_dml_trivial_where_blocked(dml_env):
    make_server, _, _ = dml_env
    server = make_server(allow_dml=True)

    with pytest.raises(ToolError) as exc_info:
        await server.call_tool("sql_dml", {"sql": "UPDATE products SET price = 0 WHERE 1 = 1"})
    assert "恒真" in str(exc_info.value) or "WHERE" in str(exc_info.value)


@pytest.mark.asyncio
async def test_sql_dml_compound_valid_where_allowed(dml_env):
    make_server, registry, _ = dml_env
    server = make_server(allow_dml=True)

    res = await server.call_tool(
        "sql_dml",
        {"sql": "UPDATE products SET price = 9.9 WHERE 1 = 1 AND id = 1"},
    )
    assert res.structured_content["success"] is True
    assert res.structured_content["rows_affected"] == 1

    engine = registry.get_engine("default")
    with engine.connect() as conn:
        p1 = conn.execute(text("SELECT price FROM products WHERE id = 1")).scalar()
        assert p1 == 9.9


@pytest.mark.asyncio
async def test_sql_dml_metrics_db_and_warning(dml_env):
    """测试 sql_dml 正确返回 duration_ms、db 与 warning 契约."""
    make_server, _, _ = dml_env
    server = make_server(allow_dml=True)

    res = await server.call_tool(
        "sql_dml",
        {"sql": "INSERT INTO products (id, name, price) VALUES (3, 'cherry', 8.0)"},
    )
    data = res.structured_content
    assert data["success"] is True
    assert isinstance(data["duration_ms"], float)
    assert data["duration_ms"] == round(data["duration_ms"], 2)
    assert data["db"] == "default"
    assert data["warning"] is None


@pytest.mark.asyncio
async def test_sql_dml_slow_operation_warning(dml_env):
    """测试 sql_dml 耗时超阈值时给出自愈预警."""
    make_server, _, _ = dml_env
    server = make_server(allow_dml=True)

    with patch("atengk_mcp_server_rdbms.tools.sql_dml.get_slow_query_threshold_ms", return_value=0.0):
        res = await server.call_tool(
            "sql_dml",
            {"sql": "UPDATE products SET price = 10.0 WHERE id = 1"},
        )
    data = res.structured_content
    assert data["warning"] is not None
    assert "当前变更耗时较长" in data["warning"]


@pytest.mark.asyncio
async def test_sql_dml_large_affected_rows_warning(dml_env):
    """测试在放宽熔断上限后，sql_dml 影响行数大于 1000 时提示分批提交."""
    make_server, registry, _ = dml_env
    server = make_server(allow_dml=True, max_affected_rows=2000)

    # 批量插入 1005 条数据
    engine = registry.get_engine("default")
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO products (id, name, price) VALUES (:id, :name, :price)"),
            [{"id": i, "name": f"item_{i}", "price": 1.0} for i in range(10, 1015)],
        )

    res = await server.call_tool(
        "sql_dml",
        {"sql": "UPDATE products SET price = 2.0 WHERE id >= 10"},
    )
    data = res.structured_content
    assert data["rows_affected"] > 1000
    assert data["warning"] is not None
    assert "当前变更影响行数较大" in data["warning"]


@pytest.mark.asyncio
async def test_sql_dml_dry_run_rolls_back_and_still_requires_permission(dml_env):
    """测试变更演练模式 (dry_run=True) 测算精确影响行数后强制回滚，且仍受 --allow-dml 约束."""
    make_server, registry, audit_file = dml_env

    # 1. 未开启 --allow-dml 时 dry_run=True 依然被拦截
    ro_server = make_server(allow_dml=False)
    with pytest.raises(ToolError) as exc_ro:
        await ro_server.call_tool(
            "sql_dml",
            {"sql": "UPDATE products SET price = 99.0 WHERE id = 1", "dry_run": True},
        )
    assert "只读模式保护" in str(exc_ro.value)

    # 2. 开启 --allow-dml 时演练执行并无条件回滚
    rw_server = make_server(allow_dml=True)
    res = await rw_server.call_tool(
        "sql_dml",
        {"sql": "UPDATE products SET price = 99.0 WHERE id = 1", "dry_run": True},
    )
    data = res.structured_content
    assert data["success"] is True
    assert data["dry_run"] is True
    assert data["committed"] is False
    assert data["rows_affected"] == 1

    # 数据库真实值未被修改
    engine = registry.get_engine("default")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT price FROM products WHERE id = 1")).scalar() == 5.0

    # 审计流水记录了 dry_run=True
    last_entry = json.loads(audit_file.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert last_entry["dry_run"] is True
    assert last_entry["status"] == "SUCCESS"


@pytest.mark.asyncio
async def test_sql_dml_max_affected_rows_circuit_breaker_rolls_back(dml_env):
    """测试变更行数熔断器超限时全量自动回滚并记录含实际行数的 FAILED 审计."""
    make_server, registry, audit_file = dml_env
    server = make_server(allow_dml=True, max_affected_rows=5)

    engine = registry.get_engine("default")
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO products (id, name, price) VALUES (:id, :name, :price)"),
            [{"id": i, "name": f"p_{i}", "price": 1.0} for i in range(10, 20)],
        )

    with pytest.raises(ToolError) as exc_info:
        await server.call_tool(
            "sql_dml",
            {"sql": "UPDATE products SET price = 88.0 WHERE id >= 10"},
        )
    assert "变更行数熔断保护" in str(exc_info.value)

    # 确认事务已全量回滚
    with engine.connect() as conn:
        updated_cnt = conn.execute(text("SELECT COUNT(*) FROM products WHERE price = 88.0")).scalar()
        assert updated_cnt == 0

    last_entry = json.loads(audit_file.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert last_entry["status"] == "FAILED"
    assert last_entry["rows_affected"] == 10


@pytest.mark.asyncio
async def test_sql_dml_unknown_db_wrapped_in_tool_error_and_audited(dml_env):
    """测试传入不存在的 db 别名时规范抛出 ToolError 并记入失败审计（且耗时保留两位小数）."""
    make_server, _, audit_file = dml_env
    server = make_server(allow_dml=True)

    with pytest.raises(ToolError) as exc_info:
        await server.call_tool(
            "sql_dml",
            {"sql": "UPDATE products SET price = 1.0 WHERE id = 1", "db": "ghost_db"},
        )
    assert "ghost_db" in str(exc_info.value)

    last_entry = json.loads(audit_file.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert last_entry["status"] == "FAILED"
    assert last_entry["db"] == "ghost_db"
    assert last_entry["duration_ms"] == round(last_entry["duration_ms"], 2)


@pytest.mark.asyncio
async def test_sql_dml_yaml_per_db_max_affected_rows_and_no_ghost_commit(tmp_path: Path):
    """验证单库 YAML max_affected_rows 覆写生效及超时取消信号阻断幽灵提交."""
    import threading

    from atengk_mcp_server_rdbms.core.exceptions import QueryTimeoutError
    from atengk_mcp_server_rdbms.server import create_server
    from atengk_mcp_server_rdbms.tools.sql_dml import _execute_dml_sync

    db_file = tmp_path / "strict.db"
    cfg_file = tmp_path / "conns.yaml"
    cfg_file.write_text(
        f"""
default: strict_db
connections:
  strict_db:
    url: "sqlite:///{db_file.as_posix()}"
    read_only: false
    max_affected_rows: 1
""",
        encoding="utf-8",
    )
    reg = ConnectionRegistry.from_file(cfg_file, max_affected_rows=1000)
    eng = reg.get_engine("strict_db")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE t (id INT PRIMARY KEY, v INT)"))
        conn.execute(text("INSERT INTO t VALUES (1, 1), (2, 1)"))

    # 通过 create_server 不传覆盖值时，YAML 的 max_affected_rows=1 必须生效
    server = create_server(reg, allow_dml=True)
    with pytest.raises(ToolError) as exc_info:
        await server.call_tool("sql_dml", {"sql": "UPDATE t SET v = 9 WHERE id >= 1"})
    assert "变更行数熔断保护" in str(exc_info.value)

    # 取消信号已置位时禁止提交，杜绝幽灵提交
    cancel_evt = threading.Event()
    cancel_evt.set()
    with pytest.raises(QueryTimeoutError):
        _execute_dml_sync(
            eng,
            ["UPDATE t SET v = 99 WHERE id = 1"],
            cancelled_event=cancel_evt,
        )
    with eng.connect() as conn:
        assert conn.execute(text("SELECT v FROM t WHERE id = 1")).scalar() == 1
    reg.close_all()




