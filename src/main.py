import os
import sys
import time
import json
import random
import readchar
from datetime import datetime

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.live import Live
from rich.markup import escape
from rich.spinner import Spinner
from rich.text import Text

from prompt_toolkit import prompt
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.styles import Style
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.document import Document

import clients
import session
from soul import build_payload, GREETINGS, reset_window
from tools import read_file, write_file, run_command, list_directory
from display import (
    show_diff,
    show_action,
    show_result,
    confirm_command,
    confirm_write,
)

try:
    import msvcrt

    def check_stop_key() -> bool:
        """Return True if the user pressed X to interrupt thinking."""
        while msvcrt.kbhit():
            key = msvcrt.getch().lower()
            if key == b"x":
                while msvcrt.kbhit():
                    msvcrt.getch()
                return True
        return False

except ImportError:
    def check_stop_key() -> bool:
        return False


console = Console()

SESSION_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sessions")

CONTEXT_WARN_PCT = 50.0
TOOL_REPEAT_LIMIT = 3
MAX_COMMAND_EDITS = 5


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


MAX_TOOL_ITERATIONS = _env_int("TZAK_MAX_ITERATIONS", 25)

_BELL_ENABLED = _env_flag("TZAK_BELL", False)
_CONFIRM_WRITES = _env_flag("TZAK_CONFIRM_WRITES", False)


def _ring_bell():
    """Ring the terminal bell if enabled."""
    if _BELL_ENABLED:
        sys.stdout.write("\a")
        sys.stdout.flush()


def _read_key() -> str:
    """Read one key, lowercased. Ctrl+C counts as an empty (cancel) answer."""
    try:
        return readchar.readkey().lower()
    except (KeyboardInterrupt, EOFError):
        return ""
    except Exception:
        return ""


SLASH_COMMANDS = {
    "/help":   "Show this help message",
    "/clear":  "Reset conversation history (with confirmation)",
    "/status": "Show session activity log",
    "/tokens": "Show token usage statistics",
    "/save":   "Save session checkpoint to disk",
    "/load":   "Load a saved session",
    "/model":  "Switch model: /model pro  or  /model flash",
    "/bell":   "Toggle completion bell on / off",
}

# Prefixes (not slash commands, but documented for discoverability)
_COLOR_PREFIXES = {
    "!f": "Switch panel colour to dodger blue (Flash)",
    "!d": "Switch panel colour to gold (Pro)",
}


_SPINNER_TEXTS = [
    "Thinking...\n",
    "Reading your files...\n",
    "Consulting DeepSeek...\n",
    "Almost done...\n",
    "Working on it...\n",
]
_spinner_idx = 0


def _next_spinner_text() -> str:
    global _spinner_idx
    text = _SPINNER_TEXTS[_spinner_idx % len(_SPINNER_TEXTS)]
    _spinner_idx += 1
    return text


class _CyclingSpinner:
    """A renderable that cycles spinner text from the pool as it animates."""

    def __init__(self, spinner_name: str = "dots"):
        self._spinner = Spinner(spinner_name, text="")
        self._text_idx = 0
        self._texts = _SPINNER_TEXTS
        self._frame_count = 0
        self._frames_per_text = 40

    def __rich_console__(self, console, options):
        self._frame_count += 1
        if self._frame_count >= self._frames_per_text:
            self._frame_count = 0
            self._text_idx = (self._text_idx + 1) % len(self._texts)

        label = Text.from_markup(f"[dim]{self._texts[self._text_idx]}[/dim]")
        update = getattr(self._spinner, "update", None)
        if callable(update):
            update(text=label)
        else:
            # Older Rich releases expose the attribute directly.
            self._spinner.text = label

        yield from self._spinner.__rich_console__(console, options)


class SlashCompleter(Completer):
    """Prompt-toolkit completer that activates only when input starts with '/'."""

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not text.startswith("/"):
            return
        for cmd, desc in SLASH_COMMANDS.items():
            if cmd.startswith(text):
                yield Completion(
                    cmd,
                    start_position=-len(text),
                    display_meta=desc,
                )


def get_header_text() -> str:
    logo = r"""
████████╗███████╗ █████╗ ██╗  ██╗ ██████╗ ███████╗█████████╗
╚══██╔══╝╚══███╔╝██╔══██╗██║ ██╔╝██╔════╝ ╚════██╗ ╚══██╔══╝
   ██║     ███╔╝ ███████║█████╔╝ ██║  ███╗██████╔╝    ██║
   ██║    ███╔╝  ██╔══██║██╔═██╗ ██║   ██║██╔═══╝     ██║
   ██║   ███████╗██║  ██║██║  ██╗╚██████╔╝██║         ██║
   ╚═╝   ╚══════╝╚═╝  ╚═╝╚═╝  ╚═╝ ╚═════╝ ╚═╝         ╚═╝
    """
    greeting = random.choice(GREETINGS)
    return (
        f"[bold dodger_blue2]{logo}[/bold dodger_blue2]\n"
        f"[bold cyan]Welcome to TzakGPT AI agent TUI.[/bold cyan]\n"
        f"[italic pale_green1]{greeting}[/]\n"
        "[dim]Type 'exit' or 'quit' to close the app.[/dim]"
    )


# ---------------------------------------------------------------------------
# Filenames and session files
# ---------------------------------------------------------------------------

def _sanitize_filename(name: str) -> str:
    """Strip path separators and reject traversal attempts.

    Returns a clean basename.  Raises ValueError if the name is dangerous.
    """
    if not name or not name.strip():
        raise ValueError("Empty filename")
    # Take only the basename — discard any directory components
    clean = os.path.basename(name.strip())
    if not clean or clean in (".", ".."):
        raise ValueError("Invalid filename")
    if ".." in clean or os.sep in clean or "/" in clean:
        raise ValueError("Path traversal rejected")
    return clean


def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _session_files() -> list:
    """Saved session filenames, newest first (by mtime, not by name)."""
    os.makedirs(SESSION_DIR, exist_ok=True)
    try:
        names = [f for f in os.listdir(SESSION_DIR) if f.endswith(".json")]
    except OSError:
        return []
    names.sort(key=lambda f: _safe_mtime(os.path.join(SESSION_DIR, f)), reverse=True)
    return names


def _next_sequential_name() -> str:
    """Return the next session_NNN.json filename by scanning existing saves."""
    os.makedirs(SESSION_DIR, exist_ok=True)
    highest = 0
    try:
        listing = os.listdir(SESSION_DIR)
    except OSError:
        listing = []
    for f in listing:
        if f.startswith("session_") and f.endswith(".json"):
            try:
                num = int(f[len("session_"):-len(".json")])
                if num > highest:
                    highest = num
            except ValueError:
                pass
    return f"session_{highest + 1:03d}.json"


def _unique_path(filename: str) -> str:
    """Return a unique save path, auto-incrementing a counter if the file exists.

    The filename is sanitised to prevent path-traversal attacks.
    """
    clean = _sanitize_filename(filename)
    if not clean.lower().endswith(".json"):
        clean += ".json"
    stem = clean[: -len(".json")]

    candidate = os.path.join(SESSION_DIR, clean)
    if not os.path.exists(candidate):
        return candidate

    counter = 1
    while True:
        candidate = os.path.join(SESSION_DIR, f"{stem}_{counter:03d}.json")
        if not os.path.exists(candidate):
            return candidate
        counter += 1


def _read_session_file(path: str):
    """Load a session JSON file. Returns a dict, or None on failure."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        session.record("load_session", f"Failed: {e}", error=True)
        return None
    return data if isinstance(data, dict) else None


def _model_from_log(log) -> str:
    """Best-effort model recovery from the activity log (older save format)."""
    model = ""
    for entry in log or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("action") != "model_change":
            continue
        detail = str(entry.get("detail", ""))
        if detail:
            model = detail
    return model


def _apply_session_data(conversation_history, data) -> str:
    """Restore history, log, tokens and model from a session dict.

    Returns the restored model id, or "" if the file carried no model.
    """
    conversation_history.clear()
    conversation_history.extend(data.get("conversation_history", []) or [])

    session.restore(data.get("session_log", []), data.get("token_totals", {}))

    model_value = data.get("model") or _model_from_log(data.get("session_log", []))
    if model_value:
        clients.set_model(model_value)

    reset_window()
    return clients.get_model() if model_value else ""


def save_session(conversation_history, filename=None):
    os.makedirs(SESSION_DIR, exist_ok=True)
    if filename:
        save_path = _unique_path(filename)
    else:
        save_path = os.path.join(SESSION_DIR, _next_sequential_name())

    data = {
        "timestamp": datetime.now().isoformat(),
        "model": clients.get_model(),
        "model_display": clients.get_model_display(),
        "working_directory": os.getcwd(),
        "conversation_history": conversation_history,
        "session_log": session.get_log(),
        "token_totals": session.get_token_totals(),
    }
    try:
        with open(save_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
    except Exception as e:
        console.print(f"[yellow]Could not save session: {escape(str(e))}[/yellow]")
        session.record("save_session", f"Failed: {e}", error=True)
        return False

    console.print(f"[dim]Session saved: {escape(os.path.basename(save_path))}[/dim]")
    session.record("save_session", os.path.basename(save_path))
    return True


def _relative_time(ts_str: str) -> str:
    """Return a human-friendly relative time from an ISO timestamp."""
    try:
        dt = datetime.fromisoformat(ts_str)
        diff = datetime.now() - dt
        if diff.days > 0:
            return f"{diff.days}d ago"
        hours = diff.seconds // 3600
        if hours > 0:
            return f"{hours}h ago"
        minutes = diff.seconds // 60
        if minutes > 0:
            return f"{minutes}m ago"
        return "just now"
    except Exception:
        return ""


def _parse_session_metadata(filepath: str) -> dict:
    """Extract lightweight metadata from a session file without loading full history."""
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)

        token_data = data.get("token_totals", {}) or {}
        turns = int(token_data.get("turns", 0) or 0)

        stored = data.get("model_display") or data.get("model") or ""
        if stored:
            model = str(stored)
            lowered = model.lower()
            if "pro" in lowered:
                model = "pro"
            elif "flash" in lowered:
                model = "flash"
        else:
            recovered = _model_from_log(data.get("session_log", []))
            model = "pro" if "pro" in recovered.lower() else ("flash" if recovered else "")

        return {"turns": turns, "model": model, "timestamp": data.get("timestamp", "")}
    except Exception:
        return {"turns": 0, "model": "", "timestamp": ""}


def _session_meta_text(meta: dict) -> str:
    """Render the summary line for one saved session.

    Legacy sessions do not record a model, so the model part is omitted rather
    than shown as a mysterious '?'.
    """
    parts = [f"{meta.get('turns', 0)} turns"]
    model = str(meta.get("model") or "").strip()
    if model and model != "?":
        parts.append(escape(model))
    rel_time = _relative_time(meta.get("timestamp", ""))
    if rel_time:
        parts.append(escape(rel_time))
    return "   ".join(parts)


def _read_selection(max_n: int):
    """Read a 1-based selection of up to two digits. Returns a 0-based index or None."""
    buf = ""
    while True:
        key = _read_key()
        if key == "":
            return None
        if key == "\x1b":
            return None
        if key in ("\r", "\n"):
            break
        if key.isdigit() and len(buf) < 2:
            buf += key
            console.print(key, end="")
            # No longer selection can match, so stop waiting for more digits.
            if int(buf) * 10 > max_n:
                break
        else:
            return None

    if not buf:
        return None
    index = int(buf) - 1
    return index if 0 <= index < max_n else None


def load_session(conversation_history, filename=None) -> bool:
    session_files = _session_files()
    if not session_files:
        console.print("[yellow]No saved sessions found.[/yellow]")
        return False

    if not filename:
        shown = session_files[:10]
        console.print("\n[bold]Available sessions:[/bold]")
        for i, sf in enumerate(shown, 1):
            filepath = os.path.join(SESSION_DIR, sf)
            meta = _parse_session_metadata(filepath)
            console.print(
                f"  [{i}] [bold]{escape(sf)}[/bold]"
                f"  [dim]{_session_meta_text(meta)}[/dim]"
            )
        console.print("[dim]  Select [1-N] or press Enter to cancel: [/dim]", end="")
        index = _read_selection(len(shown))
        if index is None:
            console.print("[dim]Cancelled.[/dim]")
            return False
        filename = shown[index]

    # Sanitise user-supplied filename to prevent path traversal
    try:
        safe_name = _sanitize_filename(filename)
    except ValueError:
        console.print(f"[yellow]Invalid filename: {escape(str(filename))}[/yellow]")
        return False

    load_path = os.path.join(SESSION_DIR, safe_name)
    if not os.path.exists(load_path):
        console.print(f"[yellow]File not found: {escape(safe_name)}[/yellow]")
        return False

    data = _read_session_file(load_path)
    if data is None:
        console.print(f"[yellow]Could not read {escape(safe_name)}[/yellow]")
        return False

    restored_model = _apply_session_data(conversation_history, data)

    detail = f"Session restored: {safe_name}"
    if restored_model:
        detail += f"  ·  {clients.get_model_display()}"
    console.print(f"[dim]{escape(detail)}[/dim]")
    session.record("load_session", safe_name)
    return True


# ---------------------------------------------------------------------------
# Tool call plumbing
# ---------------------------------------------------------------------------

def _parse_tool_args(raw, tool_name: str):
    """Parse tool arguments. Returns (dict, error_or_None)."""
    if isinstance(raw, dict):
        return raw, None
    if raw is None:
        return {}, None
    if isinstance(raw, str) and not raw.strip():
        return {}, None
    if not isinstance(raw, str):
        return None, f"ERROR: arguments for {tool_name} were not a JSON string"

    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        return None, f"ERROR: could not parse arguments for {tool_name}: {exc}"

    if not isinstance(parsed, dict):
        return None, f"ERROR: arguments for {tool_name} must be a JSON object"
    return parsed, None


def _require_arg(args: dict, key: str, tool_name: str):
    """Return (value, error_or_None) for a required string argument."""
    value = args.get(key)
    if value is None:
        return None, f"ERROR: {tool_name} requires the '{key}' argument"
    if not isinstance(value, str):
        return None, f"ERROR: {tool_name} argument '{key}' must be a string"
    return value, None


def _short(text: str, limit: int = 160) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _ask_command(cmd: str):
    """Confirm a command, applying every edit. Returns the command or None."""
    edits = 0
    while True:
        choice = confirm_command(cmd)
        if isinstance(choice, tuple) and choice and choice[0] == "e":
            edited = (choice[1] or "").strip()
            if not edited:
                console.print("[dim]  Empty command — skipped.[/dim]")
                return None
            cmd = edited
            edits += 1
            if edits >= MAX_COMMAND_EDITS:
                console.print("[dim]  Too many edits — skipped.[/dim]")
                return None
            continue
        if choice == "y":
            return cmd
        return None


def _status_wait():
    return console.status(f"[bold cyan]{_next_spinner_text()}[/bold cyan]", spinner="dots")


def _run_tool(name: str, args: dict):
    """Execute a single tool. Returns (result_text, note, is_error)."""
    if name == "run_command":
        cmd, err = _require_arg(args, "cmd", name)
        if err:
            return err, f"run_command: {err}", True

        approved = _ask_command(cmd)
        if approved is None:
            session.record("run_command", cmd)
            return "User declined to run the command.", f"run_command declined ({_short(cmd, 60)})", False

        show_action("Running", approved)
        start = time.time()
        with _status_wait():
            result = run_command(approved)
        elapsed = time.time() - start
        show_result(result)
        if elapsed > 2:
            console.print(f"[dim]  Took {elapsed:.1f}s[/dim]")
            _ring_bell()

        is_error = result.startswith("ERROR:")
        session.record("run_command", approved, error=is_error)
        return result, f"run_command({_short(approved, 80)}) -> {_short(result)}", is_error

    if name == "read_file":
        path, err = _require_arg(args, "path", name)
        if err:
            return err, f"read_file: {err}", True

        show_action("Reading", path)
        with _status_wait():
            result = read_file(path)
        is_error = result.startswith("ERROR:")
        session.record("read_file", path, error=is_error)
        return result, f"read_file({path}) -> {_short(result)}", is_error

    if name == "write_file":
        path, err = _require_arg(args, "path", name)
        if err:
            return err, f"write_file: {err}", True
        content, err = _require_arg(args, "content", name)
        if err:
            return err, f"write_file: {err}", True

        show_action("Writing", path)
        gate = confirm_write if _CONFIRM_WRITES else None
        if gate is None:
            with _status_wait():
                outcome = write_file(path, content)
            if outcome["ok"]:
                show_diff(outcome["diff"])
        else:
            # The confirmation prompt must not print while a status/Live is
            # active, so this path deliberately skips the spinner.
            outcome = write_file(path, content, confirm=gate)

        if not outcome["ok"]:
            show_result(outcome["message"])

        is_error = outcome["message"].startswith("ERROR:")
        session.record("write_file", path, error=is_error)
        return (
            outcome["message"],
            f"write_file({path}) -> {_short(outcome['message'], 120)}",
            is_error,
        )

    if name == "list_directory":
        path = args.get("path") or "."
        if not isinstance(path, str):
            path = "."
        show_action("Listing", path)
        with _status_wait():
            payload = list_directory(path)
        result = json.dumps(payload)
        is_error = bool(payload.get("error"))
        session.record("list_directory", path, error=is_error)
        return result, f"list_directory({path}) -> {_short(result)}", is_error

    return f"Unknown tool: {name}", f"unknown tool {name}", True


# ---------------------------------------------------------------------------
# Agent loop
# ---------------------------------------------------------------------------

def agent_loop(conversation_history, payload, tools, panel_color):
    """Streaming chat loop.

    Returns (response_text, (turn_input, turn_output), tool_count, tool_notes).
    """
    iteration = 0
    turn_input = 0
    turn_output = 0
    tool_count = 0
    tool_notes = []

    prev_tool_signature = None
    repeat_count = 0
    title = f"[bold {panel_color}] TzakGPT (via DeepSeek)[/bold {panel_color}]"

    while iteration < MAX_TOOL_ITERATIONS:
        if check_stop_key():
            console.print("[dim]  Interrupted.[/dim]")
            return "[Interrupted by user]", (turn_input, turn_output), tool_count, tool_notes

        iteration += 1

        stream = clients.ask_deepseek_stream(payload, tools)
        collected_text = ""
        tool_calls_received = None
        stream_usage = {"input": 0, "output": 0}
        error_msg = None

        with Live(console=console, refresh_per_second=15, transient=True) as live:
            live.update(Panel(
                _CyclingSpinner("dots"),
                title=title,
                border_style=panel_color,
                padding=(0, 2),
            ))
            time.sleep(0.15)

            def _paint(text: str):
                if text.strip():
                    live.update(Panel(
                        Markdown(text),
                        title=title,
                        border_style=panel_color,
                        padding=(1, 2),
                    ))

            for event in stream:
                if check_stop_key():
                    live.update(Panel(
                        "[dim]Interrupted.[/dim]",
                        title=title,
                        border_style=panel_color,
                    ))
                    return "[Interrupted by user]", (turn_input, turn_output), tool_count, tool_notes

                kind = event[0]
                if kind == "error":
                    error_msg = event[1]
                    break
                if kind == "text":
                    collected_text += event[1]
                    _paint(collected_text)
                elif kind == "reasoning":
                    continue
                elif kind == "tool_calls":
                    tool_calls_received = event[1]
                    stream_usage = event[2]
                    _paint(collected_text)
                    break
                elif kind == "done":
                    collected_text = event[1]
                    stream_usage = event[2]
                    _paint(collected_text)
                    break

        if error_msg:
            console.print(f"[bold red]{escape(str(error_msg))}[/bold red]")
            return None, None, tool_count, tool_notes

        session.add_tokens(stream_usage["input"], stream_usage["output"])
        session.set_context_tokens(stream_usage["input"])
        turn_input += stream_usage["input"]
        turn_output += stream_usage["output"]

        if not tool_calls_received:
            return collected_text, (turn_input, turn_output), tool_count, tool_notes

        tool_count += len(tool_calls_received)

        signature = json.dumps(
            [
                {
                    "name": (tc.get("function") or {}).get("name", ""),
                    "args": (tc.get("function") or {}).get("arguments", ""),
                }
                for tc in tool_calls_received
            ],
            sort_keys=True,
        )
        if signature == prev_tool_signature:
            repeat_count += 1
            if repeat_count >= TOOL_REPEAT_LIMIT:
                console.print("[dim]  Repeated same tool calls 3 times — stopping.[/dim]")
                return (
                    "Reached maximum tool iterations (repeated calls).",
                    (turn_input, turn_output),
                    tool_count,
                    tool_notes,
                )
        else:
            repeat_count = 0
            prev_tool_signature = signature

        payload.append({
            "role": "assistant",
            "content": collected_text or "",
            "tool_calls": tool_calls_received,
        })

        for tc in tool_calls_received:
            if check_stop_key():
                return "[Interrupted by user]", (turn_input, turn_output), tool_count, tool_notes

            function = tc.get("function") or {}
            name = function.get("name") or ""
            tc_id = tc.get("id") or f"call_{iteration}_{len(tool_notes)}"

            args, arg_error = _parse_tool_args(function.get("arguments"), name or "unknown")

            if arg_error:
                console.print(f"[bold red]  {escape(arg_error)}[/bold red]")
                result = arg_error
                note = f"{name or 'unknown'}: {arg_error}"
            else:
                result, note, _ = _run_tool(name, args)

            tool_notes.append(note)
            payload.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "content": json.dumps({
                    "tool_call_id": tc_id,
                    "name": name,
                    "result": result,
                }),
            })

    return (
        "Reached maximum tool iterations.",
        (turn_input, turn_output),
        tool_count,
        tool_notes,
    )


# ---------------------------------------------------------------------------
# Token bar
# ---------------------------------------------------------------------------

def _context_window() -> int:
    return clients.get_context_window()


def _build_token_bar(used: int, window: int = 0) -> str:
    """Return a 10-character progress bar showing context usage."""
    window = window or _context_window()
    fill = min(used / window, 1.0) if window > 0 else 0.0
    filled_blocks = int(fill * 10)
    return "█" * filled_blocks + "░" * (10 - filled_blocks)


def _token_bar_style(used: int, window: int = 0) -> str:
    """Return a Rich style string for the token bar based on usage percentage."""
    window = window or _context_window()
    pct = min(used / window * 100, 100) if window > 0 else 0.0
    if pct < 10:
        return "dim"
    elif pct < 30:
        return "green"
    elif pct < 60:
        return "bright_yellow"
    elif pct < 85:
        return "orange1"
    else:
        return "bold bright_red"


def show_token_line(turn_input: int, turn_output: int):
    window = _context_window()
    used = session.get_context_tokens()
    if used <= 0:
        # No usage reported by the endpoint — fall back to this turn's payload size.
        used = turn_input + turn_output

    pct = min(used / window * 100, 100) if window > 0 else 0.0
    style = _token_bar_style(used, window)
    totals = session.get_token_totals()

    if pct < 10 and totals["turns"] < 3:
        return

    bar = _build_token_bar(used, window)
    console.print(
        f"[{style}]  [{bar}] {pct:>3.0f}%  {used:>6,} / {window:,} tokens  "
        f"({totals['turns']} turn{'s' if totals['turns'] != 1 else ''})[/{style}]"
    )
    if pct >= CONTEXT_WARN_PCT:
        console.print(
            "[yellow]  ⚠  context filling up — consider /clear or /save before continuing[/yellow]"
        )


def _slash_command_table() -> Table:
    """Return a Rich Table listing all slash commands and prefixes."""
    table = Table(title="Commands & Shortcuts", title_style="bold cyan", box=None)
    table.add_column("Command", style="bold dodger_blue2", width=10)
    table.add_column("Description", style="dim")
    for cmd, desc in SLASH_COMMANDS.items():
        table.add_row(cmd, desc)
    table.add_section()
    table.add_row("")
    table.add_row("[bold]Prefixes[/bold]", "")
    for prefix, desc in _COLOR_PREFIXES.items():
        table.add_row(prefix, desc)
    return table


def _choose_model(label: str = "Choose model:", hint: str = "(default: Flash)",
                  cancellable: bool = False, leading_break: bool = True):
    """Single-key model picker shared by startup and /model.

    Returns "pro", "flash", or None when cancelled.
    """
    if leading_break:
        console.print()
    console.print(
        f"[bold]{label}[/bold] [bold dodger_blue2][F][/bold dodger_blue2]lash or "
        "[bold dodger_blue2][P][/bold dodger_blue2]ro? "
        f"[dim]{hint}[/dim] ",
        end="",
    )
    key = _read_key()

    if key == "p":
        console.print("[bold dodger_blue2]Pro[/bold dodger_blue2]")
        return "pro"
    if key == "f":
        console.print("[bold dodger_blue2]Flash[/bold dodger_blue2]")
        return "flash"
    if key == "\x1b":
        if cancellable:
            console.print("[dim]Cancelled.[/dim]")
            return None
        console.print("[dim]Flash  (default)[/dim]")
        return "flash"
    if key == "":
        # Ctrl+C / Ctrl+D at a single-key prompt: cancel it.
        if cancellable:
            console.print("[dim]Cancelled.[/dim]")
            return None
        raise EOFError
    if key in ("\r", "\n"):
        console.print("[dim]Flash  (default)[/dim]")
        return "flash"

    if cancellable:
        console.print("[dim]Unrecognised — no change.[/dim]")
        return None
    console.print("[dim]Unrecognised input — using default (Flash)[/dim]")
    return "flash"


def handle_slash_command(cmd_line: str, conversation_history, panel_color) -> bool:
    """Handle a slash command. Returns True if consumed, False to pass through to AI."""
    stripped = cmd_line.strip()
    parts = stripped.split()
    command = parts[0].lower() if parts else ""
    arg = " ".join(parts[1:]) if len(parts) > 1 else ""

    if stripped == "/":
        console.print(_slash_command_table())
        return True

    if command == "/help":
        console.print(_slash_command_table())
        return True

    if command == "/clear":
        console.print("[dim]  Clear conversation history? [Y/N] [/dim]", end="")
        key = _read_key()
        console.print("[bold green]Y[/bold green]" if key == "y" else "")
        if key != "y":
            console.print("[dim]Cancelled.[/dim]")
            return True

        conversation_history.clear()
        reset_window()
        session.set_context_tokens(0)
        console.print("[dim]History cleared.[/dim]")

        existing = _session_files()
        if existing:
            latest = existing[0]
            console.print(
                f"[dim]  Also delete saved file '{latest}'? [Y/N] [/dim]", end=""
            )
            key2 = _read_key()
            if key2 == "y":
                console.print("[bold green]Y[/bold green]")
                try:
                    os.remove(os.path.join(SESSION_DIR, latest))
                    console.print(f"[dim]Deleted: {escape(latest)}[/dim]")
                    session.record("delete_session", latest)
                except OSError as e:
                    console.print(f"[yellow]Could not delete {escape(latest)}: {escape(str(e))}[/yellow]")
            else:
                console.print("[dim]Save file kept.[/dim]")
        return True

    if command == "/status":
        log_text = session.get_log_as_text()
        console.print(Panel(escape(log_text), title="Session Activity", border_style="dim"))
        return True

    if command == "/tokens":
        window = _context_window()
        totals = session.get_token_totals()
        context = totals.get("context", 0)
        pct = min(context / window * 100, 100) if window > 0 else 0.0
        style = _token_bar_style(context, window)
        bar = _build_token_bar(context, window)
        console.print("[bold]Token Usage[/bold]")
        console.print(f"  [dim]Turns:   [/dim]{totals['turns']}")
        console.print(f"  [dim]Input:   [/dim]{totals['input']:>6,}")
        console.print(f"  [dim]Output:  [/dim]{totals['output']:>6,}")
        console.print(f"  [dim]Total:   [/dim]{totals['total']:>6,}")
        console.print(
            f"  [dim]Context: [/dim][{style}][{bar}] {pct:.0f}%  "
            f"({context:,} / {window:,})[/{style}]"
        )
        return True

    if command == "/save":
        name = arg if arg else None
        save_session(conversation_history, filename=name)
        return True

    if command == "/load":
        name = arg if arg else None
        if conversation_history:
            console.print(
                "[dim]  Loading a session will replace current history. Continue? [Y/N] [/dim]",
                end="",
            )
            key = _read_key()
            if key != "y":
                console.print("[dim]Cancelled.[/dim]")
                return True
            console.print("[bold green]Y[/bold green]")
        load_session(conversation_history, filename=name)
        return True

    if command == "/model":
        choice = arg.strip().lower() if arg else ""
        if not choice:
            choice = _choose_model(
                label="Switch model:",
                hint="(Esc to cancel, Enter default Flash)",
                cancellable=True,
                leading_break=False,
            )
            if choice is None:
                return True

        if choice in ("pro", "flash"):
            clients.set_model(choice)
            console.print(f"[dim]Model switched to: {escape(clients.get_model())}[/dim]")
            session.record("model_change", clients.get_model())
        else:
            console.print(f"[yellow]Unknown model: {escape(choice)}. Use 'pro' or 'flash'.[/yellow]")
        return True

    if command == "/bell":
        global _BELL_ENABLED
        _BELL_ENABLED = not _BELL_ENABLED
        status = "ON" if _BELL_ENABLED else "OFF"
        console.print(f"[dim]Completion bell: [bold]{status}[/bold][/dim]")
        if _BELL_ENABLED:
            _ring_bell()
        return True

    return False


# ---------------------------------------------------------------------------
# Startup / main loop
# ---------------------------------------------------------------------------

def _print_startup_sessions() -> bool:
    """Show the startup session panel. Returns True if any sessions exist."""
    session_files = _session_files()
    if not session_files:
        return False

    sessions_text = ""
    for sf in session_files[:10]:
        filepath = os.path.join(SESSION_DIR, sf)
        meta = _parse_session_metadata(filepath)
        sessions_text += (
            f"[bold]{escape(sf)}[/bold]"
            f"  [dim]{_session_meta_text(meta)}[/dim]\n"
        )

    sessions_panel = Panel(
        sessions_text.rstrip(),
        title="[bold]Available sessions[/bold]",
        border_style="dodger_blue2",
        padding=(0, 2),
    )

    grid = Table.grid()
    grid.add_column(justify="left", width=75)
    grid.add_column(justify="left")
    grid.add_row(get_header_text(), sessions_panel)
    console.print(grid)
    return True


def _startup_restore(conversation_history) -> str:
    """Offer to resume a session at startup. Returns the restored model id."""
    try:
        user_input = input().strip()
    except (EOFError, KeyboardInterrupt):
        # Ctrl+D / Ctrl+C at startup: the caller prints Ciao! and exits.
        raise EOFError

    if not user_input:
        return ""

    try:
        safe_name = _sanitize_filename(user_input)
    except ValueError:
        console.print(f"[yellow]Invalid filename: {escape(str(user_input))}[/yellow]")
        console.print("[dim]Starting fresh.[/dim]")
        return ""

    if not safe_name.endswith(".json"):
        safe_name += ".json"

    load_path = os.path.join(SESSION_DIR, safe_name)
    if not os.path.exists(load_path):
        console.print(f"[yellow]Session file not found: {escape(safe_name)}[/yellow]")
        console.print("[dim]Starting fresh.[/dim]")
        return ""

    data = _read_session_file(load_path)
    if data is None:
        console.print(f"[yellow]Could not read {escape(safe_name)}[/yellow]")
        console.print("[dim]Starting fresh.[/dim]")
        return ""

    restored_model = _apply_session_data(conversation_history, data)
    console.print(f"[dim]Session restored: {escape(safe_name)}[/dim]")
    return restored_model


def main():
    conversation_history = []
    panel_color = "dodger_blue2"

    os.makedirs(SESSION_DIR, exist_ok=True)

    if _print_startup_sessions():
        console.print(
            "\n[dim]Enter session filename or press Enter to start fresh: [/dim]",
            end="",
        )
        restored_model = _startup_restore(conversation_history)
    else:
        console.print(get_header_text())
        restored_model = ""

    try:
        if restored_model:
            console.print(f"[dim]Model: {clients.get_model()}[/dim]")
        else:
            choice = _choose_model(cancellable=False)
            clients.set_model(choice or "flash")
            console.print(f"[dim]Model: {clients.get_model()}[/dim]")
    except EOFError:
        console.print(f"[bold {panel_color}]Ciao![/bold {panel_color}]")
        return

    if _BELL_ENABLED:
        console.print("[dim]Completion bell: ON[/dim]")
    if _CONFIRM_WRITES:
        console.print("[dim]Write confirmation: ON[/dim]")

    tza_style = Style.from_dict(
        {
            "completion-menu.completion": "bg:#0f2b4a fg:#ffffff",
            "completion-menu.completion.current": "bg:#1c86ee fg:#ffffff bold",
            "prompt-model": "fg:#888888",
        }
    )

    slash_completer = SlashCompleter()

    _paste_store = {"text": None}
    kb = KeyBindings()

    @kb.add("<bracketed-paste>")
    def _handle_paste(event):
        raw = event.data
        pasted = raw.replace("\r\n", "\n").replace("\r", "\n")
        lines_list = pasted.splitlines()
        n_lines = len(lines_list) if lines_list else 1
        n_chars = len(pasted)
        _paste_store["text"] = pasted
        tag = f"⟦ {n_lines} line{'s' if n_lines != 1 else ''} · {n_chars:,} chars ⟧"
        buf = event.app.current_buffer
        buf.set_document(Document(text=tag, cursor_position=len(tag)))

    while True:
        _paste_store["text"] = None
        pt_color = "dodgerblue" if panel_color == "dodger_blue2" else "gold"
        model_tag = clients.get_model_display()
        print()
        try:
            user_prompt = prompt(
                HTML(
                    f'<style color="#888888">[{model_tag}]</style> '
                    f'<b><style color="{pt_color}">You ❯</style></b> '
                ),
                style=tza_style,
                completer=slash_completer,
                key_bindings=kb,
            )
        except KeyboardInterrupt:
            console.print()
            console.print("[dim]  (Ctrl+D or 'exit' to quit)[/dim]")
            continue
        except EOFError:
            console.print(f"[bold {panel_color}]Ciao![/bold {panel_color}]")
            return

        # Restore real paste content if bracketed-paste placeholder was submitted
        if user_prompt.startswith("⟦") and _paste_store["text"] is not None:
            closing = user_prompt.find("⟧")
            suffix = user_prompt[closing + 1:].strip() if closing != -1 else ""
            base = _paste_store["text"]
            user_prompt = (base + " " + suffix).strip() if suffix else base
            _paste_store["text"] = None

        if user_prompt.lower() in ("exit", "quit"):
            console.print(f"[bold {panel_color}]Ciao![/bold {panel_color}]")
            return

        if user_prompt.strip() == "/":
            console.print(_slash_command_table())
            continue

        if user_prompt.startswith("/"):
            if handle_slash_command(user_prompt, conversation_history, panel_color):
                continue

        if user_prompt.startswith("!d") or user_prompt.startswith("!f"):
            prefix = user_prompt[:2]
            rest = user_prompt[2:]
            panel_color = "gold1" if prefix == "!d" else "dodger_blue2"
            if rest.strip() == "":
                console.print(f"[dim]Color: {panel_color}[/dim]")
                continue
            user_prompt = rest.strip()

        if not user_prompt.strip():
            continue

        conversation_history.append({"role": "user", "content": user_prompt})
        session.increment_turn()
        payload, tools = build_payload(conversation_history)

        start = time.time()
        response, turn_usage, tool_count, tool_notes = agent_loop(
            conversation_history, payload, tools, panel_color
        )
        elapsed = time.time() - start

        if response is None:
            conversation_history.pop()
            continue

        if not response.strip():
            console.print("[dim]  (empty response)[/dim]")
            conversation_history.pop()
            continue

        stored = response
        if tool_notes:
            stored += "\n\n---\n[Tool actions this turn: " + "; ".join(tool_notes) + "]"
        conversation_history.append({"role": "assistant", "content": stored})

        subtitle_parts = [f"[dim]{elapsed:.2f}s[/dim]"]
        if tool_count > 0:
            subtitle_parts.append(
                f"[dim]{tool_count} tool{'s' if tool_count != 1 else ''} used[/dim]"
            )
        subtitle = " — ".join(subtitle_parts)

        rendered_markdown = Markdown(response)
        panel = Panel(
            rendered_markdown,
            title=f"[bold {panel_color}] TzakGPT (via DeepSeek)[/bold {panel_color}]",
            subtitle=subtitle,
            border_style=panel_color,
            padding=(1, 2),
        )
        console.print(panel)
        if turn_usage:
            show_token_line(turn_usage[0], turn_usage[1])

        _ring_bell()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        console.print(f"\n[bold dodger_blue2]Ciao![/bold dodger_blue2]")
    except Exception as exc:
        console.print(f"\n[bold red]Unexpected error: {escape(str(exc))}[/bold red]")
        console.print("[dim]The app stopped cleanly instead of showing a traceback.[/dim]")
