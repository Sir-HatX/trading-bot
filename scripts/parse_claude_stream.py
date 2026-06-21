#!/usr/bin/env python3
"""
Converts Claude's --output-format stream-json to human-readable lines.
Reads NDJSON from stdin, writes annotated lines to stdout (flushed per line).

Handles both raw SSE content-block events and the higher-level CLI event format.
"""
import sys
import json


def print_tool(name: str, inp: dict):
    if name == "Read":
        path = inp.get("file_path") or inp.get("path", "")
        print(f"[READ]  {path}", flush=True)
    elif name == "Bash":
        cmd = (inp.get("command") or "").strip()[:120]
        if cmd and not cmd.startswith("echo "):
            print(f"[RUN]   {cmd}", flush=True)
    elif name == "Write":
        print(f"[WRITE] {inp.get('file_path', '')}", flush=True)
    elif name == "Edit":
        print(f"[EDIT]  {inp.get('file_path', '')}", flush=True)
    else:
        print(f"[TOOL]  {name}: {str(inp)[:80]}", flush=True)


def flush_text(buf: str):
    for line in buf.split("\n"):
        line = line.strip()
        if line:
            print(line, flush=True)


def main():
    text_buf: dict = {}   # block_index -> accumulated text
    tool_buf: dict = {}   # block_index -> {name, partial_json}

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue

        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            # Pass through anything that isn't JSON (e.g. claude stderr lines)
            print(raw, flush=True)
            continue

        t = ev.get("type", "")

        # ── Raw SSE content-block events (streaming) ──────────────────────
        if t == "content_block_start":
            idx = ev.get("index", 0)
            block = ev.get("content_block", {})
            if block.get("type") == "tool_use":
                tool_buf[idx] = {"name": block.get("name", ""), "partial": ""}

        elif t == "content_block_delta":
            idx = ev.get("index", 0)
            delta = ev.get("delta", {})
            dtype = delta.get("type", "")

            if dtype == "text_delta":
                text = delta.get("text", "")
                buf = text_buf.get(idx, "") + text
                # Flush completed lines immediately
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    if line.strip():
                        print(line, flush=True)
                text_buf[idx] = buf

            elif dtype == "input_json_delta":
                if idx in tool_buf:
                    tool_buf[idx]["partial"] += delta.get("partial_json", "")

        elif t == "content_block_stop":
            idx = ev.get("index", 0)
            # Flush remaining text for this block
            if idx in text_buf:
                remaining = text_buf.pop(idx, "")
                if remaining.strip():
                    print(remaining, flush=True)
            # Print completed tool call
            if idx in tool_buf:
                tb = tool_buf.pop(idx)
                try:
                    inp = json.loads(tb["partial"]) if tb["partial"] else {}
                except Exception:
                    inp = {}
                print_tool(tb["name"], inp)

        # ── Higher-level CLI event format ─────────────────────────────────
        elif t == "assistant":
            for block in ev.get("message", {}).get("content", []):
                btype = block.get("type", "")
                if btype == "text":
                    flush_text(block.get("text", ""))
                elif btype == "tool_use":
                    print_tool(block.get("name", ""), block.get("input", {}))

        elif t == "tool_use":
            print_tool(ev.get("name", ""), ev.get("input", {}))

        elif t == "tool_result":
            # Show first few lines of tool output so the user sees what was read
            content = ev.get("content", [])
            if isinstance(content, list):
                for item in content[:1]:
                    if item.get("type") == "text":
                        preview = item["text"].strip()
                        # Print up to 3 non-blank lines as a preview
                        shown = 0
                        for line in preview.split("\n"):
                            if line.strip():
                                print(f"    {line}", flush=True)
                                shown += 1
                                if shown >= 3:
                                    break

        elif t == "result":
            cost = ev.get("cost_usd") or ev.get("usage", {}).get("cost_usd", 0)
            sub = ev.get("subtype", "")
            if sub == "error":
                print(f"[ERROR] Claude returned an error: {ev.get('error', '')}", flush=True)
            else:
                print(f"[DONE]  Cost: ${float(cost or 0):.4f}", flush=True)

    # Final flush of any unfinished text buffers
    for buf in text_buf.values():
        if buf.strip():
            print(buf, flush=True)


if __name__ == "__main__":
    main()
