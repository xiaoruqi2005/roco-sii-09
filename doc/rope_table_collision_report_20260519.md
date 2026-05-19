# Rope Task Table Collision Report

## 背景

排查对象：

- 运行目录：`output/run_20260519_180102/tasks/03_rope/runs/run_1`
- 代表性 prompt：
  `output/run_20260519_180102/tasks/03_rope/runs/run_1/step_0/prompts/replan0_0519-1907.json`

用户观察到机械臂在 rope 任务中会撞到桌子。

## 现象

在 `replan0_0519-1907.json` 中，LLM 生成了如下低高度路径：

- Alice 终点接近 `(-1.25, 0.46, 0.29)`
- Bob 终点接近 `(-0.55, 0.31, 0.16)`

随后环境反馈 `replan0_feedback_0519-1907.json` 报出：

- `Waypoint Step ... Bob (-0.55, 0.31, 0.16): Collision detected: table-Bob`

这说明问题不是单纯格式错误，而是 rope 任务允许模型生成过低的末端路径点，并且该路径最终被送入后续执行校验。

## 根因

### 1. rope prompt 对高度约束描述不够硬

原始 rope prompt 只写了类似：

- `robots must move lower than 0.55 but higher than table height 0.25`

但没有把它明确成：

- 每一个 PATH waypoint 都必须满足的硬约束
- rope `PICK` 的最终执行目标不是绳子本体高度，而应该是绳端上方安全 hover 高度

因此模型仍然会把最后一个点写到很低的位置，例如 `z=0.16`。

### 2. rope 的 pick 目标高度本身偏低

在 `rocobench/envs/task_rope.py` 里，原先：

- `rope_front_end` 目标高度 = 绳端高度 `+ 0.1`
- `rope_back_end` 目标高度 = 绳端高度 `+ 0.1`

对当前场景，rope 端点高度大约是 `0.16`，那么 pick 目标就只会上到 `0.26`。

而之前已有反馈表明，`z=0.26` 的 goal step 仍然可能触发 `Alice-table` 或 `Bob-table` 碰撞，所以 `+0.1` 对这个任务不够安全。

### 3. parser / feedback 的全局加严不适合作为本次保留方案

本次调试中尝试过两类全局收紧：

- 在 `prompting/parser.py` 解析 PATH 时直接拒绝低于安全高度的 waypoint
- 在 `prompting/feedback.py` 中额外增加统一的高度失败反馈

这两类做法已经撤回，原因是：

- 它们会把 rope 的专用规则扩散到通用解析/反馈层
- 这会改变其他任务的行为边界
- 当前问题主要源自 rope 任务自身的 prompt 与目标位姿设计，优先在任务侧修更稳妥

## 最终保留的修改

仅保留 `rocobench/envs/task_rope.py` 的修改。

### 1. 提升 rope pick 的目标 hover 高度

新增常量：

- `ROPE_PICK_HOVER_HEIGHT = 0.20`

并将 rope pick 目标从：

- `rope z + 0.10`

改为：

- `rope z + 0.20`

这样当 rope 端点在 `z=0.16` 时，抓取 hover 目标会提升到 `z=0.36`，显著远离桌面。

### 2. 明确 rope task 的安全高度语义

在 rope 的 action prompt 与 scene description 中加入更明确的说明：

- 每个 PATH waypoint 都应处于安全高度范围内
- 不要把 gripper 下降到 rope 本体高度或桌面高度
- `PICK` 的最终执行目标是 rope 端点上方 hover pose，而不是 rope 自身的 `z`

### 3. 统一 rope task 内部的高度边界表达

新增了 rope 任务内的高度辅助方法，用于统一：

- 最低安全高度
- 最高允许高度
- scene 描述中的文字提示

这样 prompt、目标位姿和任务语义是一致的，不再依赖松散的自然语言表达。

## 当前状态

已撤回：

- `prompting/parser.py` 的高度校验修改
- `prompting/feedback.py` 的高度失败反馈修改

仍保留：

- `rocobench/envs/task_rope.py` 的 rope 专属修改

## 建议

如果后续还出现 rope 碰桌，建议按下面顺序继续排查：

1. 先重跑 `tasks/03_rope`，观察新的 prompt 是否还会生成 `z < 0.30` 的 PATH 点。
2. 检查新的 environment feedback 是否还出现 `table-Bob` 或 `table-Alice`。
3. 如果仍有碰撞，再考虑只在 `task_rope.py` 的 `get_task_feedback()` 里增加 rope 专属高度校验，而不是改全局 `parser` / `feedback`。
4. 除非确认多个任务都存在同类问题，否则不要把 rope 的高度规则提升到通用解析层。
