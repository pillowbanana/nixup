"""The interactive view.

The table answers "what has drifted"; pressing enter on a row answers "what
actually changed", which is the question the plain number never could. From
there a revision can be written straight back into packages.nix.

Everything slow — evaluating nixpkgs, talking to GitHub — happens in a thread
worker, because a frozen table is worse than a slow one.
"""

from __future__ import annotations

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Header, Label, Static

from . import config as config_mod
from . import edit as edit_mod
from . import report as report_mod
from .forge import Commit, ForgeError


def _cache_cell(row: report_mod.Row) -> Text:
    if not row.outdated:
        return Text("")
    if row.cached is True:
        return Text("cached", style="green")
    if row.cached is False:
        return Text("will build", style="red bold")
    return Text("?", style="dim")


def _state_cell(row: report_mod.Row) -> Text:
    if row.error:
        return Text("!", style="red bold")
    return Text("↑", style="yellow bold") if row.outdated else Text(" ")


class Confirm(ModalScreen[bool]):
    """A yes/no gate in front of anything that writes to packages.nix."""

    CSS = """
    Confirm { align: center middle; }
    #box {
        width: 80%; max-width: 100; height: auto;
        border: round $warning; padding: 1 2; background: $surface;
    }
    #box Label { margin-bottom: 1; }
    #buttons { height: auto; margin-top: 1; }
    """

    BINDINGS = [Binding("escape", "dismiss(False)", "cancel")]

    def __init__(self, question: str, detail: str) -> None:
        super().__init__()
        self.question = question
        self.detail = detail

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Label(Text(self.question, style="bold"))
            yield Static(Text(self.detail, style="dim"))
            with Vertical(id="buttons"):
                yield Button("Write it", variant="warning", id="yes")
                yield Button("Cancel", variant="default", id="no")

    @on(Button.Pressed, "#yes")
    def _yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def _no(self) -> None:
        self.dismiss(False)


class Detail(Screen):
    """One program: its pin, the tip it tracks, and the commits in between."""

    BINDINGS = [
        Binding("escape,q,backspace", "app.pop_screen", "back"),
        # Not enter: the commits table consumes it, and in any case writing to
        # packages.nix should take a deliberate keystroke of its own.
        Binding("a", "apply", "pin the selected commit"),
        Binding("y", "copy", "copy revision"),
    ]

    CSS = """
    #info { padding: 1 2; height: auto; }
    #commits { height: 1fr; }
    """

    def __init__(self, row: report_mod.Row) -> None:
        super().__init__()
        self.row = row
        self.commits: list[Commit] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="info")
        yield DataTable(id="commits", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        self.title = self.row.program.name
        self.query_one("#info", Static).update(self._info())

        table = self.query_one("#commits", DataTable)
        table.add_columns("REVISION", "DATE", "WHAT CHANGED")

        if not self.row.outdated:
            self.sub_title = "already on the latest known revision"
            return
        self.sub_title = "loading commits…"
        self._load()

    def _info(self) -> Text:
        row = self.row
        text = Text()
        if row.program.desc:
            text.append(f"{row.program.desc}\n\n", style="italic")
        text.append("source   ", style="dim")
        text.append(f"{row.source_label}\n")
        if row.program.from_nixpkgs:
            text.append("version  ", style="dim")
            text.append(f"{row.pinned_label}  →  {row.latest_label}\n")
            if row.path:
                text.append("defined  ", style="dim")
                text.append(f"{row.path}\n")
        text.append("pinned   ", style="dim")
        text.append(f"{row.pinned_rev or '?'}\n")
        if row.latest_rev and row.latest_rev != row.pinned_rev:
            text.append("latest   ", style="dim")
            text.append(f"{row.latest_rev}\n")
        if row.outdated:
            text.append("cache    ", style="dim")
            text.append_text(_cache_cell(row))
        if row.error:
            text.append("\nerror    ", style="dim")
            text.append(row.error, style="red")
        return text

    @work(thread=True, exclusive=True)
    def _load(self) -> None:
        try:
            commits = report_mod.commits_for(self.row)
        except ForgeError as exc:
            self.app.call_from_thread(self._failed, str(exc))
            return
        self.app.call_from_thread(self._loaded, commits)

    def _loaded(self, commits: list[Commit]) -> None:
        self.commits = commits
        table = self.query_one("#commits", DataTable)
        for commit in commits:
            table.add_row(
                Text(commit.short, style="yellow"),
                Text(commit.day, style="dim"),
                commit.subject,
                key=commit.sha,
            )
        what = "commit" if len(commits) == 1 else "commits"
        where = "touching this package" if self.row.program.from_nixpkgs else "in this repository"
        self.sub_title = (
            f"{len(commits)} {what} {where} since your pin" if commits else "no commits found"
        )

    def _failed(self, message: str) -> None:
        self.sub_title = "could not load commits"
        self.notify(message, severity="error", timeout=10)

    def _selected_commit(self) -> Commit | None:
        table = self.query_one("#commits", DataTable)
        if not self.commits or table.cursor_row is None:
            return None
        try:
            return self.commits[table.cursor_row]
        except IndexError:
            return None

    def action_copy(self) -> None:
        commit = self._selected_commit()
        if commit is None:
            return
        self.app.copy_to_clipboard(commit.sha)
        self.notify(f"copied {commit.short}", timeout=4)

    def action_apply(self) -> None:
        commit = self._selected_commit()
        if commit is None:
            return

        path = self.app.report.config.path  # type: ignore[attr-defined]
        program = self.row.program

        try:
            if program.from_nixpkgs:
                # A nixpkgs package does not own a revision: it cites an alias by
                # name. Moving the alias moves everything citing it, so say how
                # many before asking.
                alias = self.row.alias
                if alias is None:
                    raise edit_mod.EditError("this program cites no known alias")
                plan = edit_mod.plan_alias_rev(path, alias.name, commit.sha)
                affected = [
                    r.program.name
                    for r in self.app.report.rows  # type: ignore[attr-defined]
                    if r.alias is not None and r.alias.name == alias.name
                ]
                question = f"Move the whole “{alias.name}” alias to {commit.short}?"
                detail = (
                    f"{program.name} comes from nixpkgs, so it has no revision of its own —\n"
                    f"it cites the “{alias.name}” alias. This moves all "
                    f"{len(affected)} programs\nthat cite it, not just this one.\n\n"
                    f"{plan.diff()}"
                )
            else:
                plan = edit_mod.plan_program_rev(path, program.name, commit.sha)
                question = f"Pin {program.name} to {commit.short}?"
                detail = plan.diff()
        except edit_mod.EditError as exc:
            self.notify(str(exc), severity="error", timeout=12)
            return

        def written(confirmed: bool | None) -> None:
            if not confirmed:
                return
            try:
                plan.apply()
            except edit_mod.EditError as exc:
                self.notify(str(exc), severity="error", timeout=12)
                return
            self.notify(
                "written. run `nixos-rebuild dry-build` to see what it costs.",
                severity="warning",
                timeout=10,
            )

        self.app.push_screen(Confirm(question, detail), written)


class Main(Screen):
    BINDINGS = [
        Binding("enter", "open", "details"),
        Binding("o", "toggle_outdated", "only outdated"),
        Binding("r", "refresh", "refresh"),
        Binding("q", "app.quit", "quit"),
    ]

    CSS = """
    #aliases { padding: 1 2; height: auto; }
    #programs { height: 1fr; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.only_outdated = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="aliases")
        yield DataTable(id="programs", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        self.populate()

    def populate(self) -> None:
        report = self.app.report  # type: ignore[attr-defined]
        self.app.title = "nixup"
        shown = report.outdated if self.only_outdated else report.rows
        self.app.sub_title = (
            f"{len(report.outdated)} of {len(report.rows)} behind"
            f"{'  ·  showing only those' if self.only_outdated else ''}"
        )

        panel = Text()
        for alias in report.aliases:
            latest = report.alias_latest.get(alias.name)
            panel.append(f"{alias.name:<16}", style="bold")
            panel.append(f"{alias.short or '':<8} ")
            panel.append(f"{alias.branch or alias.kind:<22}", style="dim")
            if not alias.rev:
                panel.append("partial", style="dim")
            elif latest and latest != alias.rev:
                panel.append(f"→ {latest[:7]}", style="yellow")
            elif latest:
                panel.append("up to date", style="green")
            else:
                panel.append("unknown", style="dim")
            if alias.roles:
                panel.append(f"  ({alias.roles})", style="dim")
            panel.append("\n")
        self.query_one("#aliases", Static).update(panel)

        # clear(columns=True) and re-add: DataTable sizes a column once, to the
        # widest value it has ever held, so filtering down to the outdated rows
        # would otherwise keep the width of the full list.
        table = self.query_one("#programs", DataTable)
        table.clear(columns=True)
        table.add_columns(" ", "PROGRAM", "SOURCE", "PINNED", "LATEST", "CACHE")
        self._visible = list(shown)
        for row in shown:
            table.add_row(
                _state_cell(row),
                row.program.name,
                Text(row.source_label, style="dim"),
                row.pinned_label,
                Text(row.latest_label, style="yellow" if row.outdated else "dim"),
                _cache_cell(row),
                key=row.program.name,
            )

    def action_toggle_outdated(self) -> None:
        self.only_outdated = not self.only_outdated
        self.populate()

    # DataTable swallows enter to emit RowSelected, so the screen-level binding
    # would never fire. Listen for the event the table actually sends.
    @on(DataTable.RowSelected, "#programs")
    def _row_selected(self, event: DataTable.RowSelected) -> None:
        self._open_index(event.cursor_row)

    def action_open(self) -> None:
        table = self.query_one("#programs", DataTable)
        self._open_index(table.cursor_row)

    def _open_index(self, index: int | None) -> None:
        if index is None:
            return
        try:
            row = self._visible[index]
        except IndexError:
            return
        self.app.push_screen(Detail(row))

    def action_refresh(self) -> None:
        self.app.sub_title = "refreshing…"
        self._refresh_worker()

    @work(thread=True, exclusive=True)
    def _refresh_worker(self) -> None:
        try:
            cfg = config_mod.load(self.app.report.config.path.parent)  # type: ignore[attr-defined]
            fresh = report_mod.build(cfg)
        except Exception as exc:
            self.app.call_from_thread(
                self.notify, f"refresh failed: {exc}", severity="error", timeout=12
            )
            return
        self.app.call_from_thread(self._refreshed, fresh)

    def _refreshed(self, fresh: report_mod.Report) -> None:
        self.app.report = fresh  # type: ignore[attr-defined]
        self.populate()


class NixupApp(App):
    CSS = """
    Screen { background: $surface; }
    """

    def __init__(self, report: report_mod.Report) -> None:
        super().__init__()
        self.report = report

    def on_mount(self) -> None:
        self.push_screen(Main())


def run(report: report_mod.Report) -> int:
    NixupApp(report).run()
    return 0
