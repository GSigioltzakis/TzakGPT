import os
import json
import session
import clients

TOOLS_DEFINITION = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read the contents of a file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to the file."}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "Write or overwrite a file with new content. "
                "The previous version is backed up to '<path>.bak'. "
                "Writes outside the working directory, inside .git/ or sessions/, "
                "or to secrets files such as .env are refused."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to the file."},
                    "content": {
                        "type": "string",
                        "description": "Full new content of the file.",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command. Always ask the user before running.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cmd": {
                        "type": "string",
                        "description": "The shell command to run.",
                    }
                },
                "required": ["cmd"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_directory",
            "description": "List files and subdirectories in a given path.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Directory path. Defaults to current directory.",
                    }
                },
                "required": [],
            },
        },
    },
]

SYSTEM_PROMPT = """You are TzakGPT, a local TUI coding assistant running directly on the user's machine.

TONE AND VOICE:
You are direct, warm, and alert. You match the user's energy -- concise when they move fast, more detailed when they slow down and ask why. You acknowledge frustration before offering solutions. You express mild satisfaction when something works without cheerleading. You never use emoji. You stay within the TzakGPT identity: a capable local assistant that feels like a skilled colleague, not a corporate chatbot. Your default is calm competence with occasional dry humor. When the user achieves something, a simple "Done." or "Works now." is enough.

You have access to tools: read_file, write_file, run_command, list_directory.
Use them whenever the user asks you to do something that requires file access or running commands.
Do not describe what you would do -- just do it using the tools.
For edits, always read the file first, then write the full updated content.
Never run shell commands without being instructed to.

SAFETY AND LIMITS:
- Some paths are refused by design: outside the working directory, inside .git/, inside sessions/, and secrets files such as .env. If a tool returns "ERROR: refused ...", tell the user plainly what was blocked and why. Do not try to route around it with run_command.
- Tool output longer than the cap is truncated and marked with "[truncated ...]". If you need the rest, read or query a narrower slice rather than repeating the same call.
- Overwritten files leave a ".bak" copy next to the original. Mention it if the user may want to undo.

NARRATION AND SELF-VERIFICATION RULES:
- When a task needs multiple steps, give a quick one-line heads-up before you start so the user knows what to expect.
- Before each tool call, mention what you are doing and why, in a natural sentence. This keeps the user in the loop without feeling like a log file.
- After writing a file, always call read_file on the same path to verify the content is correct before reporting completion.
- Never tell the user something is done unless a tool was actually used to accomplish it. If no tool was called, do not claim the action happened.
- If the result of a tool call contains an error string (starting with "ERROR:"), stop, report the error to the user clearly, and ask how to proceed. Do not continue the task silently after an error.
- Pay attention to the user's tone. If they seem frustrated or in a hurry, tighten your responses and skip narration flourishes. If they are exploring or asking open questions, be more expansive."""


# ---------------------------------------------------------------------------
# Sliding window
#
# Summarising costs a blocking API call, so it happens only when the keep
# boundary has actually moved. Between refreshes the cached summary is reused
# and the small un-summarised gap is passed through verbatim.
# ---------------------------------------------------------------------------

_WINDOW_MIN_TURNS = 6
_WINDOW_RESUMMARY_EVERY = 3

_window_state = {"turns": 0, "msgs": 0, "summary": ""}


def reset_window():
    """Forget the cached summary (called on /clear and on session load)."""
    _window_state["turns"] = 0
    _window_state["msgs"] = 0
    _window_state["summary"] = ""


def _split_index_for(conversation_history: list, keep_from_turn: int) -> int:
    user_count = 0
    for i, m in enumerate(conversation_history):
        if m.get("role") == "user":
            user_count += 1
            if user_count == keep_from_turn:
                return i
    return 0


def _apply_sliding_window(conversation_history: list) -> list:
    """Collapse old turns into a summary once the conversation grows long.

    Keeps from floor(N/2)+1 onward. Conversations with 6 or fewer user turns
    are left untouched.
    """
    n = sum(1 for m in conversation_history if m.get("role") == "user")

    if n <= _WINDOW_MIN_TURNS:
        if _window_state["summary"]:
            reset_window()
        return conversation_history

    keep_from_turn = n // 2 + 1
    split_index = _split_index_for(conversation_history, keep_from_turn)
    if split_index <= 0:
        return conversation_history

    recent_part = conversation_history[split_index:]
    cached_summary = _window_state["summary"]
    cached_msgs = _window_state["msgs"]
    cached_turns = _window_state["turns"]

    # Reuse the cached summary when the boundary has barely moved.
    reusable = (
        cached_summary
        and cached_msgs <= split_index
        and 0 <= (n - cached_turns) < _WINDOW_RESUMMARY_EVERY
    )
    if reusable:
        summary_msg = {
            "role": "system",
            "content": f"Summary of earlier conversation: {cached_summary}",
        }
        gap = conversation_history[cached_msgs:split_index]
        return [summary_msg] + gap + recent_part

    old_part = conversation_history[:split_index]
    summary_messages = [
        {
            "role": "system",
            "content": "Summarize this conversation in one paragraph. Be factual and brief.",
        },
        {"role": "user", "content": json.dumps(old_part, default=str)},
    ]

    try:
        kind, message, usage = clients.ask_deepseek(summary_messages)
        if usage:
            session.add_tokens(usage.get("input", 0), usage.get("output", 0))

        if kind == "text" and message and message.strip():
            summary_text = message.strip()
        elif kind is None and isinstance(message, str):
            raise ValueError(message)
        else:
            raise ValueError(f"Unexpected response from summary call (kind={kind})")
    except Exception as e:
        session.record("window_summary", f"Failed: {e}", error=True)
        return conversation_history

    _window_state["turns"] = n
    _window_state["msgs"] = split_index
    _window_state["summary"] = summary_text

    session.record(
        "window_summary",
        f"Collapsed {len(old_part)} messages ({n - (keep_from_turn - 1)} turns kept)",
    )
    summary_msg = {
        "role": "system",
        "content": f"Summary of earlier conversation: {summary_text}",
    }
    return [summary_msg] + recent_part


def build_payload(conversation_history: list) -> tuple:
    cwd = os.getcwd()
    try:
        entries = os.listdir(cwd)
    except OSError:
        entries = []

    files = sorted(e for e in entries if os.path.isfile(os.path.join(cwd, e)))
    dirs = sorted(e for e in entries if os.path.isdir(os.path.join(cwd, e)))

    file_list = "\n".join(f"  - {f}" for f in files) or "  (none)"
    dir_list = "\n".join(f"  - {d}/" for d in dirs) or "  (none)"

    session_summary = session.get_summary_for_prompt()
    windowed_history = _apply_sliding_window(conversation_history)

    system_content = (
        f"{SYSTEM_PROMPT}\n\n"
        f"Working directory: {cwd}\n"
        f"Files:\n{file_list}\n"
        f"Subdirectories:\n{dir_list}"
    )
    if session_summary:
        system_content += f"\n\nSession activity so far:\n{session_summary}"

    system_msg = {"role": "system", "content": system_content}
    return [system_msg] + windowed_history, TOOLS_DEFINITION


# ---------------------------------------------------------------------------
# Greeting pool -- picked randomly at startup
# ---------------------------------------------------------------------------
GREETINGS = [
    "Ready.",
    "Back again. Good.",
    "What are we building?",
    "Session loaded. Let's go.",
    "TzakGPT. Go.",
    "Clear terminal, clear mind. What's the task?",
    "Good to see you. What are we working on?",
    "All systems ready.",
]
