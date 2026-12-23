"""
mcp-server-rdbms: 动态数据脱敏器单元测试.

@author Ateng
@since 2026-11-07
"""

from decimal import Decimal

from atengk_mcp_server_rdbms.core.masker import DynamicDataMasker


def test_credential_columns_full_mask():
    """测试高危凭据列名全掩码为 ******."""
    masker = DynamicDataMasker()
    row = {
        "password": "plain_password_123",
        "passwd": "hash$123456",
        "pwd": "mypassword",
        "secret": "my_jwt_secret",
        "token": "bearer_abc123",
        "api_key": "custom_api_key",
        "apikey": "another_key",
        "secret_key": "sec_key",
        "private_key": "priv_key",
        "access_key": "acc_key",
        "auth_key": "auth_key",
        "client_secret": "c_sec",
        "credential": "cred",
        "salt": "random_salt",
    }
    masked, cols = masker.mask_row(row)
    for col_name in row:
        assert masked[col_name] == "******"
        assert col_name in cols


def test_status_and_count_columns_exemption():
    """测试具有状态、计数等后缀的衍生列免受凭据全掩码误杀."""
    masker = DynamicDataMasker()
    row = {
        "token_count": 42,
        "is_password_reset": True,
        "has_token": False,
        "password_status": 1,
        "token_num": 5,
        "secret_type": "rsa",
        "phone_type": "mobile",
        "password_flag": 0,
        "token_time": "2026-11-07T12:00:00",
        "password_updated_at": "2026-11-07",
    }
    masked, cols = masker.mask_row(row)
    assert masked == row
    assert cols == []


def test_no_wide_single_word_key():
    """测试常规包含 key 的业务列不被当作凭据列全掩码."""
    masker = DynamicDataMasker()
    row = {
        "sort_key": "asc",
        "partition_key": "p1",
        "cache_key": "user:1001",
        "foreign_key": "fk_id",
        "key": "idx_name",
    }
    masked, cols = masker.mask_row(row)
    assert masked == row
    assert cols == []


def test_privacy_columns_and_value_patterns():
    """测试个人隐私列及值内容特征正则局部保留脱敏."""
    masker = DynamicDataMasker()
    row = {
        "phone": "13812345678",
        "mobile": "15900001111",
        "tel": "18888889999",
        "id_card": "110101199003072345",
        "id_card_15": "110101900307234",
        "email": "zhangsan@example.com",
        "bank_card": "6222021234567890",
        "bigint_phone": 13912345678,
    }
    masked, cols = masker.mask_row(row)
    assert masked["phone"] == "138****5678"
    assert masked["mobile"] == "159****1111"
    assert masked["tel"] == "188****9999"
    assert masked["id_card"] == "110101********2345"
    assert masked["id_card_15"] == "110101*****7234"
    assert masked["email"] == "z***@example.com"
    assert masked["bank_card"] == "6222********7890"
    assert masked["bigint_phone"] == "139****5678"
    assert len(cols) == len(row)


def test_column_alias_bypass_protection():
    """测试使用 SELECT col AS col1 别名重命名时仍能通过值特征正则嗅探并脱敏."""
    masker = DynamicDataMasker()
    row = {
        "col1": "13800138000",
        "col2": "admin@sub.company.org",
        "col3": "sk-proj-1234567890abcdefg",
        "col4": "Bearer secret_jwt_token_123",
        "col5": "ghp_1234567890abcdefghij",
    }
    masked, cols = masker.mask_row(row)
    assert masked["col1"] == "138****8000"
    assert masked["col2"] == "a***@sub.company.org"
    assert masked["col3"] == "sk-***"
    assert masked["col4"] == "Bearer ***"
    assert masked["col5"] == "ghp_***"
    assert set(cols) == {"col1", "col2", "col3", "col4", "col5"}


def test_standard_types_exemption_in_default_rules():
    """测试内置规则下普通短整数、浮点数、布尔值与空值免于误脱敏."""
    masker = DynamicDataMasker()
    row = {
        "id": 101,
        "score": 98.5,
        "ratio": Decimal("0.75"),
        "is_active": True,
        "remark": None,
    }
    masked, cols = masker.mask_row(row)
    assert masked == row
    assert cols == []


def test_custom_mask_columns():
    """测试用户自定义 mask_columns，包含通配符匹配、数值强制掩码与自适应字符串掩码."""
    row = {
        "salary_base": 28500.50,
        "salary_bonus": Decimal("5000.00"),
        "real_name_1": "张",
        "real_name_2": "李四",
        "real_name_3": "王小二",
        "home_address": "北京市海淀区中关村南大街1号",
    }
    masker = DynamicDataMasker(mask_columns=("salary_*", "*name*", "home_address"))
    masked, cols = masker.mask_row(row)

    # 数值类型在自定义列中不豁免，直接掩码为 ******
    assert masked["salary_base"] == "******"
    assert masked["salary_bonus"] == "******"

    # 自适应字符串脱敏
    assert masked["real_name_1"] == "*"
    assert masked["real_name_2"] == "李*"
    assert masked["real_name_3"] == "王*二"
    assert masked["home_address"] == "北京****1号"
    assert set(cols) == {"salary_base", "salary_bonus", "real_name_1", "real_name_2", "real_name_3", "home_address"}


def test_nested_containers_and_json_string_masking():
    """测试嵌套字典、列表及 JSON 字符串穿透脱敏."""
    masker = DynamicDataMasker()
    row = {
        "user_profile": {
            "name": "alice",
            "phone": "13800138000",
            "auth": {"password": "pwd"},
        },
        "contacts": [
            {"email": "contact@example.com"},
            "13911112222",
        ],
        "json_text": '{"token": "xyz", "phone": "13700001111", "status": "ok"}',
    }
    masked, cols = masker.mask_row(row)
    assert masked["user_profile"]["phone"] == "138****8000"
    assert masked["user_profile"]["auth"]["password"] == "******"
    assert masked["contacts"][0]["email"] == "c***@example.com"
    assert masked["contacts"][1] == "139****2222"

    import json
    parsed_json = json.loads(masked["json_text"])
    assert parsed_json["token"] == "******"
    assert parsed_json["phone"] == "137****1111"
    assert parsed_json["status"] == "ok"

    assert set(cols) == {"user_profile", "contacts", "json_text"}


def test_explain_mode_skips_column_name_masking():
    """测试 explain 模式跳过列名脱敏，防止把 MySQL EXPLAIN key 索引列误掩码."""
    masker = DynamicDataMasker()
    row = {
        "id": 1,
        "select_type": "SIMPLE",
        "table": "users",
        "type": "const",
        "possible_keys": "PRIMARY",
        "key": "PRIMARY",
        "key_len": "4",
        "ref": "const",
        "rows": 1,
        "Extra": "",
    }
    # 在 explain 模式下执行
    masked, cols = masker.mask_row(row, is_explain=True)
    assert masked["key"] == "PRIMARY"
    assert cols == []


def test_mask_disabled():
    """测试 mask_enabled=False 时原样返回不脱敏."""
    masker = DynamicDataMasker(enabled=False)
    row = {
        "password": "secret_password",
        "phone": "13800138000",
    }
    masked, cols = masker.mask_row(row)
    assert masked == row
    assert cols == []


def test_snowflake_ids_and_order_numbers_not_falsely_masked():
    """测试 16~19 位雪花主键 ID（即使碰巧通过 Luhn）与非校验流水号不被误脱敏."""
    masker = DynamicDataMasker()
    # 180000000000000008 长度为 18 位且碰巧通过 Luhn 校验
    row = {
        "id": 180000000000000008,
        "order_id": "180000000000000008",
        "trace_id": 184567890123456789,
        "order_no": "202612230001234567",  # 18位，非 Luhn、非合法身份证
        "remark": "流水号 202612230001234567 已完成",
    }
    masked, cols = masker.mask_row(row)
    assert masked == row
    assert cols == []


def test_luhn_and_gb11643_value_sniffing_on_aliased_columns():
    """测试别名列下，合法 Luhn 银行卡与合法 GB 11643 身份证仍能精准嗅探脱敏，伪号不误伤."""
    masker = DynamicDataMasker()
    row = {
        "col_card": "6222021234567894",         # 合法 Luhn 16位卡号
        "col_id18": "11010519491231002X",       # 合法 GB 11643 18位身份证
        "col_fake_id": "110105194912310021",    # 错误校验位，不误伤
        "col_fake_card": "6222021234567891",    # 非 Luhn，不误伤
        "bank_card": "6222021234567891",        # 显式银行卡列：即使测试假校验位也必须脱敏
        "id_card": "110105194912310021",        # 显式身份证列：即使测试假校验位也必须脱敏
    }
    masked, cols = masker.mask_row(row)
    assert masked["col_card"] == "6222********7894"
    assert masked["col_id18"] == "110105********002X"
    assert masked["col_fake_id"] == "110105194912310021"
    assert masked["col_fake_card"] == "6222021234567891"
    assert masked["bank_card"] == "6222********7891"
    assert masked["id_card"] == "110105********0021"
    assert set(cols) == {"col_card", "col_id18", "bank_card", "id_card"}


def test_custom_mask_columns_covers_non_string_types():
    """测试自定义 mask_columns 覆盖 UUID、日期、bytes 与嵌套字典等全部非 None 类型."""
    import uuid
    from datetime import UTC, date, datetime

    masker = DynamicDataMasker(mask_columns=("user_uuid", "birth_*", "raw_bin", "ext_meta"))
    row = {
        "user_uuid": uuid.UUID("12345678-1234-5678-1234-567812345678"),
        "birth_date": date(1995, 6, 15),
        "birth_at": datetime(1995, 6, 15, 8, 30, 0, tzinfo=UTC),
        "raw_bin": b"secret-binary-payload",
        "ext_meta": {"a": 1, "b": "hello"},
    }
    masked, cols = masker.mask_row(row)
    for k in row:
        assert masked[k] == "******"
        assert k in cols


def test_sanitize_multiline_insert_with_commas_and_url_creds():
    """测试含逗号字符串字面量、多行 VALUES 的 INSERT 及连接串凭据净化."""
    masker = DynamicDataMasker()
    sql = (
        "INSERT INTO users (id, note, password, email) VALUES "
        "(1, 'hello, world', 'secPwd#1', 'a@b.com'), "
        "(2, 'it''s, fine', 'secPwd#2', 'c@d.com')"
    )
    sanitized = masker.sanitize_sql_or_error_text(sql)
    assert "secPwd#1" not in sanitized
    assert "secPwd#2" not in sanitized
    assert "hello, world" in sanitized
    assert "it''s, fine" in sanitized
    assert sanitized.count("'******'") == 2

    err = "connect failed: postgresql+psycopg://admin:TopSecret123@db.prod.local:5432/app"
    clean_err = masker.sanitize_sql_or_error_text(err)
    assert "TopSecret123" not in clean_err
    assert "admin:***@db.prod.local" in clean_err

    # 含 password= 文本的 INSERT 与 INSERT OR REPLACE 净化不破坏引号边界
    tricky = "INSERT INTO users (note, password) VALUES ('password = a, b', 'RealSecret99')"
    clean_tricky = masker.sanitize_sql_or_error_text(tricky)
    assert "RealSecret99" not in clean_tricky

    replace_sql = "INSERT OR REPLACE INTO users (id, password) VALUES (1, 'ReplaceSec123')"
    clean_replace = masker.sanitize_sql_or_error_text(replace_sql)
    assert "ReplaceSec123" not in clean_replace

    # 密码内嵌 / 与 @ 的畸形 URL 仍完整脱敏，且 mask_enabled=False 时错误净化依然剥离凭据
    malformed = "error on postgresql+psycopg://admin:p@ss/w#rd@localhost:badport/prod"
    clean_malformed = DynamicDataMasker.sanitize_error_text(malformed, mask_enabled=False)
    assert "p@ss/w#rd" not in clean_malformed
    assert "admin:***@localhost:badport/prod" in clean_malformed


