import re
import shutil
import readchar
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich import box


console = Console()


# ---------------------------------------------------------------------------
# Single-key reading with Ctrl+C treated as "cancel" rather than a crash
# ---------------------------------------------------------------------------

def _safe_readkey():
    """Return a lowercased key, or None if the read was interrupted."""
    try:
        return readchar.readkey().lower()
    except KeyboardInterrupt:
        return None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Diff / action border colours — tied to action type, not random
# ---------------------------------------------------------------------------
def _diff_border_style(action: str = "write"):
    """Return a border colour keyed to the action type.

    Writes  → green   (creating / changing)
    Reads   → blue    (inspecting)
    Shell   → yellow  (caution)
    """
    styles = {
        "write": "bright_green",
        "read":  "bright_blue",
        "shell": "bright_yellow",
    }
    return styles.get(action, "bright_green")


# ---------------------------------------------------------------------------
# Action colours per tool type
# ---------------------------------------------------------------------------
_ACTION_STYLES = {
    "Reading": "bold bright_blue",
    "Writing": "bold bright_yellow",
    "Listing": "bold cyan",
    "Running": "bold yellow",
}


# ---------------------------------------------------------------------------
# Diff display
# ---------------------------------------------------------------------------
def show_diff(diff: list, action: str = "write"):
    if not diff:
        console.print("[dim]    No changes.[/dim]")
        return

    old_line = 0
    new_line = 0
    lines = []
    for line in diff:
        if line.startswith("---") or line.startswith("+++"):
            continue
        if line.startswith("@@"):
            match = re.search(r"-(\d+)(?:,\d+)? \+(\d+)", line)
            if match:
                old_line = int(match.group(1))
                new_line = int(match.group(2))
            continue
        if line.startswith("-"):
            lines.append(f"[bold red]{old_line:>4} - {escape(line[1:])}[/bold red]")
            old_line += 1
        elif line.startswith("+"):
            lines.append(f"[bold green]{new_line:>4} + {escape(line[1:])}[/bold green]")
            new_line += 1
        else:
            old_line += 1
            new_line += 1

    if lines:
        # Adaptive width: fit the terminal, capped at 120
        term_width = shutil.get_terminal_size().columns
        diff_width = min(term_width - 10, 120)
        if diff_width < 40:
            diff_width = 40

        content = "\n".join(lines)
        panel = Panel(
            content,
            border_style=_diff_border_style(action),
            padding=(0, 1),
            width=diff_width,
            box=box.SQUARE,
        )
        console.print(panel)


def show_action(label: str, detail: str = ""):
    style = _ACTION_STYLES.get(label, "bold cyan")
    detail_str = f" [dim]{escape(str(detail))}[/dim]" if detail else ""
    # Subtle indent so actions nest visually under the assistant's response
    console.print(f"  [{style}]{label}[/{style}]{detail_str}")


def show_result(output: str):
    # Tool output is arbitrary text: escape it so Rich never mistakes a
    # bracket sequence in it for markup (findstr output is the classic case).
    text = "" if output is None else str(output)
    console.print(Panel(f"[dim]{escape(text)}[/dim]", border_style="dim", padding=(0, 1)))


def confirm_command(cmd: str) -> str:
    """Ask whether to run a shell command.

    Returns "y", "n", or ("e", edited_command).
    """
    console.print(f"\n[bold yellow]  About to run:[/bold yellow] [white]{escape(cmd)}[/white]")
    console.print("[dim]  [Y] Run   [N] Skip   [E] Edit[/dim]  ", end="")
    while True:
        key = _safe_readkey()
        if key is None:
            console.print("[bold red]N[/bold red]")
            return "n"
        if key == "y":
            console.print("[bold green]Y[/bold green]")
            return "y"
        if key == "n":
            console.print("[bold red]N[/bold red]")
            return "n"
        if key == "e":
            console.print("[bold yellow]E[/bold yellow]")
            try:
                edited = console.input("  [bold yellow]Edit command:[/bold yellow] ")
            except (KeyboardInterrupt, EOFError):
                console.print("[bold red]N[/bold red]")
                return "n"
            return ("e", edited.strip())


def confirm_write(diff: list, path: str) -> bool:
    """Opt-in gate before a file write (enabled by TZAK_CONFIRM_WRITES=1)."""
    console.print(f"\n[bold yellow]  About to write:[/bold yellow] [white]{escape(str(path))}[/white]")
    show_diff(diff)
    console.print("[dim]  [Y] Write   [N] Skip[/dim]  ", end="")
    while True:
        key = _safe_readkey()
        if key is None:
            console.print("[bold red]N[/bold red]")
            return False
        if key == "y":
            console.print("[bold green]Y[/bold green]")
            return True
        if key == "n":
            console.print("[bold red]N[/bold red]")
            return False
