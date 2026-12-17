"""`hptui parser --edit`: make a .toml parser file in a TUI instead of typing TOML.

The editor reads the program's help the way hptui does and lists every entry it found. Correcting
one is filling in a form with what it should be (its flags, value name, description...); the editor
works out which keys that takes in the file, so it only ever writes what differs from the help, and
it checks the result before saving. Entries can also be added, hidden, split apart or reverted.

The screen has two bordered panels: on top, the program's help exactly as it prints it, to browse
for anything hptui missed (flags it didn't find are marked); below, the editor. Ctrl-P moves
between them. Like session.Session, this holds state and handles keys only: `render` returns rows
of cells that the curses and Textual frontends draw.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import custom, keys, overrides
from .overrides import Overrides, SpecError
from .parser import Example, Option, Positional, Subcommand, _parse_option_line
from .session import (
    BACKSPACE_KEYS, CTRL_C, CTRL_D, CTRL_P, CTRL_S, CTRL_U, CTRL_W, ENTER_KEYS, ESC, LineEdit, Segment, runs,
)

KINDS = ("options", "positionals", "subcommands", "examples")
TABS = (*KINDS, "settings", "file")
TAB_TITLES = {"options": "Options", "positionals": "Arguments", "subcommands": "Subcommands",
              "examples": "Examples", "settings": "Settings", "file": "File"}
NOUNS = {"options": "option", "positionals": "argument", "subcommands": "subcommand", "examples": "example"}
DEFAULT = "default"  # an option's "Value style" choice that writes nothing (the file-wide one applies)
_FLAG_RE = re.compile(r"-\S+")
_NAME_RE = re.compile(r"\S+")

Line = tuple[list[Segment], bool]  # (segments, highlighted row), inside a panel
Cell = tuple[str, str, bool]  # (text, kind, on the highlighted row): what frontends draw
_HELP_FLAG_RE = re.compile(r"(?<![\w-])--?[A-Za-z][\w-]*")


@dataclass
class Entry:
    """One row: an entry the help gives (`base`) and the file's correction to it (`fix`), or one
    the file adds (`base` is None)."""

    kind: str  # one of KINDS
    key: str = ""  # its table name in the file: [options."<key>"]; unused for examples
    base: object = None
    fix: dict = field(default_factory=dict)
    split: bool = False  # options: a spelling split out of `base`, an entry the help lumped it into

    @property
    def added(self) -> bool:
        return self.base is None


@dataclass
class Field:
    name: str
    label: str
    kind: str = "text"  # "text" | "bool" | "choice"
    edit: LineEdit = field(default_factory=LineEdit)
    on: bool = False
    choices: tuple[str, ...] = ()
    choice: str = ""
    hint: str = ""
    readonly: bool = False

    @property
    def value(self):
        if self.kind == "bool":
            return self.on
        if self.kind == "choice":
            return self.choice
        return self.edit.text.strip()


@dataclass
class Form:
    kind: str
    entry: Entry | None  # None: a new entry
    fields: list[Field]
    focus: int = 0

    def get(self, name: str):
        return next(f for f in self.fields if f.name == name).value

    def has(self, name: str) -> bool:
        return any(f.name == name for f in self.fields)


def _q(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)  # a JSON string is a valid TOML basic string


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(_q(v) for v in value) + "]"
    return _q(value)


def _text_field(name: str, label: str, text: str, hint: str = "", readonly: bool = False) -> Field:
    f = Field(name, label, hint=hint, readonly=readonly)
    f.edit.set(text)
    return f


def _bool_field(name: str, label: str, on: bool, hint: str = "") -> Field:
    return Field(name, label, kind="bool", on=on, hint=hint)


class Editor:
    def __init__(self, words: list[str], help_text: str, ov: Overrides | None, target: Path,
                 note: str = "") -> None:
        self.words = list(words)
        ov = ov or Overrides(list(words))
        self.values = ov.values
        self.from_help = ov.from_help
        self.help = ov.help  # a help text the file carries, kept as it is
        self.ignore: list[str] = sorted(ov.ignore)
        text = self.help if self.help is not None else help_text
        self.help_found = bool(text.strip())
        self.help_lines = text.expandtabs(8).splitlines()
        self.focus = "editor"  # "editor" | "help": the panel keys go to
        self.help_line = 0  # the help panel's highlighted line
        self.help_scroll = 0
        self.help_query = ""
        self.help_searching = False
        self._followed: int | None = None  # the help line the editor's entry was last shown at
        self._regions: dict[str, tuple[int, int]] = {}  # panel -> (first row, rows), for mouse clicks
        self._tab_spans: list[tuple[str, int, int]] = []
        self.parsed = custom.builtin(text, self.words[0])
        self.entries: dict[str, list[Entry]] = {k: [] for k in KINDS}
        self._build(ov)
        self.target = Path(target)
        self.tab = "options"
        self.index = {t: 0 for t in TABS}
        self.scroll = {t: 0 for t in TABS}
        self.query = ""
        self.searching = False
        self.form: Form | None = None
        self.message = note
        self.done = False
        self.saved_path: Path | None = None
        self._quit_armed = False
        self.saved_text = self.to_toml()  # what's on disk (or nothing to save yet)

    @property
    def name(self) -> str:
        return " ".join(self.words)

    @property
    def dirty(self) -> bool:
        return self.to_toml() != self.saved_text

    @property
    def installs(self) -> bool:
        """Saving writes the installed file, so `hptui PROGRAM` uses it straight away."""
        try:
            return self.target.resolve() == custom.file_for(self.words, custom.TOML).resolve()
        except OSError:
            return False

    @property
    def typing(self) -> bool:
        """Printable keys are text (a paste goes in as typed)."""
        if self.focus == "help":
            return self.help_searching
        if self.form is not None:
            f = self.form.fields[self.form.focus]
            return f.kind == "text" and not f.readonly
        return self.searching

    # ---- the entries ---------------------------------------------------------------

    def _build(self, ov: Overrides) -> None:
        options, subcommands, examples, positionals = self.parsed
        fixes = dict(ov.options)
        rows: list[Entry] = []
        for o in options:
            key = next((f for f in fixes if f in (o.long, o.short)), None)
            if key is not None:
                rows.append(Entry("options", key, o, fixes.pop(key)))
            else:
                rows.append(Entry("options", o.long or o.short or o.spec, o))
        for flag, fix in fixes.items():
            owner = next((e for e in rows if not e.added and not e.split and flag in e.base.aliases), None)
            if owner is not None:  # "--since DATE, --until DATE": --until is split out
                after = rows.index(owner) + 1
                while after < len(rows) and rows[after].split and rows[after].base is owner.base:
                    after += 1
                rows.insert(after, Entry("options", flag, owner.base, fix, split=True))
            else:
                rows.append(Entry("options", flag, None, fix))
        self.entries["options"] = rows

        fixes = dict(ov.positionals)
        rows = []
        for p in positionals:
            key = next((n for n in fixes if n in (p.name, p.label)), None)
            rows.append(Entry("positionals", key or p.name, p, fixes.pop(key) if key else {}))
        rows += [Entry("positionals", n, None, fix) for n, fix in fixes.items()]
        self.entries["positionals"] = rows

        fixes = dict(ov.subcommands)
        rows = []
        for s in subcommands:
            key = next((n for n in fixes if n in s.names), None)
            rows.append(Entry("subcommands", key or s.name, s, fixes.pop(key) if key else {}))
        rows += [Entry("subcommands", n, None, fix) for n, fix in fixes.items()]
        self.entries["subcommands"] = rows

        # the file's examples come first; one with the command of an example in the help corrects it
        from_help = {e.command: e for e in examples}
        rows = [Entry("examples", "", from_help.pop(fix["command"], None), dict(fix)) for fix in ov.examples]
        rows += [Entry("examples", "", e) for e in from_help.values()]
        self.entries["examples"] = rows

    def _split_out(self, e: Entry) -> set[str]:
        return {x.key for x in self.entries["options"] if x.split and x.base is e.base and x is not e}

    def view(self, e: Entry, fix: dict | None = None):
        """The entry as hptui will show it with `fix` (default: its own) applied."""
        fix = e.fix if fix is None else fix
        if e.kind == "options":
            if e.added or e.split:
                o = Option(aliases=[e.key]) if e.added else replace(e.base, short=None, long=None, aliases=[e.key])
                overrides._set_flag(o, e.key)
                overrides._respec(o)
            else:
                o = replace(e.base, aliases=list(e.base.aliases))
                gone = self._split_out(e)
                if gone & set(o.aliases):
                    o.aliases = [a for a in o.aliases if a not in gone]
                    overrides._respec(o)
            overrides._fix_option(o, fix)
            if "values" not in fix and self.values == "separate":
                o.separate_value = True
            return o
        if e.kind == "positionals":
            p = replace(e.base) if e.base else Positional(e.key)
            if e.added:
                p.label = overrides._label(p)
            if "help" in fix:
                p.description = fix["help"]
            if "optional" in fix or "repeatable" in fix:
                p.optional = fix.get("optional", p.optional)
                p.repeatable = fix.get("repeatable", p.repeatable)
                p.label = overrides._label(p)
            return p
        if e.kind == "subcommands":
            s = replace(e.base, aliases=list(e.base.aliases)) if e.base else Subcommand(e.key)
            if "help" in fix:
                s.description = fix["help"]
            if "aliases" in fix:
                s.aliases = [a for a in fix["aliases"] if a != s.name]
            return s
        if fix:
            return Example(fix["command"], fix.get("help", ""))
        return replace(e.base) if e.base else Example("")

    def _names(self, e: Entry) -> set[str]:
        v = self.view(e)
        if e.kind == "options":
            return set(v.aliases)
        if e.kind == "positionals":
            return {v.name, v.label}
        if e.kind == "subcommands":
            return set(v.names)
        return {v.command}

    def ignored(self, e: Entry) -> bool:
        return bool(self._names(e) & set(self.ignore))

    def hidden(self, e: Entry) -> bool:
        if e.fix.get("hide") or self.ignored(e):
            return True
        return not self.from_help and not e.added and not e.fix and not e.split

    def changed(self, e: Entry) -> bool:
        return e.added or e.split or bool(e.fix) or self.hidden(e)

    def _extra_spellings(self, e: Entry) -> list[str]:
        if e.kind != "options" or e.added or e.split:
            return []
        v = self.view(e)
        return [a for a in v.aliases if a not in (v.short, v.long)]

    # ---- the file -------------------------------------------------------------------

    def to_toml(self) -> str:
        ignore = list(dict.fromkeys(self.ignore))
        for e in self.entries["examples"]:  # an example in the help whose command was changed
            if e.base is not None and e.fix and e.fix["command"] != e.base.command and e.base.command not in ignore:
                ignore.append(e.base.command)
        out = [
            f"# hptui parser for `{self.name}`: corrections to what hptui reads from `{self.name} --help`.",
            f"# Made with `hptui parser --edit {self.name}`, which rewrites this file (comments aren't kept).",
            f"program = {_q(self.name)}",
        ]
        if self.values != "any":
            out.append(f"values = {_q(self.values)}")
        if not self.from_help:
            out.append("from_help = false")
        if ignore:
            out.append(f"ignore = {_toml_value(ignore)}")
        if self.help is not None:
            out.append(f"help = '''\n{self.help}'''" if "'''" not in self.help else f"help = {_q(self.help)}")
        for kind in ("options", "positionals", "subcommands"):
            for e in self.entries[kind]:
                if e.fix or e.split or e.added:
                    out.extend(["", f"[{kind}.{_q(e.key)}]"])
                    out.extend(f"{k} = {_toml_value(v)}" for k, v in e.fix.items())
        for e in self.entries["examples"]:
            if e.fix:
                out.extend(["", "[[examples]]"])
                out.extend(f"{k} = {_toml_value(v)}" for k, v in e.fix.items())
        return "\n".join(out) + "\n"

    def save(self) -> bool:
        text = self.to_toml()
        try:
            overrides.parse_file(text, str(self.target))  # never write a file hptui would refuse
        except SpecError as e:
            self.message = "not saved: " + " ".join(str(e).split("\n")[1:2]).strip(" -")
            return False
        try:
            self.target.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.target.with_name(self.target.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(self.target)
        except OSError as e:
            self.message = f"not saved: {e.strerror or e}"
            return False
        replaced = ""
        if self.installs:
            old = custom.file_for(self.words, custom.SUFFIX)
            if old.is_file():
                old.unlink()
                replaced = f" (replacing {old.name})"
            self.message = f"saved{replaced}: `hptui {self.name}` uses it now"
        else:
            self.message = f"saved {self.target}: install it with `hptui parser --file {self.target}`"
        custom.clear_cache()
        self.saved_text = text
        self.saved_path = self.target
        return True

    # ---- changing entries -------------------------------------------------------------

    def rows(self, tab: str | None = None) -> list[Entry]:
        tab = tab or self.tab
        entries = self.entries.get(tab, [])
        if not self.query or tab != self.tab:
            return entries
        q = self.query.lower()
        return [e for e in entries if q in self._row_text(e).lower()]

    def current(self) -> Entry | None:
        rows = self.rows()
        return rows[self.index[self.tab]] if rows and self.index[self.tab] < len(rows) else None

    def _select(self, e: Entry) -> None:
        self.query = ""
        self.index[self.tab] = self.entries[self.tab].index(e)

    def _unignore(self, e: Entry) -> None:
        names = self._names(e)
        self.ignore = [w for w in self.ignore if w not in names]

    def toggle_hide(self, e: Entry) -> None:
        noun = NOUNS[e.kind]
        if e.added:
            self.entries[e.kind].remove(e)
            self.index[self.tab] = max(0, min(self.index[self.tab], len(self.rows()) - 1))
            self.message = f"deleted the {noun} you added"
        elif self.hidden(e) and (e.fix.get("hide") or self.ignored(e)):
            self._unignore(e)
            e.fix.pop("hide", None)
            self.message = f"{noun} shown again"
        elif e.kind == "examples":
            e.fix = {}
            self.ignore.append(e.base.command)
            self.message = "example hidden"
        else:
            e.fix["hide"] = True
            self.message = f"{noun} hidden: hptui won't list it (d shows it again)"

    def revert(self, e: Entry) -> None:
        if e.added:
            self.message = f"you added this {NOUNS[e.kind]}, it isn't in the help: d deletes it"
            return
        self._unignore(e)
        e.fix = {}
        if e.split:
            self.entries["options"].remove(e)
            self.index[self.tab] = max(0, min(self.index[self.tab], len(self.rows()) - 1))
            self.message = f"{e.key} joined back into {e.base.long or e.base.short}"
        else:
            self.message = "back to what the help says"

    def split(self, e: Entry) -> None:
        extra = self._extra_spellings(e)
        if not extra:
            self.message = "nothing to split: this option has one short and one long spelling at most"
            return
        rows = self.entries["options"]
        at = rows.index(e) + 1
        while at < len(rows) and rows[at].split and rows[at].base is e.base:
            at += 1
        for flag in reversed(extra):
            rows.insert(at, Entry("options", flag, e.base, {}, split=True))
        self.message = f"split {', '.join(extra)} into {'their own entries' if len(extra) > 1 else 'its own entry'}"

    # ---- forms ---------------------------------------------------------------------------

    def open_form(self, kind: str, e: Entry | None) -> None:
        parsed = e is not None and not e.added
        hide = _bool_field("hide", "Hide", self.hidden(e) if e else False, "leave it out of hptui's list")
        if kind == "options":
            v = self.view(e) if e else Option()
            fields = [
                _text_field("long", "Long flag", v.long or "", "e.g. --output; a new spelling for this "
                            "option still finds it in the help"),
                _text_field("short", "Short flag", v.short or "", "e.g. -o"),
                _text_field("value", "Value name", v.metavar or "",
                            "what it takes, e.g. FILE or DIR; leave empty for a flag that takes no value"),
                _bool_field("optional_value", "Value optional", v.optional_value,
                            "works with or without a value, like --color[=WHEN]"),
                Field("values", "Value style", kind="choice", choices=(DEFAULT, "separate", "any"),
                      choice=(e.fix.get("values", DEFAULT) if e else DEFAULT),
                      hint=f"separate: --name VALUE · any: --name=VALUE · default: as in Settings ({self.values})"),
                _text_field("help", "Description", v.description),
            ]
        elif kind == "positionals":
            v = self.view(e) if e else Positional("")
            fields = [
                _text_field("name", "Name", v.name, "as the usage line writes it, e.g. FILE", readonly=parsed),
                _text_field("help", "Description", v.description),
                _bool_field("optional", "Optional", v.optional, "can be left out: [FILE]"),
                _bool_field("repeatable", "Repeatable", v.repeatable, "takes several words: FILE..."),
            ]
        elif kind == "subcommands":
            v = self.view(e) if e else Subcommand("")
            fields = [
                _text_field("name", "Name", v.name, "the word typed after the program, e.g. build",
                            readonly=parsed),
                _text_field("aliases", "Aliases", ", ".join(v.aliases), "other spellings, e.g. b, bld"),
                _text_field("help", "Description", v.description),
            ]
        else:
            v = self.view(e) if e else Example("")
            fields = [
                _text_field("command", "Command", v.command, f"the whole command line, e.g. {self.name} --help"),
                _text_field("help", "Description", v.description),
            ]
        if parsed and kind != "examples":
            fields.append(hide)
        form = Form(kind, e, fields)
        form.focus = next((i for i, f in enumerate(fields) if not f.readonly), 0)
        self.form = form

    def form_result(self, form: Form) -> tuple[str, dict, list[str]]:
        """(table name, the keys the file needs, problems) for what the form says."""
        e, kind = form.entry, form.kind
        new = e is None or e.added
        base = None if new else self.view(e, {})
        others = [x for x in self.entries[kind] if x is not e]
        errors: list[str] = []
        fix: dict = {}
        key = "" if e is None else e.key

        def differs(name: str, value, base_value) -> None:
            if value != base_value:
                fix[name] = value

        if kind == "options":
            long, short, value = form.get("long"), form.get("short"), form.get("value")
            for label, flag in (("Long flag", long), ("Short flag", short)):
                if flag and not _FLAG_RE.fullmatch(flag):
                    errors.append(f'{label}: "{flag}" must start with "-" and have no spaces')
            if short.startswith("--") or len(short) > 2:
                errors.append(f'Short flag: one character after "-", like -o; put "{short}" in Long flag')
            if new:
                if not (long or short):
                    errors.append("give it a long or a short flag")
                key = long or short
                if long and short:
                    fix["short"] = short
                taken = {a for x in others for a in self.view(x).aliases}
                for flag in {long, short} & taken - {""}:
                    errors.append(f"{flag} is already in the list: edit that option instead")
            else:
                for name, label, flag in (("long", "Long flag", long), ("short", "Short flag", short)):
                    if flag != (getattr(base, name) or ""):
                        if flag:
                            fix[name] = flag
                        else:
                            errors.append(f"{label}: a spelling the help has can't be removed; "
                                          "hide this option and add a new one")
            if value != ((base.metavar if base else None) or ""):
                fix["value"] = value or False
            optional = form.get("optional_value")
            differs("optional_value", optional, base.optional_value if base else False)
            if optional and not value:
                errors.append("Value optional: give the value a name first")
            if form.get("values") != DEFAULT:
                fix["values"] = form.get("values")
            differs("help", form.get("help"), base.description.strip() if base else "")
        elif kind == "positionals":
            if new:
                key = form.get("name")
                if not key:
                    errors.append("give it a name")
                elif key in {n for x in others for n in self._names(x)}:
                    errors.append(f"{key} is already in the list: edit that one instead")
            differs("help", form.get("help"), base.description.strip() if base else "")
            differs("optional", form.get("optional"), base.optional if base else False)
            differs("repeatable", form.get("repeatable"), base.repeatable if base else False)
        elif kind == "subcommands":
            if new:
                key = form.get("name")
                if not key:
                    errors.append("give it a name")
                elif not _NAME_RE.fullmatch(key):
                    errors.append("Name: one word, no spaces")
                elif key in {n for x in others for n in self._names(x)}:
                    errors.append(f"{key} is already in the list: edit that one instead")
            aliases = [a for a in re.split(r"[,\s]+", form.get("aliases")) if a]
            differs("aliases", aliases, base.aliases if base else [])
            differs("help", form.get("help"), base.description.strip() if base else "")
        else:
            command, desc = form.get("command"), form.get("help")
            if not command:
                errors.append("give the command")
            elif e is None or e.added or (command, desc) != (e.base.command, e.base.description.strip()):
                fix = {"command": command, **({"help": desc} if desc else {})}
            if command and command in {self.view(x).command for x in others}:
                errors.append("that command is already an example")
        if form.has("hide") and form.get("hide") and not (e is not None and self.ignored(e)):
            fix["hide"] = True
        return key, fix, errors

    def apply_form(self) -> bool:
        form = self.form
        key, fix, errors = self.form_result(form)
        if errors:
            self.message = errors[0]
            return False
        e = form.entry
        if e is None:
            e = Entry(form.kind, key, None, fix)
            self.entries[form.kind].append(e)
            self._select(e)
            self.message = f"added the {NOUNS[form.kind]}"
        else:
            if form.has("hide") and not form.get("hide"):
                self._unignore(e)
            e.key = key if e.added else e.key
            e.fix = fix
            self.message = "updated" if self.changed(e) else "no change from the help"
        self.form = None
        return True

    # ---- keys ---------------------------------------------------------------------------

    def handle(self, key) -> None:
        armed, self._quit_armed = self._quit_armed, False
        self.message = ""
        if key == CTRL_P and not self.searching:
            self.focus = "editor" if self.focus == "help" else "help"
            self.help_searching = False
        elif self.focus == "help":
            self._handle_help(key, armed)
        elif self.form is not None:
            self._handle_form(key)
        elif self.searching:
            self._handle_search(key)
        elif key in (CTRL_S, "w"):
            self.save()
        elif key in ("q", CTRL_C) or (key == ESC and not self.query):
            self._quit(armed)
        elif key == ESC:
            self.query = ""
        elif key in ("]", "\t", "[", keys.KEY_BTAB):
            step = 1 if key in ("]", "\t") else -1
            self.tab = TABS[(TABS.index(self.tab) + step) % len(TABS)]
            self.query = ""
        elif isinstance(key, str) and key in "123456" and len(key) == 1:
            self.tab = TABS[int(key) - 1]
            self.query = ""
        elif self.tab == "settings":
            self._handle_settings(key)
        elif self.tab == "file":
            self._handle_scroll(key)
        else:
            self._handle_list(key)

    def _quit(self, armed: bool) -> None:
        if self.dirty and not armed:
            self._quit_armed = True
            self.message = "unsaved changes: Ctrl-S saves them, q again quits without saving"
        else:
            self.done = True

    def _move(self, key, n: int, tab: str) -> bool:
        i = self.index[tab]
        if key in ("j", keys.KEY_DOWN):
            i += 1
        elif key in ("k", keys.KEY_UP):
            i -= 1
        elif key in ("g", keys.KEY_HOME):
            i = 0
        elif key in ("G", keys.KEY_END):
            i = n - 1
        elif key in (CTRL_D, keys.KEY_NPAGE):
            i += 10
        elif key in (CTRL_U, keys.KEY_PPAGE):
            i -= 10
        else:
            return False
        self.index[tab] = max(0, min(i, n - 1))
        return True

    def _handle_list(self, key) -> None:
        rows = self.rows()
        if self._move(key, len(rows), self.tab):
            return
        e = self.current()
        if key == "a":
            self.open_form(self.tab, None)
        elif key == "/":
            self.searching = True
        elif e is None:
            if key in (*ENTER_KEYS, "l", "e", "d", "x", "u", "s"):
                self.message = f"no {NOUNS[self.tab]}s here: a adds one"
        elif key in (*ENTER_KEYS, "l", "e"):
            self.open_form(self.tab, e)
        elif key in ("d", "x"):
            self.toggle_hide(e)
        elif key == "u":
            self.revert(e)
        elif key == "s":
            if self.tab == "options":
                self.split(e)

    def _handle_search(self, key) -> None:
        if key in (*ENTER_KEYS, ESC, keys.KEY_DOWN, keys.KEY_UP):
            self.searching = False
        elif key in BACKSPACE_KEYS:
            self.query = self.query[:-1]
        elif key == CTRL_W or key == CTRL_U:
            self.query = ""
        elif isinstance(key, str) and key.isprintable():
            self.query += key
        self.index[self.tab] = 0

    def settings(self) -> list[tuple[str, str, str]]:
        """(label, value, hint) rows of the Settings tab; the first two can be changed."""
        help_src = (f"kept from the file ({len(self.help.splitlines())} lines)" if self.help is not None
                    else f"`{self.name} --help`, read every time")
        stray = sorted(set(self.ignore) - {n for k in KINDS for e in self.entries[k] for n in self._names(e)})
        return [
            ("Value style", self.values, "separate: the program wants --name VALUE, never --name=VALUE or -nVALUE"),
            ("Read the help", "yes" if self.from_help else "no",
             "no: hptui lists only the entries you add here, not the ones it finds in the help"),
            ("Help text", help_src, "where the entries come from"),
            ("Saves to", str(self.target), "installed: `hptui " + self.name + "` uses it" if self.installs
             else "not the installed file: install it with hptui parser --file"),
            ("Also ignored", ", ".join(stray) or "nothing", "ignore words in the file that match no entry"),
        ]

    def _handle_settings(self, key) -> None:
        if self._move(key, len(self.settings()), "settings"):
            return
        if key in (*ENTER_KEYS, " ", "l", "h", keys.KEY_LEFT, keys.KEY_RIGHT):
            i = self.index["settings"]
            if i == 0:
                self.values = "any" if self.values == "separate" else "separate"
            elif i == 1:
                self.from_help = not self.from_help
            else:
                self.message = "this one can't be changed here"

    def _handle_scroll(self, key) -> None:
        n = len(self.to_toml().splitlines())
        if self._move(key, n, "file"):
            self.scroll["file"] = self.index["file"]

    def _handle_form(self, key) -> None:
        form = self.form
        f = form.fields[form.focus]
        if key in (ESC, CTRL_C):
            self.form = None
            self.message = "not changed"
        elif key in ENTER_KEYS:
            self.apply_form()
        elif key == CTRL_S:
            if self.apply_form():
                self.save()
        elif key in ("\t", keys.KEY_DOWN, keys.KEY_BTAB, keys.KEY_UP):
            step = 1 if key in ("\t", keys.KEY_DOWN) else -1
            form.focus = (form.focus + step) % len(form.fields)
        elif f.readonly:
            if isinstance(key, str) and key.isprintable():
                self.message = f"{f.label} comes from the help: add a new {NOUNS[form.kind]} for another one"
        elif f.kind == "bool":
            if key in (" ", "x", keys.KEY_LEFT, keys.KEY_RIGHT):
                f.on = not f.on
            elif key in ("y", "n"):
                f.on = key == "y"
        elif f.kind == "choice":
            if key in (" ", keys.KEY_RIGHT, "l", keys.KEY_LEFT, "h"):
                step = -1 if key in (keys.KEY_LEFT, "h") else 1
                f.choice = f.choices[(f.choices.index(f.choice) + step) % len(f.choices)]
        else:
            f.edit.handle(key)

    # ---- the help panel -----------------------------------------------------------------

    def _known(self) -> set[str]:
        """Flags the editor already has an entry for (or ignores on purpose)."""
        known = set(self.ignore)
        for e in self.entries["options"]:
            known |= set(self.view(e).aliases)
            if e.base is not None:
                known |= set(e.base.aliases)
        return known

    def missing_flags(self, line: str, known: set[str] | None = None) -> list[str]:
        """Flags a help line mentions that no entry has: what hptui may have missed."""
        known = self._known() if known is None else known
        found = [m.group() for m in _HELP_FLAG_RE.finditer(line)]
        return list(dict.fromkeys(f for f in found if f not in known))

    def help_line_for(self, e: Entry) -> int | None:
        """The help line an entry comes from: where it's defined, else where it's first mentioned."""
        v = self.view(e)
        if e.kind == "examples":
            return next((i for i, line in enumerate(self.help_lines) if v.command and v.command in line), None)
        if e.kind == "options":
            names = set(v.aliases) | (set(e.base.aliases) if e.base is not None else set())
        elif e.kind == "positionals":
            names = {v.name}
        else:
            names = set(v.names)
        pats = [re.compile(rf"(?<![\w-]){re.escape(n)}(?![\w-])") for n in sorted(names, key=len, reverse=True) if n]
        fallback = None
        for i, line in enumerate(self.help_lines):
            if not any(p.search(line) for p in pats):
                continue
            stripped = line.lstrip()
            if any(p.match(stripped) for p in pats):
                return i
            fallback = i if fallback is None else fallback
        return fallback

    def _follow(self) -> None:
        """Show the help line of the entry being edited or under the cursor."""
        e = self.form.entry if self.form is not None else (self.current() if self.tab in KINDS else None)
        line = self.help_line_for(e) if e is not None else None
        if line is not None and line != self._followed:
            self.help_line = line
            self.help_scroll = max(0, line - 2)
        self._followed = line

    def _help_find(self, step: int, here: bool = False) -> None:
        q = self.help_query.lower()
        n = len(self.help_lines)
        if not q or not n:
            return
        for k in range(0 if here else 1, n + 1):
            i = (self.help_line + step * k) % n
            if q in self.help_lines[i].lower():
                self.help_line = i
                return
        self.message = f"no line has {self.help_query!r}"

    def _handle_help(self, key, armed: bool) -> None:
        n = len(self.help_lines)
        if self.help_searching:
            if key in (*ENTER_KEYS, ESC):
                self.help_searching = False
            elif key in BACKSPACE_KEYS:
                self.help_query = self.help_query[:-1]
            elif key in (CTRL_U, CTRL_W):
                self.help_query = ""
            elif isinstance(key, str) and key.isprintable():
                self.help_query += key
                self._help_find(1, here=True)
            return
        moves = {"j": 1, keys.KEY_DOWN: 1, "k": -1, keys.KEY_UP: -1, CTRL_D: 10, keys.KEY_NPAGE: 10,
                 CTRL_U: -10, keys.KEY_PPAGE: -10}
        if key in moves:
            self.help_line = max(0, min(n - 1, self.help_line + moves[key]))
        elif key in ("g", keys.KEY_HOME):
            self.help_line = 0
        elif key in ("G", keys.KEY_END):
            self.help_line = max(0, n - 1)
        elif key == ESC and self.help_query:
            self.help_query = ""
        elif key in (ESC, "\t", keys.KEY_BTAB):
            self.focus = "editor"
        elif key in ("q", CTRL_C):
            self._quit(armed)
        elif key == CTRL_S:
            self.save()
        elif key == "/":
            self.help_searching, self.help_query = True, ""
        elif key in ("n", "N"):
            self._help_find(1 if key == "n" else -1)
        elif key in ("m", "M"):
            known = self._known()
            step = 1 if key == "m" else -1
            for k in range(1, n + 1):
                i = (self.help_line + step * k) % n
                if self.missing_flags(self.help_lines[i], known):
                    self.help_line = i
                    return
            self.message = "every flag the help mentions is in the list"
        elif n == 0:
            return
        elif key == "a":
            self._add_from_help()
        elif key == "y":
            self._copy_from_help()
        elif key in ENTER_KEYS:
            self._goto_entry()

    def _add_from_help(self) -> None:
        line = self.help_lines[self.help_line]
        missing = self.missing_flags(line)
        if not missing:
            self.message = "no flag on this line is missing from the list (the editor's a adds anything)"
            return
        if self.form is not None:
            self.message = "finish the open form first: Ctrl-P, then ⏎ or Esc"
            return
        opt = _parse_option_line(line.strip())
        if opt is None or not set(opt.aliases) & set(missing):
            opt = Option(long=next((f for f in missing if f.startswith("--") or len(f) > 2), None),
                         short=next((f for f in missing if not f.startswith("--") and len(f) == 2), None))
        self.tab, self.query, self.focus = "options", "", "editor"
        self.open_form("options", None)
        for name, value in (("long", opt.long), ("short", opt.short), ("value", opt.metavar),
                            ("help", " ".join(opt.description.split()))):
            next(f for f in self.form.fields if f.name == name).edit.set(value or "")
        next(f for f in self.form.fields if f.name == "optional_value").on = opt.optional_value
        self.message = "filled in from the help line: check it, then ⏎"

    def _copy_from_help(self) -> None:
        if self.form is None:
            self.message = "y copies this line into a form field: open one in the editor first"
            return
        f = self.form.fields[self.form.focus]
        if f.kind != "text" or f.readonly:
            self.message = "pick a text field in the form first (Ctrl-P, then Tab)"
            return
        line = self.help_lines[self.help_line].strip()
        opt = _parse_option_line(line)
        text = " ".join((opt.description if opt is not None and opt.description else line).split())
        f.edit.set(f"{f.edit.text.rstrip()} {text}".strip())
        self.help_line = min(len(self.help_lines) - 1, self.help_line + 1)
        self.message = f"copied into {f.label} (y again adds the next line)"

    def _goto_entry(self) -> None:
        for kind in KINDS:
            for i, e in enumerate(self.entries[kind]):
                if self.help_line_for(e) == self.help_line:
                    if self.form is not None:
                        self.message = "finish the open form first: Ctrl-P, then ⏎ or Esc"
                        return
                    self.tab, self.query, self.focus = kind, "", "editor"
                    self.index[kind] = i
                    self._followed = self.help_line
                    return
        missing = self.missing_flags(self.help_lines[self.help_line])
        self.message = f"{missing[0]} isn't in the list: a adds it" if missing else "no entry comes from this line"

    def help_info(self) -> str:
        if not self.help_lines:
            return ""
        missing = self.missing_flags(self.help_lines[self.help_line])
        if missing:
            verb = "isn't" if len(missing) == 1 else "aren't"
            return f"{', '.join(missing)} {verb} in the list · a adds it" + (" · y copies the line" if self.form else "")
        if self.form is not None:
            return "y copies this line into the form's field"
        return "⏎ goes to the entry from this line · m finds flags hptui missed"

    # ---- mouse (Textual) -----------------------------------------------------------------

    def click(self, x: int, y: int) -> None:
        for name, (y0, rows) in self._regions.items():
            if y0 <= y < y0 + rows:
                break
        else:
            return
        if name == "help":
            self.focus = "help"
            if 0 < y - y0 < rows - 1 and self.help_lines:
                self.help_line = min(len(self.help_lines) - 1, self.help_scroll + y - y0 - 1)
            return
        self.focus = "editor"
        if y == y0:
            for tab, x0, x1 in self._tab_spans:
                if x0 <= x < x1 and self.form is None:
                    self.tab, self.query = tab, ""
            return
        if self.form is None and self.tab in KINDS:
            i = self.scroll[self.tab] + y - y0 - 2  # under the border and the header row
            if 0 <= i < len(self.rows()) and y - y0 >= 2:
                self.index[self.tab] = i

    def wheel(self, y: int, step: int) -> None:
        for name, (y0, rows) in self._regions.items():
            if y0 <= y < y0 + rows:
                if name == "help":
                    self.help_line = max(0, min(len(self.help_lines) - 1, self.help_line + 3 * step))
                elif self.form is None and self.tab in KINDS:
                    self.index[self.tab] = max(0, min(len(self.rows()) - 1, self.index[self.tab] + step))
                elif self.tab == "file":
                    self.scroll["file"] = max(0, self.scroll["file"] + 3 * step)

    # ---- drawing ---------------------------------------------------------------------------

    def _row_text(self, e: Entry) -> str:
        v = self.view(e)
        if e.kind == "options":
            return f"{v.spec} {v.description}"
        if e.kind == "positionals":
            return f"{v.label or v.name} {v.description}"
        if e.kind == "subcommands":
            return f"{', '.join(v.names)} {v.description}"
        return f"{v.command} {v.description}"

    def _glyph(self, e: Entry) -> Segment:
        if self.hidden(e):
            return "✗", "op"
        if e.added:
            return "+", "check"
        if e.split:
            return "✂", "value"
        if e.fix:
            return "✎", "value"
        return " ", ""

    def _row(self, e: Entry, head_w: int, query: str = "") -> list[Segment]:
        v = self.view(e)
        hidden = self.hidden(e)
        if e.kind == "options":
            head, kind, desc = v.spec, "flag", v.description
        elif e.kind == "positionals":
            head, kind, desc = v.label or v.name, "arg", v.description
        elif e.kind == "subcommands":
            head, kind, desc = ", ".join(v.names), "program", v.description
        else:
            head, kind, desc = v.command, "string", v.description + ("" if e.base is None or e.fix else "  (from the help)")
        glyph, gkind = self._glyph(e)
        return [(f"{glyph} ", gkind), (head.ljust(head_w), "dim" if hidden else kind),
                ("  " + " ".join(desc.split()), "dim")]

    def row_info(self, e: Entry) -> str:
        noun = NOUNS[e.kind]
        if self.hidden(e):
            if e.fix.get("hide") or self.ignored(e):
                return f"hidden{' (ignore)' if self.ignored(e) else ''}: d shows it again"
            return "not listed: Settings › Read the help is off"
        if e.added:
            return f"you added this {noun} · ⏎ edits it, d deletes it"
        if e.split:
            return f"split out of {e.base.long or e.base.short} · u joins it back"
        if e.fix:
            return "changed: " + ", ".join(e.fix) + " · u goes back to what the help says"
        extra = self._extra_spellings(e)
        if extra:
            return f"{', '.join(extra)} share{'s' if len(extra) == 1 else ''} this entry · s splits it out"
        return "as hptui reads it from the help · ⏎ corrects it"

    def tab_segments(self) -> list[Segment]:
        out: list[Segment] = []
        for n, t in enumerate(TABS):
            label = TAB_TITLES[t]
            if t in KINDS:
                changed = sum(self.changed(e) for e in self.entries[t])
                label += f" {len(self.entries[t])}" + (f"·{changed}✎" if changed else "")
            if n:
                out.append((" ", ""))
            out.append((f" {n + 1} {label} ", "tab" if t == self.tab else "dim"))
        return out

    def key_hints(self) -> list[tuple[str, str]]:
        if self.focus == "help":
            if self.help_searching:
                return [("type", "search the help"), ("⏎/Esc", "done")]
            hints = [("j/k", "move"), ("/", "search"), ("n", "next"), ("m", "missed flag"), ("a", "add it")]
            hints.append(("y", "copy to field") if self.form is not None else ("⏎", "its entry"))
            return [*hints, ("^P", "editor"), ("^S", "save"), ("q", "quit")]
        if self.form is not None:
            return [("↑↓/Tab", "field"), ("Space", "toggle"), ("⏎", "apply"), ("Esc", "cancel"),
                    ("^P", "help: y copies lines"), ("^S", "apply & save")]
        if self.searching:
            return [("type", "filter"), ("⏎/Esc", "done")]
        tail = [("[ ]", "tabs"), ("^P", "help"), ("^S", "save"), ("q", "quit")]
        if self.tab == "settings":
            return [("j/k", "move"), ("⏎/Space", "change"), *tail]
        if self.tab == "file":
            return [("j/k", "scroll"), *tail]
        hints = [("⏎", "edit"), ("a", "add"), ("d", "hide"), ("u", "revert")]
        if self.tab == "options":
            hints.append(("s", "split"))
        return [*hints, ("/", "filter"), *tail]

    def render(self, w: int, h: int) -> tuple[list[list[Cell]], tuple[int, int] | None]:
        """The whole screen, `h` rows of cells `w` wide, and where the text cursor goes (None: hidden)."""
        w, h = max(w, 20), max(h, 12)
        title: list[Segment] = [(" hptui parser ", "title"), (self.name, "program"),
                                ("  →  " + (f"installed ({self.target.name})" if self.installs else str(self.target)),
                                 "dim")]
        if self.dirty:
            title.append(("  ● unsaved", "value"))
        screen: list[list[Cell]] = [_clip(title, w)]
        inner = w - 4
        if self.focus == "editor":
            self._follow()

        # the editor's size decides the split: a form gets all the rows it needs
        avail = h - 3
        if self.form is not None:
            body, cursor = self._form_lines(inner, avail)
            need = len(body) + 2
        else:
            need = max(10, avail * 3 // 5)
        top_h = max(3, avail - need)
        if avail - top_h < 6:
            top_h = max(3, avail - 6)
        bottom_h = avail - top_h
        rows_h = bottom_h - 2

        # top: the help, as the program prints it
        y0 = len(screen)
        self._regions = {"help": (y0, top_h)}
        help_body, searching = self._help_lines(top_h - 2)
        sub = self._help_subtitle(top_h - 2)
        screen += _box([(f"{self.name} --help", "section" if self.focus == "help" else "label"),
                        ("  as the program prints it", "dim")], sub, help_body, w, top_h, self.focus == "help")
        help_cursor = (y0 + top_h - 1, w - 4) if searching else None  # the space after the query

        # bottom: the editor
        if self.form is None:
            if self.tab == "settings":
                body, cursor = self._settings_lines(), None
            elif self.tab == "file":
                body, cursor = self._file_lines(rows_h), None
            else:
                body, cursor = self._list_lines(inner, rows_h)
        y0 = len(screen)
        self._regions["editor"] = (y0, bottom_h)
        tabs = self.tab_segments()
        self._tab_spans, x = [], 3  # after "╭─ "
        for text, _ in tabs:
            if text != " ":
                self._tab_spans.append((TABS[len(self._tab_spans)], x, x + len(text)))
            x += len(text)
        editor_sub: list[Segment] = [("^P ↑ the help", "dim")] if self.focus == "editor" else \
            [("^P ↓ the editor", "dim")]
        screen += _box(tabs, editor_sub, body, w, bottom_h, self.focus == "editor")
        if self.focus == "help":
            cursor = help_cursor
        elif cursor is not None:
            cursor = (y0 + 1 + cursor[0], 2 + cursor[1])

        status = self.message
        if not status:
            if self.focus == "help":
                status = self.help_info()
            elif self.form is None and self.tab in KINDS and self.current() is not None:
                status = self.row_info(self.current())
        screen.append(_clip([(" " + status, "accent" if self.message else "dim")], w))
        keybar: list[Segment] = [(" ", "")]
        for n, (k, desc) in enumerate(self.key_hints()):
            if n:
                keybar.append((" · ", "dim"))
            keybar += [(k, "key"), (f" {desc}", "dim")]
        screen.append(_clip(keybar, w))
        return screen[:h], cursor

    def _help_subtitle(self, rows: int) -> list[Segment]:
        if self.help_searching or self.help_query:
            return [(f"/{self.help_query}" + (" " if self.help_searching else ""), "accent")]
        n = len(self.help_lines)
        if n <= rows:
            return [("m: next flag hptui missed", "dim")]
        last = min(n, self.help_scroll + rows)
        return [(f"lines {self.help_scroll + 1}-{last} of {n} · m: next flag hptui missed", "dim")]

    def _help_lines(self, rows: int) -> tuple[list[Line], bool]:
        if not self.help_lines:
            return [([(f"`{self.name} --help` printed nothing", "dim")], False)], self.help_searching
        n = len(self.help_lines)
        self.help_line = max(0, min(self.help_line, n - 1))
        if self.help_line < self.help_scroll:
            self.help_scroll = self.help_line
        elif self.help_line >= self.help_scroll + rows:
            self.help_scroll = self.help_line - rows + 1
        self.help_scroll = max(0, min(self.help_scroll, n - rows))
        known = self._known()
        q = self.help_query.lower()
        shown = self.focus == "help" or self._followed == self.help_line
        out: list[Line] = []
        for i in range(self.help_scroll, min(n, self.help_scroll + rows)):
            line = self.help_lines[i]
            kinds = [""] * len(line)
            missed = False
            for m in _HELP_FLAG_RE.finditer(line):
                kind = "flag" if m.group() in known else "op"
                missed = missed or kind == "op"
                kinds[m.start():m.end()] = [kind] * (m.end() - m.start())
            if q:
                at = line.lower().find(q)
                while at >= 0:
                    kinds[at:at + len(q)] = ["match"] * len(q)
                    at = line.lower().find(q, at + len(q))
            out.append(([("? " if missed else "  ", "value"), *runs(line, kinds)], shown and i == self.help_line))
        return out, self.help_searching

    def _list_lines(self, w: int, avail: int) -> tuple[list[Line], tuple[int, int] | None]:
        rows = self.rows()
        entries = self.entries[self.tab]
        changed = sum(self.changed(e) for e in entries)
        header: list[Segment] = [(TAB_TITLES[self.tab], "section"),
                                 (f"  {len(entries)} from the help and this file · {changed} changed", "dim")]
        cursor = None
        if self.searching or self.query:
            header.append((f"   /{self.query}", "accent"))
            if self.searching:
                cursor = (0, sum(len(t) for t, _ in header))
        elif not self.help_found and self.tab == "options":
            header.append(("   (the help printed nothing)", "op"))
        out: list[Line] = [(header, False)]
        if not rows:
            msg = "nothing matches the filter" if self.query else \
                f"hptui found no {NOUNS[self.tab]}s in the help: press a to add one"
            out.append(([("  " + msg, "dim")], False))
            return out, cursor
        list_h = max(1, avail - 1)
        i = self.index[self.tab] = min(self.index[self.tab], len(rows) - 1)
        scroll = self.scroll[self.tab]
        scroll = min(max(scroll, i - list_h + 1), i)
        scroll = max(0, min(scroll, len(rows) - list_h))
        self.scroll[self.tab] = scroll
        head_w = min(max(16, w // 3), max(len(self._row(e, 0)[1][0]) for e in rows))
        for n in range(scroll, min(len(rows), scroll + list_h)):
            out.append((self._row(rows[n], head_w, self.query), n == i and not self.searching))
        return out, cursor

    def _settings_lines(self) -> list[Line]:
        out: list[Line] = [([("Settings", "section"), ("  for the whole file", "dim")], False), ([], False)]
        rows = self.settings()
        self.index["settings"] = min(self.index["settings"], len(rows) - 1)
        for n, (label, value, hint) in enumerate(rows):
            focused = n == self.index["settings"]
            out.append(([("  " + label.ljust(16), "label"), (value, "value" if n < 2 else "dim")], focused))
        out.append(([], False))
        out.append(([("  " + rows[self.index["settings"]][2], "dim")], False))
        return out

    def _file_lines(self, avail: int) -> list[Line]:
        text = self.to_toml().splitlines()
        self.scroll["file"] = max(0, min(self.scroll["file"], len(text) - avail + 1))
        out: list[Line] = [([("File", "section"), (f"  what Ctrl-S writes to {self.target}", "dim")], False)]
        for line in text[self.scroll["file"]:self.scroll["file"] + avail - 1]:
            out.append((_toml_segments(line), False))
        return out

    def _form_lines(self, w: int, avail: int) -> tuple[list[Line], tuple[int, int] | None]:
        form = self.form
        noun = NOUNS[form.kind]
        e = form.entry
        heading = f"New {noun}" if e is None else f"Edit {noun} " + (e.key if e.kind != "examples" else "")
        out: list[Line] = [([(heading, "section"),
                             ("  fill in what it should be; the file gets only what differs from the help", "dim")],
                            False), ([], False)]
        label_w = max(len(f.label) for f in form.fields) + 2
        cursor = None
        for n, f in enumerate(form.fields):
            focused = n == form.focus
            segs: list[Segment] = [("▸ " if focused else "  ", "accent"),
                                   (f.label.ljust(label_w), "accent" if focused else "label")]
            x = sum(len(t) for t, _ in segs)
            if f.kind == "bool":
                segs.append(("[x] yes" if f.on else "[ ] no", "check" if f.on else "uncheck"))
            elif f.kind == "choice":
                segs.append((f"‹ {f.choice} ›", "value"))
            else:
                if focused:
                    text, col = f.edit.visible(max(1, w - x - 1))
                else:
                    text, col = f.edit.text[:max(1, w - x - 1)], 0
                if f.readonly:
                    segs.append((text, "dim"))
                elif text or focused:
                    segs.append((text, "value"))
                if focused and not f.readonly:
                    cursor = (len(out), x + col)
            out.append((segs, False))
        hint = form.fields[form.focus].hint
        out += [([("  " + hint, "dim")] if hint else [], False), ([], False)]

        key, fix, errors = self.form_result(form)
        new = e is None or e.added
        preview = Entry(form.kind, key or "?", None if new else e.base, fix, split=bool(e and e.split))
        row = self._row(preview, 0)
        out.append(([("Preview", "section")], False))
        out.append(([("  hptui lists  ", "label"), *row[1:]], False))
        table = self._entry_toml(form.kind, preview.key, fix, preview)
        if table:
            out.append(([("  in the file  ", "label"), *_toml_segments(table[0])], False))
            out += [([("               ", ""), *_toml_segments(t)], False) for t in table[1:]]
        else:
            out.append(([("  in the file  ", "label"), ("nothing: same as the help", "dim")], False))
        out += [([("  ✗ " + err, "op")], False) for err in errors]
        return out, cursor if self.focus == "editor" else None

    def _entry_toml(self, kind: str, key: str, fix: dict, e: Entry) -> list[str]:
        if kind == "examples":
            if not fix:
                return []
            return ["[[examples]]", *(f"{k} = {_toml_value(v)}" for k, v in fix.items())]
        if not (fix or e.added or e.split):
            return []
        return [f"[{kind}.{_q(key)}]", *(f"{k} = {_toml_value(v)}" for k, v in fix.items())]


def _clip(segments: list[Segment], width: int, highlight: bool = False, pad: bool = True) -> list[Cell]:
    """Segments cut to `width` columns (and padded out to it)."""
    out: list[Cell] = []
    used = 0
    for text, kind in segments:
        if used >= width:
            break
        text = text[:width - used]
        if text:
            out.append((text, kind, highlight))
            used += len(text)
    if pad and used < width:
        out.append((" " * (width - used), "", highlight))
    return out


def _box(title: list[Segment], subtitle: list[Segment], body: list[Line], w: int, h: int,
         focused: bool) -> list[list[Cell]]:
    """A panel with a rounded border: `title` on its top edge, `subtitle` on the bottom one."""
    frame = "frame" if focused else "frame_dim"
    inner = w - 4
    head = _clip([(" ", ""), *title, (" ", "")], w - 4, pad=False)
    used = sum(len(c[0]) for c in head)
    rows = [[("╭─", frame, False), *head, ("─" * (w - 3 - used) + "╮", frame, False)]]
    for i in range(h - 2):
        segments, highlight = body[i] if i < len(body) else ([], False)
        rows.append([("│ ", frame, False), *_clip(segments, inner, highlight), (" │", frame, False)])
    foot = _clip([(" ", ""), *subtitle, (" ", "")], w - 4, pad=False) if subtitle else []
    used = sum(len(c[0]) for c in foot)
    rows.append([("╰" + "─" * (w - 3 - used), frame, False), *foot, ("─╯", frame, False)])
    return rows[:h]


def _toml_segments(line: str) -> list[Segment]:
    if line.startswith("#"):
        return [(line, "dim")]
    if line.startswith("["):
        return [(line, "section")]
    key, eq, value = line.partition(" = ")
    if not eq:
        return [(line, "string")]
    return [(key, "label"), (eq, "punct"), (value, "string" if value[:1] in "\"'[" else "value")]
