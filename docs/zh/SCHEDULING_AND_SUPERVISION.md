# OrchX 调度与监工设计

[← 返回 README](../../README.zh-CN.md) · [English](../en/SCHEDULING_AND_SUPERVISION.md) | **简体中文** | [日本語](../ja/SCHEDULING_AND_SUPERVISION.md)

> 目标：让 OrchX 不只是“并行启动多个编码 Agent”，而是成为一个可控、可审计、可回退的多 Agent 编排系统。

---

## 一句话结论

`OrchX 应该弱调度、强监工。`

也就是：

- 调度器只做确定性的事
- 监工系统只看证据，不看自述
- Agent 不允许同时承担“设计 + 实现 + 自证正确”三种职责

OrchX 的核心价值不在于“同时开很多 worker”，而在于：

- 是否能把任务拆成明确边界
- 是否能防止越界写文件
- 是否能识别“写了代码但没接进系统”的假完成
- 是否能在多 worker 并行时保住代码库的一致性

---

## 设计原则

### 原则 1：调度器不要理解太多业务

调度器只负责：

- 任务切分
- 依赖排序
- owner 分配
- 并行度控制
- 超时 / 重试 / 取消

调度器不负责：

- 判断实现是否真的正确
- 判断测试是否有欺骗性
- 判断架构是否漂移

这些属于 `architect / verifier / integrator` 的责任。

### 原则 2：没有边界的并行等于制造冲突

任何任务要进入并行队列，必须先定义：

- `write_scope`
- `read_scope`
- `acceptance`
- `risk`

没有这些字段，就不允许被 worker claim。

### 原则 3：证据优先

worker 的“完成”不以自然语言说明为准，而以 `evidence` 为准。

证据至少包括：

- 修改文件列表
- 实际执行的验证命令
- 关键测试结果
- 风险或未覆盖项

### 原则 4：监工默认不信任实现者

verifier 和 integrator 要默认检查：

- 是否只写了 adapter，但没接线
- 是否只写了 unit test，没覆盖真实链路
- 是否把 stub 伪装成真实能力
- 是否存在部分提交、状态漂移、权限断链

---

## 角色职责

### Architect

负责：

- 任务拆分
- 依赖图生成
- 契约/边界审查
- 验收标准定义

不负责：

- 直接实现业务代码
- 对自己的设计做最终验收

产出：

- mission DAG
- task cards
- owner proposal
- acceptance checklist

### Executor

负责：

- 在明确边界内实现代码
- 只修改自己被分配的写入范围
- 运行最小验证
- 提交 evidence

不负责：

- 修改未授权目录
- 直接宣布系统级完成
- 评价其他 worker 的产出是否正确

### Verifier

负责：

- 针对任务 acceptance 做验证
- 找断链、回归、假完成
- 生成失败报告和修复建议

不负责：

- 在没有授权时直接重写实现

### Integrator

负责：

- 控制合并顺序
- 处理冲突
- 做跨模块回归验证
- 决定某任务是否进入 merged

不负责：

- 重新设计整个方案

---

## 任务卡模型

OrchX 的基本调度单元不应该是“自然语言任务描述”，而应该是结构化任务卡。

推荐结构：

```yaml
id: runtime-consent-bridge
title: 接通 SafeExecutor 与 consent bridge
goal: 让 requires_consent 的工具真正进入确认流
owner: executor-consent
depends_on: []
priority: P0
write_scope:
  - runtime/capabilities/executor.py
  - runtime/consent/confirmation.py
  - tests/unit/runtime/capabilities/test_executor.py
read_scope:
  - runtime/consent/evaluator.py
  - runtime/capabilities/registry.py
acceptance:
  - ask 类操作进入确认流
  - requires_consent 不再只是元数据
  - 相关回归测试通过
risk:
  - 不能破坏现有 shell tool 执行
evidence: []
status: ready
```

### 关键字段解释

#### `write_scope`

这是最重要的字段。它定义：

- worker 可以改哪些文件
- 哪些文件和别的任务存在冲突
- 哪些任务可以并行

如果两个任务的 `write_scope` 有交集，默认不能并行。

#### `acceptance`

必须是可验证的，不要写成空话。

坏例子：

- “功能更完整”
- “对齐架构”

好例子：

- “tool registry 中可列出 `apps.list`”
- “kernel 默认启动后能看到 builtin capability schema”
- “批量 mutation 失败时返回 partial result 或原子回滚”

#### `evidence`

worker 完成任务后必须填写：

- 修改文件
- 测试命令
- 测试结果
- 剩余风险

---

## 状态机

任务状态不应只有 `todo / doing / done`。核心流转状态包括：

- `draft`：任务刚被提出，还没具备并行执行条件
- `ready`：任务卡结构完整，可以被 worker 认领
- `claimed`：某个 worker 已经认领，但还没开始产出
- `in_progress`：worker 正在修改代码
- `blocked`：存在外部依赖、冲突、环境问题或上游未完成（必须记录 `blocked_reason` / `blocking_task_ids`）
- `review`：worker 自认完成，等待 verifier / supervisor 审查
- `verified`：通过 acceptance 与证据检查，但还没并入主线
- `merged`：已经通过集成验证，进入主线
- `rejected` / `superseded`：被打回或被替代关闭

---

## 并行调度规则

### 可以并行的任务

满足以下条件才允许并行：

- `depends_on` 已完成
- `write_scope` 不重叠
- 没有共享全局状态改动
- 验收标准彼此独立

### 必须串行的任务

这些情况必须串行：

- 同时修改同一个核心文件
- 都会影响同一个公共契约
- 都会触发大范围回归
- 第二个任务的设计依赖第一个任务的实现结果

---

## 监工机制

OrchX 的监工不是“看任务有没有结束”，而是“看结束是否可信”。

### Verifier 的检查清单

每个任务至少检查：

1. 任务有没有越界改文件
2. acceptance 是否真的满足
3. 测试是否覆盖真实链路
4. 是否存在默认链未接通
5. 是否有假完成

### 假完成的典型模式

1. **文件写了，但没接线**：写了 adapter 和 schema，但没有注册进主链路。
2. **测试只测 mock，不测系统路径**：单测直接实例化局部对象，没有走真实调用链。
3. **返回 stub 数据却被当成能力完成**：查询接口永远返回空列表，但 schema 与单测都绿。
4. **部分成功但对外报告成成功或模糊失败**：批量写入前一半落盘、后一半失败，却没有 partial result / rollback 说明。

---

## 三层独立项目化结构

1. **Core Runtime**（`src/orchx/`、`scripts/`、`state/`）：负责任务卡 schema、状态流转、隔离回写与角色约束。
2. **Workspace Profile**（`profiles/<profile-id>/`、`templates/`、`config.toml`）：负责注入具体目标项目的 mission、目录映射与上下文，与核心完全解耦。
3. **Monitor Surface**（`src/orchx/monitoring/`、`web/`）：只消费结构化状态和事件流，回答“谁在做什么、哪里卡住、哪些任务声称完成却缺证据、风险是否在上升”。

参考角色定义文件：

- [AGENTS.md](../../AGENTS.md)
- [agents/architect.md](../../agents/architect.md)
- [agents/executor.md](../../agents/executor.md)
- [agents/verifier.md](../../agents/verifier.md)
- [agents/click-verifier.md](../../agents/click-verifier.md)

---

## 通用 Advisory Provider 边界

外部代码分析或辅助检索工具必须作为只读 advisory provider 接入，不能穿透 Supervisor 权限：

- 输入来自 OrchX 的通用状态：任务卡、写入范围、changed files、evidence、audit findings、shadow context。
- 输出是 advisory report：风险提示、候选文件、影响面与验证建议。
- provider 不能直接修改目标项目，不能扩大 `write_scope`，也不能替 Supervisor 审批任务。

```text
OrchX task/evidence/diff/shadow
  -> advisory provider
  -> supervisor judgment
  -> task card / retry / verify / wait
```
