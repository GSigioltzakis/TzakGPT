import os
import locale
import shutil
import subprocess
import difflib

DEFAULT_MAX_TOOL_CHARS = 24_000
DIR_ENTRY_LIMIT = 300

# Never read or written -- these hold secrets.
_SECRET_BASENAMES = {
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    ".netrc",
    "_netrc",
    "id_rsa",
    "id_ed25519",
    "credentials",
}
_SECRET_ALLOWED = {".env.example", ".env.sample", ".env.template"}

# Never written, readable if the read scope allows it.
_WRITE_PROTECTED_DIRS = {".git", ".hg", ".svn", "sessions"}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _max_tool_chars() -> int:
    raw = (os.getenv("TZAK_MAX_TOOL_CHARS") or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_TOOL_CHARS
    except ValueError:
        value = DEFAULT_MAX_TOOL_CHARS
    return max(1000, value)


def _truncate(text: str) -> str:
    limit = _max_tool_chars()
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n... [truncated {omitted:,} chars of {len(text):,} total]"


def _within(path: str, root: str) -> bool:
    """True if path is root or lives underneath it (symlinks resolved)."""
    try:
        real_root = os.path.realpath(root)
        return os.path.commonpath([os.path.realpath(path), real_root]) == real_root
    except (ValueError, OSError):
        # ValueError on Windows means a different drive.
        return False


def _scope(write: bool) -> str:
    name = "TZAK_WRITE_SCOPE" if write else "TZAK_READ_SCOPE"
    default = "cwd" if write else "any"
    return (os.getenv(name) or default).strip().lower()


def _resolve(path: str, write: bool) -> tuple:
    """Resolve a requested path to an absolute path, or refuse it.

    Returns (absolute_path, None) or (None, "ERROR: ...").
    """
    if not isinstance(path, str) or not path.strip():
        return None, "ERROR: empty path"

    expanded = os.path.expanduser(path.strip())
    if not os.path.isabs(expanded):
        expanded = os.path.join(os.getcwd(), expanded)

    try:
        real = os.path.realpath(os.path.normpath(expanded))
        root = os.path.realpath(os.getcwd())
    except OSError as e:
        return None, f"ERROR: cannot resolve path: {e}"

    scope = _scope(write)
    if scope in ("cwd", "project", "strict") and not _within(real, root):
        return None, (
            f"ERROR: refused -- {path} is outside the working directory "
            f"({scope} scope; set TZAK_{'WRITE' if write else 'READ'}_SCOPE=any to allow)"
        )

    base = os.path.basename(real)
    lowered = base.lower()
    if lowered not in _SECRET_ALLOWED:
        if lowered in _SECRET_BASENAMES or lowered.startswith(".env."):
            return None, f"ERROR: refused -- {base} looks like a secrets file"

    if write:
        # Inspect every parent component of the resolved path, not just paths
        # inside the working directory: "never write under .git/" has to hold
        # even when TZAK_WRITE_SCOPE=any points somewhere else.
        parent_parts = [
            p.lower()
            for p in os.path.normpath(real).split(os.sep)[:-1]
            if p
        ]
        for part in parent_parts:
            if part in _WRITE_PROTECTED_DIRS:
                return None, f"ERROR: refused -- writing inside '{part}/' is not allowed"

    if write and os.path.isdir(real):
        return None, f"ERROR: {path} is a directory (use list_directory)"

    return real, None


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def read_file(path: str) -> str:
    real, err = _resolve(path, write=False)
    if err:
        return err
    if os.path.isdir(real):
        return "ERROR: that path is a directory (use list_directory)"

    try:
        with open(real, "rb") as f:
            raw = f.read()
    except Exception as e:
        return f"ERROR: {e}"

    try:
        return _truncate(raw.decode("utf-8"))
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
        return _truncate(text) + "\n... [not valid UTF-8; unreadable bytes replaced]"


def write_file(path: str, new_content: str, confirm=None) -> dict:
    """Write a file. Never raises -- failures come back as ok=False.

    Returns {"ok": bool, "diff": list, "message": str}.
    `confirm` is an optional callback (diff, path) -> bool used as a gate.
    """
    result = {"ok": False, "diff": [], "message": ""}

    if not isinstance(new_content, str):
        result["message"] = "ERROR: content must be a string"
        return result

    real, err = _resolve(path, write=True)
    if err:
        result["message"] = err
        return result

    existed = os.path.exists(real)
    raw_old = b""
    old_content = ""
    replaced_bytes = False

    if existed:
        try:
            with open(real, "rb") as f:
                raw_old = f.read()
        except Exception as e:
            result["message"] = f"ERROR: cannot read existing file: {e}"
            return result
        try:
            old_content = raw_old.decode("utf-8")
        except UnicodeDecodeError:
            old_content = raw_old.decode("utf-8", errors="replace")
            replaced_bytes = True

    diff = list(difflib.unified_diff(
        old_content.splitlines(), new_content.splitlines(), lineterm=""
    ))
    result["diff"] = diff

    if existed and not diff and not replaced_bytes:
        result["ok"] = True
        result["message"] = f"File unchanged: {path} (no write needed)"
        return result

    if confirm is not None:
        try:
            approved = bool(confirm(diff, real))
        except Exception:
            approved = False
        if not approved:
            result["message"] = f"User declined the write to {path}."
            return result

    if existed and _env_flag("TZAK_BACKUP", True):
        try:
            shutil.copy2(real, real + ".bak")
        except Exception as e:
            result["message"] = f"ERROR: could not create backup, write aborted: {e}"
            return result

    parent = os.path.dirname(real)
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except Exception as e:
            result["message"] = f"ERROR: cannot create directory: {e}"
            return result

    try:
        with open(real, "w", encoding="utf-8", newline="") as f:
            f.write(new_content)
    except Exception as e:
        result["message"] = f"ERROR: {e}"
        return result

    note = ""
    if replaced_bytes:
        note = " (previous file was not valid UTF-8; backup kept)"
    result["ok"] = True
    result["message"] = f"File written: {path}{note}"
    return result


def _decode_output(raw: bytes) -> str:
    """Decode command output without ever raising on odd bytes.

    UTF-8 is tried first (modern tools), then the console locale (cp1253 on a
    Greek Windows install), then a lossy fallback.  This is what used to crash
    with UnicodeDecodeError inside subprocess's reader thread.
    """
    if not raw:
        return ""
    for encoding in ("utf-8", locale.getpreferredencoding(False), "cp1252"):
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def run_command(cmd: str) -> str:
    try:
        result = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            timeout=60,
        )
        output = _decode_output((result.stdout or b"") + (result.stderr or b""))
        return _truncate(output.strip() or "(no output)")
    except subprocess.TimeoutExpired:
        return "ERROR: Command timed out after 60 seconds."
    except Exception as e:
        return f"ERROR: {e}"


def list_directory(path: str = ".") -> dict:
    real, err = _resolve(path if path else ".", write=False)
    if err:
        return {"files": [], "dirs": [], "error": err}

    try:
        entries = os.listdir(real)
    except Exception as e:
        return {"files": [], "dirs": [], "error": str(e)}

    files = sorted(e for e in entries if os.path.isfile(os.path.join(real, e)))
    dirs = sorted(e for e in entries if os.path.isdir(os.path.join(real, e)))

    payload = {"files": files, "dirs": dirs}
    if len(files) > DIR_ENTRY_LIMIT or len(dirs) > DIR_ENTRY_LIMIT:
        payload["files"] = files[:DIR_ENTRY_LIMIT]
        payload["dirs"] = dirs[:DIR_ENTRY_LIMIT]
        payload["truncated"] = True
        payload["note"] = (
            f"shown first {DIR_ENTRY_LIMIT} entries; "
            f"{max(0, len(files) - DIR_ENTRY_LIMIT)} files and "
            f"{max(0, len(dirs) - DIR_ENTRY_LIMIT)} dirs omitted "
            f"({len(files)} files and {len(dirs)} dirs total)"
        )
    return payload
