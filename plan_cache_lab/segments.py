"""参数段（参数域区间）划分。

“按区间复用”的缓存键不是单个参数值，而是参数域上的一个区间段：
- 固定策略：初始等宽 16 段，永不分裂（range-fixed）；
- 自适应策略：当一个段内不同参数值的反馈选择性差异过大时，
  按最大密度反差的相邻参数间隙把段一分为二，递归细化直到同质
  （range-adaptive）。分裂后反馈样本按参数迁移到子段，父段缓存条目
  失效，子段进入渐进重编译队列。

段是反馈隔离的边界：FeedbackBus 只按 segment_id 存取段内反馈，
一个段的观测永远不会被另一个段的编译读到。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Segment:
    sid: str
    lo: int          # 区间下界（含）
    hi: int          # 区间上界（含）
    depth: int = 0
    parent_sid: str | None = None
    child_sids: list[str] = field(default_factory=list)

    @property
    def width(self) -> int:
        return self.hi - self.lo + 1

    def contains(self, p: int) -> bool:
        return self.lo <= p <= self.hi


class Segmenter:
    """参数域 [k_min, k_max] 上的区间分区（叶子段构成完整划分）。"""

    def __init__(self, k_min: int = 0, k_max: int = 255,
                 initial_width: int = 16, adaptive: bool = True,
                 max_depth: int = 5, min_width: int = 1,
                 split_ratio: float = 8.0, split_min_params: int = 3,
                 split_min_samples: int = 8):
        self.k_min = k_min
        self.k_max = k_max
        self.initial_width = initial_width
        self.adaptive = adaptive
        self.max_depth = max_depth
        self.min_width = min_width
        self.split_ratio = split_ratio
        self.split_min_params = split_min_params
        self.split_min_samples = split_min_samples
        self.segments: dict[str, Segment] = {}
        self.root_ids: list[str] = []
        self.split_events: list[dict] = []
        self._build_initial()

    def _build_initial(self) -> None:
        lo = self.k_min
        idx = 0
        while lo <= self.k_max:
            hi = min(self.k_max, lo + self.initial_width - 1)
            sid = f"seg-{idx:02d}"
            seg = Segment(sid=sid, lo=lo, hi=hi, depth=0)
            self.segments[sid] = seg
            self.root_ids.append(sid)
            lo = hi + 1
            idx += 1

    # ---- 解析 -----------------------------------------------------------
    def resolve(self, p: int) -> Segment:
        """返回包含参数 p 的当前叶子段。"""
        for seg in self.segments.values():
            if not seg.child_sids and seg.contains(p):
                return seg
        # 理论不可达：分区始终覆盖整个域
        raise KeyError(f"parameter {p} outside domain "
                       f"[{self.k_min},{self.k_max}]")

    def leaf_segments(self) -> list[Segment]:
        return [s for s in self.segments.values() if not s.child_sids]

    def fixed_bucket_id(self, p: int, width: int | None = None) -> str:
        """规范的初始等宽桶 id（跨策略对照用的公共标签）。"""
        w = self.initial_width if width is None else width
        idx = (p - self.k_min) // w
        return f"seg-{idx:02d}"

    # ---- 自适应分裂 -----------------------------------------------------
    def suggest_split(self, seg: Segment,
                      param_means: dict[int, float],
                      param_n: dict[int, int],
                      preferences: dict[int, str] | None = None
                      ) -> int | None:
        """根据段内逐参数反馈决定分裂边界，返回分界 b（左 [lo,b-1]）。

        两类证据，优先使用计划偏好：
        1. preferences：用段内各参数学到的选择性代入代价模型得到的最优计划
           （full_scan/index_scan）。若同一段内不同参数偏好不同计划，说明
           一个区间已经混杂了“稀疏应走索引 / 密集应走扫描”两类负载，在
           偏好翻转的相邻参数间隙切分 —— 这是“不把一个参数段的反馈错用到
           另一个参数段”的边界细化；
        2. 密度反差兜底：相邻参数的平均命中行数存在 >= split_ratio 的反差，
           选反差最大的间隙。

        条件：段深度/宽度允许；至少 split_min_params 个参数有样本；总样本
        量 >= split_min_samples。
        """
        if not self.adaptive:
            return None
        if seg.depth >= self.max_depth or seg.width <= self.min_width:
            return None
        observed = sorted(
            p for p in param_means
            if seg.contains(p) and param_n.get(p, 0) >= 1
            and param_means[p] > 0
        )
        total_n = sum(param_n.get(p, 0) for p in observed)
        if total_n < self.split_min_samples or len(observed) < self.split_min_params:
            return None

        # 1) 计划偏好翻转边界
        if preferences:
            transitions: list[tuple[float, int, int]] = []
            for p1, p2 in zip(observed, observed[1:]):
                pref1 = preferences.get(p1)
                pref2 = preferences.get(p2)
                if pref1 is None or pref2 is None or pref1 == pref2:
                    continue
                m1, m2 = param_means[p1], param_means[p2]
                contrast = max(m1, m2) / max(min(m1, m2), 1e-9)
                transitions.append((contrast, p1, p2))
            if transitions:
                _contrast, p_left, p_right = max(transitions, key=lambda x: x[0])
                boundary = (p_left + p_right) // 2 + 1
                if self._boundary_valid(seg, boundary):
                    return boundary

        # 2) 密度反差最大间隙
        best_gap: tuple[float, int, int] | None = None  # (ratio, p_left, p_right)
        for p1, p2 in zip(observed, observed[1:]):
            m1, m2 = param_means[p1], param_means[p2]
            ratio = max(m1, m2) / max(min(m1, m2), 1e-9)
            if ratio >= self.split_ratio and (
                best_gap is None or ratio > best_gap[0]
            ):
                best_gap = (ratio, p1, p2)
        if best_gap is None:
            return None
        _ratio, p_left, p_right = best_gap
        boundary = (p_left + p_right) // 2 + 1
        if not self._boundary_valid(seg, boundary):
            boundary = p_left + 1
            if not self._boundary_valid(seg, boundary):
                return None
        return boundary

    def _boundary_valid(self, seg: Segment, boundary: int) -> bool:
        return (boundary - seg.lo >= self.min_width
                and seg.hi + 1 - boundary >= self.min_width)

    def split(self, sid: str, boundary: int, step: int = 0,
              reason: str = "feedback_heterogeneity") -> tuple[Segment, Segment]:
        seg = self.segments[sid]
        left_id = f"{sid}-L"
        right_id = f"{sid}-R"
        # 防止 id 碰撞（理论上不会重复分裂叶子）
        suffix = 0
        while left_id in self.segments or right_id in self.segments:
            suffix += 1
            left_id = f"{sid}-L{suffix}"
            right_id = f"{sid}-R{suffix}"
        left = Segment(sid=left_id, lo=seg.lo, hi=boundary - 1,
                       depth=seg.depth + 1, parent_sid=sid)
        right = Segment(sid=right_id, lo=boundary, hi=seg.hi,
                        depth=seg.depth + 1, parent_sid=sid)
        seg.child_sids = [left_id, right_id]
        self.segments[left_id] = left
        self.segments[right_id] = right
        self.split_events.append({
            "step": step,
            "parent": sid,
            "lo": seg.lo, "hi": seg.hi,
            "boundary": boundary,
            "left": f"{left.lo}-{left.hi}",
            "right": f"{right.lo}-{right.hi}",
            "reason": reason,
        })
        return left, right

    def lineage(self) -> list[dict]:
        return list(self.split_events)
