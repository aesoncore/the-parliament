"""Persist GameEngine state to a JSON file so the game survives server restarts."""

from __future__ import annotations

import json
from dataclasses import fields, is_dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .game import GameEngine

from .models import (
    Bill, CrisisEvent, Deal, FavorTransaction, GameState, Impact, Phase, Player,
    Role, VoteType,
)

STATE_FILE = Path(__file__).resolve().parent.parent / "game_state.json"


# ------------------------------------------------------------------
# Serialization
# ------------------------------------------------------------------

def _serialize(obj: object) -> object:
    """Recursively convert dataclasses / enums to JSON-compatible types."""
    if isinstance(obj, Enum):
        return obj.value
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _serialize(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, dict):
        return {str(k): _serialize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_serialize(item) for item in obj]
    if isinstance(obj, set):
        return sorted(_serialize(item) for item in obj)
    return obj


def save(engine: GameEngine) -> None:
    data = {
        "game_state": _serialize(engine.state),
        "forced_public": {str(k): sorted(v) for k, v in engine.forced_public.items()},
        "revote_old_passed": engine._revote_old_passed,
        "pending_deal": engine._pending_deal,
    }
    STATE_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ------------------------------------------------------------------
# Deserialization
# ------------------------------------------------------------------

def _restore_player(d: dict) -> Player:
    return Player(
        name=d["name"],
        role=Role(d["role"]),
        interest=d.get("interest", ""),
        score=d.get("score", 0),
        tokens=d.get("tokens", 0),
        ability_used=d.get("ability_used", False),
        journalist_target=d.get("journalist_target"),
        journalist_known_interest=d.get("journalist_known_interest"),
        revealed=d.get("revealed", False),
        rebellious_votes=d.get("rebellious_votes", 0),
    )


def _restore_bill(d: dict) -> Bill:
    impacts: dict[str, Impact] = {}
    for name, val in d.get("impacts", {}).items():
        try:
            impacts[name] = Impact(val)
        except ValueError:
            impacts[name] = Impact.NEUTRAL
    return Bill(
        index=d["index"],
        title=d["title"],
        text=d["text"],
        impacts=impacts,
        vote_type=VoteType(d.get("vote_type", "public")),
        votes=d.get("votes", {}),
        passed=d.get("passed"),
        skipped=d.get("skipped", False),
    )


def _restore_deal(d: dict) -> Deal:
    return Deal(
        bill_index=d["bill_index"],
        proposer=d["proposer"],
        accepted=d.get("accepted", False),
        fulfilled=d.get("fulfilled"),
    )


def _restore_crisis(d: dict | None) -> CrisisEvent | None:
    if d is None:
        return None
    return CrisisEvent(
        narrative=d["narrative"],
        rule=d["rule"],
        rule_id=d["rule_id"],
    )


def _restore_favor_transaction(d: dict) -> FavorTransaction:
    return FavorTransaction(
        from_name=d["from_name"],
        to_name=d["to_name"],
        amount=int(d["amount"]),
        bill_index=int(d["bill_index"]),
        timestamp=d.get("timestamp", ""),
    )


def load(engine: GameEngine) -> bool:
    """Restore engine state from disk. Returns True on success."""
    if not STATE_FILE.exists():
        return False
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        print(f"[persistence] Cannot read {STATE_FILE}: {exc}")
        return False

    try:
        gs = data["game_state"]
        engine.state = GameState(
            players=[_restore_player(p) for p in gs.get("players", [])],
            phase=Phase(gs["phase"]),
            bills=[_restore_bill(b) for b in gs.get("bills", [])],
            current_bill_index=gs.get("current_bill_index", -1),
            deals=[_restore_deal(d) for d in gs.get("deals", [])],
            crisis=_restore_crisis(gs.get("crisis")),
            crisis_active=gs.get("crisis_active", False),
            reveal_summaries=gs.get("reveal_summaries", {}),
            winner=gs.get("winner"),
            timer_seconds=gs.get("timer_seconds", 0),
            timer_phase=Phase(gs["timer_phase"]) if gs.get("timer_phase") else None,
            favor_transactions=[
                _restore_favor_transaction(t)
                for t in gs.get("favor_transactions", [])
            ],
            debate_halve_target=gs.get("debate_halve_target"),
        )
        engine.forced_public = {
            int(k): set(v) for k, v in data.get("forced_public", {}).items()
        }
        engine._revote_old_passed = data.get("revote_old_passed")
        engine._pending_deal = data.get("pending_deal")
        print(f"[persistence] Game restored — phase={engine.state.phase.value}, "
              f"{len(engine.state.players)} players")
        return True
    except Exception as exc:
        print(f"[persistence] Failed to restore state: {exc}")
        return False


def clear() -> None:
    """Delete the saved state file."""
    if STATE_FILE.exists():
        STATE_FILE.unlink()
        print("[persistence] Saved state cleared")
