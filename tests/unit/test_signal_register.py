"""Pooling every lane's ideas: the bar must never drop by accident."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from trading_ai.research.signals import Idea, pool, read_register
from trading_ai.research.signals.register import RegisterError

HEAD = ("| # | Idea, in one line | Expected direction | Data | Lag used | Variants run "
        "| p (random dates) | Result |\n|---|---|---|---|---|---|---|---|\n")


def row(id_: str, p: str, variants: str = "1", idea: str = "an idea") -> str:
    return f"| {id_} | {idea} | plus | prices | next open | {variants} | {p} | done |\n"


def ideas(*ps: float | None) -> list[Idea]:
    return [Idea("lane", str(i), "", 1, p, "") for i, p in enumerate(ps)]


def test_benjamini_hochberg_worked_example():
    # Bars at 10% with five ideas: 0.02, 0.04, 0.06, 0.08, 0.10. The third misses its own bar,
    # but the fourth clears, which carries the third with it.
    out = pool(ideas(0.01, 0.03, 0.07, 0.075, 0.5))
    assert [i.p for i in out.cleared] == [0.01, 0.03, 0.07, 0.075]
    assert out.bar(1) == pytest.approx(0.02)


def test_unfinished_ideas_keep_the_bar_high():
    assert len(pool(ideas(0.04, 0.9)).cleared) == 1
    out = pool(ideas(0.04, 0.9, None, None))
    assert out.cleared == () and out.finished == 2


def test_reads_every_lane_and_skips_the_readme(tmp_path: Path):
    (tmp_path / "README.md").write_text(HEAD + row("X", "0.5"), encoding="utf-8")
    (tmp_path / "one.md").write_text(
        "# One\n\n" + HEAD + row("A1", "0.95 (best 0.47 x 2)", "2") + row("A2", "")
        + "\nNotes\n\n" + HEAD + row("E1", "below 0.001", "1 (2 for A1)"), encoding="utf-8")
    (tmp_path / "two.md").write_text(HEAD + row("A1", "1.00", idea=r"a \| b"), encoding="utf-8")
    got = {i.name: i for i in read_register(tmp_path)}
    assert {k: v.p for k, v in got.items()} == {
        "one/A1": 0.95, "one/A2": None, "one/E1": 0.001, "two/A1": 1.0}
    assert got["one/A1"].variants == 2 and got["two/A1"].text == "a | b"


@pytest.mark.parametrize("p", ["0", "1.5", "14%", "0.14%", "> 0.35", "soon"])
def test_a_p_that_cannot_be_read_stops_everything(tmp_path: Path, p: str):
    (tmp_path / "one.md").write_text(HEAD + row("A1", p), encoding="utf-8")
    with pytest.raises(RegisterError, match="one.md:3"):
        read_register(tmp_path)


def test_broken_tables_stop_everything(tmp_path: Path):
    lane = tmp_path / "one.md"
    for text, why in ((HEAD + "| A1 | too short | 0.5 |\n", "expected 8"),
                      ("no table here", "no table"),
                      (HEAD + row("A1", "0.5") + row("A1", "0.6"), "listed twice"),
                      (HEAD + row("A1", "0.5", "one"), "variants"),
                      (HEAD.replace("p (random dates)", "chance"), "expected one 'p ('")):
        lane.write_text(text, encoding="utf-8")
        with pytest.raises(RegisterError, match=why.replace("(", r"\(")):
            read_register(tmp_path)
    lane.unlink()
    with pytest.raises(RegisterError, match="no register files"):
        read_register(tmp_path)


def test_rows_cut_off_from_their_table_are_never_dropped(tmp_path: Path):
    lane = tmp_path / "one.md"
    for text in (HEAD + row("A1", "0.04") + "\n" + row("A2", "0.9") + row("A3", "0.9"),
                 HEAD + row("A1", "0.04") + row("A2", "0.9").lstrip("| "),
                 "| lane | notes |\n|---|---|\n" + HEAD + row("A1", "0.04")):
        lane.write_text(text, encoding="utf-8")
        with pytest.raises(RegisterError, match="one.md:"):
            read_register(tmp_path)


def test_the_command(tmp_path: Path, capsys):
    path = Path(__file__).resolve().parents[2] / "scripts" / "signal_luck.py"
    spec = importlib.util.spec_from_file_location("signal_luck", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / "one.md").write_text(HEAD + row("A1", "0.001") + row("A2", ""), encoding="utf-8")
    assert module.main(["--register", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "2 ideas (2 settings), 1 finished, 1 waiting" in out and "Clears the luck rule: one/A1" in out
    assert module.main(["--register", str(tmp_path / "none")]) == 2
