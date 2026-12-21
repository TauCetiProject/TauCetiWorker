"""The repair agent's Lean toolchain commands, routed through the worker's build sandbox.

The agent's own shell is not sandboxed (the agent is trusted), but the batch it repairs is untrusted:
any Lean the batch contains can run code at elaboration time, and Lake elaborates package
configurations too. So every toolchain command the agent runs goes through the offline ``bwrap``
sandbox of the worker's own builds (``repair_sandbox``): read-only root, no network, only the
worktree's ``.lake`` and the artifact pool writable, no credential readable.

:func:`write_tools` writes, into one directory placed first on the agent's ``PATH``:

- one shim per toolchain command (``elan``, ``lake``, ``lean``, ``leanc``, ``leanchecker``,
  ``leanmake``, ``leanpkg`` and every ``lean*`` or ``lake*`` executable of an installed toolchain),
  each running the command under the sandbox from the caller's directory. That covers ``lake build``,
  ``lake env``, ``lake exe``, ``lake lean``, ``lean --run``, ``elan run`` and any program that
  looks the commands up on ``PATH``. The worktree is the nearest directory above the caller's
  holding ``lakefile.toml``, ``lakefile.lean`` or ``lean-toolchain`` (a caller inside ``.lake``
  counts as its worktree); outside one the shim refuses. Inside the sandbox only the worktree, the
  toolchains and the artifact pool are visible, so a path elsewhere fails to resolve;
- ``shell-guard.sh``, sourced by every bash the agent starts (``BASH_ENV``, and Claude Code's
  ``CLAUDE_ENV_FILE`` through ``repair.prepare_claude_shell_env``). Before each command it puts the
  shim directory back first on ``PATH`` (a login profile may reorder it) and refuses a command
  that names a toolchain executable by path (``~/.elan/toolchains/.../bin/lean``, the elan proxy's
  resolved file) or gives a toolchain command its own ``PATH`` (a ``PATH=`` prefix not led by the
  shims, ``env -i``, ``env -u PATH``, ``command -p``), either of which would bypass the shims. A
  refused command does not run; bash reports status 0 for it unless ``set -e`` is on, so the
  refusal is the message on stderr.

What this cannot cover while the agent's shell itself runs unsandboxed: a program other than bash
(Python, Node, a compiled tool) that executes a toolchain binary by absolute path, a command line the
guard cannot read literally (a path assembled at run time, ``eval``) and deliberate evasion. Those
need the agent itself in a sandbox, with builds requested from outside it.

``TAUCETI_QUEUE_SANDBOX=0`` makes the shims run the real commands unsandboxed, as the worker's own
builds do, with the same logged warning.

In a fix turn after the chain already builds (the early lint's findings, or a verification that failed
only on lint or audit), the worker sets ``TAUCETI_AGENT_LEAN_LIMIT_SECONDS``: the shims then stop a Lean
elaboration the agent runs itself (``lean ...``, ``lake env ...``, ``lake lean ...``) at that many
seconds, with a message pointing at ``check-findings``. An agent once spent 58 minutes of a 60-minute
session in one ``lake env lean`` of a scratch file with ``maxHeartbeats 0``. ``lake build`` is not
limited (unless an argument is exactly ``env`` or ``lean``), and nothing the worker or
``check-findings`` runs goes through the shims. An unset, empty or unreadable value, or any error
setting the limit up, runs the command unlimited as before.

In every turn the worker also sets ``TAUCETI_AGENT_COMMAND_LIMIT_SECONDS``: the shell guard then starts
``command-watch`` beside each command the agent runs (the outermost ``bash -c`` of one tool call; a bash
that command starts is part of it), and the watch kills the command (the shell, its descendants and
its session) at that many seconds, whatever the program, with a message telling the agent to narrow it.
Task 2046's agent spent 24, 20 and 15 minutes in three Python scripts that walked the whole library's
imports. Builds are not limited: a command line that runs ``lake build``, the listings' ``build``,
``check`` or ``check-findings``, or waits on the worker's build (``unlimited``) runs as before, and so
does everything the worker runs itself, which never sources the guard. An unset, empty or unreadable value, or any error setting the watch up, leaves
the command unlimited.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path

TOOLS_DIR = "agent-tools"
SHIM = "sandboxed-tool"
GUARD = "shell-guard.sh"
WATCH = "command-watch"
# Always shimmed, whether or not a toolchain is installed yet.
COMMANDS = ("elan", "lake", "lean", "leanc", "leanchecker", "leanmake", "leanpkg")
PROJECT_MARKERS = ("lakefile.toml", "lakefile.lean", "lean-toolchain")
TOOLS_VARIABLE = "TAUCETI_AGENT_TOOLS"
# Seconds one agent-run Lean elaboration may take in a fix turn after the build passed; unset: no limit.
LEAN_LIMIT_VARIABLE = "TAUCETI_AGENT_LEAN_LIMIT_SECONDS"
LIMIT_EXIT = 124  # what timeout(1) exits with
# Lake's subcommands that elaborate Lean the agent chose. Lake's options change between releases
# (some take a value, some do not), so these are found anywhere among the arguments rather than by
# parsing the options: an argument that is exactly ``env`` or ``lean`` is one of them.
LAKE_ELABORATIONS = frozenset({"env", "lean"})
# Seconds any one command the agent runs may take, builds excepted (``unlimited``); unset: no limit.
COMMAND_LIMIT_VARIABLE = "TAUCETI_AGENT_COMMAND_LIMIT_SECONDS"
# A command line that builds or waits for a build: ``lake build`` (after Lake's options and elan's
# ``+toolchain``), anything naming ``.tauceti-repair/build*`` or ``.tauceti-repair/check*`` (the listings'
# ``build``, ``check`` and ``check-findings``, and the worker's streamed build that agents wait out on
# ``build.lock`` and ``build.log``, for up to an hour and a half), or the parallel groups'
# ``python3 <tools>/build`` (``repair_tools.BUILD_FILE``). Matched anywhere in the line, a comment or
# heredoc included, so a compound command that also builds is not limited: the cost of a wrong match is
# only the limit.
UNLIMITED_COMMANDS = re.compile(
    r"\.tauceti-repair/(?:build|check)\b|(?<![\w.-])python3?\s+\S*/build(?=$|[\s;&|)<>'\"])"
)


def elan_home(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    if env.get("ELAN_HOME"):
        return Path(env["ELAN_HOME"])
    return Path(env.get("HOME") or os.path.expanduser("~")) / ".elan"


def commands(env: dict | None = None) -> list[str]:
    """``COMMANDS`` plus every ``lean*``/``lake*`` executable in an installed toolchain's ``bin``."""
    names = set(COMMANDS)
    toolchains = elan_home(env) / "toolchains"
    for binary in toolchains.glob("*/bin/*") if toolchains.is_dir() else ():
        if binary.name.startswith(("lean", "lake")) and os.access(binary, os.X_OK) and binary.is_file():
            names.add(binary.name)
    return sorted(names)


def without(path: str, directory: Path) -> str:
    """``path`` with every entry naming ``directory`` (any alias) removed."""
    kept = []
    for entry in path.split(os.pathsep):
        try:
            same = bool(entry) and Path(entry).resolve() == directory.resolve()
        except OSError:
            same = False
        if not same:
            kept.append(entry)
    return os.pathsep.join(kept)


def guarded_paths(tools: Path, env: dict | None = None) -> list[str]:
    """Real paths the guard refuses to execute directly: the elan home, each toolchain's real
    directory and the resolved file of every shimmed command found on ``PATH`` without the shims."""
    env = os.environ if env is None else env
    elan = elan_home(env)
    found = [elan.resolve()]
    toolchains = elan / "toolchains"
    found += [t.resolve() for t in toolchains.iterdir()] if toolchains.is_dir() else []
    search = without(env.get("PATH", ""), tools)
    for name in commands(env):
        if where := shutil.which(name, path=search):
            found.append(Path(where).resolve())
    unique: list[str] = []
    for path in found:
        if str(path) not in unique and str(path) != "/":
            unique.append(str(path))
    return unique


GUARD_BODY = r"""
__tauceti_guard() {
  # extdebug makes a non-zero return skip the command. Set in a startup file, it would also start
  # bash's debugger, so it is set on the first command instead.
  shopt -q extdebug || shopt -s extdebug
  case ":$PATH:" in
    ":$__TAUCETI_TOOLS:"*) ;;
    *) PATH="$__TAUCETI_TOOLS:$PATH" ;;
  esac
  local c=$BASH_COMMAND
  case $c in *lean*|*lake*|*elan*) ;; *) return 0 ;; esac
  local -a w
  local x r p IFS=$' \t\n'
  read -r -a w <<<"$c" || true
  # A command-local PATH, or env and command forms that reset it, would look a tool up past the shims.
  # `env` is parsed as GNU env takes its options: up to the command, with operands for -u, -C and -S.
  local search=0 named=0 mode= operand=
  for x in "${w[@]}"; do
    case $x in
      PATH=*|\'PATH=*|\"PATH=*)
        x=${x#[\'\"]}
        case ${x#PATH=} in "$__TAUCETI_TOOLS"|"$__TAUCETI_TOOLS":*|[\'\"]"$__TAUCETI_TOOLS"*) ;; *) search=1 ;; esac
        continue ;;
    esac
    if [[ -n $operand ]]; then
      [[ $operand == u && $x == PATH ]] && search=1
      operand=
      continue
    fi
    case $mode:$x in
      env:-u|env:--unset|env:-C|env:--chdir|env:-S|env:--split-string) operand=${x#-}; operand=${operand#-}; operand=${operand:0:1}; continue ;;
      env:-uPATH|env:--unset=PATH|env:-|env:--ignore-environment|env:--ignore-environment=*) search=1; continue ;;
      env:--*) continue ;;
      env:-*)
        [[ $x == *i* ]] && search=1
        case $x in -*u*PATH|-*u) [[ $x == *u ]] && operand=u; [[ $x == *uPATH ]] && search=1 ;; esac
        case $x in -*C|-*S) operand=C ;; esac
        continue ;;
      command:-*) [[ $x == *p* ]] && search=1; continue ;;
    esac
    case $x in [A-Za-z_]*=*) [[ $mode == env ]] && continue ;; esac
    mode=
    case ${x##*/} in env) mode=env ;; command) mode=command ;; esac
    x=${x//\"/}
    x=${x//\'/}
    case ${x##*/} in lean*|lake*|elan*) named=1 ;; esac
  done
  if ((search && named)); then
    printf 'tauceti repair: refused: this command sets or resets PATH for a Lean toolchain command, which would bypass the build sandbox. Run `lake`, `lean` or `elan` with the PATH you have; they run offline in the sandbox.\n' >&2
    return 1
  fi
  case $c in */*) ;; *) return 0 ;; esac
  for x in "${w[@]}"; do
    x=${x//\"/}
    x=${x//\'/}
    case ${x##*/} in lean*|lake*|elan*) ;; *) continue ;; esac
    case $x in "~/"*) x=$HOME/${x#\~/} ;; esac
    x=${x//\$\{HOME\}/$HOME}
    x=${x//\$HOME/$HOME}
    x=${x//\$\{ELAN_HOME\}/$__TAUCETI_ELAN}
    x=${x//\$ELAN_HOME/$__TAUCETI_ELAN}
    [[ -f $x && -x $x ]] || continue
    r=$("$__TAUCETI_READLINK" -f -- "$x" 2>/dev/null) || r=$x
    for p in "${__TAUCETI_GUARDED[@]}"; do
      if [[ $r == "$p" || $r == "$p"/* ]]; then
        printf 'tauceti repair: refused `%s`: a toolchain executable named by path bypasses the build sandbox. Run `%s` by name instead; it runs offline in the sandbox, from this directory.\n' "$x" "${x##*/}" >&2
        return 1
      fi
    done
  done
  return 0
}
__tauceti_watch() {
  # One watch per agent command: the outermost `bash -c` arms it, and a bash that command starts (a
  # script, a nested `bash -c`) finds its owner alive. Its command line goes to the watch on stdin; the
  # watch holds none of the command's output, so it never delays the agent reading it.
  local limit=${TAUCETI_AGENT_COMMAND_LIMIT_SECONDS-}
  [[ -n $limit && -n ${BASH_EXECUTION_STRING-} ]] || return 0
  if [[ -n ${__TAUCETI_WATCHED-} ]]; then
    [[ $__TAUCETI_WATCHED == "$$" ]] && return 0
    kill -0 "$__TAUCETI_WATCHED" 2>/dev/null && return 0
  fi
  export __TAUCETI_WATCHED=$$
  "$__TAUCETI_WATCHER" "$$" "$limit" <<<"$BASH_EXECUTION_STRING" >/dev/null 2>&1 &
  disown 2>/dev/null
  return 0
}
__tauceti_watch
trap __tauceti_guard DEBUG
"""


def guard_script(tools: Path, env: dict | None = None) -> str:
    guarded = " ".join(shlex.quote(p) for p in guarded_paths(tools, env))
    return (
        "# Written by the TauCeti repair worker (tauceti_queue/repair_agent_tools.py); sourced by every bash\n"
        "# the repair agent starts. Keeps the sandboxed toolchain shims first on PATH and refuses a toolchain\n"
        "# executable named by path, which would run the batch's Lean outside the build sandbox.\n"
        f"__TAUCETI_TOOLS={shlex.quote(str(tools))}\n"
        f"__TAUCETI_ELAN={shlex.quote(str(elan_home(env)))}\n"
        # Absolute, so a PATH the agent sets cannot make the guard's own lookup fail open.
        f"__TAUCETI_READLINK={shlex.quote(shutil.which('readlink', path=(env or os.environ).get('PATH')) or 'readlink')}\n"
        f"__TAUCETI_WATCHER={shlex.quote(str(tools / WATCH))}\n"
        f"__TAUCETI_GUARDED=({guarded})\n" + GUARD_BODY
    )


def _entry_script(entry: str, doc: str, python: str | None = None) -> str:
    package = Path(__file__).resolve().parent.parent
    return (
        f"#!{python or sys.executable} -I\n"
        f'"""{doc} Written by the queue\'s repair\nworker (tauceti_queue/repair_agent_tools.py)."""\n'
        "import sys\n\n"
        f"sys.path.insert(0, {str(package)!r})\n"
        f"from tauceti_queue.repair_agent_tools import {entry}\n\n"
        f"sys.exit({entry}(sys.argv))\n"
    )


def shim_script(python: str | None = None) -> str:
    return _entry_script("shim_main", "A toolchain command of the repair agent, run in the build sandbox.", python)


def watch_script(python: str | None = None) -> str:
    return _entry_script("watch_main", "Stops one repair agent command at the command limit.", python)


def _replace(path: Path, text: str, mode: int) -> None:
    """Write ``path`` atomically: parallel agents of one worker share the directory."""
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def write_tools(root: Path, env: dict | None = None) -> Path:
    """Write the shims and the shell guard into ``root/agent-tools``; returns the directory."""
    tools = (root / TOOLS_DIR).resolve()
    tools.mkdir(parents=True, exist_ok=True)
    _replace(tools / SHIM, shim_script(), 0o755)
    _replace(tools / WATCH, watch_script(), 0o755)
    for name in commands(env):
        link = tools / name
        if not (link.is_symlink() and os.readlink(link) == SHIM):
            temporary = tools / f".{name}-{os.getpid()}"
            temporary.unlink(missing_ok=True)
            temporary.symlink_to(SHIM)
            os.replace(temporary, link)
    _replace(tools / GUARD, guard_script(tools, env), 0o644)
    return tools


def agent_environment(root: Path, env: dict | None = None) -> dict:
    """Environment changes for the repair agent: ``TAUCETI_AGENT_TOOLS`` (placed first on its
    ``PATH`` by ``agents.host_agent_argv``) and ``BASH_ENV``, the shell guard."""
    tools = write_tools(root, env)
    return {TOOLS_VARIABLE: str(tools), "BASH_ENV": str(tools / GUARD)}


def project_root(directory: Path) -> Path | None:
    """The worktree a command run from ``directory`` belongs to: the nearest directory holding a
    ``PROJECT_MARKERS`` file, searched from above any ``.lake`` component."""
    directory = Path(os.path.abspath(directory))
    parts = directory.parts
    if ".lake" in parts:
        directory = Path(*parts[: parts.index(".lake")])
    for candidate in (directory, *directory.parents):
        if any((candidate / marker).is_file() for marker in PROJECT_MARKERS):
            return candidate
    return None


def elaboration(name: str, args: list[str]) -> bool:
    """Whether a shimmed command elaborates Lean the agent chose: ``lean`` itself, or ``lake env``
    and ``lake lean`` (wherever the subcommand falls among Lake's options and elan's ``+toolchain``).
    ``lake build`` and Lake's other subcommands are not, unless an argument is exactly ``env`` or
    ``lean``: no TauCeti target is named so, and the cost of a wrong match is only the limit."""
    if name == "lean":
        return True
    return name == "lake" and any(arg in LAKE_ELABORATIONS for arg in args)


def lean_limit(name: str, args: list[str], env: dict) -> float | None:
    """The seconds this command may run (``LEAN_LIMIT_VARIABLE``), or None to run it unlimited."""
    value = (env.get(LEAN_LIMIT_VARIABLE) or "").strip()
    if not value or not elaboration(name, args):
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if 0 < seconds < float("inf") else None


def limit_message(name: str, args: list[str], seconds: float) -> str:
    shown = shlex.join([name, *args])
    shown = shown if len(shown) <= 160 else shown[:157] + "..."
    return (
        f"tauceti repair: stopped `{shown}` after {seconds / 60:g} min, the limit for one Lean command in this "
        "turn. The chain already builds, and the worker runs the whole-library build, lint and audit itself "
        "when you return, so do not import the whole library, build it, or elaborate with `maxHeartbeats 0` "
        "here. Run `.tauceti-repair/check-findings` (it rechecks the findings and the modules you edited), "
        "keep scratch files small with a bounded `set_option maxHeartbeats`, or return and let the worker "
        "check.\n"
    )


def run_limited(wrapped: list[str], env: dict, seconds: float, name: str, args: list[str]) -> int:
    """Run ``wrapped`` for at most ``seconds``; on expiry stop its process group, say why, exit 124.

    The sandbox's ``bwrap`` runs with ``--die-with-parent``, so a shim killed some other way still takes
    the sandboxed command with it. A signal to the shim is passed on to the command's group."""
    import signal
    import subprocess

    process = subprocess.Popen(wrapped, env=env, start_new_session=True)

    def signal_group(signum: int) -> None:
        try:
            os.killpg(process.pid, signum)
        except OSError:  # the group is gone
            pass

    def stop(signum: int = signal.SIGTERM) -> None:
        """``signum`` to the group, up to 10 s for its leader, then SIGKILL to whatever is left of the
        group, whether or not the leader exited: a descendant may ignore ``signum``."""
        signal_group(signum)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        signal_group(signal.SIGKILL)
        process.wait()

    def forward(signum, _frame):
        stop(signum)
        raise SystemExit(128 + signum)

    handled = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    previous = {signum: signal.signal(signum, forward) for signum in handled}
    try:
        rc = process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        stop()
        sys.stderr.write(limit_message(name, args, seconds))
        sys.stderr.flush()
        return LIMIT_EXIT
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    return 128 - rc if rc < 0 else rc  # a signal's status as a shell reports it


def _lake_build(segment: str) -> bool:
    """Whether one simple command runs ``lake build``: a ``lake`` word, then ``build`` with no ``env`` or
    ``lean`` between them (Lake's options, quoted or not, may come first)."""
    try:
        words = shlex.split(segment, comments=True)
    except ValueError:
        words = segment.split()
    seen = False
    for word in words:
        word = word.strip("'\"")
        if word == "lake" or word.endswith("/lake"):
            seen = True
        elif seen and word in LAKE_ELABORATIONS:
            seen = False
        elif seen and word == "build":
            return True
    return False


def unlimited(command: str) -> bool:
    """Whether a command line builds or waits for a build (``UNLIMITED_COMMANDS``, or ``lake build`` in
    any of its simple commands), so the command limit leaves it alone. Linear in the line's length."""
    if UNLIMITED_COMMANDS.search(command):
        return True
    if "lake" not in command or "build" not in command:
        return False
    # Redirections (`build>log`, `2>&1`, `&>log`) and substitutions (`--dir "$(pwd)"`) are not separators.
    command = re.sub(r"\d*(?:&>|[<>]&?)\d*-?|[$()`]", " ", command.replace("\\\n", " "))
    return any(_lake_build(segment) for segment in re.split(r"[;&|\n]", command))


def command_limit(value: str | None) -> float | None:
    """``COMMAND_LIMIT_VARIABLE``'s seconds, or None (unset, empty, unreadable, not positive) for no limit."""
    try:
        seconds = float((value or "").strip())
    except ValueError:
        return None
    return seconds if 0 < seconds < float("inf") else None


# What an agent that wants import information should run instead of a script over the whole library.
IMPORT_QUERIES = (
    "`lake query +Module.Name:imports` lists a module's direct imports and `lake query +Module.Name:transImports` "
    "its whole import closure, in a few seconds each; `git grep -lw <name> -- 'TauCeti/*.lean'` lists the files "
    "that mention a name"
)


def _duration(seconds: float) -> str:
    return f"{seconds / 60:g} min" if seconds >= 60 and seconds % 60 == 0 else f"{seconds:g} s"


def command_limit_message(seconds: float) -> str:
    return (
        f"tauceti repair: stopped this command after {_duration(seconds)}, the limit for one command in a repair. "
        "Do not run it again as it is. Builds (`lake build`, `.tauceti-repair/build`, `check`, `check-findings`) "
        "are not limited; any other command that runs this long is doing too much, so narrow it to the modules "
        f"involved. For imports, {IMPORT_QUERIES}. Do not write scripts that walk, parse or import the whole "
        "library.\n"
    )


def _stat(pid: int) -> list[bytes] | None:
    """``/proc/<pid>/stat``'s fields after the command name (state 0, parent 1, session 3, start time
    19), or None."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as stream:
            fields = stream.read().rsplit(b")", 1)[1].split()
    except (OSError, IndexError):
        return None
    return fields if len(fields) > 19 else None


def _start(fields: list[bytes]) -> int:
    return int(fields[19])


def _members(shell: int, since: int) -> dict[int, int]:
    """The agent command's processes, pid -> start time: everything below ``shell``, and everything in
    its session (the harnesses start each command's shell as a session leader, so an orphaned
    grandchild or a background job stays in it) that started no earlier than the shell. The watch
    itself is left out."""
    me = os.getpid()
    table: dict[int, tuple[int, int, int]] = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit() and (fields := _stat(int(entry))) is not None and fields[0] not in (b"Z", b"X"):
            table[int(entry)] = (int(fields[1]), int(fields[3]), _start(fields))
    children: dict[int, list[int]] = {}
    for pid, (parent, _, _) in table.items():
        children.setdefault(parent, []).append(pid)
    found = {pid: start for pid, (_, session, start) in table.items() if session == shell and start >= since}
    own = shell in table and table[shell][2] == since  # still the shell, not a process that reused its pid
    todo = [*found, *([shell] if own else [])]
    while todo:
        pid = todo.pop()
        for child in children.get(pid, []):
            if child not in found and table[child][2] >= since:
                found[child] = table[child][2]
                todo.append(child)
    if own:
        found[shell] = since
    found.pop(me, None)
    return found


def _alive(pid: int, started: int) -> bool:
    """Whether ``pid`` is still the process that started at ``started``, and not a zombie."""
    fields = _stat(pid)
    return fields is not None and _start(fields) == started and fields[0] not in (b"Z", b"X")


def _signal(pid: int, started: int, signum: int) -> None:
    """Signal ``pid`` only if it is still the process that started at ``started``: through a pidfd opened
    before the check where there is one, so a pid reused after the check is never signalled."""
    import signal

    try:
        fd = _pidfd(pid)
    except OSError:
        return  # gone
    try:
        if not _alive(pid, started):
            return
        if fd is None:
            os.kill(pid, signum)
        elif hasattr(signal, "pidfd_send_signal"):
            signal.pidfd_send_signal(fd, signum)
        else:
            import ctypes

            ctypes.CDLL(None, use_errno=True).syscall(424, fd, signum, None, 0)
    except OSError:
        pass
    finally:
        if fd is not None:
            os.close(fd)


def _freeze(shell: int, since: int) -> dict[int, int]:
    """SIGSTOP the command's processes until no new one appears, so nothing forks past the freeze."""
    import signal

    frozen: dict[int, int] = {}
    for _ in range(50):
        found = {pid: start for pid, start in _members(shell, since).items() if pid not in frozen}
        if not found:
            break
        for pid, start in found.items():
            _signal(pid, start, signal.SIGSTOP)
        frozen.update(found)
    return frozen


def _kill_all(shell: int, since: int, frozen: dict[int, int]) -> None:
    """SIGKILL ``frozen`` and whatever of the command appeared since, until nothing is left."""
    import signal

    for _ in range(20):
        targets = {**frozen, **_members(shell, since)}
        live = {pid: start for pid, start in targets.items() if _alive(pid, start)}
        if not live:
            return
        for pid, start in live.items():
            _signal(pid, start, signal.SIGKILL)
        frozen = {}
        time.sleep(0.05)


def stop_command(shell: int, since: int, seconds: float) -> None:
    """Stop the agent's command at the limit. The shell is frozen first, and only while it is still this
    watch's parent (so its pid cannot have been reused), then everything else of the command; those are
    killed (SIGKILL: no handler runs, so nothing writes after the message), the message is appended to
    the shell's stderr while the shell is still frozen, and the shell is killed last."""
    import signal

    if os.getppid() != shell:  # the shell exited at the limit: what it left is swept all the same
        _kill_all(shell, since, _freeze(shell, since))
        return
    _signal(shell, since, signal.SIGSTOP)
    try:
        _stop_frozen(shell, since, seconds)
    finally:  # never leave the shell stopped, whatever failed
        _signal(shell, since, signal.SIGKILL)


def _stop_frozen(shell: int, since: int, seconds: float) -> None:
    import signal

    frozen = _freeze(shell, since)
    others = {pid: start for pid, start in frozen.items() if pid != shell}
    for pid, start in others.items():
        _signal(pid, start, signal.SIGKILL)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and any(_alive(pid, start) for pid, start in others.items()):
        time.sleep(0.02)
    try:  # appended, so a capture file the agent's harness reads is not overwritten
        fd = os.open(f"/proc/{shell}/fd/2", os.O_WRONLY | os.O_APPEND | os.O_NONBLOCK)
        try:
            os.write(fd, command_limit_message(seconds).encode())
        finally:
            os.close(fd)
    except OSError:
        pass
    _kill_all(shell, since, {shell: since, **frozen})


def _stop_leftovers(shell: int, since: int, deadline: float) -> None:
    """After the shell exited within the limit: wait out what it left running in its session (a
    background job) until the limit, then kill that too."""
    while _members(shell, since):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _kill_all(shell, since, _freeze(shell, since))
            return
        time.sleep(min(2.0, remaining))


def _pidfd(pid: int) -> int | None:
    """A pidfd for ``pid`` (``os.pidfd_open``, or the raw syscall where this Python lacks it), or None."""
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    try:
        import ctypes
        import platform

        if platform.machine() not in ("x86_64", "aarch64"):  # where pidfd_open is 434, pidfd_send_signal 424
            return None
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.syscall(434, pid, 0)
    except (OSError, AttributeError):
        return None
    if fd < 0 and ctypes.get_errno() == 3:  # ESRCH: the process is gone
        raise ProcessLookupError(pid)
    return fd if fd >= 0 else None


def _wait_for_exit(pid: int, started: int, seconds: float) -> bool:
    """Whether ``pid`` exits within ``seconds``: on its pidfd, or by polling where there is none."""
    import select

    fd = _pidfd(pid)
    if fd is not None:
        try:
            return bool(select.select([fd], [], [], seconds)[0])
        finally:
            os.close(fd)
    deadline = time.monotonic() + seconds
    while _alive(pid, started):
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    return True


def watch_main(argv: list[str]) -> int:
    """``command-watch SHELL SECONDS``, the command line on stdin: wait for the agent's shell to exit,
    or stop the command at ``SECONDS`` (``stop_command``); a background job the shell leaves in its
    session is stopped at the same limit. Builds (``unlimited``) are not watched; any error leaves the
    command unlimited."""
    try:
        shell = int(argv[1])
        deadline = time.monotonic()
        # Only the shell that started this watch is ever stopped. A quick command's shell may exit before
        # the watch starts; what it left in its session is still watched, and a session id stays
        # allocated while this watch is in it, so it names nobody else's processes.
        parent = os.getppid() == shell and (fields := _stat(shell)) is not None
        if not parent and os.getsid(0) != shell:
            return 0
        seconds = command_limit(argv[2])
        if seconds is None or unlimited(sys.stdin.read()):
            return 0
        deadline += seconds
        if not parent:
            _stop_leftovers(shell, 0, deadline)
            return 0
        since = _start(fields)
        try:
            exited = _wait_for_exit(shell, since, max(0.0, deadline - time.monotonic()))
        except ProcessLookupError:
            exited = True
        if exited:
            _stop_leftovers(shell, since, deadline)
            return 0
    except (IndexError, ValueError, OSError):
        return 0
    stop_command(shell, since, seconds)
    return 0


def shim_main(argv: list[str]) -> int:
    from tauceti_queue import repair_sandbox

    name = Path(argv[0]).name
    tools = Path(argv[0]).resolve().parent
    env = dict(os.environ)
    env["PATH"] = without(env.get("PATH", ""), tools)  # never back into a shim
    env.pop("BASH_ENV", None)
    try:
        cwd = Path.cwd()
        # The shell's logical directory, so a symlinked `.lake/packages` still names its worktree.
        logical = os.environ.get("PWD", "")
        if logical.startswith("/") and os.path.samefile(logical, cwd):
            cwd = Path(os.path.normpath(logical))
    except OSError as error:
        print(f"{name}: no current directory ({error})", file=sys.stderr)
        return 126
    root = project_root(cwd)
    if root is None:
        print(
            f"{name}: runs only inside the repair worktree, in the build sandbox; "
            f"{cwd} is in no Lake project. Change to the worktree and run it again.",
            file=sys.stderr,
        )
        return 126
    import logging

    logging.basicConfig(format=f"{name}: %(levelname)s: %(message)s")
    try:
        wrapped = repair_sandbox.sandboxed_lake([name, *argv[1:]], root, env, cwd=cwd)
    except repair_sandbox.SandboxUnavailable as error:
        print(f"{name}: the build sandbox is unavailable: {error}", file=sys.stderr)
        return 127
    try:
        seconds = lean_limit(name, argv[1:], env)
    except Exception:  # a limit that cannot be set up leaves the command as it was
        seconds = None
    if seconds is not None:
        return run_limited(wrapped, env, seconds, name, argv[1:])
    os.execvpe(wrapped[0], wrapped, env)
