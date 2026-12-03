"""用标准库 sqlite3 作为独立语义参照，核对模拟引擎的结果集。

模拟存储引擎的计划是自研页模型；这里把同一份 (id, k) 数据装载进真实
SQLite 内存库，对同一参数执行 SQL，比较结果主键集合与顺序，证明两种
物理计划（以及缓存策略切换）都没有改变查询语义。
"""

from __future__ import annotations

import sqlite3
from typing import Iterable

from .model import Table


def sqlite_reference(rows: list[tuple[int, int]], params: Iterable[int],
                     table_name: str = "events") -> dict[int, list[int]]:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            f"CREATE TABLE {table_name} (id INTEGER PRIMARY KEY, k INTEGER)"
        )
        conn.executemany(
            f"INSERT INTO {table_name} (id, k) VALUES (?, ?)",
            list(rows),
        )
        conn.commit()
        out: dict[int, list[int]] = {}
        for p in params:
            cur = conn.execute(
                f"SELECT id FROM {table_name} WHERE k = ? ORDER BY id", (p,)
            )
            out[p] = [r[0] for r in cur.fetchall()]
        return out
    finally:
        conn.close()


def crosscheck_table(table: Table, params: Iterable[int]) -> dict:
    params = list(params)
    ref = sqlite_reference(table.rows, params)
    mismatches = []
    for p in params:
        got = table.index.lookup_ids(table.rows, p)
        if got != ref[p]:
            mismatches.append({"p": p,
                               "sim_count": len(got),
                               "sqlite_count": len(ref[p])})
    return {
        "checked_params": len(params),
        "rows": len(table.rows),
        "ok": not mismatches,
        "mismatches": mismatches[:10],
        "sqlite_version": sqlite3.sqlite_version,
    }
