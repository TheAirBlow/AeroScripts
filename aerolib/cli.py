"""Helpers shared by the command-line scripts."""
import sys

from rich.markup import escape

from aerolib.ui import console, err_console

def confirm(message, assume_yes=False):
    """Asks a yes/no question, with the confirmation on a second line; assume_yes skips the prompt."""
    if assume_yes:
        return True
    console.print(escape(message), highlight=False)
    console.print("Are you sure you want to go ahead? [muted]\\[y/N][/muted] ", end="", highlight=False)
    try:
        answer = input()
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def run(main):
    """Runs main() and exits quietly on Ctrl-C."""
    try:
        main()
    except KeyboardInterrupt:
        err_console.print("\n[warn]Interrupted[/warn]")
        sys.exit(130)
