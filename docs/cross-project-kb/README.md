# 跨项目经验复用知识库（`wow pure network` ↔ `WoW自动化预研`）

> **设计目标**：与兄弟工程 `C:\APP\opencode\project\WoW自动化预研\docs\cross-project-kb\` 保持**完全对称的目录结构与账本形式**，建立低 Token、可增量扫描、严格只读的双向经验复用机制。

## 目录结构

| 文件 | 用途 |
|---|---|
| [scanned_files.json](scanned_files.json) | **已读文件增量账本**：记录每个已扫描兄弟项目源文件的相对路径、大小、修改时间戳、扫描日期与提炼状态。后续增量扫描自动跳过未变更文件。 |
| [client_lessons.md](client_lessons.md) | **入站知识库（`WoW自动化预研` → 本项目）**：提炼自兄弟项目 1–60 法师实机与 3D 寻路/跑图/多职业/城镇交互的经验红线与避坑清单。 |
| [pure_network_to_client_shared.md](pure_network_to_client_shared.md) | **出站共享库（本项目 → `WoW自动化预研`）**：沉淀本纯网络项目已实机验证且经 B 机原版 3.3.5a 真包对齐的底层物理、协议与 1–60 级资产突破，供兄弟项目镜像参考。 |

## 维护纪律

1. **严禁修改 `C:\APP\opencode\project\WoW自动化预研\`** 内任何文件（严格只读引用）。
2. 每完成一批新文件阅读并把有效结论写入 [client_lessons.md](client_lessons.md) 后，同步更新 [scanned_files.json](scanned_files.json)，避免下次重复消费 Token。
3. 所有提炼条目必须注明**来源文件**与**纯网络适配边界**（客户端外设/像素探针与纯网络协议的差异须显式标注）。
