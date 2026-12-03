"""页式存储与精确读量模型测试。

核对：
- 堆扫描页数 = ceil(行数 / 64)；
- 二级索引结果与暴力扫描一致（且按主键/插入顺序返回）；
- ReadMeter 对同一次查询内重复回表的堆页去重；
- exact_reading 与真实执行的计量一致；
- 污染夹具的 crossover 事实（稠密 p=0 走 scan、稀疏 p=15 走 index）。
"""

import unittest

from plan_cache_lab.model import (
    ROWS_PER_PAGE, INDEX_SEEK_READS, ReadMeter, Table, Index,
    PLAN_FULL_SCAN, PLAN_INDEX_SCAN, exact_reading, oracle_choice,
    estimate_reading,
)
from plan_cache_lab.contamination import (
    build_contamination_world, DENSE_P, SPARSE_P, DENSE_COUNT, SPARSE_COUNT,
    N_ROWS,
)


class TestHeapAndIndex(unittest.TestCase):
    def test_full_scan_pages_and_brute_force_ids(self):
        rows = [(i + 1, (i * 7) % 256) for i in range(130)]  # 130 行 -> 3 页
        table = Table(rows)
        self.assertEqual(table.heap_page_count, 3)
        out = table.execute_full_scan(5)
        self.assertEqual(out.meter.seq_heap_pages, 3)
        self.assertEqual(out.raw_reads, 3)
        # 与暴力 ground truth 完全一致
        self.assertEqual(out.ids, table.reference_select(5))
        self.assertEqual(out.ids, [rid for rid, k in rows if k == 5])

    def test_index_lookup_matches_reference_and_order(self):
        rows = [(i + 1, (i * 13) % 256) for i in range(500)]
        table = Table(rows)
        for p in (0, 1, 13, 255, 7):
            got = table.execute_index_scan(p).ids
            self.assertEqual(got, table.reference_select(p), msg=f"p={p}")
            # lookup_ids 返回按 row_position（主键=插入序）排列
            self.assertEqual(got, table.index.lookup_ids(table.rows, p))
            self.assertEqual(got, sorted(got))  # id 即物理位置，天然递增

    def test_read_meter_dedupes_heap_pages_within_query(self):
        meter = ReadMeter()
        self.assertTrue(meter.read_index_heap_page(3))
        self.assertFalse(meter.read_index_heap_page(3))  # 同页去重
        self.assertTrue(meter.read_index_heap_page(4))
        meter.read_index_page(INDEX_SEEK_READS)
        meter.read_index_page(2)
        self.assertEqual(meter.random_heap_pages, 2)
        self.assertEqual(meter.index_pages, 5)
        self.assertEqual(meter.raw_reads, 7)

    def test_exact_reading_matches_execution(self):
        world = build_contamination_world()
        table = world.table
        for plan in (PLAN_FULL_SCAN, PLAN_INDEX_SCAN):
            for p in (DENSE_P, SPARSE_P):
                exact = exact_reading(table, plan, p)
                executed = table.execute(plan, p)
                self.assertEqual(exact.raw_reads, executed.raw_reads,
                                 msg=f"{plan} p={p}")
                self.assertEqual(exact.io_cost, executed.io_cost)

    def test_contamination_crossover_facts(self):
        world = build_contamination_world(seed=42)
        table = world.table
        self.assertEqual(N_ROWS, 2000)
        self.assertEqual(table.heap_page_count, 32)  # ceil(2000/64)
        counts = {p: 0 for p in range(100)}
        for _rid, k in table.rows:
            counts[k] += 1
        self.assertEqual(counts[DENSE_P], DENSE_COUNT)
        self.assertEqual(counts[SPARSE_P], SPARSE_COUNT)

        dense_scan = exact_reading(table, PLAN_FULL_SCAN, DENSE_P)
        dense_idx = exact_reading(table, PLAN_INDEX_SCAN, DENSE_P)
        sparse_scan = exact_reading(table, PLAN_FULL_SCAN, SPARSE_P)
        sparse_idx = exact_reading(table, PLAN_INDEX_SCAN, SPARSE_P)

        # 稠密键：顺序扫 32 页；索引 = 3 seek + 10 叶页 + 32 个散布回表页 = 45
        self.assertEqual(dense_scan.raw_reads, 32)
        self.assertEqual(dense_idx.raw_reads, 45)
        self.assertLess(dense_scan.raw_reads, dense_idx.raw_reads)
        # 稀疏键：全扫 32；索引 = 3 seek + 1 叶页 + 3 回表页 = 7
        self.assertEqual(sparse_scan.raw_reads, 32)
        self.assertEqual(sparse_idx.raw_reads, 7)
        self.assertLess(sparse_idx.raw_reads, sparse_scan.raw_reads)

        best_d, ms, mi = oracle_choice(table, DENSE_P)
        best_s, _, _ = oracle_choice(table, SPARSE_P)
        self.assertEqual(best_d, PLAN_FULL_SCAN)
        self.assertEqual(best_s, PLAN_INDEX_SCAN)
        self.assertEqual(ms.raw_reads, 32)
        self.assertEqual(mi.raw_reads, 45)

    def test_ball_in_box_estimator_saturates_and_matches_sparse(self):
        # 污染表 H=32：c=3 时球盒期望约 2.9 -> 四舍五入 3 个回表页，
        # 加 3 seek + 1 叶页 => 估计索引读量 7，与精确值一致。
        m = estimate_reading(PLAN_INDEX_SCAN, 3.0, n_rows=2000, heap_pages=32)
        self.assertEqual(m.index_pages, INDEX_SEEK_READS + 1)
        self.assertEqual(m.random_heap_pages, 3)
        self.assertEqual(m.raw_reads, 7)
        # c 很大时回表页饱和到 H
        m_big = estimate_reading(PLAN_INDEX_SCAN, 1200.0, 2000, 32)
        self.assertEqual(m_big.random_heap_pages, 32)
        self.assertGreaterEqual(m_big.index_pages, 3 + 10)
        # 全扫估计恒为堆页数
        ms = estimate_reading(PLAN_FULL_SCAN, 0.0, 2000, 32)
        self.assertEqual(ms.raw_reads, 32)


if __name__ == "__main__":
    unittest.main()
