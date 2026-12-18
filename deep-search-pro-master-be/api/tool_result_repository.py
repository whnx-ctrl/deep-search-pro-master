"""工作台 MySQL 元数据，用于持久化保存 Agent 工具的执行结果"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

TOOL_RESULTS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS tool_results (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    uuid CHAR(36) NOT NULL,
    thread_uuid CHAR(36) NOT NULL,
    run_uuid CHAR(36) NOT NULL,
    tool_name VARCHAR(64) NOT NULL,
    query_hash CHAR(64) NULL,
    object_key VARCHAR(512) NOT NULL,
    summary TEXT NOT NULL,
    result_format VARCHAR(32) NOT NULL,
    size_bytes BIGINT UNSIGNED NOT NULL DEFAULT 0,
    result_status VARCHAR(16) NOT NULL,
    created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
        ON UPDATE CURRENT_TIMESTAMP(3),
    expires_at DATETIME(3) NOT NULL,
    deleted_at DATETIME(3) NULL DEFAULT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uk_tool_result_uuid (uuid),
    UNIQUE KEY uk_tool_result_object_key (object_key),
    KEY idx_tool_result_thread_id (thread_uuid, id),
    KEY idx_tool_result_expiry (expires_at, result_status),
    KEY idx_tool_result_cache (thread_uuid, query_hash, result_status, expires_at)
)
ENGINE=InnoDB DEFAULT CHARACTER SET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""


def utc_naive(value: datetime) -> datetime:
    """
    MySQL 的 DATETIME 存储 UTC 值，本身不带时区信息
    逻辑：把带时区的时间转换为 UTC，再移除 tzinfo，得到 naive 时间存入数据库
    """
    return value.astimezone(timezone.utc).replace(tzinfo=None)


class ToolResultRepository:
    """
    Agent 工具执行结果仓储层
    负责 tool_results 表的增改查、状态流转、过期清理、软删除
    工具实际返回的大文件存在 MinIO，本表只存元数据 + object_key 引用
    """
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def open(self) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(text(TOOL_RESULTS_TABLE_DDL))

    async def create_pending(
        self,
        *,
        result_id: str,
        thread_id: str,
        run_id: str,
        tool_name: str,
        object_key: str,
        summary: str,
        result_format: str,
        expires_at: datetime,
        query_hash: str,
    ) -> None:
        """
        创建一条待处理的工具结果记录，初始状态 pending
        :param result_id: 本条工具结果唯一 ID
        :param thread_id: 会话 thread uuid
        :param run_id: 单次 Agent 运行 run uuid
        :param tool_name: 工具名称
        :param object_key: MinIO 上存放结果文件的对象 key
        :param summary: 工具结果摘要
        :param result_format: 结果格式，如 csv / json / pdf
        :param expires_at: 记录过期时间，过期后可被清理
        """
        async with self._engine.begin() as connection:
            await connection.execute(
                text("""
                    INSERT INTO tool_results (
                        uuid, thread_uuid, run_uuid, tool_name, query_hash,
                        object_key, summary, result_format, size_bytes,
                        result_status, expires_at
                    ) VALUES (
                        :uuid, :thread_uuid, :run_uuid, :tool_name, :query_hash,
                        :object_key, :summary, :result_format, 0,
                        'pending', :expires_at
                    )
                """),
                {
                    "uuid": result_id,
                    "thread_uuid": thread_id,
                    "run_uuid": run_id,
                    "tool_name": tool_name,
                    "query_hash": query_hash,
                    "object_key": object_key,
                    "summary": summary,
                    "result_format": result_format,
                    "expires_at": utc_naive(expires_at),
                },
            )

    async def mark_ready(self, result_id: str, size_bytes: int) -> None:
        """
        标记工具结果就绪：文件已经成功上传到 MinIO
        仅 pending 且未删除的数据才允许更新
        :param result_id: 工具结果 ID
        :param size_bytes: 文件字节大小
        """
        async with self._engine.begin() as connection:
            result = await connection.execute(
                text("""
                    UPDATE tool_results
                    SET result_status = 'ready', size_bytes = :size_bytes
                    WHERE uuid = :uuid
                      AND result_status = 'pending'
                      AND deleted_at IS NULL
                """),
                {"uuid": result_id, "size_bytes": size_bytes},
            )
            if result.rowcount != 1:
                raise RuntimeError("工具结果状态更新失败")

    async def mark_failed(self, result_id: str) -> None:
        """标记工具结果执行失败"""
        async with self._engine.begin() as connection:
            await connection.execute(
                text("""
                    UPDATE tool_results
                    SET result_status = 'failed'
                    WHERE uuid = :uuid AND deleted_at IS NULL
                """),
                {"uuid": result_id},
            )

    async def find_cached(
        self,
        *,
        thread_id: str,
        query_hash: str,
    ) -> dict[str, Any] | None:
        async with self._engine.connect() as connection:
            result = await connection.execute(
                text("""
                    SELECT uuid, summary, object_key, expires_at
                    FROM tool_results
                    WHERE thread_uuid = :thread_uuid
                      AND query_hash = :query_hash
                      AND result_status = 'ready'
                      AND deleted_at IS NULL
                      AND expires_at > UTC_TIMESTAMP(3)
                    ORDER BY id DESC
                    LIMIT 1
                """),
                {
                    "thread_uuid": thread_id,
                    "query_hash": query_hash,
                },
            )
            row = result.mappings().first()
            return dict(row) if row else None

    async def get_ready(
        self,
        *,
        result_id: str,
        thread_id: str,
    ) -> dict[str, Any] | None:
        """
        查询一条可用的工具结果
        校验：归属会话正确、状态 ready、未删除、未过期
        :return: 元数据字典，不存在/不满足条件返回 None
        """
        async with self._engine.connect() as connection:
            result = await connection.execute(
                text("""
                    SELECT uuid, thread_uuid, object_key, summary,
                           result_format, size_bytes, expires_at
                    FROM tool_results
                    WHERE uuid = :uuid
                      AND thread_uuid = :thread_uuid
                      AND result_status = 'ready'
                      AND deleted_at IS NULL
                      AND expires_at > UTC_TIMESTAMP(3)
                    LIMIT 1
                """),
                {"uuid": result_id, "thread_uuid": thread_id},
            )
            row = result.mappings().first()
            return dict(row) if row else None

    async def list_active_by_thread(
        self,
        thread_id: str,
    ) -> list[dict[str, Any]]:
        """列出当前会话下所有未软删除的工具结果（只返回 id 和 object_key）"""
        async with self._engine.connect() as connection:
            result = await connection.execute(
                text("""
                    SELECT uuid, object_key
                    FROM tool_results
                    WHERE thread_uuid = :thread_uuid
                      AND deleted_at IS NULL
                    ORDER BY id
                """),
                {"thread_uuid": thread_id},
            )
            return [dict(row) for row in result.mappings()]

    async def mark_deleting(self, result_id: str) -> None:
        """标记进入删除流程：正在清理 MinIO 文件"""
        async with self._engine.begin() as connection:
            await connection.execute(
                text("""
                    UPDATE tool_results
                    SET result_status = 'deleting'
                    WHERE uuid = :uuid AND deleted_at IS NULL
                """),
                {"uuid": result_id},
            )

    async def soft_delete(self, result_id: str) -> None:
        """软删除：写入 deleted_at 时间戳，不物理删除数据库行"""
        async with self._engine.begin() as connection:
            await connection.execute(
                text("""
                    UPDATE tool_results
                    SET deleted_at = UTC_TIMESTAMP(3)
                    WHERE uuid = :uuid AND deleted_at IS NULL
                """),
                {"uuid": result_id},
            )

    async def list_expired(
        self,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """
        查询已经过期、还没软删的工具结果，用于后台定时回收任务
        :param limit: 单次查询上限，做防护，范围 1~1000
        """
        if not 1 <= limit <= 1000:
            raise ValueError("limit 必须在 1 到 1000 之间")

        async with self._engine.connect() as connection:
            result = await connection.execute(
                text("""
                    SELECT uuid, object_key
                    FROM tool_results
                    WHERE expires_at <= UTC_TIMESTAMP(3)
                      AND deleted_at IS NULL
                    ORDER BY id
                    LIMIT :limit
                """),
                {"limit": limit},
            )
            return [dict(row) for row in result.mappings()]
