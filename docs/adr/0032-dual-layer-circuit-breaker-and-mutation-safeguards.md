# 0032: 双层原生超时熔断、查询行集硬顶与 DML 变更风控契约

- **状态**: Accepted
- **日期**: 2026-12-23
- **决定者**: Ateng

## 背景与痛点

在既有的只读守卫与超时保护（见 [ADR-0006](./0006-statement-timeout-and-connection-pool-healing.md)）落地后，生产环境压力与攻防推演暴露了 4 项结构性边界缺口：

1. **应用层伪超时**：`sql_query` 仅在协程层以 `anyio.fail_after(..., abandon_on_cancel=True)` 放弃等待，未向数据库下发原生语句超时，导致失控慢查询持续在数据库端空跑并耗尽连接池；同时 `sql_dml` 与 `sql_ddl` 缺少超时约束；
2. **显式超大 `LIMIT` 与 OOM 旁路**：`sql_query` 未对 `limit` 参数和 SQL 显式 `LIMIT` 施加服务端硬上限，调用方传入 `LIMIT 999999` 会直接穿透并经 `fetchall()` 撑爆服务内存；
3. **跨方言 AST 解析崩溃与写通道高危函数旁路**：国产与兼容方言（`dm`、`kingbase`/`kingbase8`、`mariadb`、`tidb`、`cockroachdb`）在 `sqlglot` 中无直映名称会直接抛出 `ValueError`；`sql_dml` / `sql_ddl` 未启用**副作用函数防御矩阵 (Side-Effecting Function Matrix)**，存在 `UPDATE ... SET col = pg_read_file(...)` 旁路风险；
4. **合法 `WHERE` 条件仍可误击穿大表**：即便拦截了无 `WHERE` 与恒真条件，合法条件（如 `WHERE status = 'active'`）仍可能意外更新/删除数十万行，且缺少零副作用预演手段。

## 架构决策

1. **双层超时熔断器 (Circuit Breaker)**：
   - 新增跨方言原生语句超时适配器，按方言下发数据库级超时约束（PostgreSQL/Kingbase `SET LOCAL statement_timeout`、MySQL/TiDB `max_execution_time`、MariaDB `max_statement_time`、SQLite `set_progress_handler`、Oracle `call_timeout`、ClickHouse `max_execution_time`、MSSQL cursor/query timeout），未知方言记录日志并优雅降级；
   - 外层保留 `anyio.fail_after` 兜底，发生超时或连接复位失败时主动 `conn.invalidate()` 销毁受损物理连接；
   - 将可选 `timeout` 参数扩展至 `sql_dml`（默认 `30s` / 上限 `120s`）与 `sql_ddl`（默认 `60s` / 上限 `300s`），并支持全局 `MCP_RDBMS_DEFAULT_TIMEOUT` 配置基准超时。
2. **查询行集硬顶 (Query Row Hard Cap)**：
   - 引入服务端独占配置的 `MCP_RDBMS_MAX_ROWS` / `--max-rows`（默认 `1000`）；
   - 面对超出硬顶的 `limit` 参数或显式 SQL `LIMIT`，选择**自动夹紧 + `warning` 提示 + `truncated=True`**（而非硬拒绝），既物理级拦截 OOM 又避免大模型额外浪费重试轮次；对 `limit <= 0` 的非法值则直接拒绝；
   - 底层改用 `fetchmany(effective_limit + 1)` 替代 `fetchall()`，以精确区分「恰好等于上限」与「真实被截断」。
3. **跨方言映射与全链路副作用函数防线**：
   - 将已知衍生方言映射至对应 `sqlglot` 标准方言（`dm → oracle`、`kingbase/kingbase8/cockroachdb → postgres`、`mariadb/tidb → mysql`），未知第三方方言降级通用 ANSI 解析且坚持 Fail-Closed；
   - 扩展**副作用函数防御矩阵 (Side-Effecting Function Matrix)** 并在 `sql_query`、`sql_dml`、`sql_ddl` 三条通道统一强制执行；修正**执行计划守卫 (Explain Guardrail)** 仅检验 `EXPLAIN` 头部修饰符。
4. **变更演练模式 (Mutation Dry-Run) 与变更行数熔断器 (Affected-Rows Circuit Breaker)**：
   - `sql_dml` 新增 `dry_run: bool = False`：在事务内实际执行并测算精确 `rows_affected` 后**无条件 `ROLLBACK`**，回显 `dry_run` 与 `committed=False`，并在审计流水 `AuditEvent` 中记录 `dry_run: bool = False`；因触发器、序列与短时锁仍在回滚前生效，`dry_run=True` 仍须严格受 `--allow-dml` 与连接 `read_only=False` 门禁约束；
   - 引入服务端独占配置的 `MCP_RDBMS_MAX_AFFECTED_ROWS` / `--max-affected-rows` / YAML `max_affected_rows`（默认 `1000`，`<=0` 关闭），**绝不暴露为大模型可覆写的工具参数**；单次**原子变更 (Atomic Mutation)** 累计影响行数越界时立即全量回滚并记 `FAILED` 审计；对返回 `cursor.rowcount == -1` 的驱动按 `0` 计入并附 `warning` 提示而不误熔断。

## 权衡与后果

- **夹紧 vs 拒绝**：超大 `LIMIT` 采用夹紧提升智能体一次成功率，但调用方需依赖 `truncated` 与 `warning` 感知截断；
- **演练门禁从严**：`dry_run=True` 不对只读实例开放，牺牲只读库预演便利性以换取零触发器/序列副作用边界。
