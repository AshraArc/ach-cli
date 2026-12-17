"""Shell completion script generators for bash, zsh, fish, and PowerShell (pwsh)."""

from typing import Tuple

SUPPORTED_SHELLS: Tuple[str, ...] = ("bash", "zsh", "fish", "pwsh")

SUBCOMMANDS: Tuple[str, ...] = (
    "sync",
    "mcp",
    "watch",
    "init",
    "doctor",
    "backup",
    "reindex",
    "prune",
    "stats",
    "context",
    "completions",
    "skill",
    "undo",
    "mv",
    "rm",
)

FLAGS: Tuple[str, ...] = (
    "-h",
    "--help",
    "-v",
    "--version",
    "-l",
    "--list",
    "-a",
    "--all",
    "-s",
    "--search",
    "--days",
    "-H",
    "--hours",
    "--cli",
    "-p",
    "--profile",
    "--all-profiles",
    "--repo",
    "--tag",
    "--json",
    "--verbose",
    "-x",
    "--export",
    "-d",
    "--delete",
    "--groups-cli",
    "--set-title",
    "--older-than",
    "--dry-run",
    "--yes",
    "--force",
    "--out",
    "--remote",
    "--update",
    "--uninstall",
)


def _bash_script() -> str:
    cmds = " ".join(SUBCOMMANDS)
    flags = " ".join(FLAGS)
    return f"""# bash completion for ach
_ach_completions() {{
    local cur prev
    cur="${{COMP_WORDS[COMP_CWORD]}}"
    prev="${{COMP_WORDS[COMP_CWORD-1]}}"
    if [[ "$prev" == "completions" ]]; then
        COMPREPLY=( $(compgen -W "bash zsh fish pwsh" -- "$cur") )
        return 0
    fi
    if [[ "$prev" == "watch" ]]; then
        COMPREPLY=( $(compgen -W "start stop status" -- "$cur") )
        return 0
    fi
    if [[ "$cur" == -* ]]; then
        COMPREPLY=( $(compgen -W "{flags}" -- "$cur") )
    else
        COMPREPLY=( $(compgen -W "{cmds}" -- "$cur") )
    fi
}}
complete -F _ach_completions ach
"""


def _zsh_script() -> str:
    cmds = " ".join(SUBCOMMANDS)
    flags = " ".join(FLAGS)
    return f"""#compdef ach
_ach() {{
    local -a commands flags
    commands=({cmds})
    flags=({flags})
    if [[ "$words[2]" == "completions" ]]; then
        _values 'shell' bash zsh fish pwsh
        return
    fi
    if [[ "$words[2]" == "watch" ]]; then
        _values 'action' start stop status
        return
    fi
    if [[ "$PREFIX" == -* ]]; then
        _describe 'flag' flags
    else
        _describe 'command' commands
    fi
}}
compdef _ach ach
"""


def _fish_script() -> str:
    lines = ["# fish completion for ach"]
    for cmd in SUBCOMMANDS:
        lines.append(f"complete -c ach -n '__fish_use_subcommand' -a '{cmd}'")
    lines.append("complete -c ach -n '__fish_seen_subcommand_from completions' -a 'bash zsh fish pwsh'")
    lines.append("complete -c ach -n '__fish_seen_subcommand_from watch' -a 'start stop status'")
    for fl in FLAGS:
        if fl.startswith("--"):
            lines.append(f"complete -c ach -l '{fl[2:]}'")
        elif fl.startswith("-") and len(fl) == 2:
            lines.append(f"complete -c ach -s '{fl[1:]}'")
    return "\n".join(lines) + "\n"


def _pwsh_script() -> str:
    cmds = ", ".join(f"'{c}'" for c in SUBCOMMANDS)
    flags = ", ".join(f"'{f}'" for f in FLAGS)
    return f"""# PowerShell completion for ach
Register-ArgumentCompleter -Native -CommandName ach -ScriptBlock {{
    param($wordToComplete, $commandAst, $cursorPosition)
    $commands = @({cmds})
    $flags = @({flags})
    $items = if ($wordToComplete -like '-*') {{ $flags }} else {{ $commands }}
    $items | Where-Object {{ $_ -like "$wordToComplete*" }} | ForEach-Object {{
        [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_)
    }}
}}
"""


def generate_completions(shell: str) -> str:
    """Generate a shell completion script for bash, zsh, fish, or pwsh."""
    key = (shell or "").strip().lower()
    if key == "bash":
        return _bash_script()
    if key == "zsh":
        return _zsh_script()
    if key == "fish":
        return _fish_script()
    if key in ("pwsh", "powershell"):
        return _pwsh_script()
    raise ValueError(f"Unsupported shell {shell!r}. Expected one of: {', '.join(SUPPORTED_SHELLS)}")
