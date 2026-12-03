"""零依赖 SVG 图表生成（仅 stdlib）。

五张图对应报告的五个论点：
1. cumulative_reads.svg   累计页读量时间线（4 策略 + Oracle 下界，含阶段带）；
2. cache_occupancy.svg     缓存条目数 / 缓存字节两个面板（同一 qidx 时间轴）；
3. param_reads_bars.svg    收敛扫描 22 个参数的逐参数平均读量分组柱；
4. recompile_progress.svg  refresh 窗口累计统计重编译（渐进预算=1 vs 全量）；
5. contamination.svg      最小污染复现三阶段分组柱（串用 vs 隔离）。

颜色与线型取自 dataviz 校验过的分类色板（相邻序列通过 CVD 分离闸门），
Oracle 用中性灰虚线作参照，adaptive-full 用紫色 + 虚线做 secondary encoding。
所有柱/线均带原生 <title> 悬停提示；图内文字使用墨色而非系列色。
"""

from __future__ import annotations

import html
import math
from pathlib import Path
from typing import Any, Optional

from .experiment import POLICY_STYLE
from .scenario import SWEEP_PARAMS

SURFACE = "#fcfcfb"
INK = "#0b0b0b"
MUTED = "#52514e"
FAINT = "#8a887f"
GRID = "#e4e2da"
BAND = "#f1efe8"
CROSS = "#0b0b0b"

FONT = ("-apple-system, BlinkMacSystemFont, 'Segoe UI', 'Noto Sans CJK SC', "
        "'Source Han Sans SC', 'Microsoft YaHei', sans-serif")

POLICY_ORDER = ["statement", "range-fixed", "range-adaptive",
                "range-adaptive-full"]

SHORT_LABEL = {
    "oracle": "Oracle 精确最优",
    "statement": "按语句复用·1 条计划",
    "range-fixed": "固定 16 区间",
    "range-adaptive": "自适应区间·渐进重编译",
    "range-adaptive-full": "自适应区间·全量重编译",
}

# 右端直接标注用的短名：两个 adaptive 变体必须可区分（不能都截成“自适应区间”）
END_LABEL = {
    "oracle": "Oracle",
    "statement": "语句复用",
    "range-fixed": "固定区间",
    "range-adaptive": "自适应·渐进",
    "range-adaptive-full": "自适应·全量",
}

PHASE_CN = {
    "baseline": "基线·均匀统计",
    "skew-l1": "偏斜 L1",
    "skew-l2": "偏斜 L2",
    "skew-l3": "偏斜 L3",
    "skew-l4": "偏斜 L4",
    "skew-l5": "偏斜 L5",
    "refresh": "ANALYZE 后渐进窗口",
    "sweep": "收敛参数扫描",
}


def esc(s: Any) -> str:
    return html.escape(str(s), quote=True)


def text_width(s: str, size: float) -> float:
    w = 0.0
    for ch in s:
        if ord(ch) > 0x2E7F:
            w += size * 1.02
        elif ch == " ":
            w += size * 0.32
        else:
            w += size * 0.58
    return w


def compact(n: float) -> str:
    n = float(n)
    if abs(n) >= 1000:
        v = n / 1000.0
        if abs(v - round(v)) < 0.05:
            return f"{round(v):.0f}k"
        return f"{v:.1f}k"
    return f"{round(n):.0f}"


def nice_scale(vmax: float, target_ticks: int = 6) -> tuple[float, list[float]]:
    """1/2/2.5/5 × 10^k 友好刻度，返回 (ymax, ticks)。"""
    if vmax <= 0:
        return 1.0, [0.0, 1.0]
    raw = vmax / max(1, target_ticks)
    mag = 10 ** math.floor(math.log10(raw))
    step = mag
    for m in (1.0, 2.0, 2.5, 5.0, 10.0):
        if m * mag >= raw:
            step = m * mag
            break
    ymax = math.ceil(vmax / step - 1e-9) * step
    n = int(round(ymax / step))
    return ymax, [i * step for i in range(n + 1)]


def stagger(sorted_ys: list[float], gap: float, lo: float,
           hi: float) -> list[float]:
    """把按端点 y（从小到大=从上到下）排序的标签基线做最小间距错层。"""
    out: list[float] = []
    for y in sorted_ys:
        y = max(y, lo)
        if out and y < out[-1] + gap:
            y = out[-1] + gap
        out.append(y)
    if out and out[-1] > hi:
        shift = out[-1] - hi
        out = [y - shift for y in out]
    return out


class Canvas:
    """极简 SVG 画布：所有图元手写，坐标由各图布局函数计算。"""

    def __init__(self, w: int, h: int, title: str, desc: str = ""):
        self.w = w
        self.h = h
        self.title = title
        self.desc = desc
        self.items: list[str] = []
        self.add(f'<rect x="0" y="0" width="{w}" height="{h}" fill="{SURFACE}"/>')

    def add(self, s: str) -> None:
        self.items.append(s)

    def text(self, x: float, y: float, s: str, size: float = 12,
             fill: str = INK, anchor: str = "start", weight: str = "400") -> None:
        self.add(
            f'<text x="{x:g}" y="{y:g}" font-size="{size}" fill="{fill}" '
            f'text-anchor="{anchor}" font-weight="{weight}" '
            f'font-family="{FONT}">{esc(s)}</text>')

    def line(self, x1: float, y1: float, x2: float, y2: float,
             stroke: str = GRID, sw: float = 1.0, dash: str = "",
             opacity: float = 1.0, tip: Optional[str] = None) -> None:
        da = f' stroke-dasharray="{dash}"' if dash else ""
        t = f"<title>{esc(tip)}</title>" if tip else ""
        self.add(
            f'<line x1="{x1:g}" y1="{y1:g}" x2="{x2:g}" y2="{y2:g}" '
            f'stroke="{stroke}" stroke-width="{sw}"{da} '
            f'stroke-opacity="{opacity}" stroke-linecap="round">{t}</line>')

    def rect(self, x: float, y: float, w: float, h: float, fill: str,
             stroke: str = "none", sw: float = 1.0, rx: float = 0.0,
             opacity: float = 1.0, tip: Optional[str] = None,
             dash: str = "") -> None:
        da = f' stroke-dasharray="{dash}"' if dash else ""
        t = f"<title>{esc(tip)}</title>" if tip else ""
        self.add(
            f'<rect x="{x:g}" y="{y:g}" width="{max(w, 0):g}" '
            f'height="{max(h, 0):g}" rx="{rx:g}" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="{sw}"{da} '
            f'stroke-opacity="{opacity}">{t}</rect>')

    def polyline(self, pts: list[tuple[float, float]], stroke: str,
                 sw: float = 2.0, dash: str = "", opacity: float = 1.0,
                 tip: Optional[str] = None) -> None:
        p = " ".join(f"{x:g},{y:g}" for x, y in pts)
        da = f' stroke-dasharray="{dash}"' if dash else ""
        t = f"<title>{esc(tip)}</title>" if tip else ""
        self.add(
            f'<polyline points="{p}" fill="none" stroke="{stroke}" '
            f'stroke-width="{sw}"{da} stroke-linejoin="round" '
            f'stroke-linecap="round" stroke-opacity="{opacity}">{t}</polyline>')

    def circle(self, x: float, y: float, r: float, fill: str,
               stroke: str = "none", sw: float = 1.0, tip: Optional[str] = None) -> None:
        t = f"<title>{esc(tip)}</title>" if tip else ""
        self.add(
            f'<circle cx="{x:g}" cy="{y:g}" r="{r:g}" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="{sw}">{t}</circle>')

    def render(self) -> str:
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w}" '
            f'height="{self.h}" viewBox="0 0 {self.w} {self.h}" '
            f'font-family="{FONT}" role="img" aria-label="{esc(self.title)}">\n'
            f"<title>{esc(self.title)}</title>\n"
            f"<desc>{esc(self.desc)}</desc>\n"
            + "\n".join(self.items) + "\n</svg>\n")


def draw_legend(c: Canvas, x: float, y: float,
                entries: list[tuple[str, str, str]],
                swatch: str = "line", size: float = 12.0,
                gap: float = 26.0) -> float:
    """entries: (style_key, color, dash) 或 (label, color, dash)；返回结束 x。"""
    cx = x
    for label, color, dash in entries:
        if swatch == "line":
            c.line(cx, y - 4, cx + 26, y - 4, stroke=color, sw=2.8, dash=dash)
        else:
            c.rect(cx, y - 12, 13, 13, fill=color, rx=2)
        c.text(cx + 34, y, label, size=size, fill=INK)
        cx += 34 + text_width(label, size) + gap
    return cx


AXIS_COLOR = "#b9b6ab"


def grid_and_axes(c: Canvas, ML: float, MT: float, PW: float, PH: float,
                  ymax: float, ticks: list[float], fmt=compact,
                  y_label: str = "", x_label: str = "",
                  x_label_y: Optional[float] = None) -> tuple[float, float]:
    """画横向网格 + 纵轴刻度文字 + 坐标轴线；返回 (bottom, x_axis_y)。"""
    bottom = MT + PH
    for t in ticks:
        y = bottom - t / ymax * PH
        c.line(ML, y, ML + PW, y, stroke=GRID, sw=1)
        c.text(ML - 10, y + 4, fmt(t), size=11, fill=MUTED, anchor="end")
    c.line(ML, MT, ML, bottom, stroke=AXIS_COLOR, sw=1.2)
    c.line(ML, bottom, ML + PW, bottom, stroke=AXIS_COLOR, sw=1.2)
    if y_label:
        mid = MT + PH / 2
        c.add(
            f'<text x="26" y="{mid:g}" font-size="12" fill="{MUTED}" '
            f'text-anchor="middle" font-weight="500" font-family="{FONT}" '
            f'transform="rotate(-90 26 {mid:g})">{esc(y_label)}</text>')
    if x_label:
        c.text(ML + PW / 2, x_label_y if x_label_y else bottom + 44,
               x_label, size=12, fill=MUTED, anchor="middle", weight="500")
    return bottom, bottom


def phase_spans(result: dict[str, Any]) -> list[tuple[str, int, int]]:
    rows = sorted(
        (r for r in result["records"] if r["policy"] == "statement"),
        key=lambda r: r["qidx"])
    spans: list[list[Any]] = []
    for r in rows:
        if not spans or spans[-1][0] != r["phase"]:
            spans.append([r["phase"], r["qidx"], r["qidx"] + 1])
        else:
            spans[-1][2] = r["qidx"] + 1
    return [(p, a, b) for p, a, b in spans]


def draw_phase_bands(c: Canvas, result: dict[str, Any], ML: float, MT: float,
                    PW: float, PH: float, N: int,
                    labels: bool = True, label_y: Optional[float] = None) -> None:
    spans = phase_spans(result)
    for i, (ph, q0, q1) in enumerate(spans):
        x0 = ML + q0 / N * PW
        x1 = ML + q1 / N * PW
        if i % 2 == 1:
            c.rect(x0, MT, x1 - x0, PH, fill=BAND, opacity=0.55)
        if q0 > 0:
            c.line(x0, MT, x0, MT + PH, stroke="#d9d6cb", sw=1)
        if labels:
            xc = (x0 + x1) / 2
            c.text(xc, label_y if label_y is not None else MT + 16,
                   PHASE_CN.get(ph, ph), size=10.5, fill=MUTED, anchor="middle")


# ---------------------------------------------------------------------------
# 图 1：累计读量
# ---------------------------------------------------------------------------

def chart_cumulative(result: dict[str, Any]) -> str:
    N = result["total_query_events"]
    W, H = 1200, 600
    ML, MR, MT, MB = 72, 178, 92, 64
    PW, PH = W - ML - MR, H - MT - MB
    bottom = MT + PH
    c = Canvas(W, H, "累计页读量：四种复用粒度 vs Oracle 下界",
                "横轴为统一时间线上的查询序号；背景带为数据/统计阶段。")
    c.text(ML, 32, "累计逻辑页读量（越少越好）：一次时间线、同一数据世界",
           size=17, fill=INK, weight="700")
    entries = [(SHORT_LABEL[k], POLICY_STYLE[k]["color"], POLICY_STYLE[k]["dash"])
               for k in ["oracle"] + POLICY_ORDER]
    draw_legend(c, ML, 58, entries)

    # 数据序列
    def cum(policy: str, oracle: bool = False) -> list[tuple[int, int]]:
        rows = sorted((r for r in result["records"] if r["policy"] == policy),
                      key=lambda r: r["qidx"])
        total = 0
        out = []
        for r in rows:
            total += r["oracle_raw_best"] if oracle else r["chosen_raw_reads"]
            out.append((r["qidx"], total))
        return out

    series = [("oracle", cum("statement", oracle=True)),
              ("statement", cum("statement")),
              ("range-fixed", cum("range-fixed")),
              ("range-adaptive", cum("range-adaptive")),
              ("range-adaptive-full", cum("range-adaptive-full"))]
    vmax_data = max(pts[-1][1] for _k, pts in series)
    ymax, ticks = nice_scale(vmax_data, target_ticks=6)
    grid_and_axes(c, ML, MT, PW, PH, ymax, ticks, fmt=compact,
                  x_label="查询序号 qidx（阶段与场景时间线一致）",
                  x_label_y=H - 22)
    draw_phase_bands(c, result, ML, MT, PW, PH, N)

    def X(q: float) -> float:
        return ML + (q + 0.5) / N * PW

    def Y(v: float) -> float:
        return bottom - v / ymax * PH

    # 先画参照与其他策略，adaptive 最后（实线主结论）
    for key, pts in series:
        st = POLICY_STYLE[key]
        path = [(X(q), Y(v)) for q, v in pts]
        final_v = pts[-1][1]
        c.polyline(path, stroke=st["color"], sw=st["width"],
                   dash=st["dash"], opacity=0.95,
                   tip=f"{SHORT_LABEL[key]}：最终累计 {final_v:,} 页读")

    # 右端直接标注：按末端 y 排序后做最小间距错层 + 引导线
    end_y = {k: Y(pts[-1][1]) for k, pts in series}
    end_v = {k: pts[-1][1] for k, pts in series}
    order = [k for k, _ in series]
    order.sort(key=lambda k: end_y[k])
    slots = dict(zip(order, stagger([end_y[k] for k in order], gap=17,
                                    lo=MT + 12, hi=H - 20)))
    x_end = X(N - 1)
    for key in order:
        ly = slots[key]
        color = POLICY_STYLE[key]["color"]
        ye = end_y[key]
        c.polyline([(x_end, ye), (ML + PW + 6, ly - 4),
                    (ML + PW + 12, ly - 4)],
                   stroke=color, sw=1.2, dash=POLICY_STYLE[key]["dash"],
                   opacity=0.8)
        c.circle(ML + PW + 12, ly - 4, 2.6, fill=color)
        label = f"{END_LABEL[key]}  {compact(end_v[key])}"
        c.text(ML + PW + 20, ly, label, size=11.5, fill=INK, weight="600")
    return c.render()


# ---------------------------------------------------------------------------
# 图 2：缓存占用（两个面板）
# ---------------------------------------------------------------------------

def chart_occupancy(result: dict[str, Any]) -> str:
    N = result["total_query_events"]
    W, H = 1200, 620
    ML, MR = 72, 178
    PW = W - ML - MR
    c = Canvas(W, H, "计划缓存与反馈通道占用：条目数与字节数",
                "上方面板为驻留缓存条目，下方面板为递归估算字节（KiB）。")
    c.text(ML, 32, "缓存占用对照：区间复用用更多条目换取段间隔离",
           size=17, fill=INK, weight="700")
    entries = [(SHORT_LABEL[k], POLICY_STYLE[k]["color"], POLICY_STYLE[k]["dash"])
               for k in POLICY_ORDER]
    draw_legend(c, ML, 58, entries)

    def occ_series(policy: str, field: str) -> list[tuple[int, float]]:
        rows = sorted((r for r in result["records"] if r["policy"] == policy),
                      key=lambda r: r["qidx"])
        return [(r["qidx"], r[field]) for r in rows]

    def X(q: float) -> float:
        return ML + (q + 0.5) / N * PW

    # ---- 面板 A：条目数 ----
    MT_A, PH_A = 92, 190
    bottom_A = MT_A + PH_A
    entry_series = {k: occ_series(k, "entries_resident") for k in POLICY_ORDER}
    max_entries = max(v for pts in entry_series.values() for _q, v in pts)
    ymax_a, ticks_a = nice_scale(float(max_entries), target_ticks=5)
    grid_and_axes(c, ML, MT_A, PW, PH_A, ymax_a, ticks_a,
                  fmt=lambda v: f"{v:.0f}", y_label="驻留缓存条目（条）")
    draw_phase_bands(c, result, ML, MT_A, PW, PH_A, N, labels=False)
    for key in POLICY_ORDER:
        pts = entry_series[key]
        c.polyline([(X(q), bottom_A - v / ymax_a * PH_A) for q, v in pts],
                   stroke=POLICY_STYLE[key]["color"], sw=POLICY_STYLE[key]["width"],
                   dash=POLICY_STYLE[key]["dash"],
                   tip=f"{SHORT_LABEL[key]}：峰值/末态条目 {pts[-1][1]}")

    # ---- 面板 B：字节（KiB） ----
    MT_B, PH_B = 352, 190
    bottom_B = MT_B + PH_B
    bytes_series = {k: occ_series(k, "cache_bytes") for k in POLICY_ORDER}
    max_kib = max(v for pts in bytes_series.values() for _q, v in pts) / 1024
    ymax_b, ticks_b = nice_scale(max_kib, target_ticks=4)
    grid_and_axes(c, ML, MT_B, PW, PH_B, ymax_b, ticks_b,
                  fmt=lambda v: f"{v:.0f}", y_label="缓存+条目估算占用（KiB）",
                  x_label="查询序号 qidx（同一时间线；背景带为阶段）",
                  x_label_y=H - 24)
    draw_phase_bands(c, result, ML, MT_B, PW, PH_B, N, labels=True,
                     label_y=bottom_B + 20)
    for key in POLICY_ORDER:
        pts = bytes_series[key]
        c.polyline([(X(q), bottom_B - (v / 1024) / ymax_b * PH_B)
                    for q, v in pts],
                   stroke=POLICY_STYLE[key]["color"], sw=POLICY_STYLE[key]["width"],
                   dash=POLICY_STYLE[key]["dash"],
                   tip=f"{SHORT_LABEL[key]}：末态占用 {pts[-1][1]:,} 字节")

    # ---- 右端标注（两面板各自错层） ----
    end_x = X(N - 1)
    ey_a = {k: bottom_A - entry_series[k][-1][1] / ymax_a * PH_A
            for k in POLICY_ORDER}
    order_a = sorted(POLICY_ORDER, key=lambda k: ey_a[k])
    slots_a = dict(zip(order_a, stagger([ey_a[k] for k in order_a], gap=16,
                                        lo=MT_A + 10, hi=bottom_A + 26)))
    for key in POLICY_ORDER:
        ly = slots_a[key]
        v = entry_series[key][-1][1]
        ye = ey_a[key]
        color = POLICY_STYLE[key]["color"]
        c.polyline([(end_x, ye), (ML + PW + 6, ly - 4),
                    (ML + PW + 12, ly - 4)], stroke=color, sw=1.1,
                   dash=POLICY_STYLE[key]["dash"], opacity=0.8)
        c.circle(ML + PW + 12, ly - 4, 2.4, fill=color)
        c.text(ML + PW + 20, ly, f"{END_LABEL[key]} {v} 条",
               size=11.5, fill=INK, weight="600")

    ey_b = {k: bottom_B - (bytes_series[k][-1][1] / 1024) / ymax_b * PH_B
            for k in POLICY_ORDER}
    order_b = sorted(POLICY_ORDER, key=lambda k: ey_b[k])
    slots_b = dict(zip(order_b, stagger([ey_b[k] for k in order_b], gap=16,
                                        lo=MT_B + 10, hi=H - 18)))
    for key in POLICY_ORDER:
        ly = slots_b[key]
        v = bytes_series[key][-1][1] / 1024
        ye = ey_b[key]
        color = POLICY_STYLE[key]["color"]
        c.polyline([(end_x, ye), (ML + PW + 6, ly - 4),
                    (ML + PW + 12, ly - 4)], stroke=color, sw=1.1,
                   dash=POLICY_STYLE[key]["dash"], opacity=0.8)
        c.circle(ML + PW + 12, ly - 4, 2.4, fill=color)
        c.text(ML + PW + 20, ly,
               f"{END_LABEL[key]} {v:.1f} KiB",
               size=11.5, fill=INK, weight="600")
    return c.render()


# ---------------------------------------------------------------------------
# 图 3：收敛扫描逐参数分组柱
# ---------------------------------------------------------------------------

def chart_param_bars(result: dict[str, Any]) -> str:
    W, H = 1240, 586
    ML, MR, MT, MB = 70, 24, 96, 84
    PW, PH = W - ML - MR, 380
    bottom = MT + PH
    c = Canvas(W, H, "收敛扫描：22 个参数的平均页读量 vs Oracle",
                "sweep 阶段每个参数重复 2 次；柱高为平均逻辑页读量。")
    c.text(ML, 32, "收敛后逐参数读量：自适应区间与 Oracle 完全重合",
           size=17, fill=INK, weight="700")
    bar_keys = ["oracle", "statement", "range-fixed", "range-adaptive"]
    legend_entries = [(SHORT_LABEL[k], POLICY_STYLE[k]["color"],
                       POLICY_STYLE[k]["dash"]) for k in bar_keys]
    draw_legend(c, ML, 58, legend_entries, swatch="rect")

    bd = {k: {x["p"]: x for x in result["policies"][k]["sweep_breakdown"]}
          for k in bar_keys if k != "oracle"}
    oracle_map = {x["p"]: x["avg_oracle_reads"]
                  for x in result["policies"]["range-adaptive"]["sweep_breakdown"]}

    all_values = [oracle_map[p] for p in SWEEP_PARAMS]
    for k in bd:
        all_values.extend(bd[k][p]["avg_chosen_reads"] for p in SWEEP_PARAMS)
    ymax, ticks = nice_scale(max(all_values), target_ticks=6)
    grid_and_axes(c, ML, MT, PW, PH, ymax, ticks, fmt=lambda v: f"{v:.0f}",
                  y_label="平均页读量（页/查询）")

    n = len(SWEEP_PARAMS)
    gw = PW / n
    bw, bgap = 9.0, 2.0
    cluster_w = len(bar_keys) * bw + (len(bar_keys) - 1) * bgap

    def Y(v: float) -> float:
        return bottom - v / ymax * PH

    for i, p in enumerate(SWEEP_PARAMS):
        cx_group = ML + (i + 0.5) * gw
        x0 = ML + i * gw + (gw - cluster_w) / 2
        values = {
            "oracle": oracle_map[p],
            "statement": bd["statement"][p]["avg_chosen_reads"],
            "range-fixed": bd["range-fixed"][p]["avg_chosen_reads"],
            "range-adaptive": bd["range-adaptive"][p]["avg_chosen_reads"],
        }
        plans = {k: bd[k][p]["plan_shares"] for k in bd}
        for j, key in enumerate(bar_keys):
            v = values[key]
            x = x0 + j * (bw + bgap)
            tip = (f"{SHORT_LABEL[key]}｜p={p}｜平均读量 {v:g} 页"
                   f"（Oracle {oracle_map[p]:g}）")
            if key in plans:
                ps = plans[key]
                tip += (f"｜计划占比 scan {ps.get('full_scan', 0):.0%} / "
                        f"index {ps.get('index_scan', 0):.0%}")
            c.rect(x, Y(v), bw, bottom - Y(v), fill=POLICY_STYLE[key]["color"],
                   rx=2, tip=tip)
        c.text(cx_group, bottom + 20, str(p), size=11, fill=INK, anchor="middle")

    # crossover 分界标注（p=1 与 p=2 之间，L5 终态的最优计划翻转点）
    xb = ML + 2 * gw
    c.line(xb, MT, xb, bottom, stroke=CROSS, sw=1, dash="4 3", opacity=0.55,
           tip="L5 终态精确读量 crossover：p≤1 全表扫描更优，p≥2 索引更优")
    c.text(xb, MT + 15, "最优计划翻转 ≈ p=1/2", size=10.5, fill=MUTED,
           anchor="middle")
    c.text(ML + PW / 2, bottom + 44, "参数 p（k 值，按域顺序；sweep 阶段每参数 2 次）",
           size=12, fill=MUTED, anchor="middle", weight="500")
    c.text(24, H - 14,
           "注：range-adaptive-full 在 sweep 与 adaptive 结果完全重合（终态同一组分段与计划），故不重复画柱；每根柱悬停可见计划占比。",
           size=11, fill=MUTED)
    return c.render()


# ---------------------------------------------------------------------------
# 图 4：渐进重编译进度
# ---------------------------------------------------------------------------

def chart_recompile(result: dict[str, Any]) -> str:
    W, H = 1120, 500
    ML, MR, MT, MB = 72, 168, 96, 78
    PW, PH = W - ML - MR, 300
    bottom = MT + PH
    c = Canvas(W, H, "统计刷新后的重编译进度：预算 1 条目/步 vs 无限预算",
                "纵轴为累计 stats 重编译条目；底部 rug 标记 adaptive 仍服务旧计划的查询。")
    c.text(ML, 32, "渐进重编译窗口：同一批失效条目，预算决定收敛速度",
           size=17, fill=INK, weight="700")

    rows_ra = [r for r in result["records"] if r["policy"] == "range-adaptive"]
    q0 = min(r["qidx"] for r in rows_ra if r["phase"] == "refresh")
    n_refresh = sum(1 for r in rows_ra if r["phase"] == "refresh")
    stale_qs = sorted(r["qidx"] - q0 for r in rows_ra
                      if r["phase"] == "refresh" and r["cache_state"] == "stale_served")

    def X(t: float) -> float:
        return ML + (t + 0.5) / n_refresh * PW

    def Y(v: float, ymax: float) -> float:
        return bottom - v / ymax * PH

    plot_keys = ["range-fixed", "range-adaptive", "range-adaptive-full"]

    def stats_event_ts(policy: str) -> list[int]:
        """refresh 窗口内每次 stats 重编译发生在第几个查询步（t 从 0 起）。"""
        log = result["policies"][policy]["recompile_log"]
        return sorted(e["step"] - q0 for e in log
                      if e["reason"] == "stats" and e["step"] >= q0)

    step_counts = {key: len(stats_event_ts(key)) for key in plot_keys}
    max_cum = max(step_counts.values(), default=0)
    ymax, ticks = nice_scale(float(max_cum), target_ticks=5)

    def scaled_step_path(policy: str) -> list[tuple[float, float]]:
        events = stats_event_ts(policy)
        counts: dict[int, int] = {}
        for t in events:
            counts[t] = counts.get(t, 0) + 1
        pts = [(X(0), Y(0, ymax))]
        cum = 0
        for t in sorted(counts):
            pts.append((X(t), Y(cum, ymax)))
            cum += counts[t]
            pts.append((X(t), Y(cum, ymax)))
        pts.append((X(n_refresh - 1), Y(cum, ymax)))
        return pts

    legend_entries = [(SHORT_LABEL[k], POLICY_STYLE[k]["color"],
                       POLICY_STYLE[k]["dash"])
                      for k in plot_keys]
    legend_entries.append(
        (f"adaptive 旧计划服务查询 rug（{len(stale_qs)} 次）", MUTED, ""))
    draw_legend(c, ML, 58, legend_entries, gap=22)

    grid_and_axes(c, ML, MT, PW, PH, ymax, ticks, fmt=lambda v: f"{v:.0f}",
                  y_label="累计统计重编译条目（条）",
                  x_label="refresh 阶段查询序号（ANALYZE 之后）",
                  x_label_y=H - 28)

    for key in plot_keys:
        n_ev = step_counts[key]
        st = POLICY_STYLE[key]
        c.polyline(scaled_step_path(key), stroke=st["color"], sw=2.6,
                   dash=st["dash"],
                   tip=f"{SHORT_LABEL[key]}：refresh 内统计重编译 {n_ev} 条"
                       f"（每条目重编译记一次事件）")

    # rug：adaptive 在 refresh 中仍命中 stale_stats 的查询
    for t in stale_qs:
        c.line(X(t), bottom, X(t), bottom + 8, stroke=MUTED, sw=2,
               tip=f"refresh 第 {t + 1} 个查询（全局 qidx={q0 + t}）："
                   f"对应段条目尚未轮到重编译，继续服务旧统计计划（结果仍正确）")

    # x 轴关键刻度（按窗口长度自适应）
    tick_ts = sorted({0, n_refresh // 4, n_refresh // 2,
                      3 * n_refresh // 4, n_refresh - 1})
    for t in tick_ts:
        c.text(X(t), bottom + 18, str(t), size=10.5, fill=MUTED,
               anchor="middle")

    # 右端标注（错层）
    end_y = {k: Y(step_counts[k], ymax) for k in plot_keys}
    order = sorted(plot_keys, key=lambda k: end_y[k])
    slots = dict(zip(order, stagger([end_y[k] for k in order], gap=18,
                                    lo=MT + 10, hi=bottom + 10)))
    for key in order:
        ly = slots[key]
        cum = step_counts[key]
        ye = end_y[key]
        color = POLICY_STYLE[key]["color"]
        c.polyline([(X(n_refresh - 1), ye), (ML + PW + 6, ly - 4),
                    (ML + PW + 12, ly - 4)], stroke=color, sw=1.1,
                   dash=POLICY_STYLE[key]["dash"], opacity=0.8)
        c.circle(ML + PW + 12, ly - 4, 2.4, fill=color)
        c.text(ML + PW + 20, ly,
               f"{END_LABEL[key]} {cum} 条",
               size=11.5, fill=INK, weight="600")
    c.text(ML, H - 12,
           "注：按语句复用只有 1 条计划、refresh 内 1 次 stats 重编译（见报告 §7 表），"
           "本图只对比三种区间粒度策略；rug 为 adaptive 预算 1 时仍服务旧计划的查询。",
           size=10.5, fill=MUTED)
    return c.render()


# ---------------------------------------------------------------------------
# 图 5：污染最小复现
# ---------------------------------------------------------------------------

def chart_contamination(demo: dict[str, Any]) -> str:
    W, H = 1020, 540
    ML, MR, MT, MB = 72, 30, 96, 96
    PW, PH = W - ML - MR, 320
    bottom = MT + PH
    c = Canvas(W, H, "参数段反馈串用最小复现：稀疏回访阶段的读量",
                "2000 行迷你表，p=0 密集（1200 行，scan 优），p=15 稀疏（3 行，index 优）。")
    c.text(ML, 32, "同一初始段内的两种密度：不分裂则稀疏参数被密集反馈拖累",
           size=17, fill=INK, weight="700")
    keys = ["oracle", "statement", "range-fixed", "range-adaptive"]
    legend_entries = [(SHORT_LABEL[k] if k != "oracle" else "Oracle 逐参数最优",
                        POLICY_STYLE[k]["color"], POLICY_STYLE[k]["dash"])
                       for k in keys]
    draw_legend(c, ML, 58, legend_entries, swatch="rect", gap=20)

    phase_ids = ["sparse-first", "dense-entry", "sparse-revisit"]
    phase_titles = [("① 稀疏预热", "p=15 × 10（先建索引反馈）"),
                    ("② 密集参数进入", "p=0 × 14（反馈把作用域翻成 scan）"),
                    ("③ 稀疏参数回访", "p=15 × 10（串用 vs 隔离的分水岭）")]
    ymax = 600
    ticks = [0, 150, 300, 450, 600]
    grid_and_axes(c, ML, MT, PW, PH, ymax, ticks, fmt=lambda v: f"{v:.0f}",
                  y_label="阶段合计页读量（页）")

    gw = PW / 3
    bw, bgap = 34.0, 10.0
    cluster_w = len(keys) * bw + (len(keys) - 1) * bgap

    def Y(v: float) -> float:
        return bottom - v / ymax * PH

    for i, ph in enumerate(phase_ids):
        gx = ML + i * gw
        x0 = gx + (gw - cluster_w) / 2
        agg = demo["results"]
        vals = {
            "oracle": demo["results"]["statement"]["phases"][ph]["oracle_reads"],
            "statement": agg["statement"]["phases"][ph]["reads"],
            "range-fixed": agg["range-fixed"]["phases"][ph]["reads"],
            "range-adaptive": agg["range-adaptive"]["phases"][ph]["reads"],
        }
        for j, key in enumerate(keys):
            v = vals[key]
            x = x0 + j * (bw + bgap)
            tip = (f"{phase_titles[i][0]}｜{SHORT_LABEL[key]}｜"
                   f"合计读量 {v} 页（该阶段 Oracle {vals['oracle']}）")
            c.rect(x, Y(v), bw, bottom - Y(v),
                   fill=POLICY_STYLE[key]["color"], rx=3, tip=tip)
            c.text(x + bw / 2, Y(v) - 7, str(v), size=11, fill=INK,
                   anchor="middle", weight="600")
        c.text(gx + gw / 2, bottom + 26, phase_titles[i][0], size=13,
               fill=INK, anchor="middle", weight="700")
        c.text(gx + gw / 2, bottom + 46, phase_titles[i][1], size=11,
               fill=MUTED, anchor="middle")

    c.text(24, H - 16,
           "结果：阶段③ statement 与固定段均为 320 读（10 次全表扫描，Oracle 仅 70）；"
           "adaptive 在 step=10 把 seg-00 拆为 [0,7]/[8,15]，p=15 子段全程索引，70=Oracle。",
           size=11, fill=MUTED)
    return c.render()


def write_all(result: dict[str, Any], demo: dict[str, Any],
              charts_dir: Path) -> list[Path]:
    charts_dir.mkdir(parents=True, exist_ok=True)
    files = {
        "cumulative_reads.svg": chart_cumulative(result),
        "cache_occupancy.svg": chart_occupancy(result),
        "param_reads_bars.svg": chart_param_bars(result),
        "recompile_progress.svg": chart_recompile(result),
        "contamination.svg": chart_contamination(demo),
    }
    written = []
    for name, content in files.items():
        p = charts_dir / name
        p.write_text(content, encoding="utf-8")
        written.append(p)
    index_html = _charts_index_html(files)
    (charts_dir / "index.html").write_text(index_html, encoding="utf-8")
    written.append(charts_dir / "index.html")
    return written


def _charts_index_html(files: dict[str, str]) -> str:
    titles = {
        "cumulative_reads.svg": "累计页读量时间线",
        "cache_occupancy.svg": "缓存占用（条目 / KiB）",
        "param_reads_bars.svg": "收敛扫描逐参数读量",
        "recompile_progress.svg": "渐进重编译进度",
        "contamination.svg": "反馈串用最小复现",
    }
    cards = "\n".join(
        f'<figure><figcaption>{titles[name]}</figcaption>'
        f'<img src="{name}" alt="{titles[name]}" loading="lazy"></figure>'
        for name in files)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>plan_cache_lab 图表</title>
<style>
 body {{ margin:0; padding:24px; background:{SURFACE}; color:{INK};
   font-family:{FONT}; }}
 h1 {{ font-size:20px; margin:0 0 16px; }}
 figure {{ margin:0 0 28px; background:#fff; border:1px solid #e4e2da;
   border-radius:10px; padding:14px; overflow-x:auto; }}
 figcaption {{ font-weight:700; margin-bottom:10px; font-size:14px; }}
 img {{ width:100%; max-width:1240px; height:auto; display:block; }}
</style>
</head>
<body>
<h1>本地计划缓存 × 执行反馈通道 — 对照图表</h1>
{cards}
</body>
</html>
"""
