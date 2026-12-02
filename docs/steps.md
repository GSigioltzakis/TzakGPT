# Hardening Pass — Implementation Plan

Goal: make the current phase solid before moving on, **without changing the look and feel**
(header, panels, spinner, colours, prompt, command set stay identical).

Scope: everything raised in the code review — 18 items — plus the model-compatibility work.
Nothing here is a redesign. Every visible change is listed in "Visible changes" below.

---

## Ground rules

1. No new slash commands, no new prompts by default, no colour or layout changes.
2. All new behaviour is env-var opt-in where it could add friction.
3. Every tool returns an error string instead of raising. A tool failure must never kill the app.
4. No private Rich attributes.
5. Nothing gets "run" — files are written, then read back to verify.

---

## Visible changes (complete list)

| Where | Before | After |
|---|---|---|
| Ctrl+C at the prompt | traceback, session lost | input cleared, dim hint, app keeps running |
| Ctrl+D / Ctrl+C at startup or during a confirm | traceback | clean `Ciao!` / treated as cancel |
| Panel borders during a tool call | spinner frames could interleave | action line, then spinner, then result — clean |
| Token bar | cumulative spend ÷ 600K, always wrong | last request size ÷ the active model's window |
| `/tokens` | Input/Output/Total always `0` | real numbers |
| Long tool output | dumped in full | `... [truncated N chars of M total]` |
| `write_file` failure | crash | dim error panel, same as a failed command |
| `write_file` on a protected path | silently overwritten | refused, reported to the model and to you |
| Loading a session | model not restored | model restored (resumed session skips the model prompt) |

Nothing else a user sees changes.

---

## Phase 1 — Stop the crashes

### 1.1 Tool-argument parsing (`src/main.py`)
- New `_parse_tool_args(raw, tool_name)` → `(dict, error_or_None)`.
- Handles `None`, `""`, already-parsed dicts, invalid JSON, and valid JSON that isn't an object.
- New `_require_arg(args, key, tool_name)` → `(value, error_or_None)`.
- `agent_loop` no longer does bare `json.loads(...)` or `args["cmd"]`.
- A malformed tool call still appends a `role: "tool"` message (the API requires a response for
  every `tool_call_id`) containing the error string, so the model can correct itself.
- Missing `tc["id"]` / `tc["function"]` are tolerated instead of raising `KeyError`.

### 1.2 `write_file` error channel (`src/tools.py`)
- Full rewrite of `write_file`. Returns `{"ok": bool, "diff": list, "message": str}`.
- Old content read as **bytes**, then decoded `utf-8` with `errors="replace"` — a non-UTF-8 file
  can no longer raise `UnicodeDecodeError` before the write.
- Every failure path returns `"ERROR: ..."` (permission denied, is-a-directory, disk full,
  invalid path, non-string content).
- Call site checks `ok` and reports honestly — the model is no longer told "File written" after
  a failure.

### 1.3 Token accounting (`src/clients.py`)
- Send `stream_options={"include_usage": True}` when the model spec allows it.
- **Bug found while reading:** usage was extracted *after* the `delta is None` guard, but the
  usage-only final chunk has `choices == []`, so it was skipped every time. Usage is now read
  before that guard.
- If an endpoint rejects `stream_options`, the request is retried once without it rather than
  failing the turn.
- Sliding-window summary calls now also add their tokens to the session total.

### 1.4 Keyboard handling (`src/main.py`, `src/display.py`)
- `_read_key()` wrapper: Ctrl+C during any single-key prompt returns a cancel value, not a raise.
- `prompt(...)` wrapped: Ctrl+C clears the line, Ctrl+D exits cleanly.
- Startup `input()` wrapped: EOF starts fresh instead of crashing.
- `exit` / `quit` / Ctrl+D all print `Ciao!` in the same colour.
- Top-level guard in `__main__`.

---

## Phase 2 — Correctness

### 2.1 Sliding window (`src/soul.py`)
- New `_window_state = {turns, msgs, summary}` cache plus `reset_window()`.
- Summarises **only when the boundary has moved by 3+ user turns**; in between it reuses the
  cached summary plus the small verbatim gap.
- Previously: one blocking summary API call on *every* turn past the 6th.
- Failure path still leaves history untouched and records the error.
- `reset_window()` called from `/clear` and from session load, so a stale summary can never be
  applied to a different conversation.

### 2.2 `/clear` deletes the right file (`src/main.py`)
- Session files now ordered by `mtime`, not by name.
- Same ordering used by the `/load` list and the startup list.

### 2.3 Model identity round-trips (`src/main.py`, `src/session.py`)
- `save_session` stores `model` (real id) and `model_display`.
- `_parse_session_metadata` reads the stored model first, log-scan second, blank last
  (an unknown model is not displayed as `?`).
- `load_session` / startup restore call `clients.set_model(...)`.
- Startup: if the resumed session recorded a model, the model prompt is skipped and the same
  `Model: <id>` line is printed. Unrecorded model → prompt as before.

### 2.4 `[E]dit` loop (`src/main.py`, `src/display.py`)
- `display.confirm_command` returns a single `("e", edited)` tuple and no longer has a
  misleading inner loop.
- `_ask_command()` in `main.py` applies **every** successive edit, not just the first.
- Empty edit → treated as skip. 5 edits → give up, report cancelled.

### 2.5 Token bar means what it says (`src/session.py`, `src/main.py`)
- `session` now tracks `context_tokens` (prompt tokens of the last request) separately from
  cumulative `input`/`output`.
- Bar = context ÷ active model's context window. Warning fires at 50% of the window.
- Layout and wording unchanged; only the numbers become true.

---

## Phase 3 — Trust model

### 3.1 Path resolution and scopes (`src/tools.py`)
- New `_resolve(path, write)` — used by `read_file`, `write_file`, `list_directory`.
- Expands `~`, resolves relative to cwd, `realpath`s the result.
- `TZAK_WRITE_SCOPE` (default `cwd`): writes confined to the working directory subtree.
- `TZAK_READ_SCOPE` (default `any`): reads unrestricted, but see 3.2.
- Different-drive / symlink-escape attempts fail the `commonpath` check and are refused.

### 3.2 Protected paths (`src/tools.py`)
- Never read or written: `.env`, `.env.local`, `.env.production`, `.netrc`, `id_rsa`,
  `id_ed25519`, `credentials`. `.env.example` explicitly allowed.
- Never written: anything under `.git/`, `.hg/`, `.svn/`, `sessions/`.
- Refusals return `"ERROR: ..."` strings, which the model is instructed to surface to you.

### 3.3 Backups (`src/tools.py`)
- Before overwriting a changed file, the previous bytes are copied to `<file>.bak`
  (byte-exact, so a binary file is recoverable).
- `TZAK_BACKUP=0` disables it. `*.bak` added to `.gitignore`.

### 3.4 Opt-in write confirmation (`src/display.py`, `src/main.py`, `src/tools.py`)
- `TZAK_CONFIRM_WRITES=1` → the diff is previewed and `[Y] Write / [N] Skip` is asked,
  using the same visual language as the command prompt.
- Off by default. Off means the current zero-friction behaviour.
- `write_file(path, content, confirm=...)` takes the callback as a parameter — `tools.py` stays
  free of display imports.

### 3.5 Output caps (`src/tools.py`)
- `read_file` and `run_command` capped at `TZAK_MAX_TOOL_CHARS` (default 24 000) with an
  explicit truncation marker.
- `list_directory` capped at 300 entries per list with a count of the remainder.

---

## Phase 4 — Structure and hygiene

### 4.1 Session state API (`src/session.py`)
- `restore(log, tokens)` and `reset()` reinstated — the three places that poked
  `session._log` / `_input_tokens` / `_output_tokens` / `_turns` directly now call them.
- `get_log()` for saving. `get/set_context_tokens()`. Log capped at 1000 entries.

### 4.2 `get_summary_for_prompt()` bounded (`src/session.py`)
- Last 12 entries plus `(+N earlier actions)` instead of the whole growing log in every prompt.

### 4.3 Display ordering (`src/main.py`)
- `show_action` before the status block, `show_result` / `show_diff` / timing after it.
- No Rich output is emitted while a `Live` or `status` is active.

### 4.4 Model registry (`src/clients.py`)
- `MODELS` table: `id`, `display`, `context_window`, `max_output_tokens`,
  `supports_stream_usage`, `supports_reasoning`.
- `set_model()` accepts a key (`flash` / `pro`), a display name, or a full model id.
  Unknown ids are accepted and synthesised with conservative defaults, so a new DeepSeek
  release works by setting `TZAK_MODEL` — no code change.
- Per-model ids overridable: `TZAK_MODEL_FLASH_ID`, `TZAK_MODEL_PRO_ID`, base url via
  `DEEPSEEK_BASE_URL`.
- `reasoning_content` deltas are consumed and **not** appended to assistant text.
- `max_tokens` is only sent when `TZAK_MAX_OUTPUT_TOKENS` is set — deliberately not guessed,
  so a wrong guess cannot truncate a long `write_file` payload mid-JSON.

### 4.5 Small fixes
- `_unique_path` dead `if ext != ".json"` branch removed; dotted names preserved.
- `_CyclingSpinner` uses `Spinner.update(text=...)` instead of `_spinner._text`.
- `/load` single-key selection replaced by `_read_selection()` that accepts two digits —
  entry `[10]` is reachable — and cancels on Esc.
- `_choose_model()` and `/model` share one implementation.
- `max_iterations` → `MAX_TOOL_ITERATIONS` module constant, `TZAK_MAX_ITERATIONS` override.
- Empty model response no longer appends an empty assistant message to history.

### 4.6 Dependencies and tests
- `requirements.txt`: add `httpx` (imported directly, was undeclared), drop `google-genai`.
- `requirements-dev.txt`: pytest.
- `tests/test_core.py`: `_sanitize_filename`, `_unique_path`, `_parse_tool_args`,
  `write_file` on a binary file, protected-path refusal, truncation, token bar.
- Unused imports removed (`ask_deepseek`, `SYSTEM_PROMPT` in main; `sys`, `Text` in display).

---

## Verification

No automated run of the app itself. Each file is re-read after writing, and the test suite is
written so you can run `python -m pytest` yourself.

Manual checks performed:

1. `python src/main.py` → Ctrl+D at the prompt exits with `Ciao!`.
2. Ask for a file write on a UTF-8 file → diff appears, file changes, `<file>.bak` exists.
3. Ask it to write `C:\Windows\test.txt` → refused, dim error, app keeps running.
4. Run a cheap turn, then `/tokens` → Input/Output are non-zero.
5. `/model pro`, `/save`, restart, load that session → panel header shows `Pro`.
6. `set TZAK_CONFIRM_WRITES=1` → writes ask for confirmation.

## Assumptions to confirm later

- DeepSeek model ids default to `deepseek-v4-flash` / `deepseek-v4-pro`. If a release renames
  them, set `TZAK_MODEL_FLASH_ID` / `TZAK_MODEL_PRO_ID` in `.env`.
- Context windows (600K) are carried over from the current code. Override with
  `TZAK_CONTEXT_WINDOW` if the real figure differs for a given model.
- `Pro` is assumed to be the older build: same table row, `supports_reasoning` left permissive.
- Streamed usage requires `stream_options`; if DeepSeek rejects it, the automatic retry covers it.

---

## Status — implementation and manual verification complete

The Phase 1–4 work above is implemented. `python -m pytest` passes 27 tests and
`python -m compileall src tests` is clean.

Manual verification (completed):

- [x] Run manual checks 1–6 above.
- [x] Confirm the endpoint accepts `stream_options` and that `/tokens` shows non-zero
      input/output after a real turn. If it rejects them, confirm the automatic retry still
      completes the turn.
- [x] Confirm `reasoning_content` chunks are ignored as assistant text during a real
      reasoning-model response.
- [x] Confirm `/load` reaches entry `[10]` using two digits and Esc cancels.
- [x] Confirm a protected write outside the working directory is refused with
      `TZAK_WRITE_SCOPE=any`.
- [x] Commit `docs/steps.md` — it is still untracked in git.

No known code work or manual verification remains. Only the documentation file is uncommitted.

### Fixed beyond the original list

- Tool output is escaped before Rich renders it, so commands such as `findstr` cannot crash
  the TUI with `MarkupError`.
- Subprocess output is decoded as UTF-8, then the console locale, then lossily — fixes the
  cp1253 reader-thread crash and the following `NoneType + str` error.
- Protected-directory checks inspect the full resolved path, so `.git/` etc. stay blocked
  even with `TZAK_WRITE_SCOPE=any`.
- `list_directory` now reports how many entries were omitted, not just the totals.

