"""命令行入口：

    python -m plan_cache_lab run [--scale full|smoke] [--out reports]
                                 [--seed N] [--no-sqlite]
    python -m plan_cache_lab contam
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

from .contamination import run_contamination_demo
from .report import assertions_ok, generate_report


def _cmd_run(args: argparse.Namespace) -> int:
    result, _demo, report_path = generate_report(
        out_dir=args.out, scale=args.scale, seed=args.seed,
        do_sqlite=not args.no_sqlite)
    a = result["assertions"]
    print(f"[plan_cache_lab] scale={args.scale} seed={result['seed']} "
          f"queries={result['total_query_events']} records={len(result['records'])}")
    print(f"[plan_cache_lab] report -> {report_path}")
    print(f"[plan_cache_lab] outputs -> {args.out}/"
          f"(report.md, summary.json, metrics_per_query.csv, "
          f"contamination.json, charts/)")
    rt = a["read_totals"]
    print("[plan_cache_lab] read totals: "
          f"statement={rt['statement']:,} range-fixed={rt['range-fixed']:,} "
          f"range-adaptive={rt['range-adaptive']:,} "
          f"range-adaptive-full={rt['range-adaptive-full']:,} "
          f"oracle={rt['oracle']:,}")
    failed = [k for k, v in a.items()
              if isinstance(v, bool) and not v
              and not (k == "sqlite_crosscheck_ok" and args.no_sqlite)]
    if failed:
        print(f"[plan_cache_lab] ASSERTIONS FAILED: {failed}", file=sys.stderr)
        return 1
    if not assertions_ok(result, do_sqlite=not args.no_sqlite):
        print("[plan_cache_lab] correctness assertion failed", file=sys.stderr)
        return 1
    print("[plan_cache_lab] all assertions passed ✔")
    return 0


def _cmd_contam(_args: argparse.Namespace) -> int:
    demo = run_contamination_demo()
    payload = {
        "facts": demo["facts"],
        "results": {
            k: {kk: vv for kk, vv in v.items()
                if kk not in ("traces", "engine")}
            for k, v in demo["results"].items()
        },
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="plan_cache_lab",
        description="本地计划缓存 + 执行反馈通道：参数区间隔离对照实验")
    sub = p.add_subparsers(dest="cmd")

    pr = sub.add_parser("run", help="运行对照实验并生成报告与图表")
    pr.add_argument("--scale", choices=["full", "smoke"], default="full",
                    help="full=140k 行/892 查询（约 10s）；smoke=10.5k 行/248 查询")
    pr.add_argument("--out", default="reports", help="产物输出目录（默认 reports）")
    pr.add_argument("--seed", type=int, default=None, help="覆盖场景随机种子")
    pr.add_argument("--no-sqlite", action="store_true",
                    help="跳过 SQLite 交叉核对（默认执行）")
    pr.set_defaults(func=_cmd_run)

    pc = sub.add_parser("contam", help="运行段反馈串用最小复现并打印 JSON")
    pc.set_defaults(func=_cmd_contam)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    # 便捷形式：`python run_benchmark.py --scale full` 等价于 `... run --scale full`
    if argv and argv[0] not in ("run", "contam", "-h", "--help"):
        argv = ["run", *argv]
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
