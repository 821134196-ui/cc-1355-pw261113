"""报告/图表产物与命令行入口测试。

- generate_report 在临时目录产出 report.md / CSV / summary.json /
  contamination.json / 5 个 SVG + index.html；
- CSV 列与 RECORD_FIELDS 一致、行数 = 4 策略 × 248 查询；
- 所有 SVG 是合法 XML，重编译图的三个末端标签互不相同（回归
  “自适应渐进/全量标签撞车”缺陷）；
- CLI `contam` 子命令与 run_benchmark.py 入口均可运行并输出合法 JSON。
"""

import csv
import io
import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from pathlib import Path

from plan_cache_lab.report import generate_report
from plan_cache_lab.experiment import RECORD_FIELDS
from plan_cache_lab import cli

ROOT = Path(__file__).resolve().parent.parent


class TestReportGenerationSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name) / "report-smoke"
        cls.result, cls.demo, cls.md_path = generate_report(
            out_dir=cls.out, scale="smoke", seed=26111355,
            do_sqlite=False)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_manifest_files_exist(self):
        for name in ("report.md", "summary.json", "metrics_per_query.csv",
                     "contamination.json"):
            self.assertTrue((self.out / name).is_file(), msg=name)
        charts = self.out / "charts"
        for name in ("cumulative_reads.svg", "cache_occupancy.svg",
                     "param_reads_bars.svg", "recompile_progress.svg",
                     "contamination.svg", "index.html"):
            self.assertTrue((charts / name).is_file(), msg=name)

    def test_markdown_contains_corrected_trajectory_and_numbers(self):
        md = self.md_path.read_text(encoding="utf-8")
        self.assertIn("## 6. 偏斜注入与统计未更新：反馈通道的纠错轨迹", md)
        # smoke 专属的 phase 准确叙事
        self.assertIn("直到 qidx=199", md)
        self.assertIn("qidx=144", md)
        self.assertIn("超额合计仅 **11 页**", md)
        self.assertIn("qidx=179", md)  # range-fixed 首次 scan
        # 头条总量（千分位）
        self.assertIn("17,144", md)
        self.assertIn("10,702", md)
        self.assertIn("12,591", md)
        # 不应出现模板泄漏 / 异常占位
        self.assertNotIn("Traceback", md)
        self.assertNotIn("None}", md)
        self.assertNotIn("{'", md)
        # 报告中的反馈重编译审计元组包含已审计的关键步骤
        self.assertIn("(121, 'seg-00-L', 'index_scan', 'full_scan')", md)

    def test_csv_schema_and_row_count(self):
        with (self.out / "metrics_per_query.csv").open(
                encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            self.assertEqual(reader.fieldnames, RECORD_FIELDS)
            rows = list(reader)
        self.assertEqual(len(rows), 248 * 4)
        self.assertEqual({r["policy"] for r in rows},
                         {"statement", "range-fixed", "range-adaptive",
                          "range-adaptive-full"})
        self.assertTrue(all(r["correct"] == "True" for r in rows))

    def test_summary_and_contamination_json(self):
        summary = json.loads((self.out / "summary.json").read_text("utf-8"))
        self.assertNotIn("records", summary)  # 摘要剔除大记录
        self.assertEqual(summary["assertions"]["read_totals"]
                         ["range-adaptive"], 10702)
        contam = json.loads((self.out / "contamination.json").read_text("utf-8"))
        self.assertIn("facts", contam)
        self.assertIn("results", contam)
        # 报告 JSON 必须剥离不可序列化的 engine/traces 句柄
        for name, payload in contam["results"].items():
            self.assertNotIn("engine", payload, msg=name)
            self.assertNotIn("traces", payload, msg=name)
            self.assertEqual(payload["total_reads"],
                             {"statement": 864, "range-fixed": 864,
                              "range-adaptive": 666}[name])

    def test_all_svgs_well_formed_and_labels_distinct(self):
        charts = self.out / "charts"
        svgs = sorted(charts.glob("*.svg"))
        self.assertEqual(len(svgs), 5)
        texts = {}
        for svg in svgs:
            tree = ET.parse(svg)  # 抛出即失败
            root = tree.getroot()
            self.assertEqual(root.tag.split("}")[-1], "svg")
            texts[svg.name] = "".join(
                t.text or "" for t in root.iter()
                if t.tag.split("}")[-1] == "text")
        prog = texts["recompile_progress.svg"]
        self.assertIn("自适应·渐进 10 条", prog)
        self.assertIn("自适应·全量 10 条", prog)
        self.assertIn("固定区间 7 条", prog)
        cum = texts["cumulative_reads.svg"]
        self.assertIn("语句复用", cum)
        self.assertIn("自适应·渐进", cum)
        self.assertIn("自适应·全量", cum)


class TestCliContam(unittest.TestCase):
    def test_cli_main_contam_prints_json(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["contam"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["facts"]["dense_oracle_plan"], "full_scan")
        self.assertEqual(payload["results"]["range-adaptive"]
                         ["total_reads"], 666)

    def test_run_benchmark_entry_script_contam(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "run_benchmark.py"), "contam"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertIn("facts", payload)
        self.assertEqual(payload["facts"]["sparse_oracle_plan"], "index_scan")


if __name__ == "__main__":
    unittest.main()
