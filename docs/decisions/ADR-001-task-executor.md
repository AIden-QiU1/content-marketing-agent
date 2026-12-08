# ADR-001 长任务执行器：接口先定，实现分两步

- 状态：**部分决定**（接口已定；生产实现待与全栈确认）
- 日期：2026-12-08 · 提出：Claude（AI 侧）

## 背景

契约原则 2 要求解析 / 生成接口只返回 `task_id`。12/8 时代码里没有任务表和异步执行，而 12/9 要冻结 OpenAPI、12/12 联调。全栈侧此前按 Redis Stream + 独立 Worker 规划；本轮技术调研（`docs/research/02-技术框架与合规.md` §4.1）建议改用 DBOS Transact：MIT 许可的库，状态存在已有的 Postgres 里，自带持久化重试、队列限流和「等待人工审批」原语，不增加部署组件。

## 决定

1. **接口固定**：`brandvault_api/tasks.py` 的 `Executor`（`submit(task_id)` / `shutdown()`）+ 任务表字段（`task_id / asset_uid / status / stages / error_code / retryable / attempts / 时间戳`，`UNIQUE(asset_uid, pipeline_version)`）。HTTP 契约不随执行器变化。
2. **I1（现在）**：SQLite 任务表 + 进程内线程池；进程重启时把未终结任务重新入队，阶段缓存保证已完成阶段不重做。
3. **I2 之后**：在 DBOS 与 Redis Stream + Worker 之间二选一，**需要全栈确认**。Claude 倾向 DBOS，理由：审批门（脚本审批卡）是长等待步骤，DBOS 的 `recv` 带超时等待正好对应；Redis Stream 需要自己写死信、重试、幂等和等待逻辑。

## 后果

- 单进程线程池只适合联调和小流量；多副本部署前必须换掉，同时把检索索引的「代数」从进程内存搬进数据库。
- 线程池跑 CPU 重活会和 HTTP 线程抢 GIL；接入真实 ffmpeg / 模型后，解析要移到独立进程。
