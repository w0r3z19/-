# -*- coding: utf-8 -*-
"""集装箱装柜测算（一柜能装多少箱 / 装载率 / 超重 / 余数）。

只回答一个问题：**这批货用一个柜能装下多少、装到什么程度、还剩多少**。
不报价、不排船期、不推荐箱东、不算运费。

箱型内尺寸与常见载重是 ISO 常见参考值（各箱东略有差异），会随 --container 打印在报告里，
并允许 --spec / --max-payload 覆盖——不覆盖时用参考值，但绝不把它说成权威数据。

用法：
    python scripts/container_load.py --demo --out ./out
    python scripts/container_load.py --path ./货 --container 40HQ --out ./out
    python scripts/container_load.py --selftest
"""
import argparse
import io
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime

EXIT_OK = 0
EXIT_DATA = 2
EXIT_OUT = 3
BLOCK, WARN, INFO = "阻断", "警告", "提示"

TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".json", ".ini", ".properties"}
SKIP_DIRS = {"__pycache__", ".git", ".svn", "node_modules", ".idea", ".vscode"}

# 自身产物前缀：报告 .md/.json 的扩展名恰好都在可扫扩展名里，
# 若不排除，第二次运行会把上一轮报告当成货规扫进去（自污染）。
REPORT_PREFIX = "集装箱装柜测算报告"


def is_own_report(name):
    return name.startswith(REPORT_PREFIX) and (
        name.endswith(".md") or name.endswith(".json"))

CM_PER_IN = 2.54
KG_PER_LB = 0.45359237

DIM_UNIT_MAP = {
    "cm": "cm", "cms": "cm", "centimeter": "cm", "centimeters": "cm",
    "厘米": "cm", "公分": "cm",
    "in": "in", "inch": "in", "inches": "in", "英寸": "in",
}
WT_UNIT_MAP = {
    "kg": "kg", "kgs": "kg", "kilo": "kg", "kilos": "kg", "kilogram": "kg",
    "千克": "kg", "公斤": "kg",
    "lb": "lb", "lbs": "lb", "pound": "lb", "pounds": "lb", "磅": "lb",
}

FIELD_ALIASES = {
    "name": ["name", "sku", "item", "product", "品名", "名称", "货号"],
    "length": ["length", "l", "dim l", "长", "长度"],
    "width": ["width", "w", "dim w", "宽", "宽度"],
    "height": ["height", "h", "dim h", "高", "高度"],
    "dim_unit": ["dim unit", "dimension unit", "size unit", "尺寸单位"],
    "unit_weight": ["unit weight", "net weight", "weight", "n.w.", "单件重量",
                    "单箱重量", "每件重量", "净重"],
    "weight_unit": ["weight unit", "wt unit", "重量单位"],
    "pcs": ["pcs", "qty", "quantity", "cartons", "pieces", "箱数", "件数", "数量"],
}

# ISO 常见参考值（cm / kg）。各箱东、各年份略有差异——报告里会原样打印并声明，
# 也允许 --spec / --max-payload 覆盖。绝不把它说成权威数据。
CONTAINERS = {
    "20GP": {"inner": (589.0, 234.0, 238.0), "payload": 28000.0},
    "40GP": {"inner": (1203.0, 234.0, 238.0), "payload": 26700.0},
    "40HQ": {"inner": (1203.0, 234.0, 269.0), "payload": 26500.0},
    "45HQ": {"inner": (1355.0, 234.0, 269.0), "payload": 27600.0},
    "20RF": {"inner": (544.0, 228.0, 226.0), "payload": 27400.0},
    "40RF": {"inner": (1156.0, 228.0, 250.0), "payload": 27700.0},
}

NUM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
KV_RE = re.compile(r"^\s*(?:\*\*)?\s*([A-Za-z\u4e00-\u9fff][A-Za-z0-9 \-\.\u4e00-\u9fff/（）()#%]{0,48}?)"
                   r"\s*(?:\*\*)?\s*[:：]\s*(.+?)\s*$")

MAX_FREE = 120          # 剩余空间块上限，防止切分爆炸


def norm(s):
    if s is None:
        return ""
    t = str(s).strip().strip("*").strip()
    t = t.replace("：", ":").replace("．", ".")
    t = re.sub(r"[\-\._/]+", " ", t)
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"[\s:]+$", "", t)
    return t.lower()


def key_to_field(key, alias_map):
    """三级匹配：原名 → 归一化精确 → 子串（且要求别名归一化后 ≥4 字）。

    子串层必须设长度门槛：单字别名（如 长/宽/高/名）会去抢别的键
    （「单件重量」里的「重」会把字段认成重量单位）。
    """
    n = norm(key)
    if not n:
        return None
    if n in alias_map:
        return n
    for field, names in alias_map.items():
        for a in names:
            if n == norm(a):
                return field
    for field, names in alias_map.items():
        for a in names:
            na = norm(a)
            if len(na) >= 4 and na in n:
                return field
    return None


def read_text(path):
    with io.open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-8", "gbk", "utf-16"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def to_num(v):
    """取数字。认不出来返回 None——绝不猜、绝不默认成 0。"""
    if v is None:
        return None
    s = str(v).strip().replace(",", "").replace(" ", "")
    s = re.sub(r"(?i)(kg|kgs|lb|lbs|cm|in|inch|厘米|英寸|公斤|磅)$", "", s)
    if not NUM_RE.match(s):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def detect_dim_unit(s):
    n = norm(s).replace(" ", "")
    if n in DIM_UNIT_MAP:
        return DIM_UNIT_MAP[n]
    for k, v in DIM_UNIT_MAP.items():
        if k in n:
            return v
    return None


def detect_wt_unit(s):
    n = norm(s).replace(" ", "")
    if n in WT_UNIT_MAP:
        return WT_UNIT_MAP[n]
    for k, v in WT_UNIT_MAP.items():
        if k in n:
            return v
    return None


def parse_kv(text):
    out = {}
    for ln in text.splitlines():
        m = KV_RE.match(ln)
        if not m:
            continue
        f = key_to_field(m.group(1), FIELD_ALIASES)
        if f and f not in out:
            out[f] = m.group(2).strip()
    return out


def parse_csv(text):
    rows = []
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return rows
    header = [c.strip() for c in lines[0].split(",")]
    fields = [key_to_field(c, FIELD_ALIASES) for c in header]
    for ln in lines[1:]:
        cells = [c.strip() for c in ln.split(",")]
        d = {}
        for i, c in enumerate(cells):
            if i < len(fields) and fields[i] and fields[i] not in d and c:
                d[fields[i]] = c
        if d:
            rows.append(d)
    return rows


def parse_sku(path, rel):
    ext = os.path.splitext(path)[1].lower()
    if ext not in TEXT_EXT:
        raise ValueError("不支持的扩展名 %s" % ext)
    text = read_text(path)
    if not text.strip():
        raise ValueError("文件为空")
    if ext == ".csv":
        rows = parse_csv(text)
        if not rows:
            raise ValueError("csv 无数据行")
        if len(rows) > 1:
            raise ValueError("csv 有多行规格，请一货一文件")
        return rows[0], rel
    kv = parse_kv(text)
    if not kv:
        raise ValueError("未识别到任何字段")
    return kv, rel


def build_sku(kv, rel):
    s = {"rel": rel, "name": kv.get("name") or rel}
    s["_raw"] = {k: kv.get(k) for k in ("length", "width", "height", "unit_weight", "pcs")}
    for f in ("length", "width", "height", "unit_weight"):
        s[f] = to_num(kv.get(f))
    s["dim_unit"] = detect_dim_unit(kv.get("dim_unit", "")) if kv.get("dim_unit") else None
    s["wt_unit"] = detect_wt_unit(kv.get("weight_unit", "")) if kv.get("weight_unit") else None
    p = to_num(kv.get("pcs"))
    s["pcs"] = int(p) if p and p > 0 else None
    return s


def to_cm(s):
    """统一成 cm。单位认不出来或尺寸缺，返回 None 三元组。"""
    l, w, h = s["length"], s["width"], s["height"]
    if None in (l, w, h) or s["dim_unit"] is None:
        return None, None, None
    k = CM_PER_IN if s["dim_unit"] == "in" else 1.0
    return l * k, w * k, h * k


def unit_kg(s):
    if s["unit_weight"] is None or s["wt_unit"] is None:
        return None
    return s["unit_weight"] * (KG_PER_LB if s["wt_unit"] == "lb" else 1.0)


def perms3(d):
    """6 种正交朝向。"""
    a, b, c = d
    return ((a, b, c), (a, c, b), (b, a, c), (b, c, a), (c, a, b), (c, b, a))


def best_fit(space, dims, want):
    """在一个剩余空间里，枚举 6 朝向，取能装最多的摆法。

    返回 (数量, 朝向, nx, ny, nz)；一个都装不下返回 (0, None, 0, 0, 0)。
    """
    best = (0, None, 0, 0, 0)
    L, W, H = space
    for d in perms3(dims):
        nx = int(L // d[0]) if d[0] > 0 else 0
        ny = int(W // d[1]) if d[1] > 0 else 0
        nz = int(H // d[2]) if d[2] > 0 else 0
        n = min(nx * ny * nz, want) if want else nx * ny * nz
        if n > best[0]:
            best = (n, d, nx, ny, nz)
    return best


def split_space(space, used):
    """把空间沿已用掉的那一块切成剩余块（沿三轴各切一块），返回体积>0 的块。

    used = (dx, dy, dz) 已占用尺寸。
    """
    L, W, H = space
    dx, dy, dz = used
    out = []
    if L - dx > 0.5:
        out.append((L - dx, W, H))
    if W - dy > 0.5 and dx > 0.5:
        out.append((dx, W - dy, H))
    if H - dz > 0.5 and dx > 0.5 and dy > 0.5:
        out.append((dx, dy, H - dz))
    return [o for o in out if o[0] > 0.5 and o[1] > 0.5 and o[2] > 0.5]


def load_plan(skus, box, payload):
    """贪心装柜：按单箱体积降序，每个 SKU 在剩余空间里枚举 6 朝向取最大。

    这是**可执行的近似方案，不是数学最优解**——真实 3D 装箱是 NP-hard。
    产出的是可核对的下限：按这个方案一定能装下这么多。
    """
    issues = []
    ready = []
    for s in skus:
        lm, wm, hm = to_cm(s)
        uw = unit_kg(s)
        if lm is None or s["pcs"] is None:
            continue
        ready.append({"rel": s["rel"], "name": s["name"], "dims": (lm, wm, hm),
                      "pcs": s["pcs"], "unit_kg": uw,
                      "vol": lm * wm * hm})
    ready.sort(key=lambda x: (-(x["vol"]), x["rel"]))

    free = [tuple(box)]
    placed = []
    total_vol_used = 0.0
    total_kg = 0.0
    weight_known = True

    for sk in ready:
        remain = sk["pcs"]
        while remain > 0 and free:
            bi, bn = -1, (0, None, 0, 0, 0)
            for i, sp in enumerate(free):
                r = best_fit(sp, sk["dims"], remain)
                if r[0] > bn[0]:
                    bi, bn = i, r
            if bn[0] <= 0:
                break
            n, d, nx, ny, nz = bn
            sp = free.pop(bi)
            # 层数必须按「本次实际要放的数量」反算，不能一律占满整层：
            # 只放 10 件时占掉 20×5=100 件的一整层，会虚增装载率、甚至超过要装的件数
            per_layer = nx * ny
            layers_z = nz if per_layer == 0 else min(nz, (n + per_layer - 1) // per_layer)
            take = min(per_layer * layers_z, n, remain)
            if take <= 0:
                break
            used = (d[0] * nx, d[1] * ny, d[2] * layers_z)
            for piece in split_space(sp, used):
                if len(free) < MAX_FREE:
                    free.append(piece)
            placed.append({"rel": sk["rel"], "name": sk["name"],
                           "dims": d, "nx": nx, "ny": ny, "nz": layers_z,
                           "n": take,
                           "space": sp})
            total_vol_used += sk["vol"] * take
            if sk["unit_kg"] is None:
                weight_known = False
            else:
                total_kg += sk["unit_kg"] * take
            remain -= take
            if per_layer == 0:
                break
        if remain > 0:
            issues.append((sk["rel"], WARN, "装不下，有余数", 0,
                           "要 %d 件，柜内只放得下 %d 件，剩 %d 件"
                           % (sk["pcs"], sk["pcs"] - remain, remain),
                           "加柜、改小包装，或改用更大箱型"))

    box_vol = box[0] * box[1] * box[2]
    vol_rate = total_vol_used / box_vol * 100 if box_vol > 0 else 0.0
    wt_rate = None
    if payload and weight_known:
        wt_rate = total_kg / payload * 100
        if total_kg > payload:
            issues.append(("全文", BLOCK, "超过箱型常见载重", 0,
                           "总重 %.0f kg > 常见载重 %.0f kg" % (total_kg, payload),
                           "减载、分柜，或跟货代确认实际限重（车轴限重常比箱型载重更紧）"))
    if vol_rate < 50 and vol_rate > 0:
        issues.append(("全文", INFO, "体积装载率偏低", 0,
                       "体积装载率 %.1f%%" % vol_rate,
                       "考虑改小箱型或与其他货拼柜；空跑的体积也是钱"))

    agg = {"box_vol": box_vol, "used_vol": total_vol_used, "vol_rate": vol_rate,
           "total_kg": total_kg if weight_known else None,
           "payload": payload, "wt_rate": wt_rate,
           "weight_known": weight_known}
    return placed, issues, agg


def audit(skus, box, payload):
    issues = []
    for s in skus:
        for f, label in (("length", "长"), ("width", "宽"), ("height", "高")):
            if s[f] is None:
                issues.append((s["rel"], BLOCK, "缺尺寸：%s" % label, 0,
                               s["_raw"].get(f) or "（未填写）",
                               "补上尺寸，否则算不出装柜数量"))
        if s["pcs"] is None:
            issues.append((s["rel"], BLOCK, "缺件数", 0,
                           s["_raw"].get("pcs") or "（未填写）", "补上要装的件数"))
        if s["dim_unit"] is None:
            issues.append((s["rel"], BLOCK, "尺寸单位未声明", 0,
                           "尺寸单位：%s" % (s.get("_raw", {}).get("dim_unit") or "（空）"),
                           "写 cm 或 in；不猜单位——猜错差 2.54 倍"))
        for f, label in (("length", "长"), ("width", "宽"), ("height", "高")):
            if s[f] is not None and s[f] <= 0:
                issues.append((s["rel"], BLOCK, "%s 不是正数" % label, 0,
                               "%s = %s" % (label, s[f]), "尺寸必须为正"))
        if s["pcs"] is not None and s["pcs"] <= 0:
            issues.append((s["rel"], BLOCK, "件数不是正数", 0,
                           "件数 = %s" % s["pcs"], "件数至少为 1"))
        if s["unit_weight"] is not None and s["unit_weight"] <= 0:
            issues.append((s["rel"], BLOCK, "单件重量不是正数", 0,
                           "单件重量 = %s" % s["unit_weight"], "重量必须为正"))
        if s["unit_weight"] is not None and s["wt_unit"] is None:
            issues.append((s["rel"], BLOCK, "重量单位未声明", 0,
                           "已给单件重量 %s 但没给重量单位" % s["unit_weight"],
                           "写 kg 或 lb；不猜单位"))

    dus = {s["dim_unit"] for s in skus if s["dim_unit"]}
    if len(dus) > 1:
        issues.append(("全文", BLOCK, "尺寸单位混用", 0,
                       "同批出现 %s" % "、".join(sorted(dus)),
                       "统一成 cm 或 in 再算；混用时尺寸没有意义"))

    placed, iss2, agg = load_plan(skus, box, payload)
    issues.extend(iss2)

    # 逐 SKU 汇总
    by = {}
    for p in placed:
        b = by.setdefault(p["rel"], {"rel": p["rel"], "name": p["name"],
                                     "n": 0, "dims": p["dims"], "plans": []})
        b["n"] += p["n"]
        b["plans"].append((p["nx"], p["ny"], p["nz"], p["space"]))
    rows = []
    for s in skus:
        b = by.get(s["rel"])
        lm, wm, hm = to_cm(s)
        n = b["n"] if b else 0
        rows.append({"rel": s["rel"], "name": s["name"],
                     "pcs": s["pcs"], "placed": n,
                     "left": (s["pcs"] - n) if s["pcs"] is not None else None,
                     "dims": (lm, wm, hm) if lm is not None else None,
                     "vol": (lm * wm * hm) if lm is not None else None})
    return rows, issues, agg, placed


def f2(x):
    return "—" if x is None else "%.2f" % x


def write_report(rows, issues, agg, placed, out_dir, root, box, cname, payload, skipped):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    md = os.path.join(out_dir, "集装箱装柜测算报告-%s.md" % stamp)
    js = os.path.join(out_dir, "集装箱装柜测算报告-%s.json" % stamp)
    nb = sum(1 for i in issues if i[1] == BLOCK)
    nw = sum(1 for i in issues if i[1] == WARN)
    ni = sum(1 for i in issues if i[1] == INFO)

    _cn = iter(["一", "二", "三", "四", "五", "六", "七", "八"])

    def h(t):
        return "## %s、%s" % (next(_cn), t)

    L = []
    L.append("# 集装箱装柜测算报告")
    L.append("")
    L.append("- 生成时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M"))
    L.append("- 输入：%s" % root)
    L.append("- 箱型：%s，内尺寸 %.0f×%.0f×%.0f cm（ISO 常见参考值，以箱东实际为准）"
             % (cname, box[0], box[1], box[2]))
    L.append("- 货物 %d 种，跳过 %d 份；问题：阻断 %d / 警告 %d / 提示 %d"
             % (len(rows), len(skipped), nb, nw, ni))
    L.append("")
    L.append(h("结论先行"))
    L.append("")
    tot_pcs = sum(r["pcs"] or 0 for r in rows)
    tot_in = sum(r["placed"] for r in rows)
    L.append("| 口径 | 数值 | 含义 |")
    L.append("|---|---:|---|")
    L.append("| 要装的件数 | %d | 全部货的件数合计 |" % tot_pcs)
    L.append("| **柜内放得下** | **%d** | 按下面摆放方案实装 |" % tot_in)
    L.append("| 未装下 | %d | 需要加柜或改包装 |" % (tot_pcs - tot_in))
    L.append("| 体积装载率 | %.1f%% | 已用体积 ÷ 柜内体积 |" % agg["vol_rate"])
    if agg["total_kg"] is not None:
        L.append("| 货物总重 | %.0f kg | 单件重量 × 件数 |" % agg["total_kg"])
        if agg["wt_rate"] is not None:
            L.append("| 载重利用率 | %.1f%% | 对常见载重 %.0f kg |"
                     % (agg["wt_rate"], payload))
    L.append("")
    L.append("> 本报告给的是**可核对的可行方案**，不是数学最优解——3D 装箱是 NP-hard。")
    L.append("> 按本方案一定装得下这些件数；实际装柜可能还能多塞，但不要拿它当承诺。")
    L.append("")
    L.append(h("逐货明细"))
    L.append("")
    L.append("| 品名 | 单件尺寸(cm) | 要装 | 装下 | 余数 | 单件体积(CBM) |")
    L.append("|---|---|---:|---:|---:|---:|")
    for r in rows:
        d = "%.1f×%.1f×%.1f" % r["dims"] if r["dims"] else "—"
        cbm = (r["vol"] / 1e6) if r["vol"] else None
        L.append("| %s | %s | %s | %s | %s | %s |"
                 % (r["name"], d, r["pcs"] if r["pcs"] is not None else "—",
                    r["placed"], r["left"] if r["left"] is not None else "—",
                    "%.4f" % cbm if cbm else "—"))
    L.append("")
    if placed:
        L.append(h("摆放方案"))
        L.append("")
        L.append("按单件体积从大到小依次装；每块给出在剩余空间里的排布。")
        L.append("")
        L.append("| # | 品名 | 朝向(cm) | 长×宽×高各放 | 本块件数 | 所在空间(cm) |")
        L.append("|---:|---|---|---:|---:|---|")
        for i, p in enumerate(placed, 1):
            # 末层不满时必须标出来：写「20×5×2」再写「120 件」是自相矛盾，
            # 逐行看产物的第一眼就会以为算错了
            per_layer = p["nx"] * p["ny"]
            full = per_layer * (p["nz"] - 1)
            last = p["n"] - full if p["nz"] else 0
            tail = ""
            if p["nz"] and per_layer and 0 < last < per_layer:
                tail = "（末层 %d 件）" % last
            L.append("| %d | %s | %.1f×%.1f×%.1f | %d×%d×%d | %d%s | %.0f×%.0f×%.0f |"
                     % (i, p["name"], p["dims"][0], p["dims"][1], p["dims"][2],
                        p["nx"], p["ny"], p["nz"], p["n"], tail,
                        p["space"][0], p["space"][1], p["space"][2]))
        L.append("")
    L.append(h("问题清单"))
    L.append("")
    if not issues:
        L.append("无。")
    else:
        for scope, lvl, cat, line, snip, fix in issues:
            L.append("- **[%s] %s**（%s）：%s → %s" % (lvl, cat, scope, snip, fix))
    L.append("")
    if skipped:
        L.append(h("跳过清单"))
        L.append("")
        for s, why in skipped:
            L.append("- %s：%s" % (s, why))
        L.append("")
    L.append(h("扫描范围与漏检边界"))
    L.append("")
    L.append("- **不报价、不排船期、不推荐箱东、不算运费**——本工具只算装得下多少")
    L.append("- 箱型内尺寸与载重是 ISO 常见参考值，各箱东略有差异；"
             "可用 --spec 与 --max-payload 覆盖")
    L.append("- 摆放方案是可行解不是最优解；真实装载还受堆叠限制、重不压轻、")
    L.append("  托盘/缠膜、货物能否侧放（如向上箭头标识）影响，本工具一律不考虑")
    L.append("- 单件重量不填就不做超重判定，不会假装算出来")
    L.append("- 车轴限重、目的港限重通常比箱型载重更紧，需另行确认")
    L.append("")
    L.append("**本报告 0 问题 ≠ 这柜一定能装**，只代表上面的检查项没命中。")

    io.open(md, "w", encoding="utf-8").write("\n".join(L) + "\n")
    obj = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "input": root, "container": cname,
        "inner_cm": list(box), "payload_kg": payload,
        "counts": {"block": nb, "warn": nw, "info": ni,
                   "skus": len(rows), "skipped": len(skipped)},
        "aggregate": {"box_vol": agg["box_vol"], "used_vol": agg["used_vol"],
                      "vol_rate": agg["vol_rate"], "total_kg": agg["total_kg"],
                      "wt_rate": agg["wt_rate"],
                      "pcs_total": tot_pcs, "pcs_placed": tot_in},
        "rows": [{"rel": r["rel"], "name": r["name"], "pcs": r["pcs"],
                  "placed": r["placed"], "left": r["left"],
                  "dims": list(r["dims"]) if r["dims"] else None,
                  "vol": r["vol"]} for r in rows],
        "issues": [{"scope": a, "level": b, "cat": c, "line": d,
                    "snippet": e, "fix": f} for a, b, c, d, e, f in issues],
    }
    io.open(js, "w", encoding="utf-8").write(
        json.dumps(obj, ensure_ascii=False, indent=2))
    return md, js, (nb, nw, ni)


DEMO = {
    "sku-a.txt": """Name: 主机箱
Length: 60
Width: 40
Height: 40
Dim Unit: cm
Unit Weight: 18
Weight Unit: kg
Pcs: 120
""",
    "sku-b.txt": """Name: 配件箱
Length: 40
Width: 30
Height: 30
Dim Unit: cm
Unit Weight: 6
Weight Unit: kg
Pcs: 300
""",
}


def run(root, out_dir, box, cname, payload):
    files = []
    root_abs = os.path.abspath(root)
    out_abs = os.path.abspath(out_dir) if out_dir else None
    # 双保险之二：输出目录整体排除。
    # 但输出目录 == 输入目录时不能整体排（会把输入一起排掉），
    # 此时只靠文件名规则（双保险之一）兜住。
    skip_whole_out = bool(out_abs) and out_abs != root_abs
    if os.path.isfile(root):
        if not is_own_report(os.path.basename(root)):
            files = [root]
    else:
        for dp, dns, fns in os.walk(root):
            dns[:] = [x for x in dns if x not in SKIP_DIRS]
            if skip_whole_out and os.path.abspath(dp) == out_abs:
                dns[:] = []
                fns[:] = []
                continue
            for fn in fns:
                if is_own_report(fn):      # 双保险之一：自身产物永不当输入
                    continue
                files.append(os.path.join(dp, fn))
    files.sort()
    skus, skipped = [], []
    for p in files:
        rel = os.path.relpath(p, root) if os.path.isdir(root) else os.path.basename(p)
        try:
            kv, rel2 = parse_sku(p, rel)
            skus.append(build_sku(kv, rel2))
        except ValueError as e:
            skipped.append((rel, str(e)))
        except Exception as e:          # 单条坏数据不得打断整批
            skipped.append((rel, "%s: %s" % (type(e).__name__, e)))
    global _last_n_scanned, _last_n_skipped
    _last_n_scanned = len(skus)
    _last_n_skipped = len(skipped)
    usable = [s for s in skus if to_cm(s)[0] is not None and s["pcs"]]
    if not usable:
        sys.stderr.write("[错误] 没有可测算的货物规格（共跳过 %d 个）\n" % len(skipped))
        for s, why in skipped:
            sys.stderr.write("   - %s：%s\n" % (s, why))
        return EXIT_DATA
    rows, issues, agg, placed = audit(skus, box, payload)
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        sys.stderr.write("[错误] 输出目录不可写：%s\n" % e)
        return EXIT_OUT
    try:
        md, js, (nb, nw, ni) = write_report(
            rows, issues, agg, placed, out_dir, root, box, cname, payload, skipped)
    except OSError as e:
        sys.stderr.write("[错误] 报告写入失败：%s\n" % e)
        return EXIT_OUT
    global _last_block_count
    _last_block_count = nb
    print("货物 %d 种（跳过 %d），问题：阻断 %d / 警告 %d / 提示 %d"
          % (len(rows), len(skipped), nb, nw, ni))
    print("已出报告：%s" % md)
    return EXIT_OK


def cmd_demo(out_dir, box, cname, payload):
    d = os.path.join(out_dir, "_demo_货")
    os.makedirs(d, exist_ok=True)
    for fn, c in DEMO.items():
        io.open(os.path.join(d, fn), "w", encoding="utf-8").write(c)
    return run(d, out_dir, box, cname, payload)


def cmd_selftest():
    checks = []

    def ck(n, c, e=""):
        checks.append((n, bool(c), e))

    ck("编码兜底 utf-8-sig 第一", ("utf-8-sig", "utf-8", "gbk", "utf-16")[0] == "utf-8-sig")
    ck("映射长", key_to_field("Length", FIELD_ALIASES) == "length")
    ck("映射件数", key_to_field("Pcs", FIELD_ALIASES) == "pcs")
    ck("映射单件重量", key_to_field("单件重量", FIELD_ALIASES) == "unit_weight")
    ck("认不出返回 None", key_to_field("客户信用等级", FIELD_ALIASES) is None)
    ck("尺寸单位 cm", detect_dim_unit("厘米") == "cm")
    ck("尺寸单位 in", detect_dim_unit("inch") == "in")
    ck("重量单位 lb", detect_wt_unit("磅") == "lb")
    ck("单位认不出返回 None", detect_dim_unit("米") is None)

    box = (1203.0, 234.0, 269.0)        # 40HQ

    _seq = [0]

    def mk(l, w, h, pcs, uw=None, du="cm", wu="kg"):
        # rel 必须唯一：多 SKU 用同一 rel 会在 by{} 里被合并成一条，
        # 断言就会去查一个根本不存在的汇总值（测试假通过）
        _seq[0] += 1
        rel = "sku-%d.txt" % _seq[0]
        return build_sku({"length": l, "width": w, "height": h, "dim_unit": du,
                          "unit_weight": uw, "weight_unit": wu, "pcs": pcs,
                          "name": rel}, rel)

    # 单 SKU 手算：1203/60=20, 234/40=5, 269/40=6 → 20*5*6=600
    s1 = mk("60", "40", "40", "100000")
    r1, i1, a1, p1 = audit([s1], box, 26500)
    ck("单 SKU 装满 600 件", r1[0]["placed"] == 600, str(r1[0]["placed"]))
    ck("件数超容量时报余数", any("装不下" in x[2] for x in i1), str(i1[:2]))

    # 件数少于容量：全部装下，无余数
    s2 = mk("60", "40", "40", "10")
    r2, i2, a2, p2 = audit([s2], box, 26500)
    ck("件数少时全装下", r2[0]["placed"] == 10, str(r2[0]["placed"]))
    ck("件数少时不报余数", not any("装不下" in x[2] for x in i2))
    # 只放 10 件却按整层占满 100 件的位置，会虚增装载率甚至超过要装的件数。
    # 这条断言必须能真失败：改回「take = nx*ny*layers_z」立刻红。
    ck("件数少于容量时不多装", sum(p["n"] for p in p2) == 10,
       str([p["n"] for p in p2]))
    ck("每块件数不超过该排布容量",
       all(1 <= p["n"] <= p["nx"] * p["ny"] * p["nz"] for p in p1),
       str([(p["n"], p["nx"], p["ny"], p["nz"]) for p in p1]))

    # 单位换算：60cm ≈ 23.62in，按 in 给尺寸结果必须一致
    s3 = build_sku({"length": "23.622", "width": "15.748", "height": "15.748",
                    "dim_unit": "in", "pcs": "100000", "name": "t"}, "t.txt")
    r3, _i3, _a3, _p3 = audit([s3], box, 26500)
    ck("英寸与厘米结果一致", abs(r3[0]["placed"] - 600) <= 6, str(r3[0]["placed"]))

    # 超重必须阻断
    s4 = mk("60", "40", "40", "600", uw="100")
    r4, i4, a4, _p4 = audit([s4], box, 26500)
    ck("超重判阻断", any(x[1] == BLOCK and "载重" in x[2] for x in i4))
    ck("超重时给出总重", "60000" in " ".join(x[4] for x in i4))

    # 缺字段必须阻断且不当 0
    s5 = build_sku({"length": "60", "width": "40", "dim_unit": "cm",
                    "pcs": "10", "name": "t"}, "t.txt")
    r5, i5, _a5, _p5 = audit([s5], box, 26500)
    ck("缺高判阻断", any("缺尺寸：高" in x[2] for x in i5))
    ck("缺项不静默成 0", not any("0.00" in x[4] for x in i5))

    # 给了重量没给单位 → 阻断，不是悄悄按 kg 算
    s6 = build_sku({"length": "60", "width": "40", "height": "40", "dim_unit": "cm",
                    "unit_weight": "18", "pcs": "10", "name": "t"}, "t.txt")
    r6, i6, _a6, _p6 = audit([s6], box, 26500)
    ck("有重量无单位判阻断",
       any(x[1] == BLOCK and "重量单位未声明" in x[2] for x in i6))

    # 单位混用 → 阻断
    s7 = build_sku({"length": "24", "width": "16", "height": "16", "dim_unit": "in",
                    "pcs": "10", "name": "t"}, "t2.txt")
    r7, i7, _a7, _p7 = audit([s1, s7], box, 26500)
    ck("尺寸单位混用判阻断",
       any(x[1] == BLOCK and "混用" in x[2] for x in i7))

    # 体积装载率必须在 0~100 之间
    ck("装载率区间合理", 0 <= a1["vol_rate"] <= 100, str(a1["vol_rate"]))
    ck("装载率非空柜为正", a1["vol_rate"] > 0)

    # 问题项结构不变式
    ck("issues 统一 6 元组", all(len(x) == 6 for x in i7), "")
    ck("级别取值封闭", all(x[1] in (BLOCK, WARN, INFO) for x in i7))

    # 多 SKU：体积大的先装
    a_sku = mk("60", "40", "40", "600")
    b_sku = mk("40", "30", "30", "200")
    ra, ia, aa, pa = audit([a_sku, b_sku], box, 26500)
    ck("多 SKU 均有产出", len(ra) == 2 and all(r["placed"] > 0 for r in ra),
       str([(r["name"], r["placed"]) for r in ra]))
    ck("装柜件数不超过柜容上限",
       sum(r["placed"] * (r["vol"] or 0) for r in ra) <= aa["box_vol"] + 1,
       "")

    # 端到端：demo 能跑通并出两个产物
    tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_st_cl")
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        os.makedirs(tmp, exist_ok=True)
        rc = cmd_demo(tmp, box, "40HQ", 26500)
        ck("demo 退出码 0", rc == EXIT_OK, str(rc))
        mds = [f for f in os.listdir(tmp)
               if f.startswith("集装箱装柜测算报告") and f.endswith(".md")]
        jss = [f for f in os.listdir(tmp)
               if f.startswith("集装箱装柜测算报告") and f.endswith(".json")]
        ck("产出 md", bool(mds))
        ck("产出 json", bool(jss))
        if mds:
            src = io.open(os.path.join(tmp, mds[0]), encoding="utf-8").read()
            ck("产物无 U+FFFD", "\ufffd" not in src)
            ck("产物无 % 转义残留", "%%" not in src,
               str([x for x in src.splitlines() if "%%" in x][:2]))
            heads = [ln for ln in src.splitlines() if ln.startswith("## ")]
            cn = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6}
            seq = [cn.get(x.replace("## ", "").split("、")[0]) for x in heads]
            ck("章节编号连续", seq == list(range(1, len(seq) + 1)),
               "%s | %s" % (seq, heads))
            ck("报告声明不是最优解", "最优解" in src)
        if jss:
            o = json.load(io.open(os.path.join(tmp, jss[0]), encoding="utf-8"))
            ck("json 可解析且含 aggregate", "aggregate" in o)
            ck("json issues 字段固定",
               all(set(x.keys()) == {"scope", "level", "cat", "line", "snippet", "fix"}
                   for x in o["issues"]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 参数校验与退出码不得因 --demo 分支而绕过
    tmp2 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_st_cl2")
    shutil.rmtree(tmp2, ignore_errors=True)
    try:
        os.makedirs(tmp2, exist_ok=True)
        ck("demo 缺 --out 报错",
           _main(["--demo", "--container", "40HQ"]) == EXIT_DATA)
        ck("demo 缺 --container 报错",
           _main(["--demo", "--out", tmp2]) == EXIT_DATA)
        ck("未知箱型报错",
           _main(["--demo", "--container", "99XX", "--out", tmp2]) == EXIT_DATA)
        ck("--demo 与 --path 互斥",
           _main(["--demo", "--path", tmp2, "--container", "40HQ",
                  "--out", tmp2]) == EXIT_DATA)
        ck("demo+fail-on-block 可返回 2 或 0",
           _main(["--demo", "--container", "40HQ", "--out", tmp2,
                  "--fail-on-block"]) in (EXIT_OK, EXIT_DATA))
        ck("demo 不带 fail-on-block 返回 0",
           _main(["--demo", "--container", "40HQ", "--out", tmp2]) == EXIT_OK)
    finally:
        shutil.rmtree(tmp2, ignore_errors=True)

    # 自污染（重入安全）：--out 与 --path 同目录时，第二轮不得把上一轮报告当货规
    tmp4 = tempfile.mkdtemp(prefix="_st_cl4_")
    try:
        d4 = os.path.join(tmp4, "in")
        os.makedirs(d4, exist_ok=True)
        for i in range(1, 4):
            io.open(os.path.join(d4, "s%02d.txt" % i), "w", encoding="utf-8").write(
                "Name: S-%02d\nLength: %d\nWidth: 40\nHeight: 40\nDim Unit: cm\n"
                "Unit Weight: 12\nWeight Unit: kg\nPcs: 100\n" % (i, 50 + i))
        rc4a = run(d4, d4, CONTAINERS["40HQ"]["inner"], "40HQ", CONTAINERS["40HQ"]["payload"])   # 输出目录 == 输入目录
        mds4 = [f for f in os.listdir(d4)
                if f.startswith(REPORT_PREFIX) and f.endswith(".md")]
        ck("同目录首轮出报告", rc4a == EXIT_OK and bool(mds4), str(rc4a))
        run(d4, d4, CONTAINERS["40HQ"]["inner"], "40HQ", CONTAINERS["40HQ"]["payload"])           # 第二轮：目录里已有报告
        # 被污染时报告产物是「跳过」而不是变成货物，
        # 所以必须断言 skipped —— 只断言种类数的话这条会假通过
        ck("自污染：同目录重跑仍 3 种且 0 跳过",
           _last_n_scanned == 3 and _last_n_skipped == 0,
           "种 %s / 跳过 %s" % (_last_n_scanned, _last_n_skipped))
        d5 = os.path.join(tmp4, "in2")
        os.makedirs(d5, exist_ok=True)
        io.open(os.path.join(d5, "a.txt"), "w", encoding="utf-8").write(
            "Name: A-01\nLength: 60\nWidth: 40\nHeight: 40\nDim Unit: cm\n"
            "Unit Weight: 18\nWeight Unit: kg\nPcs: 120\n")
        rc5 = run(d5, os.path.join(d5, "out"), CONTAINERS["40HQ"]["inner"], "40HQ", CONTAINERS["40HQ"]["payload"])
        ck("子目录排除不误伤输入",
           rc5 == EXIT_OK and _last_n_scanned == 1 and _last_n_skipped == 0,
           "rc=%s 种 %s / 跳过 %s" % (rc5, _last_n_scanned, _last_n_skipped))
    finally:
        shutil.rmtree(tmp4, ignore_errors=True)

    ok = sum(1 for _n, c, _e in checks if c)
    for n, c, e in checks:
        if not c:
            sys.stderr.write("[失败] %s  %s\n" % (n, e))
    print("selftest %d/%d 通过" % (ok, len(checks)))
    return EXIT_OK if ok == len(checks) else EXIT_DATA


_last_block_count = 0
_last_n_scanned = -1
_last_n_skipped = -1


def _main(argv=None):
    global _last_block_count
    _last_block_count = 0
    ap = argparse.ArgumentParser(
        prog="container_load.py",
        description="集装箱装柜测算（一柜能装多少箱 / 装载率 / 超重 / 余数）")
    ap.add_argument("--demo", action="store_true", help="生成示例货规并出报告")
    ap.add_argument("--path", help="货规文件或目录（一货一文件）")
    ap.add_argument("--out", help="输出目录（必填）")
    ap.add_argument("--container", help="箱型：%s" % "/".join(sorted(CONTAINERS)))
    ap.add_argument("--spec", help="自定义内尺寸 cm，如 1203,234,269（覆盖箱型）")
    ap.add_argument("--max-payload", help="覆盖箱型常见载重（kg）")
    ap.add_argument("--fail-on-block", action="store_true", help="有阻断时退出码 2")
    ap.add_argument("--selftest", action="store_true", help="自检")
    args = ap.parse_args(argv)

    if args.selftest:
        return cmd_selftest()

    if args.demo and args.path:
        sys.stderr.write("[错误] --demo 与 --path 不能同时使用（会静默丢一个）\n")
        return EXIT_DATA
    if not args.demo and not args.path:
        sys.stderr.write("[错误] 需要 --path 或 --demo\n")
        return EXIT_DATA
    if not args.out:
        sys.stderr.write("[错误] 需要 --out（输出目录）\n")
        return EXIT_DATA

    # 箱型校验前置到分支之前：--demo 走的是同一套装柜逻辑，不能绕过
    if not args.container:
        sys.stderr.write("[错误] 需要 --container（箱型）。可选项：%s\n"
                         % "/".join(sorted(CONTAINERS)))
        return EXIT_DATA
    cname = args.container.strip().upper()
    if cname not in CONTAINERS:
        sys.stderr.write("[错误] 未知箱型 %s。可选项：%s\n"
                         % (args.container, "/".join(sorted(CONTAINERS))))
        return EXIT_DATA
    box = list(CONTAINERS[cname]["inner"])
    payload = CONTAINERS[cname]["payload"]
    if args.spec:
        try:
            parts = [float(x) for x in re.split(r"[,x×\s]+", args.spec.strip()) if x]
        except ValueError:
            parts = []
        if len(parts) != 3 or any(p <= 0 for p in parts):
            sys.stderr.write("[错误] --spec 需要三个正数（cm），如 1203,234,269：%s\n"
                             % args.spec)
            return EXIT_DATA
        box = parts
    if args.max_payload is not None:
        try:
            pl = float(args.max_payload)
        except (TypeError, ValueError):
            sys.stderr.write("[错误] --max-payload 必须是数字：%s\n" % args.max_payload)
            return EXIT_DATA
        if pl <= 0:
            sys.stderr.write("[错误] --max-payload 必须为正数：%s\n" % args.max_payload)
            return EXIT_DATA
        payload = pl

    try:
        os.makedirs(args.out, exist_ok=True)
    except OSError as e:
        sys.stderr.write("[错误] 输出目录不可写：%s\n" % e)
        return EXIT_OUT

    if args.demo:
        rc = cmd_demo(args.out, tuple(box), cname, payload)
    else:
        if not os.path.exists(args.path):
            sys.stderr.write("[错误] 路径不存在：%s\n" % args.path)
            return EXIT_DATA
        rc = run(args.path, args.out, tuple(box), cname, payload)

    # 有阻断时的退出码必须对所有入口一致，包括 --demo
    if rc == EXIT_OK and args.fail_on_block:
        return EXIT_DATA if _last_block_count else EXIT_OK
    return rc


def main(argv=None):
    try:
        return _main(argv)
    except SystemExit:
        raise
    except Exception as e:
        sys.stderr.write("[错误] 未预期异常：%s: %s\n" % (type(e).__name__, e))
        return EXIT_DATA


if __name__ == "__main__":
    sys.exit(main())
