#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pack.py —— 外贸装柜工作台的一站式入口。

一份 order.json（单证与装柜共用同一份数据）走完这条路：

    件重尺（根/件 -> 箱 -> 捆/托）  ->  装柜测算（container_load）  ->  补充校验  ->  装柜方案 PDF（可选）

用法：
    python scripts/pack.py order.json --container 40GP
    python scripts/pack.py order.json --container 45HQ --payload 26000 --pdf
    python scripts/pack.py order.json --container 40GP --spec 1203,234,269

只依赖标准库；装柜几何由同目录的 container_load.py 负责，本文件只做
「订单 -> 货规」的换算，以及它不管的那几条现场规则（余量 / 门框 / 限重）。
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent

# 与 container_load.py 对齐：内尺寸(cm) / 常见载重(kg) / 柜门宽高(cm)
CONTAINERS = {
    "20GP": {"inner": (589.0, 234.0, 238.0), "payload": 28000.0, "door": (234.0, 228.0)},
    "40GP": {"inner": (1203.0, 234.0, 238.0), "payload": 26700.0, "door": (234.0, 228.0)},
    "40HQ": {"inner": (1203.0, 234.0, 269.0), "payload": 26500.0, "door": (234.0, 258.0)},
    "45HQ": {"inner": (1355.0, 234.0, 269.0), "payload": 27600.0, "door": (234.0, 258.0)},
}

# 现场规则阈值（可按自己仓库的习惯改）
LENGTH_CLEAR_CM = 20.0   # 多排装长料时，柜内长必须留出的操作余量
WEIGHT_WARN_RATE = 97.0  # 载重利用率警戒线（路运限重通常比柜限重更紧）
DOOR_CLEAR_CM = 2.0      # 过门框的最小余量


def ceil_int(x: float) -> int:
    return int(math.ceil(x - 1e-9))


def load_shipment(path: Path) -> dict:
    with path.open("r", encoding="utf-8-sig") as f:
        return json.load(f)


def build_lines(ship: dict) -> list[dict]:
    """订单行 -> 箱级货规（件重尺的核心换算）。"""
    rows = []
    for i, it in enumerate(ship.get("items") or [], 1):
        name = it.get("name") or "SKU-%d" % i
        qty = it.get("qty")
        ppc = it.get("pcs_per_ctn")
        dims = (it.get("ctn_l"), it.get("ctn_w"), it.get("ctn_h"))
        gw = it.get("gross_weight")
        nw = it.get("net_weight")

        if not qty or not ppc:
            raise SystemExit("[阻断] %s：缺 qty 或 pcs_per_ctn，算不出箱数" % name)
        if not all(dims):
            raise SystemExit("[阻断] %s：缺 ctn_l / ctn_w / ctn_h（外箱尺寸 cm）" % name)

        ctn = ceil_int(float(qty) / float(ppc))
        gw_ctn = float(gw) * float(ppc) if gw else 0.0
        nw_ctn = float(nw) * float(ppc) if nw else 0.0
        vol = float(dims[0]) * float(dims[1]) * float(dims[2]) / 1_000_000.0

        rows.append({
            "name": name,
            "qty": float(qty),
            "ppc": float(ppc),
            "ctn": ctn,
            "dims": tuple(float(d) for d in dims),
            "gw_ctn": gw_ctn,
            "nw_ctn": nw_ctn,
            "cbm_ctn": vol,
            "cbm": vol * ctn,
            "gw_total": gw_ctn * ctn,
            "nw_total": nw_ctn * ctn,
        })
    if not rows:
        raise SystemExit("[阻断] 订单里没有 items")
    return rows


def write_goods(rows: list[dict], target: Path) -> Path:
    """把箱级货规写成 container_load.py 认的文本，一货一文件。"""
    if target.exists():
        for p in target.iterdir():
            if p.is_file():
                p.unlink()
    target.mkdir(parents=True, exist_ok=True)
    for i, r in enumerate(rows, 1):
        txt = (
            "Name: %s\nLength: %.3f\nWidth: %.3f\nHeight: %.3f\n"
            "Dim Unit: cm\nUnit Weight: %.3f\nWeight Unit: kg\nPcs: %d\n"
        ) % (r["name"], r["dims"][0], r["dims"][1], r["dims"][2], r["gw_ctn"], r["ctn"])
        (target / ("%02d_%s.txt" % (i, r["name"].replace("/", "_")))).write_text(txt, encoding="utf-8")
    return target


def run_engine(goods_dir: Path, container: str, out_dir: Path,
               spec: str | None, payload: float | None) -> tuple[Path, Path]:
    py = sys.executable or "python"
    cmd = [py, str(HERE / "container_load.py"), "--path", str(goods_dir),
           "--container", container, "--out", str(out_dir)]
    if spec:
        cmd += ["--spec", spec]
    if payload:
        cmd += ["--max-payload", str(payload)]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.stdout:
        sys.stdout.write(res.stdout)
    if res.returncode != 0:
        sys.stderr.write(res.stderr or "")
        raise SystemExit("[阻断] 装柜测算失败，退出码 %d" % res.returncode)
    mds = sorted(out_dir.glob("*.md"), key=lambda p: p.stat().st_mtime)
    jsons = sorted(out_dir.glob("*.json"), key=lambda p: p.stat().st_mtime)
    if not mds or not jsons:
        raise SystemExit("[阻断] 测算没有产出报告")
    return mds[-1], jsons[-1]


def local_checks(rows: list[dict], container: str, inner: tuple, payload: float) -> list[tuple]:
    """container_load 不管、但现场必须过的三条。"""
    issues = []
    li, wi, hi = inner
    door_w, door_h = CONTAINERS[container]["door"]
    total_kg = sum(r["gw_total"] for r in rows)

    for r in rows:
        L, W, H = r["dims"]
        longest, cross = max(L, W, H), sorted((L, W, H))[:2]

        if longest > li:
            issues.append(("阻断", r["name"],
                           "单件最长边 %.0fcm > 柜内长 %.0fcm，这件货这个柜型装不进去" % (longest, li),
                           "换 45HQ/开顶柜，或改短定尺"))
            continue

        n = int(li // longest)
        if n >= 2:
            gap = li - n * longest
            if gap < LENGTH_CLEAR_CM:
                issues.append(("警告", r["name"],
                               "可排 %d 件，柜内只剩 %.0fcm 余量（阈值 %.0fcm）" % (n, gap, LENGTH_CLEAR_CM),
                               "理论能排不等于现场排得出；按 %d 件算，或改 45HQ(1355cm)" % max(n - 1, 1)))

        if cross[0] > door_w - DOOR_CLEAR_CM or cross[1] > door_h - DOOR_CLEAR_CM:
            issues.append(("阻断", r["name"],
                           "截面 %.0f×%.0fcm 过不了柜门 %.0f×%.0fcm" % (cross[0], cross[1], door_w, door_h),
                           "开顶柜/框架柜，或拆件装箱"))

    rate = total_kg / payload * 100 if payload else 0.0
    if rate >= WEIGHT_WARN_RATE:
        issues.append(("警告", "合计",
                       "载重利用率 %.1f%%（%.0f/%.0fkg），已贴线" % (rate, total_kg, payload),
                       "目的国公路限重通常 24-26t，比柜限重更紧；下单前确认拖车轴荷"))
    return issues


def append_section(md: Path, rows: list[dict], checks: list[tuple], container: str) -> None:
    # 章节号顺延：原报告的条件章节会让编号不固定，不能写死「七」
    cn = "一二三四五六七八九十"
    old = md.read_text(encoding="utf-8")
    used = sum(1 for ln in old.splitlines() if ln.startswith("## ") and ln[3:4] in cn)
    num = cn[used] if used < len(cn) else str(used + 1)

    lines = ["", "## %s、补充校验（本地规则：余量 / 门框 / 限重）" % num, ""]
    lines.append("| 级别 | 对象 | 说明 | 怎么改 |")
    lines.append("|---|---|---|---|")
    if checks:
        for lv, obj, msg, fix in checks:
            lines.append("| %s | %s | %s | %s |" % (lv, obj, msg, fix))
    else:
        lines.append("| 通过 | 全部 | 长料余量、柜门、载重均未触发 | — |")
    total_cbm = sum(r["cbm"] for r in rows)
    total_kg = sum(r["gw_total"] for r in rows)
    total_ctn = sum(r["ctn"] for r in rows)
    lines += ["", "件重尺合计：%d 件 / %d 箱 · %.3f CBM · 毛重 %.1f kg" % (
        int(sum(r["qty"] for r in rows)), total_ctn, total_cbm, total_kg), ""]
    with md.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="外贸装柜一站式：订单 -> 件重尺 -> 装柜测算 -> 方案 PDF")
    ap.add_argument("shipment", type=Path, help="order.json（单证同款数据）")
    ap.add_argument("--container", required=True, choices=sorted(CONTAINERS))
    ap.add_argument("--out", type=Path, default=Path("outputs"))
    ap.add_argument("--spec", help="覆盖柜内尺寸 cm，如 1203,234,269")
    ap.add_argument("--payload", type=float, help="覆盖限重 kg（建议填目的国公路限重）")
    ap.add_argument("--pdf", action="store_true", help="再出一份装柜方案 PDF（需要本机 Chrome）")
    ap.add_argument("--round", type=int, default=3, help="CBM 小数位")
    args = ap.parse_args(argv)

    ship = load_shipment(args.shipment)
    rows = build_lines(ship)
    out = args.out
    out.mkdir(parents=True, exist_ok=True)

    print("== 件重尺 ==")
    print("%-28s %8s %6s %9s %9s %9s" % ("品名", "件数", "箱数", "单箱毛重", "总毛重", "CBM"))
    for r in rows:
        print("%-28s %8.0f %6d %9.1f %9.1f %9.*f" % (
            r["name"][:28], r["qty"], r["ctn"], r["gw_ctn"], r["gw_total"], args.round, r["cbm"]))
    print("%-28s %8.0f %6d %9s %9.1f %9.*f" % (
        "合计", sum(r["qty"] for r in rows), sum(r["ctn"] for r in rows), "",
        sum(r["gw_total"] for r in rows), args.round, sum(r["cbm"] for r in rows)))

    goods = write_goods(rows, out / "_货规")
    md, js = run_engine(goods, args.container, out, args.spec, args.payload)

    container = args.container
    inner = tuple(float(x) for x in (args.spec.split(",") if args.spec else CONTAINERS[container]["inner"]))
    payload = args.payload or CONTAINERS[container]["payload"]
    checks = local_checks(rows, container, inner, payload)
    append_section(md, rows, checks, container)

    report = json.loads(js.read_text(encoding="utf-8"))
    agg = report.get("aggregate", {})
    print("\n== 装柜 ==")
    print("%s  内尺寸 %s cm  限重 %.0fkg" % (container, "×".join("%.0f" % x for x in inner), payload))
    print("装下 %s / %s 件 · 体积装载率 %.1f%% · 载重利用率 %.1f%%" % (
        agg.get("pcs_placed"), agg.get("pcs_total"), agg.get("vol_rate") or 0, agg.get("wt_rate") or 0))

    if checks:
        print("\n== 本地补充校验 ==")
        for lv, obj, msg, fix in checks:
            print("[%s] %s：%s → %s" % (lv, obj, msg, fix))
    else:
        print("\n== 本地补充校验 ==\n[通过] 余量 / 门框 / 限重 均未触发")

    print("\n报告：%s" % md)

    if args.pdf:
        py = sys.executable or "python"
        cmd = [py, str(HERE / "render_loading.py"), str(args.shipment),
               "--container", container, "--out", str(out)]
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        sys.stdout.write(res.stdout or "")
        if res.returncode != 0:
            sys.stderr.write(res.stderr or "")
            print("[警告] PDF 生成失败（多为找不到 Chrome），装柜报告仍然有效")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())