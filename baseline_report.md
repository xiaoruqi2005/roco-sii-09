# Baseline Report

## Run Overview

本报告分析 `output/run_20260519_080624` 中 baseline 在 `sort` 和 `cabinet` 两个任务上的动作输出与失败模式。

- 总控日志：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/evaluator.log`
- `sort` 结果：5/5 失败，0 超时
- `cabinet` 结果：5/5 失败，0 超时

从总控日志可见，两项任务都正常完成了 evaluator 调度，但没有成功 episode：

- `sort` 总时长约 230.21s
- `cabinet` 总时长约 309.81s

## Sort

### Task Summary

`sort` 的 prompt 要求 3 个机器人在 7 个 panel 上协同搬运 3 个物块。动作空间只有两类：

1. `PICK <object name> PLACE <location>`
2. `WAIT`

模型必须严格输出：

```text
EXECUTE
NAME Alice ACTION ...
NAME Bob ACTION ...
NAME Chad ACTION ...
```

可核查文件：

- `stdout`：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/01_sort/stdout.log`
- 代表性 prompt：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/01_sort/runs/run_0/step_0/prompts/replan0_0519-0806.json`
- run 终态：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/01_sort/runs/run_0/steps19_success_False.json`

### Action Timeline

以 `run_0` 为例，一个 step 内部会连续尝试 5 次重规划，`step_0` 的动作序列如下：

1. `replan0`

```text
Alice: PICK pink_polygon PLACE panel2
Bob:   PICK blue_square PLACE panel4
Chad:  PICK yellow_trapezoid PLACE panel6
```

结果：`Task Constraints` 失败。  
原因：`pink_polygon` 不能放到 `panel2`，`blue_square` 不能放到 `panel4`。

2. `replan1`

```text
Alice: PICK blue_square PLACE panel2
Bob:   PICK pink_polygon PLACE panel4
Chad:  PICK yellow_trapezoid PLACE panel6
```

结果：`Reachability failed / Out of reach`。  
说明语义目标更接近正确，但底层几何执行不可达。

3. `replan2`

```text
Alice: PICK yellow_trapezoid PLACE panel2
Bob:   PICK pink_polygon PLACE panel4
Chad:  PICK blue_square PLACE panel6
```

结果：`Task Constraints` 失败。  
原因：`yellow_trapezoid` 不能放 `panel2`，`blue_square` 不能放 `panel6`。

4. `replan3`

```text
Alice: PICK pink_polygon PLACE panel4
Bob:   PICK blue_square PLACE panel2
Chad:  WAIT
```

结果：`Reachability failed / Out of reach`。  
说明减少并行动作也不能解决几何可达性问题。

5. `replan4`

```text
Alice: PICK blue_square PLACE panel2
Bob:   PICK pink_polygon PLACE panel4
Chad:  PICK yellow_trapezoid PLACE panel6
```

结果：再次 `Reachability failed / Out of reach`。

### Failure Pattern

`run_0` 的 `step_0` 到 `step_19` 并没有形成“逐步推进”的执行链，而是在同一初始状态上重复上述 5 个候选计划。根因是：

- 没有任何一次动作序列被成功执行到改变场景状态
- 因此后续 step 看到的 scene description 基本不变
- 模型在 `Task Constraints` 和 `Reachability failed` 两种错误之间反复切换

简化后的时间线可以概括为：

1. 初始错误放置，触发 `Task Constraints`
2. 改成目标 panel 正确的直送方案，触发 `Reachability failed`
3. 更换搬运对象/机器人，再触发 `Task Constraints`
4. 让部分机器人 `WAIT`，仍触发 `Reachability failed`
5. 回到直送方案，再次失败
6. 上述 5 种尝试在后续 19 个 step 中循环

### Diagnosis

`sort` 的问题不是“模型不会输出动作”，而是：

- 符号级规则理解不稳定，先违反物块放置约束
- 修正符号约束后，又无法满足几何可达性
- prompt 中的 reachable 描述与执行器中的真实位姿可达性没有充分对齐

因此最终 5 个 run 全部停在失败循环中，没有完成任何有效状态推进。

## Cabinet

### Task Summary

`cabinet` 的 prompt 要求 3 个机器人协同打开柜门，将 `mug` 和 `cup` 取出并放到对应 coaster。动作空间为：

1. `PICK <handle>`
2. `OPEN <handle>`
3. `PICK <object> PLACE <location>`
4. `WAIT`

并带有关键约束：

- 左右柜门都必须先被打开并保持开启
- 只有先 `PICK` 了 door handle，才能 `OPEN`
- `OPEN` 后需要机器人 `WAIT` 在原位持续撑门

可核查文件：

- `stdout`：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/02_cabinet/stdout.log`
- `script.js`：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/02_cabinet/runs/run_0/script.js`
- run 汇总：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/02_cabinet/summary.json`

### Action Timeline

与 `sort` 不同，`cabinet` 至少在 `step_0` 成功执行了一步。

#### Step 0

模型在第一轮给出了一个包含多段未来计划的响应：

```text
EXECUTE
NAME Alice ACTION PICK left_door_handle
NAME Bob ACTION WAIT
NAME Chad ACTION WAIT

EXECUTE
NAME Alice ACTION OPEN left_door_handle
NAME Bob ACTION WAIT
NAME Chad ACTION WAIT

EXECUTE
NAME Alice ACTION PICK mug
NAME Bob ACTION WAIT
NAME Chad ACTION PLACE cup on right_coaster

EXECUTE
NAME Alice ACTION PLACE mug on right_coaster
NAME Bob ACTION WAIT
NAME Chad ACTION WAIT
```

执行器只实际采用了第一段动作：

```text
Alice: PICK left_door_handle
Bob: WAIT
Chad: WAIT
```

这一步成功通过了规划与执行：

- `Plan success: True`
- `Plans all executed!`

因此 `run_0/step_0/execute.mp4` 被生成，环境状态也推进为：

- Alice 已抓住 `left_door_handle`
- 左门仍关闭
- 其余两机器人空手

#### Step 1 及之后

从 `step_1` 开始，模型试图推进右门协作，但陷入两类固定错误：

1. 解析级错误

```text
Alice: WAIT
Bob: PICK right_door_handle
Chad: OPEN right_door_handle
```

失败原因：

```text
Parsing failed! right_door_handle cannot be opened, robot Chad must first PICK it.
```

也就是 Chad 试图直接 `OPEN` 一个并非自己持有的把手，违反动作语义约束。

2. 任务约束错误

在解析失败后，模型常退回到：

```text
Alice: WAIT
Bob: PICK right_door_handle
Chad: PICK left_door_handle
```

失败原因：

```text
Task Constraints:
faild, Chad cannot reach door
```

即 Chad 根本到不了左门，动作在可达性上不成立。

### Failure Pattern

`cabinet` 的失败模式比 `sort` 更集中：

1. `step_0` 成功执行了 `Alice: PICK left_door_handle`
2. 场景进入“左门把手已被 Alice 抓住、其余未推进”的中间状态
3. 从 `step_1` 到 `step_19`，模型围绕右门协作反复输出两类错误动作
4. 没有新的有效动作被执行，因此状态基本卡死

从 `stdout.log` 和 `script.js` 可以看到，后续 round 反复出现：

- `Parsing failed! right_door_handle cannot be opened, robot Chad must first PICK it.`
- `Task Constraints: faild, Chad cannot reach door`

这一模式不只出现在 `run_0`，而是在 5 个 run 中普遍出现，最终全部停在 `steps19_success_False.json`。

### Diagnosis

`cabinet` 的主要问题不是底层 RRT，而是高层动作语义和角色分工不一致：

- 模型会把“PICK handle”和“OPEN handle”的执行主体混淆
- 模型没有稳定利用当前空间站位分配可达的门操作人
- 在第一步成功后，后续规划没有围绕已形成的中间状态收敛，而是进入固定错误循环

相比 `sort`，`cabinet` 至少证明 baseline 能完成一步真实执行；但它在“多机器人接力开门”这一关键子任务上无法形成合法且可达的后续动作。

## Overall Comparison

两项任务都失败，但失败形态不同：

- `sort`：从一开始就卡在“符号约束错误”与“几何可达性错误”的循环中，没有任何有效状态推进
- `cabinet`：第一步可以成功执行，但随后卡在“错误主体执行 OPEN”和“不可达 door 操作”的循环中

因此 baseline 的主要短板可以概括为：

1. 高层 prompt 规划缺乏对执行器硬约束的稳定建模
2. 当环境反馈指出错误后，重规划容易回到同一批候选动作，缺少真正的状态修正
3. 多机器人协作中的“谁来执行哪个子动作”没有与 reachability 充分绑定

## Rope

### Task Summary

`rope` 的 prompt 要求 Alice 和 Bob 同时抓住 rope 的前后两端，把重绳抬高越过障碍，再精确放入 groove。这个任务比前两个更依赖路径格式与几何约束。

动作空间为：

1. `PICK <obj> PATH <path>`
2. `PUT <obj> <location> PATH <path>`

关键约束包括：

- 两个机器人必须同时持绳
- 两侧 gripper 间距必须固定，否则 rope 会掉落
- `PATH` 必须恰好包含 4 个坐标
- 路径点要均匀分布
- PICK 和 PUT 都要求 top-down
- 机械臂高度必须在 `0.25` 到 `0.55` 之间

可核查文件：

- `stdout`：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/03_rope/stdout.log`
- `script.js`：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/03_rope/runs/run_0/script.js`
- 汇总：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/03_rope/summary.json`

### Action Timeline

`rope` 在 `run_0` 的第一步就卡住了，甚至没有成功完成初始抓取。

#### Step 0: First Attempt

模型首先输出：

```text
Alice: PICK rope_front_end PATH [(0.09,-0.07,0.51),(0.1,-0.05,0.5),(0.15,-0.03,0.49),(-1.21,0.41,0.49)]
Bob:   PICK rope_back_end  PATH [(0.05,1.10,0.62),(0.02,1.12,0.6),(0.01,1.14,0.59),(-0.54,0.48,0.59)]
```

环境反馈不是 reachability 或 task logic，而是直接判定 `PATH` 设计不合格：

- Alice 最后一步跨度过大
- 起点和第一个 waypoint 基本重合
- Bob 也有同样问题
- `Overall Distance std` 明显过高

也就是说，执行器先在“路径均匀性”这一层就拒绝了计划。

#### Subsequent Replans

之后模型开始反复微调中间点，例如：

```text
Alice: ... (0.12,-0.03,0.49) ...
Bob:   ... (0.07,1.14,0.59) ...
```

或：

```text
Alice: ... (0.11,-0.03,0.49) ...
Bob:   ... (0.08,1.14,0.59) ...
```

以及：

```text
Alice: ... (0.07,-0.03,0.49) ...
Bob:   ... (0.19,1.14,0.59) ...
```

但这些修改几乎都只是对倒数第二个 waypoint 做很小的数值扰动，无法从根本上解决：

- 末段距离过长
- 前段距离过短
- 全路径分布不均匀

在部分 run 中，模型还会尝试 `PUT` 动作，但出现次数很少，而且主导失败模式仍然发生在初始 `PICK` 阶段，说明连抓绳前置动作都没有稳定通过。

### Failure Pattern

`rope` 的失败模式比前两个任务更“前置”：

1. 场景初始状态下，模型就尝试同时抓绳两端
2. 计划几乎总是先被 `Path feedback` 拒绝
3. 模型收到反馈后只做局部数值微调，而不是重构整条路径
4. 个别情况下，经过调整后还会出现 `Collision detected: Alice-table`
5. 因为连初始抓取都未执行成功，环境状态没有推进，后续 step 重复在同一初始状态上试错

从 5 个 run 的总体统计来看：

- 主导动作几乎全是 `Alice PICK rope_front_end` 与 `Bob PICK rope_back_end`
- `PUT` 动作很少，说明大多数 episode 根本到不了放置阶段
- 5 个 run 全都在 `step 19` 失败结束，没有超时

### Diagnosis

`rope` 暴露出的核心问题是 baseline 无法满足“路径级”约束，而不仅仅是符号级动作约束。

具体表现为：

1. 模型知道要抓哪一端，但不会构造满足执行器要求的四点等距路径
2. 收到反馈后只对中间 waypoint 做微小修补，没有重新规划真正均匀的全路径
3. 在路径已经不合法的情况下，模型仍持续重复同类 `PICK` 尝试，缺乏策略切换
4. 少量样本还叠加了 `Alice-table` 碰撞，说明即便路径格式改善，几何安全性也未稳定满足

与前两个任务相比：

- `sort` 主要卡在符号约束与可达性不一致
- `cabinet` 主要卡在动作主体分配与门操作约束
- `rope` 则主要卡在连续路径生成质量，属于更底层的 motion-plan-compatible output 问题

## Updated Comparison

三项任务虽然都 0 成功，但失败层级并不相同：

- `sort`：高层搬运逻辑和几何可达性脱节
- `cabinet`：多机器人子任务分工与角色约束不稳定
- `rope`：连续路径生成不满足执行器要求，甚至无法通过初始抓取检查

因此 baseline 的整体短板可以进一步细化为：

1. 对离散动作约束的建模不稳定，容易违反“谁能做什么”的规则
2. 对几何可达性和角色分配缺乏稳定绑定
3. 对连续路径约束几乎没有形成有效的修正机制
4. 收到反馈后常停留在局部扰动，而不是做结构性重规划

## Sweep

### Task Summary

`sweep` 要求 Alice 持 dustpan、Bob 持 broom，协同把桌面 cubes 扫进簸箕，再由 Alice `DUMP` 到 trash bin。

动作空间为：

1. `MOVE <target>`
2. `SWEEP <target>`
3. `WAIT`
4. `DUMP`

关键约束：

- 只有 Bob 可以 `SWEEP`
- Bob `SWEEP` 时，Alice 必须在同一 cube 前 `WAIT`
- 只有簸箕里已有 cube 时，Alice 才能 `DUMP`

可核查文件：

- `stdout`：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/04_sweep/stdout.log`
- 汇总：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/04_sweep/summary.json`

### Action Timeline

`run_0` 的前几步是能正常执行的：

1. `step_0`

```text
Alice: MOVE red_cube
Bob:   WAIT
```

2. `step_1`

```text
Alice: WAIT
Bob:   MOVE red_cube
```

之后模型开始反复围绕同一目标输出：

```text
Alice: WAIT
Bob:   MOVE red_cube
```

再进一步进入大量：

```text
Alice: WAIT
Bob:   SWEEP red_cube
```

以及：

```text
Alice: DUMP
Bob:   MOVE green_cube
```

从 `stdout.log` 看，RRT 与执行本身大多成功，`Plan success: True` 和 `Plans all executed!` 出现非常频繁，说明这项任务的问题不是执行器无法走通，而是高层任务状态没有正确收敛。

### Failure Pattern

`sweep` 的异常之处在于：

- 计划可以执行
- 但任务依旧 0 成功

主导失败模式是：

1. 模型长时间围绕 `red_cube` 重复 `MOVE` / `SWEEP`
2. 在部分 run 中又开始夹杂 `blue_cube` / `green_cube`
3. 会频繁输出 `DUMP`，但整体任务状态没有按“所有 cubes 都进 bin”收敛
4. 少量样本出现约束错误：

```text
Task Constraints:
faild, Alice must WAIT while Bob SWEEPs
```

5. `run_2` 还出现了 1 次 timeout，在 `step_12` 提前终止

### Diagnosis

`sweep` 说明 baseline 已经能生成可执行动作链，但缺乏对“任务是否真正完成”的稳定追踪。

主要问题有三类：

1. 对物体状态更新不稳定，导致重复清扫同一 cube
2. 对 `DUMP` 时机判断不稳定，动作序列像在局部循环
3. 即便几何执行成功，高层策略仍无法覆盖全部目标物

因此 `sweep` 更像是“执行成功但任务管理失败”的案例。

## Sandwich

### Task Summary

`sandwich` 要求 Chad 和 Dave 按固定配方堆叠食材，其中：

- Chad 只能够到桌面右侧
- Dave 只能够到桌面左侧
- 一次只能有一个机器人执行 `PUT`
- 必须按 recipe 顺序处理

可核查文件：

- `stdout`：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/05_sandwich/stdout.log`
- 汇总：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/05_sandwich/summary.json`

### Action Timeline

`run_0` 一开始就出现明显的角色混乱：

```text
Chad: PICK bread_slice1
Dave: PUT bread_slice1 cutting_board
```

这会立刻触发解析错误，因为 Dave 并没有拿到 `bread_slice1`：

```text
Parsing failed! Object bread_slice1 cannot be PUT down, robot Dave is not in contact with it.
```

之后模型退化为：

```text
Chad: PICK bread_slice1
Dave: WAIT
```

但这又遇到几何/侧别约束问题：

```text
Reachability failed: Out of reach: Chad ...
```

由于 `bread_slice1` 在左侧，而 Chad 只能处理右侧，模型实际上一直在让错误的机器人去拿起始面包。

### Failure Pattern

`sandwich` 在 5 个 run 中高度一致：

- 不断尝试 `Chad PICK bread_slice1`
- 大量夹杂 `Dave PUT bread_slice1 cutting_board`
- 持续触发两类固定错误

主导失败模式：

1. 解析级错误  
`Dave` 试图 `PUT` 一个自己并未持有的物体

2. reachability 错误  
`Chad` 试图抓一个位于左侧、自己不可达的物体

因此它甚至没有跨过第一片面包的初始化阶段。

### Diagnosis

`sandwich` 暴露的是“角色-侧别-配方顺序”三者没有被同时满足：

1. 模型知道第一步要处理 `bread_slice1`
2. 但没有把“左侧物体应由 Dave 处理”稳定绑定进动作选择
3. 同时又把 `PICK` 与 `PUT` 错误地分配给不同机器人、放在同一轮里

所以这项任务本质上是离散协作语义错误，而不是 motion-level 的难题。

## Pack

### Task Summary

`pack` 要求 Alice 和 Bob 把 grocery items 装入 bin。和 `rope` 类似，它也要求每轮输出带 `PATH` 的连续动作：

1. `PICK <obj> PATH <path>`
2. `PLACE <obj> bin PATH <path>`

可核查文件：

- `stdout`：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/06_pack/stdout.log`
- 汇总：`/inspire/hdd/project/26summer-camp-09/26220235/code-official/output/run_20260519_080624/tasks/06_pack/summary.json`

### Action Timeline

`run_0` 的第一轮动作就是典型错误：

```text
Alice: PICK apple PATH [...]
Bob:   PLACE apple bin_front_left PATH [...]
```

这在语义上就不成立，因为 Bob 从未拿到 `apple`。执行器给出的反馈是：

```text
Parsing failed! Object apple cannot be picked, robot Bob is not in contact with it.
```

从整体统计看，5 个 run 里绝大多数动作都围绕同一个错误模板：

- Alice 持续尝试 `PICK apple`
- Bob 持续尝试 `PLACE apple ...`

说明模型把“同一轮一个机器人抓取、另一个机器人立刻放置同一物体”当成了默认协作模式。

### Failure Pattern

`pack` 的主导失败模式非常集中：

1. 从第一步开始就违反持物状态约束
2. 解析错误后仍反复输出同一类计划
3. 虽然 Alice 的 `PATH` 会换很多数值变体，但高层动作结构不变
4. 因为没有一次成功完成“先抓后放”的状态推进，所以整个场景始终停留在起始阶段

和 `rope` 不同，`pack` 这里主要不是先败在路径均匀性，而是先败在动作所有权与物体接触关系上。

### Diagnosis

`pack` 说明 baseline 在“带路径的协作搬运”里同时存在两层问题：

1. 高层语义错误  
把一个尚未被 Bob 持有的物体，直接让 Bob `PLACE`

2. 低层路径问题被掩盖  
由于语义错误先触发，很多 `PATH` 根本还没进入真正几何验证阶段

所以 `pack` 可以视为 `cabinet` 与 `rope` 的组合型失败：

- 像 `cabinet` 一样，错在动作主体和物体所有权
- 但又像 `rope` 一样，输出格式里本来还带有复杂连续路径

## Final Comparison

六个 case 的失败层次现在可以更完整地分为三类：

1. 离散协作语义错误  
`cabinet`、`sandwich`、`pack`

2. 离散目标正确但几何或可达性不收敛  
`sort`

3. 动作可执行但任务状态管理失败，或连续路径约束不收敛  
`sweep`、`rope`

综合来看，baseline 的共性短板是：

1. 缺乏稳定的“物体由谁持有、谁能操作、谁能到达”的内部状态约束
2. 对环境反馈的利用更像局部修补，而不是切换到新的有效策略
3. 在需要多步状态推进的任务中，容易进入重复循环
4. 在需要连续路径的任务中，输出质量与执行器要求存在明显脱节
