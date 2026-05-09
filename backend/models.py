from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class Role(str, Enum):
    SPEAKER = "speaker"           # 🎙️ Спикер
    JOURNALIST = "journalist"     # 📰 Журналист
    LOBBYIST = "lobbyist"         # 💰 Лоббист
    INVESTIGATOR = "investigator" # 🔀 Следак
    INDEPENDENT = "independent"   # 🚫 Независимый
    REVISIONIST = "revisionist"   # ⚖️ Ревизионист
    OPPOSITION = "opposition"     # 🗡️ Оппозиционер
    FIXER = "fixer"               # 🤝 Фиксер
    PLAIN = "plain"               # 🏛️ Рядовой политик


ROLE_LABELS = {
    Role.SPEAKER: "🎙️ Спикер",
    Role.JOURNALIST: "📰 Журналист",
    Role.LOBBYIST: "💰 Лоббист",
    Role.INVESTIGATOR: "🔀 Следак",
    Role.INDEPENDENT: "🚫 Независимый",
    Role.REVISIONIST: "⚖️ Ревизионист",
    Role.OPPOSITION: "🗡️ Оппозиционер",
    Role.FIXER: "🤝 Фиксер",
    Role.PLAIN: "🏛️ Рядовой политик",
}


class Phase(str, Enum):
    LOBBY = "lobby"                    # ожидание игроков
    SETUP = "setup"                    # генерация интересов и биллей
    BILL_REVEAL = "bill_reveal"        # вынос билля
    NEGOTIATION = "negotiation"        # переговоры
    DEBATE = "debate"                  # дебаты
    VOTING = "voting"                  # голосование
    RESULT = "result"                  # объявление результата
    BREAK = "break"                    # перерыв
    CRISIS = "crisis"                  # кризисное событие
    REVEAL = "reveal"                  # финальное раскрытие
    FINISHED = "finished"


class Impact(str, Enum):
    HELPS = "helps"
    HURTS = "hurts"
    NEUTRAL = "neutral"


class VoteType(str, Enum):
    PUBLIC = "public"
    ANONYMOUS = "anonymous"


@dataclass
class FavorTransaction:
    from_name: str
    to_name: str
    amount: int
    bill_index: int
    timestamp: str


@dataclass
class Player:
    name: str
    role: Role
    interest: str = ""                                  # тайный интерес (текст)
    score: int = 0
    tokens: int = 0
    ability_used: bool = False
    journalist_target: Optional[str] = None             # для журналиста
    journalist_known_interest: Optional[str] = None     # известный интерес цели
    revealed: bool = False                              # интерес раскрыт публично
    rebellious_votes: int = 0                           # для Независимого


@dataclass
class Bill:
    index: int
    title: str
    text: str
    impacts: dict = field(default_factory=dict)         # {player_name: Impact}
    vote_type: VoteType = VoteType.PUBLIC
    votes: dict = field(default_factory=dict)           # {player_name: 'yes'|'no'}
    passed: Optional[bool] = None
    skipped: bool = False                               # Фиксер заблокировал


@dataclass
class Deal:
    bill_index: int
    proposer: str
    accepted: bool = False                              # принял ли Оппозиционер
    fulfilled: Optional[bool] = None                    # проголосовал ли «за»


@dataclass
class CrisisEvent:
    narrative: str
    rule: str
    rule_id: str  # уникальный идентификатор правила для применения логики


@dataclass
class GameState:
    players: list[Player] = field(default_factory=list)
    phase: Phase = Phase.LOBBY
    bills: list[Bill] = field(default_factory=list)
    current_bill_index: int = -1
    deals: list[Deal] = field(default_factory=list)
    crisis: Optional[CrisisEvent] = None
    crisis_active: bool = False
    reveal_summaries: dict = field(default_factory=dict)    # {player_name: phrase}
    winner: Optional[str] = None
    timer_seconds: int = 0
    timer_phase: Optional[Phase] = None
    favor_transactions: list[FavorTransaction] = field(default_factory=list)
    debate_halve_target: Optional[str] = None               # имя игрока с укороченным слотом дебатов

    def get_player(self, name: str) -> Optional[Player]:
        for p in self.players:
            if p.name == name:
                return p
        return None

    def current_bill(self) -> Optional[Bill]:
        if 0 <= self.current_bill_index < len(self.bills):
            return self.bills[self.current_bill_index]
        return None
