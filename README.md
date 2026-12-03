# plan_cache_lab —— 本地计划缓存 × 执行反馈通道 × 参数区间隔离对照实验

> 同一个参数化查询 `SELECT id, k FROM events WHERE k = :p`，在偏斜数据上的最优计划会随
> **参数区间**剧烈翻转：稀疏值走二级索引（少量回表），密集值全表顺序扫描反而更省。
> 本项目用一个零第三方依赖的 Python 3.11 标准库实验台，回答题目提出的三个问题：
>
> 1. 做一个**本地计划缓存 + 执行反馈通道**，并逐步加入偏斜数据；
> 2. 用**作用域/区间隔离**保证“一个参数段的反馈绝不被错用到另一个参数段”；
> 3. 对照**按语句复用**（一个 SQL 文本一条计划、反馈混合聚合）与**按区间复用**
>    （固定 16 桶 vs 自适应递归分裂），在**统计未更新**与**渐进重编译**两种条件下，
>    核对 **结果正确性、页读量、缓存占用**。

所有数字由确定性种子（`26111355`）生成，`python3 run_benchmark.py` 可一键复现；
报告（中文 Markdown + 5 张手写 SVG 图表）在 [`reports/report.md`](reports/report.md)
（full，892 查询）与 [`reports-smoke/report.md`](reports-smoke/report.md)（smoke，248 查询）。

---

## 1. 结论速览

### 主实验（full 规模：140,000 行终态表，892 个时间线查询 × 4 策略 = 3,568 条记录）

| 复用粒度 / 策略 | 累计读量(逻辑页) | 对 Oracle 超额 | 相对 Oracle | 缓存条目(末态/峰值) | 结果错误 / 作用域越界 |
| --- | ---: | ---: | ---: | ---: | ---: |
| **Oracle 逐参数精确下界** | **653,915** | 0 | 100.0% | — | — |
| 按语句复用（单计划 + 混合反馈） | 838,324 | 184,409 | 128.2% | 1 / 1 | 0 / 0 |
| 按区间·固定 16 段 | 745,257 | 91,342 | 114.0% | 16 / 16 | 0 / 0 |
| **按区间·自适应分裂 + 预算 1 渐进重编译** | **655,523** | **1,608** | **100.25%** | 19 / 19 | **0 / 0** |
| 按区间·自适应 + 预算 ∞ 全量重编译 | 655,523 | 1,608 | 100.25% | 19 / 19 | 0 / 0 |

smoke 规模（10,500 行，248 查询）结论同序：statement 17,144 → fixed 12,591 →
adaptive/full 10,702（Oracle 10,511；adaptive 仅超 1.82%）。

**关键轨迹（均由逐查询 CSV 与重编译审计核对，详见报告 §6/§7）：**

- **按语句复用的失败不是“没学到”，而是“学混了”**：统计停在均匀 v1 的整个 Ramp
  （480 查询）中唯一计划始终是索引——热键 p=0/1 的高命中被全参数域的稀疏观测稀释，
  Ramp 超额 26,893 页；ANALYZE 后混合反馈继续累积，直到 qidx=702（p=132）才把唯一计划
  翻成 scan，随后被热键流量单向锁定，最终 sweep 44/44 全扫描，22 个扫描参数中仅 p=0,1
  等于 Oracle。
- **固定 16 段隔离了语句级混合，却没隔离段内异质**：`seg-00=[0,15]` 同时含密集
  p=0/1 与稀疏 p=2..15，段级反馈在 qidx=409（L3，p=1）把整段推向 scan；sweep 中
  15/22 参数等于 Oracle，出错参数全部落在 seg-00（`[2,3,4,7,8,11,15]`）。
- **自适应分裂把边界切在偏好翻转处**：3 次分裂把 `[0,15]` 递归细化为
  `[0,0] / [1,1] / [2,3] / [4,15]`（边界步骤 q24 b=1、q75 b=4、q97 b=2），
  反馈按参数迁移到子段。Ramp 内仅 2 次反馈重编译即完成纠错（q287 `seg-00-L`、
  q569 `seg-00-R-L-L` 翻 scan），全部 1,608 页超额都在统计未更新的适应瞬态；
  ANALYZE 后 refresh/sweep 超额为 **0**，sweep 22/22 等于 Oracle。
- **渐进 vs 全量重编译终态等价**：预算 1 时 19 个失效条目按“命中数+1000”优先级
  逐个重编译，refresh 窗口有 7 次 stale_served（full 规模这些旧计划正是 Ramp 反馈
  已选出的正确计划，超额 0）；预算 ∞ 在同一 tick 重编译全部，stale_served=0；
  两变体最终读量、缓存条目/字节、逐参数结果完全相同。
- **正确性**：3,568 条记录的结果集与页式索引参考实现逐一相等（mismatch=0），
  并用标准库 `sqlite3` 把同一份数据装入内存库交叉核对 61 个参数（full），`ok=True`。

### 最小污染复现（`python3 run_benchmark.py contam`，34 个查询）

一张 2,000 行小表：p=0 占 1,200 行（打乱散布）→ scan 32 页 < index 45 页；
p=15 仅 3 行 → index 7 页 < scan 32 页；统计故意停在“全域均匀 20 行/键”。
序列 `[p=15]×10 → [p=0]×14 → [p=15]×10`：

| 策略 | 稀疏预热 读/Oracle | 密集进入 读/Oracle | 稀疏回访 读/Oracle（超额） | 全程 读/Oracle |
| --- | --- | --- | --- | --- |
| 按语句复用 | 70 / 70 | 474 / 448（+26） | **320 / 70（+250，全部误走 scan）** | 864 / 588 |
| 固定 16 段 | 70 / 70 | 474 / 448（+26） | **320 / 70（+250）** | 864 / 588 |
| 自适应分裂 | 70 / 70 | 526 / 448（+78 过渡） | **70 / 70（+0，全部走索引）** | **666 / 588** |

自适应在 step 10 检测到段内计划偏好翻转，按边界 8 分裂为 `[0,7]` 与 `[8,15]`，
反馈随参数迁移；step 16 稠密子段 `seg-00-L` 翻 scan，稀疏子段 `seg-00-R` 冷编译即
采用迁移来的 p=15 反馈选择索引——**串用被结构性消除**。

---

## 2. 架构与“反馈不串段”的四个结构保证

```
                         scenario.py（确定性时间线）
   bootstrap+ANALYZE v1 → 5 级偏斜重写（不 ANALYZE）→ ANALYZE v2 → refresh → sweep
                                        │
            ┌───────────────────────────┴───────────────────────────┐
            ▼                                                         ▼
   World（共享 Table 页式堆 + 真实排序二级索引 + 版本化 Statistics）
            │  每个 QueryEvent：先 scheduler_tick(qidx)，再四策略并行 execute
            ▼
   QueryEngine.execute 主通道（engine.py）
   1. 解析作用域：statement → key=("stmt", id)，scope=stmt:q_events_by_k
                  segment    → Segmenter.resolve(p) → key=("seg",id,sid)，scope=seg:<sid>
   2. 调度器按预算重编译到期条目（cache.scheduler_tick）
   3. 缓存查找：miss → 用 统计+该作用域反馈 当场编译；fresh 命中；stale/dirty 旧计划继续服务
   4. Table.execute(plan, p) 真实执行，ReadMeter 精确计量三类页读 + 结果主键
   5. 结果与 index.lookup_ids 参考实现比对；ExecutionObservation 写入 FeedbackBus（带 scope）
   6. 自适应：suggest_split（偏好翻转优先 / 密度反差兜底）→ split → bus.migrate_segment
      → cache.discard(父段)
   7. 漂移顾问 recommend_from_feedback → mark_feedback_dirty → 下 tick 按预算重编译
            │
            ▼
   experiment.py 聚合（阶段/参数类别/逐参数 sweep）+ Oracle + SQLite 交叉核对 + 断言
            │
            ▼
   report.py（Markdown + CSV + summary.json + contamination.json）
   charts.py（5 张零依赖 SVG + index.html）
```

四个保证（都有测试锁定，见 `tests/`）：

1. **键即作用域**：语句策略的缓存键与反馈 scope 都只有语句维度；区间策略的键与
   scope 都带叶子段 `sid`。编译器只接收调用方传入的、属于该键作用域的
   `FeedbackView`，代码路径上读不到其他段的反馈（`test_cache.py` /
   `test_feedback_bus.py`）。
2. **访问可审计**：`FeedbackBus.access_log` 记录每次 scope 读取的 `(step, scope,
   purpose)`；实验结束对四个引擎做结构审计 `scope_access_violations == 0`
   （`test_end_to_end_smoke.py::test_scope_audit_zero_for_all_policies`）。
3. **分裂即迁移**：分裂时旧段 scope 中逐参数 `ParamFeedback`（含 EWMA 历史）按
   `p < boundary` 原样迁移到两个子段，父段缓存条目作废；子段从此独立累计
   （`test_feedback_bus.py::test_migrate_segment_splits_param_feedback_by_boundary`）。
4. **统计版本失效**：ANALYZE 使 `stats_version` 前进，`mark_stats_stale` 把所有条目
   置 `stale_stats` 并入队（优先级 `hits + 1000`）；统计失效期间反馈 dirty 标记
   不能抢占队列，保证“先刷新统计、再融合反馈”的顺序
   （`test_cache.py::test_feedback_dirty_blocked_while_stats_stale`）。

---

## 3. 快速开始

要求：Python 3.11+（仅用标准库；`sqlite3` 为标准库模块，用于结果语义交叉核对）。

```bash
# 完整实验 + 中文报告 + 图表（约 10–12 秒，产出 reports/）
python3 run_benchmark.py run --scale full --out reports

# 快速冒烟（约 2–3 秒，产出 reports-smoke/）
python3 run_benchmark.py run --scale smoke --out reports-smoke

# 最小污染复现（打印三策略 JSON）
python3 run_benchmark.py contam
# 等价模块形式：python3 -m plan_cache_lab contam
# 直接运行污染模块：python3 -m plan_cache_lab.contamination

# 全量测试（53 个用例，约 1 秒）
python3 -m unittest discover -s tests -v

# 一键验证：测试 + 污染断言 + 两套报告再生 + SVG XML 校验
bash scripts/verify.sh
```

CLI 参数：`--scale {full,smoke}`（默认 full）、`--out DIR`（默认 `reports`）、
`--seed N`（默认场景种子 26111355）、`--no-sqlite`（跳过 SQLite 交叉核对）。
不带子命令时 `python3 run_benchmark.py --scale smoke` 等价于 `run --scale smoke`。

也可以作为包使用：

```python
from plan_cache_lab.experiment import run_experiment
from plan_cache_lab.contamination import run_contamination_demo

result = run_experiment(scale="smoke", do_sqlite=True)
print(result["assertions"]["read_totals"])
demo = run_contamination_demo()
print(demo["results"]["range-adaptive"]["total_reads"])  # 666
```

---

## 4. 实验设计与方法要点

**时间线（full / smoke 同构，仅规模与查询数不同）**

| 阶段 | 事件 | full 查询数 | smoke 查询数 |
| --- | --- | ---: | ---: |
| baseline | 均匀装载 + ANALYZE 得统计 v1 | 128 | 24 |
| skew-l1..l5 | 5 次全表偏斜重写（热键 {0..3} 承载 12%→65%），**不 ANALYZE** | 96/级 | 24/级 |
| refresh | ANALYZE 得统计 v2 → 全部条目失效 → 预算渐进重编译 | 240 | 60 |
| sweep | 22 个代表参数（热键/边界/尾部）各 2 次 | 44 | 44 |

**页级模拟存储（教学级但计量精确）**：堆 64 行/页；`k` 上有真实排序二级索引
（128 项/索引叶页，等值查找 3 次 B-tree 寻路读）；`ReadMeter` 精确统计顺序堆页、
查询内去重的随机回表堆页、索引页，三类 I/O 同权 1.0——因此优化器目标与报告读量
同一口径，报告中的读量全部来自真实页结构而非估算。规划器内部用球-盒期望
`H·(1-(1-1/H)^c)` 估计回表页数，仅用于编译决策。

**反馈与编译**：逐参数 EWMA（α=0.4）跟踪真实命中行数；作用域内按查询频次
（样本数）加权得到代表性密度；编译时与版本化直方图的区间均值做收缩融合
`w = min(0.85, n/24)`（少于 6 样本只信统计）；代价比较带 0.98 迟滞带，近 tie
偏好索引；同一缓存条目两次反馈重编译最小间隔 3 步冷却。所有阈值都是各模块中
公开的固定常量，四策略共用，不做调参迎合结论。

**对照矩阵**：`statement`（键 `(stmt)`，反馈全参数混合，预算 1）、
`range-fixed`（16 个等宽段永不分裂，预算 1）、
`range-adaptive`（初始 16 段 + 偏好翻转/密度比 ≥8 驱动递归分裂，max_depth 5、
min_width 1，预算 1）、`range-adaptive-full`（同 adaptive，统计后预算 10⁹
一次性重编译）。每个查询对每个策略记录 34 个字段（`metrics_per_query.csv`），
并独立计算 Oracle（两计划精确读量取小）。

**正确性核对**：每条执行记录比对自研索引的结果主键集合；实验末尾把最终表全部
`(id,k)` 装入内存 SQLite，对全部探针参数 + 16 个随机参数执行
`SELECT id FROM events WHERE k=? ORDER BY id` 交叉核对（full 61 个参数）。

---

## 5. 产物与目录结构

```
/workspace
├── run_benchmark.py            # 入口脚本（转发 plan_cache_lab.cli）
├── scripts/verify.sh           # 一键验证（测试 + 再生 + SVG 校验）
├── README.md
├── plan_cache_lab/
│   ├── model.py                # 页式堆表 / 排序索引 / ReadMeter / 精确读量 / 球盒估算
│   ├── stats.py                 # 版本化等宽直方图（ANALYZE、桶/区间均值）
│   ├── segments.py               # 16 初始段、resolve、suggest_split、split 谱系
│   ├── feedback.py             # ExecutionObservation、逐参数 EWMA、FeedbackBus、迁移/审计
│   ├── cache.py                # Plan/PlanCache：两种键、LRU 上限、状态机、优先级调度
│   ├── planner.py              # 统计×反馈融合编译、0.98 迟滞、漂移推荐
│   ├── engine.py               # execute 主通道：查找→执行→反馈→分裂→漂移
│   ├── scenario.py             # 确定性时间线与两种 scale 配置
│   ├── contamination.py        # 段反馈串用最小复现（同时是测试夹具）
│   ├── sqlite_check.py          # sqlite3 独立语义交叉核对
│   ├── experiment.py           # 四策略回放、Oracle、聚合、断言、CSV 字段
│   ├── charts.py               # 5 张 SVG + index.html（零依赖手写）
│   ├── report.py               # Markdown/CSV/JSON 编排与动态中文报告
│   └── cli.py / __main__.py    # 命令行
├── tests/                      # 53 个 unittest 用例（8 个模块）
│   ├── test_model.py           # 页计量/crossover 精确事实
│   ├── test_stats_planner.py   # 统计、融合权重、翻转阈值、迟滞
│   ├── test_feedback_bus.py   # 作用域隔离、审计、分裂迁移
│   ├── test_cache.py           # 键模式、LRU、失效、调度预算/优先级
│   ├── test_segments.py        # 边界归属、分裂证据/闸门/谱系
│   ├── test_contamination.py   # 污染复现的全部锁定数字
│   ├── test_end_to_end_smoke.py# smoke 全链路 + SQLite + 确定性
│   └── test_report_cli.py      # 报告产物/SVG/CLI
├── reports/                    # full 产物（提交作为证据）
│   ├── report.md               # 中文报告（11 节，含轨迹审计）
│   ├── summary.json            # 聚合/断言/缓存与反馈快照/审计日志（无逐记录）
│   ├── metrics_per_query.csv   # 3,568 行 × 34 列逐查询明细
│   ├── contamination.json     # 最小复现结果
│   └── charts/                 # 5 SVG + index.html
└── reports-smoke/               # smoke 产物（同构，快速核对）
```

图表（浏览器打开 `reports/charts/index.html`，每个图形元素带 `<title>` 悬停
明细）：累计读量时间线、缓存占用（条目/字节）、逐参数读量柱状对照、
ANALYZE 后渐进重编译进度（含 stale-served rug）、污染复现阶段对比。

---

## 6. 边界与说明

- **读量口径**：逻辑页 I/O 计数，不是墙钟时间；`elapsed_us` 仅记录 Python 执行
  耗时。存储/执行是教学级模拟，但页结构、索引切片、回表去重与 crossover 都是
  精确计算，结论不依赖拟合参数。
- **常量公开且固定**：64 行/页、128 索引项/叶页、3 次寻路、EWMA α=0.4、融合
  上限 0.85、最小样本 6、冷却 3 步、分裂最小参数 3（污染夹具用 2）/最小样本 8/
  密度比 8/最大深度 5/最小宽度 1、LRU 上限 64。本实验中峰值驻留至多 19 条，
  LRU 淘汰从未发生；条目更替全部来自分裂作废（测试与报告 §8 均有计数）。
- **SQLite 的角色**：仅用于结果集语义的独立交叉核对；计划选择与读量对照全部在
  模拟存储内完成，不依赖 SQLite 的优化器。
- **生成产物**：`reports*/` 由代码生成并随仓库提交，便于直接审阅；修改代码或
  场景后重跑 `bash scripts/verify.sh` 即可刷新全部数字、图表与测试。
- 环境无第三方依赖；测试与运行只需 Python 3.11+（开发验证环境为 Python 3、
  SQLite 3.40.1，Linux）。
