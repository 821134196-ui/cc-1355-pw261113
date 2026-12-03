#!/usr/bin/env bash
# 一键验证：单元/端到端测试 -> 污染复现 -> smoke/full 报告再生 -> SVG 合法性。
# 用法：bash scripts/verify.sh
# 仅依赖 Python 3.11+ 标准库与（可选）系统 sqlite3 模块。
set -euo pipefail

# 定位仓库根目录（scripts/ 的上一级），无论从哪里调用
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${ROOT}"

PY="${PYTHON:-python3}"

echo "== [1/5] 语法编译检查 =="
${PY} -m py_compile run_benchmark.py plan_cache_lab/*.py tests/*.py

echo "== [2/5] unittest 测试套件（含 smoke 端到端 + SQLite 交叉核对） =="
${PY} -m unittest discover -s tests -v

echo "== [3/5] 污染最小复现（段反馈串用证据） =="
${PY} run_benchmark.py contam > /tmp/plan_cache_contam_verify.json
${PY} - <<'PYCHECK'
import json
with open("/tmp/plan_cache_contam_verify.json", encoding="utf-8") as f:
    d = json.load(f)
assert d["facts"]["dense_oracle_plan"] == "full_scan"
assert d["facts"]["sparse_oracle_plan"] == "index_scan"
assert d["results"]["statement"]["phases"]["sparse-revisit"]["excess"] == 250
assert d["results"]["range-adaptive"]["total_reads"] == 666
print("contamination assertions OK")
PYCHECK

echo "== [4/5] 再生 smoke 与 full 报告（含 SQLite 核对与五张 SVG） =="
${PY} run_benchmark.py run --scale smoke --out reports-smoke
${PY} run_benchmark.py run --scale full  --out reports

echo "== [5/5] 全部 SVG XML 合法性 + 关键产物存在性 =="
${PY} - <<'PYCHECK'
import xml.etree.ElementTree as ET
from pathlib import Path

root = Path(".")
svg_dirs = [root / "reports" / "charts", root / "reports-smoke" / "charts"]
n = 0
for d in svg_dirs:
    for svg in sorted(d.glob("*.svg")):
        ET.parse(svg)  # 非法 XML 会抛异常
        n += 1
    for name in ("report.md", "summary.json", "metrics_per_query.csv",
                 "contamination.json"):
        assert (d.parent / name).is_file(), d.parent / name
print(f"SVG XML OK: {n} 个文件；两套报告产物齐全")
PYCHECK

echo
echo "✅ verify.sh 全部通过：测试、污染复现、两套报告、SVG 校验均成功。"
