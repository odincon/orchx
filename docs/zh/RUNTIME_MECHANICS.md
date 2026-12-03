# OrchX 运行机理与不变量

[← 返回 README](../../README.zh-CN.md) · [English](../en/RUNTIME_MECHANICS.md) | **简体中文** | [日本語](../ja/RUNTIME_MECHANICS.md)

> 说明：本文档基于 `src/orchx` 源码通读以及 OrchX 在真实大型全栈项目上 892 张历史任务卡的全量执行实测整理而成（业务项目标识已去敏）。
> 定位：回答 OrchX **实际如何运转**、**哪些机制是不可触碰的不变量**，以及长跑实践中暴露出的**真实成本与瓶颈**。

---

## 1. 代码地图

`src/orchx` 核心后端约 4 万余行纯 Python 标准库代码，子系统划分如下：

| 子系统 | 职责 |
|---|---|
| `supervision` | 监督、阶段审计、落地审计、全局评审、变更请求修复、autopilot、进程回收 |
| `execution` | 工作区隔离、分发、受控回写、失败包、preflight、provider 适配、干预投递 |
| `monitoring` | 运行时观测、HTTP/SSE 监控服务、board view-model |
| `state` | 任务/worker/事件状态仓储与只读索引 |
| `cli` | 命令面入口与输出格式 |
| `planning` | 任务卡解析、注册、泳道规划、规则模板 architect、模块归属 |
| `domains` | 领域契约、事件与验收检查模型 |
| `policy` | 审批门禁、权限、范围守卫、模块依赖与 owner 策略 |
| `knowledge` | shadow 依赖索引、context refs、知识检索 |
| `runtime` | worker trace tee 与事件流落盘 |
| `tools` | advisory tool 注册表与确定性 mock agent harness |
| `prompts` | worker 提示词模板与标记契约 |
| `config` | 配置装载与 schema 校验 |
| `shared` | 公共工具与日志/API 脱敏 |

**结构性事实**：`supervision` + `monitoring` 的代码量比 `execution` 多约 **70%**。
OrchX 一半以上的代码在**监督执行**，而不是执行本身。这是刻意的，也是它“约束重但稳定”的直接来源。

---

## 2. 核心抽象

### 2.1 Task Card 契约

定义于 `src/orchx/planning/task_contract.py`：

```python
DISPATCH_TASK_CONTRACT_FIELDS = [
    "task_kind", "owner_domain", "module_owner",   # 归属
    "goal",                                        # 目标
    "write_scope", "forbidden_scope",              # 边界 ← 整个并行模型的地基
    "input_contracts", "output_contracts",         # 接口
    "affected_tests", "acceptance",                # 验收
]
```

字段缺失 → `task_contract_status()` 返回 `contract_fields_missing` → 任务不可分发。
例外：`legacy_readonly` 标记的任务跳过写契约校验（`task_is_legacy_readonly`）。

`write_scope` / `forbidden_scope` 把“这个 worker 允许碰哪些文件”变成机器可判定的断言。**后续所有隔离与回写机制都建立在这两个字段上。**

### 2.2 三套正交状态机

定义于 `src/orchx/state/statuses.py`：

```text
TaskStatus       draft → pending → ready → claimed → in_progress → running
                 → review → verified → merged
                 ↘ blocked / failed / rejected / superseded

VerifyStatus     unknown → pending → changes_requested → verified / pass / fail
                 ↘ control_plane_blocked          ← 区分"代码错"与"平台挂"

LifecycleStatus  spawning → trust_required → tool_permission_required
                 → ready_for_prompt → prompt_sent → prompt_accepted
                 → running → finished / stale_finish / failed
```

`LifecycleStatus` 是三者中最关键的设计：它把「模型进程起没起来」「有没有拿到工具权限」「prompt 发出去有没有被接受」拆成独立状态，因此 OrchX 能够区分 **“AI 做错了”** 与 **“AI 根本没跑起来”**。

实测数据支持这个设计的价值：496 条失败包中，真正的 `worker_provider_exit_nonzero` 只有 **3 条（0.6%）**。

### 2.3 Provider 中立

`src/orchx/execution/worker_provider.py` 抽象外部 CLI 模型接入（如 Codex、Claude、本地模型等）。换模型不改编排逻辑，且失败可归因到具体 provider；审批与完成判断不依赖任何模型品牌。

---

## 3. 执行与受控回写流程

```text
Task Card 契约校验
        ↓
capture_task_fence            isolated_workspace.py       快照任务栅栏
        ↓
prepare_workspace             isolated_workspace.py       加源工作区锁
  └─ materialize_git_worktree isolated_workspace.py       git worktree 物化
  └─ apply_dependency_mounts  isolated_workspace.py       可选挂载 node_modules/.venv 等
        ↓
build_base_hashes             isolated_workspace.py       write_scope 内文件基线哈希
        ↓
boundary 分级                 boundary.py                 四级沙箱强度
        ↓
Provider 执行                                             worker 在隔离工作区干活
        ↓
validate_task_fence           isolated_workspace.py       栅栏是否过期
        ↓
isolated_scope_violations     isolated_workspace.py       越界检测
        ├─ 越界 → scope_expansion_request_for_violations  申请扩权，不自动放行
        └─ 合规 ↓
sync_back                     isolated_workspace.py       受控回写（对比 base_hashes）
        ↓
finalize_sync_back            isolated_workspace.py
write_sync_back_receipt       isolated_workspace.py       签名回执
```

**核心是 `prepare_workspace` → `sync_back` 这一对**：worker 从不在主工作树上作业，而是在独立 `git worktree`（或 copy 副本）中；完成后受控回写，回写时用 `base_hashes` 逐文件比对，越界改动进入 `violations` 而非直接落地。

这是多任务并行不互相破坏的**物理保证**，不依赖 worker 自觉。

### 3.1 边界分级

`src/orchx/execution/boundary.py`：

```python
HARD_JAIL = "hard_jail"
SOFT_ISOLATED = "soft_isolated"
ADVISORY = "advisory"
SOFT_ISOLATED_REVIEW_ONLY = "soft_isolated_review_only"
```

`SOFT_ISOLATED_REVIEW_ONLY` 在物理上禁止回写，用于只读审查任务，证据中记为 `boundary_review_only_no_sync_back`。

### 3.2 并行度闸

`src/orchx/supervision/parallel_safety.py`：

```python
def effective_worker_parallel(config, requested):
    if requested <= 1 or shared_worktree_parallel_allowed(config):
        return requested
    return 1        # 隔离未启用 → 静默降回串行
```

设计意图：**宁可退化为串行，也不允许多 worker 在共享工作树上并发写。** 若发现并行未生效，先检查 `parallel_safety_record()` 输出的 `reason` 字段。

---

## 4. 路径分类与严格产物

`src/orchx/policy/scope_guard.py`：

```text
classify_path(p) → "evidence" | "test" | "gate" | "docs" | "config" | "source"
```

其中 `evidence` / `test` / `gate` 为 **strict artifact**，受额外保护：

- `is_strict_artifact_path()` — 判定
- `strict_artifact_delete_changes()` — **拦截删除**
- `split_strict_artifact_violations()` — 违规分流为 strict / ordinary

**设计意图**：防止 worker 为了让门禁变绿而删测试、删证据、改测试或 CI 配置。

**已知代价**：证据目录只增不减，历史沉淀无法自动回收。这是有意识的取舍，不是缺陷。

---

## 5. 历史实战数据（892 张真实任务卡样本）

以下数据来自 OrchX 曾长期驱动一个大型前后端全栈项目时的全量状态记录（截至 2026-07 统计）：

### 5.1 任务总量与状态分布

样本总计 **892 个任务**：

| 状态 | 数量 | 占比 |
|---|---:|---:|
| `verified` | 569 | 64% |
| `superseded` | 125 | 14% |
| `ready` | 83 | 9% |
| `blocked` | 73 | 8% |
| `review` | 41 | 5% |
| `rejected` | 1 | 0.1% |

### 5.2 重试成本

817 个任务留有 `attempts` 记录，合计 **1,433 次执行**——其中约 70%（575 个）有执行记录的任务只执行了一次（注：仅执行一次不等同于一次验收通过），少数任务陷入长尾重试（最高 35 次），23 个重试 ≥7 次的任务合计消耗 287 次执行。在整体资源口径上，强约束与多角色复核的综合消耗约为普通单线程开发的 5–6 倍。

### 5.3 任务粒度对重试倍率的影响

| 阶段 | 执行次数 | 涉及任务 | 重试倍率 |
|---|---:|---:|---:|
| 第 1 月（细粒度任务） | 643 | 364 | 1.77x |
| 第 2 月（细粒度任务） | 701 | 445 | 1.58x |
| 第 3 月（粗粒度任务） | 89 | 9 | **9.89x** |

第 3 月仅推进 9 个任务却消耗 89 次执行，重试倍率是前期的 6 倍以上。变量不是架构而是**任务粒度**：当 `write_scope` 变宽、单任务持续时间拉长时，并行 worker 撞上同一文件触发基线冲突的概率非线性上升。

### 5.4 失败构成

496 条结构化失败包分布：

| reason | 次数 | 占比 |
|---|---:|---:|
| `isolated_write_scope_violation` | 199 | 40% |
| `isolated_workspace_sync_back_blocked` | 151 | 30% |
| `hash_conflict` | 60 | 12% |
| `strict_artifact_scope_violation` | 24 | 5% |
| `strict_artifact_delete_guard` | 24 | 5% |
| `immutable_evidence_path_violation` | 16 | 3% |
| `sync_back_delete_guard` | 11 | 2% |
| `stale_task_attempt` | 6 | 1% |
| `worker_provider_exit_nonzero` | **3** | **0.6%** |
| `source_guard_blocked` | 2 | 0.4% |

**归类为边界控制的失败包合计 97.8%（485 条），provider 进程非零退出占 0.6%（3 条）。**
> 口径说明：以上为实际工程运行日志中的结构化失败归因分类，而非严格控制变量的模型能力评测——97.8% 属于边界控制阻断并不意味着全部错误与模型无关，0.6% 非零退出也不等同于 99.4% 的代码正确率。

即便按保守口径解读，这组数据仍清楚表明：在强约束多 Agent 协作中，绝大多数可观察到的阻断来自写域越界、运行时产物污染、并发哈希冲突与证据守卫。通过合理维护 `isolated_workspace_exclude`，越界误判曾下降超过 90%。

### 5.5 单文件状态体积特征

在长期运行后，单文件 `state/tasks.json` 膨胀到 67.3 MB，其中 **87% 是历史失败记录（`attempts`、`failure_packets`、`evidence*`）**，真正活跃的任务契约不足 2%。这说明长期运行的编排系统若继续演进，应将历史尝试记录与热路径任务契约分片存储。

---

## 6. 不变量清单

以下 8 项机制承载 OrchX 的运行时正确性保证（详见 [INVARIANTS.md](INVARIANTS.md)）：

| # | 不变量 | 实现位置 | 防御的失败模式 | 破坏后果 |
|---|---|---|---|---|
| 1 | worker 只在隔离 worktree 作业 | `prepare_workspace` (`isolated_workspace.py`) | 多 worker 互相覆盖 | 并行下主工作树损坏 |
| 2 | 回写前逐文件比对基线哈希 | `build_base_hashes` + `sync_back` | 静默覆盖他人改动 | 丢失并行分支的工作 |
| 3 | 越界改动不自动放行 | `isolated_scope_violations` | worker 越权改动无关模块 | 边界失效，模块耦合失控 |
| 4 | strict artifact 禁止删除 | `strict_artifact_delete_changes` (`scope_guard.py`) | 删测试/删证据以通过门禁 | 门禁可被 worker 自行绕过 |
| 5 | 任务栅栏防陈旧回写 | `capture_task_fence` / `validate_task_fence` | 已取代的任务跑完后写回旧结果 | 回滚已完成的工作 |
| 6 | 工作区元数据签名 | `sign_metadata` / `metadata_signature_status` | 篡改元数据伪造成功 | 审计链失效 |
| 7 | 源工作区物化加锁 | `source_workspace_lock` | 并发 `git worktree add` 撞车 | git 索引损坏 |
| 8 | 隔离未启用则并行降级为 1 | `effective_worker_parallel` (`parallel_safety.py`) | 共享工作树上并发写 | 同 #1 |

---

## 7. 总结

> OrchX 把“AI 干活”变成一个**有契约、有边界、有栅栏、有回执、失败可归因的受控事务**。
> 它不假设 AI 会做对，而是假设 AI 一定会在某处越界、陈旧或根本跑不起来，并为每种失败模式准备了结构化落点。

代价是监督代码重、任务卡维护成本高、证据默认只增不减；收益是在大模型尚未足够可靠的阶段，也能让多路并行改造保持高确定性：

**质量不是审出来的，是这套边界机制让低质量改动物理上落不了地。**
