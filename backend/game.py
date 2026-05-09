"""Game logic engine. Wraps GameState and provides methods for all
game actions: phase transitions, voting, scoring, role abilities."""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timezone
from typing import Optional

from .models import (
    Bill, CrisisEvent, Deal, FavorTransaction, GameState, Impact, Phase, Player,
    Role, ROLE_LABELS, VoteType,
)
from . import ai

MIN_PLAYERS = 6
MAX_PLAYERS = 10

# Длительность «слота» выступления в дебатах (сек); у цели Спикера — половина.
DEBATE_SLOT_SECONDS_FULL = 45
DEBATE_SLOT_SECONDS_HALVED = 22

TIMER_DURATIONS = {
    Phase.BILL_REVEAL: 120,
    Phase.NEGOTIATION: 180,
    Phase.DEBATE: 300,
    Phase.VOTING: 120,
    Phase.BREAK: 300,
}

PHASE_LABELS = {
    Phase.LOBBY: "Ожидание игроков",
    Phase.SETUP: "Подготовка игры…",
    Phase.BILL_REVEAL: "Вынос законопроекта",
    Phase.NEGOTIATION: "Переговоры",
    Phase.DEBATE: "Дебаты",
    Phase.VOTING: "Голосование",
    Phase.RESULT: "Результат",
    Phase.BREAK: "Перерыв",
    Phase.CRISIS: "Кризисное событие",
    Phase.REVEAL: "Раскрытие",
    Phase.FINISHED: "Игра окончена",
}


def role_set_for_player_count(n: int) -> list[Role]:
    """Мультимножество ролей по таблице game_design.md (6–10 игроков)."""
    base = [
        Role.SPEAKER,
        Role.JOURNALIST,
        Role.LOBBYIST,
        Role.INDEPENDENT,
        Role.OPPOSITION,
        Role.REVISIONIST,
    ]
    if n == 6:
        roles = list(base)
    elif n == 7:
        roles = base + [Role.INVESTIGATOR]
    elif n == 8:
        roles = base + [Role.INVESTIGATOR, Role.FIXER]
    elif n == 9:
        roles = base + [Role.INVESTIGATOR, Role.FIXER, Role.PLAIN]
    elif n == 10:
        roles = base + [Role.INVESTIGATOR, Role.FIXER, Role.PLAIN, Role.PLAIN]
    else:
        raise ValueError(f"Unsupported player count: {n}")
    if len(roles) != n:
        raise ValueError(f"Internal role set size mismatch for n={n}")
    return roles


def initial_favor_tokens(role: Role) -> int:
    if role == Role.LOBBYIST:
        return 6
    if role == Role.PLAIN:
        return 4
    if role == Role.INDEPENDENT:
        return 0
    return 3


class GameEngine:
    def __init__(self) -> None:
        self.state = GameState()
        self.forced_public: dict[int, set[str]] = {}
        self._revote_old_passed: Optional[bool] = None
        self._pending_deal: Optional[dict] = None

    # ------------------------------------------------------------------
    # Lobby
    # ------------------------------------------------------------------

    def add_player(self, name: str) -> tuple[bool, str]:
        if self.state.phase != Phase.LOBBY:
            existing = self.state.get_player(name)
            if existing:
                return True, "reconnected"
            return False, "Игра уже началась"
        if self.state.get_player(name):
            return True, "reconnected"
        if len(self.state.players) >= MAX_PLAYERS:
            return False, f"Максимум {MAX_PLAYERS} игроков"
        self.state.players.append(Player(name=name, role=Role.SPEAKER))
        return True, "ok"

    def remove_player(self, name: str) -> bool:
        if self.state.phase != Phase.LOBBY:
            return False
        self.state.players = [p for p in self.state.players if p.name != name]
        return True

    # ------------------------------------------------------------------
    # Game start (async — calls AI)
    # ------------------------------------------------------------------

    async def start_game(self) -> dict:
        n = len(self.state.players)
        if n < MIN_PLAYERS or n > MAX_PLAYERS:
            return {
                "error": f"Нужно от {MIN_PLAYERS} до {MAX_PLAYERS} игроков (сейчас {n})",
            }

        self.state.phase = Phase.SETUP
        self.state.favor_transactions = []
        self.state.debate_halve_target = None

        for player in self.state.players:
            player.score = 0
            player.interest = ""
            player.ability_used = False
            player.revealed = False
            player.rebellious_votes = 0
            player.journalist_target = None
            player.journalist_known_interest = None

        roles = role_set_for_player_count(n)
        random.shuffle(roles)
        for player, role in zip(self.state.players, roles):
            player.role = role
            player.tokens = initial_favor_tokens(role)

        journalist = self._player_with_role(Role.JOURNALIST)
        if journalist:
            others = [p for p in self.state.players if p.name != journalist.name]
            target = random.choice(others)
            journalist.journalist_target = target.name

        interests, bills = await asyncio.to_thread(
            ai.generate_interests_and_bills, self.state.players,
        )

        for player in self.state.players:
            player.interest = interests.get(player.name, "")

        if journalist and journalist.journalist_target:
            t = self.state.get_player(journalist.journalist_target)
            if t:
                journalist.journalist_known_interest = t.interest

        vote_types = [VoteType.PUBLIC] * 3 + [VoteType.ANONYMOUS] * 3
        random.shuffle(vote_types)
        for bill, vt in zip(bills, vote_types):
            bill.vote_type = vt

        self.state.bills = bills
        self.state.current_bill_index = 0
        self.state.phase = Phase.BILL_REVEAL
        return {"phase": Phase.BILL_REVEAL.value}

    # ------------------------------------------------------------------
    # Phase transitions
    # ------------------------------------------------------------------

    def advance_phase(self) -> dict:
        phase = self.state.phase

        if phase == Phase.BILL_REVEAL:
            self.state.phase = Phase.NEGOTIATION
        elif phase == Phase.NEGOTIATION:
            self._pending_deal = None
            self.state.debate_halve_target = None
            self.state.phase = Phase.DEBATE
        elif phase == Phase.DEBATE:
            self.state.debate_halve_target = None
            self.state.phase = Phase.VOTING
        elif phase == Phase.VOTING:
            result = self._calculate_bill_result()
            self.state.phase = Phase.RESULT
            return {
                "phase": Phase.RESULT.value,
                "timer_seconds": 0,
                "result": result,
            }
        elif phase == Phase.RESULT:
            return self._advance_from_result()
        elif phase == Phase.BREAK:
            return self._advance_from_break()
        elif phase == Phase.CRISIS:
            self.state.current_bill_index += 1
            self.state.phase = Phase.BILL_REVEAL
        elif phase == Phase.REVEAL:
            self.state.phase = Phase.FINISHED
        else:
            return {"error": f"Невозможно продвинуть фазу из {phase.value}"}

        timer = self._get_timer_for_phase(self.state.phase)
        self.state.timer_seconds = timer
        self.state.timer_phase = self.state.phase
        return {"phase": self.state.phase.value, "timer_seconds": timer}

    def _advance_from_result(self) -> dict:
        idx = self.state.current_bill_index
        if idx in (1, 3):
            self.state.phase = Phase.BREAK
            t = TIMER_DURATIONS[Phase.BREAK]
            self.state.timer_seconds = t
            return {"phase": Phase.BREAK.value, "timer_seconds": t}
        if idx == 5:
            self.state.phase = Phase.REVEAL
            return {"phase": Phase.REVEAL.value, "timer_seconds": 0}
        self.state.current_bill_index += 1
        self.state.phase = Phase.BILL_REVEAL
        t = TIMER_DURATIONS[Phase.BILL_REVEAL]
        self.state.timer_seconds = t
        return {"phase": Phase.BILL_REVEAL.value, "timer_seconds": t}

    def _advance_from_break(self) -> dict:
        idx = self.state.current_bill_index
        if idx == 3:
            self.state.phase = Phase.CRISIS
            return {"phase": Phase.CRISIS.value, "timer_seconds": 0}
        self.state.current_bill_index += 1
        self.state.phase = Phase.BILL_REVEAL
        t = TIMER_DURATIONS[Phase.BILL_REVEAL]
        self.state.timer_seconds = t
        return {"phase": Phase.BILL_REVEAL.value, "timer_seconds": t}

    # ------------------------------------------------------------------
    # AI-dependent phases
    # ------------------------------------------------------------------

    async def generate_crisis_event(self) -> dict:
        crisis = await asyncio.to_thread(ai.generate_crisis)
        self.state.crisis = crisis
        self.state.crisis_active = True
        return {
            "narrative": crisis.narrative,
            "rule": crisis.rule,
            "rule_id": crisis.rule_id,
        }

    async def generate_reveal_summaries(self) -> dict:
        self._calculate_final_scores()
        summaries = await asyncio.to_thread(
            ai.generate_reveal, self.state.players, self.state.bills,
        )
        self.state.reveal_summaries = summaries
        self._determine_winner()
        return {
            "summaries": summaries,
            "winner": self.state.winner,
        }

    # ------------------------------------------------------------------
    # Player actions
    # ------------------------------------------------------------------

    def submit_vote(self, player_name: str, vote: str) -> dict:
        if self.state.phase != Phase.VOTING:
            return {"error": "Сейчас не фаза голосования"}
        bill = self.state.current_bill()
        if bill is None:
            return {"error": "Нет текущего законопроекта"}
        if vote not in ("yes", "no"):
            return {"error": "Голос должен быть 'yes' или 'no'"}
        player = self.state.get_player(player_name)
        if player is None:
            return {"error": "Игрок не найден"}
        if player_name in bill.votes:
            return {"error": "Вы уже проголосовали"}

        bill.votes[player_name] = vote

        if len(bill.votes) == len(self.state.players):
            result = self._calculate_bill_result()
            self.state.phase = Phase.RESULT
            return {"all_voted": True, "result": result}
        return {"all_voted": False, "votes_in": len(bill.votes)}

    def use_ability(self, player_name: str, target: str | None = None) -> dict:
        player = self.state.get_player(player_name)
        if player is None:
            return {"error": "Игрок не найден"}
        if player.ability_used:
            return {"error": "Способность уже использована"}
        if self._abilities_blocked():
            return {"error": "Способности заблокированы кризисом"}

        dispatch = {
            Role.JOURNALIST: self._use_journalist,
            Role.INVESTIGATOR: self._use_investigator,
            Role.SPEAKER: self._use_speaker,
            Role.FIXER: self._use_fixer,
            Role.REVISIONIST: self._use_revisionist,
        }
        handler = dispatch.get(player.role)
        if handler is None:
            return {"error": "У этой роли нет активируемой способности"}
        if handler in (self._use_fixer, self._use_revisionist):
            return handler(player)
        return handler(player, target)

    def _use_journalist(self, player: Player, target: str | None = None) -> dict:
        if self.state.phase not in (Phase.BILL_REVEAL, Phase.NEGOTIATION, Phase.DEBATE):
            return {"error": "Можно раскрыть только во время фаз билля"}
        target_player = self.state.get_player(player.journalist_target or "")
        if target_player is None:
            return {"error": "Цель не найдена"}
        player.ability_used = True
        target_player.revealed = True
        target_player.score -= 1
        return {
            "action": "journalist_reveal",
            "player": player.name,
            "target": target_player.name,
            "interest": target_player.interest,
        }

    def _use_investigator(self, player: Player, target: str | None = None) -> dict:
        if self.state.phase != Phase.DEBATE:
            return {"error": "Можно только во время дебатов"}
        if not target:
            return {"error": "Укажите цель"}
        target_player = self.state.get_player(target)
        if target_player is None:
            return {"error": "Цель не найдена"}
        player.ability_used = True
        idx = self.state.current_bill_index
        self.forced_public.setdefault(idx, set()).add(target)
        return {
            "action": "investigator_declare",
            "player": player.name,
            "target": target,
        }

    def _use_speaker(self, player: Player, target: str | None = None) -> dict:
        if self.state.phase != Phase.DEBATE:
            return {"error": "Можно только во время дебатов"}
        if not target:
            return {"error": "Укажите цель"}
        if self.state.get_player(target) is None:
            return {"error": "Цель не найдена"}
        player.ability_used = True
        self.state.debate_halve_target = target
        return {
            "action": "speaker_cut",
            "player": player.name,
            "target": target,
        }

    def _use_fixer(self, player: Player) -> dict:
        if self.state.phase != Phase.NEGOTIATION:
            return {"error": "Фиксер может заблокировать закон только в фазе переговоров"}
        bill = self.state.current_bill()
        if bill is None:
            return {"error": "Нет текущего законопроекта"}
        player.ability_used = True
        bill.skipped = True
        self.state.phase = Phase.RESULT
        return {
            "action": "fixer_skip",
            "player": player.name,
            "bill_index": bill.index,
            "bill_title": bill.title,
        }

    def _use_revisionist(self, player: Player) -> dict:
        if self.state.phase != Phase.RESULT:
            return {"error": "Можно только после объявления результата"}
        bill = self.state.current_bill()
        if bill is None or bill.skipped:
            return {"error": "Невозможно для пропущенного билля"}
        player.ability_used = True
        self._revote_old_passed = bill.passed
        self._undo_bill_scores(bill)
        old_type = bill.vote_type
        bill.vote_type = (
            VoteType.ANONYMOUS if old_type == VoteType.PUBLIC else VoteType.PUBLIC
        )
        bill.votes = {}
        bill.passed = None
        self.state.phase = Phase.VOTING
        return {
            "action": "revisionist_revote",
            "player": player.name,
            "bill_index": bill.index,
            "new_vote_type": bill.vote_type.value,
        }

    # ------------------------------------------------------------------
    # Deals with the Opposition
    # ------------------------------------------------------------------

    def propose_deal(self, proposer_name: str) -> dict:
        if self.state.phase != Phase.NEGOTIATION:
            return {"error": "Сделки только во время переговоров"}
        proposer = self.state.get_player(proposer_name)
        if proposer is None:
            return {"error": "Игрок не найден"}
        if proposer.role == Role.INDEPENDENT:
            return {"error": "Независимый не участвует в сделках"}
        if proposer.tokens < 2:
            return {"error": "Нужно минимум 2 токена"}
        if self._tokens_frozen():
            return {"error": "Токены заморожены кризисом"}
        bill = self.state.current_bill()
        if bill is None:
            return {"error": "Нет текущего законопроекта"}
        if any(d.bill_index == bill.index for d in self.state.deals):
            return {"error": "Сделка по этому биллю уже предложена"}
        self._pending_deal = {
            "proposer": proposer_name,
            "bill_index": bill.index,
        }
        return {
            "action": "deal_proposed",
            "proposer": proposer_name,
            "bill_index": bill.index,
        }

    def transfer_tokens(self, sender_name: str, receiver_name: str, amount: int) -> dict:
        if self.state.phase != Phase.NEGOTIATION:
            return {"error": "Передача токенов только во время переговоров"}
        if self._tokens_frozen():
            return {"error": "Токены заморожены кризисом"}
        sender = self.state.get_player(sender_name)
        receiver = self.state.get_player(receiver_name)
        if not sender or not receiver:
            return {"error": "Игрок не найден"}
        if sender_name == receiver_name:
            return {"error": "Нельзя передать токены себе"}
        if sender.role == Role.INDEPENDENT or receiver.role == Role.INDEPENDENT:
            return {"error": "Независимый не участвует в обмене токенами"}
        if amount < 1:
            return {"error": "Минимум 1 токен"}
        if sender.tokens < amount:
            return {"error": "Недостаточно токенов"}
        sender.tokens -= amount
        receiver.tokens += amount
        bill = self.state.current_bill()
        self.state.favor_transactions.append(
            FavorTransaction(
                from_name=sender_name,
                to_name=receiver_name,
                amount=amount,
                bill_index=bill.index if bill else self.state.current_bill_index,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
        )
        return {
            "action": "token_transfer",
            "sender": sender_name,
            "receiver": receiver_name,
            "amount": amount,
        }

    def respond_deal(self, accepted: bool) -> dict:
        if self._pending_deal is None:
            return {"error": "Нет активного предложения"}
        proposer_name = self._pending_deal["proposer"]
        bill_index = self._pending_deal["bill_index"]
        deal = Deal(bill_index=bill_index, proposer=proposer_name, accepted=accepted)
        self.state.deals.append(deal)
        if accepted:
            proposer = self.state.get_player(proposer_name)
            opposition = self._player_with_role(Role.OPPOSITION)
            if proposer and opposition:
                proposer.tokens -= 2
                opposition.tokens += 2
            if opposition:
                self.forced_public.setdefault(bill_index, set()).add(opposition.name)
        self._pending_deal = None
        return {
            "action": "deal_response",
            "proposer": proposer_name,
            "accepted": accepted,
            "bill_index": bill_index,
        }

    # ------------------------------------------------------------------
    # Scoring
    # ------------------------------------------------------------------

    def _calculate_bill_result(self) -> dict:
        bill = self.state.current_bill()
        if bill is None or bill.skipped:
            return {"bill_index": bill.index if bill else -1, "skipped": True}

        yes_count = sum(1 for v in bill.votes.values() if v == "yes")
        no_count = sum(1 for v in bill.votes.values() if v == "no")
        bill.passed = yes_count > no_count

        for p in self.state.players:
            impact = bill.impacts.get(p.name, Impact.NEUTRAL)
            if (impact == Impact.HELPS and bill.passed) or (
                impact == Impact.HURTS and not bill.passed
            ):
                p.score += 3

        opposition = self._player_with_role(Role.OPPOSITION)
        if opposition and not bill.passed:
            bonus = 4 if self._double_opposition() else 2
            opposition.score += bonus

        independent = self._player_with_role(Role.INDEPENDENT)
        if independent and independent.name in bill.votes:
            majority = "yes" if bill.passed else "no"
            if bill.votes[independent.name] != majority:
                independent.score += 2
                independent.rebellious_votes += 1

        if opposition:
            deal = next(
                (d for d in self.state.deals if d.bill_index == bill.index and d.accepted),
                None,
            )
            if deal:
                opp_vote = bill.votes.get(opposition.name)
                deal.fulfilled = opp_vote == "yes"
                if opp_vote == "no":
                    opposition.score -= 3

        if self._revote_old_passed is not None:
            if bill.passed != self._revote_old_passed:
                rev = self._player_with_role(Role.REVISIONIST)
                if rev:
                    rev.score += 2
            self._revote_old_passed = None

        return {
            "bill_index": bill.index,
            "bill_title": bill.title,
            "passed": bill.passed,
            "yes_votes": yes_count,
            "no_votes": no_count,
            "vote_display": self._get_vote_display(bill),
            "scores": {p.name: p.score for p in self.state.players},
        }

    def _undo_bill_scores(self, bill: Bill) -> None:
        if bill.passed is None:
            return
        for p in self.state.players:
            impact = bill.impacts.get(p.name, Impact.NEUTRAL)
            if (impact == Impact.HELPS and bill.passed) or (
                impact == Impact.HURTS and not bill.passed
            ):
                p.score -= 3

        opposition = self._player_with_role(Role.OPPOSITION)
        if opposition and not bill.passed:
            bonus = 4 if self._double_opposition() else 2
            opposition.score -= bonus

        independent = self._player_with_role(Role.INDEPENDENT)
        if independent and independent.name in bill.votes:
            majority = "yes" if bill.passed else "no"
            if bill.votes[independent.name] != majority:
                independent.score -= 2
                independent.rebellious_votes -= 1

        if opposition:
            deal = next(
                (d for d in self.state.deals if d.bill_index == bill.index and d.accepted),
                None,
            )
            if deal:
                if deal.fulfilled is False:
                    opposition.score += 3
                deal.fulfilled = None

    def _calculate_final_scores(self) -> None:
        for p in self.state.players:
            p.score += p.tokens
        independent = self._player_with_role(Role.INDEPENDENT)
        if independent and independent.rebellious_votes >= 3:
            independent.score += 3

    def _determine_winner(self) -> None:
        ranked = sorted(
            self.state.players,
            key=lambda p: (p.score, self._bills_aligned(p), p.tokens),
            reverse=True,
        )
        self.state.winner = ranked[0].name if ranked else None

    def _bills_aligned(self, player: Player) -> int:
        count = 0
        for b in self.state.bills:
            if b.skipped or b.passed is None:
                continue
            impact = b.impacts.get(player.name, Impact.NEUTRAL)
            if (impact == Impact.HELPS and b.passed) or (
                impact == Impact.HURTS and not b.passed
            ):
                count += 1
        return count

    def _get_vote_display(self, bill: Bill) -> dict:
        forced = self.forced_public.get(bill.index, set())
        is_public = bill.vote_type == VoteType.PUBLIC
        if self._all_public_crisis():
            is_public = True
        display: dict[str, str] = {}
        for name, vote in bill.votes.items():
            display[name] = vote if (is_public or name in forced) else "hidden"
        return display

    # ------------------------------------------------------------------
    # State serialization
    # ------------------------------------------------------------------

    def get_session_number(self) -> int:
        idx = self.state.current_bill_index
        if idx < 2:
            return 1
        if idx < 4:
            return 2
        return 3

    def get_state_for_screen(self) -> dict:
        bill = self.state.current_bill()
        bill_data = None
        if bill and self.state.phase not in (Phase.LOBBY, Phase.SETUP, Phase.FINISHED):
            bill_data = {
                "index": bill.index,
                "title": bill.title,
                "text": bill.text,
                "passed": bill.passed,
                "skipped": bill.skipped,
                "vote_type": (
                    bill.vote_type.value
                    if self.state.phase in (Phase.VOTING, Phase.RESULT)
                    else "hidden"
                ),
                "votes_in": len(bill.votes),
                "total_voters": len(self.state.players),
            }
            if self.state.phase == Phase.RESULT and not bill.skipped:
                bill_data["vote_display"] = self._get_vote_display(bill)
                bill_data["yes_votes"] = sum(1 for v in bill.votes.values() if v == "yes")
                bill_data["no_votes"] = sum(1 for v in bill.votes.values() if v == "no")

        crisis_data = None
        if self.state.crisis and self.state.phase in (
            Phase.CRISIS, Phase.BILL_REVEAL, Phase.NEGOTIATION,
            Phase.DEBATE, Phase.VOTING, Phase.RESULT,
        ):
            crisis_data = {
                "narrative": self.state.crisis.narrative,
                "rule": self.state.crisis.rule,
            }

        reveal_data = None
        if self.state.phase in (Phase.REVEAL, Phase.FINISHED):
            reveal_data = {
                "summaries": self.state.reveal_summaries,
                "interests": {p.name: p.interest for p in self.state.players},
                "winner": self.state.winner,
            }

        return {
            "phase": self.state.phase.value,
            "phase_label": PHASE_LABELS.get(self.state.phase, ""),
            "session": self.get_session_number(),
            "bill": bill_data,
            "players": [
                {
                    "name": p.name,
                    "role_label": ROLE_LABELS[p.role],
                    "score": p.score,
                    "revealed": p.revealed,
                    "interest": p.interest if p.revealed else None,
                }
                for p in self.state.players
            ],
            "timer_seconds": self.state.timer_seconds,
            "crisis": crisis_data,
            "reveal": reveal_data,
        }

    def get_state_for_player(self, name: str) -> dict:
        player = self.state.get_player(name)
        if player is None:
            return {"error": "Игрок не найден"}

        bill = self.state.current_bill()
        bill_data = None
        if bill and self.state.phase not in (Phase.LOBBY, Phase.SETUP, Phase.FINISHED):
            bill_data = {
                "index": bill.index,
                "title": bill.title,
                "text": bill.text,
                "impact": bill.impacts.get(name, Impact.NEUTRAL).value,
                "skipped": bill.skipped,
                "passed": bill.passed,
                "vote_type": (
                    bill.vote_type.value
                    if self.state.phase in (Phase.VOTING, Phase.RESULT)
                    else "hidden"
                ),
                "my_vote": bill.votes.get(name),
                "votes_in": len(bill.votes),
                "total_voters": len(self.state.players),
            }
            if self.state.phase == Phase.RESULT and not bill.skipped:
                bill_data["vote_display"] = self._get_vote_display(bill)
                bill_data["yes_votes"] = sum(1 for v in bill.votes.values() if v == "yes")
                bill_data["no_votes"] = sum(1 for v in bill.votes.values() if v == "no")

        journalist_info = None
        if player.role == Role.JOURNALIST and player.journalist_target:
            journalist_info = {
                "target": player.journalist_target,
                "known_interest": player.journalist_known_interest,
            }

        debate_slot = None
        if self.state.phase == Phase.DEBATE:
            debate_slot = (
                DEBATE_SLOT_SECONDS_HALVED
                if self.state.debate_halve_target == name
                else DEBATE_SLOT_SECONDS_FULL
            )

        return {
            "phase": self.state.phase.value,
            "phase_label": PHASE_LABELS.get(self.state.phase, ""),
            "session": self.get_session_number(),
            "name": player.name,
            "role": player.role.value,
            "role_label": ROLE_LABELS[player.role],
            "interest": player.interest,
            "score": player.score,
            "tokens": player.tokens,
            "ability_used": player.ability_used,
            "bill": bill_data,
            "actions": self._get_available_actions(player),
            "journalist_info": journalist_info,
            "timer_seconds": self.state.timer_seconds,
            "debate_slot_seconds": debate_slot,
            "debate_halve_target": self.state.debate_halve_target,
            "crisis": (
                {"narrative": self.state.crisis.narrative, "rule": self.state.crisis.rule}
                if self.state.crisis and self.state.crisis_active
                else None
            ),
            "players": [
                {"name": p.name, "role_label": ROLE_LABELS[p.role], "score": p.score}
                for p in self.state.players
            ],
            "pending_deal": (
                self._pending_deal
                if player.role == Role.OPPOSITION and self._pending_deal
                else None
            ),
            "reveal": (
                {
                    "summaries": self.state.reveal_summaries,
                    "interests": {p.name: p.interest for p in self.state.players},
                    "winner": self.state.winner,
                }
                if self.state.phase in (Phase.REVEAL, Phase.FINISHED)
                else None
            ),
            "min_players": MIN_PLAYERS,
            "max_players": MAX_PLAYERS,
        }

    def get_state_for_master(self) -> dict:
        bill = self.state.current_bill()
        bill_data = None
        if bill:
            bill_data = {
                "index": bill.index,
                "title": bill.title,
                "text": bill.text,
                "impacts": {n: i.value for n, i in bill.impacts.items()},
                "vote_type": bill.vote_type.value,
                "votes": dict(bill.votes),
                "passed": bill.passed,
                "skipped": bill.skipped,
                "votes_in": len(bill.votes),
                "total_voters": len(self.state.players),
            }

        return {
            "phase": self.state.phase.value,
            "phase_label": PHASE_LABELS.get(self.state.phase, ""),
            "session": self.get_session_number(),
            "bill": bill_data,
            "players": [
                {
                    "name": p.name,
                    "role": p.role.value,
                    "role_label": ROLE_LABELS[p.role],
                    "interest": p.interest,
                    "score": p.score,
                    "tokens": p.tokens,
                    "ability_used": p.ability_used,
                    "revealed": p.revealed,
                    "rebellious_votes": p.rebellious_votes,
                }
                for p in self.state.players
            ],
            "deals": [
                {
                    "bill_index": d.bill_index,
                    "proposer": d.proposer,
                    "accepted": d.accepted,
                    "fulfilled": d.fulfilled,
                }
                for d in self.state.deals
            ],
            "crisis": (
                {
                    "narrative": self.state.crisis.narrative,
                    "rule": self.state.crisis.rule,
                    "rule_id": self.state.crisis.rule_id,
                }
                if self.state.crisis
                else None
            ),
            "timer_seconds": self.state.timer_seconds,
            "reveal_summaries": self.state.reveal_summaries,
            "winner": self.state.winner,
            "player_count": len(self.state.players),
            "min_players": MIN_PLAYERS,
            "max_players": MAX_PLAYERS,
            "can_start_game": (
                self.state.phase == Phase.LOBBY
                and MIN_PLAYERS <= len(self.state.players) <= MAX_PLAYERS
            ),
            "pending_deal": self._pending_deal,
            "favor_transactions": [
                {
                    "from_name": t.from_name,
                    "to_name": t.to_name,
                    "amount": t.amount,
                    "bill_index": t.bill_index,
                    "timestamp": t.timestamp,
                }
                for t in self.state.favor_transactions
            ],
        }

    def _get_available_actions(self, player: Player) -> list[str]:
        actions: list[str] = []
        phase = self.state.phase
        bill = self.state.current_bill()

        if phase == Phase.VOTING and bill and player.name not in bill.votes:
            actions.append("vote")

        if not player.ability_used and not self._abilities_blocked():
            r = player.role
            if r == Role.JOURNALIST and phase in (Phase.BILL_REVEAL, Phase.NEGOTIATION, Phase.DEBATE):
                actions.append("use_ability")
            elif r == Role.INVESTIGATOR and phase == Phase.DEBATE:
                actions.append("use_ability")
            elif r == Role.SPEAKER and phase == Phase.DEBATE:
                actions.append("use_ability")
            elif r == Role.FIXER and phase == Phase.NEGOTIATION:
                actions.append("use_ability")
            elif r == Role.REVISIONIST and phase == Phase.RESULT:
                if bill and not bill.skipped:
                    actions.append("use_ability")

        if phase == Phase.NEGOTIATION and player.role != Role.INDEPENDENT:
            if player.tokens >= 1 and not self._tokens_frozen():
                actions.append("transfer_tokens")
            if (
                player.role != Role.OPPOSITION
                and player.tokens >= 2
                and bill
                and not self._tokens_frozen()
                and not any(d.bill_index == bill.index for d in self.state.deals)
                and self._pending_deal is None
            ):
                actions.append("propose_deal")

        if player.role == Role.OPPOSITION and self._pending_deal is not None:
            actions.append("respond_deal")

        return actions

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _player_with_role(self, role: Role) -> Player | None:
        return next((p for p in self.state.players if p.role == role), None)

    def _in_session3(self) -> bool:
        return self.state.current_bill_index >= 4

    def _abilities_blocked(self) -> bool:
        return (
            self.state.crisis_active
            and self.state.crisis is not None
            and self.state.crisis.rule_id == "no_abilities"
            and self._in_session3()
        )

    def _tokens_frozen(self) -> bool:
        return (
            self.state.crisis_active
            and self.state.crisis is not None
            and self.state.crisis.rule_id == "freeze_tokens"
            and self._in_session3()
        )

    def _all_public_crisis(self) -> bool:
        return (
            self.state.crisis_active
            and self.state.crisis is not None
            and self.state.crisis.rule_id == "all_public"
            and self._in_session3()
        )

    def _double_opposition(self) -> bool:
        # Базовая таблица очков: +2 за провал; при кризисе double_opposition — +4 (см. crisis.txt).
        return (
            self.state.crisis_active
            and self.state.crisis is not None
            and self.state.crisis.rule_id == "double_opposition"
            and self._in_session3()
        )

    def _get_timer_for_phase(self, phase: Phase) -> int:
        base = TIMER_DURATIONS.get(phase, 0)
        if (
            phase == Phase.DEBATE
            and self.state.crisis_active
            and self.state.crisis is not None
            and self.state.crisis.rule_id == "short_debate"
            and self._in_session3()
        ):
            base //= 2
        return base

    def reset(self) -> None:
        self.__init__()  # type: ignore[misc]
