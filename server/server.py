#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外贸装柜 MCP 服务端。

暴露四个工具：
  list_containers   柜型库（内尺寸 / 载重 / 门框）
  calc_measurement  件重尺：件数 -> 箱数 / CBM / 毛净重 / 计费吨
  calc_container    装柜测算：几何排布 + 余量 / 门框 / 载重三条现场规则
  gen_packing_list  装箱单（markdown，可直接粘进文档或转 PDF）

几何计算交给同目录的 container_load.py，本文件只做：
参数校验 -> 货规文件 -> 调引擎 -> 合并本地规则 -> 返回结构化结果。
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

from pydantic import BaseModel, Field
from mcp.server.fastmcp import FastMCP

BASE = Path(__file__).resolve().parent
ENGINE = BASE / "container_load.py"
TOKEN = os.environ.get("MCP_TOKEN", "change-me")

CONTAINERS = {
    "20GP": {"inner": [589.0, 234.0, 238.0], "payload": 28000.0, "door": [234.0, 228.0]},
    "40GP": {"inner": [1203.0, 234.0, 238.0], "payload": 26700.0, "door": [234.0, 228.0]},
    "40HQ": {"inner": [1203.0, 234.0, 269.0], "payload": 26500.0, "door": [234.0, 258.0]},
    "45HQ": {"inner": [1355.0, 234.0, 269.0], "payload": 27600.0, "door": [234.0, 258.0]},
}

LENGTH_CLEAR_CM = 20.0   # 长料多排必须留出的操作余量
WEIGHT_WARN_RATE = 97.0  # 载重利用率警戒线
DOOR_CLEAR_CM = 2.0      # 过门框最小余量

mcp = FastMCP(
    "trade-workbench",
    host="0.0.0.0",
    port=8766,
    streamable_http_path="/mcp/%s" % TOKEN,
    stateless_http=True,
    json_response=True,
)


class Item(BaseModel):
    """一条货：一件 = 一个外箱/一捆/一托。"""

    name: str = Field(default="货物", description="品名，用于报告显示")
    qty: float = Field(description="件数（根/个/PCS 总数），不是箱数")
    pcs_per_ctn: int = Field(default=1, description="每箱/每捆装几件")
    ctn_l: float = Field(description="外箱（或整捆/整托）长，cm")
    ctn_w: float = Field(description="外箱宽，cm")
    ctn_h: float = Field(description="外箱高，cm")
    gross_weight: float = Field(default=0.0, description="单件毛重 kg（不是整箱）")
    net_weight: float = Field(default=0.0, description="单件净重 kg")


def _rows(items: List[Item]) -> List[dict]:
    rows = []
    for it in items:
        if it.qty <= 0:
            raise ValueError("%s：件数必须大于 0" % it.name)
        if min(it.ctn_l, it.ctn_w, it.ctn_h) <= 0:
            raise ValueError("%s：外箱三边必须为正" % it.name)
        if it.net_weight > it.gross_weight + 1e-9:
            raise ValueError("%s：净重大于毛重，先核数据" % it.name)

        ppc = max(1, int(it.pcs_per_ctn or 1))
        ctn = int(math.ceil(it.qty / ppc - 1e-9))
        gw_ctn = it.gross_weight * ppc
        nw_ctn = it.net_weight * ppc
        cbm_ctn = it.ctn_l * it.ctn_w * it.ctn_h / 1_000_000.0
        rows.append({
            "name": it.name,
            "qty": it.qty,
            "ppc": ppc,
            "ctn": ctn,
            "dims": [it.ctn_l, it.ctn_w, it.ctn_h],
            "gw_ctn": gw_ctn,
            "nw_ctn": nw_ctn,
            "cbm_ctn": cbm_ctn,
            "cbm": cbm_ctn * ctn,
            "gw": gw_ctn * ctn,
            "nw": nw_ctn * ctn,
        })
    if not rows:
        raise ValueError("items 不能为空")
    return rows


@mcp.tool()
def list_containers() -> dict:
    """列出支持的柜型：内尺寸(cm)、常见载重(kg)、柜门宽高(cm)。

    内尺寸与载重为 ISO 常见参考值，各箱东略有差异，可用 calc_container 的
    spec_cm / payload_kg 覆盖。20GP 内长仅 589cm，6 米长料进不去。
    """
    return {
        "containers": CONTAINERS,
        "note": "参考值，非权威数据；下单前以箱东实测内尺寸为准",
        "thresholds": {
            "length_clear_cm": LENGTH_CLEAR_CM,
            "weight_warn_rate": WEIGHT_WARN_RATE,
            "door_clear_cm": DOOR_CLEAR_CM,
        },
    }


@mcp.tool()
def calc_measurement(items: List[Item]) -> dict:
    """件重尺计算：把「件数」换算成箱数、体积(CBM)、毛重、净重、计费吨。

    适用：报价前算这票货多少方、多重、拼箱计费吨多少。
    计费吨 = max(体积吨, 重量吨)，1 CBM 按 1 吨（海运拼箱口径）。
    """
    rows = _rows(items)
    total = {
        "pcs": sum(r["qty"] for r in rows),
        "ctn": sum(r["ctn"] for r in rows),
        "cbm": round(sum(r["cbm"] for r in rows), 3),
        "gw_kg": round(sum(r["gw"] for r in rows), 1),
        "nw_kg": round(sum(r["nw"] for r in rows), 1),
    }
    total["chargeable_ton"] = round(max(total["cbm"], total["gw_kg"] / 1000.0), 3)
    return {
        "rows": [
            {
                "name": r["name"],
                "pcs": r["qty"],
                "pcs_per_ctn": r["ppc"],
                "ctn": r["ctn"],
                "dims_cm": r["dims"],
                "gw_per_ctn_kg": round(r["gw_ctn"], 2),
                "cbm_per_ctn": round(r["cbm_ctn"], 4),
                "cbm_total": round(r["cbm"], 3),
                "gw_total_kg": round(r["gw"], 1),
            }
            for r in rows
        ],
        "total": total,
    }


def _write_goods(rows: List[dict], target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for i, r in enumerate(rows, 1):
        txt = (
            "Name: %s\nLength: %.3f\nWidth: %.3f\nHeight: %.3f\n"
            "Dim Unit: cm\nUnit Weight: %.3f\nWeight Unit: kg\nPcs: %d\n"
        ) % (r["name"], r["dims"][0], r["dims"][1], r["dims"][2], r["gw_ctn"], r["ctn"])
        (target / ("%02d_%s.txt" % (i, r["name"].replace("/", "_")[:40]))).write_text(txt, encoding="utf-8")


def _local_checks(rows: List[dict], inner: List[float], payload: float, door: List[float]) -> List[dict]:
    out = []
    li = inner[0]
    for r in rows:
        L, W, H = r["dims"]
        longest = max(L, W, H)
        cross = sorted([L, W, H])[:2]

        if longest > li:
            out.append({
                "level": "阻断", "object": r["name"],
                "msg": "单件最长边 %.0fcm > 柜内长 %.0fcm，装不进去" % (longest, li),
                "fix": "换 45HQ / 开顶柜，或改短定尺",
            })
            continue

        n = int(li // longest)
        if n >= 2:
            gap = li - n * longest
            if gap < LENGTH_CLEAR_CM:
                out.append({
                    "level": "警告", "object": r["name"],
                    "msg": "可排 %d 件，柜内只剩 %.0fcm 余量（阈值 %.0fcm）" % (n, gap, LENGTH_CLEAR_CM),
                    "fix": "理论能排不等于现场排得出；按 %d 件算，或改 45HQ(1355cm)" % max(n - 1, 1),
                })

        if cross[0] > door[0] - DOOR_CLEAR_CM or cross[1] > door[1] - DOOR_CLEAR_CM:
            out.append({
                "level": "阻断", "object": r["name"],
                "msg": "截面 %.0f×%.0fcm 过不了柜门 %.0f×%.0fcm" % (cross[0], cross[1], door[0], door[1]),
                "fix": "开顶柜 / 框架柜，或拆件装箱",
            })

    total_kg = sum(r["gw"] for r in rows)
    if payload:
        rate = total_kg / payload * 100
        if rate >= WEIGHT_WARN_RATE:
            out.append({
                "level": "警告", "object": "合计",
                "msg": "载重利用率 %.1f%%（%.0f/%.0fkg），已贴线" % (rate, total_kg, payload),
                "fix": "目的国公路限重通常 24-26t，比柜限重更紧；下单前确认拖车轴荷",
            })
    return out


@mcp.tool()
def calc_container(
    items: List[Item],
    container: str = "40GP",
    payload_kg: Optional[float] = None,
    spec_cm: Optional[str] = None,
) -> dict:
    """装柜测算：这批货一个柜装多少、装载率多少、会不会超重、现场装不装得出来。

    container 取 20GP/40GP/40HQ/45HQ；payload_kg 覆盖限重（建议填目的国公路限重）；
    spec_cm 覆盖柜内尺寸，格式 "1203,234,269"（cm）。
    返回：件重尺、几何装柜结果（装下/余数/装载率/逐块摆放）、本地补充校验。
    """
    container = container.upper().strip()
    if container not in CONTAINERS:
        raise ValueError("未知柜型 %s，可选：%s" % (container, "/".join(sorted(CONTAINERS))))

    rows = _rows(items)
    base = CONTAINERS[container]
    inner = [float(x) for x in spec_cm.split(",")] if spec_cm else list(base["inner"])
    if len(inner) != 3 or min(inner) <= 0:
        raise ValueError("spec_cm 需要三个正数，如 1203,234,269")
    payload = float(payload_kg) if payload_kg else base["payload"]

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        goods, out = td / "货", td / "out"
        _write_goods(rows, goods)
        cmd = [sys.executable, str(ENGINE), "--path", str(goods),
               "--container", container, "--out", str(out)]
        if spec_cm:
            cmd += ["--spec", spec_cm]
        if payload_kg:
            cmd += ["--max-payload", str(payload)]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if res.returncode != 0:
            raise RuntimeError("装柜引擎失败：%s" % (res.stderr or res.stdout)[-400:])

        js = sorted(out.glob("*.json"), key=lambda p: p.stat().st_mtime)
        if not js:
            raise RuntimeError("装柜引擎没有产出报告")
        report = json.loads(js[-1].read_text(encoding="utf-8"))

    agg = report.get("aggregate", {})
    checks = _local_checks(rows, inner, payload, base["door"])

    return {
        "container": container,
        "inner_cm": inner,
        "payload_kg": payload,
        "measurement": {
            "ctn": sum(r["ctn"] for r in rows),
            "cbm": round(sum(r["cbm"] for r in rows), 3),
            "gw_kg": round(sum(r["gw"] for r in rows), 1),
        },
        "loading": {
            "pcs_total": agg.get("pcs_total"),
            "pcs_placed": agg.get("pcs_placed"),
            "left": (agg.get("pcs_total") or 0) - (agg.get("pcs_placed") or 0),
            "volume_rate": round(agg.get("vol_rate") or 0, 1),
            "weight_rate": round(agg.get("wt_rate") or 0, 1),
            "containers_brim": max(1, math.ceil((agg.get("pcs_total") or 0) / max(1, agg.get("pcs_placed") or 1))),
        },
        "placement": [
            {"name": r.get("name"), "pcs": r.get("pcs"), "placed": r.get("placed"), "dims_cm": r.get("dims")}
            for r in report.get("rows", [])
        ],
        "issues_from_engine": report.get("issues", []),
        "local_checks": checks,
        "verdict": "装得下" if (agg.get("pcs_placed") == agg.get("pcs_total") and not any(c["level"] == "阻断" for c in checks))
                   else ("装不下" if agg.get("pcs_placed") != agg.get("pcs_total") else "有阻断项"),
        "disclaimer": "摆放方案为可行解非最优解；内尺寸与载重为 ISO 参考值，以箱东实测为准",
    }


@mcp.tool()
def gen_packing_list(items: List[Item], order_no: str = "", marks: str = "") -> dict:
    """生成装箱单（Packing List）的 markdown 表格。

    箱号自动按 1-N 连续编号；含每箱数量、外箱尺寸、毛净重、CBM、合计。
    不含价格——装箱单不列单价。order_no / marks 是订单号与唛头，可留空。
    """
    rows = _rows(items)
    start = 1
    lines = []
    if order_no:
        lines.append("**订单号 / Order No.:** %s" % order_no)
    if marks:
        lines.append("**唛头 / Marks:** %s" % marks.replace("\n", " / "))
    if lines:
        lines.append("")
    lines.append("| # | 品名 Description | 箱号 Carton No. | 箱数 | 每箱数量 | 外箱尺寸(cm) | 净重/kg | 毛重/kg | CBM |")
    lines.append("|---:|---|---|---:|---:|---|---:|---:|---:|")

    for i, r in enumerate(rows, 1):
        end = start + r["ctn"] - 1
        lines.append("| %d | %s | %d-%d | %d | %d | %.1f×%.1f×%.1f | %.2f | %.2f | %.3f |" % (
            i, r["name"], start, end, r["ctn"], r["ppc"],
            r["dims"][0], r["dims"][1], r["dims"][2],
            r["nw"], r["gw"], r["cbm"]))
        start = end + 1

    total = {
        "ctn": sum(r["ctn"] for r in rows),
        "pcs": sum(r["qty"] for r in rows),
        "nw": round(sum(r["nw"] for r in rows), 2),
        "gw": round(sum(r["gw"] for r in rows), 2),
        "cbm": round(sum(r["cbm"] for r in rows), 3),
    }
    lines.append("| | **合计 TOTAL** | 1-%d | **%d** | | | **%.2f** | **%.2f** | **%.3f** |" % (
        total["ctn"], total["ctn"], total["nw"], total["gw"], total["cbm"]))

    return {"markdown": "\n".join(lines), "total": total}


if __name__ == "__main__":
    mcp.run(transport="streamable-http")