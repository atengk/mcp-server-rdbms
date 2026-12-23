"""
mcp-server-rdbms: 表级访问策略 (Table Access Policy) 单元测试.

@author Ateng
@since 2026-12-23
"""

import pytest

from atengk_mcp_server_rdbms.core.exceptions import SecurityViolationError
from atengk_mcp_server_rdbms.core.policy import TableAccessPolicy


def test_empty_policy_allows_everything():
    policy = TableAccessPolicy()
    assert policy.is_empty() is True
    assert policy.is_schema_allowed("public") is True
    assert policy.is_table_allowed("users", schema="public") is True


def test_deny_overrides_allow_for_tables_and_schemas():
    policy = TableAccessPolicy(
        allowed_schemas=("public", "analytics"),
        denied_schemas=("analytics",),
        allowed_tables=("user*", "orders"),
        denied_tables=("user_secrets", "*_audit"),
    )
    # 拒绝优先：analytics 同时在白/黑名单中，必须被拒
    assert policy.is_schema_allowed("public") is True
    assert policy.is_schema_allowed("analytics") is False
    assert policy.is_schema_allowed("hr") is False

    # 表白/黑名单与拒绝优先（大小写不敏感）
    assert policy.is_table_allowed("users", schema="public") is True
    assert policy.is_table_allowed("USER_PROFILE", schema="public") is True
    assert policy.is_table_allowed("user_secrets", schema="public") is False
    assert policy.is_table_allowed("USER_SECRETS", schema="public") is False
    assert policy.is_table_allowed("orders", schema="public") is True
    assert policy.is_table_allowed("payments", schema="public") is False
    # 跨未授权 Schema 必须被拒
    assert policy.is_table_allowed("users", schema="hr") is False


def test_qualified_schema_dot_table_pattern():
    policy = TableAccessPolicy(
        allowed_tables=("sales.orders*", "public.users"),
        denied_tables=("sales.orders_secret",),
    )
    assert policy.is_table_allowed("orders_2026", schema="sales") is True
    assert policy.is_table_allowed("orders_secret", schema="sales") is False
    assert policy.is_table_allowed("orders_2026", schema="hr") is False
    assert policy.is_table_allowed("users", schema="public") is True


def test_merge_black_union_and_white_override():
    global_policy = TableAccessPolicy(
        allowed_schemas=("public",),
        denied_schemas=("secret_schema",),
        allowed_tables=("global_*",),
        denied_tables=("*_secret*", "audit_*"),
    )
    conn_policy = TableAccessPolicy(
        allowed_schemas=("erp",),
        denied_schemas=("temp_*",),
        allowed_tables=("orders*", "customers*"),
        denied_tables=("orders_archive", "*_secret*"),
    )
    merged = global_policy.merge_with(conn_policy)

    # 黑名单取并集（去重保序，全局红线不可被绕过）
    assert merged.denied_schemas == ("secret_schema", "temp_*")
    assert merged.denied_tables == ("*_secret*", "audit_*", "orders_archive")

    # 白名单连接级显式配置覆盖全局
    assert merged.allowed_schemas == ("erp",)
    assert merged.allowed_tables == ("orders*", "customers*")

    # 验证生效：全局红线依旧生效，erp 业务表放行，全局白名单不再干扰
    assert merged.is_table_allowed("orders_2026", schema="erp") is True
    assert merged.is_table_allowed("orders_secret", schema="erp") is False
    assert merged.is_table_allowed("global_item", schema="erp") is False


def test_merge_inherits_global_allowlist_when_conn_empty():
    global_policy = TableAccessPolicy(
        allowed_tables=("public_docs",),
        denied_tables=("*_secret*",),
    )
    conn_policy = TableAccessPolicy(denied_tables=("internal_*",))
    merged = global_policy.merge_with(conn_policy)

    assert merged.allowed_tables == ("public_docs",)
    assert merged.denied_tables == ("*_secret*", "internal_*")


def test_check_table_access_raises_security_violation():
    policy = TableAccessPolicy(denied_tables=("salary_*",))
    policy.check_table_access("users", schema="public")

    with pytest.raises(SecurityViolationError) as exc_info:
        policy.check_table_access("salary_records", schema="public")
    assert "salary_records" in str(exc_info.value)
    assert "访问策略" in str(exc_info.value)
