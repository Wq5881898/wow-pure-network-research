# 食物恢复离线实现（2026-11-18）

当前16级目标已结束；本次仅离线实现及本机world/DBC只读核对，无登录、购买或DB变更。未部署live，不修改localrouting。

## 调查与权威依据

先执行 `python scripts/kb_lookup.py 食物 use item spell`，检索工程未发现已有use_item/food实现。审阅bridge vendor/equip、trainer/BattleShout、Hamstring及Python backpack位置重建。保留工作区既有未提交修改。

本机源码根目录 `C:\Azerothcore\azerothcore-wotlk`：

- `src/server/game/Handlers/SpellHandler.cpp:58–201`：UseItem读取顺序为uint8 bagIndex/slot/castCount、uint32 spellId、uint64 itemGUID、uint32 glyphIndex、uint8 castFlags，再读SpellCastTargets；校验位置、GUID、CanUseItem及战斗限制。不是只传item entry或packed item GUID。
- `Handlers/ItemHandler.cpp:100–157`：装备接口通过GUID定位或显式SourceBag/SourceSlot定位；swap将bag放高8位、slot放低8位。沿用真实库存位置语义，不把entry或bag GUID误当bag index。
- `Spells/Spell.cpp:126`：目标掩码uint32；本接口mask=0隐式自身。5788行移动状态拒绝NOT_SEATED食物。
- `Entities/Player/PlayerStorage.cpp:2292/2348`：CanUseItem检查生死、职业/种族、技能/已学spell、等级等约束；未知物品不靠entry名称猜用途。
- `Spells/SpellInfo.cpp:2061`：NOT_SEATED + MOD_REGEN归类food。`SpellAuraEffects.cpp:149`及`Player.cpp:2010`：84 MOD_REGEN由RegenerateHealth处理，不是药水直接HEAL，也不应要求必须出现PERIODICAURALOG才承认食物aura。
- `Entities/Unit/Unit.cpp:4803`应用aura自动坐下；13131行站起移除NOT_SEATED aura。`Handlers/MiscHandler.cpp:560`接受uint32站姿，STAND=0。opcode见`Server/Protocol/Opcodes.h`：UseItem=0x0ab、StandStateChange=0x101。
- `Spells/Auras/SpellAuras.cpp`：aura slot更新与spell=0移除、UPDATE_ALL完整快照格式，复用现有aura_records解码器。

只读world查询逐项核对class/subclass、RequiredLevel、AllowableClass/Race、RequiredSkill/Spell、spellid/trigger/charges及第二spell：

| entry | 食物 | 最低等级 | spell | 秒 |
|---|---|---:|---:|---:|
|117/2681/4540|肉干/烤野猪肉/硬面包|1|433|18|
|2287/4541/4592|肉块/新鲜面包/长嘴泥鳅|5|434|21|
|3770/4542|羊排/玉米面包|15|435|24|

全部class0/subclass5，无职业种族实际限制（4592 AllowableClass32767覆盖所有合法职业，其余-1），无技能或已学spell要求、trigger0、charges -1、第二spell0。world spell_dbc没有433/434/435覆盖。本机Spell.dbc三者Effect=6/APPLY_AURA、Aura=84/MOD_REGEN、NOT_SEATED、NOT_IN_COMBAT；SpellDuration.dbc=18/21/24秒。普通食物之外均拒绝，含药剂118、任务信4995、炉石6948。

## 接口和接线契约

`scripts/agent_wow_food.py`提供会话持久的`FoodRecovery(backend)`及不可变`FoodObservation`。**尚未接入在线恢复循环**。

每次`tick(state, observation)`要求：同一session_id、monotonic证据<=1秒、完整无缺口状态、明确alive/nonGhost证明、health/max_health有效、明确非combat。首次消费还需明确stationary及无已有food aura证明；严格`health*2 < max_health`。这些证明必须由未来调用者从真实同会话观察提供，不能直接把默认字段当证明。现有summary ghost可能来自未传字段默认值，因此额外要求显式alive/nonGhost证明。

位置重建只接受明确传输的GUID高低半字，主背包bag255/slot23–38；装备包bag19–22、container index0起，校验包owner与容量。对象重建/销毁清理旧字段；物品必须唯一引用、当前可见、自有、明确stack且数量>0、等级满足白名单。资料缺失宁可normal_rest；当前不强行处理银行、邮件、未知容器或默认未传GUID半字。

bridge仅新增`use_food(entry,bag,slot,itemGuid,castCount)`和无参数`stop_food`。Go再次限制白名单、可携带位置、非零GUID、byte count；spell固定映射、glyph/flags/targets固定0。Python做当前等级、实际位置与物品校验，服务器再执行权威CanUseItem。无任意spell/opcode/payload注入。

同一疗程consume只发一次，发前锁存；RPC异常也不自动重发。最少60秒间隔，终止疗程只有再次明确满血且间隔满足才重置。无food返回`normal_rest/no_usable_food`，不会要求停练。等待证据最多5秒；整个疗程最多食物时长+3秒。调用者应持续轮询，不能新建控制器绕过锁存。

独立字段`aura_confirmed/eating_confirmed`、`hp_increased`、`quantity_decreased`分别记录证据。只接收dispatch之后的自身匹配食物aura/有效duration；slot移除、替换、ALL空快照及期限正确结束，重读旧包不延长时限。HP增长本身可能是自然恢复，数量下降也不单独证明进食；对象消失不当消费证据。aura_confirmed是本疗程历史证据，终止后仍保留，不表示当前仍在吃。

combat=True优先立即发站起，返回`combat_recovery`；未来调用者必须当轮进入共享战斗恢复，不能继续等待food或坐地。满血、主动stop、移动/未知、aura移除/到期、超时也发站起且终止。站起RPC只表示发送，`stop_confirmed=False`，不冒充服务端已站立；后续真实站姿/aura移除确认及战斗恢复执行仍属调用者接线边界。切换session后拒发旧疗程RPC，需新会话控制器。

## 验证

```powershell
python -m unittest discover -s scripts -p test_agent_wow_food.py -v
wsl -d WoWLab -- python3 scripts/build_bridge_offline.py --output /home/wowlab/wow-research/food-offline-20261118-a
git diff --check
```

Python 12项通过，覆盖阈值/未知状态、真实主包和装备包index、等级/白名单、RPC不作成功、一次消费、异常锁存、三类证据分离、combat中断、移除/替换/ALL清除、过期/超时、主动stop、畸形包、会话隔离及实际DBC机制。隔离生成后完整Go测试及build通过；新增Go测试核完整24字节use-item字段及危险item/位置/溢出拒绝。生成代码只在隔离产物目录，不手改，不覆盖live binary/config。diff检查通过（已有工作区CRLF提示）。

正常协议接口已离线适配3.3.5本机源码并构建成功；未实机验收。尚需获上线授权后接入真实新鲜/静止/无food aura证明、共享恢复调度、进战当轮退出以及站起确认，届时再验证真实数量减少、food aura和回血。当前没有后台练级或自动上线入口。
