"""Tests for the pure parts of clichess: parsing, panel, rendering, storage."""

import chess
import pytest

import clichess as m


# ───────────────────────────── text helpers ─────────────────────────────

def test_clean_replaces_lone_surrogates():
    assert m.clean("abc") == "abc"
    assert m.clean("a\ud800b") == "a?b"
    assert m.clean("西西里") == "西西里"


def test_shorten_keeps_short_text():
    assert m.shorten("hello", 40) == "hello"


def test_shorten_cuts_at_sentence_boundary():
    text = "First sentence. Second one runs on and on and on and on and on."
    out = m.shorten(text, 40)
    assert out.endswith(".")
    assert len(out) <= 42


def test_shorten_hard_cut_has_ellipsis():
    out = m.shorten("x" * 500, 50)
    assert out.endswith(" ...")
    assert len(out) <= 54


# ───────────────────────────── move parsing ─────────────────────────────

def test_try_move_accepts_san_uci_and_noise():
    b = chess.Board()
    assert m.try_move("e4", b) == chess.Move.from_uci("e2e4")
    assert m.try_move("`e2e4`", b) == chess.Move.from_uci("e2e4")
    assert m.try_move("Nf3", b) == chess.Move.from_uci("g1f3")
    assert m.try_move("Qd8", b) is None


def test_parse_human_move_variants():
    b = chess.Board()
    assert m.parse_human_move(b, "e4") == chess.Move.from_uci("e2e4")
    assert m.parse_human_move(b, "e2-e4") == chess.Move.from_uci("e2e4")
    assert m.parse_human_move(b, "e2e4") == chess.Move.from_uci("e2e4")
    assert m.parse_human_move(b, "0-0") is None  # not legal yet
    b2 = chess.Board("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1")
    assert m.parse_human_move(b2, "O-O") == chess.Move.from_uci("e1g1")


def test_parse_candidates_dedupes_and_filters():
    b = chess.Board()
    reply = "\n".join([
        "SAY: come and get it",
        "MOVE: Nf3",
        "MOVE: e4",
        "MOVE: Nf3",
        "MOVE: Qh5",
        "MOVE: d4",
    ])
    moves = m.parse_candidates(reply, b, 4)
    assert moves == [chess.Move.from_uci("g1f3"), chess.Move.from_uci("e2e4"), chess.Move.from_uci("d2d4")]


def test_parse_candidates_respects_limit():
    b = chess.Board()
    reply = "\n".join(f"MOVE: {b.san(mv)}" for mv in list(b.legal_moves)[:6])
    assert len(m.parse_candidates(reply, b, 3)) == 3


def test_parse_candidates_falls_back_to_any_legal_move():
    b = chess.Board()
    assert m.parse_candidates("I think Nf3 looks fine.", b, 4) == [chess.Move.from_uci("g1f3")]


def test_parse_say_reads_one_line():
    assert m.parse_say("SAY: your centre is a rumour\nMOVE: e4") == "your centre is a rumour"
    assert m.parse_say("MOVE: e4") == ""


# ───────────────────────────── the side panel ─────────────────────────────

def test_move_score_white_and_black():
    # evals[i] = white's score after i half-moves
    evals = [40, 52, 52, 40]
    assert m._move_score(evals, 1) == "+0.12 good"     # white gained
    assert m._move_score(evals, 2) == "+0.00 good"     # black held
    assert m._move_score(evals, 3) == "-0.12 inacc"    # white lost


def test_move_score_mate_and_missing():
    assert m._move_score([0, 30000], 1) == "mate"
    assert m._move_score([0, None], 1) == ""
    assert m._move_score([0], 5) == ""


def test_panel_without_engine():
    rows = m.side_panel(chess.Board(), [None], [], on=False)
    assert rows[0].startswith("eval    n/a")


def test_panel_shows_both_last_moves():
    b = chess.Board()
    for san in ("e4", "e5"):
        b.push_san(san)
    rows = m.side_panel(b, [40, 52, 50], ["e4", "e5"], on=False)
    idx = next(i for i, row in enumerate(rows) if row.startswith("move"))
    moves = [row.strip() for row in rows[:idx] if row.strip()][-2:]
    # the rows carry the moves only; colour tells you whose move it was
    assert moves[0].startswith("e4") and moves[1].startswith("e5")


def test_panel_labels_are_coloured_like_the_pieces():
    b = chess.Board()
    b.push_san("e4")
    b.push_san("e5")
    coloured = m.side_panel(b, [40, 52, 50], ["e4", "e5"], on=True)
    joined = "".join(coloured)
    assert m.C.WHITE in joined and m.C.BLACK in joined


# ───────────────────────────── rendering ─────────────────────────────

def test_render_hides_coordinates():
    b = chess.Board()
    with_coords = m.render(b, m.Cfg(color=False), chess.WHITE)
    without = m.render(b, m.Cfg(color=False, coords=False), chess.WHITE)
    assert "a b c d e f g h" in with_coords
    assert "a b c d e f g h" not in without
    assert "8  R N B Q K B N R" in with_coords
    assert not without.splitlines()[0].startswith("8")


def test_render_flips_for_black():
    top = m.render(chess.Board(), m.Cfg(color=False), chess.BLACK).splitlines()[0]
    assert top.startswith("1 ") or top.startswith("1")


def test_compose_keeps_columns_aligned():
    board = m.render(chess.Board(), m.Cfg(color=False), chess.WHITE)
    panel = m.side_panel(chess.Board(), [40], [], on=False)
    out = m.compose(board, panel, "hello there", False, "DeepSeek")
    assert "DeepSeek: hello there" in out
    assert "a b c d e f g h" in out


def test_compose_without_panel_or_say():
    board = m.render(chess.Board(), m.Cfg(color=False), chess.WHITE)
    out = m.compose(board, [], "", False)
    assert "|" not in out


# ───────────────────────────── opponents ─────────────────────────────

@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "OPP_DIR", tmp_path / "opponents")
    monkeypatch.setattr(m, "STATE_DIR", tmp_path / "state")
    return tmp_path


def test_save_load_delete(store):
    a = m.Opponent(name="Alpha", model="m1")
    b = m.Opponent(name="Beta", model="m2")
    m.save_opponent(a)
    m.save_opponent(b)
    assert [o.name for o in m.load_opponents()] == ["Alpha", "Beta"]
    m.delete_opponent(a)
    assert [o.name for o in m.load_opponents()] == ["Beta"]


def test_find_saved_by_number_and_name(store):
    for name in ("Alpha", "Beta", "Gamma"):
        m.save_opponent(m.Opponent(name=name))
    assert m.find_saved("1").name == "Alpha"
    assert m.find_saved("3").name == "Gamma"
    assert m.find_saved("Beta").name == "Beta"
    assert m.find_saved("0") is None
    assert m.find_saved("9") is None


def test_numbers_renumber_after_delete(store):
    for name in ("A", "B", "C"):
        m.save_opponent(m.Opponent(name=name))
    m.delete_opponent(m.find_saved("2"))
    assert [o.name for o in m.load_opponents()] == ["A", "C"]
    assert m.find_saved("2").name == "C"


def test_settings_roundtrip(store):
    cfg = m.Cfg(coords=False, show_say=False, show_panel=True)
    m.save_settings(cfg)
    loaded = m.load_settings()
    assert loaded == {"coords": False, "say": False, "eval": True}


def test_save_state_and_resume(store):
    b = chess.Board()
    b.push_san("e4")
    m.save_state(b, ["e4"], chess.WHITE, "Alpha", "an Italian", None)
    state = m.load_state()
    assert state["fen"] == b.fen()
    assert state["history"] == ["e4"]
    assert state["opponent"] == "Alpha"
    assert state["plan"] == "an Italian"
