"""Readable, bounded transcripts for structured authoring-agent event streams."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

TOOL_INPUT_LIMIT = 4 * 1024
TOOL_RESULT_LIMIT = 64 * 1024


def _json(value: Any, *, pretty: bool = True) -> str:
    separators = None if pretty else (",", ":")
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            indent=2 if pretty else None,
            separators=separators,
            sort_keys=True,
            default=str,
        )
    except (TypeError, ValueError):
        return repr(value)


def _utf8_prefix(text: str, limit: int) -> str:
    """Keep a UTF-8-safe prefix and report the exact number of omitted bytes."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text
    prefix = raw[:limit].decode("utf-8", errors="ignore")
    kept = len(prefix.encode("utf-8"))
    return f"{prefix}\n[... omitted {len(raw) - kept} bytes ...]"


def _utf8_head_tail(text: str, limit: int) -> str:
    """Keep UTF-8-safe equal-sized ends and report the exact omitted byte count."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text
    head_target = limit // 2
    tail_target = limit - head_target
    head = raw[:head_target].decode("utf-8", errors="ignore")
    tail = raw[-tail_target:].decode("utf-8", errors="ignore")
    kept = len(head.encode("utf-8")) + len(tail.encode("utf-8"))
    return f"{head}\n[... omitted {len(raw) - kept} bytes ...]\n{tail}"


def _section(label: str, body: str | None = None) -> str:
    if not body:
        return f"[{label}]\n"
    return f"[{label}]\n{body.rstrip()}\n"


def _line(label: str, detail: str | None = None) -> str:
    return f"[{label}]{' ' + detail if detail else ''}\n"


def _byte_len(value: Any) -> int:
    text = value if isinstance(value, str) else _json(value, pretty=False)
    return len(text.encode("utf-8", errors="replace"))


def _diagnostic_value(value: Any) -> Any:
    """Redact private-reasoning fields before rendering an unfamiliar event."""
    if isinstance(value, list):
        return [_diagnostic_value(item) for item in value]
    if not isinstance(value, dict):
        return value

    block_type = str(value.get("type", "")).lower()
    if block_type in {"thinking", "redacted_thinking"}:
        return {"type": block_type, "content": "[omitted]"}

    redacted: dict[str, Any] = {}
    for key, item in value.items():
        if key.lower() in {"thinking", "reasoning_content", "encrypted_content", "signature"}:
            redacted[key] = "[omitted]"
        else:
            redacted[key] = _diagnostic_value(item)
    return redacted


def _diagnostic_json(value: Any) -> str:
    try:
        return _json(_diagnostic_value(value), pretty=False)
    except Exception:
        return "[unrenderable event omitted]"


def _command_input(command: str) -> str:
    """Render a shell command without reproducing an embedded apply_patch body."""
    if "apply_patch" in command and "*** Begin Patch" in command:
        paths = [
            line.strip()
            for line in command.splitlines()
            if line.lstrip().startswith(("*** Add File:", "*** Update File:", "*** Delete File:"))
        ]
        summary = "apply_patch (body omitted)"
        if paths:
            summary += "\n" + "\n".join(f"- {path}" for path in paths)
        return _utf8_prefix(summary, TOOL_INPUT_LIMIT)
    return _utf8_prefix(command, TOOL_INPUT_LIMIT)


def _tool_input(name: str, value: Any) -> str:
    """Render tool input without reproducing file bodies or patches."""
    if not isinstance(value, dict):
        text = value if isinstance(value, str) else _json(value)
        return _utf8_prefix(text, TOOL_INPUT_LIMIT)

    kind = name.rsplit("__", 1)[-1].lower()
    if kind in {
        "edit",
        "edit_file",
        "write",
        "write_file",
        "multiedit",
        "multi_edit",
        "notebookedit",
        "notebook_edit",
        "applypatch",
        "apply_patch",
    }:
        summary: dict[str, Any] = {}
        for key in (
            "Path",
            "file_path",
            "path",
            "notebook_path",
            "cell_id",
            "edit_mode",
            "replace_all",
            "Overwrite",
            "Append",
        ):
            if key in value:
                summary[key] = value[key]
        for key in ("Target", "Replacement", "Content", "old_string", "new_string", "content", "new_source", "patch"):
            if key in value:
                summary[f"{key}_bytes"] = _byte_len(value[key])
        edits = value.get("edits")
        if isinstance(edits, list):
            summary["edit_count"] = len(edits)
            summary["edits"] = [
                {
                    "old_string_bytes": _byte_len(edit.get("old_string", "")),
                    "new_string_bytes": _byte_len(edit.get("new_string", "")),
                    **({"replace_all": edit["replace_all"]} if "replace_all" in edit else {}),
                }
                for edit in edits
                if isinstance(edit, dict)
            ]
        return _utf8_prefix(_json(summary), TOOL_INPUT_LIMIT)

    return _utf8_prefix(_json(value), TOOL_INPUT_LIMIT)


def _content_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, dict) and item.get("type") in {"image", "audio"}:
                parts.append(f"[{item['type']} result omitted]")
            else:
                parts.append(_json(item))
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict) and value.get("type") == "text" and isinstance(value.get("text"), str):
        return value["text"]
    return _json(value)


def _pi_text(content: Any) -> str:
    """Read only display text from Pi message and tool-result content."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        block["text"]
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    )


def _pi_thinking_preview(content: Any) -> str:
    """Bound the visible thinking for one completed assistant message."""
    if not isinstance(content, list):
        return ""
    text = "\n".join(
        block["thinking"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "thinking"
        and not block.get("redacted")
        and isinstance(block.get("thinking"), str)
    ).strip()
    if len(text) <= 200:
        return text
    return f"{text[:90]}\n...\n{text[-90:]}"


def _pi_tool_args(value: Any) -> Any:
    """Keep tool arguments readable while omitting opaque Pi content blocks and signatures."""
    if isinstance(value, list):
        return [_pi_tool_args(item) for item in value]
    if not isinstance(value, dict):
        return value
    if value.get("type") in ("image", "audio", "thinking", "redacted_thinking"):
        return {"type": value["type"], "content": "[omitted]"}
    return {
        key: _pi_tool_args(item)
        for key, item in value.items()
        if not key.lower().endswith("signature")
        and key.lower() not in {"thinking", "reasoning", "reasoning_content", "encrypted_content"}
    }


def _pi_message_error(message: dict) -> str | None:
    if message.get("stopReason") == "length":
        return "Pi response truncated at the model's output token limit"
    error = message.get("errorMessage")
    if isinstance(error, str) and error.strip():
        return _utf8_prefix(error, TOOL_INPUT_LIMIT)
    if message.get("stopReason") == "aborted":
        return "Pi run aborted"
    if message.get("stopReason") == "error":
        return "Pi inference failed"
    return None


class AgentTranscriptRenderer:
    """Turn agent JSONL into one stable, human-readable transcript.

    The renderer is deliberately line-oriented so the same instance works for a host CLI and for a
    Bubble command whose plain-text bootstrap output precedes the inner agent's JSONL stream.
    """

    def __init__(self, provider: str, on_rate_limit: Callable[[dict[str, Any]], object] | None = None):
        self.provider = provider
        # Called with each Claude `rate_limit_info.unifiedWindows` object (per window: `utilization`
        # as a 0-1 fraction and `resetsAt` in unix seconds). Its failure never affects rendering.
        self._on_rate_limit = on_rate_limit
        self.active = False
        self._tools: dict[str, str] = {}
        self._started: set[str] = set()
        self._agy_text: dict[int, list[str]] = {}
        self._pi_thinking = False
        self.pi_retries_exhausted = False
        self.saw_assistant = False
        self._grok_thought: list[str] = []
        self._grok_text: list[str] = []
        self._grok_turn_usage: dict[str, int] = {}
        self._grok_completed = False
        self._last_assistant: str | None = None
        self._last_plan: tuple[tuple[str, bool], ...] | None = None
        self.saw_work = False
        self.session_id: str | None = None  # Claude Code's own id, which `claude --resume` takes
        self.terminal_failure_text: str | None = None
        self.terminal_failure_final = False
        self.compactions = 0
        self.usage: dict[str, int] = {}
        # The `status` of Claude Code's latest `rate_limit_event` (`allowed`, `allowed_warning`, or a
        # refusal such as `rejected`); None until one is seen. Codex has no equivalent event.
        self.rate_limit_status: str | None = None

    @property
    def final_text(self) -> str | None:
        """The agent's last top-level message (or its result text), as the transcript shows it."""
        return self._last_assistant

    def render_line(self, raw: str) -> str:
        if self.provider == "pi":
            return self._render_pi_line(raw)
        if self.provider not in {"codex", "claude", "agy", "grok"}:
            return raw
        stripped = raw.strip()
        if not stripped.startswith("{"):
            return raw
        try:
            event = json.loads(stripped)
        except Exception:
            return raw
        if not isinstance(event, dict):
            return raw

        kind, subtype = event.get("type"), event.get("subtype")
        if kind in {"context.compacted", "context_compacted", "thread.compacted", "auto_compact_completed"} or (
            kind == "system" and subtype == "compact_boundary"
        ):
            self.active = True
            self.compactions += 1
            return _line("compaction", f"{self.provider}; count={self.compactions}")
        if kind in {"turn.completed", "result"} and isinstance(event.get("usage"), dict):
            self.usage = {
                key: value
                for key, value in event["usage"].items()
                if key
                in {
                    "input_tokens",
                    "output_tokens",
                    "cached_input_tokens",
                    "reasoning_output_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                }
                and type(value) is int
            }

        try:
            if self.provider == "codex":
                rendered = self._render_codex(event)
            elif self.provider == "agy":
                rendered = self._render_agy(event)
            elif self.provider == "grok":
                rendered = self._render_grok(event)
            else:
                rendered = self._render_claude(event)
        except Exception:
            if self.active:
                return _line(
                    f"{self.provider} malformed event",
                    _utf8_prefix(_diagnostic_json(event), TOOL_INPUT_LIMIT),
                )
            return raw
        if rendered is not None:
            return rendered
        if not self.active:
            return raw
        kind = str(event.get("event") or event.get("type") or "unknown")
        subtype = event.get("subtype")
        if subtype:
            kind += f"/{subtype}"
        return _line(f"{self.provider} event {kind}", _utf8_prefix(_diagnostic_json(event), TOOL_INPUT_LIMIT))

    def _finalize_pi_error(self) -> None:
        """At EOF an unresolved Pi error is final, including on older streams without settlement."""
        self.terminal_failure_final = bool(self.terminal_failure_text)

    def _render_pi_line(self, raw: str) -> str:
        stripped = raw.lstrip()
        if not stripped.startswith(("{", "[")) or re.match(r"\[[A-Za-z][A-Za-z0-9_. -]*\]", stripped):
            bounded = _utf8_prefix(raw, TOOL_RESULT_LIMIT)
            return bounded if bounded == raw else bounded + "\n"
        try:
            event = json.loads(stripped)
            if not isinstance(event, dict):
                return _line("pi malformed event")
            rendered = self._render_pi(event)
        except (ValueError, TypeError, RecursionError):
            return _line("pi malformed event")
        if rendered is not None:
            self.active = True
            return rendered
        kind = event.get("type")
        if isinstance(kind, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,79}", kind):
            return _line("pi event", kind)
        return _line("pi malformed event")

    def _render_pi(self, event: dict) -> str | None:
        kind = event.get("type")
        if kind == "session":
            session = event.get("id") or event.get("sessionId") or event.get("session_id")
            return _line("session", "pi" + (f" {_utf8_prefix(session, 128)}" if isinstance(session, str) else ""))
        if kind == "agent_start":
            return _line("agent", "started")
        if kind == "turn_start":
            self._pi_thinking = False
            return _line("turn", "started")
        if kind == "message_start":
            message = event.get("message")
            self.saw_assistant |= isinstance(message, dict) and message.get("role") == "assistant"
            return ""
        if kind == "tool_execution_update":
            return ""
        if kind == "message_update":
            update = event.get("assistantMessageEvent")
            if isinstance(update, dict):
                self.saw_assistant = True
                update_kind = update.get("type")
                if update_kind in ("text_delta", "thinking_delta") and isinstance(update.get("delta"), str):
                    self.saw_work |= bool(update["delta"])
                if update_kind in ("thinking_start", "thinking_delta") and not self._pi_thinking:
                    self._pi_thinking = True
                    return _line("thinking")
            return ""
        if kind == "message_end":
            message = event.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                return self._pi_assistant(message)
            return ""  # Pi also sends the prompt and tool results through message_end.
        if kind in ("tool_execution_start", "tool_execution_end"):
            return self._pi_tool(event, starting=kind == "tool_execution_start")
        if kind == "turn_end":
            return _line("turn", "completed")
        if kind == "agent_end":
            # Recover a final error from the envelope if the stream omitted its message_end.
            result = ""
            messages = event.get("messages")
            if not self.terminal_failure_text and isinstance(messages, list):
                last = next((m for m in reversed(messages) if isinstance(m, dict) and m.get("role") == "assistant"), {})
                self.saw_assistant |= bool(last)
                self.saw_work |= last.get("stopReason") == "length"
                if error := _pi_message_error(last):
                    self.terminal_failure_text = error
                    result = _section("error", error)
            return result + _line("agent", "run ended; retrying" if event.get("willRetry") is True else "run ended")
        if kind == "agent_settled":
            if event.get("aborted") is True and not self.terminal_failure_text:
                self.terminal_failure_text = "Pi run aborted"
                result = _section("error", self.terminal_failure_text)
            else:
                result = ""
            self._finalize_pi_error()
            return result + _line("agent", "settled")
        if kind in ("compaction_start", "auto_compaction_start"):
            return _line("compaction", "started")
        if kind in ("compaction_end", "auto_compaction_end"):
            if event.get("aborted") is True:
                return _line("compaction", "aborted")
            if isinstance(error := event.get("errorMessage"), str) and error:
                return _section("compaction failed", _utf8_prefix(error, TOOL_INPUT_LIMIT))
            self.compactions += 1
            return _line("compaction", "completed; retrying" if event.get("willRetry") is True else "completed")
        if kind in ("auto_retry_start", "summarization_retry_scheduled"):
            if kind == "auto_retry_start":
                self.pi_retries_exhausted = False
            attempt, maximum = event.get("attempt"), event.get("maxAttempts")
            detail = f"attempt {attempt}" if type(attempt) is int else "scheduled"
            if type(attempt) is int and type(maximum) is int:
                detail += f"/{maximum}"
            return _line("retry" if kind == "auto_retry_start" else "summary retry", detail)
        if kind == "auto_retry_end":
            if event.get("success") is True:
                self.pi_retries_exhausted = False
                self.terminal_failure_text = None
                self.terminal_failure_final = False
                return _line("retry", "succeeded")
            if event.get("success") is False:
                self.pi_retries_exhausted = True
                error = event.get("finalError")
                if isinstance(error, str) and error:
                    error = _utf8_prefix(error, TOOL_INPUT_LIMIT)
                else:
                    error = self.terminal_failure_text or "Pi retries exhausted"
                rendered = _section("error", error) if error != self.terminal_failure_text else ""
                self.terminal_failure_text = error
                return _line("retry", "failed") + rendered
            return _line("retry", "finished")
        if kind == "summarization_retry_attempt_start":
            return _line("summary retry", "started")
        if kind == "summarization_retry_finished":
            return _line("summary retry", "finished")
        return None

    def _pi_assistant(self, message: dict) -> str:
        self.saw_assistant = True
        self.pi_retries_exhausted = False
        # A truncated turn may still run tools and continue. Only settlement or EOF makes it final.
        self.saw_work |= message.get("stopReason") == "length"
        usage = message.get("usage")
        if isinstance(usage, dict):
            # Pi reports fresh input separately from both cache buckets. Its output already includes
            # any reported reasoning tokens. Sum only completed assistant messages.
            for source, target in (
                ("input", "input_tokens"),
                ("output", "output_tokens"),
                ("cacheRead", "cache_read_input_tokens"),
                ("cacheWrite", "cache_creation_input_tokens"),
            ):
                if type(count := usage.get(source)) is int and count >= 0:
                    self.usage[target] = self.usage.get(target, 0) + count
            self.saw_work |= type(usage.get("output")) is int and usage["output"] > 0
        rendered = ""
        content = message.get("content")
        if thinking := _pi_thinking_preview(content):
            self.saw_work = True
            rendered = _section("thinking preview", thinking)
        text = _pi_text(content)
        if text.strip():
            self.saw_work = True
            self._last_assistant = _utf8_head_tail(text, TOOL_RESULT_LIMIT)
            rendered += _section("assistant", self._last_assistant)
        if error := _pi_message_error(message):
            self.terminal_failure_text = error
            self.terminal_failure_final = False
            return rendered + _section("error", error)
        if text.strip() or message.get("stopReason") in ("stop", "toolUse"):
            self.terminal_failure_text = None
            self.terminal_failure_final = False
        return rendered

    def _pi_tool(self, event: dict, *, starting: bool) -> str:
        call = event.get("toolCallId")
        name = event.get("toolName")
        if not starting and isinstance(call, str):
            name = self._tools.pop(call, None) or name
        if not isinstance(name, str) or not name:
            name = "tool"
        name = _utf8_prefix(name, 128)
        self.saw_work = True
        if starting:
            if isinstance(call, str):
                self._tools[call] = name
            args = event.get("args")
            rendered = _line("tool", name)
            if isinstance(args, dict):
                if isinstance(command := args.get("command"), str):
                    return rendered + "$ " + _command_input(command) + "\n"
                return rendered + _tool_input(name, _pi_tool_args(args)) + "\n"
            return rendered
        result = event.get("result")
        text = _pi_text(result.get("content") if isinstance(result, dict) else result)
        failed = event.get("isError") is True
        if text.strip():
            label = f"output: {name} failed" if failed else "output"
            return _section(label, _utf8_head_tail(text, TOOL_RESULT_LIMIT))
        return _line("tool", f"{name} {'failed' if failed else 'completed'}")

    def _render_codex(self, event: dict[str, Any]) -> str | None:
        kind = event.get("type")
        if kind == "thread.started" and isinstance(event.get("thread_id"), str):
            self.active = True
            return _line("session", f"codex {event['thread_id']}")
        if kind == "turn.started":
            self.active = True
            return _line("turn", "started")
        if kind == "turn.completed":
            self.active = True
            usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
            fields = [
                f"input={usage[key]}" if key == "input_tokens" else f"{key.removesuffix('_tokens')}={usage[key]}"
                for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
                if isinstance(usage.get(key), int)
            ]
            return _line("turn", "completed" + (f"; {', '.join(fields)}" if fields else ""))
        if kind == "turn.failed":
            self.active = True
            error = event.get("error")
            message = error.get("message") if isinstance(error, dict) else None
            self.terminal_failure_text = message if isinstance(message, str) else _json(error)
            self.terminal_failure_final = True
            return _section("error", self.terminal_failure_text)
        if kind == "error":
            self.active = True
            self.terminal_failure_text = str(event.get("message", "unknown Codex error"))
            self.terminal_failure_final = True
            return _section("error", self.terminal_failure_text)
        if kind in {"item.started", "item.updated", "item.completed"} and isinstance(event.get("item"), dict):
            self.active = True
            return self._codex_item(kind, event["item"])
        return None

    def _codex_item(self, event_kind: str, item: dict[str, Any]) -> str:
        item_kind = item.get("type")
        item_id = str(item.get("id", ""))
        if item_kind in {
            "agent_message",
            "reasoning",
            "command_execution",
            "file_change",
            "mcp_tool_call",
            "collab_tool_call",
            "web_search",
            "todo_list",
        }:
            self.saw_work = True

        if item_kind == "agent_message" and event_kind == "item.completed":
            text = item.get("text")
            if isinstance(text, str):
                self._last_assistant = text
                return _section("assistant", text)
            return ""
        if item_kind == "agent_message":
            return ""
        if item_kind == "reasoning" and event_kind == "item.completed":
            text = item.get("text")
            return _section("reasoning", text) if isinstance(text, str) and text.strip() else ""
        if item_kind == "reasoning":
            return ""
        if item_kind == "command_execution":
            command = str(item.get("command", ""))
            if event_kind == "item.started":
                if item_id:
                    self._started.add(item_id)
                return _section("tool shell", _command_input(command))
            if event_kind != "item.completed":
                return ""
            out = ""
            if item_id not in self._started and command:
                out += _section("tool shell", _command_input(command))
            status = str(item.get("status", "completed"))
            exit_code = item.get("exit_code")
            detail = status + (f", exit {exit_code}" if isinstance(exit_code, int) else "")
            output = item.get("aggregated_output")
            body = _utf8_head_tail(output, TOOL_RESULT_LIMIT) if isinstance(output, str) and output else None
            return out + _section(f"tool result shell ({detail})", body)
        if item_kind == "file_change" and event_kind == "item.completed":
            status = str(item.get("status", "completed"))
            changes = item.get("changes") if isinstance(item.get("changes"), list) else []
            lines = [
                f"- {change.get('kind', 'update')} {change.get('path', '?')}"
                for change in changes
                if isinstance(change, dict)
            ]
            return _section(f"files ({status})", "\n".join(lines) if lines else "no paths reported")
        if item_kind == "mcp_tool_call":
            name = f"mcp {item.get('server', '?')}/{item.get('tool', '?')}"
            if event_kind == "item.started":
                if item_id:
                    self._started.add(item_id)
                return _section(f"tool {name}", _tool_input(name, item.get("arguments", {})))
            if event_kind != "item.completed":
                return ""
            out = ""
            if item_id not in self._started:
                out += _section(f"tool {name}", _tool_input(name, item.get("arguments", {})))
            error = item.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                body = error["message"]
            else:
                body = _content_text(item.get("result"))
            status = str(item.get("status", "completed"))
            return out + _section(f"tool result {name} ({status})", _utf8_head_tail(body, TOOL_RESULT_LIMIT))
        if item_kind == "collab_tool_call":
            name = f"collab {item.get('tool', '?')}"
            if event_kind == "item.started":
                if item_id:
                    self._started.add(item_id)
                prompt = item.get("prompt")
                return (
                    _section(f"tool {name}", _utf8_prefix(prompt, TOOL_INPUT_LIMIT))
                    if prompt
                    else _line(f"tool {name}")
                )
            if event_kind != "item.completed":
                return ""
            states = item.get("agents_states")
            body = _json(states) if states else ""
            return _section(
                f"tool result {name} ({item.get('status', 'completed')})",
                _utf8_head_tail(body, TOOL_RESULT_LIMIT),
            )
        if item_kind == "web_search":
            if event_kind == "item.started":
                if item_id:
                    self._started.add(item_id)
                return _line("web search", str(item.get("query", "")))
            if event_kind == "item.completed" and item_id not in self._started:
                return _line("web search", str(item.get("query", "")))
            return ""
        if item_kind == "todo_list":
            return self._plan(item.get("items"))
        if item_kind == "error" and event_kind == "item.completed":
            self.terminal_failure_text = str(item.get("message", "unknown Codex item error"))
            self.terminal_failure_final = True
            return _section("error", self.terminal_failure_text)
        if event_kind in {"item.started", "item.updated"}:
            return ""
        return _line(
            f"codex item {item_kind or 'unknown'}",
            _utf8_prefix(_diagnostic_json(item), TOOL_INPUT_LIMIT),
        )

    def _plan(self, raw_items: Any) -> str:
        if not isinstance(raw_items, list):
            return ""
        items = tuple(
            (str(item.get("text", "")), bool(item.get("completed"))) for item in raw_items if isinstance(item, dict)
        )
        if items == self._last_plan:
            return ""
        self._last_plan = items
        return _section("plan", "\n".join(f"- [{'x' if done else ' '}] {text}" for text, done in items))

    def _render_claude(self, event: dict[str, Any]) -> str | None:
        kind = event.get("type")
        subtype = event.get("subtype")
        if kind == "system" and subtype == "init":
            self.active = True
            session = event.get("session_id")
            if isinstance(session, str) and session:
                self.session_id = session
            detail = f"claude {event.get('session_id', '?')}"
            if event.get("model"):
                detail += f" model={event['model']}"
            if event.get("claude_code_version"):
                detail += f" version={event['claude_code_version']}"
            return _line("session", detail)
        if kind == "system" and subtype == "api_retry":
            self.active = True
            attempt = f"attempt {event.get('attempt', '?')}/{event.get('max_retries', '?')}"
            delay = event.get("retry_delay_ms")
            detail = attempt + (f" in {delay}ms" if isinstance(delay, int) else "")
            error = str(event.get("error", "provider error"))
            status = event.get("error_status")
            detail += f": {error}" + (f" (HTTP {status})" if isinstance(status, int) else "")
            if isinstance(status, int):
                self.terminal_failure_text = f"API Error: {status} {error}"
            return _line("retry", detail)
        if kind == "system" and subtype == "thinking_tokens":
            self.active = True
            return ""
        if kind == "rate_limit_event":
            self.active = True
            info = event.get("rate_limit_info") if isinstance(event.get("rate_limit_info"), dict) else {}
            if info.get("status") is not None:
                self.rate_limit_status = str(info["status"])
            windows = info.get("unifiedWindows")
            if self._on_rate_limit is not None and isinstance(windows, dict):
                try:
                    self._on_rate_limit(windows)
                except Exception:
                    pass  # usage sharing is an optimization, never a transcript failure
            details = [
                f"{label}={info[key]}"
                for key, label in (("status", "status"), ("rateLimitType", "type"), ("resetsAt", "resets"))
                if info.get(key) is not None
            ]
            return _line("rate limit", " ".join(details)) if details else ""
        if kind == "stream_event":
            # Partial token events are not requested and can include raw thinking deltas. A complete
            # assistant message follows, so suppress them defensively if provider config enables them.
            self.active = True
            return ""
        if kind == "assistant" and isinstance(event.get("message"), dict):
            self.active = True
            return self._claude_assistant(event)
        if kind == "user" and isinstance(event.get("message"), dict):
            self.active = True
            return self._claude_user(event)
        if kind == "result":
            self.active = True
            return self._claude_result(event)
        if kind == "system" and subtype == "plugin_install":
            self.active = True
            return _line("plugin install", f"{event.get('status', '?')} {event.get('name', '')}".rstrip())
        return None

    @staticmethod
    def _scope(label: str, parent: Any) -> str:
        return f"subagent {parent} {label}" if isinstance(parent, str) and parent else label

    def _claude_assistant(self, event: dict[str, Any]) -> str:
        message = event["message"]
        # Claude emits provider refusals as synthetic assistant messages. They
        # are diagnostics, even when followed by a result subtype of "success".
        usage = message.get("usage") or {}
        synthetic_error = (
            event.get("is_api_error_message") is True
            and message.get("model") == "<synthetic>"
            and all(
                type(usage.get(key)) is int and usage[key] == 0
                for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            )
        )
        content = message.get("content")
        blocks = content if isinstance(content, list) else [content]
        parent = event.get("parent_tool_use_id")
        rendered: list[str] = []
        emitted_text = False
        for block in blocks:
            if isinstance(block, str):
                text = block
                block_kind = "text"
            elif isinstance(block, dict):
                block_kind = block.get("type")
                text = block.get("text")
            else:
                continue
            if block_kind == "text" and isinstance(text, str) and text.strip():
                if not synthetic_error:
                    self.saw_work = True
                emitted_text = True
                if not parent:
                    self._last_assistant = text
                rendered.append(_section(self._scope("assistant", parent), text))
            elif block_kind == "tool_use" and isinstance(block, dict):
                self.saw_work = True
                name = str(block.get("name", "unknown"))
                tool_id = str(block.get("id", ""))
                self._tools[tool_id] = name
                self._started.add(tool_id)
                rendered.append(
                    _section(self._scope(f"tool {name}", parent), _tool_input(name, block.get("input", {})))
                )
            # `thinking` and `redacted_thinking` are intentionally not transcript content.
        error = event.get("error")
        if error and not emitted_text:
            rendered.append(_line(self._scope("error", parent), f"Claude assistant: {error}"))
        return "".join(rendered)

    def _claude_user(self, event: dict[str, Any]) -> str:
        content = event["message"].get("content")
        blocks = content if isinstance(content, list) else [content]
        parent = event.get("parent_tool_use_id")
        rendered: list[str] = []
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tool_id = str(block.get("tool_use_id", ""))
            self.saw_work = True
            name = self._tools.get(tool_id, tool_id or "unknown")
            status = "failed" if block.get("is_error") else "completed"
            body = _content_text(block.get("content"))
            rendered.append(
                _section(
                    self._scope(f"tool result {name} ({status})", parent),
                    _utf8_head_tail(body, TOOL_RESULT_LIMIT),
                )
            )
        return "".join(rendered)

    def _claude_result(self, event: dict[str, Any]) -> str:
        subtype = str(event.get("subtype", "unknown"))
        turns = event.get("num_turns")
        duration = event.get("duration_ms")
        detail = subtype
        if isinstance(turns, int):
            detail += f"; turns={turns}"
        if isinstance(duration, int):
            detail += f"; duration={duration}ms"
        rendered = [_line("result", detail)]
        if self.usage:
            rendered.append(_line("usage", "; ".join(f"{key}={value}" for key, value in self.usage.items())))

        result = event.get("result")
        if isinstance(result, str) and result.strip() and result.strip() != (self._last_assistant or "").strip():
            self._last_assistant = result
            rendered.insert(0, _section("assistant", result))

        if subtype != "success" or event.get("is_error"):
            errors = event.get("errors")
            messages = [str(value) for value in errors] if isinstance(errors, list) else []
            if isinstance(result, str) and result.strip() and result not in messages:
                messages.append(result)
            status = event.get("api_error_status")
            if isinstance(status, int) and not any("API Error:" in message for message in messages):
                messages.append(f"API Error: {status}")
            if not messages:
                messages.append(subtype)
            self.terminal_failure_text = "\n".join(messages)
            self.terminal_failure_final = True
            rendered.append(_section("error", self.terminal_failure_text))
        else:
            self.terminal_failure_text = None
            self.terminal_failure_final = False
        return "".join(rendered)

    def _render_agy(self, event: dict[str, Any]) -> str | None:
        ev = event.get("event")
        if ev == "init":
            self.active = True
            init = event.get("init") if isinstance(event.get("init"), dict) else {}
            detail = f"agy {event.get('conversation_id') or '?'}"
            if init.get("model"):
                detail += f" model={init['model']}"
            return _line("session", detail)
        if ev == "step_update":
            self.active = True
            su = event.get("step_update") if isinstance(event.get("step_update"), dict) else {}
            step_type = su.get("step_type")
            state = str(su.get("state") or "").upper()
            step_idx = su.get("step_index")
            if step_type == "user_input":
                return ""
            if step_type == "agent_response":
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta and isinstance(step_idx, int):
                    self._agy_text.setdefault(step_idx, []).append(delta)
                if state in {"DONE", "ERROR"} and isinstance(step_idx, int):
                    text = "".join(self._agy_text.pop(step_idx, []))
                    if text.strip():
                        self.saw_work = True
                        self._last_assistant = text
                        return _section("assistant", text)
                return ""
            if step_type == "tool":
                self.saw_work = True
                info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                name = str(su.get("tool_name") or info.get("name") or "unknown")
                key = f"agy:{step_idx}" if isinstance(step_idx, int) else ""
                out = ""
                if not key or key not in self._started:
                    if key:
                        self._started.add(key)
                    out += _section(f"tool {name}", _tool_input(name, info.get("parameters", {})))
                if state in {"DONE", "ERROR"}:
                    err = info.get("error")
                    status = "failed" if state == "ERROR" or err else "completed"
                    if isinstance(err, dict):
                        body = str(err.get("message") or _json(err))
                    elif err:
                        body = str(err)
                    else:
                        body = ""
                    out += (
                        _section(f"tool result {name} ({status})", _utf8_head_tail(body, TOOL_RESULT_LIMIT))
                        if body
                        else _line(f"tool result {name} ({status})")
                    )
                return out
            return ""
        if ev == "result":
            self.active = True
            res = event.get("result") if isinstance(event.get("result"), dict) else {}
            raw_u = res.get("usage")
            if isinstance(raw_u, dict):
                self.usage = {
                    key: value
                    for key, value in (
                        ("input_tokens", raw_u.get("input_tokens")),
                        ("output_tokens", raw_u.get("output_tokens")),
                        ("cache_read_input_tokens", raw_u.get("cache_read_tokens")),
                        ("reasoning_output_tokens", raw_u.get("thinking_tokens")),
                    )
                    if type(value) is int
                }
            status = str(res.get("status") or "unknown")
            turns = res.get("num_turns")
            duration = res.get("duration_seconds")
            detail = status
            if isinstance(turns, int):
                detail += f"; turns={turns}"
            if isinstance(duration, (int, float)) and not isinstance(duration, bool):
                detail += f"; duration={duration:g}s"
            rendered = [_line("result", detail)]
            if self.usage:
                rendered.append(_line("usage", "; ".join(f"{key}={value}" for key, value in self.usage.items())))
            response = res.get("response")
            if (
                isinstance(response, str)
                and response.strip()
                and response.strip() != (self._last_assistant or "").strip()
            ):
                self._last_assistant = response
                rendered.insert(0, _section("assistant", response))
            if status.upper() != "SUCCESS":
                err = res.get("error") or (response if isinstance(response, str) and response.strip() else "") or status
                self.terminal_failure_text = str(err)
                self.terminal_failure_final = True
                rendered.append(_section("error", self.terminal_failure_text))
            else:
                self.terminal_failure_text = None
                self.terminal_failure_final = False
            return "".join(rendered)
        return None

    def _flush_grok_thought(self) -> str:
        if not self._grok_thought:
            return ""
        text = "".join(self._grok_thought).strip()
        self._grok_thought.clear()
        return _section("thinking", text) if text else ""

    def _flush_grok_text(self) -> str:
        if not self._grok_text:
            return ""
        text = "".join(self._grok_text).strip()
        self._grok_text.clear()
        if not text:
            return ""
        self._last_assistant = text
        return _section("assistant", text)

    def _render_grok(self, event: dict[str, Any]) -> str | None:
        kind = event.get("type")
        if kind == "available_commands":
            self.active = True
            return ""
        if kind == "thought":
            self.active = True
            text = event.get("data")
            prefix = self._flush_grok_text()
            if isinstance(text, str) and text:
                self._grok_thought.append(text)
                if text.strip():
                    self.saw_work = True
            return prefix
        if kind == "text":
            self.active = True
            text = event.get("data")
            prefix = self._flush_grok_thought()
            if isinstance(text, str) and text:
                self._grok_text.append(text)
                if current := "".join(self._grok_text).strip():
                    self._last_assistant = current
                    self.saw_work = True
            return prefix
        if kind == "tool_call":
            self.active = True
            self.saw_work = True
            prefix = self._flush_grok_thought() + self._flush_grok_text()
            name = str(event.get("toolName") or "unknown")
            call_id = event.get("toolCallId")
            if isinstance(call_id, (str, int)):
                self._tools[str(call_id)] = name
            return prefix + _section(f"tool {name}", _tool_input(name, event.get("rawInput", {})))
        if kind == "tool_call_update":
            self.active = True
            status = event.get("status")
            if status is None or str(status).lower() in {"in_progress", "pending", "running", "started"}:
                return ""
            call_id = event.get("toolCallId")
            name = self._tools.pop(str(call_id), "tool") if isinstance(call_id, (str, int)) else "tool"
            return _line(f"tool result {name} ({status})")
        if kind == "usage":
            self.active = True
            raw_u = event.get("usage")
            if isinstance(raw_u, dict):
                for src_key, dst_key in (
                    ("input_tokens", "input_tokens"),
                    ("output_tokens", "output_tokens"),
                    ("cache_read_input_tokens", "cache_read_input_tokens"),
                    ("cache_creation_input_tokens", "cache_creation_input_tokens"),
                    ("reasoning_tokens", "reasoning_output_tokens"),
                    ("reasoning_output_tokens", "reasoning_output_tokens"),
                ):
                    val = raw_u.get(src_key)
                    if type(val) is int:
                        self._grok_turn_usage[dst_key] = self._grok_turn_usage.get(dst_key, 0) + val
            return ""
        if kind == "error":
            self.active = True
            prefix = self._flush_grok_thought() + self._flush_grok_text()
            msg = event.get("message")
            self.terminal_failure_text = msg if isinstance(msg, str) and msg.strip() else _diagnostic_json(event)
            self.terminal_failure_final = True
            return prefix + _section("error", self.terminal_failure_text)
        if kind == "end":
            self.active = True
            prefix = self._flush_grok_thought() + self._flush_grok_text()
            raw_u = event.get("usage")
            if isinstance(raw_u, dict) and raw_u:
                self.usage = {
                    dst_key: raw_u[src_key]
                    for src_key, dst_key in (
                        ("input_tokens", "input_tokens"),
                        ("output_tokens", "output_tokens"),
                        ("cache_read_input_tokens", "cache_read_input_tokens"),
                        ("cache_creation_input_tokens", "cache_creation_input_tokens"),
                        ("reasoning_tokens", "reasoning_output_tokens"),
                        ("reasoning_output_tokens", "reasoning_output_tokens"),
                    )
                    if src_key in raw_u and type(raw_u[src_key]) is int
                }
            elif self._grok_turn_usage:
                self.usage = dict(self._grok_turn_usage)
            stop = str(event.get("stopReason") or "unknown")
            detail = stop
            if isinstance(event.get("sessionId"), str):
                detail += f"; session={event['sessionId']}"
            rendered = [prefix, _line("result", detail)]
            if self.usage:
                rendered.append(_line("usage", "; ".join(f"{k}={v}" for k, v in self.usage.items())))
            if stop == "end_turn":
                self._grok_completed = True
                self.terminal_failure_text = None  # an earlier error did not end the turn
                self.terminal_failure_final = False
            elif not self.terminal_failure_text:
                error = event.get("error")  # a hook's message, when a hook ended the turn
                self.terminal_failure_text = f"grok stopped with stopReason {stop!r}" + (
                    f": {error}" if isinstance(error, str) and error.strip() else ""
                )
                self.terminal_failure_final = True
                rendered.append(_section("error", self.terminal_failure_text))
            return "".join(rendered)
        return None

    def finish(self, rc: int) -> str:
        """What is left to show once the agent has exited with ``rc``. A Grok run that exits 0 without an
        ``end`` event was cut off, so it becomes a terminal failure."""
        if self.provider == "pi":
            self._finalize_pi_error()
            return ""
        rendered = self._flush_grok_thought() + self._flush_grok_text()
        if self.provider == "grok" and rc == 0 and not self._grok_completed and not self.terminal_failure_final:
            self.terminal_failure_text = "grok exited with status 0 but reported no final `end` event"
            self.terminal_failure_final = True
            rendered += _section("error", self.terminal_failure_text)
        return rendered


__all__ = ["AgentTranscriptRenderer", "TOOL_INPUT_LIMIT", "TOOL_RESULT_LIMIT"]
