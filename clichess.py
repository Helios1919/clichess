#!/usr/bin/env python3
"""clichess — play chess against any LLM, in your terminal.

First run walks you through creating an "AI opponent" (model, endpoint, key) and
stores it locally. Each game then starts with a brief: you say what kind of game
you want, the model agrees on a plan, and that plan goes into the system prompt
for the whole game.

Only dependency: python-chess. Stockfish is optional, used for the eval score.
"""

from __future__ import annotations

import argparse
import colorsys
import getpass
import json
import os
import random
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path

import chess
import chess.pgn

# A terminal may hand us bytes in a locale that is not UTF-8; read them as UTF-8
# anyway instead of turning them into lone surrogates.
for _stream in (sys.stdin, sys.stdout):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# ─────────────────────────── paths and constants ───────────────────────────

try:
    from importlib.metadata import version as _pkg_version
    __version__ = _pkg_version("clichess-cli")
except Exception:
    __version__ = "0.9.0"

STATE_DIR = Path(os.environ.get("CLICHESS_STATE_DIR", Path.home() / ".local/state/clichess"))
OPP_DIR = Path(os.environ.get("CLICHESS_OPPONENTS_DIR", Path.home() / ".config/clichess/opponents"))

DEPTH = 15          # eval depth
CANDIDATES = 5      # moves to ask the model for each turn
FLAIR = 0.8         # pawns a candidate may lose before it is dropped
EFFORT = None       # "low" halves the wait on reasoning models

DEFAULT_BASE = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"
@dataclass
class Cfg:
    base_url: str = DEFAULT_BASE
    model: str = DEFAULT_MODEL
    api_key: str = ""
    timeout: float = 180.0
    retries: int = 3
    temperature: float = 0.4
    color: bool = True
    coords: bool = True    # a-h / 1-8 around the board
    show_say: bool = True  # the opponent's commentary column
    show_panel: bool = True  # eval / last / move
    debug: bool = False
    max_tokens: int = 2000

    def endpoint(self) -> str:
        b = self.base_url.rstrip("/")
        if b.endswith("/chat/completions"):
            return b
        if b.endswith("/v1"):
            return b + "/chat/completions"
        return b + "/v1/chat/completions"


@dataclass
class Opponent:
    """A reusable AI opponent: connection details plus a persona."""

    name: str
    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE
    api_key: str = ""
    temperature: float = 0.4
    created: str = ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "model": self.model,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "temperature": self.temperature,
            "created": self.created,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Opponent":
        return cls(
            name=str(d.get("name", "opponent")),
            model=d.get("model", DEFAULT_MODEL),
            base_url=d.get("base_url", DEFAULT_BASE),
            api_key=d.get("api_key", "") or "",
            temperature=float(d.get("temperature", 0.4)),
            created=d.get("created", ""),
        )


# ──────────────────────────────── opponents ────────────────────────────────

def _slug(name: str) -> str:
    s = re.sub(r"[^\w\-]+", "-", name, flags=re.UNICODE).strip("-")
    return s or "opponent"


def load_opponents() -> list[Opponent]:
    out: list[Opponent] = []
    if not OPP_DIR.is_dir():
        return out
    for p in sorted(OPP_DIR.glob("*.json")):
        try:
            out.append(Opponent.from_dict(json.loads(p.read_text())))
        except Exception:
            continue
    return sorted(out, key=lambda o: o.name.lower())


def save_opponent(o: Opponent) -> Path:
    OPP_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(OPP_DIR, 0o700)
    except OSError:
        pass
    p = OPP_DIR / f"{_slug(o.name)}.json"
    p.write_text(json.dumps(o.to_dict(), ensure_ascii=False, indent=2))
    try:
        os.chmod(p, 0o600)  # it holds an API key
    except OSError:
        pass
    return p


def delete_opponent(o: Opponent) -> None:
    """Match by content, since the file name need not be the slug."""
    if not OPP_DIR.is_dir():
        return
    for p in OPP_DIR.glob("*.json"):
        try:
            if json.loads(p.read_text()).get("name") == o.name:
                p.unlink()
        except (OSError, json.JSONDecodeError):
            continue


# ───────────────────────────────── drawing ─────────────────────────────────

class C:
    R = "\x1b[0m"
    LABEL = "\x1b[38;5;45m"     # rank / file labels
    EMPTY = "\x1b[38;5;240m"    # empty square
    WHITE = "\x1b[1;38;5;231m"  # white pieces
    BLACK = "\x1b[38;5;203m"    # opponent pieces (red)
    MOVE = "\x1b[1;38;5;120m"   # the opponent's last move
    DIM = "\x1b[2m"
    BOLD = "\x1b[1m"
    RED = "\x1b[31m"
    GREEN = "\x1b[32m"
    CYAN = "\x1b[36m"


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def vis_len(s: str) -> int:
    return len(ANSI_RE.sub("", s))


def render(board: chess.Board, cfg: Cfg, human: chess.Color, last: chess.Move | None = None) -> str:
    """Letter board. Both sides uppercase, split by colour; the opponent's last
    move (piece and the square it came from) turns green."""
    flip = human == chess.BLACK
    ranks = list(range(8, 0, -1)) if not flip else list(range(1, 9))
    files = list(range(0, 8)) if not flip else list(range(7, -1, -1))
    on = cfg.color

    lines = []
    for r in ranks:
        cells = []
        for f in files:
            sq = chess.square(f, r - 1)
            pc = board.piece_at(sq)
            ch = "." if pc is None else pc.symbol().upper()
            if on:
                if last and sq in (last.from_square, last.to_square):
                    fg = C.MOVE
                elif pc is None:
                    fg = C.EMPTY
                else:
                    fg = C.WHITE if pc.color else C.BLACK
                cells.append(f"{fg}{ch} {C.R}")
            else:
                cells.append(f"{ch} ")
        row = "".join(cells)
        if not cfg.coords:
            lines.append(row)
        elif on:
            lines.append(f"{C.LABEL}{r}{C.R}  {row}")
        else:
            lines.append(f"{r}  {row}")

    if cfg.coords:
        foot = "   " + " ".join(chess.FILE_NAMES[f] for f in files)
        lines.append(f"{C.LABEL}{foot}{C.R}" if on else foot)
    return "\n".join(lines)


def board_text(board: chess.Board) -> str:
    """Plain board for the model: white uppercase, black lowercase."""
    rows = []
    for r in range(7, -1, -1):
        cells = []
        for f in range(8):
            pc = board.piece_at(chess.square(f, r))
            cells.append(pc.symbol() if pc else ".")
        rows.append(f"{r + 1} " + " ".join(cells))
    rows.append("  " + " ".join(chess.FILE_NAMES))
    return "\n".join(rows)


# ──────────────────────────────── right panel ────────────────────────────────

def eval_label(cp: int) -> str:
    if cp >= 150:
        return "white winning"
    if cp >= 50:
        return "white better"
    if cp <= -150:
        return "black winning"
    if cp <= -50:
        return "black better"
    return "equal"


def move_label(delta: float) -> str:
    """delta is the eval change from the mover's point of view, in pawns."""
    if delta >= 0.15:
        return "great"
    if delta >= -0.05:
        return "good"
    if delta >= -0.30:
        return "inacc"
    if delta >= -1.00:
        return "mistake"
    return "blunder"


def _move_score(evals: list[int | None], i: int) -> str:
    """What move number i (1-based half-move) was worth to the player who made it."""
    if i < 1 or i >= len(evals):
        return ""
    before, after = evals[i - 1], evals[i]
    if before is None or after is None:
        return ""
    if abs(before) >= 29000 or abs(after) >= 29000:
        return "mate"
    delta = (after - before) if i % 2 == 1 else (before - after)
    return f"{delta / 100:+.2f} {move_label(delta / 100)}"


def side_panel(board: chess.Board, evals: list[int | None], history: list[str],
               on: bool = True) -> list[str]:
    cp = evals[-1] if evals else None
    if cp is None:
        rows = ["eval    n/a", "        no engine"]
    elif abs(cp) >= 29000:
        rows = ["eval    mate", f"        {'white' if cp > 0 else 'black'} mates"]
    else:
        rows = [f"eval    {cp / 100:+.2f}", f"        {eval_label(cp)}"]
    rows.append("")

    n = len(history)
    last_white = n if n % 2 == 1 else n - 1
    last_black = n if n % 2 == 0 else n - 1
    rows.append("last")
    for idx, colour in ((last_white, C.WHITE), (last_black, C.BLACK)):
        if idx < 1:
            rows.append("")
            continue
        score = _move_score(evals, idx)
        if not score:
            rows.append("")
            continue
        text = f"  {history[idx - 1]:<6}{score}".rstrip()
        rows.append(f"{colour}{text}{C.R}" if on else text)
    rows.append("")
    rows.append(f"move    {board.fullmove_number}")
    return rows[:10]


def compose(board_str: str, panel: list[str], say: str, on: bool, who: str = "") -> str:
    """board | eval/last panel        DeepSeek: whatever it just said"""
    rows = board_str.split(chr(10))
    width = max((vis_len(r) for r in rows), default=19)
    panel_w = max((vis_len(p) for p in panel), default=0) if panel else 0

    label = f"{who}: " if who else ""
    cols = shutil.get_terminal_size((80, 24)).columns
    room = cols - width - panel_w - (3 if panel else 0) - 4 - len(label)
    say_lines = textwrap.wrap(say, max(16, room)) if (say and room >= 16) else []

    out = []
    for i in range(max(len(rows), len(panel), len(say_lines))):
        b = rows[i] if i < len(rows) else ""
        p = panel[i] if i < len(panel) else ""
        text = say_lines[i] if i < len(say_lines) else ""
        line = b + " " * max(0, width - vis_len(b))
        if panel:
            line += " | " + p + " " * max(0, panel_w - vis_len(p))
        if text:
            prefix = label if i == 0 else " " * len(label)
            line += "    " + prefix + text
        out.append(line.rstrip())
    return chr(10).join(out)


# ─────────────────────────────────- engine ─────────────────────────────────

class Engine:
    """Stockfish over the UCI protocol, via python-chess."""

    def __init__(self, path: str, depth: int = 15):
        from chess.engine import Limit, SimpleEngine
        self._limit = Limit
        self.impl = SimpleEngine.popen_uci(path)
        self.depth = depth
        self.name = self.impl.id.get("name", "stockfish")
        self.cache: dict[str, int] = {}

    def _remember(self, key: str, value: int) -> int:
        if len(self.cache) > 400:   # keep it bounded over long sessions
            self.cache.clear()
        self.cache[key] = value
        return value

    def eval(self, board: chess.Board, depth: int | None = None) -> int:
        depth = depth or self.depth
        key = f"{depth}|{board.fen()}"
        if key not in self.cache:
            info = self.impl.analyse(board, self._limit(depth=depth, time=3.0))
            self._remember(key, info["score"].pov(chess.WHITE).score(mate_score=30000))
        return self.cache[key]

    def play(self, board: chess.Board, elo: int, depth: int = 12) -> chess.Move:
        """Play a move with the strength limited to roughly `elo`."""
        try:
            full = elo >= 3190
            self.impl.configure({"UCI_LimitStrength": not full,
                                 "UCI_Elo": max(1320, min(3190, elo))})
        except Exception:
            pass
        return self.impl.play(board, self._limit(depth=depth, time=2.5)).move

    def best_move(self, board: chess.Board, depth: int | None = None):
        """The engine's own first choice, used as a reference for the filter."""
        try:
            return self.impl.play(board, self._limit(depth=depth or 10, time=2.0)).move
        except Exception:
            return None

    def line_eval(self, board: chess.Board, depth: int | None = None) -> int:
        """Best available score for the side to move, from its own point of view."""
        depth = depth or self.depth
        key = f"line|{depth}|{board.fen()}"
        if key not in self.cache:
            info = self.impl.analyse(board, self._limit(depth=depth, time=3.0))
            self._remember(key, info["score"].pov(board.turn).score(mate_score=30000))
        return self.cache[key]

    def close(self) -> None:
        try:
            self.impl.quit()
        except Exception:
            pass


ENGINE: Engine | None = None


ENGINE_ASSETS = {
    ("linux", "x86_64"): "stockfish-linux-x86-64-universal.tar.gz",
    ("linux", "aarch64"): "stockfish-linux-arm64-universal.tar.gz",
    ("darwin", "x86_64"): "stockfish-macos-universal.tar.gz",
    ("darwin", "arm64"): "stockfish-macos-universal.tar.gz",
    ("win32", "amd64"): "stockfish-windows-x86-64-universal.zip",
    ("win32", "arm64"): "stockfish-windows-arm64-universal.zip",
}
ENGINE_PREFERENCE = {
    ("linux", "x86_64"): ["avx2", "bmi2", "sse41-popcnt", "x86-64"],
    ("linux", "aarch64"): ["arm64"],
    ("darwin", "arm64"): ["m1-apple-silicon"],
    ("darwin", "x86_64"): ["x86-64-avx2", "x86-64"],
    ("win32", "amd64"): ["x86-64-avx2", "x86-64"],
    ("win32", "arm64"): ["arm64"],
}


def _platform() -> tuple[str, str]:
    return sys.platform, platform.machine().lower()


def _candidates(root: Path) -> list[Path]:
    """Executables inside the archive, best first."""
    pref = ENGINE_PREFERENCE.get(_platform(), [])
    files = [p for p in root.rglob("*") if p.is_file() and p.stat().st_size > 1_000_000]
    files = [p for p in files if p.suffix.lower() not in (".nnue", ".txt", ".md", ".json")]

    def rank(p: Path) -> int:
        name = p.name.lower()
        for i, want in enumerate(pref):
            if want in name:
                return i
        return len(pref)

    return sorted(files, key=rank)


def _runs(binary: Path) -> bool:
    try:
        out = subprocess.run([str(binary), "uci"], input="quit\n", capture_output=True,
                             text=True, timeout=15).stdout
        return "Stockfish" in out
    except Exception:
        return False


def install_engine(target_dir: Path | None = None, quiet: bool = False) -> Path | None:
    """Download the official Stockfish build for this platform into ~/.local/bin."""
    plat = _platform()
    asset = ENGINE_ASSETS.get(plat)
    if asset is None:
        print(f"no stockfish build known for {plat}", file=sys.stderr)
        return None

    bin_dir = target_dir or (Path.home() / ".local" / "bin")
    bin_dir.mkdir(parents=True, exist_ok=True)
    url = f"https://github.com/official-stockfish/Stockfish/releases/latest/download/{asset}"
    if not quiet:
        print(f"downloading {asset} (~80 MB) ...", file=sys.stderr)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        archive = tmp_path / asset
        try:
            with urllib.request.urlopen(url, timeout=120) as resp, open(archive, "wb") as fh:
                shutil.copyfileobj(resp, fh)
        except Exception as e:
            print(f"could not download stockfish: {e}", file=sys.stderr)
            return None

        try:
            if asset.endswith(".zip"):
                with zipfile.ZipFile(archive) as zf:
                    zf.extractall(tmp_path / "x")
            else:
                with tarfile.open(archive) as tf:
                    tf.extractall(tmp_path / "x")
        except Exception as e:
            print(f"could not unpack stockfish: {e}", file=sys.stderr)
            return None

        for cand in _candidates(tmp_path / "x"):
            if not _runs(cand):
                continue
            dest = bin_dir / ("stockfish.exe" if sys.platform == "win32" else "stockfish")
            shutil.copyfile(cand, dest)
            dest.chmod(0o755)
            if not quiet:
                print(f"stockfish installed: {dest}", file=sys.stderr)
            return dest

    print("no runnable stockfish binary in the archive", file=sys.stderr)
    return None


def find_engine(path: str | None) -> str | None:
    bin_dir = Path.home() / ".local/bin"
    cands = [path] if path else [
        os.environ.get("CLICHESS_ENGINE") or "",
        shutil.which("stockfish") or "",
        "/usr/games/stockfish",
        str(bin_dir / "stockfish"),
        str(bin_dir / "stockfish.exe"),
        "/usr/local/bin/stockfish",
        "/opt/homebrew/bin/stockfish",
        r"C:\Program Files\Stockfish\stockfish.exe",
    ]
    for c in cands:
        if c and Path(c).exists():
            return c
    return None


def evaluate(board: chess.Board) -> int | None:
    """Centipawns from white's point of view, or None when there is no engine."""
    if ENGINE is None:
        return None
    try:
        return ENGINE.eval(board)
    except Exception:
        return None


# ─────────────────────────────── configuration ───────────────────────────────

def settings_path() -> Path:
    return STATE_DIR / "settings.json"


def load_settings() -> dict:
    try:
        data = json.loads(settings_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_settings(cfg: Cfg) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        settings_path().write_text(json.dumps(
            {"coords": cfg.coords, "say": cfg.show_say, "eval": cfg.show_panel}))
    except OSError:
        pass


def base_cfg() -> Cfg:
    cfg = Cfg()
    saved = load_settings()
    cfg.coords = bool(saved.get("coords", cfg.coords))
    cfg.show_say = bool(saved.get("say", cfg.show_say))
    cfg.show_panel = bool(saved.get("eval", cfg.show_panel))
    cfg.base_url = os.environ.get("CLICHESS_BASE_URL") or cfg.base_url
    cfg.model = os.environ.get("CLICHESS_MODEL") or cfg.model
    cfg.api_key = (
        os.environ.get("CLICHESS_API_KEY")
        or os.environ.get("DEEPSEEK_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or cfg.api_key
    )
    cfg.color = cfg.color and not os.environ.get("NO_COLOR")
    return cfg


def cfg_for(opp: Opponent | None, base: Cfg) -> Cfg:
    """Apply an opponent profile on top of the base configuration."""
    if opp is None:
        return base
    cfg = replace(base)
    cfg.model = opp.model or base.model
    cfg.base_url = opp.base_url or base.base_url
    cfg.api_key = opp.api_key or base.api_key
    if opp.temperature is not None:
        cfg.temperature = opp.temperature
    return cfg


# ──────────────────────────── creating an opponent ────────────────────────────

def ask(prompt: str, default: str | None = None, secret: bool = False) -> str | None:
    """Read one line. EOF / Ctrl-C returns None."""
    shown = "[keep]" if (secret and default) else (f"[{default}]" if default else "")
    suffix = f" {C.DIM}{shown}{C.R}" if shown else ""
    try:
        if secret and sys.stdin.isatty():
            try:
                got = getpass.getpass(f"{C.BOLD}{prompt}{C.R}{suffix}: ").strip() or (default or "")
                return clean(got)
            except Exception:
                pass  # no usable tty for getpass: fall through and echo it
        raw = input(f"{C.BOLD}{prompt}{C.R}{suffix}: ").strip()
        return clean(raw or (default or ""))
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def ask_brief() -> str:
    """One line from the human describing the game they want."""
    if not sys.stdin.isatty():
        return ""
    try:
        return clean(input(f"{C.BOLD}brief{C.R} > ").strip())
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


BANNER = r"""
                __                                  __
 _      _____  / /________  ____ ___  ___     _____/ /_  ___  __________
| | /| / / _ \/ / ___/ __ \/ __ `__ \/ _ \   / ___/ __ \/ _ \/ ___/ ___/
| |/ |/ /  __/ / /__/ /_/ / / / / / /  __/  / /__/ / / /  __(__  |__  )
|__/|__/\___/_/\___/\____/_/ /_/ /_/\___/   \___/_/ /_/\___/____/____/
"""


def rainbow(text: str, on: bool = True) -> str:
    """Smooth diagonal hue sweep across the banner, one escape per colour change."""
    if not on:
        return text
    out = []
    for y, line in enumerate(text.split("\n")):
        if not line:
            out.append(line)
            continue
        row, last = [], None
        for x, ch in enumerate(line):
            if ch == " ":
                row.append(ch)
                continue
            h = ((x * 4 + y * 26) % 360) / 360
            r, g, b = colorsys.hsv_to_rgb(h, 0.85, 1.0)
            rgb = (int(r * 255), int(g * 255), int(b * 255))
            if rgb != last:
                row.append(f"\x1b[38;2;{rgb[0]};{rgb[1]};{rgb[2]}m")
                last = rgb
            row.append(ch)
        out.append("".join(row) + C.R)
    return "\n".join(out)


def banner_block(on: bool) -> str:
    lines = [line.rstrip() for line in BANNER.strip("\n").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    indent = "    "
    art = "\n".join(indent + line for line in lines)
    width = max(len(line) for line in lines)
    rule = indent + "=" * width
    body = rainbow(art, on)
    line = f"\x1b[38;5;244m{rule}{C.R}" if on else rule
    return f"{line}\n{body}\n\n{line}"


PROVIDERS = [
    ("openai", "ChatGPT (OpenAI)", "https://api.openai.com/v1",
     ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4.1-mini", "o4-mini"]),
    ("anthropic", "Claude (Anthropic)", "https://api.anthropic.com/v1",
     ["claude-sonnet-4-20250514", "claude-opus-4-20250514", "claude-3-7-sonnet-latest"]),
    ("deepseek", "DeepSeek", "https://api.deepseek.com",
     ["deepseek-chat", "deepseek-reasoner"]),
    ("gemini", "Gemini (Google)", "https://generativelanguage.googleapis.com/v1beta/openai",
     ["gemini-2.5-pro", "gemini-2.5-flash"]),
    ("dashscope", "Alibaba Qwen", "https://dashscope.aliyuncs.com/compatible-mode/v1",
     ["qwen-plus", "qwen-max", "qwen-turbo"]),
]

SKIP_MODELS = ("embed", "whisper", "tts", "dall-e", "moderation", "image", "audio", "rerank")


def fetch_models(kind: str, key: str, base: str) -> list[str]:
    """Ask the provider what it can serve. Empty list means: we could not tell."""
    def get(url: str, headers: dict) -> dict:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())

    try:
        if kind == "gemini":
            data = get("https://generativelanguage.googleapis.com/v1beta/models?key=" + urllib.parse.quote(key),
                       {"User-Agent": "clichess"})
            names = [m["name"].split("/")[-1] for m in data.get("models", [])]
        elif kind == "anthropic":
            data = get(base.rstrip("/") + "/models",
                       {"x-api-key": key, "anthropic-version": "2023-06-01"})
            names = [m["id"] for m in data.get("data", [])]
        else:
            data = get(base.rstrip("/") + "/models", {"Authorization": f"Bearer {key}"})
            names = [m["id"] for m in data.get("data", [])]
    except Exception:
        return []
    return [n for n in names if not any(bad in n.lower() for bad in SKIP_MODELS)]


def add_opponent() -> Opponent | None:
    """Provider, key, model - all chosen by number, nothing typed but the key."""

    def choose(options: list[str], prompt: str, default: str = "1") -> int | None:
        for i, label in enumerate(options, 1):
            print(f"  {i}) {label}")
        c = ask(prompt, default)
        if c is None:
            return None
        try:
            idx = int(c) - 1
            if 0 <= idx < len(options):
                return idx
        except ValueError:
            pass
        print("  no such number.")
        return None

    print(f"\n{C.BOLD}Add an opponent{C.R}")
    entries = list(PROVIDERS) + [("custom", "Custom / local (Ollama, LM Studio, a gateway)", "", [])]
    idx = choose([e[1] for e in entries], "which one")
    if idx is None:
        return None
    kind, label, url, fallback = entries[idx]

    if kind == "custom":
        url = ask("API endpoint", "http://localhost:11434/v1")
        if not url:
            return None
        label = "Custom"

    key = ask(f"API key for {label}" + ("" if kind != "custom" else " (enter to skip)"), secret=True)
    if key is None:
        return None
    if not key and kind != "custom":
        print("  a key is required.")
        return None

    print(f"{C.DIM}asking {label} which models this key can use...{C.R}")
    models = fetch_models(kind, key, url) or list(fallback)
    if models:
        idx = choose(models[:20], "model")
        if idx is None:
            return None
        model = models[idx]
    else:
        model = ask("model name", "")
        if not model:
            return None

    taken = {o.name for o in load_opponents()}
    suggested = label.split(" (")[0]
    if suggested in taken:
        n = 2
        while f"{suggested} {n}" in taken:
            n += 1
        suggested = f"{suggested} {n}"

    while True:
        name = ask("nickname", suggested)
        if name is None:
            return None
        name = name.strip() or suggested
        if name not in taken:
            break
        print(f"  \"{name}\" is taken.")
        suggested = f"{name} 2"

    opp = Opponent(name=name, model=model, base_url=url, api_key=key or "",
                   created=time.strftime("%Y-%m-%d"))
    save_opponent(opp)
    print(f"\n{C.GREEN}saved \"{opp.name}\"{C.R}\t{C.DIM}{model}{C.R}")
    return opp


LEVELS = [(1320, "beginner"), (1600, "casual"), (1900, "club"),
          (2200, "strong"), (2500, "expert"), (3190, "maximum")]
STOCKFISH = Opponent(name="Stockfish", model="stockfish", base_url="", api_key="")
PLAY_ENGINE: "Engine | None" = None
ELO: int | None = None


def ask_level() -> int | None:
    print()
    for i, (elo, label) in enumerate(LEVELS, 1):
        shown = "full strength" if elo >= 3190 else f"about {elo}"
        print(f"  {i}) {label:<9} {C.DIM}{shown}{C.R}")
    c = ask("level", "3")
    if c is None:
        return None
    try:
        return LEVELS[int(c) - 1][0]
    except (ValueError, IndexError):
        return None


INTRO = """chess, in your terminal. Play Stockfish at any strength, or a language model
you brief before the first move: it agrees a plan, plays to it, and talks back
while it does. Every position is scored by Stockfish."""

AUTHOR_NAME = "Jude"
AUTHOR_URL = "https://github.com/Helios1919"
AUTHOR_LINES = [
    "2026, undergraduate in Software Engineering at NKU.",
    "clichess is a side project I built after hours.",
    "Hope you enjoy it.",
]


def author_block(on: bool) -> str:
    lines = [f"hi, I'm {AUTHOR_NAME}.", ""] + AUTHOR_LINES + ["", AUTHOR_URL]
    return rainbow("\n".join(f"  {line}" if line else "" for line in lines), on)


def find_saved(arg: str) -> Opponent | None:
    """Look an opponent up by 1-based number or by name."""
    opps = load_opponents()
    if arg.isdigit():
        i = int(arg)
        return opps[i - 1] if 1 <= i <= len(opps) else None
    return next((o for o in opps if o.name == arg or _slug(o.name) == _slug(arg)), None)


def print_opponents() -> list[Opponent]:
    print(f"  {C.BOLD}0{C.R}\tStockfish\t{C.DIM}local engine{C.R}")
    opps = load_opponents()
    for i, o in enumerate(opps, 1):
        print(f"  {C.BOLD}{i}{C.R}\t{o.name}\t{C.DIM}{o.model}{C.R}")
    return opps


def welcome_page(base: Cfg) -> tuple[str, Opponent | None]:
    """Shown on every start. Accepts the same words as the flags, without dashes."""

    def screen() -> None:
        print()
        print(banner_block(base.color))
        print()
        for line in INTRO.split("\n"):
            print(f"  {line}")
        print()
        print(f"  {C.DIM}type help{C.R}")

    def start_block() -> None:
        print()
        print_opponents()

    screen()
    while True:
        try:
            typed = clean(input(f"{C.BOLD}>{C.R} ").strip())
        except (EOFError, KeyboardInterrupt):
            print()
            return "quit", None

        parts = typed.split()
        cmd = parts[0].lower() if parts else "start"
        arg = " ".join(parts[1:])

        if cmd in ("q", "quit", "exit"):
            return "quit", None
        if cmd in ("start", ""):
            start_block()
            continue
        if cmd == "author":
            print()
            print(author_block(base.color))
            print()
            continue
        if cmd in ("help", "h", "?"):
            print()
            print(help_text("the opponent"))
            print()
            continue
        if cmd == "new":
            opp = add_opponent()
            if opp is not None:
                return "play", opp
            continue
        if cmd == "delete":
            if not arg:
                print(f"  {C.RED}usage: delete NAME or delete <number>{C.R}")
                continue
            if arg.lower() in ("0", "stockfish"):
                print(f"  {C.RED}Stockfish is built in - nothing to delete{C.R}")
                continue
            target = find_saved(arg)
            if target is None:
                print(f"  {C.RED}no opponent \"{arg}\"{C.R}")
                continue
            delete_opponent(target)
            print(f"  deleted \"{target.name}\".")
            continue
        if cmd == "opponent":
            target = find_saved(arg)
            if target is None:
                print(f"  {C.RED}no opponent \"{arg}\"{C.R}")
                continue
            return "play", target
        if cmd == "continue":
            if load_state() is None:
                print(f"  {C.RED}no saved game{C.R}")
                continue
            return "resume", None
        if cmd in ("0", "stockfish"):
            return "engine", STOCKFISH
        try:
            return "play", load_opponents()[int(typed) - 1]
        except (ValueError, IndexError):
            print(f"  {C.RED}no such opponent{C.R}")


def resolve_opponent(args: argparse.Namespace) -> tuple[Opponent | None, bool]:
    """Returns (opponent, should_run). None means: play from the environment."""
    opps = load_opponents()

    if args.opponent and args.opponent.lower() in ("0", "stockfish"):
        return STOCKFISH, True

    if args.opponent:
        for o in opps:
            if o.name == args.opponent or _slug(o.name) == _slug(args.opponent):
                return o, True
        print(f"no opponent called \"{args.opponent}\".", file=sys.stderr)
        return None, False

    if not opps:
        return None, True  # nothing saved: fall back to env vars
    return opps[0], True


# ──────────────────────────────── calling the model ────────────────────────────────

class ApiError(RuntimeError):
    pass


def shorten(text: str, limit: int = 200) -> str:
    """Keep replies short no matter what the model sends."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rstrip()
    for end in (". ", "! ", "? ", "。", "!", "?"):
        i = cut.rfind(end)
        if i > limit * 0.4:
            return cut[:i + 1].strip()
    return cut.rsplit(" ", 1)[0] + " ..."


def clean(text: str) -> str:
    """A terminal can hand us lone surrogates; JSON APIs refuse them."""
    try:
        return text.encode("utf-8", "replace").decode("utf-8", "replace")
    except UnicodeError:
        return "".join(ch for ch in text if not 0xD800 <= ord(ch) <= 0xDFFF)


def chat(cfg: Cfg, messages: list[dict], max_tokens: int | None = None) -> str:
    messages = [{"role": m["role"], "content": clean(m["content"])} for m in messages]
    body = {
        "model": cfg.model,
        "messages": messages,
        "temperature": cfg.temperature,
        "max_tokens": max_tokens or cfg.max_tokens,
    }
    if EFFORT:
        body["reasoning_effort"] = EFFORT
    req = urllib.request.Request(
        cfg.endpoint(),
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg.api_key}"},
        method="POST",
    )
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=cfg.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            choice = data["choices"][0]
            msg = choice["message"]
            if cfg.debug and msg.get("reasoning_content"):
                print(f"{C.DIM}[reasoning] {msg['reasoning_content']}{C.R}")
            content = (msg.get("content") or "").strip()
            # A reasoning model may spend the whole budget thinking and return nothing.
            if not content and choice.get("finish_reason") == "length" and attempt == 0:
                body["max_tokens"] = int(body["max_tokens"]) * 4
                req.data = json.dumps(body).encode("utf-8")
                continue
            return content
        except urllib.error.HTTPError as e:
            last_err = ApiError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = ApiError(f"network error: {e}")
        except (KeyError, json.JSONDecodeError) as e:
            last_err = ApiError(f"unexpected response: {e}")
        if attempt == 0:
            time.sleep(1.5)
    raise last_err  # type: ignore[misc]


SYSTEM_CORE = """You are a chess player, playing a game against a human in a terminal. Rules:
1. You only ever receive the board, the move history, and a "legal moves" list. Every entry in that list is a legal move in this position.
2. You must copy every move from that list. Never invent or rewrite one.
3. Reply in exactly this shape, and nothing else:
SAY: <one short line to your opponent, at most 12 words: a taunt, a joke, or a real thought>
MOVE: <a move copied exactly from the legal list>
MOVE: <another one>
... up to {n} moves. Offer genuinely different ideas, not variations of one. {flavour}
No analysis, no preamble, never more than one SAY line."""

WILD = ("Include one steady move, one sharper move that fits your style, and at least one move a cautious player "
        "would never consider (as long as it is not simply losing).")
ON_PLAN = "Every candidate must follow the agreed plan for this game."


NEGOTIATE_SYSTEM = """You are about to play a chess game against a human. They describe the kind of game they want. Reply with at most two short lines: the concrete plan for both sides (opening, pawn structure, where the play happens). If their idea cannot happen - impossible move order, simply unsound - name the closest plan you will use instead. No greetings, no questions."""


def negotiate(cfg: Cfg, opp: "Opponent | None", brief: str) -> str:
    """Agree on a plan with the model before the first move."""
    name = opp.name if opp else "the player"
    msgs = [
        {"role": "system", "content": NEGOTIATE_SYSTEM},
        {"role": "user", "content": f"The human says: {brief}\n\nYou are {name}. Reply with the plan."},
    ]
    return shorten(chat(cfg, msgs, max_tokens=400).strip(), 240)


def build_system(opp: Opponent | None, n: int, plan: str = "") -> str:
    core = SYSTEM_CORE.format(n=n, flavour=ON_PLAN if plan else WILD)
    if plan:
        core += f"\n\nAgreed plan for this game:\n{plan}\nFollow it. If a move has to break it, say so in your one-liner."
    if not opp:
        return core + "\n\nWrite each sentence in the first person, like a player talking to themself."
    return (
        core
        + f"\n\nYour name is {opp.name}. Write each sentence in the first person, short."
    )





CHAT_SYSTEM = """You are playing chess against a human in a terminal. They can talk to you between moves. Reply with one or two very short sentences (at most 25 words), in character. Output only what you would say out loud: no moves, no labels, no analysis dump."""


def talk(cfg: Cfg, board: chess.Board, history: list[str], opp: "Opponent | None",
         plan: str, message: str) -> str:
    system = CHAT_SYSTEM
    if opp:
        system += f"\n\nYour name is {opp.name}."
    if plan:
        system += f"\n\nThe agreed plan for this game:\n{plan}"
    msgs = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"Board:\n{board_text(board)}\nFEN: {board.fen()}\n"
                                    f"History: {' '.join(history[-24:]) or '(start)'}\n\n"
                                    f"The human says: {message}"},
    ]
    return shorten(chat(cfg, msgs, max_tokens=300).strip(), 180)


def legal_list(board: chess.Board) -> list[str]:
    return [board.san(m) for m in board.legal_moves]


def move_messages(board: chess.Board, history: list[str], opp: "Opponent | None" = None,
                  last_error: str | None = None, n: int = 5, plan: str = "") -> list[dict]:
    side = "White" if board.turn == chess.WHITE else "Black"
    legal = legal_list(board)
    hist = " ".join(history[-24:]) if history else "(start of the game)"
    user = (
        f"{side} to move.\n\n"
        f"Board (white uppercase, black lowercase, '.' is empty):\n{board_text(board)}\n\n"
        f"FEN: {board.fen()}\n"
        f"History: {hist}\n"
        f"Legal moves ({len(legal)}):\n" + "\n".join(f"- {m}" for m in legal)
    )
    if last_error:
        user += f"\n\nNote: your previous reply '{last_error}' was not usable. Reply with only lines of the form: MOVE: <legal move> | <sentence>"
    return [{"role": "system", "content": build_system(opp, n, plan)}, {"role": "user", "content": user}]


def try_move(s: str, board: chess.Board) -> chess.Move | None:
    """One token from the model to a legal move, as forgivingly as possible."""
    s = s.strip().strip("`*_\"'()[]{}.,;:!?")
    if not s:
        return None
    s = s.replace("0-0-0", "O-O-O").replace("0-0", "O-O").replace("–", "-").replace("—", "-").strip()
    try:
        mv = board.parse_san(s)
        if mv in board.legal_moves:
            return mv
    except ValueError:
        pass
    compact = re.sub(r"[\s\-_]", "", s).lower()
    legal = {m.uci(): m for m in board.legal_moves}
    if compact in legal:
        return legal[compact]
    m = re.search(r"\b([a-h][1-8][a-h][1-8][qrbnQRBN]?)\b", s)
    if m and m.group(1).lower() in legal:
        return legal[m.group(1).lower()]
    return None


def parse_say(reply: str) -> str:
    m = re.search(r"^\s*SAY\s*[:：]\s*(.+)$", reply, re.M | re.I)
    return shorten(m.group(1).strip().strip('"'), 110) if m else ""


def parse_candidates(reply: str, board: chess.Board, limit: int = 4) -> list[chess.Move]:
    """Every legal MOVE: line, first occurrence of each move, up to limit."""
    out: list[chess.Move] = []
    for line in reply.replace("\r", "").split("\n"):
        m = re.match(r"\s*(?:MOVE|move|Move)\s*[:：]\s*(.+)", line)
        if not m:
            continue
        mv = try_move(m.group(1), board)
        if mv is None or mv in out:
            continue
        out.append(mv)
        if len(out) >= limit:
            break
    if not out:  # a model that ignored the format: take any legal move in the text
        for tok in re.split(r"[\s,|]+", reply):
            mv = try_move(tok, board)
            if mv:
                out.append(mv)
                break
        if not out:
            for mv in board.legal_moves:
                if re.search(rf"(?<![\w-]){re.escape(board.san(mv))}(?![\w-])", reply):
                    out.append(mv)
                    break
    return out


def ask_candidates(cfg: Cfg, board: chess.Board, history: list[str],
                   opp: "Opponent | None", plan: str = "") -> tuple[str, list[chess.Move]]:
    err: str | None = None
    raw = ""
    for attempt in range(1, cfg.retries + 1):
        raw = chat(cfg, move_messages(board, history, opp, err, CANDIDATES, plan))
        cands = parse_candidates(raw, board, CANDIDATES)
        if cands:
            return parse_say(raw), cands
        err = raw.strip().split("\n")[0][:80] or "(empty reply)"
        print(f"{C.DIM}  (reply {attempt}/{cfg.retries} unusable: {err}){C.R}")
    raise ApiError(f"no legal move after {cfg.retries} replies, last one: {raw[:200]}")


def pick_candidate(cands: list[chess.Move], board: chess.Board, flair: float) -> chess.Move:
    """Drop candidates that give up more than `flair` pawns, then pick at random.

    Without an engine the model's first choice is taken as is."""
    if ENGINE is None:
        return cands[0]
    mover_white = board.turn == chess.WHITE
    depth = max(8, ENGINE.depth - 6)

    def score(mv: chess.Move) -> int:
        after = board.copy(stack=False)
        after.push(mv)
        cp = ENGINE.eval(after, depth)
        return cp if mover_white else -cp

    scored = [(score(mv), mv) for mv in cands]
    # Reference: the best thing available, counting what the engine itself would
    # play, so a candidate set that is entirely bad still gets a target.
    ref = max(v for v, _ in scored)
    bm = ENGINE.best_move(board, depth)
    if bm is not None and bm not in board.legal_moves:
        bm = None
    if bm is not None:
        ref = max(ref, score(bm))
    keep = [mv for v, mv in scored if ref - v <= flair * 100]
    return random.choice(keep or [max(scored)[1]])


# ─────────────────────────────────- input ─────────────────────────────────

def parse_human_move(board: chess.Board, s: str) -> chess.Move | None:
    s = s.strip()
    if not s:
        return None
    s2 = s.replace("0-0-0", "O-O-O").replace("0-0", "O-O").replace("–", "-").replace("—", "-")
    try:
        mv = board.parse_san(s2)
        return mv if mv in board.legal_moves else None
    except ValueError:
        pass
    compact = re.sub(r"[\s\-_]", "", s2).lower()
    try:
        mv = chess.Move.from_uci(compact)
        return mv if mv in board.legal_moves else None
    except ValueError:
        return None


def help_text(opp_name: str) -> str:
    return f"""{C.BOLD}At the prompt{C.R}
  start             show the opponents
  0                 play Stockfish, you pick the level each time
  <number>          play that opponent
  new               create an opponent
  delete NAME|N     remove one
  opponent NAME     play that one
  continue          resume the last game
  author            who made this
  q                 quit

{C.BOLD}In a game{C.R}
  e4 / Nf3 / O-O    a move, SAN or UCI
  hint              ask Stockfish for a suggestion
  chat [text]       say something to {opp_name}; bare chat asks for the text
  undo              take back your move and its reply
  fen               show the position
  coords            toggle the a-h / 1-8 labels
  say               toggle the opponent's commentary column
  eval              toggle eval / last / move
  new               start a new game
  debug             toggle raw model output
  help              this text
  quit              leave, the game is saved

{C.BOLD}From the shell{C.R}
  clichess                  the welcome page
  clichess --new               create an opponent
  clichess --list              list opponents
  clichess --delete NAME       remove one
  clichess --opponent NAME     play that one, or 0 for Stockfish
  clichess --continue          resume the last game
  clichess --as black          play black
  clichess --brief "..."       skip the brief prompt
  clichess --engine PATH       stockfish path"""


# ─────────────────────────────────- saving ─────────────────────────────────

def state_path() -> Path:
    return STATE_DIR / "last.json"


def save_state(board: chess.Board, history: list[str], human: chess.Color, opponent: str,
               plan: str = "", elo: int | None = None) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        state_path().write_text(json.dumps({
            "fen": board.fen(),
            "history": history,
            "human": "white" if human == chess.WHITE else "black",
            "opponent": opponent,
            "plan": plan,
            "elo": elo,
        }))
    except OSError:
        pass


def load_state() -> dict | None:
    try:
        return json.loads(state_path().read_text())
    except (OSError, json.JSONDecodeError):
        return None


def result_text(board: chess.Board) -> str:
    if board.is_checkmate():
        return f"Checkmate. {'Black' if board.turn == chess.WHITE else 'White'} wins."
    if board.is_stalemate():
        return "Stalemate. Draw."
    if board.is_insufficient_material():
        return "Insufficient material. Draw."
    if board.is_fivefold_repetition():
        return "Fivefold repetition. Draw."
    if board.is_seventyfive_moves():
        return "Seventy-five move rule. Draw."
    if board.is_fifty_moves():
        return "Fifty move rule. Draw."
    if board.is_repetition(3):
        return "Threefold repetition. Draw."
    return "Game over."


def last_san(board: chess.Board) -> str:
    b = board.copy()
    return b.san(b.pop())


# ─────────────────────────────────- main ─────────────────────────────────

def saved_opponent(name: str) -> Opponent | None:
    return next((o for o in load_opponents() if o.name == name), None)


def play_game(cfg: Cfg, opp: Opponent | None, opp_name: str, plan: str,
              board: chess.Board, history: list[str], evals: list, human: chess.Color) -> None:
    last: chess.Move | None = None   # only the opponent's move is highlighted
    say = ""                         # the opponent's last line of table talk
    shown = -1                       # last drawn ply, avoids double drawing

    def draw() -> int:
        print()
        panel = side_panel(board, evals, history, cfg.color) if cfg.show_panel else []
        print(compose(render(board, cfg, human, last), panel,
                      say if cfg.show_say else "", cfg.color, opp_name))
        if board.is_check():
            print(f"  {C.RED}check!{C.R}")
        return board.ply()

    def save() -> None:
        save_state(board, history, human, opp_name, plan, ELO)

    try:
        shown = draw()
        while not board.is_game_over(claim_draw=True):
            if board.turn == human:
                print()
                try:
                    raw = clean(input("you > ").strip())
                except (EOFError, KeyboardInterrupt):
                    print()
                    break
                cmd, _, arg = raw.partition(" ")
                low = cmd.lower()
                arg = arg.strip()
                if low in ("quit", "exit", "q"):
                    break
                if low in ("help", "h", "?"):
                    print(help_text(opp_name))
                    continue
                if low == "chat":
                    if PLAY_ENGINE is not None:
                        print("  the engine does not talk.")
                        continue
                    line = arg
                    if not line:
                        try:
                            line = clean(input("say > ").strip())
                        except (EOFError, KeyboardInterrupt):
                            print()
                            break
                    if not line:
                        continue
                    print(f"{C.DIM}{opp_name} is thinking...{C.R}")
                    try:
                        reply = talk(cfg, board, history, opp, plan, line)
                        print(f"  {C.CYAN}{opp_name}{C.R}: {reply}")
                        say = reply
                    except ApiError as e:
                        print(f"  {C.RED}{e}{C.R}")
                    continue
                if low == "hint":
                    if ENGINE is not None:
                        mv = ENGINE.best_move(board, DEPTH)
                        print(f"  suggests: {C.BOLD}{board.san(mv) if mv else '?'}{C.R}")
                        continue
                    try:
                        print(f"{C.DIM}{opp_name} is thinking...{C.R}")
                        hint_say, cands = ask_candidates(cfg, board, history, opp, plan)
                        print(f"  suggests: {C.BOLD}{board.san(cands[0])}{C.R}  {C.DIM}{hint_say}{C.R}")
                    except ApiError as e:
                        print(f"  {C.RED}{e}{C.R}")
                    continue
                if low == "undo":
                    if len(board.move_stack) >= 2:
                        board.pop(), history.pop()
                        board.pop(), history.pop()
                        del evals[-2:]
                        last, say = None, ""
                        print("  taken back.")
                        save()
                        shown = draw()
                    else:
                        print("  nothing to take back yet.")
                    continue
                if low == "fen":
                    print(f"  {board.fen()}")
                    continue
                if low == "new":
                    board, history, last, say = chess.Board(), [], None, ""
                    evals = [evaluate(board)]
                    print("  new game.")
                    shown = draw()
                    continue
                if low in ("coords", "say", "eval"):
                    if low == "coords":
                        cfg.coords = not cfg.coords
                    elif low == "say":
                        cfg.show_say = not cfg.show_say
                    else:
                        cfg.show_panel = not cfg.show_panel
                    save_settings(cfg)
                    print(f"  {low} = {getattr(cfg, {'coords': 'coords', 'say': 'show_say', 'eval': 'show_panel'}[low])}")
                    shown = draw()
                    continue
                if low == "debug":
                    cfg.debug = not cfg.debug
                    print(f"  debug = {cfg.debug}")
                    continue
                mv = parse_human_move(board, raw)
                if mv is None:
                    print(f"  {C.RED}illegal move{C.R}")
                    continue
                board.push(mv)
                history.append(last_san(board))
                evals.append(evaluate(board))
                save()
                last, say = None, ""      # your own move is not highlighted
                continue

            print(f"\n{C.DIM}{opp_name} is thinking...{C.R}", end="", flush=True)
            t0 = time.time()
            try:
                if PLAY_ENGINE is not None and ELO is not None:
                    mv = PLAY_ENGINE.play(board, ELO)
                    say = ""
                else:
                    say, cands = ask_candidates(cfg, board, history, opp, plan)
                    mv = pick_candidate(cands, board, FLAIR)
            except ApiError as e:
                # the model gave nothing usable: let the engine play that move
                mv = ENGINE.best_move(board, 12) if ENGINE is not None else None
                print(f"\n  {C.RED}{e}{C.R}")
                if mv is None:
                    break
                print(f"  {C.DIM}engine plays instead{C.R}")
                say = ""
            dt = time.time() - t0
            board.push(mv)
            history.append(last_san(board))
            last = mv
            evals.append(evaluate(board))
            save()
            print("\r" + " " * 24 + "\r", end="")
            print(f"{C.CYAN}{opp_name}{C.R} > {C.BOLD}{history[-1]}{C.R} {C.DIM}({dt:.1f}s){C.R}")
            shown = draw()
    except KeyboardInterrupt:
        print(f"\n{C.DIM}interrupted{C.R}")
    finally:
        if PLAY_ENGINE is not None:
            PLAY_ENGINE.close()
        if ENGINE is not None:
            ENGINE.close()
        if board.is_game_over(claim_draw=True):
            if board.ply() != shown:
                draw()
            print(f"\n{C.BOLD}{result_text(board)}{C.R}")
        elif board.move_stack:
            print(f"\n{C.DIM}saved.{C.R}")


def main() -> int:
    global ENGINE, PLAY_ENGINE, ELO
    ap = argparse.ArgumentParser(
        description="Play chess against an LLM or Stockfish in your terminal",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Run without arguments for the welcome page.",
    )
    ap.add_argument("--opponent", metavar="NAME", help="play a saved opponent, or 0 for Stockfish")
    ap.add_argument("--new", action="store_true", help="create an opponent, skipping the welcome page")
    ap.add_argument("--list", dest="list_opponents", action="store_true", help="list saved opponents")
    ap.add_argument("--delete", metavar="NAME", help="delete an opponent")
    ap.add_argument("--continue", dest="resume", action="store_true", help="resume the last game")
    ap.add_argument("--as", dest="human_color", choices=["white", "black"], default="white")
    ap.add_argument("--brief", help="what kind of game you want (skips the prompt)")
    ap.add_argument("--engine", help="path to stockfish (default: on PATH)")
    ap.add_argument("--install-engine", action="store_true", help="download stockfish for this platform and exit")
    ap.add_argument("--version", action="version", version=f"clichess {__version__}")
    args = ap.parse_args()

    if args.install_engine:
        got = install_engine()
        return 0 if got else 2

    base = base_cfg()

    if args.list_opponents:
        opps = load_opponents()
        if not opps:
            print("no opponents yet.")
        for i, o in enumerate(opps, 1):
            print(f"{i}. {o.name:<12} {o.model:<22} {o.base_url}")
        return 0

    if args.delete:
        if args.delete.strip().lower() in ("0", "stockfish"):
            print("Stockfish is built in - nothing to delete.", file=sys.stderr)
            return 2
        target = find_saved(args.delete.strip())
        if not target:
            print(f"no opponent called \"{args.delete}\".", file=sys.stderr)
            return 2
        delete_opponent(target)
        print(f"deleted \"{target.name}\".")
        return 0

    state = load_state() if args.resume else None
    opp: Opponent | None = None

    if args.new:
        opp = add_opponent()
        if opp is None:
            return 2
        state = None
    elif args.opponent:
        opp, ok = resolve_opponent(args)
        if not ok:
            return 2
    elif state is not None:
        opp = saved_opponent(state.get("opponent", ""))
        if opp is None:
            print(f'"{state.get("opponent")}" is gone.', file=sys.stderr)
            state = None

    if opp is None and state is None and not sys.stdin.isatty():
        opp, ok = resolve_opponent(args)
        if not ok:
            return 2
    elif opp is None and state is None:
        action, opp = welcome_page(base)
        if action == "quit":
            return 0
        if action == "resume":
            st = load_state()
            cand = saved_opponent(st.get("opponent", "")) if st else None
            if st is None or cand is None:
                print("  no saved game to resume.")
                return 0
            state, opp = st, cand

    cfg = cfg_for(opp, base)
    local = bool(opp and ("127.0.0.1" in opp.base_url or "localhost" in opp.base_url))
    if opp is STOCKFISH or local or opp is None:
        if opp is None and not base.api_key:
            print("No API key: add an opponent, or export DEEPSEEK_API_KEY.", file=sys.stderr)
            return 2
    elif not cfg.api_key:
        print(f"\"{opp.name}\" has no API key.", file=sys.stderr)
        return 2

    # start the engine only now, so --list / --delete never spawn one
    epath = find_engine(args.engine)
    if epath:
        try:
            ENGINE = Engine(epath, DEPTH)
        except Exception as e:
            print(f"warning: cannot start stockfish ({e}); no eval", file=sys.stderr)
    else:
        print("warning: no stockfish found - no eval, and moves come straight from the model", file=sys.stderr)
        if sys.stdin.isatty():
            c = ask("download stockfish now (~80 MB)?", "Y")
            if c and c.lower() not in ("n", "no"):
                got = install_engine()
                if got is not None:
                    epath = str(got)
                    try:
                        ENGINE = Engine(epath, DEPTH)
                    except Exception as e:
                        print(f"warning: cannot start stockfish ({e})", file=sys.stderr)

    plan = (state or {}).get("plan", "") if state else ""
    if opp is STOCKFISH:
        if ENGINE is None:
            print("Stockfish is not available - run `clichess --install-engine` first.",
                  file=sys.stderr)
            return 2
        if state and (state.get("elo") or state.get("skill")):
            ELO = int(state.get("elo") or state.get("skill") or 0) or None
        if ELO is None:
            ELO = ask_level()
            if ELO is None:
                return 0
        PLAY_ENGINE = Engine(epath, DEPTH)
        plan = ""
    else:
        if args.brief is not None:
            brief, plan = args.brief, ""
        elif state:
            brief = ""
        else:
            brief = ask_brief()
        if brief:
            print(f"{C.DIM}agreeing a plan...{C.R}")
            try:
                plan = negotiate(cfg, opp, brief)
            except ApiError as e:
                print(f"{C.DIM}could not agree ({e}), playing without a plan{C.R}")
                plan = ""

    if state:
        board = chess.Board(state["fen"])
        history = list(state["history"])
        human = chess.WHITE if state.get("human") == "white" else chess.BLACK
        head = f"resuming, you play {'white' if human == chess.WHITE else 'black'}"
    else:
        board = chess.Board()
        history = []
        human = chess.WHITE if args.human_color == "white" else chess.BLACK
        head = f"new game, you play {'white' if human == chess.WHITE else 'black'}"

    # eval history (white's perspective), evals[i] = position after i half-moves
    evals: list = [evaluate(board)]
    if history:
        b, ev = chess.Board(), [evaluate(chess.Board())]
        try:
            for san in history:
                b.push_san(san)
                ev.append(evaluate(b))
            if b.fen() == board.fen():
                evals = ev
        except Exception:
            pass

    opp_name = opp.name if opp else cfg.model
    who = ("full strength" if (ELO or 0) >= 3190 else f"elo {ELO}") if opp is STOCKFISH else cfg.model
    print(f"{C.BOLD}clichess{C.R}\t{C.CYAN}{opp_name}{C.R}\t{who}\t{head}")
    if plan:
        print(f"{C.DIM}plan: {plan}{C.R}")
    print()

    play_game(cfg, opp, opp_name, plan, board, history, evals, human)
    return 0


if __name__ == "__main__":
    sys.exit(main())
