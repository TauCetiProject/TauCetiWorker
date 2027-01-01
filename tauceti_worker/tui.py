"""tauceti_worker.tui — the survey renderer (Rich, for `status`) and the Textual dashboard + launcher
that bare `tauceti` opens."""

from __future__ import annotations

import inspect
import json
import os
import shutil
import sys
import threading
from pathlib import Path

from .agents import _shq
from .config import (
    Config,
    _only_label,
    _skip_label,
    extra_roadmap_prompt,
    goal,
    goal_only,
    roadmap_areas,
    roadmap_only,
    roadmap_skip,
    roadmap_targets,
    roadmap_targets_fallback,
)
from .constants import ALLOWED_TASKS, KIND_BY_NAME, KIND_KEYS, TAUCETI
from .github import GitHub
from .paths import entry_cmd
from .quota import Provider, Quota, _read_json_file, quota_line
from .review_state import ReviewState
from .survey import Candidate, Counters, Survey, survey
from .worker_manager import (
    WorkersError,
    _format_age,
    add_dashboard_worker,
    config_home,
    default_workers_config,
    load_worker_specs,
    manager_request,
    restart_worker,
    set_worker_enabled,
    worker_snapshots,
)


def candidate_label(candidate):
    repository = candidate.source_repository
    prefix = "forgejo " if repository is not None and repository.forge.kind == "forgejo" else ""
    return f"{prefix}#{candidate.pr}"


def candidate_key(value):
    repository = getattr(value, "source_repository", None)
    if repository is not None and repository.forge.kind == "github":
        repository = None
    return (repository.key if repository is not None else "github", getattr(value, "pr", getattr(value, "number", 0)))


def _sample(cands: list[Candidate], n: int = 3) -> str:
    nums = [candidate_label(c) if c.pr else c.reason for c in cands]
    head = " ".join(nums[:n])
    return head + (f" +{len(nums) - n}" if len(nums) > n else "")


# The survey row policy — shared by the Rich snapshot (render_survey) and the Textual dashboard
# (_render_table) so the two cannot drift. Each renderer keeps its own styling/escaping; these
# decide only what text a row carries.


def _kind_note(sv: Survey, name: str) -> tuple[str, str]:
    """(ready, note) for a non-roadmap kind row. Note text is safe ASCII (PR numbers + counts), so
    neither renderer needs to escape it."""
    wk = sv.kind(name)
    ready = str(wk.count) if wk.count else "—"
    extra = f"  (+{len(wk.suppressed)} past-budget)" if wk.suppressed else ""
    note = (_sample(wk.actionable) or "") + extra
    if name == "bump" and not wk.actionable and not wk.suppressed:
        note = "no broken bump-mathlib PR"
    if name == "lint-repair" and not wk.actionable and not wk.suppressed:
        note = "no red lint-repair PR"
    if name in ("progress", "overlap-scan", "overlap-fix"):
        # Not about a PR of ours, so the candidate carries pr=0 and _sample's "#0" says nothing. The
        # cadence verdict is the useful cell, whether a report is due or not.
        cands = wk.actionable or wk.suppressed
        note = cands[0].reason if cands else "not checked (shallow survey)"
        ready = "1" if wk.actionable else "—"
    return ready, note


def _roadmap_note(sv: Survey, esc=lambda s: s) -> tuple[str, str]:
    """(ready, note) for the roadmap header row. `esc` escapes the external area names for the
    markup-interpreting Rich renderer; the Textual renderer passes them through unchanged."""
    skip_note = f"  (skip: {esc(', '.join(sv.roadmap_skip))})" if sv.roadmap_skip else ""
    only = esc(sv.roadmap_only)
    if (umbrella := getattr(sv, "umbrella", None)) is not None:
        only += f" (umbrella of {len(umbrella.scope)} areas)"
    if sv.roadmap_backpressure:
        count = (
            f"{sv.n_mine_open}" if getattr(sv, "open_count_complete", True) else f"{sv.n_mine_open}+? (count unknown)"
        )
        return "⛔", f"backpressure: {count}/{sv.max_open_prs} open in scope  (only: {only}){skip_note}"
    return "∞", f"only: {only}{skip_note}"


def _expansion_rows(sv: Survey, name: str, titles: dict, areas: list | None) -> list[tuple[str, str]]:
    """The sub-rows under an expanded kind, as (label, note) plain-text pairs. `label` already carries
    the "    └ " tree prefix (the KIND column); `note` is the trailing text (the SAMPLE / NOTE column).
    Each renderer applies its own dim styling/escaping."""
    if name == "roadmap":
        if not areas:
            return [("    └ (areas unavailable)", "")]
        skip = set(sv.roadmap_skip)
        umbrella = getattr(sv, "umbrella", None)
        members = umbrella.scope if umbrella is not None else frozenset()
        rows = []
        # In "auto" mode no area is pinned (a random one is picked per round), so no row is marked
        # "← only" — the intended display. An umbrella marks its members outside the skip list.
        for a in ["(all areas)"] + list(areas):
            active = a == sv.roadmap_only or (a == "(all areas)" and sv.roadmap_only in ("", "any"))
            tag = "← only" if active else ("← umbrella" if a in members else ("(skipped)" if a in skip else ""))
            rows.append((f"    └ {a}", tag))
        return rows
    wk = sv.kind(name)
    cands = [(c, False) for c in wk.actionable] + [(c, True) for c in wk.suppressed]
    if not cands:
        return [("    └ (none)", "")]
    rows = []
    for c, supp in cands:
        title = titles.get(candidate_key(c)) or titles.get(c.pr) or c.reason or ""
        label = f"    └ {candidate_label(c)}" if c.pr else "    └ " + (c.head or name)
        rows.append((label, title + ("  (suppressed)" if supp else "")))
    return rows


def render_survey(
    sv: Survey,
    console,
    quota_snap: dict | None = None,
    selected: str | None = None,
    expanded: set | None = None,
    areas: list | None = None,
) -> None:
    """Render the survey table. `selected` (a kind name) is highlighted as the arrow-key cursor;
    `expanded` (a set of kind names) get their candidate PRs listed beneath them, one per row, with
    the PR title — and an expanded `roadmap` lists the `areas` instead. Pass None for all
    (e.g. from `tauceti status`) for the plain table."""
    from rich.markup import escape  # PR titles / areas / errors are external text — escape before markup
    from rich.panel import Panel
    from rich.table import Table

    if sv.github_failed:
        console.print(
            Panel(
                "[bold red]GitHub fetch failed[/] — survey unavailable.\n" + escape("\n".join(sv.errors)),
                title="tauceti",
            )
        )
        return

    expanded = expanded or set()
    titles = {candidate_key(p): p.title for p in sv.open_prs}

    header = f"[bold]{TAUCETI}[/]   worker: {sv.worker_id}   open: {sv.status_label_line()}"
    if not getattr(sv, "open_totals_complete", True):
        stale = ", ".join(getattr(sv, "_stale_totals", ())) or "this source"
        header += f" (incomplete: {stale} listing stale)"
    if account := os.environ.get("TAUCETI_GITHUB_ACCOUNT"):
        header += "\ngithub: " + escape(account)
    if getattr(sv, "source_states", None):
        header += "\n" + " · ".join(f"{name} {state}" for name, state in sv.source_states.items())
    if quota_snap is not None:
        header += "\nquota: " + quota_line(quota_snap)
    console.print(Panel(header, title="tauceti"))

    t = Table(show_header=True, header_style="bold")
    # The "#" is the key you press in the TUI to run one round of that kind (matches KIND_KEYS).
    t.add_column("#", justify="right")
    t.add_column("KIND")
    t.add_column("READY", justify="right")
    t.add_column("SAMPLE / NOTE")
    for name in ALLOWED_TASKS:
        num = KIND_BY_NAME[name]
        is_sel = name == selected
        style = "reverse" if is_sel else None  # the arrow-key cursor
        kind_cell = ("▸ " if is_sel else "  ") + name  # marker survives even without color
        ready, note = _roadmap_note(sv, escape) if name == "roadmap" else _kind_note(sv, name)
        if name in ("overlap-scan", "overlap-fix"):
            note = escape(note)
        t.add_row(num, kind_cell, ready, note, style=style)
        if name in expanded:  # tree-style PR / area list under the expanded kind
            for label, tag in _expansion_rows(sv, name, titles, areas):
                t.add_row("", escape(label), "", escape(tag), style="dim")
    console.print(t)

    nxt = sv.next_auto_stage
    console.print(f"\nNext auto round would: [bold]{nxt.upper() if nxt else 'NOTHING (no eligible work)'}[/]")


def launch_cmd(
    only: str | None,
    model_dial: str,
    bubble: bool,
    loop: bool,
    roadmap_only: str | None = None,
    roadmap_skip: str | None = None,
    github_account: str | None = None,
    extra_roadmap_prompt: str | None = None,
    roadmap_targets: Path | None = None,
    roadmap_targets_fallback: bool = False,
    goal: str | None = None,
    goal_only: bool = False,
) -> list[str]:
    """Build the exact `tauceti work` command a TUI action runs/spawns (also shown via 'copy command').
    `roadmap_only`/`roadmap_skip` (the raw env values for the current roadmap dials) are embedded as
    --roadmap-only/--roadmap-skip so the copied/logged command reproduces what [o]/[x] set instead of
    silently reverting to the shell default. They are passed through verbatim (an explicit empty string
    is meaningful and overrides an inherited env var), and only omitted when unset (None). A target
    list is embedded as an absolute path, since the command may be pasted elsewhere."""
    cmd = entry_cmd() + ["work"]
    account = github_account if github_account is not None else os.environ.get("TAUCETI_GITHUB_ACCOUNT")
    if account is not None:
        cmd += ["--github-account", account]
    if loop:
        cmd.append("--loop")
    if only:
        cmd += ["--only", only]
    if model_dial != "auto":
        cmd += ["--agent", model_dial]
    if bubble:
        cmd.append("--bubble")
    if roadmap_only is not None:
        cmd += ["--roadmap-only", roadmap_only]
    if roadmap_skip is not None:
        cmd += ["--roadmap-skip", roadmap_skip]
    if extra_roadmap_prompt is not None:
        cmd.append(f"--extra-roadmap-prompt={extra_roadmap_prompt}")  # one argument: the text may start with `-`
    if (branches := os.environ.get("TAUCETI_OWN_BRANCHES")) is not None:
        cmd.append(f"--own-branches={branches}")
    if roadmap_targets is not None:
        cmd += ["--roadmap-targets", str(Path(roadmap_targets).expanduser().resolve())]
        if roadmap_targets_fallback:
            cmd.append("--roadmap-targets-fallback")
    if goal is not None:
        cmd += ["--goal", goal]
        if goal_only:
            cmd.append("--goal-only")
    return cmd


def _prefs_path(cfg: Config) -> Path:
    """Where the dashboard remembers its dials, beside the persistent worker configuration."""
    return config_home() / "dashboard.json"


def load_dashboard_prefs(cfg: Config) -> dict:
    """The dashboard's last-used dials (model, sandbox, roadmap only/skip), so the picker reopens where
    the operator left it."""
    return _read_json_file(_prefs_path(cfg)) or {}


def save_dashboard_prefs(cfg: Config, prefs: dict) -> None:
    p = _prefs_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(prefs, indent=2))


def _report_progress(progress, stage: str) -> None:
    if progress is not None:
        progress(stage)


def _loader_accepts_progress(fn) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for p in params
    )


def _dashboard_app(cfg, loader=None):
    """Build the Textual dashboard App. Split from cmd_tui so a headless test can drive it with
    App.run_test(); `loader` (a callable returning (survey, quota_snap, areas)) defaults to a live
    GitHub fetch but is stubbed in tests. ALL Textual imports live here so every non-TUI path stays
    stdlib + rich only — the same lazy-import discipline `rich` already follows."""
    from rich.panel import Panel
    from rich.text import Text
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Vertical
    from textual.screen import ModalScreen
    from textual.widgets import DataTable, Footer, Input, Label, OptionList, Static
    from textual.widgets.option_list import Option

    MODELS = ["auto", "codex", "claude", "agy", "kiro", "grok", "deepseek", "minimax"]

    class WorkGrid(DataTable):
        # Never take focus: the App owns ↑/↓/←/→ (move + expand/collapse). If the table grabbed focus
        # on mount it would swallow the arrows as its own scroll, which is exactly the lag-era feel we
        # are replacing. Modals (OptionList / Input) are focusable, so their arrows still work there.
        can_focus = False

    def default_loader(progress=None):
        gh = GitHub()
        sv = dashboard_survey(cfg, gh, progress=progress)
        _report_progress(progress, "checking quota")
        _, q = Quota(cfg).choose(None)
        if shutil.which("agy"):
            try:
                q["agy"] = Quota(cfg).agy()
            except Exception as e:
                q["agy"] = Provider("agy", False, None, error=str(e))
        _report_progress(progress, "loading roadmap areas")
        areas = roadmap_areas(gh)  # [] on failure; the area picker falls back to free text
        return sv, q, areas

    load = loader or default_loader
    pass_progress = _loader_accepts_progress(load)

    # Restore the operator's last-used dials. An explicit TAUCETI_ROADMAP_ONLY/SKIP in the environment
    # (exported, or passed by a parent) always wins over the saved one; otherwise apply the saved value
    # to the env now so BOTH the survey display and any round launched from here inherit it. This is the
    # ONLY place a saved value is read — it is dashboard-scoped: a bare `tauceti work` never loads prefs
    # (cmd_work resolves these from the env + the live area list only), so the saved pref cannot leak
    # into a CLI run; rounds launched from here carry it via explicit --roadmap-only/--roadmap-skip flags.
    prefs = load_dashboard_prefs(cfg)
    if "TAUCETI_ROADMAP_ONLY" not in os.environ and isinstance(prefs.get("roadmap_only"), str):
        os.environ["TAUCETI_ROADMAP_ONLY"] = prefs["roadmap_only"]
    if "TAUCETI_ROADMAP_SKIP" not in os.environ and isinstance(prefs.get("roadmap_skip"), str):
        os.environ["TAUCETI_ROADMAP_SKIP"] = prefs["roadmap_skip"]

    class OnlyPicker(ModalScreen):
        """Arrow-key picker over the roadmap areas — the modal cousin of the dashboard cursor."""

        BINDINGS = [Binding("escape", "cancel", "cancel"), Binding("q", "cancel", "cancel")]

        def __init__(self, options, current):
            super().__init__()
            self._options = options
            self._current = current

        def compose(self) -> ComposeResult:
            ol = OptionList(*[Option(o) for o in self._options])
            yield Vertical(
                Label("roadmap only (single area)", classes="title"),
                ol,
                Label("↑/↓ move · Enter select · Esc cancel", classes="hint"),
                id="dialog",
            )

        def on_mount(self) -> None:
            ol = self.query_one(OptionList)
            if self._current in self._options:
                ol.highlighted = self._options.index(self._current)
            ol.focus()

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            self.dismiss(self._options[event.option_index])

        def action_cancel(self) -> None:
            self.dismiss(None)

    class TextPrompt(ModalScreen):
        """Free-text input for the roadmap dials (the single-area fallback when the area list can't be
        fetched, and the comma-separated skip list)."""

        BINDINGS = [Binding("escape", "cancel", "cancel")]

        def __init__(self, prompt, current):
            super().__init__()
            self._prompt = prompt
            self._current = current or ""

        def compose(self) -> ComposeResult:
            yield Vertical(
                Label(self._prompt, classes="title"),
                Input(value=self._current),
                Label("Enter accept · Esc cancel", classes="hint"),
                id="dialog",
            )

        def on_mount(self) -> None:
            self.query_one(Input).focus()

        def on_input_submitted(self, event: Input.Submitted) -> None:
            self.dismiss(event.value)

        def action_cancel(self) -> None:
            self.dismiss(None)

    class CommandScreen(ModalScreen):
        """Show the exact `tauceti work` commands the current dials would run; the one-round form is
        also placed on the clipboard so it can be pasted into another shell."""

        BINDINGS = [
            Binding("escape", "close", "close"),
            Binding("enter", "close", "close"),
            Binding("q", "close", "close"),
            Binding("space", "close", "close"),
        ]

        def __init__(self, one, loop, copied):
            super().__init__()
            self._one, self._loop, self._copied = one, loop, copied

        def compose(self) -> ComposeResult:
            body = Text()
            body.append("one round:\n", style="bold")
            body.append("  " + self._one + "\n\n")
            body.append("loop:\n", style="bold")
            body.append("  " + self._loop)
            if self._copied:
                body.append("\n\ncopied the one-round command to the clipboard", style="green")
            yield Vertical(Static(body), Label("press any key to close", classes="hint"), id="dialog")

        def on_key(self, event) -> None:
            self.dismiss(None)

        def action_close(self) -> None:
            self.dismiss(None)

    class Dashboard(App):
        CSS = """
        Screen { layers: base; }
        #hdr { height: auto; }
        #tbl { height: 1fr; }
        #workers-tbl { height: 1fr; display: none; }
        #status { height: auto; padding: 1 0 0 1; color: $text-muted; }
        ModalScreen { align: center middle; }
        #dialog {
            width: 80%; max-width: 110; height: auto; padding: 1 2;
            border: round $accent; background: $surface;
        }
        #dialog OptionList { height: auto; max-height: 18; border: none; }
        #dialog Input { margin: 1 0; }
        .title { text-style: bold; }
        .hint { color: $text-muted; padding-top: 1; }
        """
        BINDINGS = [
            Binding("up", "cursor_up", "move", show=False),
            Binding("down", "cursor_down", "move", show=False),
            Binding("k", "cursor_up", "up", show=False),
            Binding("j", "cursor_down", "down", show=False),
            Binding("right", "expand", "expand"),
            Binding("left", "collapse", "collapse", show=False),
            Binding("enter", "run_selected", "run one"),
            Binding("l", "loop_auto", "loop"),
            Binding("L", "loop_selected", "loop sel", show=False),
            Binding("m", "cycle_model", "model"),
            Binding("s", "toggle_sandbox", "sandbox"),
            Binding("o", "set_only", "only"),
            Binding("x", "set_skip", "skip"),
            Binding("r", "refresh", "refresh"),
            Binding("c", "copy_cmd", "copy"),
            Binding("w", "toggle_view", "work/workers"),
            Binding("space", "toggle_worker", "enable", show=False),
            Binding("ctrl+r", "restart_worker", "restart", show=False),
            Binding("q", "quit", "quit"),
        ] + [Binding(k, f"run_kind('{k}')", f"#{k}", show=False) for k in KIND_KEYS]

        TITLE = "tauceti"

        def __init__(self):
            super().__init__()
            self.cfg = cfg
            self.model_dial = prefs["model"] if prefs.get("model") in MODELS else "auto"
            # Migrate the pre-flip pref. Older dashboards persisted `host` (host=false was the old bubble
            # default); when the new `bubble` key is absent, honour it as bubble = not host so an upgrade
            # never silently un-sandboxes a user who was reviewing untrusted PRs in bubble. The stale `host`
            # key is dropped the next time _save_prefs writes (it only emits `bubble`).
            if "bubble" in prefs:
                self.bubble = bool(prefs.get("bubble"))
            elif "host" in prefs:
                self.bubble = not bool(prefs.get("host"))
            else:
                self.bubble = False
            self.sel = 0
            self.expanded = set()
            self.areas = None
            self.sv = None
            self.quota = None
            self.err = None
            self.loading = True
            self.loading_stage = ""
            self._dashboard_closing = False
            self._survey_thread: threading.Thread | None = None
            self._workers_thread: threading.Thread | None = None
            self._sel_init = False
            self._hdr_row = {}
            self._load_seq = 0  # guards against a slow refresh landing after a newer one
            self._saved_only = prefs.get("roadmap_only") if isinstance(prefs.get("roadmap_only"), str) else None
            self._only_set_by_user = False  # only an area chosen via [o] is persisted (not an env override)
            self._saved_skip = prefs.get("roadmap_skip") if isinstance(prefs.get("roadmap_skip"), str) else None
            self._skip_set_by_user = False  # only a skip set via [x] is persisted (not an env override)
            self.followup = None  # ("exec", cmd) read by cmd_tui once the alt-screen is gone
            self.view = "work"
            self.workers_config = default_workers_config()
            self.worker_rows = []
            self.worker_sel = 0
            self.worker_selected_id = None
            self.worker_error = None
            self.worker_manager_online = False
            self._worker_load_seq = 0

        def compose(self) -> ComposeResult:
            yield Static(id="hdr")
            yield WorkGrid(id="tbl", cursor_type="row")
            yield WorkGrid(id="workers-tbl", cursor_type="row")
            yield Static(id="status")
            yield Footer()

        def on_mount(self) -> None:
            t = self.query_one("#tbl", DataTable)
            t.add_columns("#", "KIND", "READY", "SAMPLE / NOTE")
            workers = self.query_one("#workers-tbl", DataTable)
            workers.add_columns("WORKER", "DESIRED", "ACTUAL", "WORK", "AGENT", "ACTIVITY", "RESTARTS")
            self._render()
            self._refresh()  # first survey fetch (background daemon thread)
            self.set_interval(90, lambda: self._refresh(periodic=True))  # keep live without per-keypress refetches
            self._refresh_workers()
            self.set_interval(2, lambda: self._refresh_workers(periodic=True))

        def on_unmount(self) -> None:
            self._dashboard_closing = True

        async def action_quit(self) -> None:
            self._dashboard_closing = True
            self.exit()

        def _call_from_thread(self, callback, *args) -> None:
            if self._dashboard_closing or not self.is_running:
                return
            try:
                self.call_from_thread(callback, *args)
            except RuntimeError:
                pass

        # ---- survey load: a daemon thread, so gh/git calls never block the UI or `q` quit ----------
        def _refresh(self, *, periodic: bool = False) -> None:
            if periodic and self._survey_thread is not None and self._survey_thread.is_alive():
                return
            self._load_seq += 1  # stamp on the main thread, then hand the token to the worker
            self.loading = True
            self.loading_stage = ""
            if self.view == "work":
                self._render_header()
            thread = threading.Thread(
                target=self._load,
                args=(self._load_seq,),
                name=f"tauceti-survey-{self._load_seq}",
                daemon=True,
            )
            self._survey_thread = thread
            thread.start()

        def _load(self, seq: int) -> None:
            def report(stage: str) -> None:
                if not self._dashboard_closing:
                    self._call_from_thread(self._set_loading_stage, seq, stage)

            try:
                sv, q, areas = load(report) if pass_progress else load()
                self._call_from_thread(self._loaded, seq, sv, q, areas, None)
            except Exception as e:  # a fetch error must never tear the UI down
                self._call_from_thread(self._loaded, seq, None, None, None, repr(e))

        def _set_loading_stage(self, seq: int, stage: str) -> None:
            if seq != self._load_seq or not self.loading or stage == self.loading_stage:
                return
            self.loading_stage = stage
            if self.view == "work":
                self._render_header()

        def _loaded(self, seq, sv, q, areas, err) -> None:
            if seq != self._load_seq:  # a newer refresh superseded this one — ignore the stale result
                return
            self.loading = False
            self.loading_stage = ""
            self.err = err
            if sv is not None:
                self.sv = sv
            if q is not None:
                self.quota = q
            if areas:
                self.areas = areas
            if self.sv is not None and not self._sel_init:  # default the cursor to what auto would run
                nxt = self.sv.next_auto_stage
                self.sel = ALLOWED_TASKS.index(nxt) if nxt in ALLOWED_TASKS else 0
                self._sel_init = True
            self._render()

        # ---- rendering: pure local state, so cursor moves never touch the network -------------------
        def _render(self) -> None:
            if self.view == "workers":
                self._render_worker_header()
                self._render_worker_table()
                self._render_worker_status()
                return
            self._render_header()
            self._render_table()
            self._render_status()

        def _render_header(self) -> None:
            sv = self.sv
            if sv is None:
                if self.loading:
                    label = f"loading… {self.loading_stage}" if self.loading_stage else "loading…"
                    msg = Text(label)
                else:
                    msg = Text("GitHub fetch failed — " + (self.err or ""), style="red")
                self.query_one("#hdr", Static).update(Panel(msg, title="tauceti"))
                return
            head = Text()
            head.append(TAUCETI, style="bold")
            head.append(f"   worker: {sv.worker_id}   open: {sv.status_label_line()}")
            if account := os.environ.get("TAUCETI_GITHUB_ACCOUNT"):
                head.append(f"\ngithub: {account}")
            if self.quota is not None:
                head.append("\nquota: ")
                head.append_text(Text.from_markup(quota_line(self.quota)))
            if sv.github_failed:
                head.append("\nGitHub fetch failed — survey unavailable", style="red")
            if self.loading and self.loading_stage:
                head.append(f"\nrefreshing… {self.loading_stage}", style="dim")
            self.query_one("#hdr", Static).update(Panel(head, title="tauceti"))

        def _render_table(self) -> None:
            t = self.query_one("#tbl", DataTable)
            t.clear()
            self._hdr_row = {}
            sv = self.sv
            if sv is None or sv.github_failed:
                return
            titles = {candidate_key(p): p.title for p in sv.open_prs}
            sel_name = ALLOWED_TASKS[self.sel]
            for name in ALLOWED_TASKS:
                num = KIND_BY_NAME[name]
                is_sel = name == sel_name
                marker = "▸ " if is_sel else "  "

                def cell(s, sel=is_sel):
                    return Text(s, style="reverse bold" if sel else "")

                ready, note = _roadmap_note(sv) if name == "roadmap" else _kind_note(sv, name)
                self._hdr_row[name] = t.row_count
                t.add_row(cell(num), cell(marker + name), cell(ready), cell(note))
                if name in self.expanded:
                    for label, tag in _expansion_rows(sv, name, titles, self.areas):
                        t.add_row(Text(""), Text(label, style="dim"), Text(""), Text(tag, style="dim"))
            row = self._hdr_row.get(sel_name, 0)
            if t.row_count:
                t.move_cursor(row=row, animate=False)  # scroll the selected kind into view (no focus needed)

        def _render_status(self) -> None:
            sandbox = "bubble" if self.bubble else "host"
            nxt = self.sv.next_auto_stage if self.sv else None
            nxt_s = nxt.upper() if nxt else "NOTHING (no eligible work)"
            s = Text()
            s.append("model=", style="bold")
            s.append(self.model_dial)
            s.append("   sandbox=", style="bold")
            s.append(sandbox)
            s.append("   roadmap only=", style="bold")
            s.append(_only_label(self.sv))
            s.append("   skip=", style="bold")
            s.append(_skip_label(self.sv))
            s.append("\nnext auto round would: ", style="bold")
            s.append(nxt_s, style="bold")
            self.query_one("#status", Static).update(s)

        def _refresh_workers(self, *, periodic: bool = False) -> None:
            if periodic and self._workers_thread is not None and self._workers_thread.is_alive():
                return
            self._worker_load_seq += 1
            selected = None
            if self.worker_rows:
                selected = self.worker_rows[self.worker_sel]["id"]
            thread = threading.Thread(
                target=self._load_workers,
                args=(self._worker_load_seq, selected),
                name=f"tauceti-workers-{self._worker_load_seq}",
                daemon=True,
            )
            self._workers_thread = thread
            thread.start()

        def _load_workers(self, seq: int, selected: str | None) -> None:
            try:
                specs = load_worker_specs(self.workers_config)
                rows = worker_snapshots(specs)
                online = bool(manager_request("ping"))
                self._call_from_thread(self._workers_loaded, seq, selected, rows, online, None)
            except Exception as exc:  # local I/O failures must never tear down the dashboard
                self._call_from_thread(self._workers_loaded, seq, selected, [], False, str(exc))

        def _workers_loaded(self, seq, selected, rows, online, error) -> None:
            if seq != self._worker_load_seq:
                return
            self.worker_rows = rows
            self.worker_error = error
            self.worker_manager_online = online
            if rows:
                ids = [row["id"] for row in rows]
                # Keep a cursor move made while this load was running.
                selected = self.worker_selected_id
                if selected in ids:
                    self.worker_sel = ids.index(selected)
                else:
                    self.worker_sel %= len(rows)
                self.worker_selected_id = rows[self.worker_sel]["id"]
            else:
                self.worker_sel = 0
                self.worker_selected_id = None
            if self.view == "workers":
                self._render()

        def _render_worker_header(self) -> None:
            head = Text()
            head.append(TAUCETI, style="bold")
            head.append("   persistent workers")
            head.append(
                f"\nmanager: {'running' if self.worker_manager_online else 'offline'}   config: {self.workers_config}"
            )
            self.query_one("#hdr", Static).update(Panel(head, title="tauceti — workers"))

        def _render_worker_table(self) -> None:
            table = self.query_one("#workers-tbl", DataTable)
            table.clear()
            for index, item in enumerate(self.worker_rows):
                selected = index == self.worker_sel

                def cell(value, sel=selected):
                    return Text(str(value), style="reverse bold" if sel else "")

                work_name = item.get("phase") or ",".join(item.get("only") or []) or "auto"
                target = item.get("target")
                if target:
                    work_name = f"{work_name} {target}"
                table.add_row(
                    cell(("▸ " if selected else "  ") + item["id"]),
                    cell(item["desired"]),
                    cell(item["actual"]),
                    cell(work_name),
                    cell(item.get("agent") or "auto"),
                    cell(_format_age(item.get("activity_at"))),
                    cell(item.get("restart_count", 0)),
                )
            if table.row_count:
                table.move_cursor(row=self.worker_sel, animate=False)

        def _render_worker_status(self) -> None:
            status = Text()
            if self.worker_error:
                status.append(self.worker_error, style="red")
                status.append("\n[l/L] creates the first persistent worker from the Work view")
            elif not self.worker_rows:
                status.append("No configured workers. Press [w] for Work, choose the dials, then [l] or [L].")
            else:
                item = self.worker_rows[self.worker_sel]
                status.append("[space] enable/disable   [ctrl+r] restart   [enter] follow log", style="bold")
                if item.get("detail"):
                    status.append(f"\n{item['detail']}")
                if budget := item.get("budget"):
                    status.append(
                        f"\nAPI budget: ${float(budget['balance']):.2f} balance · "
                        f"${float(budget['pending']):.2f} pending · ${float(budget['grant_rate']):.2f}/hour"
                    )
                # A worker carrying extra environment is running a different experiment from its
                # peers; without this the dashboard shows it as identical to them. Names only, as in
                # the CLI status — the values live in workers.toml.
                configured = (item.get("spec") or {}).get("env") or {}
                if configured:
                    status.append(f"\nenv: {', '.join(sorted(configured))}")
                if item.get("log_file"):
                    status.append(f"   log: {item['log_file']}")
            self.query_one("#status", Static).update(status)

        # ---- cursor + expansion (instant, local) ----------------------------------------------------
        def action_cursor_up(self) -> None:
            if self.view == "workers":
                if self.worker_rows:
                    self.worker_sel = (self.worker_sel - 1) % len(self.worker_rows)
                    self.worker_selected_id = self.worker_rows[self.worker_sel]["id"]
                    self._render()
                return
            self._sel_init = True  # a deliberate move; don't let the first survey snap it back
            self.sel = (self.sel - 1) % len(ALLOWED_TASKS)
            self._render_table()

        def action_cursor_down(self) -> None:
            if self.view == "workers":
                if self.worker_rows:
                    self.worker_sel = (self.worker_sel + 1) % len(self.worker_rows)
                    self.worker_selected_id = self.worker_rows[self.worker_sel]["id"]
                    self._render()
                return
            self._sel_init = True
            self.sel = (self.sel + 1) % len(ALLOWED_TASKS)
            self._render_table()

        def action_expand(self) -> None:
            if self.view == "workers":
                return
            name = ALLOWED_TASKS[self.sel]
            if name == "roadmap" and not self.areas:
                self._refresh()  # the area list arrives with the next survey
            self.expanded.add(name)
            self._render_table()

        def action_collapse(self) -> None:
            if self.view == "workers":
                return
            self.expanded.discard(ALLOWED_TASKS[self.sel])
            self._render_table()

        # ---- dials ----------------------------------------------------------------------------------
        def action_cycle_model(self) -> None:
            if self.view == "workers":
                return
            self.model_dial = MODELS[(MODELS.index(self.model_dial) + 1) % len(MODELS)]
            self._render_status()
            self._save_prefs()

        def action_toggle_sandbox(self) -> None:
            if self.view == "workers":
                return
            self.bubble = not self.bubble
            self._render_status()
            self._save_prefs()

        def _save_prefs(self) -> None:
            # Persist the roadmap dials only when the operator set them via [o]/[x]; a transient
            # TAUCETI_ROADMAP_ONLY/SKIP override must not become sticky across future runs. Otherwise
            # leave the saved values as-is.
            data = {"model": self.model_dial, "bubble": self.bubble}
            if self._only_set_by_user:
                self._saved_only = roadmap_only()
            if self._saved_only is not None:
                data["roadmap_only"] = self._saved_only
            if self._skip_set_by_user:
                self._saved_skip = ",".join(roadmap_skip())
            if self._saved_skip is not None:
                data["roadmap_skip"] = self._saved_skip
            save_dashboard_prefs(self.cfg, data)

        def action_refresh(self) -> None:
            if self.view == "workers":
                self.notify("refreshing workers…", timeout=2)
                self._refresh_workers()
                return
            self.notify("refreshing…", timeout=2)
            self._refresh()

        def action_toggle_view(self) -> None:
            self.view = "workers" if self.view == "work" else "work"
            self.query_one("#tbl", DataTable).display = self.view == "work"
            self.query_one("#workers-tbl", DataTable).display = self.view == "workers"
            if self.view == "workers":
                self._refresh_workers()
            self._render()

        def action_toggle_worker(self) -> None:
            if self.view != "workers" or not self.worker_rows:
                return
            item = self.worker_rows[self.worker_sel]
            try:
                set_worker_enabled(self.workers_config, item["id"], not item["enabled"])
                self.notify(f"{item['id']}: {'disabled' if item['enabled'] else 'enabled'}", timeout=3)
                self._refresh_workers()
            except WorkersError as exc:
                self.notify(str(exc), title="worker configuration error", severity="error", timeout=8)

        def action_restart_worker(self) -> None:
            if self.view != "workers" or not self.worker_rows:
                return
            item = self.worker_rows[self.worker_sel]
            try:
                restart_worker(self.workers_config, item["id"])
                self.notify(f"restarting {item['id']}", timeout=3)
            except WorkersError as exc:
                self.notify(str(exc), title="worker restart error", severity="error", timeout=8)

        def _apply_only(self, value: str) -> None:
            os.environ["TAUCETI_ROADMAP_ONLY"] = value
            self._only_set_by_user = True
            if self.sv is not None:  # keep the roadmap row in step with the status bar immediately
                self.sv.roadmap_only = roadmap_only() or "any"
                self.sv.rescope_roadmap()
            self._save_prefs()
            self._render()

        def action_set_only(self) -> None:
            if self.view == "workers":
                return
            cur = roadmap_only() or ""  # None (auto) → "" so the picker/prompt starts at all-areas
            if self.areas:
                opts = ["(all areas)"] + self.areas

                def done(pick):
                    if pick is not None:
                        self._apply_only("" if pick == "(all areas)" else pick)

                self.push_screen(OnlyPicker(opts, cur if cur else "(all areas)"), done)
            else:

                def done(val):
                    if val is not None:
                        self._apply_only(val.strip())

                self.push_screen(TextPrompt("roadmap only — single area (blank = all areas)", cur), done)

        def _apply_skip(self, value: str) -> None:
            # Normalize through the same parse roadmap_skip() uses, so the env carries a canonical list.
            areas = sorted({tok for tok in (t.strip() for t in value.split(",")) if tok})
            os.environ["TAUCETI_ROADMAP_SKIP"] = ",".join(areas)
            self._skip_set_by_user = True
            if self.sv is not None:  # keep the roadmap row in step with the status bar immediately
                before = self.sv.umbrella.scope if self.sv.umbrella is not None else frozenset()
                self.sv.roadmap_skip = roadmap_skip()
                self.sv.rescope_roadmap()
                # A member taken off the umbrella's skip list had its pull requests left out of the
                # last survey, so only a fresh one can count and list them.
                if self.sv.umbrella is not None and self.sv.umbrella.scope - before:
                    self._refresh()
            self._save_prefs()
            self._render()

        def action_set_skip(self) -> None:
            if self.view == "workers":
                return
            cur = ",".join(roadmap_skip())

            def done(val):
                if val is not None:
                    self._apply_skip(val)

            self.push_screen(TextPrompt("roadmap skip — comma-separated areas (blank = none)", cur), done)

        # ---- launch ---------------------------------------------------------------------------------
        def action_copy_cmd(self) -> None:
            if self.view == "workers":
                return
            skip = os.environ.get("TAUCETI_ROADMAP_SKIP")
            guidance = extra_roadmap_prompt()
            one = " ".join(
                _shq(a)
                for a in launch_cmd(
                    None,
                    self.model_dial,
                    self.bubble,
                    False,
                    roadmap_only(),
                    skip,
                    extra_roadmap_prompt=guidance,
                    roadmap_targets=roadmap_targets(),
                    roadmap_targets_fallback=roadmap_targets_fallback(),
                    goal=goal(),
                    goal_only=goal_only(),
                )
            )
            loop = " ".join(
                _shq(a)
                for a in launch_cmd(
                    None,
                    self.model_dial,
                    self.bubble,
                    True,
                    roadmap_only(),
                    skip,
                    extra_roadmap_prompt=guidance,
                    roadmap_targets=roadmap_targets(),
                    roadmap_targets_fallback=roadmap_targets_fallback(),
                    goal=goal(),
                    goal_only=goal_only(),
                )
            )
            copied = True
            try:
                self.copy_to_clipboard(one)
            except Exception:
                copied = False
            self.push_screen(CommandScreen(one, loop, copied))

        def _launch(self, *, loop: bool, only_selected: bool) -> None:
            only = ALLOWED_TASKS[self.sel] if only_selected else None
            skip = os.environ.get("TAUCETI_ROADMAP_SKIP")
            guidance = extra_roadmap_prompt()
            cmd = launch_cmd(
                only, self.model_dial, self.bubble, loop, roadmap_only(), skip, extra_roadmap_prompt=guidance
            )
            if loop:
                try:
                    spec = add_dashboard_worker(
                        self.workers_config,
                        only=only,
                        agent=self.model_dial,
                        bubble=self.bubble,
                        roadmap_only=roadmap_only(),
                        roadmap_skip=skip,
                        github_account=os.environ.get("TAUCETI_GITHUB_ACCOUNT"),
                        extra_roadmap_prompt=guidance,
                        own_branches=os.environ.get("TAUCETI_OWN_BRANCHES"),
                        roadmap_targets=str(targets) if (targets := roadmap_targets()) is not None else None,
                        roadmap_targets_fallback=roadmap_targets_fallback(),
                        goal=goal(),
                        goal_only=goal_only(),
                    )
                    self.notify(
                        f"saved {spec.id} in {self.workers_config}\nmanager will keep it running",
                        title="persistent worker added",
                        timeout=10,
                    )
                    self._refresh_workers()
                except WorkersError as exc:
                    self.notify(str(exc), title="worker configuration error", severity="error", timeout=10)
            else:  # foreground: hand the tty over by replacing this process
                self.followup = ("exec", cmd)
                self.exit()

        def action_run_selected(self) -> None:
            if self.view == "workers":
                if self.worker_rows and self.worker_rows[self.worker_sel].get("log_file"):
                    wid = self.worker_rows[self.worker_sel]["id"]
                    self.followup = (
                        "exec",
                        entry_cmd() + ["workers", "--config", str(self.workers_config), "logs", wid, "--follow"],
                    )
                    self.exit()
                return
            self._launch(loop=False, only_selected=True)

        def action_run_kind(self, key: str) -> None:
            self.view = "work"
            self.sel = ALLOWED_TASKS.index(KIND_KEYS[key])
            self._launch(loop=False, only_selected=True)

        def action_loop_auto(self) -> None:
            self._launch(loop=True, only_selected=False)

        def action_loop_selected(self) -> None:
            self._launch(loop=True, only_selected=True)

    return Dashboard()


def dashboard_survey(cfg, gh, *, progress=None):
    from .worker_sources import enabled

    if enabled():
        from .multi_source import display_survey

        if progress is not None:
            return display_survey(cfg, gh, progress=progress)
        return display_survey(cfg, gh)
    from types import SimpleNamespace

    from .account_pressure import count_account
    from .umbrellas import display_umbrella

    kwargs = {"progress": progress} if progress is not None else {}
    sv = survey(cfg, gh, ReviewState(cfg, gh), Counters(cfg), deep=True, umbrella=display_umbrella(gh), **kwargs)
    if not sv.github_failed and not sv.dependency_wait:
        _report_progress(progress, "checking account PR counts")
        # Show the gate the worker enforces: the account's open PRs on every project forge.
        count_account(SimpleNamespace(cfg=cfg, gh=gh), {"github": sv})
    return sv


def cmd_tui(args) -> int:
    """Default view: available work plus persistent desired/actual worker monitoring. Over a pipe or
    without a TTY it prints a survey snapshot. A one-round action exits and owns the tty; a loop action
    adds a durable worker definition for the portable manager to reconcile."""
    from rich.console import Console

    from .worker_sources import configure

    configure(args)
    console = Console()
    cfg = Config.resolve(None)

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        gh = GitHub()
        sv = dashboard_survey(cfg, gh)
        _, q = Quota(cfg).choose(None)
        render_survey(sv, console, q)
        console.print("[dim](not a TTY — snapshot only; use `tauceti status [--json]` in scripts)[/]")
        return 0

    app = _dashboard_app(cfg)
    app.run()
    if app.followup and app.followup[0] == "exec":
        cmd = app.followup[1]
        console.print(f"\n  running: {' '.join(_shq(a) for a in cmd)}\n")
        os.execvp(cmd[0], cmd)  # replace this process; the round owns the tty
    return 0
