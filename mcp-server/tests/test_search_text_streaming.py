"""Bounded search producer work and truthful search results."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from atlas_aci.config import Config
from atlas_aci.enforcement import Enforcement, ToolError
from atlas_aci.tools.search_text import MAX_EVENT_BYTES, search_text


class SearchStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.config = Config(repo=self.repo, memex_root=self.root / "memex")
        self.enforcement = Enforcement(self.config)

    async def search(self, **kwargs):
        return await search_text(
            {"pattern": "needle", "scope": ".", **kwargs}, self.config, self.enforcement
        )

    async def test_exact_limit_and_more_than_limit(self):
        source = self.repo / "test.txt"
        source.write_text("needle\n")
        self.assertEqual(len((await self.search(limit=1))["matches"]), 1)
        self.assertNotIn("overflow", await self.search(limit=1))
        source.write_text("needle\nneedle\n")
        result = await self.search(limit=1)
        self.assertEqual(len(result["matches"]), 1)
        self.assertTrue(result["overflow"])

    async def test_long_line_is_returned_and_oversized_event_is_refused(self):
        source = self.repo / "test.txt"
        source.write_text("x" * 100_000 + "needle\n")
        result = await self.search()
        self.assertEqual(result["matches"][0]["col"], 100_001)
        self.assertEqual(result["matches"][0]["preview"], "x" * 120)
        source.write_text("x" * MAX_EVENT_BYTES + "needle\n")
        with self.assertRaises(ToolError) as caught:
            await self.search()
        self.assertEqual(caught.exception.code, "RESPONSE_TOO_LARGE")

    async def test_stops_after_first_excess_match(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        event = json.dumps(
            {
                "type": "match",
                "data": {
                    "path": {"text": str(self.repo / "a")},
                    "line_number": 1,
                    "lines": {"text": "needle"},
                    "submatches": [{"start": 0}],
                },
            }
        )
        fake = bin_dir / "rg"
        fake.write_text(f"#!/bin/sh\nprintf '%s\\n' '{event}' '{event}'\nexec sleep 30\n")
        fake.chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            result = await asyncio.wait_for(self.search(limit=1), timeout=3)
        self.assertTrue(result["overflow"])
        self.assertEqual(len(result["matches"]), 1)

    async def test_cancellation_reaps_child(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        pidfile = self.root / "pid"
        fake = bin_dir / "rg"
        fake.write_text(f"#!/bin/sh\necho $$ > '{pidfile}'\nexec sleep 30\n")
        fake.chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            task = asyncio.create_task(self.search())
            for _ in range(100):
                if pidfile.exists():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(pidfile.exists())
            pid = int(pidfile.read_text())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    async def test_mcp_projection_preserves_truncation(self):
        from atlas_aci.server import build_server_state, call_tool_result

        (self.repo / "test.txt").write_text("needle\nneedle\n")
        enforcement, memex, graph = build_server_state(self.config)
        result = await call_tool_result(
            "search_text",
            {"pattern": "needle", "scope": ".", "limit": 1},
            self.config,
            enforcement,
            memex,
            graph,
        )
        body = json.loads(result.content[0].text)
        self.assertFalse(result.isError)
        self.assertTrue(body["truncated"])
        self.assertEqual(len(body["matches"]), 1)

    async def test_timeout_kills_and_reaps_child(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        pidfile = self.root / "pid"
        fake = bin_dir / "rg"
        fake.write_text(f"#!/bin/sh\necho $$ > '{pidfile}'\nexec sleep 30\n")
        fake.chmod(0o755)
        real_wait_for = asyncio.wait_for
        with (
            patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}),
            patch(
                "atlas_aci.tools.search_text.asyncio.wait_for",
                new=lambda awaitable, timeout: real_wait_for(awaitable, 0.2),
            ),
            self.assertRaises(ToolError) as caught,
        ):
            await self.search()
        self.assertEqual(caught.exception.code, "TIMEOUT")
        pid = int(pidfile.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    async def test_ripgrep_no_match_and_failures_are_distinct(self):
        (self.repo / "test.txt").write_text("nothing here\n")
        self.assertEqual(await self.search(), {"matches": []})
        for args in ({"pattern": "["}, {"scope": "missing.txt"}):
            with self.subTest(args=args), self.assertRaises(ToolError) as caught:
                await self.search(**args)
            self.assertEqual(caught.exception.code, "SEARCH_FAILED")

    async def test_error_after_partial_matches_is_not_a_success(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        event = json.dumps(
            {
                "type": "match",
                "data": {
                    "path": {"text": str(self.repo / "a")},
                    "line_number": 1,
                    "lines": {"text": "needle"},
                    "submatches": [{"start": 0}],
                },
            }
        )
        fake = bin_dir / "rg"
        fake.write_text(f"#!/bin/sh\nprintf '%s\\n' '{event}'\nexit 2\n")
        fake.chmod(0o755)
        with (
            patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}),
            self.assertRaises(ToolError) as caught,
        ):
            await self.search()
        self.assertEqual(caught.exception.code, "SEARCH_FAILED")

    async def test_mcp_projection_reports_search_failure(self):
        from atlas_aci.server import build_server_state, call_tool_result

        (self.repo / "test.txt").write_text("needle\n")
        enforcement, memex, graph = build_server_state(self.config)
        result = await call_tool_result(
            "search_text",
            {"pattern": "[", "scope": "."},
            self.config,
            enforcement,
            memex,
            graph,
        )
        self.assertTrue(result.isError)
        self.assertEqual(json.loads(result.content[0].text)["error"], "SEARCH_FAILED")

    async def test_timeout_when_child_has_already_exited_reports_timeout(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock

        proc = SimpleNamespace(
            returncode=0,
            kill=Mock(side_effect=ProcessLookupError),
            communicate=AsyncMock(),
        )

        async def timeout(awaitable, timeout):
            awaitable.close()
            raise TimeoutError

        with (
            patch(
                "atlas_aci.tools.search_text.asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=proc),
            ),
            patch("atlas_aci.tools.search_text.asyncio.wait_for", new=timeout),
            self.assertRaises(ToolError) as caught,
        ):
            await self.search()
        self.assertEqual(caught.exception.code, "TIMEOUT")
        proc.communicate.assert_awaited_once()
