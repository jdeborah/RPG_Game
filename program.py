# comprpg_io.py
# Robust loader/saver and validators for the original "comprpg" save format,
# plus a new JSON save format with versioning, checksums, and helpful errors.

from __future__ import annotations

import io
import json
import hashlib
import logging
import os
import re
from ast import literal_eval
from dataclasses import dataclass
from typing import Iterable, Iterator, List, Optional, Tuple, Dict, Any, Union

# These are part of the existing project
from comprpg_classes import Player, Game
from comprpg_data import all_characters, all_items  # optional validation against data assets

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Exceptions & utilities
# ---------------------------------------------------------------------------

class SaveParseError(RuntimeError):
    """Raised when a save file cannot be parsed correctly."""
    def __init__(self, message: str, line_no: Optional[int] = None, context: Optional[str] = None):
        if line_no is not None:
            message = f"[line {line_no}] {message}"
        if context:
            message = f"{message}\n  Context: {context}"
        super().__init__(message)
        self.line_no = line_no
        self.context = context


@dataclass
class _Line:
    no: int
    text: str


class _PushbackReader:
    """Line reader with line-numbers, comment/blank skipping, and pushback."""
    def __init__(self, iterable: Iterable[str]) -> None:
        self._iter: Iterator[Tuple[int, str]] = enumerate(iterable, start=1)
        self._buf: List[_Line] = []

    def _raw_next(self) -> Optional[_Line]:
        if self._buf:
            return self._buf.pop()
        try:
            no, line = next(self._iter)
        except StopIteration:
            return None
        return _Line(no, line.rstrip("\n"))

    def next(self, *, skip_blank: bool = True, skip_comments: bool = True) -> Optional[_Line]:
        while True:
            ln = self._raw_next()
            if ln is None:
                return None
            txt = ln.text.strip()
            if skip_blank and txt == "":
                continue
            if skip_comments and txt.startswith("#"):
                continue
            return ln

    def peek(self) -> Optional[_Line]:
        ln = self.next()
        if ln is not None:
            self.push_back(ln)
        return ln

    def push_back(self, line: _Line) -> None:
        self._buf.append(line)

    def expect_prefix(self, prefix: str) -> Tuple[_Line, str]:
        ln = self.next()
        if ln is None:
            raise SaveParseError(f"Expected '{prefix}' but reached end of file.")
        if not ln.text.startswith(prefix):
            raise SaveParseError(f"Expected '{prefix}' line.", line_no=ln.no, context=ln.text)
        return ln, ln.text[len(prefix):].strip()

    def match_prefix(self, prefix: str) -> Optional[Tuple[_Line, str]]:
        ln = self.peek()
        if ln is None:
            return None
        if ln.text.startswith(prefix):
            # consume and return
            self.next()
            return ln, ln.text[len(prefix):].strip()
        return None


def _to_int(s: str, *, line_no: Optional[int] = None) -> int:
    try:
        return int(s.strip())
    except Exception as e:
        raise SaveParseError(f"Expected integer, got '{s}'.", line_no=line_no) from e


def _to_bool(s: str) -> bool:
    s = s.strip().lower()
    if s in ("true", "1", "yes", "y"):
        return True
    if s in ("false", "0", "no", "n"):
        return False
    # If the legacy file wrote "defeated: True" as whole line, this still works
    return "true" in s


def _safe_literal(s: str, *, default: Any, line_no: Optional[int] = None) -> Any:
    try:
        return literal_eval(s)
    except Exception:
        logger.warning("Literal parse failed at line %s: %r. Using default=%r", line_no, s, default)
        return default


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Text format parser (backward compatible, but safer and more flexible)
# ---------------------------------------------------------------------------

def _parse_char_block(r: _PushbackReader) -> Dict[str, Any]:
    """
    Parse a single character block:
        name: <str>
        health: <int>
        defence: <int>
        effects: <python-literal>
        defeated: <bool>
    """
    ln, name = r.expect_prefix("name: ")
    ln2, health_s = r.expect_prefix("health: ")
    ln3, defence_s = r.expect_prefix("defence: ")
    ln4, effects_s = r.expect_prefix("effects: ")
    ln5 = r.next()
    if ln5 is None:
        raise SaveParseError("Expected 'defeated:' line for character.", line_no=None)
    if not ln5.text.startswith("defeated:"):
        raise SaveParseError("Expected 'defeated:' line for character.", line_no=ln5.no, context=ln5.text)
    defeated_s = ln5.text.split(":", 1)[-1]

    char_dict = {
        "name": name,
        "health": _to_int(health_s, line_no=ln2.no),
        "defence": _to_int(defence_s, line_no=ln3.no),
        "effects": _safe_literal(effects_s, default=[], line_no=ln4.no),
        "defeated": _to_bool(defeated_s),
    }
    return char_dict


def _parse_character_list(r: _PushbackReader, *, expected_count: Optional[int]) -> List[Dict[str, Any]]:
    """
    Parse a list of character blocks. If expected_count is provided, read exactly that many.
    Otherwise, read until the next section header (player:/history:/items:/etc.) is encountered.
    """
    chars: List[Dict[str, Any]] = []
    count = expected_count

    # Fast path: if we know the exact count
    if count is not None:
        for _ in range(count):
            # Optional blank between characters is handled by reader
            char = _parse_char_block(r)
            chars.append(char)
        return chars

    # Flexible path: read until non 'name:' line is seen
    while True:
        peek = r.peek()
        if peek is None:
            break
        # Another character starts with 'name:'; otherwise stop and let caller handle line
        if not peek.text.startswith("name: "):
            break
        char = _parse_char_block(r)
        chars.append(char)

    if not chars:
        logger.warning("No characters parsed; continuing with empty list.")
    return chars


def _parse_player_block(r: _PushbackReader) -> Player:
    """
    Parse a single player block in legacy text format.

    Expected block structure (order is important, but some lines are optional):
        player: <id>
        money: <int>
        electricity: <int>
        n_active: <int>
        active_characters: <python-literal>
        items: <python-literal>          # optional, defaults to []
        characters: [<int>]              # optional count after colon; else inferred
        <character-block> x N
        <blank line>                      # optional separator
    """
    # player header
    ln_id, id_s = r.expect_prefix("player: ")
    player_id = _to_int(id_s, line_no=ln_id.no)

    ln_money, money_s = r.expect_prefix("money: ")
    money = _to_int(money_s, line_no=ln_money.no)

    ln_elec, elec_s = r.expect_prefix("electricity: ")
    electricity = _to_int(elec_s, line_no=ln_elec.no)

    ln_act, n_active_s = r.expect_prefix("n_active: ")
    n_active = _to_int(n_active_s, line_no=ln_act.no)

    ln_active_chars, active_chars_s = r.expect_prefix("active_characters: ")
    active_characters = _safe_literal(active_chars_s, default=[], line_no=ln_active_chars.no)
    if not isinstance(active_characters, list):
        logger.warning("active_characters is not a list; coercing to empty list.")
        active_characters = []

    # Optional items line
    items: List[Any] = []
    mat = r.match_prefix("items: ")
    if mat:
        ln_items, items_s = mat
        parsed = _safe_literal(items_s, default=[], line_no=ln_items.no)
        if isinstance(parsed, list):
            items = parsed
        else:
            logger.warning("items literal is not a list; ignoring.")

    # characters header; may be "characters:" or "characters: <count>"
    char_expected_count: Optional[int] = None
    mch = r.match_prefix("characters:")
    if mch is None:
        # also allow "characters: <count>"
        mch2 = r.match_prefix("characters: ")
        if mch2:
            _, rest = mch2
            rest = rest.strip()
            if rest:
                try:
                    char_expected_count = int(rest)
                except Exception:
                    logger.warning("characters: %r is not an int; will auto-detect.", rest)
    else:
        # plain "characters:" with no count
        pass

    # Parse character blocks
    char_list = _parse_character_list(r, expected_count=char_expected_count)

    # Construct Player (preserve original signature)
    return Player(
        player_id, char_list, money, electricity, active_characters, items, n_active
    )


def _parse_legacy_text(reader: _PushbackReader) -> Game:
    """Parse the complete legacy text save format into a Game."""
    # Magic header
    ln = reader.next()
    if ln is None or ln.text.strip() != "comprpg save file":
        raise SaveParseError("Not a valid 'comprpg' save file.", line_no=(ln.no if ln else None))

    # Optional "version:" line (ignored for legacy)
    if reader.match_prefix("version: "):
        pass  # reserved

    # Turn
    ln_turn, turn_s = reader.expect_prefix("turn: ")
    turn = _to_int(turn_s, line_no=ln_turn.no)

    # Optional explicit number of players
    num_players: Optional[int] = None
    m = reader.match_prefix("players: ")
    if m:
        ln_pl, pl_s = m
        try:
            num_players = int(pl_s.strip())
        except Exception:
            raise SaveParseError(f"Invalid players count: {pl_s}", line_no=ln_pl.no)

    players: List[Player] = []

    # Parse player blocks until we hit 'history' or EOF or we've read num_players
    while True:
        nxt = reader.peek()
        if nxt is None:
            break
        if nxt.text.startswith("history"):
            break
        if not nxt.text.startswith("player: "):
            # Skip any unexpected blank/comments; else fail hard
            if nxt.text.strip() == "" or nxt.text.strip().startswith("#"):
                reader.next()  # consume
                continue
            # If items/characters block continues here, that is a parse error
            raise SaveParseError("Expected 'player:' or 'history' section.", line_no=nxt.no, context=nxt.text)

        players.append(_parse_player_block(reader))
        # Optional blank separator
        _ = reader.match_prefix("")  # no-op

        if num_players is not None and len(players) >= num_players:
            break

    # History section
    reader.expect_prefix("history")
    history: List[Any] = []
    while True:
        ln = reader.next(skip_blank=False, skip_comments=True)
        if ln is None:
            break
        txt = ln.text.strip()
        if txt == "":
            continue
        # The old save had one python literal action per line
        history.append(_safe_literal(txt, default=txt, line_no=ln.no))

    return Game(players, turn, history)


# ---------------------------------------------------------------------------
# JSON format (new) — versioned, robust, checksummed (optional)
# ---------------------------------------------------------------------------

_JSON_VERSION = 1

def _game_to_dict(game: Game) -> Dict[str, Any]:
    def player_to_dict(p: Player) -> Dict[str, Any]:
        return {
            "id": getattr(p, "id", getattr(p, "player_id", None)),
            "money": getattr(p, "money", 0),
            "electricity": getattr(p, "electricity", 0),
            "n_active": getattr(p, "n_active", len(getattr(p, "active_characters", []) or [])),
            "active_characters": list(getattr(p, "active_characters", []) or []),
            "items": list(getattr(p, "items", []) or []),
            "characters": list(getattr(p, "characters", getattr(p, "char_list", [])) or []),
        }

    return {
        "format": "comprpg",
        "version": _JSON_VERSION,
        "turn": getattr(game, "turn", 0),
        "players": [player_to_dict(p) for p in getattr(game, "players", [])],
        "history": list(getattr(game, "history", [])),
    }


def _dict_to_game(data: Dict[str, Any]) -> Game:
    if data.get("format") != "comprpg":
        raise SaveParseError("JSON does not look like a 'comprpg' save (missing format=comprpg).")
    # Version gate for future migrations
    version = int(data.get("version", 0))
    if version != _JSON_VERSION:
        logger.warning("Loading JSON version %s (expected %s). Attempting best-effort parse.", version, _JSON_VERSION)

    turn = int(data.get("turn", 0))
    players: List[Player] = []
    for p in data.get("players", []):
        # Re-map to Player signature
        player_obj = Player(
            int(p.get("id", 0)),
            list(p.get("characters", [])),
            int(p.get("money", 0)),
            int(p.get("electricity", 0)),
            list(p.get("active_characters", [])),
            list(p.get("items", [])),
            int(p.get("n_active", 0)),
        )
        players.append(player_obj)
    history = list(data.get("history", []))
    return Game(players, turn, history)


def save_comprpg_game(game: Game, filename: Union[str, os.PathLike], *, fmt: str = "json", checksum: bool = True) -> None:
    """
    Save a Game to disk.
    fmt: "json" (default) or "text" (legacy compatible).
    checksum: for JSON, include 'sha256' field to aid integrity checks.
    """
    path = str(filename)

    if fmt.lower() == "json" or path.endswith(".json"):
        payload = _game_to_dict(game)
        blob = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if checksum:
            sha = _hash_bytes(blob)
            payload["sha256"] = sha
            blob = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

        with open(path, "wb") as f:
            f.write(blob)
        return

    if fmt.lower() == "text" or path.endswith(".sav"):
        # Legacy-like text format, but deterministic and safe
        with open(path, "w", encoding="utf-8") as f:
            f.write("comprpg save file\n")
            f.write("version: 1\n")
            f.write(f"turn: {getattr(game, 'turn', 0)}\n")
            f.write(f"players: {len(getattr(game, 'players', []))}\n\n")

            for p in getattr(game, "players", []):
                pid = getattr(p, "id", getattr(p, "player_id", 0))
                f.write(f"player: {pid}\n")
                f.write(f"money: {getattr(p, 'money', 0)}\n")
                f.write(f"electricity: {getattr(p, 'electricity', 0)}\n")
                f.write(f"n_active: {getattr(p, 'n_active', 0)}\n")
                f.write(f"active_characters: {list(getattr(p, 'active_characters', []) or [])}\n")
                f.write(f"items: {list(getattr(p, 'items', []) or [])}\n")
                chars = list(getattr(p, 'characters', getattr(p, 'char_list', [])) or [])
                f.write(f"characters: {len(chars)}\n")
                for c in chars:
                    f.write(f"name: {c.get('name','')}\n")
                    f.write(f"health: {int(c.get('health', 0))}\n")
                    f.write(f"defence: {int(c.get('defence', 0))}\n")
                    f.write(f"effects: {c.get('effects', [])}\n")
                    f.write(f"defeated: {bool(c.get('defeated', False))}\n")
                f.write("\n")

            f.write("history\n")
            for h in getattr(game, "history", []):
                # Text format stores python literals per line
                f.write(repr(h) + "\n")
        return

    raise ValueError(f"Unknown save format: {fmt}")


# ---------------------------------------------------------------------------
# Public Loader (backward compatible entry point)
# ---------------------------------------------------------------------------

def load_comprpg_game(filename: Union[str, os.PathLike]) -> Game:
    """
    Load a 'comprpg' save file.

    Supports:
      - Legacy text format (original file layout; more forgiving now)
      - JSON format (new): if file ends with .json or starts with '{'
    """
    path = str(filename)
    with open(path, "rb") as raw:
        head = raw.read(256)
        raw.seek(0)

        # Detect JSON by extension or first non-space char
        looks_json = path.endswith(".json") or bool(re.match(rb"\s*\{", head))
        if looks_json:
            try:
                data = json.load(raw)
            except Exception as e:
                raise SaveParseError(f"Invalid JSON save: {e}")
            # Optional checksum verification
            sha = data.pop("sha256", None)
            if sha:
                blob = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                calc = _hash_bytes(blob)
                if calc != sha:
                    logger.warning("Save checksum mismatch. Expected %s, got %s.", sha, calc)
            return _dict_to_game(data)

        # Legacy text format
        text = io.TextIOWrapper(raw, encoding="utf-8")
        reader = _PushbackReader(text)
        return _parse_legacy_text(reader)


# ---------------------------------------------------------------------------
# Optional: validation helpers (non-fatal, log warnings)
# ---------------------------------------------------------------------------

def validate_game(game: Game) -> None:
    """Run a handful of non-fatal validations; logs warnings for issues."""
    try:
        known_char_names = {c["name"] if isinstance(c, dict) else getattr(c, "name", None)
                            for c in (all_characters or [])}
    except Exception:
        known_char_names = set()

    try:
        known_items = set(all_items or [])
    except Exception:
        known_items = set()

    for p in getattr(game, "players", []):
        pid = getattr(p, "id", getattr(p, "player_id", "?"))
        chars = list(getattr(p, "characters", getattr(p, "char_list", [])) or [])
        for c in chars:
            nm = c.get("name", "")
            if known_char_names and nm not in known_char_names:
                logger.warning("Player %s has unknown character name: %r", pid, nm)
        for it in getattr(p, "items", []):
            if known_items and it not in known_items:
                logger.warning("Player %s has unknown item: %r", pid, it)
