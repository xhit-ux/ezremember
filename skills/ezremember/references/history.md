# 历史归档整理

1. 在宿主机运行 `ezremember manifest <root> --verify`。选择稳定的整理分支键，例如 `archive:<清单目录名>`。保留清单中的原始相对路径，作为每次核对的范围。
2. 通过 `ezremember history <root> <relative-file> --limit 20` 读取 JSONL、压缩 JSONL 或对象格式 JSON。SQLite 需要指定 `--table`；可以通过 `--session` 在支持的表中选择会话。沿返回的 `next_cursor` 继续。二进制附件用 `ezremember attach` 登记，超过单段上限时沿 `next_offset` 继续。
3. Codex 使用 `thread_items` 的原生三元组、`threads.id` 及回放记录中的原生标识核对。无法确定为同一事件时保留各自的定位。Claude Code 按会话、`uuid`、`parentUuid` 和子 Agent 路径关联。OpenCode 按 `session`、`message` 和 `part` 的标识关联。索引指向缺失正文时记录为仅有索引。
4. 通过 `evidence` 登记相关原文、附件和处理进度。可用 `source = archive:<清单目录名>`、`locator = <相对路径>#<行号或原生标识>` 作为稳定定位。保存原始作者和事件时间。所有处理结果使用同一套 `turn` 与 `receipt`，每个会话使用稳定的最终核对轮次。结果包括已整理、已核对无新增、仅有索引或读取失败；通过范围固定的普通历史条目保存覆盖说明。
5. 用原清单的相对路径和 SHA-256 核对每个文件。用普通进度记忆登记文件结果，附上可用的会话标识、最后读取的位置和待接续位置。单独统计摘要校验通过的文件、正文读至末尾的会话、已经整理的文件。读取失败的材料保留最后确认的游标与错误位置，重新处理成功后修订进度条目。
6. 按用户的整理指令分批调用 `merge`。历史提议使用当时的状态。合入后用不同措辞执行 `search`，核对返回的证据 ID 是否能打开原始材料。交付时提供各类文件计数、已读取的会话数和待处理位置。
