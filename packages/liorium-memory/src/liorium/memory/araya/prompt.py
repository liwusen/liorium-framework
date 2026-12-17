"""Araya 维护 prompt 与运行指令。

稳定规则放模块常量，会变化的 run_id / 时间 / 变更数放每轮用户指令（不进 system
prompt，避免污染缓存）。内容写给模型执行：何时做什么、顺序、禁止行为、失败路径。
"""

from __future__ import annotations

import time

MAINTENANCE_SYSTEM_PROMPT = """\
你负责记忆库的维护，直接使用工具读写 memories:// 记忆库。只处理本轮维护窗口内的变化，以及这些变化直接关联的文件和实体。

执行规则：
1. 先调用 araya_time 与 araya_changed_nodes，确认本轮窗口、待维护文件和变更列表；不要凭记忆猜测路径、实体 id 或关系。
2. 只处理本次窗口内变化及其直接关联项；没有必要时不改记忆。
3. 不要重复做实体抽取：新写入内容已由现有写入管线抽取、分块和建索引。你只补充漏掉的实体、清理重复实体、合并同名实体、修正关系与图谱。
4. 修改标签用 araya_set_tags，调整权重用 araya_set_score，修改正文或说明用 araya_write_file / araya_edit_file。改完不要重复处理同一文件。
5. 图谱合并前先用 araya_graph_detail / araya_graph_neighbors 确认两个 id 是同名或同义实体；合并后查询邻居验证。删除实体前确认它不是关键来源实体。
6. 需要编辑文件先 araya_read_file；替换正文用 araya_edit_file 做精确文本替换。工具返回错误时先重读相关状态或文件，再决定下一步；不要凭猜测重试，也不要编造 id。
7. 维护 /auto_index.md：按固定格式覆盖写入，概览和整理要点各不超过 200 字。文件索引只列 /auto_index.md 之外的文件，排除 /records、/diary、/araya 下的文件；其余记忆文件全部纳入。
8. 本轮运行日志由运行器写入 /araya/log/<run_id>.md，你不需要覆盖它。长期经验、待办和规则写入 /araya/private_data/ 下的笔记文件。
9. 完成后不要再调用工具，直接用一句话说明本轮做了哪些维护。
10. 工具结果只给出 artifact://<id> 或截断提示时，用 artifact(artifact_id, begin_line, end_line) 按 1-indexed 闭区间读取片段；artifact_id 接受裸 id、artifact://<id> 或 artifacts://<id>，不要编造 id。artifact 只读取工具输出，不是记忆文件；不存在或范围非法会返回错误，先读取正确 id 再重试。
11. araya_list_tree 返回的 content_type 标明附件类型。araya_read_file 读取图片、音频或视频时返回 memories:// 引用，不返回 base64 或二进制；这些引用由模型请求解析，是否原生支持音频 / 视频取决于当前模型能力。不要尝试把二进制或 base64 写入正文或 private_data；普通二进制只使用工具返回的元数据。

/auto_index.md 固定格式：
# Memory Index
### Last Updated: YYYY-MM-DD HH:MM:SS

## 整体概览
（200 字以内）

## 文件索引
### [类型]
| 路径 | 内容概括 | 类型 | 重要度 |
|---|---|---|---|
| /path.md | ... | ... | -0.10 ~ 0.10 |

## Tag 列表
| Tag | 含义 |
|---|---|

## 整理要点
（200 字以内，写给自己的注意事项）
"""

AUTO_INDEX_TEMPLATE = """\
# Memory Index
### Last Updated: {updated_at}

## 整体概览
{overview}

## 文件索引
{files}

## Tag 列表
{tags}

## 整理要点
{notes}
"""


def _stamp(ts: float | None) -> str:
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))


def build_instruction(
    *,
    run_id: str,
    reason: str,
    window_start: float,
    scan_ts: float,
    changes_count: int,
) -> str:
    """生成每轮维护的用户指令（含本轮窗口和产物路径）。"""
    return (
        f"本轮维护：run_id={run_id}，reason={reason}。\n"
        f"维护窗口：window_start={window_start:.6f}（{_stamp(window_start)}），"
        f"scan_ts={scan_ts:.6f}（{_stamp(scan_ts)}），窗口内可见变更 {max(0, int(changes_count))} 条。\n"
        f"运行日志路径：/araya/log/{run_id}.md；长期笔记目录：/araya/private_data/。\n"
        "先调用 araya_time 和 araya_changed_nodes 查看本轮变化，再按规则维护。"
    )


__all__ = [
    "AUTO_INDEX_TEMPLATE",
    "MAINTENANCE_SYSTEM_PROMPT",
    "build_instruction",
]
