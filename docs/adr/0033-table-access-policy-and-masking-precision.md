# 0033: 拒绝优先表级访问策略、分层精准脱敏与无缓存批量元数据反射

- **状态**: Accepted
- **日期**: 2026-12-23
- **决定者**: Ateng

## 背景与痛点

1. **缺少业务表与 Schema 级访问边界**：现有 **模式过滤器 (Schema Filter)** 仅过滤数据库底层系统保留模式，无法阻止大模型探查或查询同一业务库内的敏感表（如薪资表、审计表或跨 Schema 表）；
2. **纯正则银行卡/身份证识别引发企业库雪花 ID 误杀**：[ADR-0031](./0031-dynamic-data-masking-and-audit-sanitization.md) 中的 16~19 位数字正则会将分布式雪花主键 ID（`id`、`order_id`）与长流水号误判为银行卡或身份证；即便引入 Luhn 校验和，随机 18 位雪花 ID 仍有约 10% 概率碰巧通过校验；同时测试库或历史脏数据在显式 `bank_card` / `id_card` 列中未必符合校验位规范；
3. **大库表清单 N+1 性能瓶颈与连接池配置缺口**：`schema_list_tables` 对每张表逐次调用 `get_table_comment` 造成 N+1 网络往返；`ConnectionProfile` 尚未兑现 `CONTEXT.md` 中声明的连接池参数且并发建连缺少线程锁。

## 架构决策

1. **拒绝优先双端表级访问策略 (Table Access Policy)**：
   - 在全局环境变量（`MCP_RDBMS_{ALLOWED,DENIED}_{SCHEMAS,TABLES}`）与 `connections.yaml` 连接级配置中支持大小写不敏感 `fnmatch` 通配规则（支持裸表名与 `schema.table`）；
   - **分层合并语义**：`denied_*`（黑名单）取**全局与连接级并集**（全局安全红线不可被单库绕过）；`allowed_*`（白名单）采用**连接级覆盖全局**（避免多库业务表名不同导致交集坍塌为空集）；冲突时严格**拒绝优先（Deny-Overrides）**；
   - 在 `schema_list_tables`、`schema_describe_table`、`rdbms://{db}/schema` 与 **AST 安全守卫 (AST Guardrail)**（覆盖查询/DML/DDL）双向强制生效；AST 解析时自动排除本地 **CTE 别名** 并放行无表名纯标量查询。
2. **动态数据脱敏器 (Dynamic Data Masker) 分层精度校验**：
   - **显式隐私列（高召回）**：列名明确命中 `bank_card`/`card_no` 或 `id_card`/`identity_card`/`id_no` 时直接按对应掩码形态处理，不强求校验位通过，防范历史脏数据与测试假号明文泄露；
   - **非显式列与自由值嗅探（高精度）**：银行卡强制通过 **Luhn 算法** 且在普通非隐私列命中明确主键/流水后缀（`id`、`*_id`、`*_uid`、`*_tid`、`*_sn`、`*_ts`、`*_timestamp`）时豁免银行卡值嗅探；18 位身份证强制校验合法出生日期区间与国标 **GB 11643 (ISO 7064 MOD 11-2)** 校验码；
   - 自定义 `mask_columns` 覆盖全部非 `None` 类型（含 `UUID`、日期时间、`bytes` 与嵌套容器）；`INSERT` 审计净化升级为引号感知词法切分，完整支持含逗号字面量与多行 `VALUES`。
3. **无进程内缓存的批量元数据反射与连接配置补全**：
   - `schema_list_tables` 优先调用 SQLAlchemy 2.x 批量接口 `get_multi_table_comment()`（与按需 `get_multi_foreign_keys()`）将 N+1 压缩为单次往返，不支持时优雅回退；`schema_describe_table` 改用 `has_table()` 快速校验；
   - **明确不引入默认进程内 Schema TTL 缓存**：消除 N+1 后单次反射已足够轻快，避免外部 DBA 变更表结构后服务持续返回陈旧元数据；
   - 在 **连接配置 (Connection Profile)** 补齐 `pool_size`、`max_overflow`、`pool_timeout`、`pool_recycle`、`connect_timeout`（支持 YAML 与全局环境变量分层），为 `ConnectionRegistry.get_engine()` 加线程锁，并新增 `MCP_RDBMS_READONLY_DBS` 支持零文件多库单库只读声明。

## 权衡与后果

- **无 Schema 缓存**：每次调用均反映数据库最新结构，代价是极高频重复探查仍产生一次轻量目录查询；
- **黑并白覆语义**：全局黑名单强约束安全基线，同时允许每个业务库独立声明自己的表白名单而不互相干扰。
