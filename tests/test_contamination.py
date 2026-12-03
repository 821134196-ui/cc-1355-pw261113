"""污染最小复现的可执行证据测试。

这是题目核心诉求的最小化证明：同一查询在 p=0（密集，scan 优）与
p=15（稀疏，index 优）之间切换时：
- statement / range-fixed 把段内混合反馈聚合成一个计划，稀疏回访被
  已经翻成 scan 的计划拖累（各 320 页 vs Oracle 70 页，超额 250）；
- range-adaptive 在 step 10 按偏好翻转把 seg-00 拆成 [0,7]/[8,15]，
  分裂后 step 16  dense 子段翻 scan，稀疏子段始终 index，回访 70=Oracle。
"""

import unittest

from plan_cache_lab.contamination import run_contamination_demo
from plan_cache_lab.experiment import _check_scope_isolation
from plan_cache_lab.model import PLAN_FULL_SCAN, PLAN_INDEX_SCAN


class TestContaminationDemo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.demo = run_contamination_demo()
        cls.facts = cls.demo["facts"]
        cls.res = cls.demo["results"]

    def test_oracle_facts(self):
        f = self.facts
        self.assertEqual(f["heap_pages"], 32)
        self.assertEqual(f["dense_count"], 1200)
        self.assertEqual(f["sparse_count"], 3)
        self.assertEqual((f["dense_scan_reads"], f["dense_index_reads"]),
                         (32, 45))
        self.assertEqual(f["dense_oracle_plan"], PLAN_FULL_SCAN)
        self.assertEqual((f["sparse_scan_reads"], f["sparse_index_reads"]),
                         (32, 7))
        self.assertEqual(f["sparse_oracle_plan"], PLAN_INDEX_SCAN)

    def test_all_traces_correct_and_scope_clean(self):
        for name, r in self.res.items():
            for t in r["traces"]:
                self.assertTrue(t.correct, msg=f"{name} step {t.step}")
            self.assertEqual(_check_scope_isolation(r["engine"]), 0)

    def test_statement_contamination(self):
        st = self.res["statement"]
        self.assertEqual(st["key_mode"], "statement")
        # 稀疏优先：冷编译按陈旧均匀统计选 index，10 次 × 7 页 = 70
        sf = st["phases"]["sparse-first"]
        self.assertEqual(sf["reads"], 70)
        self.assertEqual(sf["oracle_reads"], 70)
        self.assertEqual(sf["excess"], 0)
        self.assertEqual(sf["plans"][PLAN_INDEX_SCAN], 10)
        # 密集进入：前 2 次仍 index，step-12 反馈重编译翻 scan
        de = st["phases"]["dense-entry"]
        self.assertEqual(de["reads"], 474)       # 6×45 + 8×32
        self.assertEqual(de["oracle_reads"], 448)  # 14×32
        self.assertEqual(de["excess"], 26)
        flip = [e for e in st["recompile_log"]
                if e["new_plan"] == PLAN_FULL_SCAN]
        self.assertEqual(len(flip), 1)
        self.assertEqual(flip[0]["step"], 12)
        self.assertEqual(flip[0]["old_plan"], PLAN_INDEX_SCAN)
        # 稀疏回访：唯一计划已是 scan -> 10×32=320，Oracle 70，超额 250
        rv = st["phases"]["sparse-revisit"]
        self.assertEqual(rv["reads"], 320)
        self.assertEqual(rv["oracle_reads"], 70)
        self.assertEqual(rv["excess"], 250)
        self.assertEqual(st["revisit_plans"], [PLAN_FULL_SCAN] * 10)
        self.assertEqual(st["revisit_reads"], 320)
        # 全程 864 vs Oracle 588
        self.assertEqual(st["total_reads"], 864)
        self.assertEqual(st["total_oracle"], 588)

    def test_range_fixed_same_contamination_as_statement(self):
        rf = self.res["range-fixed"]
        self.assertEqual(rf["key_mode"], "segment")
        self.assertFalse(rf["adaptive"])
        self.assertEqual(rf["phases"]["sparse-first"]["reads"], 70)
        self.assertEqual(rf["phases"]["dense-entry"]["reads"], 474)
        self.assertEqual(rf["phases"]["dense-entry"]["excess"], 26)
        self.assertEqual(rf["phases"]["sparse-revisit"]["reads"], 320)
        self.assertEqual(rf["phases"]["sparse-revisit"]["excess"], 250)
        self.assertEqual(rf["revisit_plans"], [PLAN_FULL_SCAN] * 10)
        self.assertEqual(rf["total_reads"], 864)
        # p=0 与 p=15 同属初始 seg-00=[0,15]，段级混合无法隔离
        self.assertEqual(rf["revisit_segment_ids"], ["seg-00"] * 10)

    def test_range_adaptive_splits_and_isolates(self):
        ra = self.res["range-adaptive"]
        self.assertTrue(ra["adaptive"])
        # step 10 第一次密集查询后按偏好翻转分裂，边界 8
        self.assertEqual(len(ra["splits"]), 1)
        ev = ra["splits"][0]
        self.assertEqual((ev["step"], ev["parent"], ev["boundary"]),
                         (10, "seg-00", 8))
        self.assertEqual((ev["left"], ev["right"]), ("0-7", "8-15"))
        # 稀疏优先阶段在分裂前，全部 index = 70
        self.assertEqual(ra["phases"]["sparse-first"]["reads"], 70)
        # 密集进入：q10 旧 seg-00 index(45) + q11..15 子段冷编译 index(5×45)
        # + step16 翻 scan 后 q16..23 共 8 次 scan(8×32) = 526
        de = ra["phases"]["dense-entry"]
        self.assertEqual(de["reads"], 526)
        self.assertEqual(de["oracle_reads"], 448)
        self.assertEqual(de["excess"], 78)  # 6 次 index 各多 13 页
        # step 16 seg-00-L index -> scan
        fb_flips = [e for e in ra["recompile_log"]
                    if e["segment"] == "seg-00-L"
                    and e["old_plan"] == PLAN_INDEX_SCAN
                    and e["new_plan"] == PLAN_FULL_SCAN]
        self.assertEqual(len(fb_flips), 1)
        self.assertEqual(fb_flips[0]["step"], 16)
        self.assertEqual(fb_flips[0]["compile_count"], 2)
        # 稀疏回访全部落在 seg-00-R=[8,15]，走 index，70 == Oracle
        rv = ra["phases"]["sparse-revisit"]
        self.assertEqual(rv["reads"], 70)
        self.assertEqual(rv["oracle_reads"], 70)
        self.assertEqual(rv["excess"], 0)
        self.assertEqual(ra["revisit_plans"], [PLAN_INDEX_SCAN] * 10)
        self.assertEqual(ra["revisit_segment_ids"], ["seg-00-R"] * 10)
        # 全程 666 vs Oracle 588（仅密集进入的 78 页过渡超额）
        self.assertEqual(ra["total_reads"], 666)
        self.assertEqual(ra["total_oracle"], 588)
        self.assertLess(ra["total_reads"],
                        self.res["statement"]["total_reads"])

    def test_adaptive_final_cache_has_two_homogeneous_leaves(self):
        ra = self.res["range-adaptive"]
        cache = {e["segment"]: e for e in ra["final_cache"]}
        self.assertEqual(set(cache), {"seg-00-L", "seg-00-R"})
        self.assertEqual(cache["seg-00-L"]["plan"], PLAN_FULL_SCAN)
        self.assertEqual(cache["seg-00-R"]["plan"], PLAN_INDEX_SCAN)
        self.assertEqual(cache["seg-00-L"]["stats_version"], 1)


if __name__ == "__main__":
    unittest.main()
