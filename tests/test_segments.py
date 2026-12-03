"""参数分段与自适应分裂测试。

核对：
- 初始 16 个等宽段完整覆盖 [0,255]，边界归属正确；
- 偏好翻转证据优先于密度兜底，污染夹具的分裂边界为 8；
- 递归分裂的边界计算 (p_left+p_right)//2+1；
- 样本/参数数/深度/宽度闸门；非自适应分段器不分裂。
"""

import unittest

from plan_cache_lab.segments import Segmenter, Segment
from plan_cache_lab.model import PLAN_FULL_SCAN, PLAN_INDEX_SCAN


class TestInitialPartition(unittest.TestCase):
    def setUp(self):
        self.seg = Segmenter(k_min=0, k_max=255, initial_width=16,
                             adaptive=True)

    def test_sixteen_buckets_cover_domain(self):
        leaves = self.seg.leaf_segments()
        self.assertEqual(len(leaves), 16)
        self.assertEqual([s.sid for s in leaves],
                         [f"seg-{i:02d}" for i in range(16)])
        self.assertEqual((leaves[0].lo, leaves[0].hi), (0, 15))
        self.assertEqual((leaves[15].lo, leaves[15].hi), (240, 255))
        # 拼接无重叠无缺口
        for a, b in zip(leaves, leaves[1:]):
            self.assertEqual(a.hi + 1, b.lo)

    def test_resolve_boundaries(self):
        cases = {0: "seg-00", 15: "seg-00", 16: "seg-01",
                 31: "seg-01", 32: "seg-02", 127: "seg-07",
                 128: "seg-08", 239: "seg-14", 240: "seg-15", 255: "seg-15"}
        for p, sid in cases.items():
            self.assertEqual(self.seg.resolve(p).sid, sid, msg=f"p={p}")

    def test_fixed_bucket_id_independent_of_adaptive_state(self):
        fixed = Segmenter(adaptive=False)
        self.assertEqual(fixed.fixed_bucket_id(0), "seg-00")
        self.assertEqual(fixed.fixed_bucket_id(15), "seg-00")
        self.assertEqual(fixed.fixed_bucket_id(200), "seg-12")
        self.assertEqual(fixed.fixed_bucket_id(255), "seg-15")


class TestSuggestSplit(unittest.TestCase):
    def test_preference_transition_boundary_is_midpoint_plus_one(self):
        # 污染夹具：seg-00=[0,15] 内只有 p=0（密集->scan）与 p=15（稀疏->index）
        seg = Segment(sid="seg-00", lo=0, hi=15, depth=0)
        seger = Segmenter(k_min=0, k_max=99, initial_width=16,
                          adaptive=True, split_min_params=2)
        means = {0: 1200.0, 15: 3.0}
        ns = {0: 1, 15: 10}
        prefs = {0: PLAN_FULL_SCAN, 15: PLAN_INDEX_SCAN}
        boundary = seger.suggest_split(seg, means, ns, preferences=prefs)
        # (0 + 15) // 2 + 1 = 8 -> 左 [0,7]，右 [8,15]
        self.assertEqual(boundary, 8)
        left, right = seger.split("seg-00", boundary, step=10)
        self.assertEqual((left.lo, left.hi), (0, 7))
        self.assertEqual((right.lo, right.hi), (8, 15))
        self.assertEqual(left.sid, "seg-00-L")
        self.assertEqual(right.sid, "seg-00-R")
        self.assertEqual(seger.lineage()[-1]["boundary"], 8)
        self.assertEqual(seger.lineage()[-1]["reason"],
                         "feedback_heterogeneity")
        # 分裂后 resolve 走叶子
        self.assertEqual(seger.resolve(0).sid, "seg-00-L")
        self.assertEqual(seger.resolve(7).sid, "seg-00-L")
        self.assertEqual(seger.resolve(8).sid, "seg-00-R")
        self.assertEqual(seger.resolve(15).sid, "seg-00-R")

    def test_density_ratio_fallback(self):
        seg = Segment(sid="seg-00", lo=0, hi=15, depth=0)
        seger = Segmenter(adaptive=True, split_min_params=2,
                          split_min_samples=8, split_ratio=8.0)
        # 无偏好证据；p=0 均值 100 vs p=1 均值 1（反差 100 >= 8）
        boundary = seger.suggest_split(
            seg, {0: 100.0, 1: 1.0}, {0: 4, 1: 4}, preferences=None)
        self.assertEqual(boundary, 1)  # (0+1)//2+1

    def test_gates_block_split(self):
        seg = Segment(sid="seg-00", lo=0, hi=15, depth=0)
        seger = Segmenter(adaptive=True, split_min_params=3,
                         split_min_samples=8)
        # 参数数不足
        self.assertIsNone(seger.suggest_split(
            seg, {0: 1200.0, 15: 3.0}, {0: 1, 15: 10},
            preferences={0: PLAN_FULL_SCAN, 15: PLAN_INDEX_SCAN}))
        # 总样本不足
        seger2 = Segmenter(adaptive=True, split_min_params=2,
                           split_min_samples=100)
        self.assertIsNone(seger2.suggest_split(
            seg, {0: 1200.0, 15: 3.0}, {0: 1, 15: 10},
            preferences={0: PLAN_FULL_SCAN, 15: PLAN_INDEX_SCAN}))
        # 非自适应
        fixed = Segmenter(adaptive=False)
        self.assertIsNone(fixed.suggest_split(
            seg, {0: 1200.0, 15: 3.0}, {0: 1, 15: 10},
            preferences={0: PLAN_FULL_SCAN, 15: PLAN_INDEX_SCAN}))
        # 深度/宽度到限
        deep = Segment(sid="x", lo=1, hi=1, depth=5)
        self.assertIsNone(seger.suggest_split(
            deep, {1: 100.0}, {1: 9}, preferences={1: PLAN_FULL_SCAN}))

    def test_recursive_split_lineage_boundaries(self):
        """复刻 full/smoke 主实验 seg-00 的三级分裂边界 1 -> 4 -> 2。"""
        seger = Segmenter(k_min=0, k_max=255, adaptive=True,
                          split_min_params=3)
        # q24: seg-00[0,15] 在 p=0 与 p=1..15 偏好翻转处切 b=1
        b1 = seger.suggest_split(
            seger.segments["seg-00"],
            {0: 9000.0, 1: 800.0, 15: 3.0},
            {0: 20, 1: 20, 15: 20},
            preferences={0: PLAN_FULL_SCAN, 1: PLAN_INDEX_SCAN,
                         15: PLAN_INDEX_SCAN})
        self.assertEqual(b1, 1)
        seger.split("seg-00", b1, step=24)
        # q75: seg-00-R=[1,15] 内偏好翻转发生在 p=2(scan 侧) 与 p=4(index 侧)
        # 之间：(2+4)//2+1 = 4 -> L=[1,3]，R=[4,15]
        r = seger.segments["seg-00-R"]
        b2 = seger.suggest_split(
            r, {1: 4000.0, 2: 3000.0, 4: 100.0},
            {p: 10 for p in (1, 2, 4)},
            preferences={1: PLAN_FULL_SCAN, 2: PLAN_FULL_SCAN,
                         4: PLAN_INDEX_SCAN})
        self.assertEqual(b2, 4)
        seger.split("seg-00-R", b2, step=75)
        # q97: seg-00-R-L=[1,3] 内 p=1 密集 vs p=2,3 稀疏 -> (1,2)//2+1 = 2
        rl = seger.segments["seg-00-R-L"]
        b3 = seger.suggest_split(
            rl, {1: 4000.0, 2: 60.0, 3: 40.0},
            {p: 10 for p in (1, 2, 3)},
            preferences={1: PLAN_FULL_SCAN, 2: PLAN_INDEX_SCAN,
                         3: PLAN_INDEX_SCAN})
        self.assertEqual(b3, 2)
        seger.split("seg-00-R-L", b3, step=97)
        leaves = {s.sid: (s.lo, s.hi) for s in seger.leaf_segments()}
        self.assertEqual(leaves["seg-00-L"], (0, 0))
        self.assertEqual(leaves["seg-00-R-L-L"], (1, 1))
        self.assertEqual(leaves["seg-00-R-L-R"], (2, 3))
        self.assertEqual(leaves["seg-00-R-R"], (4, 15))
        self.assertEqual([(e["step"], e["boundary"])
                          for e in seger.lineage()],
                         [(24, 1), (75, 4), (97, 2)])


if __name__ == "__main__":
    unittest.main()
