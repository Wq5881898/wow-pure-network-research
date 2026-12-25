# `WoW自动化预研`（1–60 法师 / 3D 寻路跑图）结构化经验提炼库

> **来源项目**：`C:\APP\opencode\project\WoW自动化预研`（严格只读引用）  
> **扫描日期**：2026-12-26（已读文件账本见 [scanned_files.json](scanned_files.json)）

---

## 一、3D 寻路、跑图与室内导航经验（高优先级复用）

| 编号 | 核心规则 / 避坑经验 | 来源 | 纯网络适配要点 |
|---|---|---|---|
| **NAV-01** | **三大路线分层（严禁一套算法通吃）**：<br>• `L1 indoor_route`：室内/螺旋塔/传送门（禁抽稀、禁侧移、`arrival_radius <= 1.65 yd`、`max_retries <= 2`）<br>• `L2 manual_3d_route`：练级闭环与高危地形（显式 `edges` 线性化、单向无折返、配 `escape_paths`）<br>• `L3 detour_3d`：城际/室外赶路与脱困（沿铺装大路锚点分段衔接，禁长距离直线切角） | `docs/客户端3D路线规划方法论与复用手册_2026-12-26.md` §2、`docs/用户硬规则与代码映射清册.md` `HR-020` | 直接适用于纯网络跨区跑图、进出旅店训练师与塔楼路线规划；已落地至 `scripts/agent_wow_route_guard.py`（`ZGate`/`IndoorRouteSpec`）。 |
| **NAV-02** | **离线 4 项硬验算准入红线**：<br>1. 双向坡度 `<= 44.0°`（AC `.mmap` 常把 `52°–59°` 陡崖标为可行走，但 3.3.5a 客户端约 `50°` 开始打滑）<br>2. `.vmap` 障碍 **0 命中**（须精确计算 2D 线段到圆心距离，禁只采样端点）<br>3. 非 `portal_edge` 相邻步长无异常 Z 阶跃<br>4. `route.map_id == zone_map_id(zone_hash)`（严禁错报/默认 `map_id=0`，如 `tanaris_46_50_user_new_v1.json` 曾误写 `map_id=0`） | 同上 §3 Step 4、§5、`nav3d.py`、`HR-003`、`HR-016` | 已在 `scripts/agent_wow_route_guard.py::validate_route_polyline` 中固化 4 项硬准入 + `closed_doors` 联动校验。 |
| **NAV-03** | **简化（RDP）后必须复检最终执行折线**：曾离线复现原始路径零命中障碍，但经 RDP 简化拉直后切入障碍圆心仍报 `exclusion_hits=0`。保留必保点（起终点、转折点、`\|ΔZ\| >= 2.5 yd` 高差点），并对**最终输出折线**重跑坡度+障碍校验，失败则退回未简化安全折线或拒执行。 | `docs/客户端3D导航项目审阅_2026-12-19.md`、`nav3d.py::_execution_path` | 已在 `scripts/agent_wow_route_guard.py::simplify_and_verify_polyline` 中实现垂向特征保留 + 终稿复检失败回退。 |
| **NAV-04** | **上下楼 U/L 型平台禁抽稀 + 防多层楼面错吸（Floor Continuity）**：<br>• 室内楼梯强制 `no_simplify=true`、`detour_strafe=false`<br>• U/L 型半层平台必须显式拆角（下段→平台入角→横向走平台→上段），严禁跨天井斜切<br>• 每段中点必核支撑（`gap <= 1.0 yd`）<br>• 高楼层 `estimate_ground_z` 易误吸到一楼地板（或一楼误吸二楼阳台），必须加**楼层单调连续性校验** | `docs/客户端3D路线规划方法论与复用手册_2026-12-26.md` §5.5、`HR-018`、`HR-020` | 我们 `vmap_query` 已修复单组 M2 盲区；`validate_route_polyline(..., max_z_step_yd=...)` 与 `resolve_indoor_step_constraints` 提供非传送门楼层断层与楼梯约束守卫。 |
| **NAV-05** | **单向传送门显式声明 `PortalEdge`**：如暴风城巫师圣殿 `20 -> 21`（`Z: 148.6 -> 29.6`）必须声明 `bidirectional=False` 并交由专用传送逻辑处理，严禁按 XY 直线行走或逆向穿越（报 `portal_one_way_blocked`）。 | `docs/客户端窄坡分段导航方案.md`、`narrow_route.py`、`HR-020` | 纯网络遇到副本门/圣殿传送门时配合 `M-05 (0x03F/0x03E -> 0x0DC)` 显式建边，已落地 `PortalEdge` 与 `check_portal_transition`。 |
| **NAV-06** | **高海拔地图 `z_hints` 必须覆盖 `550..800 yd`**：如冬泉谷（`Z ≈ 676–705 yd`），低海拔默认探针会返回 `None`；调用时优先前置已知 `start_z`，且严禁把快速模式的临时 miss 写入永久缓存。 | `docs/客户端3D路线规划方法论与复用手册_2026-12-26.md` §5 | 纯网络 `.map`/`vmap` 高原寻路与导航网格查询均适用。 |
| **NAV-07** | **共享 3D 路线库（`:8817` `patrol-draft/v1`）避坑**：<br>• 查询接口为 `/route-library?<map>`（非 `?map=<map>`），内网必设 `bypass_proxy=True`<br>• 默认 `overwrite=False`（冲突报 HTTP 409）<br>• 人工编辑器删插点后 `waypoints` 物理顺序 ≠ 行进顺序，**必须按 `edges` 线性化** | 同上 §3 Step 5–6、§5、`route_library.py`、`HR-016` | 已在 `scripts/agent_wow_route_guard.py::linearize_draft_edges` 实现有向/无向简单路/环线性化与分叉/断链拒绝。 |
| **NAV-08** | **窄坡/桥头三层大绕道（Layer 3 反向拉出）**：普通小角度侧移在桥栏/深沟易左右乒乓卡死；桥面/窄廊用中心线前瞻投影，深沟用 `150°` 反向拉出 + 垂直大侧移脱困。 | `docs/cross-project-kb/client_to_pure_network_shared.md` `CL-05`、`北荆棘谷复盘_2026-12-13.md` | 纯网络野外脱困可直接复用，配合新转正的 `B-03` `strafe_step`/`backpedal_step` 生产 RPC。 |
| **NAV-09** | **禁用手估 `WorldMapArea.dbc` 边界与跨幅面归一化半径**：北荆棘谷曾因手估边界东偏 `+8.33 yd` 叠加归一化 `arrival_radius=0.0020`（在 6381 yd 大图达 `12.8 yd`）提前切角坠崖；另严禁在实测/服务端路点间手填未核高程过渡点，窄坡/悬崖 `max_stalls <= 1`；巡逻环线必须单向无折返并剔除高海拔山脊及 0 杀死角。 | `docs/客户端北荆棘谷坐标偏移与窄坡大绕道复盘_2026-12-13.md`、`30到33级全链路复盘_2026-12-14.md`、`constants.py` | 纯网络全程使用世界坐标（码）与离线几何验算，跨区或复用客户端路线时须校验 `ZONE_WORLD_MAP_BOUNDS` 与 `z_range`，并按码数设定到达半径。 |
| **NAV-10** | **高级/精英阻挡怪动态禁区与撤退防死循环**：对超反击上限目标（精英/Boss/高跨级）或同区重复撤退立即写入带 TTL 与阶梯半径（`90→180→300s`）的动态禁区，每段巡逻前做“目标点包含 + 线段相交”双重校验；撤退后从原安全航点/前向安全点续跑（禁强回起点 WP#0）；`escape_paths` 入口过远（`>95 yd`）或试图 `>110°` 逆向拉回怪堆必须硬拒绝。 | `docs/用户硬规则与代码映射清册.md` `HR-014`、`C3-5`、`C3-9` | 与纯网络 `agent_wow_danger_ledger` / `agent_wow_retreat` 高度互补，后续多区长跑可直接接入线段相交动态禁区与前向安全重接。 |

---

## 二、法师 / 法系及多职业通用机制（为纯网络后续扩职业准备）

| 编号 | 核心规则 / 经验 | 来源 | 纯网络适配要点 |
|---|---|---|---|
| **CLS-01** | **血蓝双门禁禁用 `any_floor`（必用 `decoupled` 独立双门禁）**：法系高蓝池职业若用“血或蓝任一达标即开怪”，常在蓝 `85%+`、血 `45%–65%` 时残血开怪。必须血蓝同时满足底线；仅血低时单吃面包不浪费水。 | `client_to_pure_network_shared.md` `CL-04`、`30到33级全链路复盘_2026-12-14.md` | 已在 `scripts/agent_wow_class_safety.py::evaluate_recovery_gate` 中固化独立 `need_food` / `need_water` / `ready` 门禁。 |
| **CLS-02** | **法系满包 `80/80` 阻断造水/造食/碎片自救 + 常留 2 补给格**：满包仅停拾取不够，还会直接阻断法师造水/造食和术士吸碎片。背包默认保留 2 格补给位；缺补给且 `free_slots == 0` 时，必须自动摧毁 1 件最低价值非受保护灰装（`quality == 0`，硬保护炉石 `6948`/任务/已装备/造物/宝石）腾出 1 格。 | `client_to_pure_network_shared.md` `CL-03`、`HR-001`、`30到33级全链路复盘_2026-12-14.md` | 已在 `scripts/agent_wow_class_safety.py::pick_grey_item_to_destroy_for_conjure` 中实现最小风险灰装选择。 |
| **CLS-03** | **法系食水与法力宝石升序等级表（3.3.5a ID 实证）**：<br>• 造水 `(spell, item)` 9 阶升序：`(5504,5350)`→`(5505,2288)`→`(5506,2136)`→`(6127,3772)`→`(10138,8077)`→`(10139,8078)`→`(10140,8079)`→`(37420,30703)`→`(27090,22018)`<br>• 造食 `(spell, item)` 8 阶升序：`(587,5349)`→`(597,1113)`（修正重复 `587`）→`(990,1114)`→`(6129,1487)`→`(10144,8075)`→`(10145,8076)`→`(28612,22895)`→`(33717,22019)`<br>• 法力宝石 6 阶升序（Unique 唯一）：`(759,5514)`→`(3552,5513)`→`(10053,8007)`→`(10054,8008)`→`(27101,22044)`→`(42985,33312)` | `docs/客户端Protocol_v22_零打字食水宝石槽位设计_2026-12-25.md`、`consumable_sync.py`、`mana_gem.py` | 已在 `scripts/agent_wow_class_safety.py` 中固化 `WATER_RANKS` / `FOOD_RANKS` / `MANA_GEM_RANKS` 升序真值表并经单测校验唯一性。 |
| **CLS-04** | **批量换装 / 邮件安全护栏**：<br>• 邮件必拦 **`C.O.D. (cod > 0)`** 及缺损/非法条目，防止误扣金<br>• 装备核验覆盖全 `1..19` 槽位（特别关注双戒指 `11/12`、双饰品 `13/14`、BoE 确认弹窗）<br>• 换装前必确认商人/邮箱窗口已关闭，避免误卖/误附寄 | `docs/客户端WowProbeTown_零打字训练师邮箱设计_2026-12-25.md`、`HR-013` | 已在 `scripts/agent_wow_class_safety.py::is_safe_mail_attachment` 中固化 `cod > 0` 与元数据合法性拦截。 |
| **CLS-05** | **吃食顺手喝水/落水上岸 + 法力宝石保命生命周期**：<br>• 吃食物时若蓝未满顺手同喝水；落水无法吃喝时先游上岸再恢复（`HR-008`）<br>• 法力宝石常备 1 颗、仅用于 2 怪 ADD 低蓝或真缺蓝保命（0-GCD 瞬吃），消耗后脱战补造，严禁为升阶强耗旧宝石（`HR-009`） | `docs/用户硬规则与代码映射清册.md` `HR-008`、`HR-009` | 纯网络扩法系职业时，可将吃喝并行与法力宝石危急触发直接纳入 `agent_wow_consumables`。 |

---

## 三、安全停机、撤离与野外防护红线

| 编号 | 核心规则 / 经验 | 来源 | 纯网络适配要点 |
|---|---|---|---|
| **SAF-01** | **优雅停机与战斗安全边界（`running_for_combat`）**：正常停机（含 `POST /stop`）/切片边界绝不能在 `combat=True` 瞬间掐断控制权丢给兜底层；必须打完或安全脱离当前怪再退出。跨级高血怪（如 `HP >= 500` 或跨 3 级）单战预算 `fight_budget_s >= 32–36s`。 | `client_to_pure_network_shared.md` `CL-01`/`CL-07`、`30到33级全链路复盘_2026-12-14.md`、`已验证操作复用索引.md` | 纯网络监督器与 `leveling_chain` 切片退出均应坚持“战斗闭环后再释放 owner”。 |
| **SAF-02** | **位移技能零位移检测 + 兜底撤离继承已清路径**：即使施法报成功，也可能被树干/坎挡住位移 `< 0.5–3 yd`；撤离必检真实位移，失效立刻偏转 `±60°`。异常兜底撤离须继承 `ClearedTrail` 并贴无怪空旷边缘（禁横穿刷怪核心带引发 Chain-Aggro）。 | `client_to_pure_network_shared.md` `CL-02`、`30到33级全链路复盘_2026-12-14.md`、`HR-006`、`已验证操作复用索引.md` | 纯网络未来启用法师闪现（`0x0C7`）或战士拦截撤离时必须做实际位移验收。 |
| **SAF-03** | **禁大跨步盲穿怪区探路**：探路/巡航经过未清怪区时 `cautious_scan_interval_s <= 1.5s`（约每 `10 yd` 扫一次），在最远射程逐只清边，绝不直穿怪堆。 | `client_to_pure_network_shared.md` `CL-08`、`HR-006`（`slow_push_clear`） | 纯网络扩远程职业（法师/猎人）拉怪开边时高度适用。 |
| **SAF-04** | **禁在怪区“无防御站桩规划”与两步裸站登录**：角色只要在线且处于野外怪区，等待/交接/规划/进服首帧期间必须保持在线守护（遇袭 0 秒反击或先撤至安全点/登出）。 | `client_to_pure_network_shared.md` `CL-09`、`HR-005` | 纯网络调试与切换阶段时同样严格遵守。 |
| **SAF-05** | **战斗四大核心不变量与全量单测发布门禁（`HR-019`）**：① 击杀仅认 `target_dead`、XP/level 增长或脱战（严禁因 `target_guid` 切换误判击杀）；② 近身挨打仅认直接攻击事件/破盾/大额掉血（严拒 DoT 小口掉血空放冰环）；③ 健康单/双怪不因单次 `error_3` 或瞬时 OOR 误撤退；④ 任何热切前必须跑通全量单元测试。 | `docs/用户硬规则与代码映射清册.md` `HR-019` | 与纯网络 `agent_wow_combat_outcome` / `agent_wow_combat_state_machine` 的死亡与撤退判据高度一致，作为跨职业扩写硬约束。 |
| **SAF-06** | **新城镇优先开鸟点与 5 码交互阈值（`HR-017`）**：抵新城镇先解锁鸟点；NPC 交互站位 `<= 2–3 yd`（6 yd 报 `Too far away`）；无相邻已开航点时首次交互只点亮鸟点不弹 `TaxiFrame`，不可误判失败；新地图上线前固化围合墓地真实出口并拆短腿跑尸。 | `docs/客户端北荆棘谷坐标偏移与窄坡大绕道复盘_2026-12-13.md`、`已验证操作复用索引.md`、`HR-017` | 纯网络跨大陆自动解锁鸟点与跑尸配置（如围合墓地出口点）可直接复用。 |

---

## 四、Routes & Exclusions Asset Catalog（37 个 JSON 资产全量清册）

> 目录：`C:\APP\opencode\project\WoW自动化预研\scripts\wowclient\routes\`（共 **37** 个 `.json` 文件，全部只读盘点于 `2026-12-26`）。

### 4.1 室内 / 螺旋塔 / 窄坡路线（4 个，L1 `indoor_route`）

| 文件名 | Schema | `map_id` | 航点 / 条目数 | 用途与纯网络复用价值 |
|---|---|---:|---:|---|
| `indoor_routes_v1.json` | `schema_version=1` | `0 / 1` | 3 条：`theramore_mage_tower` (32点, 1 ZGate), `stormwind_mage_tower` (22点, 1 PortalEdge), `stormwind_gryphon_tower` (12点) | **高复用**：标准 `ZGate` + `PortalEdge` 声明式室内路线注册表模板。 |
| `elwynn_goldshire_to_zaldimar_v1.json` | 无（扁平字典） | `0` | 16 | **高复用**：闪金镇旅店 U 型楼梯上 2F 训练师（14.2° 坡度、显式平台拆角，经 `:8817` 审核）。 |
| `stormwind_mage_tower_3d_v1.json` | 无（扁平字典） | `0` | 29 | **高复用**：暴风城法师塔螺旋外坡 3D 重规划（30.0° 坡度，含楼层支撑核验）。 |
| `theramore_mage_tower_v1.json` | 无（扁平字典） | `1` | 32 | **高复用**：塞拉摩法师塔 3D 螺旋阶梯（`Z > 31.8` 禁侧移、`<=1.65yd`，双向实机通过）。 |

### 4.2 城际 / 公路 / 营地衔接路线（7 个，L3 `detour_3d` / Highway）

| 文件名 | Schema | `map_id` | 航点数 | 用途与纯网络复用价值 |
|---|---|---:|---:|---|
| `wetlands_dun_algaz_to_menethil_v1.json` | 无 | `0` | 18 | **高复用**：湿地丹奥加兹至米奈希尔港鸟点 3D 公路。 |
| `dustwallow_theramore_to_quagmire_road_v1.json` | 无 | `1` | 51 | **高复用**：塞拉摩沿大路至尘泥沼泽练级区 3D 干道。 |
| `theramore_to_dustwallow_v4_highway.json` | 无 | `1` | 94 | **高复用**：塞拉摩至尘泥沼泽 v4 主干公路（绕树烘焙版）。 |
| `wpl_chillwind_to_new2_v1.json` | 无 | `0` | 31 | **高复用**：西瘟疫之地寒风营地鸟点至 Lv54–56 练级区 3D 干道。 |
| `wpl_54_56_new2_return_chillwind_v1.json` | `wowclient-return-route/v1` | `0` | 71 | **高复用**：西瘟疫 Lv54–56 练级区安全返寒风营地 3D 回城路。 |
| `wpl_sorrowhill_road_v1.json` | 无 | `0` | 6 | **低复用**：哀伤岭初版 6 点公路衔接（已被 v2 取代）。 |
| `wpl_sorrowhill_road_v2.json` | `wowclient-route/v1` | `0` | 14 | **中复用**：哀伤岭 v2 公路衔接路线（14 点）。 |
| `winterspring_to_everlook_to_patrol1_v1.json` | 无 | `1` | 9 | **高复用**：冬泉谷木喉要塞出口→永望镇鸟点→巡逻 1 高海拔（Z≈680–705）衔接。 |

*(注：上表含 8 条公路/衔接文件，`wpl_sorrowhill_road_v1/v2` 与其余 6 条合计 8 条。)*

### 4.3 野外练级巡逻闭环路线（20 个，L2 `manual_3d_route`）

| 文件名 | Schema | `map_id` | 航点数 | 用途与纯网络复用价值 |
|---|---|---:|---:|---|
| `stv_35_37_raptors_nw_beach_detour.json` | 无 | `0` | 27 | **中复用**：荆棘谷 Lv35–37 西北海滩迅猛龙 3D 巡逻环。 |
| `stv_gromgol_raptors_detour.json` | 无 | `0` | 16 | **中复用**：荆棘谷格罗姆高旁迅猛龙 3D 巡逻环。 |
| `stv_gromgol_raptors_gorillas_detour.json` | 无 | `0` | 29 | **中复用**：荆棘谷迅猛龙+大猩猩混合 3D 巡逻环。 |
| `dustwallow_37_40_v4_detour.json` | 无 | `1` | 105 | **历史参考**：尘泥沼泽 Lv37–40 v4 绕树巡逻环（后续迭代至 v7）。 |
| `dustwallow_37_40_quagmire_v5.json` | 无 | `1` | 150 | **历史参考**：尘泥沼泽泥潭 v5 密集航点环。 |
| `dustwallow_37_42_quagmire_v6.json` | 无 | `1` | 67 | **历史参考**：尘泥沼泽泥潭 Lv37–42 v6 精简环。 |
| `dustwallow_37_42_quagmire_v7.json` | 无 | `1` | 42 | **高复用**：尘泥沼泽泥潭 Lv37–42 终版 v7 精简安全环。 |
| `tanaris_40_43_loop_v1.json` | 无 | `1` | 47 | **高复用**：塔纳利斯 Lv40–43 一期实机验证闭环（已注册 `:8817`）。 |
| `tanaris_43_46_loop_v1.json` | 无 | `1` | 57 | **高复用**：塔纳利斯 Lv43–46 二期闭环（已注册 `:8817`）。 |
| `tanaris_43_46_user_new_v1.json` | 无 | `1` | 57 | **高复用**：塔纳利斯 Lv43–46 用户 3D 微调回拉版。 |
| `tanaris_46_50_loop_v1.json` | 无 | `1` | 54 | **高复用**：塔纳利斯 Lv46–50 三期闭环（已注册 `:8817`）。 |
| `tanaris_46_50_user_new_v1.json` | 无 | **`0`（异常！）** | 41 | **警示样本**：塔纳利斯 Lv47–49 用户微调版，`zone_hash=40151`（卡利姆多）却误标 `map_id=0`；复用前必须经 `NAV-02` 修正为 `map_id=1`。 |
| `azshara_50_53_north_highlands_draft_v1.json` | 无 | `1` | 42 | **草稿参考**：艾萨拉北部高地 Lv50–53 草案路线（`zone_hash=7215`）。 |
| `wpl_sorrowhill_v1.json` | `wowclient-route/v1` | `0` | 14 | **历史参考**：西瘟疫哀伤岭 v1 巡逻环。 |
| `wpl_sorrowhill2_v1.json` | `wowclient-route/v1` | `0` | 20 | **中复用**：西瘟疫哀伤岭 v2 巡逻环（密集慢推基线）。 |
| `wpl_sorrowhill3_v1.json` | `wowclient-route/v1` | `0` | 18 | **高复用**：西瘟疫哀伤岭 v3 巡逻环（含 3 条 `escape_paths`，双向坡度 `<=17.8°`，2.23–2.40 KPM 实机闭环）。 |
| `wpl_54_56_v1.json` | `wowclient-route/v1` | `0` | 24 | **中复用**：西瘟疫 Lv54–56 v1 巡逻环（含 1 条 `escape_paths`）。 |
| `wpl_54_56_new2_v1.json` | `wowclient-route/v1` | `0` | 23 | **高复用**：西瘟疫 Lv54–56 new2 巡逻环（配套寒风往返路）。 |
| `winterspring_fs_patrol1_draft_v1.json` | `wowclient-route/v1` | `1` | 25 | **高复用**：冬泉谷巡逻 1 路线（含 1 条 `escape_paths`，高海拔验证）。 |
| `winterspring_fs_patrol58_draft_v1.json` | `wowclient-route/v1` | `1` | 23 | **高复用**：冬泉谷 Lv58+ 巡逻路线（含 1 条 `escape_paths`）。 |

### 4.4 汇总配置与 `.vmap` 障碍排除表（5 个，Config & Exclusion）

| 文件名 | Schema | `map_id` | 条目数 | 用途与纯网络复用价值 |
|---|---|---:|---:|---|
| `nav3d_exclusions.json` | 无（`exclusions[]`） | `1` | 1,487 | **高复用**：尘泥沼泽全境 `.vmap` 树干/木桥/深坑持久化圆形排除表（`wx, wy, radius_yd, map_id`）。 |
| `tanaris_vmap_exclusions.json` | 无（`exclusions[]`） | `1` | 4,033 | **高复用**：塔纳利斯全境 `.vmap` 障碍与战略危险点排除表（`map_id=1`）。 |
| `dustwallow_37_40_routes_config.json` | `schema_version=1` | `1` | 105 点环 + 87 点干道 + 100 排除项 | **中复用**：尘泥沼泽 Lv37–40 可审阅汇总路线与排除配置。 |
| `tanaris_40_50_routes_config.json` | `schema_version=1` | `1` | 3 阶段（47/57/54 点）+ 11 战略禁区 + 4 城际链 | **高复用**：塔纳利斯 Lv40–50 全阶段路线 + 11 个命名战略禁区（`+20 yd` 缓冲）真值配置。 |
| `field_sessions_v1.json` | `schema_version=1` | `0 / 1` | 11 个野外会话 Profile | **中复用**：覆盖 WPL/尘泥/塔纳利斯/冬泉谷的声明式会话编排配置（撤退锚点、禁区、慢推开关等）。 |

*(合计：4 + 8 + 20 + 5 = **37** 个 JSON 文件，100% 盘点覆盖。)*

---

## 五、覆盖度审计与剩余低优先级未采集文件清单（诚实边界）

- **已完整提炼的高信号源**：
  - 全部 `docs/cross-project-kb/`（3 份）
  - 9 份最新/权威架构与硬规则主文档（`3D路线规划方法论`、`Protocol_v22`、`WowProbeTown`、`窄坡分段导航方案`、`3D导航项目审阅`、`用户硬规则与代码映射清册`、`已验证操作复用索引`、`30到33级全链路复盘`、`北荆棘谷坐标偏移与窄坡大绕道复盘`）
  - 6 份核心代码真值模块（`nav3d.py`、`narrow_route.py`、`route_library.py`、`constants.py`、`consumable_sync.py`、`mana_gem.py`）
  - 全部 **37/37** 份 `scripts/wowclient/routes/*.json` 路线与排除表资产
- **剩余未逐篇精读的低优先级文件（归类说明）**：
  1. **历史单次实验/日更日志（约 290+ 篇，位于 `docs/03_*.md`..`docs/48_*.md` 及 `2026-10`–`2026-12-19` 逐日验收/复盘）**：绝大多数结论已向上汇总进 `用户硬规则与代码映射清册.md`（`HR-001..HR-020`）与 `客户端已验证操作复用索引.md`，属于客户端像素/键鼠历史流水，纯网络无需重复采集。
  2. **客户端像素/输入专有手册**：`docs/client-kb/01..08`（9 份，聚焦桌面截屏/光标/按键窗口焦点）、`docs/客户端驱动API与调用手册.md`、`docs/客户端实验指导手册.md`、`docs/客户端寻怪与流畅度演进排障手册_2026-12-06.md`（偏 Tab/血条像素调优）。
  3. **中等参考价值、按需再读（1 份）**：`docs/客户端状态机与模块优先级仲裁规范_2026-12-22.md`（23 KB，核心结论 `C3-5`/`C3-8`/`C3-9`/`D3` 已通过 `用户硬规则与代码映射清册.md` 吸收；仅在未来重构纯网络多状态机仲裁时按需精读）。
  4. **客户端专有脚本（35/41 个 `scripts/wowclient/*.py`）**：如 `cursor.py`、`turning.py`、`spellbook.py`、`town_probes_codec.py`、`owner.py`、`desktop_capture` 等纯桌面外设/像素条编解码逻辑，不适用于纯网络协议客户端。
