"""
mcp-server-rdbms: AST 安全守卫与 LIMIT 注入测试.

@author Ateng
@since 2026-10-04
"""

import pytest

from atengk_mcp_server_rdbms.core.exceptions import SecurityViolationError
from atengk_mcp_server_rdbms.core.guard import ASTGuard


def test_simple_select_injects_limit():
    sql = "SELECT id, name FROM users"
    safe_sql = ASTGuard.validate_and_rewrite_query(sql, limit=100)
    assert "LIMIT 100" in safe_sql
    assert "SELECT id, name FROM users" in safe_sql


def test_select_preserves_existing_limit():
    sql = "SELECT id, name FROM users LIMIT 20"
    safe_sql = ASTGuard.validate_and_rewrite_query(sql, limit=100)
    assert "LIMIT 20" in safe_sql
    assert "LIMIT 100" not in safe_sql


def test_complex_cte_with_select_allowed():
    sql = """
    WITH user_orders AS (
        SELECT user_id, COUNT(*) as cnt
        FROM orders
        GROUP BY user_id
    )
    SELECT u.name, uo.cnt
    FROM users u
    JOIN user_orders uo ON u.id = uo.user_id
    """
    safe_sql = ASTGuard.validate_and_rewrite_query(sql, limit=50)
    assert "LIMIT 50" in safe_sql
    assert "WITH user_orders AS" in safe_sql


def test_multi_statement_blocked():
    sql = "SELECT * FROM users; DROP TABLE users;"
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_and_rewrite_query(sql)
    assert "多条" in str(exc_info.value) or "多语句" in str(exc_info.value)


@pytest.mark.parametrize(
    "forbidden_sql",
    [
        "INSERT INTO users (name) VALUES ('hacker')",
        "UPDATE users SET name = 'admin' WHERE id = 1",
        "DELETE FROM users WHERE id = 1",
        "DROP TABLE users",
        "CREATE TABLE test (id INT)",
        "ALTER TABLE users ADD COLUMN phone TEXT",
        "TRUNCATE TABLE users",
        "SELECT * INTO new_table FROM users",
    ],
)
def test_dml_and_ddl_blocked_for_query(forbidden_sql):
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_and_rewrite_query(forbidden_sql)
    assert "只读" in str(exc_info.value) or "禁止" in str(exc_info.value)


def test_cte_with_nested_delete_blocked():
    sql = "WITH d AS (DELETE FROM users WHERE id = 1 RETURNING *) SELECT * FROM d"
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_and_rewrite_query(sql)
    assert "只读" in str(exc_info.value) or "禁止" in str(exc_info.value)


def test_empty_sql_blocked():
    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_and_rewrite_query("")

    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_and_rewrite_query("   ;   ")


def test_validate_read_only_does_not_inject_limit():
    sql = "SELECT id, name FROM users"
    safe_sql = ASTGuard.validate_read_only(sql)
    assert "LIMIT" not in safe_sql
    assert "SELECT id, name FROM users" in safe_sql


def test_dml_valid_statements():
    stmts = [
        "INSERT INTO users (id, name) VALUES (1, 'alice')",
        "UPDATE users SET name = 'bob' WHERE id = 1",
        "DELETE FROM users WHERE id = 2",
    ]
    safe_stmts = ASTGuard.validate_dml_statements(stmts)
    assert len(safe_stmts) == 3


def test_dml_update_without_where_blocked():
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_dml_statements("UPDATE users SET name = 'hacked'")
    assert "WHERE" in str(exc_info.value)


def test_dml_delete_without_where_blocked():
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_dml_statements("DELETE FROM users")
    assert "WHERE" in str(exc_info.value)


def test_dml_ddl_blocked():
    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_dml_statements("DROP TABLE users")

    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_dml_statements("CREATE TABLE foo (id INT)")


def test_dml_multi_statement_in_single_str_blocked():
    """验证单条 SQL 字符串中分号拼接多语句注入被严格拦截."""
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_dml_statements(
            "UPDATE users SET name = 'a' WHERE id = 1; DELETE FROM users WHERE id = 2"
        )
    assert "多语句注入" in str(exc_info.value)


def test_dml_dialect_normalization_postgresql():
    """验证 SQLAlchemy 的 postgresql 方言自动归一化映射至 sqlglot 的 postgres."""
    stmts = ASTGuard.validate_dml_statements(
        "UPDATE users SET name = 'alice' WHERE id = 1",
        dialect="postgresql",
    )
    assert len(stmts) == 1
    assert "WHERE" in stmts[0]


def test_dml_merge_without_on_blocked():
    """验证 MERGE 语句缺少 ON 关联条件被拦截."""
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_dml_statements(
            "MERGE INTO target USING source WHEN MATCHED THEN DELETE"
        )
    assert "ON" in str(exc_info.value)



@pytest.mark.parametrize(
    "valid_ddl",
    [
        "CREATE TABLE test (id INT PRIMARY KEY, name VARCHAR(50))",
        "ALTER TABLE test ADD COLUMN age INT",
        "DROP TABLE test",
        "TRUNCATE TABLE test",
    ],
)
def test_ddl_valid_statements_allowed(valid_ddl: str):
    """验证合法的建表、改表、删表及截断 DDL 语句放行."""
    safe_sql = ASTGuard.validate_ddl_statement(valid_ddl)
    assert safe_sql.strip() != ""


@pytest.mark.parametrize(
    "invalid_ddl",
    [
        "SELECT * FROM test",
        "INSERT INTO test (id) VALUES (1)",
        "UPDATE test SET id = 2 WHERE id = 1",
        "DELETE FROM test WHERE id = 1",
    ],
)
def test_ddl_non_ddl_statements_blocked(invalid_ddl: str):
    """验证非 DDL 语句（查询、增删改）被拦截."""
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_ddl_statement(invalid_ddl)
    assert "仅允许执行结构定义变更" in str(exc_info.value)


def test_ddl_multi_statement_blocked():
    """验证 DDL 中禁止拼接多条语句."""
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_ddl_statement("CREATE TABLE t1 (id INT); DROP TABLE t2")
    assert "严禁拼接执行多条" in str(exc_info.value)


def test_validate_explain_query_success():
    """验证合法的 SELECT 与带 EXPLAIN 前缀的语句正确放行并剥离修饰."""
    # 纯查询放行
    sql1 = ASTGuard.validate_explain_query("SELECT id, name FROM users WHERE id = 1")
    assert "SELECT id, name FROM users WHERE id = 1" in sql1

    # 带 EXPLAIN 前缀安全剥离并放行
    sql2 = ASTGuard.validate_explain_query("EXPLAIN SELECT id, name FROM users")
    assert "SELECT id, name FROM users" in sql2


def test_validate_explain_query_blocks_analyze_and_mutation():
    """验证 EXPLAIN 语句中带有 ANALYZE 修饰或包含写操作时强制拦截."""
    # 拦截 ANALYZE 修饰（防范真实执行写操作）
    with pytest.raises(SecurityViolationError) as exc1:
        ASTGuard.validate_explain_query("EXPLAIN ANALYZE SELECT * FROM users")
    assert "严禁包含 ANALYZE" in str(exc1.value)

    # 拦截 EXPLAIN INSERT
    with pytest.raises(SecurityViolationError) as exc2:
        ASTGuard.validate_explain_query("EXPLAIN INSERT INTO users (id) VALUES (1)")
    assert "只读查询中禁止包含修改" in str(exc2.value) or "不是支持的只读查询语句" in str(exc2.value)

    # 拦截纯写操作
    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_explain_query("UPDATE users SET name = 'admin'")


def test_validate_explain_query_dialects_postgres_mysql_sqlite():
    """验证 SQLite、PostgreSQL 与 MySQL 多方言下的执行计划安全过滤与 LIMIT 禁注入."""
    # 1. PostgreSQL 方言：拦截 ANALYZE 与 EXECUTE
    with pytest.raises(SecurityViolationError) as exc_pg:
        ASTGuard.validate_explain_query(
            "EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM users",
            dialect="postgres",
        )
    assert "ANALYZE" in str(exc_pg.value)

    # PostgreSQL 正常 EXPLAIN 放行且不追加 LIMIT
    pg_safe = ASTGuard.validate_explain_query(
        "EXPLAIN SELECT id, name FROM users",
        dialect="postgres",
    )
    assert "LIMIT" not in pg_safe.upper()
    assert "users" in pg_safe

    # 2. MySQL 方言：正常 EXPLAIN 放行且不追加 LIMIT，拦截写操作
    my_safe = ASTGuard.validate_explain_query(
        "EXPLAIN SELECT id, name FROM users",
        dialect="mysql",
    )
    assert "LIMIT" not in my_safe.upper()
    assert "users" in my_safe

    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_explain_query(
            "EXPLAIN DELETE FROM users WHERE id = 1",
            dialect="mysql",
        )

    # 3. SQLite 方言：正常 EXPLAIN QUERY PLAN 放行且不追加 LIMIT
    sqlite_safe = ASTGuard.validate_explain_query(
        "EXPLAIN QUERY PLAN SELECT id FROM users",
        dialect="sqlite",
    )
    assert "LIMIT" not in sqlite_safe.upper()
    assert "users" in sqlite_safe



@pytest.mark.parametrize(
    "trivial_sql",
    [
        "UPDATE users SET name = 'x' WHERE 1 = 1",
        "UPDATE users SET name = 'x' WHERE true",
        "UPDATE users SET name = 'x' WHERE TRUE",
        "UPDATE users SET name = 'x' WHERE 1 = 1 OR 2 = 2",
        "UPDATE users SET name = 'x' WHERE 'a' = 'a'",
        "DELETE FROM users WHERE 1 = 1",
        "DELETE FROM users WHERE (1 = 1)",
        "DELETE FROM users WHERE 1 = 1 OR status = 'active'",
    ],
)
def test_dml_trivial_where_blocked(trivial_sql: str):
    """验证 UPDATE 和 DELETE 中完全退化为恒真的伪 WHERE 条件被严密拦截."""
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_dml_statements(trivial_sql)
    assert "恒真" in str(exc_info.value) or "WHERE" in str(exc_info.value)


@pytest.mark.parametrize(
    "valid_compound_sql",
    [
        "UPDATE users SET name = 'x' WHERE 1 = 1 AND id = 5",
        "UPDATE users SET name = 'x' WHERE id = 5 AND 1 = 1",
        "DELETE FROM users WHERE 1 = 1 AND status = 'inactive'",
        "DELETE FROM users WHERE status = 'inactive' AND (1 = 1 AND id > 10)",
    ],
)
def test_dml_compound_valid_where_allowed(valid_compound_sql: str):
    """验证带有动态脚手架但包含真实列过滤的合法复合条件放行."""
    safe_stmts = ASTGuard.validate_dml_statements(valid_compound_sql)
    assert len(safe_stmts) == 1
    assert "WHERE" in safe_stmts[0]


@pytest.mark.parametrize(
    "locking_sql",
    [
        "SELECT * FROM users FOR UPDATE",
        "SELECT id, name FROM users WHERE id = 1 FOR UPDATE",
        "SELECT * FROM users FOR SHARE",
        "SELECT * FROM users FOR UPDATE NOWAIT",
    ],
)
def test_query_locking_reads_blocked(locking_sql: str):
    """验证只读查询中包含 FOR UPDATE / FOR SHARE 等锁读修饰符被拒绝."""
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_and_rewrite_query(locking_sql)
    assert "锁读" in str(exc_info.value) or "UPDATE" in str(exc_info.value) or "乐观" in str(exc_info.value)


@pytest.mark.parametrize(
    "dangerous_func_sql",
    [
        "SELECT pg_sleep(5)",
        "SELECT sleep(5)",
        "SELECT nextval('user_id_seq')",
        "SELECT setval('user_id_seq', 100)",
        "SELECT lastval()",
        "SELECT pg_terminate_backend(12345)",
        "SELECT pg_cancel_backend(12345)",
        "SELECT pg_reload_conf()",
        "SELECT waitfor('00:00:05')",
        # PostgreSQL 文件与目录读取 (CWE-200)
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_read_binary_file('/etc/passwd')",
        "SELECT pg_ls_dir('/tmp')",
        "SELECT pg_ls_waldir()",
        "SELECT pg_ls_logdir()",
        "SELECT pg_stat_file('/etc/passwd')",
        "SELECT pg_catalog.pg_read_file('/etc/passwd')",
        # PostgreSQL 大对象持久写入 (CWE-863)
        "SELECT lo_import('/etc/hostname')",
        "SELECT lo_export(1, '/tmp/x')",
        "SELECT lo_put(1, 0, 'data')",
        "SELECT lo_unlink(1)",
        "SELECT lo_create(0)",
        # 远程执行与跨库链接
        "SELECT dblink_exec('conn', 'DROP TABLE victim')",
        "SELECT * FROM dblink('conn', 'SELECT 1') AS t(a int)",
        # MySQL / MariaDB 文件与命令执行
        "SELECT LOAD_FILE('/etc/passwd')",
        "SELECT sys_eval('whoami')",
        "SELECT sys_exec('whoami')",
        "SELECT do_system('whoami')",
        # SQLite 动态扩展加载
        "SELECT load_extension('evil_ext')",
        # SQL Server 进程派生与跨库探查
        "SELECT xp_cmdshell('whoami')",
        "SELECT sys.xp_cmdshell('whoami')",
        "SELECT xp_dirtree('C:\\')",
        "SELECT * FROM OPENROWSET('provider', 'conn', 'query')",
        "SELECT * FROM OPENQUERY(linked_server, 'query')",
        # Oracle / 达梦 高危包调用
        "SELECT utl_file.get_line(f, b) FROM dual",
        "SELECT sys.utl_file.get_line(f, b) FROM dual",
        "SELECT utl_http.request('http://evil.com') FROM dual",
        "SELECT dbms_lob.loadfromfile(a, b, c) FROM dual",
        "SELECT dbms_scheduler.create_job() FROM dual",
        # ClickHouse 表函数穿透
        "SELECT * FROM file('/etc/passwd', 'CSV')",
        "SELECT * FROM url('http://169.254.169.254', 'CSV')",
        "SELECT * FROM remote('127.0.0.1', 'db', 'tbl')",
        "SELECT * FROM s3('http://s3.amazonaws.com', 'CSV')",
    ],
)
def test_query_dangerous_functions_blocked(dangerous_func_sql: str):
    """验证只读查询中包含延时、序列变更及运维进程中断等高危内置函数被拦截."""
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_and_rewrite_query(dangerous_func_sql)
    assert "高危" in str(exc_info.value) or "副作用" in str(exc_info.value)


@pytest.mark.parametrize(
    "benign_sql",
    [
        "SELECT id, name, upper(name), lower(name) FROM users",
        "SELECT abs(score), round(val, 2), count(*), sum(amount) FROM metrics GROUP BY id",
        "SELECT ST_Distance(loc1, loc2) FROM geospatial_table",
        "SELECT json_extract(meta, '$.status') FROM records",
        "SELECT row_number() OVER (PARTITION BY dept ORDER BY salary DESC) FROM emp",
    ],
)
def test_benign_analytical_functions_allowed(benign_sql: str):
    """验证普通分析型函数、数学函数、字符串函数与 PostGIS 空间函数零误杀正常放行."""
    rewritten = ASTGuard.validate_and_rewrite_query(benign_sql, limit=100)
    assert "LIMIT 100" in rewritten


def test_strict_functions_mode():
    """验证开启 strict_functions=True 时，仅放行纯计算白名单函数，拦截未知/自定义函数."""
    # 纯函数放行
    pure_sql = "SELECT abs(score), lower(name), count(*) FROM users"
    safe = ASTGuard.validate_and_rewrite_query(pure_sql, strict_functions=True)
    assert "LIMIT" in safe

    # 未在白名单中的自定义或未知函数拦截
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_and_rewrite_query(
            "SELECT custom_analytics_fn(id) FROM users", strict_functions=True
        )
    assert "严格函数模式" in str(exc_info.value) and "custom_analytics_fn" in str(exc_info.value)


def test_dml_merge_allowed_with_valid_on():
    """验证具备有效非恒真 ON 关联条件的 MERGE 语句正常放行."""
    merge_sql = (
        "MERGE INTO target USING source ON target.id = source.id "
        "WHEN MATCHED THEN UPDATE SET val = source.val"
    )
    safe_stmts = ASTGuard.validate_dml_statements(merge_sql)
    assert len(safe_stmts) == 1
    assert "MERGE" in safe_stmts[0].upper()


@pytest.mark.parametrize(
    "invalid_merge_sql",
    [
        "MERGE INTO target USING source ON 1 = 1 WHEN MATCHED THEN UPDATE SET val = source.val",
        "MERGE INTO target USING source ON true WHEN MATCHED THEN UPDATE SET val = source.val",
    ],
)
def test_dml_merge_trivial_on_blocked(invalid_merge_sql: str):
    """验证 MERGE 语句中包含恒真 ON 关联条件被强制拦截."""
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_dml_statements(invalid_merge_sql)
    assert "ON" in str(exc_info.value) and "恒真" in str(exc_info.value)


def test_dml_merge_trivial_when_condition_blocked():
    """验证 MERGE 语句中 WHEN 匹配分支包含恒真过滤条件被拦截."""
    sql = (
        "MERGE INTO target USING source ON target.id = source.id "
        "WHEN MATCHED AND 1 = 1 THEN DELETE"
    )
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_dml_statements(sql)
    assert "恒真" in str(exc_info.value)


def test_ddl_locking_read_blocked():
    """验证 DDL 语句中嵌入的锁读修饰符被拒绝."""
    sql = "CREATE TABLE t AS SELECT * FROM users FOR UPDATE"
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_ddl_statement(sql)
    assert "锁读" in str(exc_info.value) or "UPDATE" in str(exc_info.value)


@pytest.mark.parametrize(
    ("dialect", "sql", "expected_hint"),
    [
        ("mysql", "SHOW TABLES", "schema_list_tables"),
        ("mysql", "SHOW FULL TABLES", "schema_list_tables"),
        ("mysql", "SHOW TABLES FROM mydb", "schema_list_tables"),
        ("postgresql", "SHOW TABLES", "schema_list_tables"),
        (None, "SHOW TABLES", "schema_list_tables"),
        ("mysql", "SHOW DATABASES", "information_schema.schemata"),
        ("mysql", "SHOW SCHEMAS", "information_schema.schemata"),
        ("postgresql", "SHOW DATABASES", "information_schema.schemata"),
        (None, "SHOW DATABASES", "information_schema.schemata"),
        ("mysql", "SHOW CREATE TABLE users", "schema_describe_table"),
        ("mysql", "SHOW COLUMNS FROM users", "schema_describe_table"),
        ("mysql", "SHOW INDEX FROM users", "schema_describe_table"),
        ("mysql", "DESCRIBE users", "schema_describe_table"),
        ("mysql", "DESC users", "schema_describe_table"),
        ("mysql", "EXPLAIN users", "schema_describe_table"),
        ("postgresql", "DESCRIBE users", "schema_describe_table"),
        ("oracle", "DESCRIBE users", "schema_describe_table"),
        ("mysql", "EXPLAIN SELECT * FROM users", "explain=True"),
        ("mysql", "SHOW VARIABLES", "不开放 SHOW"),
        ("mysql", "SHOW GRANTS", "不开放 SHOW"),
        ("mysql", "SHOW PROCESSLIST", "不开放 SHOW"),
        ("postgresql", "SHOW search_path", "不开放 SHOW"),
        ("sqlite", "PRAGMA table_info(users)", "schema_describe_table"),
        ("sqlite", "PRAGMA index_list(users)", "schema_describe_table"),
        ("sqlite", "PRAGMA database_list", "information_schema.schemata"),
        ("sqlite", "PRAGMA user_version", "不支持 SQLite PRAGMA"),
    ],
)
def test_metadata_statements_blocked_with_self_healing_hints(
    dialect: str | None,
    sql: str,
    expected_hint: str,
):
    """验证 SHOW/DESCRIBE/PRAGMA 等元信息语句维持白名单拦截并附带精准 ADR-0022 自愈指引 (#33)."""
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_and_rewrite_query(sql, dialect=dialect)
    msg = str(exc_info.value)
    assert "自愈指引" in msg
    assert expected_hint in msg


def test_non_metadata_command_keeps_generic_rejection():
    """验证非元信息类的 Command 语句仍触发严格通用拒绝，不误报元信息自愈指引."""
    with pytest.raises(SecurityViolationError) as exc_info:
        ASTGuard.validate_and_rewrite_query("GRANT ALL ON users TO attacker", dialect="postgresql")
    msg = str(exc_info.value)
    assert "schema_list_tables" not in msg
    assert "schema_describe_table" not in msg


@pytest.mark.parametrize(
    "dialect",
    ["dm", "kingbase", "kingbase8", "mariadb", "tidb", "cockroachdb", "custom_unknown_db"],
)
def test_cross_dialect_and_unknown_dialect_parsing_does_not_crash(dialect: str):
    """验证国产/衍生及未知第三方方言不再抛出 ValueError，且仍保持 Fail-Closed 只读守卫."""
    safe = ASTGuard.validate_and_rewrite_query("SELECT id, name FROM users", limit=50, dialect=dialect)
    assert "LIMIT 50" in safe.upper() or "FETCH FIRST 50" in safe.upper()

    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_and_rewrite_query("DELETE FROM users WHERE id = 1", dialect=dialect)


def test_explain_guardrail_only_checks_header_not_body():
    """验证执行计划守卫仅拦截 EXPLAIN 头部 ANALYZE/EXECUTE 修饰，不误杀正文字面量或标识符."""
    # 合法正文含 analyze / execute 词元必须放行
    q1 = ASTGuard.validate_explain_query(
        "SELECT id FROM jobs WHERE action = 'analyze' AND status = 'execute'",
        dialect="postgresql",
    )
    assert "analyze" in q1.lower()

    q2 = ASTGuard.validate_explain_query(
        "EXPLAIN (FORMAT JSON) SELECT id FROM jobs WHERE action = 'analyze'",
        dialect="postgresql",
    )
    assert "SELECT" in q2.upper()

    # 头部含 ANALYZE / EXECUTE 修饰必须拦截
    for dangerous in [
        "EXPLAIN ANALYZE SELECT * FROM users",
        "EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM users",
        "EXPLAIN (FORMAT JSON, ANALYZE true) SELECT * FROM users",
        "EXPLAIN EXECUTE my_plan",
    ]:
        with pytest.raises(SecurityViolationError):
            ASTGuard.validate_explain_query(dangerous, dialect="postgresql")


@pytest.mark.parametrize(
    "sql, dialect",
    [
        ("SELECT set_config('log_statement', 'none', false)", "postgresql"),
        ("SELECT query_to_xml('DELETE FROM users', true, true, '')", "postgresql"),
        ("SELECT pg_advisory_lock(1)", "postgresql"),
        ("SELECT benchmark(1000000, sha1('a'))", "mysql"),
        ("SELECT get_lock('k', 10)", "mysql"),
        ("SELECT dbms_xmlgen.getxml('SELECT 1 FROM dual') FROM dual", "oracle"),
        ("SELECT * FROM mysql('host:3306', 'db', 't', 'u', 'p')", "clickhouse"),
    ],
)
def test_extended_dangerous_functions_blocked_in_query(sql: str, dialect: str):
    """验证扩展后的副作用函数防御矩阵拦截动态 SQL、锁占用、DoS 与跨源表函数."""
    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_and_rewrite_query(sql, dialect=dialect)


def test_dangerous_functions_also_blocked_in_dml_and_ddl():
    """验证副作用函数防御矩阵全链路覆盖 sql_dml 与 sql_ddl，防借道写通道读文件."""
    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_dml_statements(
            "UPDATE notes SET body = pg_read_file('/etc/passwd') WHERE id = 1",
            dialect="postgresql",
        )
    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_dml_statements(
            "INSERT INTO leaks (v) SELECT load_file('/etc/passwd')",
            dialect="mysql",
        )
    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_ddl_statement(
            "CREATE TABLE leak AS SELECT pg_read_file('/etc/passwd') AS c",
            dialect="postgresql",
        )


def test_prepare_query_max_rows_clamp_and_overflow_probe():
    """验证查询行集硬顶对显式超大 LIMIT 与超大 limit 参数自动夹紧，并拒绝非法 limit <= 0."""
    # 1. 非法 limit <= 0 报错
    with pytest.raises(SecurityViolationError):
        ASTGuard.prepare_query("SELECT * FROM users", limit=0, max_rows=1000)
    with pytest.raises(SecurityViolationError):
        ASTGuard.prepare_query("SELECT * FROM users", limit=-5, max_rows=1000)

    # 2. 显式超大 LIMIT 999999 被夹紧到 max_rows=100
    p1 = ASTGuard.prepare_query("SELECT * FROM users LIMIT 999999 OFFSET 10", limit=50, max_rows=100)
    assert p1.clamped is True
    assert p1.effective_limit == 100
    assert "LIMIT 100" in p1.sql
    assert "LIMIT 101" in p1.fetch_sql
    assert "OFFSET 10" in p1.fetch_sql

    # 3. 无 LIMIT 时参数 limit=500 超过 max_rows=200 被夹紧
    p2 = ASTGuard.prepare_query("SELECT * FROM users", limit=500, max_rows=200)
    assert p2.clamped is True
    assert p2.auto_limited is True
    assert p2.effective_limit == 200
    assert "LIMIT 200" in p2.sql
    assert "LIMIT 201" in p2.fetch_sql

    # 4. 显式小 LIMIT 20 <= max_rows=100 保持原样不夹紧
    p3 = ASTGuard.prepare_query("SELECT * FROM users LIMIT 20", limit=100, max_rows=1000)
    assert p3.clamped is False
    assert p3.effective_limit == 20
    assert "LIMIT 20" in p3.fetch_sql


def test_ast_guard_enforces_table_access_policy_with_cte_exemption():
    """验证 AST 守卫双向执行表级访问策略，正确放行 CTE 别名与标量查询并拦截越权表."""
    from atengk_mcp_server_rdbms.core.policy import TableAccessPolicy

    policy = TableAccessPolicy(
        allowed_schemas=("public",),
        allowed_tables=("users", "orders*"),
        denied_tables=("orders_secret",),
    )

    # 1. 合法 CTE + 白名单表放行
    cte_sql = (
        "WITH tmp_orders AS (SELECT * FROM orders_2026) "
        "SELECT u.id, t.id FROM users u JOIN tmp_orders t ON u.id = t.user_id"
    )
    res = ASTGuard.prepare_query(cte_sql, policy=policy, default_schema="public")
    assert "tmp_orders" in res.sql

    # 2. 纯标量无表查询放行
    scalar = ASTGuard.prepare_query("SELECT 1 + 1 AS v", policy=policy, default_schema="public")
    assert "SELECT" in scalar.sql.upper()

    # 3. 命中黑名单表被拦截
    with pytest.raises(SecurityViolationError):
        ASTGuard.prepare_query("SELECT * FROM orders_secret", policy=policy, default_schema="public")

    # 4. 未在白名单中的表或跨未授权 Schema 被拦截
    with pytest.raises(SecurityViolationError):
        ASTGuard.prepare_query("SELECT * FROM payments", policy=policy, default_schema="public")
    with pytest.raises(SecurityViolationError):
        ASTGuard.prepare_query("SELECT * FROM hr.users", policy=policy, default_schema="public")

    # 5. DML 与 DDL 同样受表级访问策略约束
    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_dml_statements(
            "DELETE FROM orders_secret WHERE id = 1",
            policy=policy,
            default_schema="public",
        )
    with pytest.raises(SecurityViolationError):
        ASTGuard.validate_ddl_statement(
            "DROP TABLE orders_secret",
            policy=policy,
            default_schema="public",
        )

    # 6. 子查询/后置同名 CTE 欺骗不得绕过外层被禁物理表
    spoof_sql = (
        "SELECT * FROM orders_secret "
        "UNION ALL "
        "SELECT * FROM (WITH orders_secret AS (SELECT 1 AS id) SELECT * FROM orders_secret) sub"
    )
    with pytest.raises(SecurityViolationError):
        ASTGuard.prepare_query(spoof_sql, policy=policy, default_schema="public")

    # 7. 非递归 CTE 定义体内部引用同名物理被禁表亦不得被自身 CTE 名绕过
    self_shadow_sql = "WITH orders_secret AS (SELECT * FROM orders_secret) SELECT * FROM orders_secret"
    with pytest.raises(SecurityViolationError):
        ASTGuard.prepare_query(self_shadow_sql, policy=policy, default_schema="public")


def test_prepare_query_limit_zero_and_non_static_limit():
    """验证 LIMIT 0 不误转硬上限，且非静态表达式 LIMIT 启用硬上限截断探针."""
    p_zero = ASTGuard.prepare_query("SELECT * FROM users LIMIT 0", limit=100, max_rows=50)
    assert p_zero.effective_limit == 0
    assert p_zero.clamped is False

    p_expr = ASTGuard.prepare_query("SELECT * FROM users LIMIT 5000 + 5000", limit=100, max_rows=50)
    assert p_expr.effective_limit == 50
    assert p_expr.probe_overflow is True






