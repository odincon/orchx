# OrchX

[English](README.md) | **简体中文** | [日本語](README.ja.md)

> **Execution is probabilistic. Governance must be deterministic. Trust evidence, not agents.**
>
> **Archived / Stable Snapshot**
>
> OrchX 是一个陪伴了我很久的多 Agent 确定性编排与零信任治理控制平面。它诞生于大模型幻觉严重、工程执行稳定性较弱的阶段，通过物理隔离、写域边界、任务栅栏与结构化证据门禁，把不可信的 AI 编码改造成可控、可审计的确定性事务。
>
> 随着新一代模型本身能力的显著提升，我已不再日常使用它，也不计划继续演进或重构本项目。本次开源作为一份**曾经长期稳定运行的历史工具快照（as-is archive）**发布，供对多 Agent 边界约束、隔离回写与零信任监工机制感兴趣的开发者参考与复用。
>
> **Status**: Frozen / No active development planned. Licensed under Apache-2.0.

---

## 核心理念

OrchX 的设计哲学可以概括为三句话：

1. **弱调度、强监工**：调度器只做确定性的事（契约校验、依赖检查、隔离派发、冲突拦截）；监工与审批只看结构化状态和外部证据，不采信执行者的自然语言自述。
2. **边界先于并行**：任何任务必须先声明 `write_scope`、`forbidden_scope`、`acceptance` 等契约字段才允许派发。Worker 只在隔离工作区（独立 `git worktree` 或复制副本）内作业，完成后按基线哈希逐文件比对受控回写，越界修改默认拦截并生成扩域请求。
3. **质量不是审出来的，是这套边界机制让低质量改动物理上落不了地。**

关于 OrchX 背后的故事、底层运行机制、实战数据与 17 条不变量清单，见：

- [docs/zh/STORY.md](docs/zh/STORY.md) — 缘起、五个月的并肩作战、那次 36 小时全绿长跑，以及它为何原样退役开源
- [docs/zh/INVARIANTS.md](docs/zh/INVARIANTS.md) — 运行时不变量（R1–R8）与方法不变量（M1–M9）一页清单
- [docs/zh/RUNTIME_MECHANICS.md](docs/zh/RUNTIME_MECHANICS.md) — 代码地图、三套正交状态机、执行与回写链路、实战失败归因分析
- [docs/zh/SCHEDULING_AND_SUPERVISION.md](docs/zh/SCHEDULING_AND_SUPERVISION.md) — 角色边界、任务卡模型与监工设计原则
- [docs/zh/MODULE_REGISTRY_TEMPLATE.md](docs/zh/MODULE_REGISTRY_TEMPLATE.md) — 大型项目模块登记表模板

---

## 主要能力

- **结构化任务卡与契约门禁**（`src/orchx/planning/`）
  - 基于 mission Markdown 声明任务 DAG、归属域、`write_scope` / `forbidden_scope`、输入输出契约与验收条件，缺失必填字段不允许派发。
- **三套正交状态机**（`src/orchx/state/statuses.py`）
  - 分离 `TaskStatus`（任务流转）、`VerifyStatus`（验收结果与控制面阻断）和 `LifecycleStatus`（进程启动、权限、prompt 接收与退出），用于区分“AI 做错了”与“平台/进程根本没跑起来”。
- **隔离工作区与受控回写**（`src/orchx/execution/isolated_workspace.py`）
  - 基于 `git worktree` / copy 隔离执行；回写前校验任务栅栏（task fence）、逐文件比对基线哈希、检测越界写入与严格产物（测试/门禁/证据）删除拦截，并输出签名回执。
- **零信任审批与审计**（`src/orchx/policy/`, `src/orchx/supervision/`）
  - `status + verify_status + evidence` 三者分离；支持扩域请求（`scope request/decide`）、运行中干预（`intervention`）、内置只读审计（`audit`）、独立 Auditor 建议记录、无人值守有界波次（`autopilot`）及带序号与链哈希的追加式事件账本。
- **Provider 中立与日志脱敏**（`src/orchx/execution/worker_provider.py`, `src/orchx/shared/redaction.py`）
  - 统一抽象 Codex / Claude 等 CLI worker 适配器，支持按风险与角色路由，失败不静默 fallback；对持久化日志、trace、回执与监控 API/SSE 统一脱敏。
- **实时监控控制台**（`src/orchx/monitoring/`, `web/`）
  - 无第三方 Python 依赖的 HTTP + SSE 监控服务，配合 `web/` React 前端战情板展示任务泳道、活跃 worker、实时日志与受控操作；支持局域网 token 认证。
- **可测试的缰绳**（`src/orchx/tools/mock_agent.py`, `tests/`）
  - 提供确定性 mock agent 场景与 485 项自动化测试，不消耗真实模型调用即可验证状态流转、隔离回写与监控契约。

---

## 目录结构

```text
orchx/
├── AGENTS.md                           # OrchX 仓库协作与边界约定
├── LICENSE                             # Apache License 2.0
├── README.md                           # English README (default)
├── README.zh-CN.md                     # 简体中文 README
├── README.ja.md                        # 日本語 README
├── config.toml                         # 独立示例配置（指向 profiles/example）
├── pyproject.toml                      # Python 包定义（纯标准库，Python >= 3.11）
├── src/orchx/                          # 核心运行时、状态仓储、监督与监控后端
│   ├── cli/                            # CLI 命令面
│   ├── config/                         # 配置装载与校验
│   ├── domains/                        # 领域契约与事件模型
│   ├── execution/                      # 隔离工作区、分发、preflight、回写、provider 适配
│   ├── knowledge/                      # shadow 依赖索引、context refs、知识检索
│   ├── monitoring/                     # HTTP/SSE 服务、board read model、LAN 受控操作
│   ├── planning/                       # 任务卡解析、注册、wave/lane 规划、规则模板 architect
│   ├── policy/                         # 审批门禁、模块归属与依赖策略、严格产物守卫
│   ├── prompts/                        # 版本化 prompt 模板与标记契约
│   ├── runtime/                        # worker trace tee 与事件流落盘
│   ├── shared/                         # 公共工具与日志脱敏
│   ├── state/                          # 任务/事件/干预持久化与仓储
│   ├── supervision/                    # autopilot、audit、checkpoint、进程回收、全局评审
│   └── tools/                          # advisory provider 注册表与确定性 mock agent
├── web/                                # React + Vite 实时监控前端
├── scripts/                            # Shell 运行时入口（launch-team / run-worker / dashboard）
├── agents/                             # Architect / Executor / Verifier / Click-Verifier 角色说明
├── templates/                          # 通用 prompt 与 architect 规则模板
├── policies/                           # OrchX 自身模块归属与依赖策略
├── config/module-registry.json         # OrchX 自身模块登记表
├── profiles/example/                   # 最小中立示例 profile 与 mission 任务卡
├── missions/                           # 兼容说明目录
├── docs/                               # 多语言文档（en / zh / ja）
└── tests/                              # 485 项单元与集成回归测试
```

---

## 快速上手

### 环境要求

- Python `>= 3.11`（核心后端零第三方依赖；运行测试需安装 `pytest`）
- Node.js `>= 20`（仅构建或开发 `web/` 前端控制台时需要）
- `git`（`git_worktree` 隔离模式需要）
- 可选：`tmux`、`codex` 或 `claude` CLI（运行真实外部 worker 时需要）

### 1. 运行测试验证基线

```bash
PYTHONPATH=src pytest -q
```

### 2. 检查配置与示例任务卡

仓库内置了最小中立配置 [config.toml](config.toml) 和示例 profile [profiles/example/](profiles/example/)：

```bash
# 查看当前配置与校验结果
PYTHONPATH=src python -m orchx.cli config

# 查看任务卡与通道状态
PYTHONPATH=src python -m orchx.cli status
PYTHONPATH=src python -m orchx.cli lanes --sprint 1 --parallel 1

# 预演 mission 注册（dry-run，不写盘）
PYTHONPATH=src python -m orchx.cli register --sprint 1 --dry-run
```

要接入你自己的项目时，复制 `profiles/example/` 为新的 `profiles/<your-profile>/`，并在 `config.toml` 中修改 `[profile]`、`[workspace]`、`[worker]` 和 `[sprint_modules]`。

### 3. 启动实时监控控制台

首次使用前先构建静态前端资源：

```bash
cd web && npm install && npm run build && cd ..
```

然后启动监控服务（默认监听 `http://127.0.0.1:38765`）：

```bash
# 前台启动
bash scripts/serve-monitor.sh

# 或后台启停
bash scripts/start-dashboard.sh
bash scripts/stop-dashboard.sh
```

核心监控 API：

- `GET /health` — 健康检查
- `GET /api/overview` — 完整状态快照（任务、worker、告警、事件、日志摘要）
- `GET /api/board` / `GET /api/board/stream` — 战情板轻量视图与 SSE 实时流
- `GET /api/tasks` / `GET /api/events` / `GET /api/stream` — 任务卡、事件流与快照 SSE
- `GET /api/workers/<worker_id>/timeline` / `stream` — 单 worker 生命周期与进度直播

> 如需监听局域网地址，请在 `config.toml` 中显式配置 `[monitor].host` 并设置环境变量 `ORCHX_MONITOR_TOKEN`；在 `auth_required = "auto"` 下，非本机绑定会强制校验 token。

### 4. 常用 CLI 命令速览

```bash
# 环境与执行前硬门禁
PYTHONPATH=src python -m orchx.cli doctor --strict
PYTHONPATH=src python -m orchx.cli preflight --mode sandbox --json

# 依赖索引与任务黑盒边界包
PYTHONPATH=src python -m orchx.cli shadow build
PYTHONPATH=src python -m orchx.cli prep <task-id> --role executor --json

# 派发、无人值守波次与审计裁决
PYTHONPATH=src python -m orchx.cli dispatch --sprint 1 --dry-run
PYTHONPATH=src python -m orchx.cli autopilot run --sprint 1 --max-waves 1 --dry-run
PYTHONPATH=src python -m orchx.cli audit <task-id> --json
PYTHONPATH=src python -m orchx.cli task <task-id> approve --evidence "pytest passed"

# 扩域请求与运行中干预
PYTHONPATH=src python -m orchx.cli scope request <task-id> --path tests/test_demo.py --reason "add regression test"
PYTHONPATH=src python -m orchx.cli scope decide <task-id> 1 approve --rationale "inside acceptance slice"
PYTHONPATH=src python -m orchx.cli intervention send <task-id> --message "verify edge case" --response-required
```

---

## 已知边界与归档说明

作为一份历史工具快照，OrchX 有意保留以下设计取舍（不计划修改）：

- **任务卡需要严格结构化**：`architect draft` 采用规则模板而非 LLM 规划，mission Markdown 必须显式写清边界与验收字段才能注册。
- **监督代码重于执行代码**：`supervision + monitoring` 代码量比 `execution` 多约 70%，实际执行消耗约为普通单线程开发的 5–6 倍，宽写域任务下也容易出现长尾重试与历史状态体积膨胀；这些都是以成本换取确定性的真实取舍。
- **工程治理层零信任边界**：隔离 worktree 与回写守卫属于工程控制面约束，不等同于操作系统/内核级强沙箱；实际隔离强度取决于 `execution_mode`、依赖挂载配置与宿主机权限。
- **不维护上游模型适配变更**：CLI worker 适配器按历史版本接口编写，后续若第三方 CLI 参数变更需使用者自行调整或仅借鉴其核心不变量。

---

## License

Copyright 2026 OrchX Authors. Licensed under the [Apache License, Version 2.0](LICENSE).
