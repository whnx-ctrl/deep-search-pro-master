"""Compact large SQL tool responses and retain retrievable snapshots."""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from api.minio_storage import MinioStorage
from api.tool_result_repository import ToolResultRepository


DIRECT_RETURN_CHARS = 4000
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
MAX_READ_CHARS = 8000
MAX_PAGE_ROWS = 20
PREVIEW_ROWS = 5
RETENTION_DAYS = 7


def to_csv(columns: list[str], rows: list[list[Any]]) -> str:
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(columns)
    writer.writerows(rows)
    return stream.getvalue()


class ToolResultService:
    def __init__(
        self,
        *,
        repository: ToolResultRepository,
        storage: MinioStorage,
    ) -> None:
        self.repository = repository
        self.storage = storage

    #查询有无缓存
    async def find_cached_result(
        self,
        *,
        thread_id: str,
        query_hash: str,
    ) -> str | None:
        record = await self.repository.find_cached(
            thread_id=thread_id,
            query_hash=query_hash,
        )
        if record is None:
            return None

        return (
            "命中当前会话中尚未过期的 SQL 结果快照，"
            "本次没有重新查询经营数据库。\n"
            f"{record['summary']}\n"
            f"result_id={record['uuid']}\n"
            "需要具体数据时调用 "
            "read_tool_result(result_id, offset, limit)，"
            "offset 从 0 开始，limit 最大 20。"
        )


    async def compact_or_store(
        self,
        *,
        thread_id: str,
        run_id: str,
        tool_name: str,
        columns: list[str],
        rows: list[list[Any]],
        truncated: bool,
        query_hash: str,
    ) -> str:
        original_csv = to_csv(columns, rows)
        if len(original_csv) <= DIRECT_RETURN_CHARS:
            return original_csv

        snapshot = {
            "format": "sql_rows_v1",
            "columns": columns,
            "rows": rows,
            "truncated": truncated,
        }
        data = json.dumps(
            snapshot,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")

        if len(data) > MAX_SNAPSHOT_BYTES:
            raise ValueError(
                "SQL结果超过快照上限；请缩小查询范围或减少返回列"
            )

        result_id = str(uuid4())
        object_key = f"tool-results/{thread_id}/{result_id}.json"
        summary = (
            f"SQL查询返回 {len(rows)} 行、{len(columns)} 列；"
            f"列名：{', '.join(columns)[:300]}；"
            f"{'结果可能被100行上限截断' if truncated else '结果未达到100行上限'}。"
        )
        expires_at = datetime.now(timezone.utc) + timedelta(
            days=RETENTION_DAYS
        )

        await self.repository.create_pending(
            result_id=result_id,
            thread_id=thread_id,
            run_id=run_id,
            tool_name=tool_name,
            object_key=object_key,
            summary=summary,
            result_format="sql_rows_v1",
            expires_at=expires_at,
            query_hash=query_hash,
        )

        try:
            await self.storage.put_json(object_key, data)
            await self.repository.mark_ready(result_id, len(data))
        except BaseException:
            try:
                await self.storage.remove(object_key)
            finally:
                await self.repository.mark_failed(result_id)
            raise

        preview = to_csv(columns, rows[:PREVIEW_ROWS])
        if len(preview) > 1200:
            preview = preview[:1200] + "\n[预览已截断]"

        return (
            f"{summary}\n"
            f"前 {min(PREVIEW_ROWS, len(rows))} 行预览：\n"
            f"{preview}\n"
            f"result_id={result_id}\n"
            "需要具体数据时调用 "
            "read_tool_result(result_id, offset, limit)，"
            "offset 从 0 开始，limit 最大 20。"
        )

    async def read_result(
        self,
        *,
        thread_id: str,
        result_id: str,
        offset: int,
        limit: int,
    ) -> str:
        if offset < 0 or not 1 <= limit <= MAX_PAGE_ROWS:
            raise ValueError("offset 必须大于等于 0，limit 必须在 1 到 20 之间")

        record = await self.repository.get_ready(
            result_id=result_id,
            thread_id=thread_id,
        )
        if record is None:
            raise FileNotFoundError("结果不存在、已过期或不属于当前会话")

        data = await self.storage.get_json(
            record["object_key"],
            max_bytes=MAX_SNAPSHOT_BYTES,
        )
        snapshot = json.loads(data)
        if snapshot.get("format") != "sql_rows_v1":
            raise ValueError("不支持的工具结果格式")

        columns = snapshot["columns"]
        all_rows = snapshot["rows"]
        selected = all_rows[offset:offset + limit]

        # 即使某一行特别宽，也严格控制本次进入模型的字符数。
        included: list[list[Any]] = []
        for row in selected:
            candidate = to_csv(columns, included + [row])
            if len(candidate) > MAX_READ_CHARS:
                break
            included.append(row)

        if not included and selected:
            return (
                "当前行内容超过单次读取上限。"
                "请重新查询更少的列或缩小数据范围。"
            )

        next_offset = offset + len(included)
        result = to_csv(columns, included)
        return (
            f"result_id={result_id}；行区间="
            f"[{offset}, {next_offset})；"
            f"共 {len(all_rows)} 行；"
            f"next_offset={next_offset if next_offset < len(all_rows) else '无'}；"
            f"原查询达到上限={snapshot['truncated']}\n"
            f"{result}"
        )

    async def delete_thread(self, thread_id: str) -> None:
        records = await self.repository.list_active_by_thread(thread_id)
        for record in records:
            await self.repository.mark_deleting(record["uuid"])
            await self.storage.remove(record["object_key"])
            await self.repository.soft_delete(record["uuid"])

    async def cleanup_expired(self, *, limit: int = 100) -> int:
        records = await self.repository.list_expired(limit=limit)
        for record in records:
            await self.repository.mark_deleting(record["uuid"])
            await self.storage.remove(record["object_key"])
            await self.repository.soft_delete(record["uuid"])
        return len(records)