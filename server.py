#!/usr/bin/env python3
"""
Meetily MCP Server
==================
Reads meeting transcripts and AI summaries directly from the Meetily v0.3.0
SQLite database. No backend process required — works whenever the Meetily
app has been used (database persists on disk).

Database location (first match wins):
  1. MEETILY_DB_PATH environment variable
  2. macOS: ~/Library/Application Support/com.meetily.ai/meeting_minutes.sqlite
  3. Linux: $XDG_DATA_HOME/com.meetily.ai/meeting_minutes.sqlite (default ~/.local/share)

Tools:
  list_meetings           — list all recorded meetings
  search_meetings(query)  — keyword search across transcripts
  get_meeting_transcript  — full transcript for a meeting
  get_meeting_summary     — AI-generated summary for a meeting
  browse_all_summaries    — all summaries in one call (semantic search enabler)
"""

import asyncio
import json
import sqlite3
import os
from pathlib import Path
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp import types

# ---------------------------------------------------------------------------
# Database location
# ---------------------------------------------------------------------------

def _default_db_path() -> Path:
    env = os.environ.get("MEETILY_DB_PATH")
    if env:
        return Path(env).expanduser()
    mac = Path.home() / "Library" / "Application Support" / "com.meetily.ai" / "meeting_minutes.sqlite"
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    linux = data_home / "com.meetily.ai" / "meeting_minutes.sqlite"
    for candidate in (mac, linux):
        if candidate.exists():
            return candidate
    return mac if os.uname().sysname == "Darwin" else linux


DB_PATH = _default_db_path()
SPEAKERS_FILE = "speakers.json"
SPEAKERS_FORMAT_VERSION = 1


def _get_db() -> sqlite3.Connection:
    if not DB_PATH.exists():
        raise FileNotFoundError(
            f"Meetily database not found at {DB_PATH}. "
            "Open the Meetily app and record at least one meeting."
        )
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


async def _run_query(fn):
    """Run a blocking sqlite call in a thread pool so we don't block the event loop."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, fn)


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

app = Server("meetily-meetings")


@app.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="list_meetings",
            description=(
                "List all recorded meetings stored in the Meetily app. "
                "Returns meeting IDs, titles and creation dates. "
                "Use this first to discover available meetings before searching or reading."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="search_meetings",
            description=(
                "Search all meeting transcripts for a keyword or phrase. "
                "Returns matching excerpts with surrounding context and the meeting they belong to. "
                "Useful for quickly locating which meetings contain discussion about a specific topic, "
                "person, project, or decision."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search term or phrase to find in meeting transcripts",
                    }
                },
                "required": ["query"],
            },
        ),
        types.Tool(
            name="get_meeting_transcript",
            description=(
                "Retrieve the full verbatim transcript of a specific meeting. "
                "The transcript is returned as ordered segments with timestamps. "
                "When available, lines start with automatic speaker labels such as "
                "'Speaker 2:' or 'Speaker 1 + Speaker 3:' (voice detection, not names). "
                "Use when you need the exact wording of what was said."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "meeting_id": {
                        "type": "string",
                        "description": "Meeting ID from list_meetings or search_meetings",
                    }
                },
                "required": ["meeting_id"],
            },
        ),
        types.Tool(
            name="get_meeting_summary",
            description=(
                "Retrieve the AI-generated summary for a specific meeting. "
                "Includes: session summary, key items & decisions, action items, "
                "next steps, critical deadlines, and participants. "
                "Much shorter than the full transcript — use this for a quick overview."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "meeting_id": {
                        "type": "string",
                        "description": "Meeting ID from list_meetings or search_meetings",
                    }
                },
                "required": ["meeting_id"],
            },
        ),
        types.Tool(
            name="browse_all_summaries",
            description=(
                "Fetch AI-generated summaries for ALL meetings in one call. "
                "Use this for semantic / conceptual search: ask a question in natural language "
                "and this tool provides enough context for you to identify which meetings "
                "are relevant — without needing an exact keyword match. "
                "NOTE: slow and token-heavy when there are many meetings. "
                "Prefer search_meetings when you have a specific keyword to match."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
    ]


# ---------------------------------------------------------------------------
# Tool dispatch
# ---------------------------------------------------------------------------

@app.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
    try:
        if name == "list_meetings":
            return await _list_meetings()
        elif name == "search_meetings":
            query = arguments.get("query", "").strip()
            if not query:
                return _error("query must not be empty")
            return await _search_meetings(query)
        elif name == "get_meeting_transcript":
            meeting_id = arguments.get("meeting_id", "").strip()
            if not meeting_id:
                return _error("meeting_id must not be empty")
            return await _get_transcript(meeting_id)
        elif name == "get_meeting_summary":
            meeting_id = arguments.get("meeting_id", "").strip()
            if not meeting_id:
                return _error("meeting_id must not be empty")
            return await _get_summary(meeting_id)
        elif name == "browse_all_summaries":
            return await _browse_all_summaries()
        else:
            return _error(f"Unknown tool: {name}")
    except FileNotFoundError as exc:
        return _error(str(exc))
    except Exception as exc:
        return _error(f"Unexpected error: {exc}")


def _error(msg: str) -> list[types.TextContent]:
    return [types.TextContent(type="text", text=f"ERROR: {msg}")]


def _ok(text: str) -> list[types.TextContent]:
    return [types.TextContent(type="text", text=text)]


# ---------------------------------------------------------------------------
# list_meetings
# ---------------------------------------------------------------------------

async def _list_meetings() -> list[types.TextContent]:
    def query():
        with _get_db() as conn:
            return conn.execute(
                "SELECT id, title, created_at FROM meetings ORDER BY created_at DESC"
            ).fetchall()

    rows = await _run_query(query)
    if not rows:
        return _ok("No meetings found.")

    lines = ["# Recorded meetings\n"]
    for r in rows:
        lines.append(f"- **{r['title']}**  (id: `{r['id']}`, created: {r['created_at']})")
    return _ok("\n".join(lines))


# ---------------------------------------------------------------------------
# search_meetings
# ---------------------------------------------------------------------------

async def _search_meetings(query: str) -> list[types.TextContent]:
    pattern = f"%{query.lower()}%"

    def query_db():
        with _get_db() as conn:
            # Search segment-level transcripts
            rows = conn.execute("""
                SELECT m.id, m.title, t.transcript, t.timestamp
                FROM meetings m
                JOIN transcripts t ON m.id = t.meeting_id
                WHERE LOWER(t.transcript) LIKE ?
                ORDER BY m.created_at DESC
            """, (pattern,)).fetchall()

            # Also search full transcript chunks (no duplicate meetings)
            chunk_rows = conn.execute("""
                SELECT m.id, m.title, tc.transcript_text
                FROM meetings m
                JOIN transcript_chunks tc ON m.id = tc.meeting_id
                WHERE LOWER(tc.transcript_text) LIKE ?
                  AND m.id NOT IN (
                      SELECT DISTINCT meeting_id FROM transcripts
                      WHERE LOWER(transcript) LIKE ?
                  )
                ORDER BY m.created_at DESC
            """, (pattern, pattern)).fetchall()

            return rows, chunk_rows

    rows, chunk_rows = await _run_query(query_db)

    if not rows and not chunk_rows:
        return _ok(f'No matches found for: "{query}"')

    ctx_radius = 120
    seen: dict[str, list[str]] = {}

    def extract_context(text: str) -> str:
        idx = text.lower().find(query.lower())
        if idx == -1:
            return ""
        start = max(0, idx - ctx_radius)
        end = min(len(text), idx + len(query) + ctx_radius)
        snippet = text[start:end]
        if start > 0:
            snippet = "..." + snippet
        if end < len(text):
            snippet += "..."
        return snippet

    for r in rows:
        mid, title, transcript, ts = r["id"], r["title"], r["transcript"], r["timestamp"]
        ctx = extract_context(transcript)
        if mid not in seen:
            seen[mid] = [f"## {title}", f"meeting_id: {mid}"]
        entry = f"  > {ctx}"
        if ts:
            entry += f"  _(at {ts})_"
        seen[mid].append(entry)

    for r in chunk_rows:
        mid, title, text = r["id"], r["title"], r["transcript_text"]
        ctx = extract_context(text)
        if mid not in seen:
            seen[mid] = [f"## {title}", f"meeting_id: {mid}"]
        seen[mid].append(f"  > {ctx}")

    lines = [f'# Search results for "{query}"\n']
    for block in seen.values():
        lines.extend(block)
        lines.append("")
    return _ok("\n".join(lines))


# ---------------------------------------------------------------------------
# get_meeting_transcript
# ---------------------------------------------------------------------------

async def _get_transcript(meeting_id: str) -> list[types.TextContent]:
    def query():
        with _get_db() as conn:
            meeting = conn.execute(
                "SELECT id, title, created_at, folder_path FROM meetings WHERE id = ?", (meeting_id,)
            ).fetchone()
            if not meeting:
                return None, []
            segs = conn.execute("""
                SELECT id, transcript, timestamp, audio_start_time
                FROM transcripts
                WHERE meeting_id = ?
                ORDER BY rowid
            """, (meeting_id,)).fetchall()
            return meeting, segs

    meeting, segs = await _run_query(query)
    if not meeting:
        return _error(f"Meeting not found: {meeting_id}")

    speakers = _speaker_labels(meeting["folder_path"])
    lines = [f"# Transcript: {meeting['title']}",
             f"_Recorded: {meeting['created_at']}_"]
    if speakers:
        lines.append(
            "_Speaker labels come from automatic voice detection (speakers.json). "
            "They are not names, and similar voices may share one label._"
        )
    lines.append("")

    if not segs:
        lines.append("_(No transcript segments found)_")
        return _ok("\n".join(lines))

    for seg in segs:
        text = (seg["transcript"] or "").strip()
        if not text:
            continue
        label = " + ".join(f"Speaker {n}" for n in speakers.get(seg["id"], []))
        if label:
            text = f"{label}: {text}"
        ts = seg["timestamp"] or ""
        lines.append(f"**[{ts}]** {text}" if ts else text)

    return _ok("\n".join(lines))


def _speaker_labels(folder_path: str | None) -> dict[str, list[int]]:
    """Transcript ID -> speaker numbers from speakers.json (Meetily custom build).

    Labels are keyed by transcript ID, so they are ignored automatically after a
    retranscription that replaced the transcript rows.
    """
    if not folder_path:
        return {}
    path = Path(folder_path) / SPEAKERS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != SPEAKERS_FORMAT_VERSION:
        return {}
    labels: dict[str, list[int]] = {}
    for segment in data.get("segments", []):
        if not isinstance(segment, dict):
            continue
        transcript_id = segment.get("transcript_id")
        numbers = [n for n in segment.get("speakers", []) if isinstance(n, int)]
        if isinstance(transcript_id, str) and numbers:
            labels[transcript_id] = numbers
    return labels


# ---------------------------------------------------------------------------
# get_meeting_summary
# ---------------------------------------------------------------------------

async def _get_summary(meeting_id: str) -> list[types.TextContent]:
    def query():
        with _get_db() as conn:
            meeting = conn.execute(
                "SELECT title FROM meetings WHERE id = ?", (meeting_id,)
            ).fetchone()
            if not meeting:
                return None, None, None

            # Prefer new markdown notes (v0.3.0)
            note = conn.execute(
                "SELECT notes_markdown FROM meeting_notes WHERE meeting_id = ?",
                (meeting_id,)
            ).fetchone()

            # Fall back to summary_processes result (older format)
            proc = conn.execute(
                "SELECT status, result FROM summary_processes WHERE meeting_id = ?",
                (meeting_id,)
            ).fetchone()

            return meeting, note, proc

    meeting, note, proc = await _run_query(query)

    if not meeting:
        return _error(f"Meeting not found: {meeting_id}")

    title = meeting["title"]

    # v0.3.0 markdown notes
    if note and note["notes_markdown"]:
        return _ok(f"# Summary: {title}\n\n{note['notes_markdown']}")

    # Legacy JSON result
    if proc:
        status = (proc["status"] or "").lower()
        if status in ("processing", "pending", "started"):
            return _ok("Summary is still being generated. Try again in a moment.")
        if status in ("failed", "error"):
            return _ok(
                f"Summary not available for **{title}**.\n"
                "Open the meeting in Meetily and click Summarize to generate one."
            )
        if status == "completed" and proc["result"]:
            import json
            try:
                data = json.loads(proc["result"])
                if isinstance(data, str):
                    data = json.loads(data)
                lines = [f"# Summary: {title}\n"]
                # New format: {"markdown": "..."}
                if isinstance(data, dict) and "markdown" in data:
                    lines.append(data["markdown"])
                    return _ok("\n".join(lines))
                section_order = data.get("_section_order", [])
                keys = section_order or [k for k in data if k not in {"MeetingName", "_section_order"}]
                for key in keys:
                    section = data.get(key)
                    if not isinstance(section, dict):
                        continue
                    sec_title = section.get("title", key.replace("_", " ").title())
                    blocks = section.get("blocks", [])
                    if not blocks:
                        continue
                    lines.append(f"## {sec_title}")
                    for block in blocks:
                        if isinstance(block, str):
                            lines.append(f"- {block}")
                        elif isinstance(block, dict):
                            text = (block.get("content") or block.get("text")
                                    or block.get("description") or str(block))
                            lines.append(f"- {text}")
                    lines.append("")
                return _ok("\n".join(lines))
            except Exception:
                pass

    return _ok(
        f"No summary available for **{title}**.\n"
        "Open the meeting in Meetily and click Summarize to generate one."
    )


# ---------------------------------------------------------------------------
# browse_all_summaries
# ---------------------------------------------------------------------------

async def _browse_all_summaries() -> list[types.TextContent]:
    def query():
        with _get_db() as conn:
            meetings = conn.execute(
                "SELECT id, title, created_at FROM meetings ORDER BY created_at DESC"
            ).fetchall()

            notes = {r["meeting_id"]: r["notes_markdown"] for r in conn.execute(
                "SELECT meeting_id, notes_markdown FROM meeting_notes"
            ).fetchall()}

            procs = {r["meeting_id"]: dict(r) for r in conn.execute(
                "SELECT meeting_id, status, result FROM summary_processes"
            ).fetchall()}

            return meetings, notes, procs

    meetings, notes, procs = await _run_query(query)

    if not meetings:
        return _ok("No meetings found.")

    lines = ["# All meeting summaries\n"]
    import json

    for m in meetings:
        mid, title, created = m["id"], m["title"], m["created_at"]
        lines.append(f"---\n## {title}")
        lines.append(f"meeting_id: {mid}")
        if created:
            lines.append(f"recorded: {created}")

        # v0.3.0 markdown
        if mid in notes and notes[mid]:
            lines.append("")
            lines.append(notes[mid])
            lines.append("")
            continue

        # Legacy JSON
        proc = procs.get(mid)
        if not proc:
            lines.append("_(no summary)_\n")
            continue

        status = (proc.get("status") or "").lower()
        if status in ("processing", "pending", "started"):
            lines.append("_(summary still processing)_\n")
            continue
        if status != "completed" or not proc.get("result"):
            lines.append("_(no summary)_\n")
            continue

        try:
            data = json.loads(proc["result"])
            if isinstance(data, str):
                data = json.loads(data)
            # New format: {"markdown": "..."}
            if isinstance(data, dict) and "markdown" in data:
                lines.append("")
                lines.append(data["markdown"])
                lines.append("")
                continue
            section_order = data.get("_section_order", [])
            keys = section_order or [k for k in data if k not in {"MeetingName", "_section_order"}]
            has_content = False
            for key in keys:
                section = data.get(key)
                if not isinstance(section, dict):
                    continue
                blocks = section.get("blocks", [])
                if not blocks:
                    continue
                sec_title = section.get("title", key.replace("_", " ").title())
                lines.append(f"\n### {sec_title}")
                has_content = True
                for block in blocks:
                    if isinstance(block, str):
                        lines.append(f"- {block}")
                    elif isinstance(block, dict):
                        text = (block.get("content") or block.get("text")
                                or block.get("description") or str(block))
                        lines.append(f"- {text}")
            if not has_content:
                lines.append("_(no summary)_")
        except Exception:
            lines.append("_(could not parse summary)_")

        lines.append("")

    return _ok("\n".join(lines))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await app.run(
            read_stream,
            write_stream,
            app.create_initialization_options(),
        )


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
