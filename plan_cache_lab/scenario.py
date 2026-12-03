"""实验场景：逐步加入偏斜数据的时间线 + 确定性查询流。

“逐步加入偏斜数据”建模为 5 个偏斜等级的全表分布迁移（数据重写/重分布）：
每个 ramp 等级把整张表按当前偏斜参数重新生成并打乱物理放置，因此热键在
所有堆页中散布，密度差异直接决定 index vs full-scan 的读量 crossover。

时间线（full 规模）：
  1. bootstrap：装载 40,000 行均匀数据（k∈[0,255]）并 ANALYZE
     -> 统计 v1（对初始数据准确，约 153 行/键）；128 个基线查询，
     所有策略缓存预热（全部选择索引）；
  2. skew-ramp L1..L5：每级用更高偏斜重写全表（行数 60k→140k，
     热键集合 k∈{0,1,2,3} 承载的行比例 0.12→0.65，且 k=0 越来越集中）；
     每级后 96 个查询。此阶段**不 ANALYZE**，统计停留在 v1 ——
     “统计未更新”条件，计划纠错只能靠执行反馈通道；
  3. refresh：再次 ANALYZE -> 统计 v2，所有缓存条目标记失效；随后 240 个
     查询，调度器按预算（1 条目/步）渐进重编译 —— “渐进重编译”条件；
     另设 budget=∞ 的全量重编译对照策略。

查询流每级都包含固定 probe 参数（热键/边界/尾部代表），保证每个参数段
都有反馈样本；其余查询按该级别的热点概率随机抽取。
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from .model import Table
from .stats import Statistics, analyze_table

K_MIN = 0
K_MAX = 255
INITIAL_WIDTH = 16
HOT_KEYS = (0, 1, 2, 3)
DOMAIN_KEYS = K_MAX - K_MIN + 1

# 固定探针参数：4 个热键 + 混合区 + 桶边界 + 尾部代表
PROBE_PARAMS = [
    0, 1, 2, 3,
    4, 5, 6, 7, 8, 11, 15,
    16, 17, 23, 31, 32, 47, 63, 64, 95, 127, 128, 191, 200, 255,
]

# 收敛后的参数扫描：覆盖热键/边界/稀疏尾部，每个参数重复 2 次，
# 用于在所有缓存与分段稳定后核对“逐参数”的计划与读量。
SWEEP_PARAMS = [
    0, 1, 2, 3, 4, 7, 8, 11, 15, 16, 23, 31, 32,
    47, 63, 64, 95, 127, 128, 191, 200, 255,
]

# 每个 ramp 等级：(全表行数, 热键承载比例, 热键内权重, 查询热点概率)
RAMP_LEVELS_FULL = [
    (60_000, 0.12, (0.60, 0.20, 0.12, 0.08), 0.20),
    (80_000, 0.28, (0.65, 0.15, 0.12, 0.08), 0.35),
    (100_000, 0.45, (0.70, 0.14, 0.10, 0.06), 0.50),
    (120_000, 0.60, (0.76, 0.14, 0.07, 0.03), 0.65),
    (140_000, 0.65, (0.82, 0.13, 0.04, 0.01), 0.80),
]

RAMP_LEVELS_SMOKE = [
    (4_000, 0.12, (0.60, 0.20, 0.12, 0.08), 0.20),
    (5_500, 0.28, (0.65, 0.15, 0.12, 0.08), 0.35),
    (7_000, 0.45, (0.70, 0.14, 0.10, 0.06), 0.50),
    (8_500, 0.60, (0.76, 0.14, 0.07, 0.03), 0.65),
    (10_500, 0.65, (0.82, 0.13, 0.04, 0.01), 0.80),
]

SCALE_FULL = {
    "initial_n": 40_000,
    "ramp_levels": RAMP_LEVELS_FULL,
    "baseline_queries": 128,
    "ramp_queries_per_level": 96,
    "progress_queries": 240,
    "tail_random_probes": 24,
    "seed": 26111355,
}

SCALE_SMOKE = {
    "initial_n": 3_000,
    "ramp_levels": RAMP_LEVELS_SMOKE,
    "baseline_queries": 24,
    "ramp_queries_per_level": 24,
    "progress_queries": 60,
    "tail_random_probes": 8,
    "seed": 26111355,
}


@dataclass
class DataEvent:
    kind: str            # "bootstrap" | "replace" | "analyze"
    phase: str
    label: str
    keys: list[int] = field(default_factory=list)   # 该数据事件对应的全表 k 值
    analyze: bool = False


@dataclass
class QueryEvent:
    kind: str = "query"
    phase: str = ""
    p: int = 0
    round_in_phase: int = 0


@dataclass
class Scenario:
    scale_name: str
    config: dict
    events: list
    probe_params: list[int]
    ramp_hot_query_prob: list[float]
    total_rows_final: int


class World:
    """所有策略共享同一个数据世界（表与统计），保证对照输入完全一致。"""

    def __init__(self, k_min: int = K_MIN, k_max: int = K_MAX,
                 bucket_width: int = INITIAL_WIDTH):
        self.k_min = k_min
        self.k_max = k_max
        self.bucket_width = bucket_width
        self.rows: list[tuple[int, int]] = []
        self.table: Table | None = None
        self.stats: Statistics | None = None
        self.data_epoch = 0
        self.stats_version = 0

    def load_initial(self, keys: list[int], step: int = 0) -> None:
        # id 即物理堆位置（与 SQLite INTEGER PRIMARY KEY 的 rowid 语义一致）
        self.rows = [(i + 1, k) for i, k in enumerate(keys)]
        self.table = Table(self.rows)
        self.data_epoch = 0
        self._analyze(step=step, label="bootstrap-uniform")

    def replace_table(self, keys: list[int]) -> None:
        """偏斜等级迁移：用新分布的全表重写堆（id 按新物理位置重排）。"""
        self.rows = [(i + 1, k) for i, k in enumerate(keys)]
        self.table = Table(self.rows)
        self.data_epoch += 1

    def refresh_stats(self, step: int = 0, label: str = "post-skew-analyze") -> Statistics:
        return self._analyze(step=step, label=label)

    def _analyze(self, step: int, label: str) -> Statistics:
        self.stats_version += 1
        self.stats = analyze_table(
            self.table, self.k_min, self.k_max,
            bucket_width=self.bucket_width, version=self.stats_version,
            step=step, label=label,
        )
        return self.stats


def _uniform_keys(n: int, rng: random.Random) -> list[int]:
    return [rng.randint(K_MIN, K_MAX) for _ in range(n)]


def _skewed_table_keys(n_rows: int, hot_share: float,
                       hot_weights: tuple[float, ...],
                       rng: random.Random) -> list[int]:
    """生成一个偏斜等级的全表 k 值；整体打乱，使密度差异体现在页级散布上。"""
    keys: list[int] = []
    n_hot = int(round(n_rows * hot_share))
    tail_keys = [k for k in range(K_MIN, K_MAX + 1) if k not in HOT_KEYS]
    for i in range(n_rows):
        if i < n_hot:
            k = rng.choices(HOT_KEYS, weights=hot_weights, k=1)[0]
        else:
            k = rng.choice(tail_keys)
        keys.append(k)
    rng.shuffle(keys)
    return keys


def build_scenario(scale: str = "full", seed: int | None = None) -> Scenario:
    cfg = dict(SCALE_FULL if scale == "full" else SCALE_SMOKE)
    if seed is not None:
        cfg["seed"] = seed
    rng = random.Random(cfg["seed"])

    tail_probes = sorted(rng.sample(
        [k for k in range(K_MIN, K_MAX + 1) if k not in PROBE_PARAMS],
        cfg["tail_random_probes"],
    ))
    probes = sorted(set(PROBE_PARAMS + tail_probes))

    events: list = []
    # 1) 初始均匀数据 + ANALYZE（统计 v1）
    initial_keys = _uniform_keys(cfg["initial_n"], rng)
    events.append(DataEvent(kind="bootstrap", phase="baseline",
                            label="initial-uniform+analyze", keys=initial_keys,
                            analyze=True))
    for i in range(cfg["baseline_queries"]):
        p = probes[i % len(probes)] if i < len(probes) else rng.randint(K_MIN, K_MAX)
        events.append(QueryEvent(phase="baseline", p=p, round_in_phase=i))

    # 2) 五个偏斜等级：全表重分布 + 查询（不 ANALYZE）
    hot_query_probs = [lvl[3] for lvl in cfg["ramp_levels"]]
    for level, (n_rows, hot_share, weights, qprob) in enumerate(cfg["ramp_levels"]):
        keys = _skewed_table_keys(n_rows, hot_share, weights, rng)
        events.append(DataEvent(
            kind="replace", phase=f"skew-l{level+1}",
            label=f"skew-ramp-{level+1} n={n_rows} hot_share={hot_share}",
            keys=keys))
        nq = cfg["ramp_queries_per_level"]
        for i in range(nq):
            if i < len(probes):
                p = probes[i % len(probes)]
            elif rng.random() < qprob:
                p = rng.choices(HOT_KEYS, weights=weights, k=1)[0]
            else:
                p = rng.randint(K_MIN, K_MAX)
            events.append(QueryEvent(phase=f"skew-l{level+1}", p=p,
                                    round_in_phase=i))

    # 3) 统计刷新（v2）+ 渐进重编译窗口
    events.append(DataEvent(kind="analyze", phase="refresh",
                            label="analyze-post-skew", analyze=True))
    last_weights = cfg["ramp_levels"][-1][2]
    nq = cfg["progress_queries"]
    for i in range(nq):
        if i < len(probes):
            p = probes[i % len(probes)]
        elif rng.random() < 0.80:
            p = rng.choices(HOT_KEYS, weights=last_weights, k=1)[0]
        else:
            p = rng.randint(K_MIN, K_MAX)
        events.append(QueryEvent(phase="refresh", p=p, round_in_phase=i))

    # 4) 收敛扫描：固定参数清单各 2 次（无数据/统计变化）
    sweep_index = 0
    for p in SWEEP_PARAMS:
        for _rep in range(2):
            events.append(QueryEvent(phase="sweep", p=p,
                                     round_in_phase=sweep_index))
            sweep_index += 1

    total_final = cfg["ramp_levels"][-1][0]
    return Scenario(
        scale_name=scale, config=cfg, events=events, probe_params=probes,
        ramp_hot_query_prob=hot_query_probs, total_rows_final=total_final,
    )


def param_class(p: int) -> str:
    if p in HOT_KEYS:
        return "hot"            # 高密度热键（期望全表扫描）
    if 4 <= p <= 15:
        return "mixed-bucket"   # 与热键同处初始段但本身稀疏（段内混合）
    if p < 16:
        return "bucket0-other"
    return "tail"               # 稀疏尾部（期望索引）
