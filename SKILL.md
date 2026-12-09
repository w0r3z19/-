---
name: trade-workbench
slug: trade-workbench
displayName: 外贸装柜工作台（件重尺 · 装柜测算 · 单证）
version: 2.0.0
summary: 一套数据跑完「件重尺 → 装柜测算 → 补充校验 → 装柜方案/单据」，含离线单页工作台与 JSON→PDF 出单流水线。
license: MIT
category: business-ops
tags: [外贸, 装柜, 装箱, 件重尺, 集装箱, 装箱单, PI, CBM, 20GP, 40HQ, incoterms]
description: 外贸装柜与单证一体化工作台。触发词：装柜、装箱、装柜测算、一柜能装多少、装载率、CBM、件重尺、体积重、20GP、40GP、40HQ、45HQ、拼柜、整托、装箱单、Packing List、形式发票、PI、CI、报关单、Incoterms。
---

# 外贸装柜工作台

一个技能包，三件事：**件重尺**（根/件 → 箱 → 捆/托）、**装柜**（几何 + 限重 + 现场规则）、**单证**（PI/CI/PL/SC/报关）。

数据只有一份：`order.json`。装柜和单证读同一个文件，不重复录入。

## 怎么调用（两条路，优先第一条）

豆包里「插件 = 连接器 + 技能」：连接器负责把工具接进来，技能负责口径和判断。两条路结果一致，能走远程就别在本地跑。

| 顺序 | 条件 | 怎么走 |
|---|---|---|
| 1 | 已启用「外贸装柜」连接器 | 直接调它的四个工具：`list_containers`、`calc_measurement`、`calc_container`、`gen_packing_list` |
| 2 | 没有连接器 / 调用失败 | 跑本技能自带的脚本（下一节） |

用连接器时，`items` 每条代表一个装载单元（外箱 / 整捆 / 整托）：

```json
{"name":"C型钢6米捆","qty":2400,"pcs_per_ctn":50,"ctn_l":600,"ctn_w":20.5,"ctn_h":41,"gross_weight":11,"net_weight":10.8}
```

回答时必须把这几个数报出来，不要只说"装得下"：

- 件数 / 箱数 / CBM / 总毛重
- 体积装载率、载重利用率
- **本地校验的警告**（余量不足、载重贴线、过不了柜门）——这几条是结论里最值钱的部分

## 三条入口，按场景选

| 场景 | 用什么 | 命令 |
|---|---|---|
| 想边调边看 3D 逐层动画 | `assets/workbench.html` | 双击打开，点「载入示例」 |
| 想一条命令出全套结果 | `scripts/pack.py` | 见下 |
| 只要几何测算，不要单证 | `scripts/container_load.py` | `--path 货 --container 40GP --out out` |
| 只要出单 | `scripts/render_docs.py` | `order.json --types PI CI PL` |

### 一站式：pack.py

```powershell
python scripts\pack.py order.json --container 40GP
python scripts\pack.py order.json --container 45HQ --payload 26000 --pdf
python scripts\pack.py order.json --container 40GP --spec 1203,234,269
```

它依次做四件事：

1. 把订单行换算成箱级货规（箱数、单箱毛重、CBM），先打印一张件重尺表；
2. 调 `container_load.py` 出装柜测算报告（md + JSON，带逐块摆放方案）；
3. 追加**本地补充校验**：长料余量、柜门截面、载重贴线（这三条测算引擎不管，但现场会翻车）；
4. `--pdf` 时再调 `render_loading.py` 出带图的装柜方案 PDF。

## 数据口径（最容易错的地方）

| 字段 | 口径 | 例 |
|---|---|---|
| `items[].qty` | 件数 PCS，**不是箱数** | 2400 根 |
| `pcs_per_ctn` | 每箱/每捆件数 | 50 |
| `gross_weight` / `net_weight` | **单件**毛重/净重 kg | 11 / 10.8 |
| `ctn_l/w/h` | **外箱（或捆）**尺寸 cm | 600 / 20.5 / 41 |

换算链（pack.py 已内置）：

- 箱数 = `ceil(qty ÷ pcs_per_ctn)`
- 单箱毛重 = `gross_weight × pcs_per_ctn`
- 单箱体积 CBM = `L×W×H ÷ 1,000,000`（cm）
- 计费吨（LCL）= `max(重量吨, 体积吨)`，1 CBM 按 1 吨

> 长料、型材、钢卷这类：一捆就是一个"箱"，`pcs_per_ctn` 填每捆根数，`ctn_l/w/h` 填整捆外形。

## 柜型与阈值

内尺寸 / 常见载重为 ISO 参考值，各箱东有差异，可用 `--spec`、`--payload` 覆盖。

| 柜型 | 内尺寸 cm | 载重 kg | 门宽×门高 cm |
|---|---|---|---|
| 20GP | 589×234×238 | 28000 | 234×228 |
| 40GP | 1203×234×238 | 26700 | 234×228 |
| 40HQ | 1203×234×269 | 26500 | 234×258 |
| 45HQ | 1355×234×269 | 27600 | 234×258 |

本地校验阈值（在 `pack.py` 顶部改）：

- `LENGTH_CLEAR_CM = 20`：多排装长料，柜内长必须留 20cm 操作余量。**6m 货排两段进 40 尺只剩 3cm，会被拦下并建议 45HQ。**
- `WEIGHT_WARN_RATE = 97`：载重利用率到 97% 就告警。柜限重之外还有目的国公路限重（通常 24–26t），下单前确认。
- `DOOR_CLEAR_CM = 2`：截面过门框的最小余量。

## 校验红线

出单或下单前逐项过：

- [ ] 净重 ≤ 毛重（反了清关必被质疑）
- [ ] 每种货都有 `pcs_per_ctn`，否则算不出箱数
- [ ] 单件最长边 ≤ 柜内长；截面 ≤ 柜门
- [ ] 多排长料留足余量，别只看"理论上能排几件"
- [ ] 载重利用率 ≤ 90%，且 ≤ 目的国路运限重
- [ ] 有价格的单据总额 > 0，金额大小写一致
- [ ] 合同有买方地址；PI/CI 有银行账号与 SWIFT
- [ ] HS 至少 6 位，中国出口申报通常 10 位
- [ ] 唛头已填（留空会印 N/M，工厂可能按无唛生产）

## 相对原技能做的三处改动

这个包由两个 SkillHub 技能合并而来，改了三处，都是为了"同一批货不能有两个答案"：

1. **限重表统一**：`render_loading.py` 原来 40GP 按 26000kg 算，`container_load.py` 按 26700kg，同一批 26.4 吨的货一个说 1 柜一个说 2 柜。现统一为 ISO 参考值。
2. **柜数双口径披露**：出单时打印 `1 (brim 100%) / 2 (safe 85% cube, 90% payload)`，把"理论装得下"和"敢不敢这么装"分开说。
3. **新增 `pack.py` 与余量规则**：补上测算引擎不覆盖的长料余量、门框截面、载重贴线三条现场规则，并把件重尺换算固化下来。

## 文件

```
SKILL.md
assets/workbench.html        单文件工作台：装柜计算 + 八种单据，离线可用
assets/demo-shipment.json    完整示例订单，改它最快
scripts/pack.py              一站式：件重尺 → 测算 → 补充校验 → PDF
scripts/container_load.py    装柜几何引擎（46 项自检：--selftest）
scripts/render_docs.py       order.json → PI/CI/PL/SC 报关单 PDF
scripts/render_loading.py    order.json → 装柜方案 PDF
references/shipment-schema.md  JSON 全字段
references/loading.md         柜型参数与排布算法说明
references/documents.md       七种单据必填项与退单雷区
references/incoterms-2020.md  十一个贸易术语的费用/风险划分
references/pricing.md         含税采购价 → 退税 → 费用分摊 → 报价
```

## 常见问题

- **报告说装得下，但现场装不进**：先看补充校验有没有"余量不足"。理论排布只算几何，不算叉车操作空间和垫木厚度。
- **两个数字对不上**：以 `containers: X (brim)` 为几何结论，以 `(safe)` 为下单建议。贴线方案不要拿去承诺客户。
- **20GP 装 6m 货返回 0 件**：这是对的，20GP 内长 589cm。要么 45HQ，要么改 3m 定尺。
- **PDF 空白**：多为找不到 Chrome，`--chrome` 指定路径。
- **改工作台**：`assets/workbench.html` 是生成物，改它之前先确认没有构建源码在别处。