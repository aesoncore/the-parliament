"""Все обращения к Claude API. Контент генерируется заранее или в чётко
определённый момент — не во время дебатов в реальном времени."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

import anthropic

from .models import Bill, CrisisEvent, Impact, Player, ROLE_LABELS

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
MODEL = "claude-sonnet-4-6"

_client: Optional[anthropic.Anthropic] = None


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client


def _load_prompt(name: str) -> str:
    return (PROMPTS_DIR / name).read_text(encoding="utf-8")


def _strip_markdown_fence(text: str) -> str:
    """Убираем обёртку ```json ... ``` если модель её добавила."""
    t = text.strip()
    if not t.startswith("```"):
        return t
    lines = t.split("\n")
    if lines[0].startswith("```"):
        for i in range(1, len(lines)):
            if lines[i].strip() == "```":
                return "\n".join(lines[1:i])
    return t


def _first_balanced_json_object(text: str) -> str:
    """Первый сбалансированный объект {...} с учётом строк в кавычках.
    Срез от первого до последнего «}» ломается на `}` внутри значений и на хвосте после JSON."""
    body = _strip_markdown_fence(text)
    start = body.find("{")
    if start == -1:
        raise ValueError(f"JSON не найден в ответе модели:\n{text[:2000]}")

    depth = 0
    in_string = False
    escape = False
    for j in range(start, len(body)):
        c = body[j]
        if escape:
            escape = False
            continue
        if in_string:
            if c == "\\":
                escape = True
            elif c == '"':
                in_string = False
            continue
        if c == '"':
            in_string = True
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return body[start : j + 1]

    raise ValueError(f"Незакрытый JSON в ответе модели:\n{text[:2000]}")


def _try_parse_json(chunk: str) -> dict:
    try:
        return json.loads(chunk)
    except json.JSONDecodeError:
        # Частая ошибка моделей: лишняя запятая перед } или ]
        fixed = re.sub(r",\s*([}\]])", r"\1", chunk)
        return json.loads(fixed)


def _extract_json(text: str) -> dict:
    """Парсинг JSON из ответа Claude (забор, баланс скобок, мягкий ремонт запятых)."""
    chunk = _first_balanced_json_object(text)
    try:
        return _try_parse_json(chunk)
    except json.JSONDecodeError as e:
        raise ValueError(
            f"Невалидный JSON от модели ({e}):\n{chunk[:2500]}"
        ) from e


def _call_model(prompt: str) -> str:
    """Без extended thinking: иначе в content часто только thinking/redacted_thinking,
    а текстовых блоков нет — парсер JSON падает, хотя токены списались."""
    response = _get_client().messages.create(
        model=MODEL,
        max_tokens=16000,
        messages=[{"role": "user", "content": prompt}],
    )
    parts: list[str] = []
    for block in response.content:
        if getattr(block, "type", None) == "text":
            t = getattr(block, "text", "") or ""
            if t:
                parts.append(t)
    if not parts:
        types = [getattr(b, "type", type(b).__name__) for b in response.content]
        raise RuntimeError(
            "Модель не вернула текстового блока (типы блоков: "
            f"{types}). Для JSON-ответов не используем thinking."
        )
    return "".join(parts)


def generate_interests_and_bills(players: list[Player]) -> tuple[dict[str, str], list[Bill]]:
    """Один вызов: генерирует и интересы для каждого игрока, и тексты 6 биллей.

    Возвращает: ({player_name: interest_text}, [Bill, ...])
    """
    n = len(players)
    players_block = "\n".join(
        f"- {p.name} ({ROLE_LABELS[p.role]})" for p in players
    )
    prompt = _load_prompt("interests.txt").format(
        player_count=n,
        players=players_block,
    )
    raw = _call_model(prompt)
    data = _extract_json(raw)

    names = [p.name for p in players]
    interests: dict[str, str] = {}
    for entry in data.get("interests", []):
        interests[entry["player"]] = entry["interest"]
    for name in names:
        interests.setdefault(name, "")

    bills: list[Bill] = []
    for i, b in enumerate(data.get("bills", [])):
        impacts: dict[str, Impact] = {}
        raw_imp = b.get("impacts", {}) or {}
        for player_name in names:
            label = raw_imp.get(player_name, "neutral")
            try:
                impacts[player_name] = Impact(label)
            except ValueError:
                impacts[player_name] = Impact.NEUTRAL
        bills.append(
            Bill(
                index=i,
                title=b.get("title", f"Билль №{i + 1}"),
                text=b.get("text", ""),
                impacts=impacts,
            )
        )

    return interests, bills


def generate_crisis() -> CrisisEvent:
    prompt = _load_prompt("crisis.txt")
    raw = _call_model(prompt)
    data = _extract_json(raw)
    return CrisisEvent(
        narrative=data.get("narrative", ""),
        rule=data.get("rule", ""),
        rule_id=data.get("rule_id", "all_public"),
    )


def generate_reveal(players: list[Player], bills: list[Bill]) -> dict[str, str]:
    """Финальное раскрытие — одна фраза на каждого игрока."""
    info_lines = []
    for p in players:
        # Подсчитаем, сколько биллей совпало с интересом
        helped = 0
        hurt = 0
        for b in bills:
            if b.passed is None or b.skipped:
                continue
            impact = b.impacts.get(p.name, Impact.NEUTRAL)
            if impact == Impact.HELPS and b.passed:
                helped += 1
            elif impact == Impact.HURTS and not b.passed:
                helped += 1  # ему помогло, что билль провалили
            elif impact == Impact.HELPS and not b.passed:
                hurt += 1
            elif impact == Impact.HURTS and b.passed:
                hurt += 1
        info_lines.append(
            f"- {p.name} ({ROLE_LABELS[p.role]}): интерес — {p.interest}. "
            f"Очки: {p.score}. Биллей в его пользу: {helped}, против: {hurt}."
        )

    prompt = _load_prompt("reveal.txt").format(players_info="\n".join(info_lines))
    raw = _call_model(prompt)
    data = _extract_json(raw)

    summaries: dict[str, str] = {}
    for entry in data.get("summaries", []):
        summaries[entry["player"]] = entry["phrase"]
    return summaries
