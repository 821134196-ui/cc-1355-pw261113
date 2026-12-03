"""计划缓存键粒度、LRU 上限、统计失效与调度预算/优先级测试。"""

import unittest

from plan_cache_lab.cache import PlanCache, Plan, CacheEntry
from plan_cache_lab.model import PLAN_FULL_SCAN, PLAN_INDEX_SCAN


def _plan(kind=PLAN_INDEX_SCAN, reason="test", version=1):
    return Plan(kind=kind, estimated_cost=10.0, estimated_reads=10,
                estimated_rows=10.0, reason=reason,
                stats_version=version, scope_id="s")


class TestCacheKeys(unittest.TestCase):
    def test_key_modes(self):
        stmt_cache = PlanCache(key_mode="statement")
        seg_cache = PlanCache(key_mode="segment")
        self.assertEqual(stmt_cache.make_key("q", None), ("stmt", "q"))
        # statement 模式即使传入 segment_id 也只生成语句键（由 engine 传 None）
        self.assertEqual(stmt_cache.make_key("q", "seg-00"), ("stmt", "q"))
        self.assertEqual(seg_cache.make_key("q", "seg-00"),
                         ("seg", "q", "seg-00"))
        self.assertNotEqual(seg_cache.make_key("q", "seg-00"),
                           seg_cache.make_key("q", "seg-01"))

    def test_lru_cap_evicts_oldest(self):
        cache = PlanCache(key_mode="segment", max_entries=3)
        for i in range(3):
            key = cache.make_key("q", f"seg-{i:02d}")
            cache.put(key, f"seg:seg-{i:02d}", f"seg-{i:02d}",
                      _plan(), step=i)
        self.assertEqual(cache.resident_entries(), 3)
        self.assertEqual(cache.peak_entries, 3)
        # 访问 seg-00 使其成为最近使用；再插入 seg-03 应淘汰 seg-01
        cache.lookup(cache.make_key("q", "seg-00"), step=10)
        k3 = cache.make_key("q", "seg-03")
        cache.put(k3, "seg:seg-03", "seg-03", _plan(), step=11)
        self.assertEqual(cache.resident_entries(), 3)
        self.assertEqual(cache.lru_evictions, 1)
        self.assertNotIn(cache.make_key("q", "seg-01"), cache._entries)
        self.assertIn(cache.make_key("q", "seg-00"), cache._entries)
        self.assertIn(k3, cache._entries)
        self.assertEqual(cache.eviction_reasons[-1], "lru_cap@11")

    def test_discard_counts_split_discard(self):
        cache = PlanCache(key_mode="segment")
        key = cache.make_key("q", "seg-00")
        cache.put(key, "seg:seg-00", "seg-00", _plan(), step=0)
        cache.discard(key, reason="segment_split", step=24)
        self.assertEqual(cache.split_discards, 1)
        self.assertNotIn(key, cache._entries)
        # 再次 discard 不存在的键不报错、不计数
        cache.discard(key)
        self.assertEqual(cache.split_discards, 1)


class TestInvalidationAndScheduler(unittest.TestCase):
    def _two_entries(self, cache):
        k_hi = cache.make_key("q", "seg-hot")
        k_lo = cache.make_key("q", "seg-cold")
        cache.put(k_hi, "seg:seg-hot", "seg-hot", _plan(), step=0)
        cache.put(k_lo, "seg:seg-cold", "seg-cold", _plan(), step=0)
        # hot 条目被命中 9 次，cold 1 次
        for s in range(1, 10):
            cache.lookup(k_hi, step=s)
        cache.lookup(k_lo, step=5)
        return k_hi, k_lo

    def test_mark_stats_stale_and_priority_budget(self):
        cache = PlanCache(key_mode="segment")
        k_hi, k_lo = self._two_entries(cache)
        due = cache.mark_stats_stale(stats_version=2, step=608)
        self.assertEqual(set(due), {k_hi, k_lo})
        for k in (k_hi, k_lo):
            self.assertEqual(cache._entries[k].state, "stale_stats")
            self.assertIn(k, cache._queue)
        # 优先级 = hits + 1000：hot(9+1000) > cold(1+1000)
        self.assertGreater(cache._priority(cache._entries[k_hi]),
                          cache._priority(cache._entries[k_lo]))

        calls = []

        def recompile_fn(key, entry, kind):
            calls.append((key, kind))
            return _plan(kind=PLAN_FULL_SCAN, reason=f"recompiled:{kind}",
                         version=2)

        # 预算 1：每个 tick 只重编译优先级最高的 hot 条目
        done1 = cache.scheduler_tick(budget=1, step=608,
                                     recompile_fn=recompile_fn)
        self.assertEqual(len(done1), 1)
        self.assertEqual(calls[0][0], k_hi)
        self.assertEqual(done1[0]["reason"], "stats")
        self.assertEqual(cache._entries[k_hi].state, "fresh")
        self.assertEqual(cache._entries[k_hi].plan.kind, PLAN_FULL_SCAN)
        self.assertEqual(cache._entries[k_hi].compile_count, 2)
        self.assertEqual(cache._entries[k_hi].stats_recompiles, 1)
        # cold 仍是 stale，且 lookup 会计入 stale_served
        entry = cache.lookup(k_lo, step=609)
        self.assertEqual(entry.state, "stale_stats")
        self.assertEqual(cache.total_stale_served, 1)

        # 下一 tick 预算 1 重编译 cold
        done2 = cache.scheduler_tick(budget=1, step=609,
                                     recompile_fn=recompile_fn)
        self.assertEqual([d["key"] for d in done2], [list(k_lo)])
        self.assertEqual(len(cache.recompile_log), 2)

    def test_budget_infinity_recompiles_all_in_one_tick(self):
        cache = PlanCache(key_mode="segment")
        k1, k2 = self._two_entries(cache)
        cache.mark_stats_stale(2, step=100)
        cache.scheduler_tick(budget=10**9, step=100,
                             recompile_fn=lambda k, e, kind: _plan(
                                 version=2))
        self.assertEqual(len(cache.recompile_log), 2)
        self.assertTrue(all(e.state == "fresh"
                            for e in cache._entries.values()))
        self.assertEqual(cache._queue, {})

    def test_feedback_dirty_blocked_while_stats_stale(self):
        cache = PlanCache(key_mode="segment")
        k = cache.make_key("q", "seg-00")
        cache.put(k, "seg:seg-00", "seg-00", _plan(), step=0)
        # fresh 时可以置 dirty
        self.assertTrue(cache.mark_feedback_dirty(k, "prefers scan", step=10))
        self.assertEqual(cache._entries[k].state, "dirty_feedback")
        # ANALYZE 后统一切到 stale_stats
        cache.mark_stats_stale(2, step=144)
        self.assertEqual(cache._entries[k].state, "stale_stats")
        # 反馈顾问不能把 stale 条目抢回 dirty 队列
        self.assertFalse(cache.mark_feedback_dirty(k, "x", step=145))
        self.assertEqual(cache._entries[k].state, "stale_stats")
        # 调度器按 stats 原因重编译
        done = cache.scheduler_tick(
            budget=1, step=144,
            recompile_fn=lambda key, e, kind: _plan(
                PLAN_FULL_SCAN, version=2))
        self.assertEqual(done[0]["reason"], "stats")

    def test_replace_plan_logs_transition(self):
        cache = PlanCache(key_mode="statement")
        k = cache.make_key("q", None)
        cache.put(k, "stmt:q", None,
                  _plan(PLAN_INDEX_SCAN, reason="cold"), step=0)
        cache.replace_plan(k, _plan(PLAN_FULL_SCAN, reason="fb"),
                           step=702, kind="feedback")
        log = cache.recompile_log
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["step"], 702)
        self.assertEqual(log[0]["old_plan"], PLAN_INDEX_SCAN)
        self.assertEqual(log[0]["new_plan"], PLAN_FULL_SCAN)
        self.assertEqual(log[0]["reason"], "feedback")
        self.assertEqual(cache._entries[k].feedback_recompiles, 1)
        self.assertEqual(cache._entries[k].compile_count, 2)
        snap = cache.occupancy_snapshot()
        self.assertEqual(snap["entries"], 1)
        self.assertGreater(snap["bytes"], 0)


if __name__ == "__main__":
    unittest.main()
