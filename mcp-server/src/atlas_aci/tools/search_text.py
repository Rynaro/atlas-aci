"""search_text — ripgrep-backed regex search with mechanical match cap."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import time
from asyncio import IncompleteReadError, LimitOverrunError
from pathlib import Path
from typing import Any

from atlas_aci.config import Config
from atlas_aci.enforcement import Enforcement, ToolError

PREVIEW_MAX_CHARS = 120
# Bound a single rg JSON event as well as the number of matches.
MAX_EVENT_BYTES = 1024 * 1024


async def search_text(
    args: dict[str, Any],
    config: Config,
    enforcement: Enforcement,
) -> dict[str, Any]:
    start_t = time.monotonic()
    pattern = args["pattern"]
    scope = args["scope"]
    regex = bool(args.get("regex", True))
    requested_limit = int(args.get("limit", config.max_matches_per_search))
    limit = enforcement.cap_matches(requested_limit)

    if not shutil.which("rg"):
        raise ToolError(
            "INDEX_UNAVAILABLE",
            "ripgrep (rg) is not installed on PATH.",
            "different_tool",
        )

    # Build the rg command. --json gives us structured output; we'll parse line-by-line.
    # The pattern is user data: it is passed as the value of `-e` and every path follows `--`, so
    # no pattern or scope value can ever be parsed as a ripgrep option (`--pre=PROG` and
    # `--hostname-bin=PROG` run programs; `-f FILE` reads a file as patterns).
    cmd = [
        "rg",
        "--json",
        "--max-count",
        str(limit + 1),  # +1 so we can detect overflow
        "--smart-case",
    ]
    if not regex:
        cmd.append("--fixed-strings")

    # Resolve scope relative to repo
    scope_path = Path(scope) if Path(scope).is_absolute() else config.repo / scope
    enforcement.assert_path_in_repo(scope_path)

    # rg accepts either a directory or a glob; if scope contains globbing chars,
    # let the shell-side rg handle it via -g (a glob is the value of -g, never an option)
    if any(c in scope for c in "*?[]"):
        cmd.extend(["-g", scope, "-e", pattern, "--", str(config.repo)])
    else:
        cmd.extend(["-e", pattern, "--", str(scope_path)])

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        # Diagnostics were never returned; discard them to avoid a second unbounded pipe.
        stderr=asyncio.subprocess.DEVNULL,
        cwd=str(config.repo),
        limit=MAX_EVENT_BYTES,
    )
    matches: list[dict[str, Any]] = []

    async def collect() -> None:
        assert proc.stdout is not None
        while True:
            try:
                line = await proc.stdout.readuntil(b"\n")
            except IncompleteReadError as exc:
                line = exc.partial
                if not line:
                    break
            except LimitOverrunError as exc:
                raise ToolError(
                    "RESPONSE_TOO_LARGE",
                    "A search result exceeded the maximum event size. Use a narrower scope.",
                    "narrower_scope",
                ) from exc
            if len(line) > MAX_EVENT_BYTES:
                raise ToolError(
                    "RESPONSE_TOO_LARGE",
                    "A search result exceeded the maximum event size. Use a narrower scope.",
                    "narrower_scope",
                )
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") != "match":
                continue
            data = event["data"]
            path_text = data["path"].get("text", "")
            if not path_text:
                continue
            try:
                rel_path = str(Path(path_text).relative_to(config.repo))
            except ValueError:
                rel_path = path_text
            text = data["lines"].get("text", "").rstrip("\n")
            for sub in data.get("submatches", []):
                matches.append(
                    {
                        "path": rel_path,
                        "line": data["line_number"],
                        "col": sub["start"] + 1,
                        "preview": text[:PREVIEW_MAX_CHARS],
                    }
                )
                if len(matches) > limit:
                    return
        code = await proc.wait()
        if code not in (0, 1):
            raise ToolError(
                "SEARCH_FAILED",
                "Search failed. Check the pattern and scope, then retry.",
                "none",
            )

    try:
        await asyncio.wait_for(collect(), timeout=15.0)
    except TimeoutError as e:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        raise ToolError(
            "TIMEOUT",
            "Search exceeded 15s. Use a narrower scope or a more specific pattern.",
            "narrower_scope",
        ) from e
    except BaseException:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        raise
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        # Drain the bounded StreamReader and reap the child, including after an early match cap.
        await proc.communicate()

    overflow = len(matches) > limit
    matches = matches[:limit]

    result: dict[str, Any] = {"matches": matches}
    if overflow:
        result["overflow"] = True
        result["message"] = (
            f"Search hit the cap of {limit} matches. Narrow scope or use search_symbol."
        )

    bytes_out = sum(len(m["preview"]) + len(m["path"]) for m in matches)
    enforcement.record(
        tool="search_text",
        args=args,
        bytes_out=bytes_out,
        duration_ms=int((time.monotonic() - start_t) * 1000),
        overflow=overflow,
    )
    return result
