"""FastAPI application — HTTP routes and WebSocket hub."""

from __future__ import annotations

import asyncio
import json
import traceback
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from .game import GameEngine
from .models import Phase
from . import persistence

app = FastAPI(title="The Parliament")
engine = GameEngine()
persistence.load(engine)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

# ---------------------------------------------------------------------------
# Connection management
# ---------------------------------------------------------------------------

screen_connections: list[WebSocket] = []
player_connections: dict[str, WebSocket] = {}
master_connections: list[WebSocket] = []
ws_registry: dict[int, tuple[str, str]] = {}  # id(ws) -> (client_type, name)


def _register(ws: WebSocket, client_type: str, name: str = "") -> None:
    ws_registry[id(ws)] = (client_type, name)
    if client_type == "screen":
        screen_connections.append(ws)
    elif client_type == "player" and name:
        player_connections[name] = ws
    elif client_type == "master":
        master_connections.append(ws)


def _unregister(ws: WebSocket) -> None:
    info = ws_registry.pop(id(ws), None)
    if not info:
        return
    ctype, name = info
    if ctype == "screen" and ws in screen_connections:
        screen_connections.remove(ws)
    elif ctype == "player" and name and player_connections.get(name) is ws:
        del player_connections[name]
    elif ctype == "master" and ws in master_connections:
        master_connections.remove(ws)


# ---------------------------------------------------------------------------
# HTTP routes — serve frontend pages
# ---------------------------------------------------------------------------

@app.get("/")
async def index():
    return FileResponse(FRONTEND_DIR / "screen.html")


@app.get("/player")
async def player_page():
    return FileResponse(FRONTEND_DIR / "player.html")


@app.get("/master")
async def master_page():
    return FileResponse(FRONTEND_DIR / "master.html")


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket, type: str = "screen", name: str = ""):
    await ws.accept()
    client_type = type
    player_name = name

    if client_type == "player" and player_name:
        ok, msg = engine.add_player(player_name)
        if ok:
            _register(ws, "player", player_name)
        await ws.send_json({"type": "join_result", "data": {"success": ok, "message": msg, "name": player_name}})
        await broadcast_state()
    else:
        _register(ws, client_type, player_name)

    await _send_state(ws, client_type, player_name)

    try:
        while True:
            raw = await ws.receive_text()
            data = json.loads(raw)
            await _handle(ws, client_type, player_name, data)
    except WebSocketDisconnect:
        pass
    except Exception:
        traceback.print_exc()
    finally:
        _unregister(ws)


# ---------------------------------------------------------------------------
# Message handling
# ---------------------------------------------------------------------------

async def _handle(ws: WebSocket, ctype: str, name: str, msg: dict) -> None:
    mtype = msg.get("type", "")
    data = msg.get("data", {})

    try:
        if mtype == "join" and ctype == "player":
            await _handle_join(ws, data)

        elif mtype == "start_game" and ctype == "master":
            await _handle_start_game(ws)

        elif mtype == "advance_phase" and ctype == "master":
            await _handle_advance(ws)

        elif mtype == "submit_vote" and ctype == "player":
            result = engine.submit_vote(name, data.get("vote", ""))
            if "error" in result:
                await ws.send_json({"type": "error", "data": result})
            else:
                if result.get("all_voted"):
                    await _broadcast_event("vote_result", result.get("result", {}))
                await broadcast_state()

        elif mtype == "use_ability" and ctype == "player":
            result = engine.use_ability(name, data.get("target"))
            if "error" in result:
                await ws.send_json({"type": "error", "data": result})
            else:
                await _broadcast_event("role_action", result)
                await broadcast_state()

        elif mtype == "propose_deal" and ctype == "player":
            result = engine.propose_deal(name)
            if "error" in result:
                await ws.send_json({"type": "error", "data": result})
            else:
                await _broadcast_event("role_action", result)
                await broadcast_state()

        elif mtype == "transfer_tokens" and ctype == "player":
            result = engine.transfer_tokens(
                name, data.get("receiver", ""), int(data.get("amount", 1)),
            )
            if "error" in result:
                await ws.send_json({"type": "error", "data": result})
            else:
                recv_name = result.get("receiver")
                if recv_name and recv_name in player_connections:
                    try:
                        await player_connections[recv_name].send_json({
                            "type": "favor_received",
                            "data": {
                                "from": result.get("sender"),
                                "amount": result.get("amount"),
                            },
                        })
                    except Exception:
                        pass
                await broadcast_state()

        elif mtype == "respond_deal" and ctype == "player":
            result = engine.respond_deal(data.get("accepted", False))
            if "error" in result:
                await ws.send_json({"type": "error", "data": result})
            else:
                await _broadcast_event("role_action", result)
                await broadcast_state()

        elif mtype == "remove_player" and ctype in ("master", "screen"):
            removed = engine.remove_player(data.get("name", ""))
            if not removed:
                await ws.send_json({"type": "error", "data": {"error": "Невозможно удалить игрока"}})
            else:
                await broadcast_state()

        elif mtype == "reset_game" and ctype == "master":
            engine.reset()
            persistence.clear()
            await broadcast_state()

    except Exception as exc:
        traceback.print_exc()
        await ws.send_json({"type": "error", "data": {"error": str(exc)}})


async def _handle_join(ws: WebSocket, data: dict) -> None:
    player_name = data.get("name", "").strip()
    if not player_name:
        await ws.send_json({"type": "join_result", "data": {"success": False, "message": "Введите имя"}})
        return

    ok, msg = engine.add_player(player_name)
    if ok:
        old_info = ws_registry.get(id(ws))
        if old_info:
            _unregister(ws)
        _register(ws, "player", player_name)

    await ws.send_json({"type": "join_result", "data": {"success": ok, "message": msg, "name": player_name}})
    if ok:
        await broadcast_state()


async def _handle_start_game(ws: WebSocket) -> None:
    await _broadcast_event("loading", {"message": "Генерация контента игры…"})
    try:
        result = await engine.start_game()
    except Exception as exc:
        traceback.print_exc()
        await ws.send_json({"type": "error", "data": {"error": str(exc)}})
        engine.state.phase = Phase.LOBBY
        await broadcast_state()
        return
    if "error" in result:
        await ws.send_json({"type": "error", "data": result})
        engine.state.phase = Phase.LOBBY
        await broadcast_state()
        return
    timer = engine.state.timer_seconds
    if timer:
        await _broadcast_event("timer_start", {"seconds": timer, "phase": engine.state.phase.value})
    await broadcast_state()


async def _handle_advance(ws: WebSocket) -> None:
    phase = engine.state.phase

    if phase == Phase.LOBBY:
        await ws.send_json({"type": "error", "data": {"error": "Используйте 'Начать игру'"}})
        return

    result = engine.advance_phase()
    if "error" in result:
        await ws.send_json({"type": "error", "data": result})
        return

    new_phase = engine.state.phase

    if new_phase == Phase.CRISIS and engine.state.crisis is None:
        await _broadcast_event("loading", {"message": "Генерация кризисного события…"})
        try:
            crisis_data = await engine.generate_crisis_event()
            await _broadcast_event("crisis_event", crisis_data)
        except Exception as exc:
            traceback.print_exc()
            await ws.send_json({"type": "error", "data": {"error": str(exc)}})

    if new_phase == Phase.REVEAL:
        await _broadcast_event("loading", {"message": "Генерация финального раскрытия…"})
        try:
            reveal_data = await engine.generate_reveal_summaries()
            await _broadcast_event("reveal", reveal_data)
        except Exception as exc:
            traceback.print_exc()
            await ws.send_json({"type": "error", "data": {"error": str(exc)}})

    timer = result.get("timer_seconds", 0)
    if timer:
        await _broadcast_event("timer_start", {"seconds": timer, "phase": result["phase"]})

    await broadcast_state()


# ---------------------------------------------------------------------------
# Broadcasting
# ---------------------------------------------------------------------------

async def _send_state(ws: WebSocket, ctype: str, name: str) -> None:
    if ctype == "screen":
        state = engine.get_state_for_screen()
    elif ctype == "player":
        state = engine.get_state_for_player(name)
    elif ctype == "master":
        state = engine.get_state_for_master()
    else:
        state = {}
    try:
        await ws.send_json({"type": "state_update", "data": state})
    except Exception:
        pass


async def broadcast_state() -> None:
    persistence.save(engine)
    tasks: list = []
    for ws in list(screen_connections):
        tasks.append(_send_state(ws, "screen", ""))
    for pname, ws in dict(player_connections).items():
        tasks.append(_send_state(ws, "player", pname))
    for ws in list(master_connections):
        tasks.append(_send_state(ws, "master", ""))
    await asyncio.gather(*tasks, return_exceptions=True)


async def _broadcast_event(event_type: str, data: dict) -> None:
    payload = json.dumps({"type": event_type, "data": data})
    tasks: list = []
    for ws in list(screen_connections):
        tasks.append(ws.send_text(payload))
    for ws in list(player_connections.values()):
        tasks.append(ws.send_text(payload))
    for ws in list(master_connections):
        tasks.append(ws.send_text(payload))
    await asyncio.gather(*tasks, return_exceptions=True)
