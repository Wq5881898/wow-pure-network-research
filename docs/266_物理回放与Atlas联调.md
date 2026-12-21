# 物理回放与 Atlas 联调（2026-12-19）

测试入口：`http://100.116.145.92:8818/?replay=1`，打开本地 JSON。`8817` 仍为原服务。回放不读写路线库。

## 更新：Orcw 实机连续轨迹（2026-12-19）

优先看 `results/pure_network/motion_orcw_jump_20261219.json`（29 点，1,352 ms）和 `motion_orcw_runoff_20261219.json`（20 点，1,055 ms）。均由 `tools/motion_replay.py sent` 从 `pit_motion_1797667882201915311.jsonl` 选择 `--leg 2`、`--leg 4`，指定 `--source durotar` 及 `--mmaps` 计算离线支撑面；原始 XYZ 逐点一致。`bridge_sent` 是实际提交，不是服务器回显；最后的 `unknown` 是缺少物理分类的记录，未将其补成地面。跳下最后一段求解器有 1 步滑坡，发送记录仅表明仍属空中，目测效果待核。

全程 `pit_motion_1797667882201915311.json`，88 点、84 边、3 处 RPC 断段，12,250 ms。Edge 联调全程和两个片段通过，场景坐标反算误差 < 1e-6 码，半速播放暂停通过。两个落地点相对离线支撑面误差均 < 0.00002 码。`*_report.json` 留存每段实际/预期与正常登出；同编号 Bridge 收包 444 个，解码错误 0，捕获非全会话。留观 65 秒通过，DB 核验 5 级 490 XP、146 HP、离线、flags=0、存档距末点 0.002 码，最低装备耐久仍为 0，进程与锁已释放。

原待命会话经 quit 退出后已合入下述支撑面检查，移除临时构建器；63 项定向回归通过。仅 Canary `v20261219_motion_replay_r1` 激活，stable 未切换。`tools/pit_motion.py` 默认预演，`--live` 仅限已授权的 Orcw 坑底测试，使用两把锁并复查 DB。WSL 无法执行 Windows Python 时从 Windows 启动，用管道传递实时只读角色快照。强制控制、跨图及其他 P1 实机门禁仍单独验收。

## 真实地图批量模拟与高速滑坡计时修复（2026-12-19）

WoWLab 工程根运行 `python3 -B tools/physics_sweep.py physics_YYYYMMDD_run`，名称必须未使用。只读本机地图，不登录、不发包。`results/pure_network/physics_20261219_b/report.json` 共 140 项：12 个 0.6–200 码落地、9 个深水落点（起点高度相对海床）、3 处起跳点的 99 个速度/朝向组合、20 种族性别组合的真实海岸往返。可在 Atlas 打开同目录 `cliff.json`、`land.json` 和 `water.json`（均标为 solver）。Edge 逐点核对 85+68+67 点通过。

首轮 `physics_20261219_a` 原断言均通过，但曲线复核发现高速触坡后的末段使用 40ms 而非 50ms，使 0.7 码产生 17.5 码/秒。修复后首次接触用自由落体步长，后续滑动和落地使用滑动步长。对照两版 cliff：85 点 XYZ 及总长 4076ms 相同，末段恢复到 14 码/秒。新增步长与水平速度约束，第二轮 140/140、Python 97 项回归、Canary Bridge Go race 通过。修正仅在 Python 求解器，本轮未做高速实机坠落。

另回放 P0、TC06、TC08、坑底实测四份历史入站原件 5643 包，解码错误 0。历史事件含定身、解定身、近距传送和变速，不能证明新版本对所有控制场景响应正确。

GM 场景：本机 `cs_gm.cpp::HandleGMFlyCommand` 调用 `Unit::SetCanFly`，飞行授权不是自动升降。当前 Bridge 尚缺飞行许可同步与主动三维运动；先核验受控测试身份和原包再实现。`Player.cpp::HandleFall` 排除 GM 模式和飞行光环等情形，GM 可用于布置场景，普通角色伤害验收应独立进行。电梯/船、击飞、潜水、跨图控制接管仍需各自实证。

## 先看什么

在 `results/pure_network/` 打开以下三个文件。按来源分别解释，不能拼成同一趟运动：

| 文件 | 内容 | 时间与证据 |
|---|---|---|
| `motion_pit_solver_v1.json` | `solver`，29 点，1,400 ms。建议慢放或逐点看 1300/1350/1400 ms 的下落、滑坡、触地 | `orcw_pit_jump_20261215` 实机登录位置、朝向和跑速 + 当前求解器和真实 Map 1 地表；跳跃是离线重算，不是当时发包的航迹 |
| `motion_relay_endpoints_v1.json` | `rpc_endpoint`，63 点，226,141 ms | `trial_orcw_vot_20261213_p5_relay_rh_r2_s1.json` 的 `moves[].actual` 与 `epoch`，从首个返回端点起算，非连续观测；`seq` 为从零起算的原数组下标 |
| `motion_tc08_server_v1.json` | `server`，4 个位置、3 个断段，345,317 ms | `agent_wow_bridge_tc08_standby_1797491560.packets.json` 的 5、513、658、813 号原包；首次自对象位置与三次传送，时间为桥接接收时间。请用上一点/下一点观察，缺口没有位置 |

双方在隔离服务用 Edge 实际打开文件。纯网络侧 `tools/check_motion_browser.cjs` 在测试页只暴露场景引用，逐点反算标记坐标，96 点最大误差小于 1e-6 码，边数 28/62/0，缺口隐藏标记；半速播放暂停通过，无非 GET 请求。验收的是文件与播放器，不能据此证明实机运动正确。

## 文件与记录器

`motion-replay/v1`：`name`、`map_id`、可选 `source`、`duration_ms`、`samples[]`。地图 ID 不能代替 Atlas 视图名。每点 `t` 为从首点开始的非递减整数毫秒，同毫秒保持原序；`xyz` 为世界坐标（码），`origin` 为来源，`state` 未知记 `unknown`。`o` 弧度，`vxy` 与向上为正的 `vz` 单位码/秒，`ground_z` 是可核实支撑面高度。未知量省略。`break_before=true` 切断到前一点的连接。文件不含账号、会话标识或包载荷。

新 Bridge 的 `FollowPath` 仅在本地 RPC 请求 `recordMotion=true` 时记录。成功提交后采集，时间为 Bridge 单调时钟；`bridge_sent` 不表示服务端已经接受，空中垂直速度从线上向下为正转换为向上为正，无法仅凭空中标志判断滑坡。无服务端确认时不补位置。跨 RPC 保守断段，超过 500ms 的发送空档也断段。失败调用可能已有部分发送，但没有成功响应就不补造该段；记录器不重发。范围仅限被包裹的 FollowPath，不含强制 ACK、独立 Face/Step 等。现有旧模块不支持新字段。

在受控测试窗口，用匹配的新 Bridge 和新建测试 backend，在首次运动之前使用以下上下文包裹原测试流程。每个会话单独使用新文件名；跨图分开录制。

```python
from tools.motion_replay import record_paths
with record_paths(backend, 'results/pure_network/motion_RUN.jsonl'):
    run_test(backend)  # 已有的测试调用；不改变 drain
```

```text
python -B tools/motion_replay.py sent results/pure_network/motion_RUN.jsonl --source durotar --output results/pure_network/motion_RUN.json
python -B tools/motion_replay.py server results/pure_network/agent_wow_bridge_tc08_standby_1797491560.packets.json --source durotar --output results/pure_network/motion_tc08_server_v1.json
python -B tools/motion_replay.py endpoints results/pure_network/trial_orcw_vot_20261213_p5_relay_rh_r2_s1.json --map-id 1 --source durotar --output results/pure_network/motion_relay_endpoints_v1.json
python3 -B tools/motion_replay.py jump-model results/pure_network/agent_wow_bridge_orcw_pit_jump_20261215.packets.json --mmaps /mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps --source durotar --output results/pure_network/motion_pit_solver_v1.json
```

输出独占创建；已有文件复验时换输出名。`jump-model` 在 WoWLab 根目录运行，需 `.cache/vmap_query`。测试：`python3 -B -m unittest tools.test_motion_replay`；本机 Node 可解析 Playwright 且已装 Edge 时，运行 `node tools/check_motion_browser.cjs`。

## 历史：首次离线联调与部署前边界（后续状态见顶部更新）

- 已核本机 `Opcodes.h`、`UnitDefines.h`、`MovementHandler.cpp:619–634`、`Player.cpp::HandleFall`。`FollowPath` 原来的超时、传送、冲锋、错误清理可能触发落地处理；候选删去两个清理发送点，只有显式下落转地面保留落地路径。超时不能凭普通地面步继续。取消、接管、空中定身、入水、跨段及记录开关已在隔离 Go 构建及 FollowPath race 测试通过。尚无新版实机出站证据。
- 在线 Orcw 使用中的 Python 源码未热改。`docs/patches/build_motion_support_guard.py` 生成隔离候选，拒绝把导航回退高度或未找到可站立面的滑坡终点视为触地。`.cache/motion-support-20261219b` 下用真实地图、VMap、无地面拒绝检查及 52 项定向测试通过；生成器中的临时根目录修正只适用于隔离副本，不能原样覆盖生产文件。
- P1 旧待命脚本 `--dry-run` 报告 8 项通过，包含模拟控制条件。PT-01 样例墙外应采用实测遮挡点 `[340.36,-4704.29,15.95]`，门口对照 `[325.36,-4683.29,16.21]`。尚未完成 P1 8 项实机验收。
- 下一次维护窗口：确认现有 owner 正常退出、角色状态和锁，审核合入支撑面检查，核对发布包实际包含新版 Bridge、Face、RPC 描述和 Python 代码；用新会话记录受控下落、空中定身/解除和真实落地或入水。对照观察端、原包及提交记录，核实未触地前没有落地事件。旧记录、模型和离线回归均不能替代本项。未切换运行版本。
