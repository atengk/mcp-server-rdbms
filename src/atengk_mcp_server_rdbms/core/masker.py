"""
mcp-server-rdbms: 动态数据脱敏器核心引擎 (Dynamic Data Masker).

@author Ateng
@since 2026-11-07
"""

import fnmatch
import json
import re
from datetime import date as _date
from typing import Any


class DynamicDataMasker:
    """动态数据脱敏器：基于列名匹配与值内容特征嗅探的双模驱动脱敏引擎.

    @author Ateng
    @since 2026-11-07
    """

    # 内置高危凭据列名词素（全掩码为 ******）
    CREDENTIAL_KEYWORDS: frozenset[str] = frozenset({
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "secret_key",
        "private_key",
        "access_key",
        "auth_key",
        "client_secret",
        "credential",
        "salt",
    })

    # 状态/计数列豁免词缀（前缀与后缀）
    EXEMPT_PREFIXES: tuple[str, ...] = ("is_", "has_")
    EXEMPT_SUFFIXES: tuple[str, ...] = (
        "_count",
        "_num",
        "_status",
        "_state",
        "_type",
        "_flag",
        "_time",
        "_at",
        "_date",
    )

    # 内置个人隐私列名词素
    PRIVACY_KEYWORDS: frozenset[str] = frozenset({
        "phone",
        "mobile",
        "tel",
        "id_card",
        "identity_card",
        "id_no",
        "email",
        "bank_card",
        "card_no",
    })

    # 显式银行卡与身份证隐私列词素（命中时按对应形态直接脱敏，不强求校验位通过）
    BANK_CARD_KEYWORDS: frozenset[str] = frozenset({"bank_card", "card_no"})
    ID_CARD_KEYWORDS: frozenset[str] = frozenset({"id_card", "identity_card", "id_no"})

    # 常见主键/分布式流水标识列豁免（防雪花 ID 碰巧通过 Luhn 校验被误脱敏）
    ID_EXEMPT_EXACT: frozenset[str] = frozenset({"id", "uid", "tid", "sn", "ts", "timestamp"})
    ID_EXEMPT_SUFFIXES: tuple[str, ...] = ("_id", "_uid", "_tid", "_sn", "_ts", "_timestamp")

    # 18 位中国居民身份证 GB 11643 (ISO 7064 MOD 11-2) 权重与校验映射表
    _ID18_WEIGHTS: tuple[int, ...] = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    _ID18_CHECK_MAP: str = "10X98765432"

    # 预编译正则特征
    # 1. 中国大陆手机号（11位，前3后4）
    _RE_PHONE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
    # 2. 中国大陆身份证号（18位/15位）
    _RE_ID_CARD_18 = re.compile(r"(?<!\d)([1-9]\d{5})\d{8}(\d{3}[\dXx])(?!\d)")
    _RE_ID_CARD_15 = re.compile(r"(?<!\d)([1-9]\d{5})\d{5}(\d{4})(?!\d)")
    # 3. 电子邮箱
    _RE_EMAIL = re.compile(r"(?i)\b([a-z0-9_.+-])[a-z0-9_.+-]*(@[a-z0-9-]+(?:\.[a-z0-9-]+)+)\b")
    # 4. 银行卡号（16~19位数字）
    _RE_BANK_CARD = re.compile(r"(?<!\d)(\d{4})\d{8,11}(\d{4})(?!\d)")
    # 5. 高危密钥字面量与 URL 明文凭据
    _RE_SK = re.compile(r"(?<!\w)(sk-[A-Za-z0-9_-]{12,})(?!\w)")
    _RE_GHP = re.compile(r"(?<!\w)(ghp_[A-Za-z0-9]{16,})(?!\w)")
    _RE_AKIA = re.compile(r"(?<!\w)(AKIA[0-9A-Z]{16})(?!\w)")
    _RE_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")
    _RE_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")
    _RE_URL_CRED = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+):([^\s]+)@")

    # SQL 语句与日志中常见键值赋值及报错搭配正则
    _RE_SQL_ASSIGN = re.compile(
        r"(?i)\b(password|passwd|pwd|secret|token|api_key|apikey|secret_key|private_key|access_key|auth_key|client_secret|credential|salt)\s*(=|:=|=>)\s*('[^']*'|\"[^\"]*\"|[^\s,;)]+)"
    )
    _RE_JSON_KEY_VAL = re.compile(
        r"(?i)(\"(?:password|passwd|pwd|secret|token|api_key|apikey|secret_key|private_key|access_key|auth_key|client_secret|credential|salt)\")\s*:\s*(\"[^\"]*\"|'[^']*'|[^\s,}]+)"
    )
    _RE_KEYWORD_VAL = re.compile(
        r"(?i)\b(password|passwd|pwd|secret|token)\s+('[^']*'|\"[^\"]*\")"
    )
    _RE_INSERT_HEAD = re.compile(
        r"(?i)\bINSERT\s+(?:(?:OR\s+(?:REPLACE|IGNORE|ABORT|ROLLBACK|FAIL)\s+)|(?:IGNORE\s+))?(?:INTO\s+)?[^\s(]+\s*\(([^)]+)\)\s*VALUES\s*",
        re.DOTALL,
    )

    def __init__(
        self,
        enabled: bool = True,
        mask_columns: tuple[str, ...] | list[str] = (),
    ) -> None:
        """初始化动态数据脱敏器.

        @param enabled: 是否启用脱敏（默认 True）
        @param mask_columns: 用户显式配置的敏感列模式元组
        """
        self.enabled = enabled
        self.mask_columns: tuple[str, ...] = tuple(
            c.strip() for c in mask_columns if c and c.strip()
        )
        self._custom_assign_res: list[re.Pattern[str]] = []
        self._custom_json_res: list[re.Pattern[str]] = []
        if self.mask_columns:
            for col in self.mask_columns:
                if "*" not in col and "?" not in col:
                    col_esc = re.escape(col)
                    self._custom_assign_res.append(
                        re.compile(
                            rf"(?i)\b({col_esc})\s*(=|:=|=>)\s*('[^']*'|\"[^\"]*\"|[^\s,;)]+)"
                        )
                    )
                    self._custom_json_res.append(
                        re.compile(
                            rf'(?i)("?{col_esc}"?)\s*:\s*("[^"]*"|\'[^\']*\'|[^\s,}}]+)'
                        )
                    )

    @classmethod
    def adaptive_mask_string(cls, val: str) -> str:
        """自适应首尾保留掩码算法.

        @param val: 待脱敏字符串
        @return: 掩码处理后的安全字符串
        """
        length = len(val)
        if length == 0:
            return ""
        if length == 1:
            return "*"
        if length == 2:
            return val[0] + "*"
        if 3 <= length <= 6:
            return val[0] + "*" * (length - 2) + val[-1]
        return val[:2] + "****" + val[-2:]

    def matches_custom_column(self, col_name: str) -> bool:
        """检查列名是否命中用户自定义 mask_columns 配置.

        @param col_name: 待检测列名
        @return: True 为命中自定义配置，False 为未命中
        """
        if not self.mask_columns:
            return False
        col_clean = col_name.strip().lower()
        for pat in self.mask_columns:
            pat_clean = pat.lower()
            if "*" in pat_clean or "?" in pat_clean:
                if fnmatch.fnmatchcase(col_clean, pat_clean):
                    return True
            else:
                if (
                    pat_clean == col_clean
                    or f"_{pat_clean}" in col_clean
                    or f"{pat_clean}_" in col_clean
                ):
                    return True
        return False

    def is_credential_column(self, col_name: str) -> bool:
        """检查列名是否为内置高危凭据列（排查状态/计数词缀与宽泛单字 key）.

        @param col_name: 待检测列名
        @return: True 为凭据列，False 为否
        """
        col_clean = col_name.strip().lower()

        # 检查是否包含状态、计数等豁免词缀
        if any(col_clean.startswith(p) for p in self.EXEMPT_PREFIXES):
            return False
        if any(col_clean.endswith(s) for s in self.EXEMPT_SUFFIXES):
            return False

        # 分词或词素匹配
        # 特别排查：禁用裸词 key（如 key, sort_key, foreign_key, cache_key 等）
        for kw in self.CREDENTIAL_KEYWORDS:
            if kw == col_clean or f"_{kw}" in col_clean or f"{kw}_" in col_clean:
                return True
        return False

    @classmethod
    def is_valid_luhn(cls, digits: str) -> bool:
        """校验 16~19 位纯数字串是否通过银行卡 Luhn 校验和且非全同退化数字."""
        if not digits.isdigit() or not (16 <= len(digits) <= 19):
            return False
        if len(set(digits)) == 1:
            return False
        total = 0
        reverse_digits = digits[::-1]
        for idx, ch in enumerate(reverse_digits):
            n = ord(ch) - 48
            if idx % 2 == 1:
                n *= 2
                if n > 9:
                    n -= 9
            total += n
        return total % 10 == 0

    @classmethod
    def is_valid_cn_id18(cls, code: str) -> bool:
        """校验 18 位中国居民身份证合法出生日期与 GB 11643 (ISO 7064 MOD 11-2) 末位校验码."""
        if len(code) != 18 or not code[:17].isdigit() or code[0] == "0":
            return False
        try:
            year = int(code[6:10])
            month = int(code[10:12])
            day = int(code[12:14])
            if not (1900 <= year <= 2099):
                return False
            _date(year, month, day)
        except ValueError:
            return False
        weighted = sum(int(code[i]) * w for i, w in enumerate(cls._ID18_WEIGHTS))
        expected = cls._ID18_CHECK_MAP[weighted % 11]
        return code[17].upper() == expected

    @classmethod
    def is_valid_cn_id15(cls, code: str) -> bool:
        """校验 15 位一代身份证号合法出生月日区间."""
        if len(code) != 15 or not code.isdigit() or code[0] == "0":
            return False
        try:
            year = 1900 + int(code[6:8])
            month = int(code[8:10])
            day = int(code[10:12])
            _date(year, month, day)
            return True
        except ValueError:
            return False

    @classmethod
    def is_identifier_exempt_column(cls, col_name: str | None) -> bool:
        """判断列名是否为常见主键/分布式 ID/时间戳标识列（豁免银行卡与纯数值身份证嗅探）."""
        if not col_name:
            return False
        col_clean = col_name.strip().lower()
        return col_clean in cls.ID_EXEMPT_EXACT or col_clean.endswith(cls.ID_EXEMPT_SUFFIXES)

    @classmethod
    def _matches_keywords(cls, col_name: str, keywords: frozenset[str]) -> bool:
        col_clean = col_name.strip().lower()
        if any(col_clean.startswith(p) for p in cls.EXEMPT_PREFIXES):
            return False
        if any(col_clean.endswith(s) for s in cls.EXEMPT_SUFFIXES):
            return False
        return any(
            kw == col_clean or f"_{kw}" in col_clean or f"{kw}_" in col_clean
            for kw in keywords
        )

    def is_privacy_column(self, col_name: str) -> bool:
        """检查列名是否为内置个人隐私列.

        @param col_name: 待检测列名
        @return: True 为隐私列，False 为否
        """
        return self._matches_keywords(col_name, self.PRIVACY_KEYWORDS)

    def _mask_explicit_privacy_value(self, val_str: str, col_name: str) -> str | None:
        """当列名显式声明为 bank_card / id_card 等隐私列时，按对应形态直接脱敏（不强求校验位）."""
        stripped = val_str.strip()
        if (
            self._matches_keywords(col_name, self.BANK_CARD_KEYWORDS)
            and stripped.isdigit()
            and 16 <= len(stripped) <= 19
        ):
            return stripped[:4] + "*" * (len(stripped) - 8) + stripped[-4:]
        if self._matches_keywords(col_name, self.ID_CARD_KEYWORDS):
            if len(stripped) == 18 and stripped[:17].isdigit() and stripped[17] in "0123456789Xx":
                return f"{stripped[:6]}********{stripped[-4:]}"
            if len(stripped) == 15 and stripped.isdigit():
                return f"{stripped[:6]}*****{stripped[-4:]}"
        return None

    def mask_text_patterns(self, text_val: str, *, skip_numeric_card_id: bool = False) -> str:
        """对纯文本内容运行正则特征嗅探并执行局部掩码（银行卡 Luhn + 身份证 GB 11643 校验）.

        @param text_val: 原始文本字符串
        @param skip_numeric_card_id: 主键/流水标识列场景下跳过纯数字银行卡与身份证嗅探
        @return: 经正则脱敏后的文本
        """
        res = text_val

        # 1. PEM 私钥块 & URL 明文凭据
        res = self._RE_PEM.sub("-----BEGIN PRIVATE KEY...***", res)
        res = self._RE_URL_CRED.sub(r"\1:***@", res)
        # 2. Bearer 令牌
        res = self._RE_BEARER.sub("Bearer ***", res)
        # 3. 常见 API Key 前缀字面量
        res = self._RE_SK.sub("sk-***", res)
        res = self._RE_GHP.sub("ghp_***", res)
        res = self._RE_AKIA.sub("AKIA***", res)

        # 4. 电子邮箱
        res = self._RE_EMAIL.sub(r"\1***\2", res)

        if not skip_numeric_card_id:
            # 5. 身份证号（18位强制日期 + GB 11643 校验码；15位强制合法月日）
            def _mask_id18(match: re.Match[str]) -> str:
                full = match.group(0)
                if self.is_valid_cn_id18(full):
                    return f"{full[:6]}********{full[-4:]}"
                return full

            def _mask_id15(match: re.Match[str]) -> str:
                full = match.group(0)
                if self.is_valid_cn_id15(full):
                    return f"{full[:6]}*****{full[-4:]}"
                return full

            res = self._RE_ID_CARD_18.sub(_mask_id18, res)
            res = self._RE_ID_CARD_15.sub(_mask_id15, res)

            # 6. 银行卡号（16-19位，强制 Luhn 校验和，防雪花 ID 与订单号误伤）
            def _mask_bank(match: re.Match[str]) -> str:
                full = match.group(0)
                if self.is_valid_luhn(full):
                    return full[:4] + "*" * (len(full) - 8) + full[-4:]
                return full

            res = self._RE_BANK_CARD.sub(_mask_bank, res)

        # 7. 手机号（11位）
        res = self._RE_PHONE.sub(r"\1****\2", res)

        return res

    @staticmethod
    def _advance_quoted(text: str, idx: int, quote_char: str) -> int:
        """在 SQL 文本中推进一个已处于引号内部的单步扫描（正确处理反斜杠与双引号转义）."""
        n = len(text)
        ch = text[idx]
        if ch == "\\" and idx + 1 < n:
            return idx + 2
        if ch == quote_char:
            if quote_char == "'" and idx + 1 < n and text[idx + 1] == "'":
                return idx + 2
            return -1  # 标志引号结束
        return idx + 1

    @classmethod
    def _split_sql_tuple_items(cls, content: str) -> list[str]:
        """引号与括号感知的 SQL 值列表切分器（正确处理单引号转义、逗号与嵌套函数）."""
        items: list[str] = []
        buf: list[str] = []
        quote_char: str | None = None
        paren_depth = 0
        i = 0
        n = len(content)
        while i < n:
            ch = content[i]
            if quote_char is not None:
                nxt = cls._advance_quoted(content, i, quote_char)
                if nxt == -1:
                    buf.append(ch)
                    quote_char = None
                    i += 1
                else:
                    buf.append(content[i:nxt])
                    i = nxt
                continue
            if ch in {"'", '"'}:
                quote_char = ch
                buf.append(ch)
            elif ch == "(":
                paren_depth += 1
                buf.append(ch)
            elif ch == ")":
                paren_depth = max(0, paren_depth - 1)
                buf.append(ch)
            elif ch == "," and paren_depth == 0:
                items.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
            i += 1
        if buf or items:
            items.append("".join(buf).strip())
        return items

    @classmethod
    def _find_matching_paren(cls, text: str, open_idx: int) -> int:
        """从左括号位置出发，引号感知地定位匹配的右括号索引；未匹配返回 -1."""
        depth = 0
        quote_char: str | None = None
        i = open_idx
        n = len(text)
        while i < n:
            ch = text[i]
            if quote_char is not None:
                nxt = cls._advance_quoted(text, i, quote_char)
                if nxt == -1:
                    quote_char = None
                    i += 1
                else:
                    i = nxt
                continue
            if ch in {"'", '"'}:
                quote_char = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        return -1

    def _sanitize_insert_statements(self, sql_text: str) -> str:
        """对单行与多行 INSERT ... VALUES (...), (...) 语句按列名位置精准净化敏感字面量."""
        out_parts: list[str] = []
        cursor = 0
        n = len(sql_text)

        for match in self._RE_INSERT_HEAD.finditer(sql_text):
            if match.start() < cursor:
                continue
            cols = [c.strip().strip('`"[]') for c in match.group(1).split(",")]
            sensitive_indices = {
                idx
                for idx, col in enumerate(cols)
                if self.is_credential_column(col) or self.matches_custom_column(col)
            }
            if not sensitive_indices:
                continue

            out_parts.append(sql_text[cursor : match.end()])
            pos = match.end()
            while pos < n:
                while pos < n and sql_text[pos].isspace():
                    out_parts.append(sql_text[pos])
                    pos += 1
                if pos >= n or sql_text[pos] != "(":
                    break
                close_idx = self._find_matching_paren(sql_text, pos)
                if close_idx == -1:
                    break
                inner = sql_text[pos + 1 : close_idx]
                vals = self._split_sql_tuple_items(inner)
                if len(vals) == len(cols):
                    for s_idx in sensitive_indices:
                        vals[s_idx] = "'******'"
                    out_parts.append("(" + ", ".join(vals) + ")")
                else:
                    out_parts.append(sql_text[pos : close_idx + 1])
                pos = close_idx + 1

                # 检查是否存在多行 VALUES 的逗号分隔符
                ws_start = pos
                while pos < n and sql_text[pos].isspace():
                    pos += 1
                if pos < n and sql_text[pos] == ",":
                    out_parts.append(sql_text[ws_start : pos + 1])
                    pos += 1
                    continue
                out_parts.append(sql_text[ws_start:pos])
                break
            cursor = pos

        if cursor == 0:
            return sql_text
        out_parts.append(sql_text[cursor:])
        return "".join(out_parts)

    def sanitize_sql_or_error_text(self, text_val: str) -> str:
        """对 SQL 语句或异常错误文本中的敏感字面量执行净化脱敏.

        @param text_val: 待净化的 SQL 语句或错误描述文本
        @return: 净化后的安全文本
        """
        if not self.enabled or not text_val:
            return text_val

        res = text_val

        # 1. 优先净化单行/多行 INSERT INTO 语句中按列名位置映射的字面量（避免后续正则破坏字面量引号边界）
        res = self._sanitize_insert_statements(res)

        # 2. 净化通用赋值语句中的凭据字面量 (如 password = '...', secret := '...')
        res = self._RE_SQL_ASSIGN.sub(r"\1 \2 '******'", res)

        # 3. 净化 JSON 文本中的凭据字面量 (如 "password": "...")
        res = self._RE_JSON_KEY_VAL.sub(r'\1: "******"', res)

        # 4. 净化自然语言/错误信息中的凭据搭配 (如 password '...')
        res = self._RE_KEYWORD_VAL.sub(r"\1 '******'", res)

        # 5. 针对用户自定义敏感列预编译正则的 SQL 赋值处理
        if self._custom_assign_res:
            for custom_re in self._custom_assign_res:
                res = custom_re.sub(r"\1 \2 '******'", res)
        if self._custom_json_res:
            for custom_json_re in self._custom_json_res:
                res = custom_json_re.sub(r'\1: "******"', res)

        # 6. 净化文本中内嵌的值内容特征 (手机号、合法身份证、邮箱、合法银行卡、API密钥、URL凭据)
        res = self.mask_text_patterns(res)

        return res

    @classmethod
    def sanitize_error_text(
        cls,
        text_val: str,
        *,
        mask_enabled: bool = True,
        mask_columns: tuple[str, ...] | list[str] = (),
    ) -> str:
        """面向客户端、诊断报告与探针的统一错误文案安全净化入口.

        即使业务数据脱敏已关闭（mask_enabled=False），依然强制剥离异常中的连接串明文密码、
        Bearer 令牌、PEM 私钥及常见高危密钥字面量，防止凭据借由报错外泄。
        """
        if not text_val:
            return text_val
        if mask_enabled:
            return cls(enabled=True, mask_columns=mask_columns).sanitize_sql_or_error_text(text_val)
        res = cls._RE_PEM.sub("-----BEGIN PRIVATE KEY...***", text_val)
        res = cls._RE_URL_CRED.sub(r"\1:***@", res)
        res = cls._RE_BEARER.sub("Bearer ***", res)
        res = cls._RE_SK.sub("sk-***", res)
        res = cls._RE_GHP.sub("ghp_***", res)
        res = cls._RE_AKIA.sub("AKIA***", res)
        return res

    def mask_value(
        self,
        val: Any,
        col_name: str | None = None,
        is_explain: bool = False,
    ) -> tuple[Any, bool]:
        """对单个单元格值执行脱敏.

        @param val: 原始单元格数据
        @param col_name: 所属列名（可选）
        @param is_explain: 是否执行计划模式（该模式下跳过列名脱敏）
        @return: (脱敏后的值, 是否发生脱敏变化)
        """
        if not self.enabled or val is None:
            return val, False

        # 1. 检查是否命中用户显式指定的自定义 mask_columns（覆盖全部非 None 类型，绝不漏网）
        if col_name and not is_explain and self.matches_custom_column(col_name):
            if isinstance(val, str):
                explicit_masked = self._mask_explicit_privacy_value(val, col_name)
                if explicit_masked is not None:
                    return explicit_masked, True
                regex_masked = self.mask_text_patterns(val)
                if regex_masked != val:
                    return regex_masked, True
                return self.adaptive_mask_string(val), True
            return "******", True

        # 2. 检查内置高危凭据列名全掩码
        if col_name and not is_explain and self.is_credential_column(col_name):
            return "******", True

        is_id_exempt = (not is_explain) and self.is_identifier_exempt_column(col_name)
        is_explicit_privacy = bool(col_name and not is_explain and self.is_privacy_column(col_name))

        # 3. 检查数值类型（显式隐私列直接脱敏；普通列强制校验并豁免 *_id 雪花主键）
        if isinstance(val, int) and not isinstance(val, bool):
            val_str = str(val)
            if is_explicit_privacy and col_name:
                explicit_masked = self._mask_explicit_privacy_value(val_str, col_name)
                if explicit_masked is not None:
                    return explicit_masked, True
            # 11 位手机号
            if len(val_str) == 11 and val_str.startswith(("13", "14", "15", "16", "17", "18", "19")):
                masked_phone = f"{val_str[:3]}****{val_str[7:]}"
                return masked_phone, True
            if not is_id_exempt:
                if len(val_str) == 18 and self.is_valid_cn_id18(val_str):
                    return f"{val_str[:6]}********{val_str[-4:]}", True
                if len(val_str) == 15 and self.is_valid_cn_id15(val_str):
                    return f"{val_str[:6]}*****{val_str[-4:]}", True
                if 16 <= len(val_str) <= 19 and self.is_valid_luhn(val_str):
                    return f"{val_str[:4]}{'*' * (len(val_str) - 8)}{val_str[-4:]}", True
            return val, False

        # 4. 布尔值与浮点数在内置规则下豁免放行
        if isinstance(val, (bool, float)):
            return val, False

        # 5. 递归处理原生 dict
        if isinstance(val, dict):
            changed = False
            masked_dict: dict[str, Any] = {}
            for k, v in val.items():
                m_v, c = self.mask_value(v, col_name=str(k), is_explain=is_explain)
                masked_dict[k] = m_v
                if c:
                    changed = True
            return masked_dict, changed

        # 6. 递归处理原生 list / tuple / set
        if isinstance(val, (list, tuple, set)):
            changed = False
            masked_list: list[Any] = []
            for item in val:
                m_item, c = self.mask_value(item, col_name=None, is_explain=is_explain)
                masked_list.append(m_item)
                if c:
                    changed = True
            if isinstance(val, tuple):
                return tuple(masked_list), changed
            if isinstance(val, set):
                return set(masked_list), changed
            return masked_list, changed

        # 7. 字符串处理（优先显式隐私列，再穿透 JSON，再运行算法校验的值嗅探）
        if isinstance(val, str):
            if is_explicit_privacy and col_name:
                explicit_masked = self._mask_explicit_privacy_value(val, col_name)
                if explicit_masked is not None:
                    return explicit_masked, True

            clean_str = val.strip()
            # 穿透 JSON 字符串
            if (clean_str.startswith("{") and clean_str.endswith("}")) or (
                clean_str.startswith("[") and clean_str.endswith("]")
            ):
                try:
                    parsed = json.loads(val)
                    masked_parsed, changed = self.mask_value(
                        parsed, col_name=col_name, is_explain=is_explain
                    )
                    if changed:
                        return json.dumps(masked_parsed, ensure_ascii=False), True
                except (json.JSONDecodeError, ValueError, TypeError):
                    pass

            # 运行文本正则特征嗅探（主键/流水标识列跳过纯数字卡号/身份证猜测）
            masked_text = self.mask_text_patterns(val, skip_numeric_card_id=is_id_exempt)
            if masked_text != val:
                return masked_text, True

            # 若列名命中隐私列名，但值没有匹配到特种正则（如非标手机号/卡号），自适应兜底
            if is_explicit_privacy:
                return self.adaptive_mask_string(val), True

            return val, False

        # 8. 其余对象保持原样
        return val, False

    def mask_row(
        self,
        row: dict[str, Any],
        is_explain: bool = False,
    ) -> tuple[dict[str, Any], list[str]]:
        """对单行字典数据执行脱敏，并返回被脱敏的顶层列名列表.

        @param row: 单行原始字典数据
        @param is_explain: 是否执行计划模式
        @return: (脱敏后的单行字典, 发生脱敏的顶层列名列表)
        """
        if not self.enabled or not row:
            return row, []

        masked_row: dict[str, Any] = {}
        masked_columns: list[str] = []

        for col_name, val in row.items():
            masked_val, changed = self.mask_value(
                val, col_name=col_name, is_explain=is_explain
            )
            masked_row[col_name] = masked_val
            if changed and col_name not in masked_columns:
                masked_columns.append(col_name)

        return masked_row, masked_columns

    def mask_rows(
        self,
        rows: list[dict[str, Any]],
        is_explain: bool = False,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """批量脱敏行数据字典列表，并聚合所有发生脱敏的顶层列名（去重保序）.

        @param rows: 原始行字典列表
        @param is_explain: 是否执行计划模式
        @return: (脱敏后的行字典列表, 全部发生脱敏的顶层列名列表)
        """
        if not self.enabled or not rows:
            return rows, []

        all_masked_columns: list[str] = []
        masked_rows: list[dict[str, Any]] = []

        for row in rows:
            m_row, m_cols = self.mask_row(row, is_explain=is_explain)
            masked_rows.append(m_row)
            for c in m_cols:
                if c not in all_masked_columns:
                    all_masked_columns.append(c)

        return masked_rows, all_masked_columns
