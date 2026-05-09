# The Parliament

Политическая настольно-ролевая игра на **6–10 игроков** в одной сети: общий экран (ТВ или ноутбук), телефоны игроков и панель ведущего. Сервер ведёт состояние партии в реальном времени и генерирует тайные интересы, тексты законопроектов, кризис и финальные фразы.

Правила ролей, фаз и очков в [game_design.md](game_design.md).

## Стек

- **Backend:** Python, FastAPI, WebSockets  
- **Frontend:** статические HTML/CSS/JS (`frontend/`)  
- **Состояние:** в памяти + автосохранение в `game_state.json` при каждом изменении  
- **AI:** Anthropic API, промпты в `prompts/`

## Требования

- Python **3.11+** (в проекте проверялось на 3.13)  
- Ключ **Anthropic API**  
- Сеть между устройствами (локальный Wi‑Fi, VPN или **Tailscale**)

## Установка

```bash
cd the_parliament
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

В корне репозитория создайте `.env`:

```env
ANTHROPIC_API_KEY=sk-ant-api03-...
```

SDK ожидает переменную `ANTHROPIC_API_KEY` (подхватывается при старте через `python-dotenv`).

## Запуск

Из корня репозитория:

```bash
uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

В локальной сети откройте `http://<IP-хоста>:8000`.

## URL

| Назначение | Путь |
|------------|------|
| Общий экран | `/` |
| Игрок | `/player?name=Имя` |
| Ведущий | `/master` |

## Tailscale (кратко)

1. Установите [Tailscale](https://tailscale.com/download) на компьютер с сервером и на устройства игроков, войдите в **одну и ту же** tailnet.  
2. Запустите приложение на `0.0.0.0:8000` на этой машине.  
3. Чтобы дать доступ **снаружи** tailnet по HTTPS, на машине с сервером включите [Funnel](https://tailscale.com/docs/features/tailscale-funnel) и направьте прокси на `http://127.0.0.1:8000`. Тогда игрокам достаточно выданного Funnel-URL.

## Сброс партии

В панели ведущего — кнопка сброса; либо удалите `game_state.json` при остановленном сервере.
