"""`hptui parser --edit`: the TUI that writes .toml parser files, driven by keys."""

from pathlib import Path

from hptui import custom, keys, overrides
from hptui.parser_editor import Editor
from hptui.session import CTRL_S, ESC

DATA = Path(__file__).resolve().parent / "data"
PARSERS = Path(__file__).resolve().parent.parent / "parsers"
KIGIT_HELP = (DATA / "kigit-help.txt").read_text()


def press(ed, *presses):
    for p in presses:
        if isinstance(p, str) and len(p) > 1 and p not in (ESC,):
            for ch in p:
                ed.handle(ch)
        else:
            ed.handle(p)


def clear(ed):
    """Empty the focused text field."""
    press(ed, keys.KEY_END, "\x15")


def fresh(tmp_path, help_text=KIGIT_HELP, words=("kigit",)):
    return Editor(list(words), help_text, None, tmp_path / "kigit.toml")


def go_to(ed, tab, key):
    ed.tab = tab
    ed.index[tab] = next(i for i, e in enumerate(ed.rows()) if e.key == key)


def result(ed, help_text=KIGIT_HELP):
    ov, _ = overrides.parse_file(ed.to_toml())
    ov.words = ed.words
    return custom.parse_overrides(ov, help_text)


def test_the_kigit_file_survives_a_round_trip(tmp_path):
    ov = custom.load_file(PARSERS / "kigit.toml")
    ed = Editor(ov.words, KIGIT_HELP, ov, tmp_path / "kigit.toml")
    assert result(ed) == custom.parse_overrides(ov, KIGIT_HELP)
    assert not ed.dirty
    rows = {e.key: e for e in ed.entries["options"]}
    assert rows["--until"].split and rows["--files"].fix["short"] == "-f"
    assert ed.hidden(rows["--help"]) and ed.hidden(rows["--version"])


def test_correcting_an_option_writes_only_what_differs(tmp_path):
    ed = fresh(tmp_path)
    go_to(ed, "options", "--output")
    press(ed, "\r")
    assert ed.form.get("long") == "--output" and ed.form.get("short") == "-o"
    press(ed, "\t", "\t")  # to Value name
    clear(ed)
    press(ed, "PATH", "\t", "\t", " ")  # Value style: separate
    press(ed, "\r")
    e = ed.current()
    assert ed.form is None and e.fix == {"value": "PATH", "values": "separate"}
    assert '[options."--output"]\nvalue = "PATH"\nvalues = "separate"' in ed.to_toml()
    out = {o.key: o for o in result(ed)[0]}["--output"]
    assert (out.metavar, out.separate_value, out.spec) == ("PATH", True, "-o, --output PATH")


def test_a_form_left_unchanged_writes_nothing(tmp_path):
    ed = fresh(tmp_path)
    go_to(ed, "options", "--output")
    press(ed, "\r", "\r")
    assert ed.current().fix == {} and not ed.dirty


def test_splitting_lumped_spellings(tmp_path):
    ed = fresh(tmp_path)
    go_to(ed, "options", "--since")
    assert "--until" in ed.row_info(ed.current())
    press(ed, "s")
    keys_ = [e.key for e in ed.entries["options"]]
    assert keys_.index("--until") == keys_.index("--since") + 1
    press(ed, "j", "\r", "\t", "\t")
    clear(ed)
    press(ed, "DATE", "\r")
    by_key = {o.key: o for o in result(ed)[0]}
    assert by_key["--since"].aliases == ["--since"]
    assert (by_key["--until"].aliases, by_key["--until"].metavar) == (["--until"], "DATE")
    press(ed, "u")  # joined back
    assert "--until" not in [e.key for e in ed.entries["options"]]


def test_adding_hiding_and_reverting(tmp_path):
    ed = fresh(tmp_path)
    press(ed, "2", "a", "REVISION", "\t", "OLD..NEW or REV", "\t", " ", "\r")
    press(ed, "3", "a", "gui", "\t", "g", "\t", "the desktop app", "\r")
    go_to(ed, "options", "--help")
    press(ed, "d")
    options, subs, _, positionals = result(ed)
    assert "--help" not in {o.key for o in options}
    rev = next(p for p in positionals if p.name == "REVISION")
    assert (rev.optional, rev.description, rev.label) == (True, "OLD..NEW or REV", "[REVISION]")
    gui = next(s for s in subs if s.name == "gui")
    assert (gui.aliases, gui.description) == (["g"], "the desktop app")
    press(ed, "d")  # shown again
    assert "--help" in {o.key for o in result(ed)[0]}
    press(ed, "3")
    ed.index["subcommands"] = next(i for i, e in enumerate(ed.rows()) if e.key == "gui")
    press(ed, "d")  # an added one is deleted
    assert "gui" not in {s.name for s in result(ed)[1]}


def test_mistakes_are_caught_in_the_form(tmp_path):
    ed = fresh(tmp_path)
    press(ed, "1", "a", "\r")
    assert ed.form is not None and "flag" in ed.message
    press(ed, "output", "\r")
    assert ed.form is not None and 'must start with "-"' in ed.message
    clear(ed)
    press(ed, "--output", "\r")
    assert ed.form is not None and "already in the list" in ed.message
    clear(ed)
    press(ed, "--color", "\t", "-cc", "\r")
    assert ed.form is not None and "one character" in ed.message
    press(ed, keys.KEY_BACKSPACE, "\t", "WHEN", "\t", " ", "\r")
    assert ed.form is None
    color = {o.key: o for o in result(ed)[0]}["--color"]
    assert (color.short, color.metavar, color.optional_value) == ("-c", "WHEN", True)


def test_a_help_example_with_a_new_command_replaces_the_old_one(tmp_path):
    ed = fresh(tmp_path)
    press(ed, "4")
    old = ed.current().base.command
    press(ed, "\r")
    clear(ed)
    press(ed, "kigit HEAD~1..HEAD", "\t", "the last commit", "\r")
    examples = [e.command for e in result(ed)[2]]
    assert examples[0] == "kigit HEAD~1..HEAD" and old not in examples


def test_settings_and_saving(tmp_path, isolated_parsers):
    help_text = KIGIT_HELP
    target = custom.file_for(["kigit"], custom.TOML)
    marker = custom.file_for(["kigit"], custom.SUFFIX)
    marker.parent.mkdir(parents=True)
    marker.write_text("usage: kigit\n")
    ed = Editor(["kigit"], help_text, None, target)
    assert ed.installs
    press(ed, "5", "\r")  # Value style: separate
    assert ed.values == "separate" and ed.dirty
    press(ed, "q")
    assert not ed.done and "unsaved" in ed.message
    press(ed, CTRL_S)
    assert target.is_file() and not marker.exists() and not ed.dirty
    spec = custom.load(["kigit"])
    assert isinstance(spec, custom.Overrides) and spec.values == "separate"
    press(ed, "q")
    assert ed.done


def test_quitting_twice_drops_changes(tmp_path):
    ed = fresh(tmp_path)
    press(ed, "5", "\r", "q", "q")
    assert ed.done and not (tmp_path / "kigit.toml").exists()


def screen(ed, w=100, h=30):
    rows, cursor = ed.render(w, h)
    return ["".join(c[0] for c in row) for row in rows], cursor


def test_filter_and_render(tmp_path):
    ed = fresh(tmp_path)
    press(ed, "/", "--silk", "\r")
    assert [e.key for e in ed.rows()] == ["--silkscreen"]
    text, cursor = screen(ed, 80, 20)
    assert len(text) == 20 and all(len(t) == 80 for t in text)
    assert any("--silkscreen" in t for t in text)
    press(ed, "\r")
    text, cursor = screen(ed, 80, 40)
    assert cursor is not None and any("Preview" in t for t in text)
    press(ed, ESC, ESC)  # close the form, then clear the filter
    assert ed.query == "" and not ed.done


def test_two_bordered_panels_the_help_above_the_editor(tmp_path):
    ed = fresh(tmp_path)
    text, _ = screen(ed)
    assert len(text) == 30 and all(len(t) == 100 for t in text)
    tops = [i for i, t in enumerate(text) if t.startswith("╭─")]
    bottoms = [i for i, t in enumerate(text) if t.startswith("╰")]
    assert len(tops) == 2 and len(bottoms) == 2 and tops[0] < bottoms[0] < tops[1] < bottoms[1]
    assert "kigit --help" in text[tops[0]] and "1 Options" in text[tops[1]]
    assert all(t.startswith("│ ") and t.endswith(" │") for t in text[tops[0] + 1:bottoms[0]])
    help_rows = "\n".join(text[tops[0] + 1:bottoms[0]])
    assert ed.help_lines[ed.help_scroll].strip() in help_rows  # the help exactly as printed
    assert "--files" in ed.help_lines[ed.help_line]  # ...scrolled to the entry under the cursor


def test_the_help_follows_the_entry_under_the_cursor(tmp_path):
    ed = fresh(tmp_path)
    go_to(ed, "options", "--silkscreen")
    screen(ed)
    assert ed.help_lines[ed.help_line].lstrip().startswith("--silkscreen")
    press(ed, "\x10")  # Ctrl-P: into the help panel
    assert ed.focus == "help" and screen(ed)[1] is None
    press(ed, "/")
    text, cursor = screen(ed)
    assert cursor is not None and text[cursor[0]][cursor[1]] == " " and text[cursor[0]][cursor[1] - 1] == "/"
    press(ed, ESC)
    press(ed, "g", "/", "--no-open", "\r", "\r")  # Enter: to the entry that line gives
    assert ed.focus == "editor" and ed.current().key == "--no-open"


MISSED_HELP = """usage: mytool [options]

options:
  -o, --out DIR   where to put it
  --color[=WHEN]  colourise
More flags, in a table hptui can't read:
  | --frobnicate N | frob N times, |
  |                | then stop.   |
"""


def test_flags_hptui_missed_are_marked_and_can_be_added(tmp_path):
    ed = Editor(["mytool"], MISSED_HELP, None, tmp_path / "mytool.toml")
    line = next(i for i, l in enumerate(ed.help_lines) if "--frobnicate" in l)
    assert ed.missing_flags(ed.help_lines[line]) == ["--frobnicate"]
    text, _ = screen(ed)
    assert any(t.startswith("│ ? ") and "--frobnicate" in t for t in text)
    press(ed, "\x10", "g", "m")
    assert ed.help_line == line and "--frobnicate isn't in the list" in ed.help_info()
    press(ed, "a")
    assert ed.focus == "editor" and ed.form is not None and ed.form.get("long") == "--frobnicate"
    press(ed, "\t", "\t")
    press(ed, "N", "\t", "\t", "\t")  # Description
    press(ed, "\x10", "y")  # copy the help line's text into it
    assert "frob N times" in ed.form.get("help") and ed.help_line == line + 1
    press(ed, "\x10", "\r")
    frob = {o.key: o for o in result(ed, MISSED_HELP)[0]}["--frobnicate"]
    assert frob.metavar == "N" and "frob N times" in frob.description
    assert not ed.missing_flags(ed.help_lines[line])


def test_mouse_clicks_pick_the_panel_row_and_tab(tmp_path):
    ed = fresh(tmp_path)
    text, _ = screen(ed)
    help_top, editor_top = [i for i, t in enumerate(text) if t.startswith("╭─")]
    ed.click(10, help_top + 2)
    assert ed.focus == "help" and ed.help_line == ed.help_scroll + 1
    ed.click(10, editor_top + 3)
    assert ed.focus == "editor" and ed.index["options"] == ed.scroll["options"] + 1
    x = text[editor_top].index("3 Subcommands")
    ed.click(x, editor_top)
    assert ed.tab == "subcommands"
