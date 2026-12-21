"""
mcp-server-rdbms: 方言拦截器与驱动缺失诊断测试.

@author Ateng
@since 2026-10-04
"""

from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import NoSuchModuleError, OperationalError

from atengk_mcp_server_rdbms.core.dialect import DialectReadOnlyAdapter, DialectRegistry
from atengk_mcp_server_rdbms.core.exceptions import DriverMissingError


def test_oracle_missing_driver_hint():
    hint = DialectRegistry.get_install_hint("oracle+oracledb://scott:tiger@localhost/xe")
    assert "oracle" in hint
    assert "uv pip install" in hint
    assert 'atengk-mcp-server-rdbms[oracle]' in hint


def test_mssql_missing_driver_hint():
    hint = DialectRegistry.get_install_hint("mssql+pyodbc://localhost/test")
    assert "mssql" in hint
    assert "uv pip install" in hint
    assert 'atengk-mcp-server-rdbms[mssql]' in hint


def test_clickhouse_missing_driver_hint():
    hint = DialectRegistry.get_install_hint("clickhouse+connect://localhost:8123/default")
    assert "clickhouse" in hint
    assert "uv pip install" in hint
    assert 'atengk-mcp-server-rdbms[clickhouse]' in hint


def test_unknown_dialect_hint():
    hint = DialectRegistry.get_install_hint("custom_db://localhost:1234/db")
    assert "custom_db" in hint
    assert "uv pip install" in hint


def test_intercept_raises_driver_missing_error():
    exc = NoSuchModuleError("Can't load plugin: sqlalchemy.dialects:oracle")
    with pytest.raises(DriverMissingError) as exc_info:
        DialectRegistry.intercept("oracle+oracledb://localhost", exc)
    
    assert "oracle" in str(exc_info.value)
    assert "uv pip install" in str(exc_info.value)


def test_dialect_readonly_adapter_sqlite_blocks_writes():
    """验证 SQLite 连接在应用只读会话适配后，引擎底层物理拦截写操作."""
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        applied = DialectReadOnlyAdapter.apply_readonly(conn, "sqlite")
        assert applied is True

        # 验证只读查询正常
        res = conn.execute(text("SELECT 1 AS val")).fetchall()
        assert res[0][0] == 1

        # 验证写操作被 SQLite 引擎底层物理拦截
        with pytest.raises(OperationalError) as exc_info:
            conn.execute(text("CREATE TABLE hack (id INT)"))
        assert "readonly" in str(exc_info.value).lower()


def test_dialect_readonly_adapter_sql_mapping():
    """验证已知主流方言的只读 SQL 指令映射（MySQL 系列采用事务级避免会话污染）."""
    assert "PRAGMA query_only" in DialectReadOnlyAdapter.get_readonly_sql("sqlite")
    assert DialectReadOnlyAdapter.get_reset_sql("sqlite") == "PRAGMA query_only = OFF"
    assert "TRANSACTION READ ONLY" in DialectReadOnlyAdapter.get_readonly_sql("postgresql")
    assert "TRANSACTION READ ONLY" in DialectReadOnlyAdapter.get_readonly_sql("postgres")
    assert DialectReadOnlyAdapter.get_readonly_sql("mysql") == "START TRANSACTION READ ONLY"
    assert DialectReadOnlyAdapter.get_readonly_sql("mariadb") == "START TRANSACTION READ ONLY"
    assert DialectReadOnlyAdapter.get_readonly_sql("tidb") == "START TRANSACTION READ ONLY"
    assert DialectReadOnlyAdapter.get_reset_sql("mysql") is None
    assert "TRANSACTION READ ONLY" in DialectReadOnlyAdapter.get_readonly_sql("oracle")
    assert "readonly = 1" in DialectReadOnlyAdapter.get_readonly_sql("clickhouse")
    assert DialectReadOnlyAdapter.should_invalidate_on_release("clickhouse") is True


def test_dialect_readonly_adapter_sqlite_restore_allows_writes():
    """验证 SQLite 在 restore_readwrite 后解除只读锁并允许后续写入."""
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE demo (id INT)"))

    with engine.connect() as conn:
        assert DialectReadOnlyAdapter.apply_readonly(conn, "sqlite") is True
        with pytest.raises(OperationalError):
            conn.execute(text("INSERT INTO demo VALUES (1)"))
        DialectReadOnlyAdapter.restore_readwrite(conn, "sqlite")

    with engine.begin() as conn:
        conn.execute(text("INSERT INTO demo VALUES (1)"))
        assert conn.execute(text("SELECT COUNT(*) FROM demo")).scalar() == 1


def test_dialect_readonly_adapter_clickhouse_invalidates_without_reset_sql():
    """验证 ClickHouse 不可逆 readonly=1 在释放时直接销毁连接，不发送必报 Code 164 的 SET readonly=0."""
    mock_conn = MagicMock()
    mock_conn.closed = False
    mock_conn.invalidated = False

    DialectReadOnlyAdapter.restore_readwrite(mock_conn, "clickhouse+connect")

    mock_conn.execute.assert_not_called()
    mock_conn.invalidate.assert_called_once()


def test_dialect_readonly_adapter_restore_failure_invalidates_conn():
    """验证复位 SQL 执行失败时销毁物理连接，避免脏连接归还连接池."""
    mock_conn = MagicMock()
    mock_conn.closed = False
    mock_conn.invalidated = False
    mock_conn.execute.side_effect = OperationalError("reset failed", params=None, orig=Exception("boom"))

    DialectReadOnlyAdapter.restore_readwrite(mock_conn, "sqlite")

    mock_conn.invalidate.assert_called_once()


@pytest.mark.parametrize("dialect", ["mysql", "mariadb", "tidb", "postgresql", "oracle", "unknown_db"])
def test_dialect_readonly_adapter_transaction_scoped_skips_reset(dialect: str):
    """验证事务级只读方言无需额外复位 SQL 或销毁连接."""
    mock_conn = MagicMock()
    mock_conn.closed = False
    mock_conn.invalidated = False

    DialectReadOnlyAdapter.restore_readwrite(mock_conn, dialect)

    mock_conn.execute.assert_not_called()
    mock_conn.invalidate.assert_not_called()


def test_dialect_readonly_adapter_graceful_degradation(monkeypatch):
    """验证未知或不支持只读事务的方言在报错时优雅降级并记录警告."""
    mock_conn = MagicMock()
    mock_conn.execute.side_effect = OperationalError("Syntax error", params=None, orig=Exception("bad"))

    applied = DialectReadOnlyAdapter.apply_readonly(mock_conn, "unsupported_db")
    assert applied is False

