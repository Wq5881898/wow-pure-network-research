# 1715 定向断筋：独立离线接口（2026-11-16）

本次仅开发与离线验证，无登录、游戏操作、DB访问或在线循环接入。

## 权威格式与本机数据

- 已先运行 `python scripts/kb_lookup.py 施法`；知识库无现成定向施法条目，转查本机源码。
- `C:\Azerothcore\azerothcore-wotlk\src\server\game\Handlers\SpellHandler.cpp:376`：`castCount:uint8, spellId:uint32, castFlags:uint8`；随后 `SpellCastTargets::Read`。444行后服务端校验玩家拥有 active spell。
- `src/server/game/Spells/Spell.cpp:126`：先读32位目标掩码；UNIT目标读 packed GUID。`SpellInfo.h:48` 定义 `TARGET_FLAG_UNIT=2`。
- `src/server/game/Spells/Auras/SpellAuras.cpp:187`：aura slot、spell、flags、level、stack；无 `AFLAG_CASTER` 时携带 caster packed GUID；duration标记携带 max/current duration。spell=0为移除。
- 本机 `build/bin/Debug/data/dbc/Spell.dbc` 的1715记录通过离线测试读取，列号依据 `src/server/shared/DataStores/DBCStructure.h:1641`：Stances=0x50000、StancesNot=0、PowerType=1、ManaCost=100。`UnitDefines.h` form17/19分别为战斗/狂暴姿态。

RPC `bridge.hamstring` 只接受 `guid` 和 byte范围 `castCount`；固定 opcode 0x12e、spell1715、castFlags0、targetMask2，无任意spell/payload注入字段。

## Python 使用契约

`scripts/warrior_hamstring.py` 提供 `Hamstring`、不可变 `HamstringEvidence`。

调用者必须提供同一新鲜观察的完整 `state` 与 evidence：已合法学会1715的spellbook证据、当前form、已核实距离及本地monotonic观察时间。证据最长1秒；未知状态不获许可。现有世界状态解析器不自动提供spellbook/form证明，本模块不会从等级或训练意图猜测已学会，也不会自动登录查询。

`dispatch(state, evidence)` 检查玩家活着非幽灵且在战斗、怒气>=100 raw、合法已学会、允许姿态、目标非自身且有效uint64 GUID、距离<=5码、事件所示唯一实际攻击者与目标一致、目标为可见活物。唯一攻击者集合保留不可见攻击者，不能以可见对象过滤掩盖第二只怪。调用者须保留本会话完整攻击事件，不能传截断/跨会话快照来证明唯一性。

每个控制器只dispatch一次；发送前锁存，RPC超时/异常/错误响应也不自动重发。不要通过自动重建控制器绕过一次门控。

`confirm(state)` 只接受dispatch基线后的同目标1715、自己的明确caster GUID、有效且非零remaining duration。RPC成功不代表生效；无caster字段也保守拒绝。保留slot移除/替换、完整aura快照清除与过期处理。返回剩余时间扣除全部dispatch后墙钟，重复读取旧event不能延寿。此确认不证明逃脱成功或路径安全。

## 离线测试与构建

Windows工程根目录：

```powershell
python -m unittest discover -s scripts -p test_warrior_hamstring.py -v
wsl -d WoWLab -- python3 scripts/build_bridge_offline.py --output /home/wowlab/wow-research/hamstring-offline-20261116
```

结果：Python 9项通过（包括实际本机DBC断言）；生成后的完整bridge `go test ./...` 通过；`go build -trimpath -o module .` 成功。Go新增测试核对完整普通施法字节、稀疏/全字节packed GUID、零GUID和castCount溢出。

构建器要求output不存在、父目录已存在；重复构建请换新的隔离output。流程遵循 `ensure_bridge_module()` 的固定生成器版本、protoc descriptor/Go绑定参数和本机core replace。生成文件只在隔离output，不手改或提交生成代码，不写bridge-live、现有配置或CLI运行会话。

本机CLI核心无需改动/重编译。新bridge产物在上述目录的 `module`、`module.pb`、`module.yaml`；将来由唯一owner在允许部署、确认无运行会话时，按工程现有module_dir部署流程使用。原 `ensure_bridge_module()` 也能在下一次经授权部署时自动生成新接口，但其包含live配置写入，本次没有调用。

## 剩余边界

无离线实现/构建阻塞。实时spellbook/form/range证据接线、实机施法与aura确认、退出效果均未验收；在线战斗循环没有自动调用此接口。仍由唯一执行owner控制后续授权操作。
