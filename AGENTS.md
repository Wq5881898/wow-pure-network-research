# 纯网络独立工程工作约定

## 当前授权与实时状态

- **当前状态与授权（2026-11-29，寻怪路径优化 `8a51d88` 的 15 分钟实机对照窗 `patrol_opt_ab_20261129` 已零死亡收官并安全离线，等待下一步扩区/23+ 阶段指示）**：
  - **前期里程碑**：20→21 级、直线撤离改造、邮箱协议与全套 12 件战士装备 + **Night Reaver**、**21→22 级**（`level22_taurajo_push2_20261128`，3 段 `97` 杀、`+13,949 XP`、野外 `11,640.4` / 墙钟 `10,006.2 XP/h`、零死亡）与 **22→23 级**（`level23_taurajo_20261129`，[chain_level23_taurajo_20261129_summary.json](results/pure_network/chain_level23_taurajo_20261129_summary.json)：3 段 `177` 杀 `gray=0`、`+24,009 XP`、野外 `12,063.4` / 墙钟 `10,996.0 XP/h`、均杀 `10.55s`、最低战后血 `968 HP`、净赚 `+2G 40s 32c`、零死亡）均已完成。
  - **寻怪路径优化与实机 A/B 验收**：基线提交 `a9ebebc`（tag `baseline-level23-patrol-20261129`）→ 优化提交 `8a51d88`（`visible_patrol_hint` + `transient_range_short_cooldown` + `patrol_heading_inertia` / `nav_pos` 防漂移；`125/125` 单测与 `validate-stages ok=true`）。15 分钟同地实机对照 `patrol_opt_ab_20261129`（[chain_patrol_opt_ab_20261129_summary.json](results/pure_network/chain_patrol_opt_ab_20261129_summary.json)）以 `max_segments_reached` 零死亡安全完赛：
    - **效率与行为对比（vs `level23` 基线 `a9ebebc`）**：单段 `15.02m` **`29` 杀**（`gray=0`、`+3,611 XP`），击杀速率 **`115.8` 杀/h**（基线 `88.9`，**`+30.3%`**）、野外 **`14,422.0 XP/h`**（基线 `12,063.4`，**`+19.5%`**）、墙钟 `11,482.6 XP/h`；单杀寻怪跑动 **`100.3` 码/杀**（基线 `136.0`，**`-26.3%`**）；`30–40yd` 死区 `preflight blocked` **`0` 次**（基线 `43` 次）、眼前 `30–60yd` 有怪掉头仅 **`1` 次**（基线 `27` 次）、`visible_hint` 直接接敌 **`23` 次**；全程 `resumes=0`、最低战后血 **`1,047 HP`**、段末卖灰修装 `completed`、净赚 `+51s 15c`。
    - **新暴露出的瓶颈**：清怪速度提升后，当前矩形 `bounds=[-2615, -2445, -2065, -1675]` 内仅有 `12` 个静态刷怪点（`3239`×7 + `3466`×5，刷新 `275s`），出现 2 段清光空跑（`148.2s`、`131.0s`），期间视野 80 码内 `27` 次看到南侧/东侧框外活怪但受矩形边界限制未出界。
  - **最新独立 DB（`epoch 1795937201.7`）**：Netprobe / GUID 9 当前 **23 级 `3,667 XP`**、满血 **`1,223 / 1,223 HP`**、离线（`online=0`, `flags=0`）、陶拉祖南门锚点 `[-2445.0, -2060.0, 97.7301]`、最低耐久 **`1.00`**、金币 **`103G 94s 96c`**（`1,039,496` 铜）。无在跑链或游戏会话。
- **历史里程碑与归档**：9→20 级完整原始运行快照已无损归档至 `docs/248_AGENTS历史快照归档_9至20级_2026-11-27.md`；项目总评与多窗/跨号验收框架见 `docs/246_项目总评与下一阶段验收框架.md`；迁移清单与哈希见 `docs/migration/`。

## 复用入口与低 Token 约定

- **阶段目录与跨级复用**：先用 `python -X utf8 scripts/leveling_catalog.py <LEVEL>` 查 `data/leveling_stages.json`（验收口径见 `docs/238_跨角色升级复用与路线资产.md`）。优先复用共用模块与已验证阶段资产，同猎区跨级用 `--start-level/--stop-level/--stage-id` 覆盖，不为同类角色复制一次性 `.cache` worker 或冗余 stage JSON。
- **固定练级与诊断入口**：
  - 单段入口：`scripts/leveling_rectangle.py`
  - 无人值守链：`scripts/leveling_chain.py`（查看进度优先 `status --char-guid <GUID> --compact` 3 行输出）
  - 统一运维报表：`scripts/leveling_ops.py`（`report-chain` / `diagnose` / `ledger` / `scout` / `validate-stages`，替代一次性分析脚本）
  - 原地待命登录：`wsl.exe -d WoWLab -u wowlab --cd "/mnt/c/APP/opencode/project/wow pure network" -- python3 -B scripts/netprobe_idle.py start`（只查看用 `status`；复用唯一 owner 锁，游戏 RPC 仅轮询，拿到真实登录态才报告上线）
- **常驻提示瘦身纪律**：本文件仅保留「当前状态 + 长期约定」；阶段收尾时替换顶部状态，过期运行快照归档至 `docs/`，不在此无限追加。

## 工程目录与产物边界

- 本工程负责 AzerothCore 纯网络探测、游戏协议交互、导航与离线证据核验。Windows 根目录 `C:\APP\opencode\project\wow pure network`，WSL 对应 `/mnt/c/APP/opencode/project/wow pure network`；执行命令显式设本工程为 `workdir`，含空格路径须正确引用。
- 兄弟工程 `C:\APP\opencode\project\WoW自动化预研` 及原嵌套 pure-network 副本仅作只读来源，不修改其代码、配置、文档、Git 或运行会话。
- 纯网络产物统一存放于 `results/pure_network/`；保留全部原始实验、失败记录与恢复冲突原件；禁止整体清理 `results/`，不得批量改写历史证据绝对路径，不得将恢复副本标为已验证实验。
- 凭据、密码、令牌、Cookie、认证缓存与原始私有会话不得提交；`.cache/` 为本地材料；新增 `results/` 须逐文件审核后显式暂存。

## 安全、恢复与效率验收纪律

- **唯一 Owner 与禁止项**：启动前核实实时 DB、`ps` 与锁；禁止中断客户端会话、并发登录同一角色、热改运行中代码、强杀游戏会话、覆写 `drain` 逻辑或直接写游戏数据库。
- **分项实证**：真实击杀、脱战确认、遇险回落/恢复、正常登出必须分别验证；离线单测/回放通过不代表实机整链验收，单号完成不代表跨号可复跑。
- **死亡默认跑尸**：一般死亡默认跑尸回收——幽灵先沿 Detour 可达路径规划朝墓地的回收点与复活撤离路线，复活后立即跑动，不硬走直线；再死时核对新尸体可行路径进展，以最终持续存活并正常登出为准。灵魂医者不是常规恢复，不因脚本缺口或省事自动改用；无法跑尸时保留证据并与用户确认例外。
- **连续打怪与账本口径**：同一区域内用固定入口连续完成「跑动搜寻→适级单体击杀→现场恢复→下一只」，优先近等级非灰普通怪（角色等级减一至同级，不长期刷灰怪或主动越级）。背包满只停拾取、不停打怪；耐久/生存/连接未知仍须独立恢复。使用互斥墙钟账本（`run_ledger.jsonl` / `report-chain`），不以短窗 XP/h 冒充全程效率；首要验收目标为连续击杀数、相邻击杀间隔、净 XP/h、零死亡及可复用路线资产沉淀（见 `docs/242`、`docs/246`）。

## 网络环境

- 当前运行环境位于中国大陆网络，部分境外网站（如 Google、Google Docs）可能无法直接访问。遇到超时、重置或 `Transport error` 时先核网络可达性，勿直接归因为权限、工具或 skill 配置故障；必要时使用可靠公开镜像或与用户协作，清楚区分未取得正文、镜像资料与实际读取的原文。

## 故障排查与实验纪律

- **动手前先查知识库** `docs/kb/`（`python scripts/kb_lookup.py <关键词>`）：`sources.md`（来源与本机镜像）、`mechanisms/`（服务端机制权威判定）、`lessons/教训-不要重做.md`（已否决方案）。反复失败先怀疑方向，去本机 AzerothCore 源码查判定，勿盲目调参。
- **攻击与原包审计**：先统计并解码原始 trace，不得以单次未命中泛化；`HitInfo` 位核对本机 `Unit.h`；`AttackStop` 不等于清仇恨或立即脱战（见 `docs/34`）。
- **排障归因**：手工成功而脚本失败时，先比对字段值、长度、编码、Cookie、验证码、请求格式与入口；沿调用链追至下游真实约束（如本机 `AccountMgr.h` `MAX_PASS_STR=16`）；复用已有成功账号，避免随机重注册；汇报时区分「观察到的现象」「已验证原因」「尚待核实」（见 `docs/19`）。
