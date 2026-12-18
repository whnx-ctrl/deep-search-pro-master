import json
import unittest
from unittest.mock import AsyncMock, patch

from api.tool_result_service import ToolResultService
from tools.db_tools import compact_sql_result, validate_query


class ToolResultServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repository = AsyncMock()
        self.storage = AsyncMock()
        self.service = ToolResultService(
            repository=self.repository,
            storage=self.storage,
        )

    async def test_short_result_does_not_store(self):
        result = await self.service.compact_or_store(
            thread_id="thread", run_id="run", tool_name="sql",
            query_hash="test-hash",
            columns=["value"], rows=[["hello"]], truncated=False,
        )
        self.assertIn("hello", result)
        self.repository.create_pending.assert_not_awaited()
        self.storage.put_json.assert_not_awaited()

    async def test_large_result_can_be_read_in_pages(self):
        rows = [[i, "x" * 80] for i in range(70)]
        result = await self.service.compact_or_store(
            thread_id="thread", run_id="run", tool_name="sql",
            query_hash="test-hash",
            columns=["id", "value"], rows=rows, truncated=True,
        )
        self.assertIn("result_id=", result)
        self.repository.create_pending.assert_awaited_once()
        self.repository.mark_ready.assert_awaited_once()
        object_key, data = self.storage.put_json.await_args.args
        self.assertTrue(object_key.startswith("tool-results/thread/"))
        self.assertEqual(json.loads(data)["rows"], rows)
        result_id = self.repository.create_pending.await_args.kwargs["result_id"]
        self.repository.get_ready.return_value = {"object_key": object_key}
        self.storage.get_json.return_value = data
        page = await self.service.read_result(
            thread_id="thread", result_id=result_id, offset=5, limit=2,
        )
        self.assertIn("[5, 7)", page)
        self.assertIn("next_offset=7", page)
        self.repository.get_ready.assert_awaited_with(
            result_id=result_id, thread_id="thread",
        )

    async def test_upload_failure_marks_failed(self):
        self.storage.put_json.side_effect = RuntimeError("storage down")
        with self.assertRaisesRegex(RuntimeError, "storage down"):
            await self.service.compact_or_store(
                thread_id="thread", run_id="run", tool_name="sql",
                query_hash="test-hash",
                columns=["value"], rows=[["x" * 5000]], truncated=False,
            )
        self.storage.remove.assert_awaited_once()
        self.repository.mark_failed.assert_awaited_once()

    async def test_cache_hit_skips_business_database(self):
        self.repository.find_cached.return_value = {
            "uuid": "cached-result", "summary": "已有快照",
        }
        with (
            patch("tools.db_tools.get_tool_result_service", return_value=self.service),
            patch("tools.db_tools.get_thread_context", return_value="thread"),
            patch("tools.db_tools.get_run_context", return_value="run"),
            patch("tools.db_tools.get_db_config", return_value={"database": "business"}),
            patch("tools.db_tools.query_rows") as query_rows,
        ):
            result = await compact_sql_result("SELECT * FROM products", "execute_sql_query")

        self.assertIn("cached-result", result)
        query_rows.assert_not_called()
        self.repository.find_cached.assert_awaited_once()


class SqlLimitTests(unittest.TestCase):
    def test_probe_fetches_one_extra_row(self):
        query = validate_query("SELECT * FROM products", {"products"}, 101)
        self.assertIn("LIMIT 101", query)
        query = validate_query("SELECT * FROM products LIMIT 20", {"products"}, 101)
        self.assertIn("LIMIT 20", query)
