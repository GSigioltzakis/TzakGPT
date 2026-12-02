from datetime import datetime

MAX_LOG_ENTRIES = 1000
SUMMARY_ENTRY_LIMIT = 12

_log = []
_input_tokens = 0
_output_tokens = 0
_turns = 0
_context_tokens = 0


# ---------------------------------------------------------------------------
# Write side
# ---------------------------------------------------------------------------

def record(action: str, detail: str = "", error: bool = False):
    _log.append({
        "timestamp": datetime.now(),
        "action": action,
        "detail": detail,
        "error": error,
    })
    if len(_log) > MAX_LOG_ENTRIES:
        del _log[: len(_log) - MAX_LOG_ENTRIES]


def add_tokens(input_tokens: int, output_tokens: int):
    global _input_tokens, _output_tokens
    _input_tokens += int(input_tokens or 0)
    _output_tokens += int(output_tokens or 0)


def set_context_tokens(prompt_tokens: int):
    """Record the prompt size of the most recent request (current context fill)."""
    global _context_tokens
    _context_tokens = max(0, int(prompt_tokens or 0))


def increment_turn():
    global _turns
    _turns += 1


# ---------------------------------------------------------------------------
# Restore / reset -- the three call sites that used to poke the private
# module globals now go through these.
# ---------------------------------------------------------------------------

def restore(log=None, tokens=None):
    """Replace session state from a saved checkpoint."""
    global _log, _input_tokens, _output_tokens, _turns, _context_tokens

    _log = list(log or [])[-MAX_LOG_ENTRIES:]

    tokens = tokens or {}
    _input_tokens = int(tokens.get("input", 0) or 0)
    _output_tokens = int(tokens.get("output", 0) or 0)
    _turns = int(tokens.get("turns", 0) or 0)
    _context_tokens = int(tokens.get("context", 0) or 0)


def reset():
    """Clear all session state."""
    restore([], {})


# ---------------------------------------------------------------------------
# Read side
# ---------------------------------------------------------------------------

def get_log() -> list:
    return list(_log)


def _format_ts(ts, fmt: str) -> str:
    if isinstance(ts, datetime):
        return ts.strftime(fmt)
    return str(ts)


def get_log_as_text() -> str:
    if not _log:
        return "Nothing recorded yet."
    lines = []
    for entry in _log:
        ts = _format_ts(entry["timestamp"], "%H:%M:%S")
        status = "ERR" if entry["error"] else "OK "
        line = f"[{ts}] {status}  {entry['action']}"
        if entry["detail"]:
            line += f"  {entry['detail']}"
        lines.append(line)
    return "\n".join(lines)


def get_summary_for_prompt(limit: int = SUMMARY_ENTRY_LIMIT) -> str:
    """Compact action summary for the system prompt.

    Capped to the most recent entries -- this text is paid for on every request,
    and the full log is available via /status.
    """
    if not _log:
        return ""
    recent = _log[-limit:]
    omitted = len(_log) - len(recent)

    parts = []
    for entry in recent:
        ts = _format_ts(entry["timestamp"], "%H:%M")
        action = entry["action"]
        detail = entry["detail"]
        suffix = f" ({ts}, error)" if entry["error"] else f" ({ts})"
        parts.append(f"{action} {detail}{suffix}" if detail else f"{action}{suffix}")

    summary = "Actions this session: " + ", ".join(parts)
    if omitted > 0:
        summary = f"(+{omitted} earlier actions omitted) " + summary
    return summary


def get_token_totals() -> dict:
    return {
        "turns": _turns,
        "input": _input_tokens,
        "output": _output_tokens,
        "total": _input_tokens + _output_tokens,
        "context": _context_tokens,
    }


def get_context_tokens() -> int:
    return _context_tokens
