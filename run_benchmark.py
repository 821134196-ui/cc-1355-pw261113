#!/usr/bin/env python3
"""便捷入口：等价于 ``python -m plan_cache_lab run``。

示例：
    python3 run_benchmark.py --scale full --out reports
    python3 run_benchmark.py --scale smoke --out reports-smoke
"""

from plan_cache_lab.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
