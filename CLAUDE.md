# CLAUDE.md · content-marketing-agent（AI 侧开发入口）

Claude 在本仓库做 AI 侧开发。规则与账号事实在姊妹仓 `content-marketing-harness`（先读它的 `CLAUDE.md`）；本文件只写开发怎么做。

## 开场 3 步

1. 读 `docs/strategy-2026.md` 的 §1.2（工作目标）、§6（当前迭代）、§7（进度表），确定今天做哪个迭代的哪一项。
2. `git status` + `git log --oneline -5`，看有没有别人未提交的改动。**别人的未提交改动不动、不顺手提交**（例如 `docs/architecture-aliyun.md` 的整文件换行符变化）。
3. 跑一遍测试确认基线是绿的：`python -m unittest discover -s tests`。

## 代码结构

| 目录 | 职责 | 依赖纪律 |
|---|---|---|
| `brandvault/` | 核心库：内容寻址、分阶段幂等管道、混合检索、合规 | **零第三方依赖**，重模型只通过适配器协议接入 |
| `brandvault_api/` | HTTP 层：schemas = 契约、任务表、执行器、路由 | 依赖只加在 `requirements-api.txt` |
| `tests/` | `test_brandvault.py` 核心；`test_api.py` API（未装 fastapi 自动跳过） | 新行为必须有测试；修缺陷先写能在旧代码上失败的回归测试 |
| `docs/` | 契约、架构、策略、调研、ADR、`openapi.json` | 契约改动与代码同一个提交 |

## 完成定义（每个改动都要满足）

1. 测试全绿，并且新增 / 修复的行为有对应测试。
2. 契约一致：动了 `brandvault_api/schemas.py` 或路由，就重新导出 `docs/openapi.json`，并在 `docs/api-contract.md` 记录差异。
3. 对外承诺的行为（异步、时间单位、授权过滤）要有一次真实进程冒烟，不只靠单测。
4. 交给别人联调或部署之前，请一个独立代理只看代码做审查（不告诉它你的结论），阻断项修完再交付。I1 的教训：41 项测试全绿时，审查仍找到 1 个阻断缺陷。
5. 证据回填 `docs/strategy-2026.md` §7：日期、迭代、结果、证据。没有证据就写「未验证」。
6. 提交到功能分支 `claude/<迭代>-<主题>`，提交信息写清做了什么、怎么验证的。

## 什么能自己做，什么要先问

- **直接做**：读代码与文档、改本仓库代码与文档、跑测试与本地服务、在功能分支上提交。
- **先问用户**：`git push`、合并到 `main`、建远程仓库或 PR、部署到阿里云、改契约里已冻结的字段、新增付费 API 调用、写飞书。
- **不做**：提交任何凭据；把 AI-Router 运行态（`hub.sqlite3`、`*.dpapi`）复制进来；用 `lark-cli` 时不带 `--profile`。

## 常用命令

```bash
pip install -r requirements-api.txt
python -m unittest discover -s tests -v
python -m brandvault_api.export_openapi docs/openapi.json
BRANDVAULT_DB=var/bv.db BRANDVAULT_OBJECT_ROOT=var/objects BRANDVAULT_AUTH_DISABLED=1 \
  uvicorn brandvault_api.app:app --port 8080 --workers 1   # 本地调试；联调与生产必须配 BRANDVAULT_API_TOKEN
```
