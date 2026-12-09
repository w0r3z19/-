# 外贸装柜工作台（trade-workbench）

件重尺 → 装柜测算 → 单证，一套数据跑通。
本仓库根目录即技能包（含 SKILL.md），可直接用豆包「技能 → 通过 URL 创建」导入。

## 目录

| 路径 | 内容 |
|---|---|
| `SKILL.md` | 技能定义：触发词、数据口径、调用顺序、阈值 |
| `scripts/` | pack.py 一站式入口、container_load.py 几何引擎、出单与出图 |
| `references/` | 数据口径、装载规则、单据模板、Incoterms 2020、报价 |
| `assets/` | workbench.html 离线工作台（单文件，双击可用）、示例订单 |
| `server/` | MCP 服务端（对外工具：list_containers / calc_measurement / calc_container / gen_packing_list） |

## 三条调用路径

1. MCP 连接器（推荐，服务端统一升级）
2. 本地脚本（离线兜底）
3. workbench.html（人工核对 3D 摆位）

## 阈值

长料余量 20cm、载重警戒 97%、门框余量 2cm。

MIT License
