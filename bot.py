import os
import sys
import re
import time
import math
import random
import signal
import logging
import io
import asyncio
import aiohttp
from urllib.parse import urlsplit
from aiohttp import web
import discord
from discord import app_commands
from discord.ext import commands

# ---- env / logging ---------------------------------------------------------
TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN not set")

logging.basicConfig(level=logging.INFO)

# ---- discord setup ---------------------------------------------------------
intents = discord.Intents.default()
intents.message_content = True
intents.members = True   # on_member_join (autorole). "Server Members Intent" ligado no Developer Portal
# help_command=None: frees "!help" for other bots (Avrae) — ours is "!ajuda"
bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)
ready_event = asyncio.Event()

# ---- som: música, fitas e efeitos no canal de voz (som.py) ------------------
try:
    import som as _som
    SOM = _som.setup(bot)
except Exception:  # sem numpy/av o resto do bot continua
    logging.exception("som: desligado")
    SOM = None

@bot.event
async def on_ready():
    logging.info("✅ Logged in as %s (id=%s)", bot.user, bot.user.id)
    try:
        synced = await bot.tree.sync()
        logging.info("Slash commands synced: %d", len(synced))
    except Exception as e:
        logging.exception("Slash sync failed: %s", e)
    # mark bot ready and ensure webhook server is running
    if not ready_event.is_set():
        ready_event.set()
    if not getattr(bot, "_web_started", False):
        try:
            await _ensure_webhook_server()
            bot._web_started = True
        except Exception:
            logging.exception("Failed to start webhook server")
    if not getattr(bot, "_ficha_roll_checked", False):
        bot._ficha_roll_checked = True
        bot.loop.create_task(_ficha_roll_startup_check())
    if SOM is not None and not getattr(bot, "_som_started", False):
        bot._som_started = True
        bot.loop.create_task(SOM.preload())
        bot.loop.create_task(SOM.watchdog())
        bot.loop.create_task(SOM.visita.loop())
        logging.info("🔊 Som: watchdog do canal de voz e visitas agendadas ligados")
    if not getattr(bot, "_scheduler_started", False):
        bot.loop.create_task(_session_scheduler_loop())
        bot._scheduler_started = True
        logging.info("🗓️ Session scheduler loop started")

@bot.listen("on_voice_state_update")
async def _som_voice_state(member, before, after):
    # visitas agendadas (visita.py): avisa quem entra no canal durante uma visita. Precisa do intent
    # voice_states, que vem em discord.Intents.default().
    if SOM is not None:
        try:
            await SOM.visita.on_voice_state(member, before, after)
        except Exception:
            logging.exception("som: visita/on_voice_state")

# ---- per-guild config ------------------------------------------------------
import json
from pathlib import Path as _Path

# Toggleable features. A feature is ON unless a guild explicitly turns it off.
FEATURES = ("roll", "mission", "countdown", "ficha", "ficha_roll")  # ficha = /ficha_convite · ficha_roll = rolagens do site

# Config is stored as JSON on a persistent path. On Railway, mount a volume and
# point DATA_DIR at it (e.g. /data) so settings survive redeploys/restarts.
# If that path isn't writable (local dev, or volume not yet set up), fall back
# to the project folder so the bot still works.
def _resolve_data_dir() -> _Path:
    candidate = _Path(os.getenv("DATA_DIR", "/data"))
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        if os.access(candidate, os.W_OK):
            return candidate
    except OSError:
        pass
    logging.warning("DATA_DIR %s not writable; config will NOT persist across redeploys", candidate)
    return _Path(__file__).parent

DATA_DIR_PATH = _resolve_data_dir()
CONFIG_PATH = DATA_DIR_PATH / "guild_config.json"

def _load_config() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("guilds"), dict):
                return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return {"guilds": {}}

_config = _load_config()

def _save_config() -> None:
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_config, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_PATH)
    except OSError:
        logging.exception("Failed to save guild config to %s", CONFIG_PATH)

def feature_enabled(guild_id: int | None, feature: str) -> bool:
    # No guild (DMs) -> always on; prefix collisions only happen in servers.
    if guild_id is None:
        return True
    return _config["guilds"].get(str(guild_id), {}).get(feature, True)

def set_feature(guild_id: int, feature: str, enabled: bool) -> None:
    guilds = _config["guilds"]
    guilds.setdefault(str(guild_id), {})[feature] = enabled
    _save_config()

# ---- roll core -------------------------------------------------------------
ROLL_RE = re.compile(
    r"""
    ^\s*
    (?P<n>\d{1,4})          # number of dice
    [dD]
    (?P<sides>\d{1,5})      # sides per die
    (?:\s*
       (?P<op>[+\-])        # optional + or -
       \s*
       (?P<mod>\d{1,6})     # modifier
    )?
    \s*$
    """,
    re.VERBOSE,
)

MAX_DICE = 500
MAX_SIDES = 1000

def parse_and_roll(expr: str):
    m = ROLL_RE.match(expr)
    if not m:
        raise ValueError("Formato inválido. Usa algo como `6d6 + 2` ou `3d20`.")

    n = int(m.group("n"))
    sides = int(m.group("sides"))
    op = m.group("op")
    mod = int(m.group("mod")) if m.group("mod") else 0

    if n < 1 or n > MAX_DICE:
        raise ValueError(f"Quantidade de dados inválida (1–{MAX_DICE}).")
    if sides < 2 or sides > MAX_SIDES:
        raise ValueError(f"Lados inválidos (2–{MAX_SIDES}).")

    rolls = [random.randint(1, sides) for _ in range(n)]
    subtotal = sum(rolls)

    total = subtotal
    if op == "+":
        total += mod
    elif op == "-":
        total -= mod

    # Build the exact display strings
    spec = f"{n}d{sides}"
    if op and mod:
        spec += f" {op} {mod}"

    # Inline-code bracket blocks like your screenshots
    spec_block = f"`[{spec}]`"
    rolls_block = f"`[{', '.join(map(str, rolls))}]`"

    # Final message
    msg = f"{spec_block} Rolagem: {rolls_block} Resultado: {total}"
    return msg

# ---- webhook HTTP server ----------------------------------------------------
WEBHOOK_TOKEN = os.getenv("WEBHOOK_TOKEN") or os.getenv("WEBHOOK_SECRET")

async def _handle_roll(request: web.Request) -> web.StreamResponse:
    if request.method != "POST":
        return web.json_response({"error": "method not allowed"}, status=405)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "invalid json"}, status=400)

    token = str(data.get("token", ""))
    if WEBHOOK_TOKEN and token != WEBHOOK_TOKEN:
        return web.json_response({"error": "unauthorized"}, status=401)

    channel_id = data.get("channel_id")
    expression = data.get("expression")
    header_message = data.get("message")  # optional header line
    if not channel_id or not expression:
        return web.json_response({"error": "channel_id and expression are required"}, status=400)

    try:
        cid = int(channel_id)
    except (TypeError, ValueError):
        return web.json_response({"error": "channel_id must be an integer"}, status=400)

    # wait for bot readiness
    await ready_event.wait()

    # resolve channel (cache or fetch)
    channel = bot.get_channel(cid)
    if channel is None:
        try:
            channel = await bot.fetch_channel(cid)
        except Exception:
            logging.exception("Failed to fetch channel %s", cid)
            return web.json_response({"error": "channel not found or inaccessible"}, status=404)

    # build message using existing roller
    try:
        msg = parse_and_roll(str(expression))
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)

    # send, with same size-guard behavior as commands
    try:
        await _send_roll_to_channel(channel, msg, header_message)
    except discord.HTTPException as e:
        logging.exception("Discord send failed")
        return web.json_response({"error": f"discord error: {e}"}, status=502)

    return web.json_response({"ok": True})

async def _handle_rollmessage(request: web.Request) -> web.StreamResponse:
    if request.method != "POST":
        return web.json_response({"error": "method not allowed"}, status=405)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "invalid json"}, status=400)

    token = str(data.get("token", ""))
    if WEBHOOK_TOKEN and token != WEBHOOK_TOKEN:
        return web.json_response({"error": "unauthorized"}, status=401)

    channel_id = data.get("channel_id")
    expression = data.get("expression")
    header_message = data.get("message")
    if not channel_id or not expression or not header_message:
        return web.json_response({"error": "channel_id, expression and message are required"}, status=400)

    try:
        cid = int(channel_id)
    except (TypeError, ValueError):
        return web.json_response({"error": "channel_id must be an integer"}, status=400)

    await ready_event.wait()

    channel = bot.get_channel(cid)
    if channel is None:
        try:
            channel = await bot.fetch_channel(cid)
        except Exception:
            logging.exception("Failed to fetch channel %s", cid)
            return web.json_response({"error": "channel not found or inaccessible"}, status=404)

    try:
        msg = parse_and_roll(str(expression))
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)

    try:
        await _send_roll_to_channel(channel, msg, header_message)
    except discord.HTTPException as e:
        logging.exception("Discord send failed")
        return web.json_response({"error": f"discord error: {e}"}, status=502)

    return web.json_response({"ok": True})

async def _send_roll_to_channel(channel: discord.abc.Messageable, msg: str, header: str | None = None):
    # optional header line
    if header:
        # keep first line concise
        if len(header) > 1900:
            header = header[:1900]
        await channel.send(header)

    if len(msg) <= 1900:
        await channel.send(msg)
        return

    # split long roll message like command handlers
    header_part = msg.split(" Rolagem: ")[0]
    await channel.send(header_part)
    left = msg[len(header_part) + 1:]
    try:
        rolls_part = left.split(" Resultado: ")[0].replace("Rolagem: ", "")
        result_part = "Resultado: " + left.split(" Resultado: ")[1]
    except Exception:
        rolls_part, result_part = "", msg
    chunk = 1700
    text = rolls_part
    while text:
        await channel.send(text[:chunk])
        text = text[chunk:]
    await channel.send(result_part)

# hardcoded broadcast presets, so the website only needs {token, preset[, target]}
BROADCAST_CHANNELS = {
    "test": ["1542985444214579292"],
    "prod": [
        "1281641786678448261",
        "1281645729567346821",
        "1445798523672072384",
        "1281645678920994888",
    ],
}

BROADCAST_PRESETS = {
    "reconstrucao": """# ⏳ SOLICITAÇÃO DE RECONSTRUÇÃO TEMPORAL
-# PROTOCOLO DA ORDEM · REGISTO Nº 14-JF · CLASSIFICAÇÃO: INCOMPLETO

> Foi identificado um intervalo de **14 dias** entre o encerramento de **"O Juízo Final"** e o próximo registo confirmado.
> Esse período permanece **incompleto**.

Para prosseguir, precisamos de reconstruir as ações do agente durante esse intervalo.
Responde com base no que o teu personagem **tentou** fazer — não apenas no que conseguiu concluir.

1. Qual foi a **principal coisa** que ele quis fazer nessas duas semanas?
2. Qual foi a **maior ação concreta** que tentou realizar?
3. Houve alguém que ele **procurou**, **evitou**, ou com quem **precisava de falar**?
4. Houve alguma **consequência** do fim da operação que tentou resolver, corrigir ou enfrentar?
5. Tomou alguma **decisão importante** sobre o que pretende fazer da vida daqui para a frente?
6. **Mudou** alguma coisa importante nele?
   -# Relações, objetivos, posição dentro da Ordem, aparência, comportamento, equipamento…
7. Existe algo que ele **ainda queria fazer**, mas nunca teve oportunidade durante a operação?

## ⚠️ ATENÇÃO
- **Não assumas** que todas as ações tiveram sucesso — descreve a **intenção**, a **tentativa** e o resultado que o personagem procurava.
- Ações de grande impacto poderão exigir **validação**, reconstrução adicional ou **execução direta**.
- O agente **não precisa** de ter feito tudo nestas duas semanas. O fim da operação não é o fim da vida do personagem.

-# ⌛ Aguardando preenchimento do intervalo…""",
}

BROADCAST_FILE_MAX = 8 * 1024 * 1024  # bytes, por ficheiro
BROADCAST_FILES_LIMIT = 4
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _broadcast_allow_local_http() -> bool:
    """`http://localhost` / `127.0.0.1` só com BROADCAST_ALLOW_LOCAL_HTTP=1 (dev e testes)."""
    return os.environ.get("BROADCAST_ALLOW_LOCAL_HTTP", "") == "1"


def _broadcast_file_hosts() -> set[str]:
    """Lista opcional de hosts permitidos (BROADCAST_FILE_HOSTS, separados por vírgulas). Vazia = qualquer."""
    raw = os.environ.get("BROADCAST_FILE_HOSTS", "")
    return {h.strip().lower().rstrip(".") for h in raw.split(",") if h.strip()}


def broadcast_files_validate(files) -> list[dict]:
    """Valida o campo opcional `files`: [{"url", "filename"}], máx. 4, https (http para localhost só com
    BROADCAST_ALLOW_LOCAL_HTTP=1). Se BROADCAST_FILE_HOSTS estiver definida, só esses hosts são aceites.
    Devolve a lista normalizada (filename reduzido ao nome base). Levanta ValueError."""
    if files is None:
        return []
    if not isinstance(files, list) or len(files) > BROADCAST_FILES_LIMIT:
        raise ValueError(f"files must be a list of at most {BROADCAST_FILES_LIMIT} items")
    out = []
    for f in files:
        if not isinstance(f, dict):
            raise ValueError("each file must be an object with url and filename")
        url, name = f.get("url"), f.get("filename")
        if not isinstance(url, str) or not isinstance(name, str):
            raise ValueError("each file needs a string url and filename")
        name = os.path.basename(name.replace("\\", "/")).strip()
        if not name or name in (".", ".."):
            raise ValueError("invalid filename")
        parts = urlsplit(url)
        local_http = (parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS
                      and _broadcast_allow_local_http())
        if not (parts.scheme == "https" or local_http):
            raise ValueError("file urls must be https")
        if not parts.hostname:
            raise ValueError("invalid file url")
        allowed = _broadcast_file_hosts()
        if allowed and parts.hostname.lower().rstrip(".") not in allowed:
            raise ValueError("file host not allowed")
        out.append({"url": url, "filename": name})
    return out

async def _fetch_broadcast_files(files: list[dict]) -> list[tuple[str, bytes]]:
    """Descarrega os ficheiros (sem seguir redirects, com limite de tamanho). Levanta ValueError."""
    fetched = []
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for f in files:
            try:
                async with session.get(f["url"], allow_redirects=False) as resp:
                    if resp.status != 200:
                        raise ValueError(f"{f['filename']}: HTTP {resp.status}")
                    declared = resp.content_length
                    if declared is not None and declared > BROADCAST_FILE_MAX:
                        raise ValueError(f"{f['filename']}: too large")
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        buf += chunk
                        if len(buf) > BROADCAST_FILE_MAX:
                            raise ValueError(f"{f['filename']}: too large")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                raise ValueError(f"{f['filename']}: fetch failed ({type(e).__name__})")
            fetched.append((f["filename"], bytes(buf)))
    return fetched

async def _broadcast_to(channel_ids: list[str], content: str, files: list[dict] | None = None) -> dict[str, str]:
    await ready_event.wait()
    results: dict[str, str] = {}
    blobs: list[tuple[str, bytes]] = []
    if files:
        try:
            blobs = await _fetch_broadcast_files(broadcast_files_validate(files))
        except ValueError as e:
            logging.warning("Broadcast attachment fetch failed: %s", e)
            return {str(cid): f"error: attachment {e}" for cid in channel_ids}
    for cid in channel_ids:
        channel = await _resolve_channel(int(cid))
        if channel is None:
            results[str(cid)] = "error: channel not found"
            continue
        try:
            if blobs:
                # um discord.File novo por canal: o buffer consome-se ao enviar
                await channel.send(content, files=[discord.File(io.BytesIO(b), filename=n) for n, b in blobs])
            else:
                await channel.send(content)
            results[str(cid)] = "ok"
        except discord.HTTPException as e:
            logging.exception("Broadcast send failed for channel %s", cid)
            results[str(cid)] = f"error: {e}"
    return results

async def _handle_preset(request: web.Request) -> web.StreamResponse:
    """The lazy one. Body: {"token": str, "preset": str, "target": "test"|"prod"}
    target defaults to "test" so nothing goes to the players by accident."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "invalid json"}, status=400)

    token = str(data.get("token", ""))
    if not WEBHOOK_TOKEN or token != WEBHOOK_TOKEN:
        return web.json_response({"error": "unauthorized"}, status=401)

    preset = str(data.get("preset", ""))
    target = str(data.get("target", "test"))
    if preset not in BROADCAST_PRESETS:
        return web.json_response(
            {"error": f"unknown preset. options: {sorted(BROADCAST_PRESETS)}"}, status=400)
    if target not in BROADCAST_CHANNELS:
        return web.json_response(
            {"error": f"unknown target. options: {sorted(BROADCAST_CHANNELS)}"}, status=400)

    results = await _broadcast_to(BROADCAST_CHANNELS[target], BROADCAST_PRESETS[preset])
    ok = all(v == "ok" for v in results.values())
    return web.json_response({"ok": ok, "target": target, "results": results},
                             status=200 if ok else 207)

async def _handle_broadcast(request: web.Request) -> web.StreamResponse:
    """Send the same message to several channels. Body:
    {"token": str, "channel_ids": [int, ...], "content": str, "files"?: [{"url", "filename"}]}
    Used by the website's buttons (e.g. temporal-reconstruction prompts)."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "invalid json"}, status=400)

    token = str(data.get("token", ""))
    if not WEBHOOK_TOKEN or token != WEBHOOK_TOKEN:
        return web.json_response({"error": "unauthorized"}, status=401)

    channel_ids = data.get("channel_ids")
    content = data.get("content")
    if not isinstance(channel_ids, list) or not channel_ids or len(channel_ids) > 10:
        return web.json_response({"error": "channel_ids must be a list of 1-10 ids"}, status=400)
    if not isinstance(content, str) or not content.strip() or len(content) > 2000:
        return web.json_response({"error": "content must be a string of 1-2000 chars"}, status=400)

    try:
        cids = [str(int(c)) for c in channel_ids]
    except (TypeError, ValueError):
        return web.json_response({"error": "channel_ids must be integers"}, status=400)

    try:
        files = broadcast_files_validate(data.get("files"))
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)

    results = await _broadcast_to(cids, content, files)
    ok = all(v == "ok" for v in results.values())
    return web.json_response({"ok": ok, "results": results}, status=200 if ok else 207)

async def _handle_options(request: web.Request) -> web.StreamResponse:
    return web.Response(status=204)

@web.middleware
async def _cors_middleware(request: web.Request, handler):
    # allow browser calls from the website (fetch + JSON body triggers preflight)
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        resp = await handler(request)
    if request.path in (FICHA_ROLL_PATH, FICHA_LINK_PATH):
        # rolagens da ficha: só o site (lista fechada) e com o header Authorization
        origin = request.headers.get("Origin", "")
        if origin in FICHA_ROLL_ORIGINS:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
            resp.headers["Access-Control-Max-Age"] = "600"
        resp.headers["Vary"] = "Origin"
        return resp
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp

async def _ensure_webhook_server():
    app = web.Application(middlewares=[_cors_middleware])
    app.add_routes([
        web.post("/webhook/roll", _handle_roll),
        web.post("/webhook/rollmessage", _handle_rollmessage),
        web.post("/webhook/broadcast", _handle_broadcast),
        web.post("/webhook/preset", _handle_preset),
        web.post(FICHA_ROLL_PATH, _handle_ficha_roll),
        web.post(FICHA_LINK_PATH, _handle_ficha_link),
        web.route("OPTIONS", "/{tail:.*}", _handle_options),
    ] + (SOM.routes() if SOM is not None else []))
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    logging.info("🌐 Webhook server running on 0.0.0.0:%s", port)

# ---- prefix command --------------------------------------------------------
@bot.command(name="roll")
async def roll_cmd(ctx, *, expression: str):
    # silently ignore if disabled here, so a different bot with the same prefix can answer
    if not feature_enabled(ctx.guild.id if ctx.guild else None, "roll"):
        return
    try:
        msg = parse_and_roll(expression)
    except ValueError as e:
        await ctx.send(str(e))
        return

    # Discord message size guard
    if len(msg) > 1900:
        # keep the exact look but split safely
        header = msg.split(" Rolagem: ")[0]
        await ctx.send(header)  # e.g. `[400d100]`
        # send the list in chunks then the result line
        # extract rolls and result again
        left = msg[len(header) + 1:]  # remove trailing space
        # left like: 'Rolagem: `[ ... ]` Resultado: 12345'
        # we’ll just resend the rolls block, then a short result line
        try:
            rolls_part = left.split(" Resultado: ")[0].replace("Rolagem: ", "")
            result_part = "Resultado: " + left.split(" Resultado: ")[1]
        except Exception:
            rolls_part, result_part = "", msg

        # chunk rolls_part if needed
        chunk = 1700
        text = rolls_part
        while text:
            await ctx.send(text[:chunk])
            text = text[chunk:]
        await ctx.send(result_part)
    else:
        await ctx.send(msg)

# ---- slash command mirror --------------------------------------------------
@bot.tree.command(name="roll", description="Rolar dados. Ex: 6d6 + 2 ou 3d20")
async def roll_slash(interaction: discord.Interaction, expression: str):
    if not feature_enabled(interaction.guild_id, "roll"):
        await interaction.response.send_message("Esta função está desativada neste servidor.", ephemeral=True)
        return
    try:
        msg = parse_and_roll(expression)
    except ValueError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return

    if len(msg) <= 1900:
        await interaction.response.send_message(msg)
    else:
        # same split logic as above
        header = msg.split(" Rolagem: ")[0]
        await interaction.response.send_message(header)
        left = msg[len(header) + 1:]
        try:
            rolls_part = left.split(" Resultado: ")[0].replace("Rolagem: ", "")
            result_part = "Resultado: " + left.split(" Resultado: ")[1]
        except Exception:
            rolls_part, result_part = "", msg
        chunk = 1700
        text = rolls_part
        while text:
            await interaction.channel.send(text[:chunk])
            text = text[chunk:]
        await interaction.channel.send(result_part)

# ---- chat de rolagem: dados sem prefixo (rolagem.py) -------------------------
# /chatderolagem [canal] marca (ou desmarca) um canal. Lá, uma mensagem que é só dados ("1d20",
# "3d20 + 1d6 + 1d4 + 12", "1d20+5 percepção") é rolada e respondida; o resto é conversa e fica em paz.
# Os canais ficam em _config["guilds"][gid]["chats_rolagem"]. Desligar `roll` no !config cala também isto.
import rolagem as _rolagem

def _chats_rolagem(guild_id: int) -> list[str]:
    return list(_config["guilds"].get(str(guild_id), {}).get("chats_rolagem", []))

def _toggle_chat_rolagem(guild_id: int, channel_id: int) -> bool:
    """Liga/desliga o canal; devolve True se ficou ligado."""
    g = _config["guilds"].setdefault(str(guild_id), {})
    chats = g.setdefault("chats_rolagem", [])
    cid = str(channel_id)
    if cid in chats:
        chats.remove(cid)
        on = False
    else:
        chats.append(cid)
        on = True
    _save_config()
    return on

@bot.tree.command(name="chatderolagem",
                  description="Marcar/desmarcar um canal onde os dados rolam sem prefixo (só admins)")
@app_commands.describe(canal="O canal (por omissão, este)")
async def chatderolagem_slash(interaction: discord.Interaction, canal: discord.TextChannel | None = None):
    if interaction.guild_id is None:
        await interaction.response.send_message("Isto só funciona dentro de um servidor.", ephemeral=True)
        return
    if not _is_manager(interaction.user):
        await interaction.response.send_message(
            "Só administradores/gestores (permissão *Manage Server*) podem mudar os chats de rolagem.", ephemeral=True)
        return
    alvo = canal or interaction.channel
    on = _toggle_chat_rolagem(interaction.guild_id, alvo.id)
    todos = " ".join(f"<#{c}>" for c in _chats_rolagem(interaction.guild_id)) or "nenhum"
    estado = ("🎲 Agora é um **chat de rolagem**: escrevam só os dados, ex. `1d20` ou `3d20 + 1d6 + 1d4 + 12`."
              if on else "Deixou de ser um chat de rolagem.")
    await interaction.response.send_message(f"{alvo.mention}: {estado}\nChats de rolagem: {todos}", ephemeral=True)

@bot.listen("on_message")
async def _chat_de_rolagem(message: discord.Message):
    if message.author.bot or message.guild is None:
        return
    chats = _chats_rolagem(message.guild.id)
    if not chats:
        return
    ch = message.channel
    no_chat = str(ch.id) in chats or (isinstance(ch, discord.Thread) and str(ch.parent_id) in chats)
    if not no_chat or not feature_enabled(message.guild.id, "roll"):
        return
    texto = message.content.strip()
    if not texto or texto[0] in "!/":
        return
    try:
        msg = _rolagem.roll(texto)
    except ValueError as e:
        msg = str(e)
    if msg:
        await message.reply(msg, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

# ---- chats privados: /criarprivado, /addprivado, /removerprivado (privado.py) -------
# /criarprivado cria um canal que só o jogador vê (e os admins, e quem a categoria deixar ver), na categoria dos privados: a que se escolheu da
# última vez (_config["guilds"][gid]["categoria_privados"]) ou uma chamada QUARTOS/PRIVADOS. /addprivado e
# /removerprivado põem e tiram pessoas de um privado (amigos, contas alternativas). Só gestores.
import privado as _privado

_PRIV = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                    add_reactions=True, embed_links=True, attach_files=True,
                                    send_messages_in_threads=True)

async def _so_gestores(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        await interaction.response.send_message("Isto só funciona dentro de um servidor.", ephemeral=True)
        return False
    if not _is_manager(interaction.user):
        await interaction.response.send_message(
            "Só administradores/gestores (permissão *Manage Server*) mexem nos chats privados.", ephemeral=True)
        return False
    return True

@bot.tree.command(name="criarprivado", description="Criar um chat privado para alguém (só admins)")
@app_commands.describe(pessoa="Quem vai ter o chat",
                       nome="Nome do canal (por omissão, o nome da pessoa)",
                       categoria="Onde o criar (fica guardada para as próximas vezes)")
async def criarprivado_slash(interaction: discord.Interaction, pessoa: discord.Member,
                             nome: str | None = None, categoria: discord.CategoryChannel | None = None):
    if not await _so_gestores(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    g = interaction.guild
    cfg = _config["guilds"].setdefault(str(g.id), {})
    if categoria is not None:
        cfg["categoria_privados"] = categoria.id
        _save_config()
    cat_id = _privado.escolher_categoria([(c.id, c.name) for c in g.categories], cfg.get("categoria_privados"))
    cat = g.get_channel(cat_id) if cat_id else None
    nome_canal = _privado.slug(nome or pessoa.display_name)
    irmaos = cat.text_channels if cat else [c for c in g.text_channels if c.category is None]
    canal = discord.utils.get(irmaos, name=nome_canal)
    motivo = f"/criarprivado por {interaction.user}"
    if canal is not None:                       # já existe: só garante que a pessoa lá está
        await canal.set_permissions(pessoa, overwrite=_PRIV, reason=motivo)
        await interaction.followup.send(f"{canal.mention} já existia: {pessoa.mention} tem acesso.", ephemeral=True)
        return
    # parte das permissões da categoria (ex.: Espectadores que veem todos os quartos) e fecha-o ao resto
    overwrites = dict(cat.overwrites) if cat else {}
    overwrites.update({g.default_role: discord.PermissionOverwrite(view_channel=False), pessoa: _PRIV, g.me: _PRIV})
    if isinstance(interaction.user, discord.Member) and not interaction.user.guild_permissions.administrator:
        overwrites[interaction.user] = _PRIV   # quem cria vê sempre, mesmo sem ser admin
    canal = await g.create_text_channel(nome_canal, category=cat, overwrites=overwrites, reason=motivo,
                                        topic=f"Chat privado de {pessoa.display_name}. Só tu e o mestre veem isto.")
    await canal.send(f"🔒 {pessoa.mention}, este é o teu chat privado: só tu e o mestre o veem.",
                     allowed_mentions=discord.AllowedMentions(users=[pessoa]))
    onde = f" em **{cat.name}**" if cat else ""
    await interaction.followup.send(f"✅ Criei {canal.mention}{onde} para {pessoa.mention}. "
                                    f"Para pôr mais alguém (ou uma conta alternativa): `/addprivado`.", ephemeral=True)

@bot.tree.command(name="addprivado", description="Pôr alguém num chat privado (só admins)")
@app_commands.describe(pessoa="Quem entra (outro jogador, uma conta alternativa…)", canal="O chat (por omissão, este)")
async def addprivado_slash(interaction: discord.Interaction, pessoa: discord.Member,
                           canal: discord.TextChannel | None = None):
    if not await _so_gestores(interaction):
        return
    alvo = canal or interaction.channel
    if not isinstance(alvo, discord.TextChannel):
        await interaction.response.send_message("Escolhe um canal de texto.", ephemeral=True)
        return
    await alvo.set_permissions(pessoa, overwrite=_PRIV, reason=f"/addprivado por {interaction.user}")
    aviso = ("" if not alvo.permissions_for(interaction.guild.default_role).view_channel
             else "\n⚠️ Atenção: este canal não é privado, toda a gente o vê.")
    await alvo.send(f"➕ {pessoa.mention} entrou neste chat.", allowed_mentions=discord.AllowedMentions(users=[pessoa]))
    await interaction.response.send_message(f"✅ {pessoa.mention} agora vê {alvo.mention}.{aviso}", ephemeral=True)

@bot.tree.command(name="removerprivado", description="Tirar alguém de um chat privado (só admins)")
@app_commands.describe(pessoa="Quem sai", canal="O chat (por omissão, este)")
async def removerprivado_slash(interaction: discord.Interaction, pessoa: discord.Member,
                               canal: discord.TextChannel | None = None):
    if not await _so_gestores(interaction):
        return
    alvo = canal or interaction.channel
    if not isinstance(alvo, discord.TextChannel):
        await interaction.response.send_message("Escolhe um canal de texto.", ephemeral=True)
        return
    await alvo.set_permissions(pessoa, overwrite=None, reason=f"/removerprivado por {interaction.user}")
    await interaction.response.send_message(f"➖ {pessoa.mention} já não vê {alvo.mention}.", ephemeral=True)

# ---- autorole: cargos dados a quem entra (autorole.py) -----------------------
# /autorole <cargo> liga/desliga um cargo; /autorole sem nada mostra a lista. Quem entra (pessoas, não bots)
# recebe todos os cargos da lista. Guardado em _config["guilds"][gid]["autoroles"]. Só gestores.
import autorole as _autorole

def _autoroles(guild_id: int) -> list[str]:
    return list(_config["guilds"].get(str(guild_id), {}).get("autoroles", []))

@bot.tree.command(name="autorole", description="Cargo dado automaticamente a quem entra no servidor (só admins)")
@app_commands.describe(cargo="O cargo a ligar/desligar (sem nada: mostra a lista)")
async def autorole_slash(interaction: discord.Interaction, cargo: discord.Role | None = None):
    if not await _so_gestores(interaction):
        return
    g = interaction.guild
    if cargo is not None:
        lista, on = _autorole.alternar(_autoroles(g.id), cargo.id)
        if on:
            erro = _autorole.impedimento(posicao=cargo.position, posicao_do_bot=g.me.top_role.position,
                                         gerido=cargo.managed, everyone=cargo.is_default())
            if erro:
                await interaction.response.send_message(f"❌ Não posso dar {cargo.mention}: {erro}", ephemeral=True)
                return
        _config["guilds"].setdefault(str(g.id), {})["autoroles"] = lista
        _save_config()
        topo = f"✅ Quem entrar passa a receber {cargo.mention}." if on else f"➖ {cargo.mention} já não é dado a quem entra."
    else:
        topo = "🎫 **Autorole**"
    nomes = " ".join(f"<@&{r}>" for r in _autoroles(g.id) if g.get_role(int(r))) or "nenhum"
    await interaction.response.send_message(f"{topo}\nCargos dados a quem entra: {nomes}", ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())

@bot.listen("on_member_join")
async def _dar_autoroles(member: discord.Member):
    if member.bot:
        return
    cargos = [r for r in (member.guild.get_role(int(x)) for x in _autoroles(member.guild.id)) if r is not None]
    if not cargos:
        return
    try:
        await member.add_roles(*cargos, reason="Autorole")
    except discord.HTTPException:
        logging.exception("Autorole falhou em %s para %s", member.guild.id, member.id)

# ---- mission sending -------------------------------------------------------
from pathlib import Path

MEDIA_DIR = Path(__file__).parent / "media"
# If you want a whitelist, map ids to base names here:
# MISSIONS = {"001": "mission001.mp4", "002": "mission002.mp4"}
# For now we auto-discover by id (mission###.*)

def _normalize_id(raw: str) -> str:
    # accept "1", "01", "001" -> "001"; only digits, max 4 just to be safe
    digits = "".join(ch for ch in raw if ch.isdigit())[:4]
    if not digits:
        raise ValueError("ID inválido. Usa `!mission 001` por exemplo.")
    return digits.zfill(3)

def _find_mission_file(mission_id: str) -> Path:
    # look for missionXXX with any extension
    pattern = f"mission{mission_id}."
    candidates = [p for p in MEDIA_DIR.iterdir() if p.name.startswith(pattern)]
    if not candidates:
        raise FileNotFoundError(f"Missão {mission_id} não encontrada em `{MEDIA_DIR}`.")
    # prefer mp4 if multiple
    candidates.sort(key=lambda p: (p.suffix != ".mp4", p.name))
    return candidates[0]

@bot.command(name="mission")
async def mission_cmd(ctx, mission_id: str):
    """Ex.: !mission 001  -> envia media/mission001.mp4 (ou o que existir)"""
    if not feature_enabled(ctx.guild.id if ctx.guild else None, "mission"):
        return
    try:
        mid = _normalize_id(mission_id)
        path = _find_mission_file(mid)
    except Exception as e:
        await ctx.send(str(e))
        return

    # Discord size limits apply. This will fail if the file is too large.
    try:
        await ctx.send(file=discord.File(fp=path, filename=path.name))
    except discord.HTTPException as e:
        await ctx.send(f"Falha ao enviar `{path.name}` ({e}). "
                       f"Arquivo pode ser grande demais. Considera enviar um link/CDN.")

# Slash version
@bot.tree.command(name="mission", description="Enviar a missão (ex.: 001)")
async def mission_slash(interaction: discord.Interaction, mission_id: str):
    if not feature_enabled(interaction.guild_id, "mission"):
        await interaction.response.send_message("Esta função está desativada neste servidor.", ephemeral=True)
        return
    try:
        mid = _normalize_id(mission_id)
        path = _find_mission_file(mid)
    except Exception as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return

    # respond + attach
    await interaction.response.send_message(f"Missão {mid}:")
    try:
        await interaction.followup.send(file=discord.File(fp=path, filename=path.name))
    except discord.HTTPException as e:
        await interaction.followup.send(f"Falha ao enviar `{path.name}` ({e}). "
                                        f"Arquivo pode ser grande demais.")

# ---- countdown -------------------------------------------------------------
# One active countdown per guild (server). Keyed by guild id.
active_countdowns: dict[int, asyncio.Task] = {}

MAX_COUNTDOWN = 24 * 3600  # 24h cap

_DURATION_RE = re.compile(
    r"^\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?\s*$",
    re.IGNORECASE,
)

def parse_duration(text: str) -> int:
    """Accepts '90', '90s', '5m', '1h30m', 'mm:ss' or 'hh:mm:ss'. Returns seconds."""
    text = text.strip()
    if not text:
        raise ValueError("Duração vazia.")

    # plain number -> seconds
    if text.isdigit():
        total = int(text)
    # colon format mm:ss or hh:mm:ss
    elif ":" in text:
        parts = text.split(":")
        if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
            raise ValueError("Formato inválido. Usa `mm:ss` ou `hh:mm:ss`.")
        nums = [int(p) for p in parts]
        if len(parts) == 2:
            h, m, s = 0, nums[0], nums[1]
        else:
            h, m, s = nums
        total = h * 3600 + m * 60 + s
    # 1h30m15s format
    else:
        match = _DURATION_RE.match(text)
        if not match or not any(match.groups()):
            raise ValueError("Formato inválido. Usa `90`, `5m`, `1h30m` ou `mm:ss`.")
        h = int(match.group(1) or 0)
        m = int(match.group(2) or 0)
        s = int(match.group(3) or 0)
        total = h * 3600 + m * 60 + s

    if total < 1:
        raise ValueError("A duração tem de ser pelo menos 1 segundo.")
    if total > MAX_COUNTDOWN:
        raise ValueError("Máximo 24 horas.")
    return total

def format_remaining(seconds: int) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"

def _render_countdown(seconds: int, label: str | None) -> str:
    line = f"⏳ `{format_remaining(seconds)}`"
    if label:
        return f"**{label}**\n{line}"
    return line

async def _run_countdown(message: discord.Message, total: int, label: str | None, guild_id: int):
    # Remaining is recomputed from the wall clock each tick, so a slow edit
    # never makes the countdown drift behind real time.
    end = time.monotonic() + total
    try:
        while True:
            now = time.monotonic()
            remaining = math.ceil(end - now)
            if remaining <= 0:
                break
            try:
                await message.edit(content=_render_countdown(remaining, label))
            except discord.HTTPException:
                pass  # rate-limited or transient; just try again next tick
            # sleep until the next whole-second boundary
            sleep_for = (end - time.monotonic()) - (remaining - 1)
            await asyncio.sleep(max(0.05, sleep_for))

        done = f"⏰ **{label}** — Terminou! 🎉" if label else "⏰ Terminou! 🎉"
        try:
            await message.edit(content=done)
        except discord.HTTPException:
            pass
    except asyncio.CancelledError:
        try:
            await message.edit(content="🛑 Countdown cancelado.")
        except discord.HTTPException:
            pass
        raise
    finally:
        # only clear if this task is still the registered one
        if active_countdowns.get(guild_id) is asyncio.current_task():
            active_countdowns.pop(guild_id, None)

async def _start_countdown(channel: discord.abc.Messageable, guild_id: int, total: int, label: str | None):
    # enforce one per server: cancel any existing one first
    existing = active_countdowns.get(guild_id)
    if existing and not existing.done():
        existing.cancel()
    message = await channel.send(_render_countdown(total, label))
    task = asyncio.create_task(_run_countdown(message, total, label, guild_id))
    active_countdowns[guild_id] = task

def _stop_countdown(guild_id: int) -> bool:
    task = active_countdowns.get(guild_id)
    if task and not task.done():
        task.cancel()
        return True
    return False

COUNTDOWN_HELP = (
    "⏳ **Countdown** — temporizador ao segundo (um por servidor)\n"
    "\n"
    "**Iniciar:**\n"
    "`!countdown <tempo> [legenda]`\n"
    "Exemplos:\n"
    "• `!countdown 90` — 90 segundos\n"
    "• `!countdown 5m` — 5 minutos\n"
    "• `!countdown 1h30m Início do evento` — com legenda\n"
    "• `!countdown 10:00` — formato mm:ss (também aceita hh:mm:ss)\n"
    "\n"
    "**Parar:** `!countdown stop`\n"
    "\n"
    "Formatos de tempo: `90`, `90s`, `5m`, `1h30m`, `mm:ss`, `hh:mm:ss` (máx. 24h).\n"
    "Iniciar um novo countdown substitui o que estiver a correr."
)

@bot.command(name="countdown")
async def countdown_cmd(ctx, duration: str | None = None, *, label: str | None = None):
    """!countdown -> ajuda | !countdown stop -> parar | !countdown 5m [legenda] -> iniciar"""
    if ctx.guild is None:
        await ctx.send("Os countdowns só funcionam num servidor.")
        return
    if not feature_enabled(ctx.guild.id, "countdown"):
        return

    # no args -> handout
    if duration is None:
        await ctx.send(COUNTDOWN_HELP)
        return

    # "!countdown stop" -> stop active one
    if duration.lower() == "stop":
        if _stop_countdown(ctx.guild.id):
            await ctx.send("🛑 Countdown parado.")
        else:
            await ctx.send("Não há nenhum countdown ativo.")
        return

    try:
        total = parse_duration(duration)
    except ValueError as e:
        await ctx.send(str(e))
        return
    await _start_countdown(ctx.channel, ctx.guild.id, total, label)

@bot.command(name="countdownstop")
async def countdown_stop_cmd(ctx):
    if ctx.guild is None:
        await ctx.send("Os countdowns só funcionam num servidor.")
        return
    if _stop_countdown(ctx.guild.id):
        await ctx.send("🛑 Countdown parado.")
    else:
        await ctx.send("Não há nenhum countdown ativo.")

@bot.tree.command(name="countdown", description="Iniciar um countdown ao segundo. Ex.: 5m, 1h30m, mm:ss")
async def countdown_slash(interaction: discord.Interaction, duration: str, label: str | None = None):
    if interaction.guild_id is None:
        await interaction.response.send_message("Os countdowns só funcionam num servidor.", ephemeral=True)
        return
    if not feature_enabled(interaction.guild_id, "countdown"):
        await interaction.response.send_message("Esta função está desativada neste servidor.", ephemeral=True)
        return
    try:
        total = parse_duration(duration)
    except ValueError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return
    await interaction.response.send_message(
        f"A iniciar countdown de `{format_remaining(total)}`…", ephemeral=True
    )
    await _start_countdown(interaction.channel, interaction.guild_id, total, label)

@bot.tree.command(name="countdown_stop", description="Parar o countdown ativo do servidor")
async def countdown_stop_slash(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("Os countdowns só funcionam num servidor.", ephemeral=True)
        return
    if _stop_countdown(interaction.guild_id):
        await interaction.response.send_message("🛑 Countdown parado.", ephemeral=True)
    else:
        await interaction.response.send_message("Não há nenhum countdown ativo.", ephemeral=True)

# ---- config command --------------------------------------------------------
def _is_manager(member) -> bool:
    perms = getattr(member, "guild_permissions", None)
    return bool(perms and (perms.manage_guild or perms.administrator))

def _render_config(guild_id: int) -> str:
    lines = ["⚙️ **Config do Ajudante neste servidor**", ""]
    for feat in FEATURES:
        estado = "✅ ativada" if feature_enabled(guild_id, feat) else "🚫 desativada"
        lines.append(f"• `{feat}` — {estado}")
    lines += [
        "",
        "**Como mudar** (só admins/gestores):",
        "• `!config disable roll` — desligar uma função",
        "• `!config enable roll` — voltar a ligar",
        f"\nFunções: {', '.join(f'`{f}`' for f in FEATURES)}.",
        "Quando uma função está desligada, o Ajudante ignora-a por completo "
        "(útil se tiveres outro bot com o mesmo prefixo `!`).",
    ]
    return "\n".join(lines)

@bot.command(name="config")
async def config_cmd(ctx, action: str | None = None, feature: str | None = None):
    """!config -> ver | !config disable <função> | !config enable <função>"""
    if ctx.guild is None:
        await ctx.send("O `!config` só funciona dentro de um servidor.")
        return
    if not _is_manager(ctx.author):
        await ctx.send("Só administradores/gestores do servidor (permissão *Manage Server*) podem usar o `!config`.")
        return

    if action is None:
        await ctx.send(_render_config(ctx.guild.id))
        return

    action = action.lower()
    if action not in ("enable", "disable"):
        await ctx.send(_render_config(ctx.guild.id))
        return

    feat = (feature or "").lower()
    if feat not in FEATURES:
        await ctx.send(f"Função inválida. Opções: {', '.join(FEATURES)}.")
        return

    set_feature(ctx.guild.id, feat, action == "enable")
    estado = "ativada ✅" if action == "enable" else "desativada 🚫"
    await ctx.send(f"`{feat}` {estado} neste servidor.")

@bot.tree.command(name="config", description="Ligar/desligar funções do Ajudante neste servidor (só admins)")
async def config_slash(interaction: discord.Interaction, action: str | None = None, feature: str | None = None):
    if interaction.guild_id is None:
        await interaction.response.send_message("O config só funciona dentro de um servidor.", ephemeral=True)
        return
    if not _is_manager(interaction.user):
        await interaction.response.send_message(
            "Só administradores/gestores (permissão *Manage Server*) podem mudar a config.", ephemeral=True
        )
        return

    if action is None or action.lower() not in ("enable", "disable"):
        await interaction.response.send_message(_render_config(interaction.guild_id), ephemeral=True)
        return

    feat = (feature or "").lower()
    if feat not in FEATURES:
        await interaction.response.send_message(f"Função inválida. Opções: {', '.join(FEATURES)}.", ephemeral=True)
        return

    set_feature(interaction.guild_id, feat, action.lower() == "enable")
    estado = "ativada ✅" if action.lower() == "enable" else "desativada 🚫"
    await interaction.response.send_message(f"`{feat}` {estado} neste servidor.", ephemeral=True)

# ---- session scheduler -----------------------------------------------------
from datetime import datetime
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Europe/Lisbon"
SESSIONS_PATH = DATA_DIR_PATH / "sessions.json"

YES_EMOJI = "✅"
NO_EMOJI = "❌"

def _load_sessions() -> dict:
    try:
        with open(SESSIONS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("guilds"), dict):
                return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return {"guilds": {}}

_sessions = _load_sessions()

def _save_sessions() -> None:
    tmp = SESSIONS_PATH.with_suffix(".json.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_sessions, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SESSIONS_PATH)
    except OSError:
        logging.exception("Failed to save sessions to %s", SESSIONS_PATH)

def _guild_state(guild_id: int) -> dict:
    g = _sessions["guilds"].setdefault(str(guild_id), {})
    s = g.setdefault("settings", {})
    s.setdefault("timezone", DEFAULT_TZ)
    s.setdefault("role_id", None)
    s.setdefault("announce_channel_id", None)
    s.setdefault("remind_hours_before", 24)
    s.setdefault("players", {})  # {uid: {"name": str, "channel_id": int|None}}
    g.setdefault("active", None)
    return g

def _parse_when(text: str, tzname: str) -> int:
    """Accepts a Unix timestamp, a pasted <t:...:F>, or 'YYYY-MM-DD HH:MM' in the guild tz."""
    text = text.strip()
    if text.isdigit() and len(text) >= 9:
        return int(text)
    m = re.match(r"^<t:(\d+)(?::[a-zA-Z])?>$", text)
    if m:
        return int(m.group(1))
    tz = ZoneInfo(tzname)
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            dt = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return int(dt.replace(tzinfo=tz).timestamp())
    raise ValueError(
        "Data inválida. Usa `AAAA-MM-DD HH:MM` (ex.: `2026-08-15 21:00`), "
        "um timestamp Unix, ou cola um `<t:...:F>`."
    )

def _announce_message(state_settings: dict, sess: dict) -> str:
    role_id = state_settings.get("role_id")
    ping = f"\n<@&{role_id}>" if role_id else ""
    title = sess["title"]
    header = f'## "{title}"'
    if sess.get("chapter"):
        header += f" - {sess['chapter']}"
    lines = [header]
    if sess.get("subtitle"):
        lines.append(f"> ***{sess['subtitle']}***")
    lines.append(f"> ### <t:{sess['when']}:F>")
    lines.append(f"> <t:{sess['when']}:R>")
    return "\n".join(lines) + ping

def _confirm_message(state_settings: dict, sess: dict) -> str:
    role_id = state_settings.get("role_id")
    ping = f"<@&{role_id}>\n" if role_id else ""
    return (
        f"{ping}"
        f'Pessoal, **próxima sessão** de **"{sess["title"]}"** proposta para '
        f"<t:{sess['when']}:F> (<t:{sess['when']}:R>).\n\n"
        f"Respondam com {YES_EMOJI} se **conseguem comprometer-se** com a data, "
        f"ou {NO_EMOJI} se **não** conseguem, até <t:{sess['deadline']}:F> "
        f"(<t:{sess['deadline']}:R>). Não vou contar silêncio como confirmação. "
        f"Quem **não puder**, avise no seu chat pessoal.\n\n"
        f"Imprevistos reais acontecem, mas **evitem marcar** outros planos por cima "
        f"**depois** de confirmar a data."
    )

def _jump_link(guild_id: int, channel_id: int, message_id: int) -> str:
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"

async def _resolve_channel(channel_id: int):
    ch = bot.get_channel(channel_id)
    if ch is None:
        try:
            ch = await bot.fetch_channel(channel_id)
        except Exception:
            logging.exception("Failed to fetch channel %s", channel_id)
            return None
    return ch

async def _gather_confirmations(guild_id: int, sess: dict):
    """Returns (confirmed_ids, declined_ids, no_response_ids) based on reactions vs registered players."""
    yes, no = set(), set()
    channel = await _resolve_channel(sess["channel_id"])
    if channel is not None:
        try:
            msg = await channel.fetch_message(sess["message_id"])
            for reaction in msg.reactions:
                if str(reaction.emoji) == YES_EMOJI:
                    async for u in reaction.users():
                        if not u.bot:
                            yes.add(u.id)
                elif str(reaction.emoji) == NO_EMOJI:
                    async for u in reaction.users():
                        if not u.bot:
                            no.add(u.id)
        except Exception:
            logging.exception("Failed to read reactions for session in guild %s", guild_id)
    players = {int(uid) for uid in _guild_state(guild_id)["settings"]["players"]}
    # a ✅ wins over ❌ if someone reacted both
    confirmed = yes
    declined = no - yes
    no_response = players - yes - no
    return confirmed, declined, no_response

def _mentions(ids) -> str:
    return " ".join(f"<@{i}>" for i in ids) if ids else "—"

async def _create_session(interaction: discord.Interaction, *, style: str, title: str,
                          when: int, chapter: str | None, subtitle: str | None,
                          deadline: int | None):
    guild_id = interaction.guild_id
    g = _guild_state(guild_id)
    settings = g["settings"]

    channel = interaction.channel
    sess = {
        "title": title,
        "chapter": chapter,
        "subtitle": subtitle,
        "when": when,
        "deadline": deadline if deadline is not None else max(int(when - 2 * 86400), 0),
        "channel_id": channel.id,
        "message_id": None,
        "style": style,
        "sent": {"deadline": False, "before": False, "start": False, "post": False},
    }
    # confirm-style sessions track a deadline; announce-style ones are already decided
    if style == "announce":
        sess["sent"]["deadline"] = True
        content = _announce_message(settings, sess)
    else:
        content = _confirm_message(settings, sess)

    message = await channel.send(content)
    try:
        await message.add_reaction(YES_EMOJI)
        await message.add_reaction(NO_EMOJI)
    except discord.HTTPException:
        pass
    sess["message_id"] = message.id
    g["active"] = sess
    _save_sessions()
    return sess

# ---- reminder loop ----------------------------------------------------------
async def _do_deadline(guild_id: int, sess: dict):
    settings = _guild_state(guild_id)["settings"]
    confirmed, declined, no_response = await _gather_confirmations(guild_id, sess)
    channel = await _resolve_channel(sess["channel_id"])
    jump = _jump_link(guild_id, sess["channel_id"], sess["message_id"])
    if channel is not None:
        await channel.send(
            f"⏰ **Prazo de confirmação terminou** — sessão de **{sess['title']}** "
            f"em <t:{sess['when']}:F>.\n"
            f"{YES_EMOJI} Confirmados ({len(confirmed)}): {_mentions(confirmed)}\n"
            f"{NO_EMOJI} Não podem ({len(declined)}): {_mentions(declined)}\n"
            f"❓ Sem resposta ({len(no_response)}): {_mentions(no_response)}"
        )
    # nudge non-responders in their personal channels
    players = settings["players"]
    for uid in no_response:
        cid = players.get(str(uid), {}).get("channel_id")
        if not cid:
            continue
        pch = await _resolve_channel(cid)
        if pch is None:
            continue
        try:
            await pch.send(
                f"Ei <@{uid}>! Ainda não confirmaste a sessão de **{sess['title']}** "
                f"em <t:{sess['when']}:F> (<t:{sess['when']}:R>).\n"
                f"Reage {YES_EMOJI} ou {NO_EMOJI} aqui: {jump}"
            )
        except discord.HTTPException:
            logging.exception("Failed to nudge player %s", uid)

async def _do_before(guild_id: int, sess: dict):
    settings = _guild_state(guild_id)["settings"]
    channel = await _resolve_channel(sess["channel_id"])
    if channel is None:
        return
    confirmed, _declined, no_response = await _gather_confirmations(guild_id, sess)
    ping = f"<@&{settings['role_id']}>" if settings.get("role_id") else _mentions(confirmed)
    extra = ""
    if no_response:
        extra = f"\nAinda sem resposta: {_mentions(no_response)} — deem sinal! 🙏"
    await channel.send(
        f"⏳ **Falta pouco!** Sessão de **{sess['title']}** <t:{sess['when']}:R> "
        f"— <t:{sess['when']}:F>.\n"
        f"Confirmados ({len(confirmed)}): {_mentions(confirmed)}{extra}\n{ping}"
    )

async def _do_start(guild_id: int, sess: dict):
    settings = _guild_state(guild_id)["settings"]
    channel = await _resolve_channel(sess["channel_id"])
    if channel is None:
        return
    confirmed, _d, _n = await _gather_confirmations(guild_id, sess)
    ping = f"<@&{settings['role_id']}>" if settings.get("role_id") else _mentions(confirmed)
    await channel.send(
        f"🎲 **É HOJE!** A sessão de **{sess['title']}** começa <t:{sess['when']}:R>. "
        f"Preparem-se! {ping}"
    )

async def _do_post(guild_id: int, sess: dict):
    channel = await _resolve_channel(sess["channel_id"])
    if channel is not None:
        await channel.send(
            f"📖 A sessão de **{sess['title']}** terminou (ou já passou). "
            f"Obrigado a quem apareceu! Bora marcar a próxima? 🔥"
        )
    # clear active session so a new one can be scheduled
    _guild_state(guild_id)["active"] = None
    _save_sessions()

async def _tick_sessions():
    now = time.time()
    for gid_str in list(_sessions["guilds"].keys()):
        g = _sessions["guilds"][gid_str]
        sess = g.get("active")
        if not sess:
            continue
        gid = int(gid_str)
        sent = sess["sent"]
        when = sess["when"]
        remind_s = _guild_state(gid)["settings"].get("remind_hours_before", 24) * 3600
        changed = False
        try:
            if not sent.get("deadline") and now >= sess["deadline"] and now < when:
                await _do_deadline(gid, sess); sent["deadline"] = True; changed = True
            if not sent.get("before") and (when - remind_s) <= now < when:
                await _do_before(gid, sess); sent["before"] = True; changed = True
            if not sent.get("start") and when <= now < when + 3 * 3600:
                await _do_start(gid, sess); sent["start"] = True; changed = True
            if not sent.get("post") and now >= when + 3 * 3600:
                await _do_post(gid, sess); sent["post"] = True; changed = True
        except Exception:
            logging.exception("Reminder action failed for guild %s", gid)
        if changed:
            _save_sessions()

async def _session_scheduler_loop():
    await ready_event.wait()
    while True:
        try:
            await _tick_sessions()
        except Exception:
            logging.exception("session scheduler tick failed")
        await asyncio.sleep(30)

# ---- session commands (GM / admins only) -----------------------------------
async def _require_manager_slash(interaction: discord.Interaction) -> bool:
    if interaction.guild_id is None:
        await interaction.response.send_message("Só funciona dentro de um servidor.", ephemeral=True)
        return False
    if not _is_manager(interaction.user):
        await interaction.response.send_message(
            "Só administradores/gestores (permissão *Manage Server*) podem gerir sessões.", ephemeral=True
        )
        return False
    return True

@bot.tree.command(name="session_setup", description="Configurar o role a pingar, canal e fuso horário")
async def session_setup(interaction: discord.Interaction,
                        role: discord.Role | None = None,
                        announce_channel: discord.TextChannel | None = None,
                        timezone: str | None = None,
                        remind_hours_before: int | None = None):
    if not await _require_manager_slash(interaction):
        return
    settings = _guild_state(interaction.guild_id)["settings"]
    if role is not None:
        settings["role_id"] = role.id
    if announce_channel is not None:
        settings["announce_channel_id"] = announce_channel.id
    if timezone is not None:
        try:
            ZoneInfo(timezone)
        except Exception:
            await interaction.response.send_message(
                "Fuso horário inválido. Ex.: `Europe/Lisbon`.", ephemeral=True)
            return
        settings["timezone"] = timezone
    if remind_hours_before is not None:
        settings["remind_hours_before"] = max(1, remind_hours_before)
    _save_sessions()
    role_txt = f"<@&{settings['role_id']}>" if settings.get("role_id") else "—"
    await interaction.response.send_message(
        "⚙️ **Config de sessões**\n"
        f"• Role: {role_txt}\n"
        f"• Fuso: `{settings['timezone']}`\n"
        f"• Lembrete: {settings['remind_hours_before']}h antes\n"
        f"• Jogadores registados: {len(settings['players'])}",
        ephemeral=True,
    )

@bot.tree.command(name="session_player", description="Registar/atualizar um jogador e o seu chat pessoal")
async def session_player(interaction: discord.Interaction,
                         player: discord.User,
                         personal_channel: discord.TextChannel | None = None):
    if not await _require_manager_slash(interaction):
        return
    settings = _guild_state(interaction.guild_id)["settings"]
    settings["players"][str(player.id)] = {
        "name": player.display_name,
        "channel_id": personal_channel.id if personal_channel else None,
    }
    _save_sessions()
    ch_txt = f"<#{personal_channel.id}>" if personal_channel else "sem chat pessoal"
    await interaction.response.send_message(
        f"✅ Jogador <@{player.id}> registado ({ch_txt}). "
        f"Total: {len(settings['players'])}.", ephemeral=True)

@bot.tree.command(name="session_player_remove", description="Remover um jogador da lista")
async def session_player_remove(interaction: discord.Interaction, player: discord.User):
    if not await _require_manager_slash(interaction):
        return
    settings = _guild_state(interaction.guild_id)["settings"]
    if settings["players"].pop(str(player.id), None) is None:
        await interaction.response.send_message("Esse jogador não estava registado.", ephemeral=True)
        return
    _save_sessions()
    await interaction.response.send_message(
        f"🗑️ <@{player.id}> removido. Total: {len(settings['players'])}.", ephemeral=True)

@bot.tree.command(name="session_players", description="Ver os jogadores registados")
async def session_players(interaction: discord.Interaction):
    if not await _require_manager_slash(interaction):
        return
    players = _guild_state(interaction.guild_id)["settings"]["players"]
    if not players:
        await interaction.response.send_message(
            "Nenhum jogador registado. Usa `/session_player`.", ephemeral=True)
        return
    lines = []
    for uid, p in players.items():
        ch = f"<#{p['channel_id']}>" if p.get("channel_id") else "⚠️ sem chat"
        lines.append(f"• <@{uid}> — {ch}")
    await interaction.response.send_message(
        "👥 **Jogadores registados:**\n" + "\n".join(lines), ephemeral=True)

@bot.tree.command(name="session_propose",
                  description="Propor uma sessão e pedir confirmação (✅/❌) até um prazo")
async def session_propose(interaction: discord.Interaction,
                          title: str, when: str,
                          chapter: str | None = None,
                          subtitle: str | None = None,
                          deadline: str | None = None):
    if not await _require_manager_slash(interaction):
        return
    settings = _guild_state(interaction.guild_id)["settings"]
    try:
        when_ts = _parse_when(when, settings["timezone"])
        deadline_ts = _parse_when(deadline, settings["timezone"]) if deadline else None
    except ValueError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return
    await interaction.response.send_message("A publicar proposta de sessão… 📨", ephemeral=True)
    await _create_session(interaction, style="propose", title=title, when=when_ts,
                          chapter=chapter, subtitle=subtitle, deadline=deadline_ts)

@bot.tree.command(name="session_announce",
                  description="Anunciar uma sessão já marcada (mensagem de hype)")
async def session_announce(interaction: discord.Interaction,
                           title: str, when: str,
                           chapter: str | None = None,
                           subtitle: str | None = None):
    if not await _require_manager_slash(interaction):
        return
    settings = _guild_state(interaction.guild_id)["settings"]
    try:
        when_ts = _parse_when(when, settings["timezone"])
    except ValueError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return
    await interaction.response.send_message("A publicar anúncio de sessão… 🎲", ephemeral=True)
    await _create_session(interaction, style="announce", title=title, when=when_ts,
                          chapter=chapter, subtitle=subtitle, deadline=None)

@bot.tree.command(name="session_status", description="Ver quem confirmou / não confirmou a sessão ativa")
async def session_status(interaction: discord.Interaction):
    if not await _require_manager_slash(interaction):
        return
    sess = _guild_state(interaction.guild_id).get("active")
    if not sess:
        await interaction.response.send_message("Não há sessão ativa.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    confirmed, declined, no_response = await _gather_confirmations(interaction.guild_id, sess)
    await interaction.followup.send(
        f"📊 **{sess['title']}** — <t:{sess['when']}:F>\n"
        f"{YES_EMOJI} Confirmados ({len(confirmed)}): {_mentions(confirmed)}\n"
        f"{NO_EMOJI} Não podem ({len(declined)}): {_mentions(declined)}\n"
        f"❓ Sem resposta ({len(no_response)}): {_mentions(no_response)}",
        ephemeral=True,
    )

@bot.tree.command(name="session_cancel", description="Cancelar/limpar a sessão ativa")
async def session_cancel(interaction: discord.Interaction):
    if not await _require_manager_slash(interaction):
        return
    g = _guild_state(interaction.guild_id)
    if not g.get("active"):
        await interaction.response.send_message("Não há sessão ativa.", ephemeral=True)
        return
    g["active"] = None
    _save_sessions()
    await interaction.response.send_message("🛑 Sessão cancelada.", ephemeral=True)

# ---- send_message (falar pelo bot) -----------------------------------------
class _SendMessageModal(discord.ui.Modal, title="Enviar mensagem pelo bot"):
    def __init__(self, channel: discord.TextChannel):
        super().__init__()
        self.channel = channel
        self.message = discord.ui.TextInput(
            label=f"Mensagem para #{channel.name}"[:45],
            style=discord.TextStyle.paragraph,
            placeholder="Escreve aqui — Enter faz linha nova, markdown funciona.",
            max_length=2000,
        )
        self.add_item(self.message)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            await self.channel.send(str(self.message.value))
        except discord.HTTPException as e:
            await interaction.response.send_message(f"Falha ao enviar: {e}", ephemeral=True)
            return
        await interaction.response.send_message(f"📨 Enviado para {self.channel.mention}.", ephemeral=True)

@bot.tree.command(name="send_message", description="Enviar uma mensagem pelo bot para um canal (só admins)")
async def send_message_slash(interaction: discord.Interaction,
                             channel: discord.TextChannel,
                             message: str | None = None):
    if not await _require_manager_slash(interaction):
        return
    # without a message, open a modal — its textbox supports real multiline
    if message is None:
        await interaction.response.send_modal(_SendMessageModal(channel))
        return
    # inline message: slash inputs are single-line; allow literal \n for line breaks
    content = message.replace("\\n", "\n")
    try:
        await channel.send(content)
    except discord.HTTPException as e:
        await interaction.response.send_message(f"Falha ao enviar: {e}", ephemeral=True)
        return
    await interaction.response.send_message(f"📨 Enviado para {channel.mention}.", ephemeral=True)

@bot.command(name="send_message")
async def send_message_cmd(ctx, channel_id: str, *, message: str):
    """!send_message <channel_id> <mensagem> — suporta várias linhas."""
    if ctx.guild is None or not _is_manager(ctx.author):
        return
    try:
        cid = int(channel_id.strip("<#>"))
    except ValueError:
        await ctx.send("ID de canal inválido. Usa o ID numérico ou #canal.")
        return
    channel = await _resolve_channel(cid)
    if channel is None:
        await ctx.send("Canal não encontrado.")
        return
    try:
        await channel.send(message)
    except discord.HTTPException as e:
        await ctx.send(f"Falha ao enviar: {e}")
        return
    try:
        await ctx.message.add_reaction("📨")
    except discord.HTTPException:
        pass

# ---- Ficha Paranormal: convite para o site -----------------------------------
# /ficha_convite <email> → põe o e-mail na lista de convidados de https://ordemcodex.xyz.
# O bot não tem chave de admin: chama a função ficha_paranormal.invite_from_discord no Supabase, que só sabe
# acrescentar convites, confere o segredo FICHA_INVITE_SECRET (guardado só como hash na base) e deixa
# UM e-mail por utilizador do Discord. A URL e a chave publishable são públicas (as mesmas do site).
FICHA_SITE = "https://ordemcodex.xyz"
FICHA_SUPABASE_URL = os.getenv("FICHA_SUPABASE_URL", "https://zktdrataxwkfrdjdkrsl.supabase.co")
FICHA_SUPABASE_KEY = os.getenv("FICHA_SUPABASE_KEY", "sb_publishable_Ou76QfuuHEbRUeuEkxOW6Q_36E6j0qN")
FICHA_INVITE_SECRET = os.getenv("FICHA_INVITE_SECRET")
# Opcional: só estes servidores (IDs separados por vírgula). Vazio = qualquer servidor onde o bot está (nunca DM).
FICHA_GUILD_IDS = {int(x) for x in os.getenv("FICHA_GUILD_IDS", "").replace(" ", "").split(",") if x.isdigit()}
_EMAIL_RE = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$")  # igual à da função na base

async def _ficha_invite(email: str, user: discord.abc.User) -> str:
    """Devolve o estado da função: added | already_invited | already_linked:<e-mail> | invalid_email | unauthorized."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        async with session.post(
            f"{FICHA_SUPABASE_URL}/rest/v1/rpc/invite_from_discord",
            headers={
                "apikey": FICHA_SUPABASE_KEY,
                "Content-Type": "application/json",
                "Content-Profile": "ficha_paranormal",
            },
            json={
                "p_email": email,
                "p_discord_user_id": str(user.id),
                "p_discord_name": user.name,
                "p_secret": FICHA_INVITE_SECRET,
            },
        ) as resp:
            if resp.status != 200:
                # Sem o corpo da resposta no log: pode conter o e-mail.
                raise RuntimeError(f"Supabase HTTP {resp.status}")
            return await resp.json()

@bot.tree.command(name="ficha_convite", description="Liberar o teu e-mail no site da Ficha Paranormal (ordemcodex.xyz)")
@app_commands.guild_only()  # em DM não há /config para desligar
@app_commands.describe(email="O e-mail com que vais entrar no site")
async def ficha_convite_slash(interaction: discord.Interaction, email: str):
    if interaction.guild_id is None or (FICHA_GUILD_IDS and interaction.guild_id not in FICHA_GUILD_IDS):
        await interaction.response.send_message("Este comando só funciona no servidor da campanha.", ephemeral=True)
        return
    if not feature_enabled(interaction.guild_id, "ficha"):
        await interaction.response.send_message("Esta função está desativada neste servidor.", ephemeral=True)
        return
    email = email.strip().lower()
    if not _EMAIL_RE.match(email):
        await interaction.response.send_message("Isso não parece um e-mail. Ex.: `/ficha_convite email:nome@gmail.com`", ephemeral=True)
        return
    if not FICHA_INVITE_SECRET:
        await interaction.response.send_message("Os convites ainda não estão configurados neste bot. Fala com o Tiago.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        status = await _ficha_invite(email, interaction.user)
    except Exception:
        logging.exception("ficha_convite failed")
        await interaction.followup.send("Não consegui falar com o site agora. Tenta de novo daqui a pouco.", ephemeral=True)
        return
    has_account = isinstance(status, str) and status.endswith(":has_account")
    if has_account:
        status = status[: -len(":has_account")]
    if has_account:
        entrar = (f"Abre {FICHA_SITE}, escreve `{email}`, carrega em **Continuar** e entra com a tua senha "
                  "(se não te lembras, há **Esqueci a senha** lá mesmo).")
    else:
        entrar = f"Abre {FICHA_SITE}, escreve `{email}` e carrega em **Continuar** — o site pede-te para criares a senha."
    if status == "added":
        msg = f"✅ Feito! `{email}` está liberado na Ficha Paranormal.\n{entrar}"
    elif status == "already_invited":
        msg = f"ℹ️ `{email}` já estava liberado.\n{entrar}"
    elif isinstance(status, str) and status.startswith("already_linked:"):
        msg = (f"Já liberaste `{status.split(':', 1)[1]}` com a tua conta do Discord (é um e-mail por pessoa). "
               "Se precisas de trocar, fala com o Tiago.")
    elif status == "invalid_email":
        msg = "Esse e-mail não é válido. Confere e tenta de novo."
    elif status == "unauthorized":
        logging.error("ficha_convite: secret mismatch — FICHA_INVITE_SECRET não bate com o hash no Supabase (rodar?)")
        msg = "Os convites estão com um problema de configuração. Fala com o Tiago."
    else:
        logging.error("ficha_convite: unexpected status %r", status)
        msg = "Algo correu mal com o convite. Fala com o Tiago."
    await interaction.followup.send(msg, ephemeral=True)

# ---- Ficha Paranormal: rolagens da ficha → Discord ---------------------------
# O site (ordemcodex.xyz) manda cada rolagem para POST /webhook/ficha-roll com o access token do Supabase do
# jogador (Authorization: Bearer …). Sem segredo partilhado no browser: o bot confirma o token no Supabase
# (/auth/v1/user) e que a conta está na lista de convidados (rpc ficha_paranormal.am_i_allowed), e só então posta
# um embed. Para onde: cada FICHA pode estar ligada a um canal. A ficha pede um código a POST /webhook/ficha-link
# (6 letras, 10 min, só em memória) e alguém corre /ficha_ligar <código> no canal da mesa; quem corre tem de poder
# escrever lá (e o bot também). A ligação fica em _config["ficha_roll"]["sheets"][uid][ficha]. Cada rolagem traz
# `sheet`: ficha ligada → esse canal, re-verificando quem ligou e o bot (se já não dá: 403, nada é postado); ficha
# não ligada → o padrão (/ficha_canal_padrao, só o dono do bot), senão FICHA_ROLL_CHANNEL_ID. Ordem 1 e Ordem 2.
# Fichas do /dds (Desespero da Solidão): sem conta no site, a ficha manda `Authorization: DDS <palavra-chave>`. O bot
# confirma a palavra no Supabase (rpc ficha_paranormal.dds_enter → id da personagem ou null) e posta sempre em
# DDS_ROLL_CHANNEL_ID (ligações de `sheet` não contam). A palavra nunca vai para o log, só a personagem.
import hashlib
import base64
import secrets
from collections import deque

FICHA_ROLL_PATH = "/webhook/ficha-roll"
FICHA_LINK_PATH = "/webhook/ficha-link"  # a ficha pede o código, vê o estado da ligação e desliga
FICHA_ROLL_CHANNEL_ID = int(os.getenv("FICHA_ROLL_CHANNEL_ID", "1165819468354687066"))
DDS_ROLL_CHANNEL_ID = int(os.getenv("DDS_ROLL_CHANNEL_ID", "1165819468354687066"))  # #rolagens AKRASIA
DDS_KEY_MAX = 64                 # chars da palavra-chave do /dds
_DDS_CHARACTER_RE = re.compile(r"^[a-z]{2,20}$")  # o mesmo check da tabela dds_sheets
FICHA_ROLL_ORIGINS = frozenset(
    o.strip().rstrip("/") for o in os.getenv(
        "FICHA_ROLL_ORIGINS",
        "https://ordemcodex.xyz,https://www.ordemcodex.xyz,"
        "https://ficha-paranormal-preview-production.up.railway.app,http://localhost:5184",
    ).split(",") if o.strip()
)
FICHA_ROLL_KINDS = ("atributo", "pericia", "ataque", "ritual", "livre", "op2")
OP2_ROLES = ("atributo", "pericia", "bonus", "pavor")
OP2_SIDES = (4, 6, 8, 10, 12, 20)
OP2_MAX_DICE = 20                # rolagem normal: até 4 + pavor; dados livres (Dados, Lesão, Trauma) podem ter mais
# Só o que depende dos dados. Passar ou falhar é com a mesa: o site não sabe a DT real, por isso não há veredito.
OP2_OUTCOMES = {                 # resultado → (marca depois do total, cor do embed): as mesmas das rolagens de Ordem 1
    "normal": ("", 0x2B2D31),
    "critico": (" 💥 **Crítico!**", 0x2ECC71),
    "falha-critica": (" 💀 **Falha crítica**", 0xE74C3C),
}
OP2_PERFIS = ("vigilante", "executor", "analista")
FICHA_ROLL_MAX_BODY = 4096       # bytes
FICHA_ROLL_TEXT_MAX = 200        # chars por campo de texto (corta com "…")
FICHA_ROLL_NUM_MAX = 1_000_000   # |número| máximo aceite
FICHA_ROLL_AUTH_TTL = 300        # s — cache de tokens já confirmados
FICHA_ROLL_RATE = (8, 10.0)      # 8 rolagens / 10 s por utilizador
FICHA_ROLL_AUTH_RATE = (30, 60.0)  # 30 verificações novas no Supabase / 60 s por IP (cache miss)
FICHA_ROLL_AUTH_GLOBAL_RATE = (120, 60.0)  # teto GLOBAL de verificações novas / 60 s (não depende de headers)
FICHA_ROLL_AUTH_NEG_TTL = 60       # s — tokens recusados (401) ficam em cache negativa
FICHA_LINK_MAX_BODY = 1024         # bytes
FICHA_LINK_RATE = (30, 60.0)       # 30 pedidos / 60 s por utilizador do site (code / status / unlink)
FICHA_LINK_FAIL_RATE = (5, 60.0)   # 5 códigos errados / 60 s por pessoa no Discord (/ficha_ligar)
FICHA_LINK_ACTIONS = ("code", "status", "unlink")
FICHA_LINK_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # sem I, O, 0, 1: não se confundem ao copiar
FICHA_LINK_CODE_LEN = 6
FICHA_LINK_CODE_TTL = 600          # s — validade de um código
FICHA_LINK_MAX_PENDING = 2000      # códigos vivos no total (em memória)
FICHA_LINK_MAX_PER_UID = 100       # fichas ligadas por conta do site
FICHA_LINK_MAX_PENDING_PER_UID = 10  # códigos vivos por conta do site (o resto do teto global fica para os outros)
FICHA_LINK_NAME_MAX = 80           # chars do nome da personagem guardado com o código
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_JWT_RE = re.compile(r"^[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+$")
_CTRL_RE = re.compile("[\x00-\x1f\x7f\u200b-\u200f\u2028\u2029]+")


# Texto do /ficha_ligar (cópia da spec de UX, 2026-11-06). Tudo o que a pessoa lê está aqui.
# {personagem} e {user} já chegam escapados / como menção; {mention} é a menção do canal.
FICHA_LINK_TEXT = {
    "command": "Ligar uma ficha do site a este canal: as rolagens dela passam a aparecer aqui",
    "option": "O código que aparece na ficha, em Ligar a um canal (ex.: 7KQ2M9)",
    "linked": "🔗 **{personagem}** agora rola aqui.{antes}\n-# Ligada por {user}. Para desligar, abre a ficha.",
    "linked_unnamed": "A ficha",  # quando a ficha não mandou o nome da personagem
    "before": " (antes: <#{channel}>)",  # a ficha já estava ligada a outro canal
    "unknown_code": "Esse código não vale (está errado ou expirou). Gera outro na ficha, em **Ligar a um canal**.",
    "rate_limited": "Muitos códigos errados seguidos. Espera um minuto e tenta de novo.",
    "too_many_links": ("Esta conta do site já tem {max} fichas ligadas a canais. Desliga uma na ficha "
                       "(**Ligar a um canal → Desligar**) e tenta de novo."),
    # variante "ligar" das mensagens de _ficha_canal_problem (o /ficha_canal_padrao mantém as dele)
    "not_text": "Usa o comando num canal de texto ou numa thread pública.",
    "guild_not_allowed": "As rolagens da ficha não podem vir para este servidor.",
    "private_thread": "Threads privadas não dão. Usa o comando num canal ou numa thread pública.",
    "user_cannot_post": "Tu não podes escrever em {mention}, por isso a ficha não pode rolar aqui.",
    "bot_cannot_post": "Eu não consigo escrever em {mention} (preciso de ver o canal, enviar mensagens e inserir links).",
    "disabled": "As rolagens da ficha estão desativadas neste servidor. Um admin pode ligá-las em `/config`.",
}


class FichaRollError(ValueError):
    """Payload inválido; a mensagem vai para o cliente em `detail`."""


class SlidingWindowLimiter:
    """No máximo `limit` eventos por `window` segundos por chave (janela deslizante — rajadas não passam)."""

    def __init__(self, limit: int, window: float, max_keys: int = 5000):
        self.limit, self.window, self.max_keys = limit, window, max_keys
        self._hits: dict[str, deque] = {}

    def hit(self, key: str, now: float | None = None) -> float:
        """Regista um evento. Devolve 0 se permitido, senão os segundos até haver vaga (nada é registado)."""
        now = time.monotonic() if now is None else now
        q = self._hits.get(key)
        if q is None:
            if len(self._hits) >= self.max_keys:
                self._prune(now)
            q = self._hits[key] = deque()
        while q and now - q[0] >= self.window:
            q.popleft()
        if len(q) >= self.limit:
            return max(0.001, self.window - (now - q[0]))
        q.append(now)
        return 0.0

    def peek(self, key: str, now: float | None = None) -> float:
        """Como hit, mas sem registar: 0 se ainda há vaga, senão os segundos até haver."""
        now = time.monotonic() if now is None else now
        q = self._hits.get(key)
        while q and now - q[0] >= self.window:
            q.popleft()
        if q and len(q) >= self.limit:
            return max(0.001, self.window - (now - q[0]))
        return 0.0

    def _prune(self, now: float) -> None:
        for k in [k for k, q in self._hits.items() if not q or now - q[-1] >= self.window]:
            del self._hits[k]
        if len(self._hits) >= self.max_keys:  # ainda cheio (ataque): começa do zero em vez de crescer
            self._hits.clear()


def _ficha_text(value, field: str, required: bool = False, max_len: int = FICHA_ROLL_TEXT_MAX) -> str | None:
    if value is None:
        if required:
            raise FichaRollError(f"{field} is required")
        return None
    if not isinstance(value, str):
        raise FichaRollError(f"{field} must be a string")
    text = " ".join(_CTRL_RE.sub(" ", value).split())  # uma linha só, sem caracteres de controlo
    if not text:
        if required:
            raise FichaRollError(f"{field} must not be empty")
        return None
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _ficha_num(value, field: str, required: bool = False):
    if value is None:
        if required:
            raise FichaRollError(f"{field} is required")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FichaRollError(f"{field} must be a number")
    if not math.isfinite(value) or abs(value) > FICHA_ROLL_NUM_MAX:
        raise FichaRollError(f"{field} out of range")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value


def _ficha_flag(value, field: str) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise FichaRollError(f"{field} must be a boolean")
    return value


def _ficha_damage(damage) -> dict | None:
    if damage is None:
        return None
    if not isinstance(damage, dict):
        raise FichaRollError("damage must be an object")
    return {
        "total": _ficha_num(damage.get("total"), "damage.total", required=True),
        "breakdown": _ficha_text(damage.get("breakdown"), "damage.breakdown"),
    }


def _op2_die(die, i: int) -> dict:
    field = f"dice[{i}]"
    if not isinstance(die, dict):
        raise FichaRollError(f"{field} must be an object")
    role = die.get("role")
    if role not in OP2_ROLES:
        raise FichaRollError(f"{field}.role must be one of {list(OP2_ROLES)}")
    sides = _ficha_num(die.get("sides"), f"{field}.sides", required=True)
    if sides not in OP2_SIDES:
        raise FichaRollError(f"{field}.sides must be one of {list(OP2_SIDES)}")
    value = _ficha_num(die.get("value"), f"{field}.value", required=True)
    if not isinstance(value, int) or not 1 <= value <= sides:
        raise FichaRollError(f"{field}.value must be a whole number from 1 to {sides}")
    return {
        "role": role,
        "sides": sides,
        "value": value,
        "cancelled": _ficha_flag(die.get("cancelled"), f"{field}.cancelled"),
        "dropped": _ficha_flag(die.get("dropped"), f"{field}.dropped"),
        "label": _ficha_text(die.get("label"), f"{field}.label"),
    }


def _op2_validate(data: dict) -> dict:
    """Rolagem da ficha de Ordem 2: dados com papel e tamanho, em vez do texto livre dos outros kinds."""
    dice = data.get("dice")
    if not isinstance(dice, list) or not dice:
        raise FichaRollError("dice must be a non-empty array")
    if len(dice) > OP2_MAX_DICE:
        raise FichaRollError(f"dice must have at most {OP2_MAX_DICE} entries")
    outcome = data.get("outcome")
    if not isinstance(outcome, str) or outcome not in OP2_OUTCOMES:
        raise FichaRollError(f"outcome must be one of {list(OP2_OUTCOMES)}")
    perfil = data.get("perfil")
    if perfil is not None and (not isinstance(perfil, str) or perfil not in OP2_PERFIS):
        raise FichaRollError(f"perfil must be one of {list(OP2_PERFIS)}")
    # Dados livres (só bônus): não são um teste de perícia + atributo, então RA e RB não se aplicam.
    free = all(isinstance(d, dict) and d.get("role") == "bonus" for d in dice)
    return {
        "agent": _ficha_text(data.get("agent"), "agent", required=True),
        "title": _ficha_text(data.get("title"), "title", required=True),
        "kind": "op2",
        "perfil": perfil,
        "dice": [_op2_die(d, i) for i, d in enumerate(dice)],
        "total": _ficha_num(data.get("total"), "total", required=True),
        "ra": _ficha_num(data.get("ra"), "ra", required=free is False),
        "rb": _ficha_num(data.get("rb"), "rb", required=free is False),
        "outcome": outcome,
        "damage": _ficha_damage(data.get("damage")),
        "extra": _ficha_text(data.get("extra"), "extra"),
        "followUp": _ficha_text(data.get("followUp"), "followUp"),
        "sheet": _ficha_sheet_field(data.get("sheet")),
    }


def _ficha_sheet_field(value) -> str | None:
    """Id da ficha (uuid, guardado em minúsculas) ou None. `channel` (versões antigas da ficha) é ignorado."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _UUID_RE.match(value):
        raise FichaRollError("sheet must be a sheet id (uuid)")
    return value.lower()


def ficha_roll_validate(data) -> dict:
    """Valida e normaliza o corpo do POST. Campos desconhecidos são ignorados. Levanta FichaRollError."""
    if not isinstance(data, dict):
        raise FichaRollError("body must be a JSON object")
    kind = data.get("kind")
    if kind not in FICHA_ROLL_KINDS:
        raise FichaRollError(f"kind must be one of {list(FICHA_ROLL_KINDS)}")
    if kind == "op2":
        return _op2_validate(data)
    out = {
        "agent": _ficha_text(data.get("agent"), "agent", required=True),
        "title": _ficha_text(data.get("title"), "title", required=True),
        "kind": kind,
        "notation": _ficha_text(data.get("notation"), "notation"),
        "dice": _ficha_text(data.get("dice"), "dice"),
        "total": _ficha_num(data.get("total"), "total"),
        "attack": None,
        "damage": None,
        "extra": _ficha_text(data.get("extra"), "extra"),
        "sheet": _ficha_sheet_field(data.get("sheet")),
    }
    attack = data.get("attack")
    if attack is not None:
        if not isinstance(attack, dict):
            raise FichaRollError("attack must be an object")
        critical = attack.get("critical", 0)
        if critical is None:
            critical = 0
        if isinstance(critical, bool) or critical not in (-1, 0, 1):
            raise FichaRollError("attack.critical must be -1, 0 or 1")
        out["attack"] = {
            "total": _ficha_num(attack.get("total"), "attack.total", required=True),
            "critical": int(critical),
            "info": _ficha_text(attack.get("info"), "attack.info"),
        }
    out["damage"] = _ficha_damage(data.get("damage"))
    if out["total"] is None and out["attack"] is None and out["damage"] is None:
        raise FichaRollError("one of total, attack or damage is required")
    return out


def _fmt_num(n) -> str:
    return str(n) if isinstance(n, int) else f"{n:.2f}".rstrip("0").rstrip(".")


def _op2_shown_dice(dice: list[dict]) -> list[dict]:
    """Ordem de leitura: perícia, atributo, bônus, pavor. Os rótulos seguem a mesma ordem, para baterem com os dados."""
    order = ("pericia", "atributo", "bonus", "pavor")
    return sorted(dice, key=lambda d: order.index(d["role"]))


def _op2_values(dice: list[dict]) -> str:
    """[7, 3]; dado cancelado (pavor) ou descartado (limite de 3 somados) sai riscado, como nas rolagens de Ordem 1."""
    shown = (f"~~{d['value']}~~" if d["cancelled"] or d["dropped"] else str(d["value"]) for d in dice)
    return f"[{', '.join(shown)}]"


def _op2_embed_parts(p: dict) -> dict:
    """Igual às rolagens de Ordem 1 (Tiago, 2026-11-01): notação → dados, total, dano. Sem rodapé; RA e RB à parte."""
    esc = discord.utils.escape_markdown
    mark, color = OP2_OUTCOMES[p["outcome"]]
    head = f"🎲 {esc(p['agent'])} - {esc(p['title'])}"
    if len(head) > 256:  # limite do Discord para o título do embed
        head = head[:255] + "…"
    dice = _op2_shown_dice(p["dice"])
    summed = [d for d in dice if d["role"] != "pavor"]
    fear = [d for d in dice if d["role"] == "pavor"]
    notation = "+".join(f"d{d['sides']}" for d in summed)
    rolled = " → ".join(g for g in (f"`{notation}`" if notation else "", _op2_values(summed) if summed else "") if g)
    if fear:
        rolled = " · ".join(g for g in (rolled, f"pavor `d{fear[0]['sides']}` → {fear[0]['value']}") if g)
    free = all(d["role"] == "bonus" for d in dice)
    tally = "" if free else f"RA {_fmt_num(p['ra'])} · RB {_fmt_num(p['rb'])}"
    lines = []
    if p.get("followUp"):
        lines.append(f"*{esc(p['followUp'])}*")
    dmg = p.get("damage")
    if dmg:  # ataque: como em Ordem 1, "Ataque" no lugar de "Total", com as perícias e os dados em itálico
        lines.append(f"**Ataque: {_fmt_num(p['total'])}**{mark}")
        labels = " + ".join(esc(d["label"]) for d in dice if d["label"])
        lines.append(" · ".join(g for g in (labels, rolled, tally) if g))
        line = f"**Dano: {_fmt_num(dmg['total'])}**"
        if dmg.get("breakdown"):
            line += f" — {esc(dmg['breakdown'])}"
        lines.append(line)
    else:
        lines.append(rolled)
        lines.append(f"**Total: {_fmt_num(p['total'])}**{mark}")
        if tally:
            lines.append(tally)
    if p.get("extra"):
        lines.append(esc(p["extra"]))
    return {"title": head, "description": "\n".join(lines)[:4096], "color": color, "footer": None}


def ficha_roll_embed_parts(p: dict) -> dict:
    """Texto do embed (puro, testável): {title, description, color}. Todo o texto do utilizador sai escapado."""
    if p.get("kind") == "op2":
        return _op2_embed_parts(p)
    esc = discord.utils.escape_markdown
    agent, title = p["agent"], p["title"]
    head = f"🎲 {esc(agent)} — {esc(title)}"
    if len(head) > 256:  # limite do Discord para o título do embed
        head = head[:255] + "…"
    lines: list[str] = []
    dice_line = []
    if p.get("notation"):
        dice_line.append(f"`{p['notation'].replace('`', 'ˋ')}`")
    if p.get("dice"):
        dice_line.append(esc(p["dice"]))
    if dice_line:
        lines.append(" → ".join(dice_line))
    if p.get("total") is not None:
        lines.append(f"**Total: {_fmt_num(p['total'])}**")
    color = 0x2B2D31
    atk = p.get("attack")
    if atk:
        mark = {1: " 💥 **Crítico!**", -1: " 💀 **Falha crítica**"}.get(atk["critical"], "")
        lines.append(f"**Ataque: {_fmt_num(atk['total'])}**{mark}")
        if atk.get("info"):
            lines.append(f"*{esc(atk['info'])}*")
        color = {1: 0x2ECC71, -1: 0xE74C3C}.get(atk["critical"], color)
    dmg = p.get("damage")
    if dmg:
        line = f"**Dano: {_fmt_num(dmg['total'])}**"
        if dmg.get("breakdown"):
            line += f" — {esc(dmg['breakdown'])}"
        lines.append(line)
    if p.get("extra"):
        lines.append(esc(p["extra"]))
    return {"title": head, "description": "\n".join(lines)[:4096], "color": color}


def ficha_roll_embed(p: dict) -> discord.Embed:
    parts = ficha_roll_embed_parts(p)
    embed = discord.Embed(title=parts["title"], description=parts["description"], color=parts["color"])
    footer = parts.get("footer", "ordemcodex.xyz")  # OP2 não tem rodapé (Tiago, 2026-11-01); os outros tipos continuam iguais
    if footer:
        embed.set_footer(text=footer)
    return embed


def _jwt_exp(token: str) -> float | None:
    """`exp` do JWT, SEM verificar a assinatura — só serve para não guardar na cache além da validade."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return float(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None
    except Exception:
        return None


def bearer_token(header: str | None) -> str | None:
    if not header or not header.startswith("Bearer "):
        return None
    token = header[7:].strip()
    if not token or len(token) > 4096 or not _JWT_RE.match(token):
        return None
    return token


def dds_keyword(header: str | None) -> str | None:
    """Palavra-chave de `Authorization: DDS <palavra>` (até 64 chars, imprimíveis) ou None.
    O aiohttp lê os headers como UTF-8 com surrogateescape; um browser que mande latin-1 (ex.: "ã" num byte só)
    chega com surrogates — refaz-se a partir dos bytes: UTF-8 se for válido, senão latin-1."""
    if not header or not header.startswith("DDS "):
        return None
    raw = header[4:].encode("utf-8", "surrogateescape")
    try:
        key = raw.decode("utf-8")
    except UnicodeDecodeError:
        key = raw.decode("latin-1")
    key = key.strip()
    if not key or len(key) > DDS_KEY_MAX or not key.isprintable():
        return None
    return key


class FichaAuthError(Exception):
    def __init__(self, status: int, code: str, retry_after: float = 0.0):
        super().__init__(code)
        self.status, self.code, self.retry_after = status, code, retry_after


_ficha_auth_cache: dict[str, tuple[str, float]] = {}  # sha256(token) → (user_id, expira_em epoch)
_ficha_auth_neg_cache: dict[str, float] = {}          # sha256(token) → expira_em epoch (token recusado, 401)
_ficha_roll_limiter = SlidingWindowLimiter(*FICHA_ROLL_RATE)
_ficha_link_limiter = SlidingWindowLimiter(*FICHA_LINK_RATE)
_ficha_link_fail_limiter = SlidingWindowLimiter(*FICHA_LINK_FAIL_RATE)  # por id do Discord
_ficha_auth_limiter = SlidingWindowLimiter(*FICHA_ROLL_AUTH_RATE)
_ficha_auth_global_limiter = SlidingWindowLimiter(*FICHA_ROLL_AUTH_GLOBAL_RATE)
_ficha_http: aiohttp.ClientSession | None = None
# cache dos canais fixos: "default" (fichas não ligadas) e "dds"; os canais das fichas ligadas são resolvidos a cada vez
_ficha_roll_channels: dict[str, object] = {}
# Códigos do /ficha_ligar à espera, só em memória (perdem-se ao reiniciar: a ficha pede outro).
_ficha_link_codes: dict[str, dict] = {}  # código → {"uid", "sheet", "name", "expires" (epoch)}


def _ficha_channels() -> dict:
    """Canais das rolagens no guild_config.json (mesmo volume): {"default": id|None, "sheets": {uid: {ficha: {...}}}}.
    "users" (escolhas antigas do /ficha_canal, por conta do Discord) fica no ficheiro, sem uso."""
    cfg = _config.setdefault("ficha_roll", {})
    if not isinstance(cfg.get("sheets"), dict):
        cfg["sheets"] = {}
    cfg.setdefault("default", None)
    return cfg


def ficha_target_channel_id() -> tuple[int, str]:
    """Canal das fichas não ligadas e de onde veio: ("default" | "env"). Puro, sem Discord."""
    cfg = _ficha_channels()
    if str(cfg.get("default") or "").isdigit():
        return int(cfg["default"]), "default"
    return FICHA_ROLL_CHANNEL_ID, "env"


def ficha_set_default_channel(channel_id: int | None) -> None:
    """Canal padrão (/ficha_canal_padrao). None = volta a FICHA_ROLL_CHANNEL_ID."""
    _ficha_channels()["default"] = str(channel_id) if channel_id else None
    _save_config()


def ficha_link_binding(uid: str, sheet: str) -> dict | None:
    """A ligação (uid, ficha) → {"channel", "guild", "by", "at"}, ou None (também se o registo estiver estragado)."""
    mine = _ficha_channels()["sheets"].get(uid)
    entry = mine.get(sheet) if isinstance(mine, dict) else None
    if (not isinstance(entry, dict) or not str(entry.get("channel", "")).isdigit()
            or not str(entry.get("by", "")).isdigit()):
        return None
    return entry


def ficha_link_pending(uid: str, sheet: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return any(v["uid"] == uid and v["sheet"] == sheet and v["expires"] > now for v in _ficha_link_codes.values())


def ficha_link_new_code(uid: str, sheet: str, name: str | None, now: float | None = None) -> str | None:
    """Código novo para (uid, ficha); o anterior desse par deixa de valer. None se já há códigos demais."""
    now = time.time() if now is None else now
    for code in [c for c, v in _ficha_link_codes.items()
                 if v["expires"] <= now or (v["uid"] == uid and v["sheet"] == sheet)]:
        del _ficha_link_codes[code]
    if len(_ficha_link_codes) >= FICHA_LINK_MAX_PENDING:
        return None
    if sum(1 for v in _ficha_link_codes.values() if v["uid"] == uid) >= FICHA_LINK_MAX_PENDING_PER_UID:
        return None
    while True:
        code = "".join(secrets.choice(FICHA_LINK_ALPHABET) for _ in range(FICHA_LINK_CODE_LEN))
        if code not in _ficha_link_codes:
            break
    _ficha_link_codes[code] = {"uid": uid, "sheet": sheet, "name": name, "expires": now + FICHA_LINK_CODE_TTL}
    return code


def ficha_link_unlink(uid: str, sheet: str) -> None:
    """Apaga a ligação e o código à espera da ficha."""
    for code in [c for c, v in _ficha_link_codes.items() if v["uid"] == uid and v["sheet"] == sheet]:
        del _ficha_link_codes[code]
    sheets = _ficha_channels()["sheets"]
    mine = sheets.get(uid)
    if isinstance(mine, dict) and sheet in mine:
        del mine[sheet]
        if not mine:
            del sheets[uid]
        _save_config()


def _ficha_link_code_norm(code) -> str:
    return "".join(str(code or "").split()).replace("-", "").upper()


def ficha_link_consume(code, channel, user, me, now: float | None = None) -> tuple[bool, str]:
    """O que o /ficha_ligar faz (sem Interaction, testável): (True, resposta pública) se ligou, senão
    (False, erro só para quem correu). Código errado conta para o limite por pessoa; canal que não serve não
    gasta o código."""
    now = time.time() if now is None else now
    t = FICHA_LINK_TEXT
    who = str(user.id)
    if _ficha_link_fail_limiter.peek(who):
        return False, t["rate_limited"]
    key = _ficha_link_code_norm(code)
    pending = _ficha_link_codes.get(key)
    if pending is not None and pending["expires"] <= now:
        del _ficha_link_codes[key]
        pending = None
    if pending is None:
        _ficha_link_fail_limiter.hit(who)
        return False, t["unknown_code"]
    problem = _ficha_canal_problem(channel, user, me, texts=t)
    if problem:
        return False, problem
    uid, sheet = pending["uid"], pending["sheet"]
    sheets = _ficha_channels()["sheets"]
    mine = sheets.get(uid) if isinstance(sheets.get(uid), dict) else None
    if mine is not None and sheet not in mine and len(mine) >= FICHA_LINK_MAX_PER_UID:
        return False, t["too_many_links"].format(max=FICHA_LINK_MAX_PER_UID)
    old = ficha_link_binding(uid, sheet)
    before = t["before"].format(channel=old["channel"]) if old and old["channel"] != str(channel.id) else ""
    if mine is None:
        mine = sheets[uid] = {}
    mine[sheet] = {"channel": str(channel.id), "guild": str(channel.guild.id), "by": who, "at": int(now)}
    del _ficha_link_codes[key]
    _save_config()
    # quem acabou de ligar pode escrever aqui agora: o cache de membros (60 s) não pode dizer o contrário
    t_now = time.time()
    _bounded_put(_ficha_member_cache, (channel.guild.id, who), (user, t_now + 60), t_now, lambda v: v[1])
    name = pending.get("name")
    shown = (discord.utils.escape_mentions(discord.utils.escape_markdown(name)) if name else t["linked_unnamed"])
    return True, t["linked"].format(personagem=shown, antes=before, user=user.mention)


def _ficha_http_session() -> aiohttp.ClientSession:
    global _ficha_http
    if _ficha_http is None or _ficha_http.closed:
        _ficha_http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
    return _ficha_http


async def _ficha_check_token(token: str) -> str:
    """Devolve o user id do Supabase se o token é válido E a conta é convidada. Levanta FichaAuthError."""
    headers = {"apikey": FICHA_SUPABASE_KEY, "Authorization": f"Bearer {token}"}
    session = _ficha_http_session()

    async def get_user():
        async with session.get(f"{FICHA_SUPABASE_URL}/auth/v1/user", headers=headers) as r:
            if r.status in (401, 403):
                raise FichaAuthError(401, "unauthorized")
            if r.status != 200:
                raise FichaAuthError(503, "auth_unavailable")
            body = await r.json(content_type=None)
            uid = body.get("id") if isinstance(body, dict) else None
            if not isinstance(uid, str) or not uid:
                raise FichaAuthError(401, "unauthorized")
            return uid

    async def allowed():
        async with session.post(
            f"{FICHA_SUPABASE_URL}/rest/v1/rpc/am_i_allowed",
            headers={**headers, "Content-Type": "application/json", "Content-Profile": "ficha_paranormal"},
            json={},
        ) as r:
            if r.status in (401, 403):
                raise FichaAuthError(401, "unauthorized")
            if r.status != 200:
                raise FichaAuthError(503, "auth_unavailable")
            return (await r.json(content_type=None)) is True

    try:
        uid, ok = await asyncio.gather(get_user(), allowed())
    except FichaAuthError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        raise FichaAuthError(503, "auth_unavailable")
    if not ok:
        raise FichaAuthError(403, "not_allowed")
    return uid


def _bounded_put(cache: dict, key: str, value, now: float, expiry_of, max_size: int = 1000) -> None:
    if len(cache) >= max_size:
        for k in [k for k, v in cache.items() if expiry_of(v) <= now]:
            del cache[k]
        if len(cache) >= max_size:
            cache.clear()
    cache[key] = value


async def _ficha_dds_check(keyword: str) -> str:
    """Palavra-chave do /dds → id da personagem (rpc dds_enter, com a chave anon). Levanta FichaAuthError.
    A palavra só vai no corpo do pedido ao Supabase; nunca em log nem em mensagem de erro."""
    try:
        async with _ficha_http_session().post(
            f"{FICHA_SUPABASE_URL}/rest/v1/rpc/dds_enter",
            headers={"apikey": FICHA_SUPABASE_KEY, "Authorization": f"Bearer {FICHA_SUPABASE_KEY}",
                     "Content-Type": "application/json", "Content-Profile": "ficha_paranormal"},
            json={"p_key": keyword},
        ) as r:
            if r.status != 200:  # com a chave anon, 401/403 aqui é configuração do bot, não a palavra errada
                logging.warning("ficha-roll: dds_enter answered HTTP %s", r.status)
                raise FichaAuthError(503, "auth_unavailable")
            character = await r.json(content_type=None)
    except FichaAuthError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        raise FichaAuthError(503, "auth_unavailable")
    if character is None:
        raise FichaAuthError(401, "unauthorized")
    if not isinstance(character, str) or not _DDS_CHARACTER_RE.match(character):
        logging.warning("ficha-roll: dds_enter returned an unexpected value (%s)", type(character).__name__)
        raise FichaAuthError(503, "auth_unavailable")
    return character


async def _ficha_dds_auth(keyword: str, client_key: str) -> str:
    """Palavra-chave → identidade "dds:<personagem>", com as mesmas caches e limites dos tokens."""
    key = "dds:" + hashlib.sha256(keyword.encode()).hexdigest()  # prefixo: nunca colide com o hash de um token
    return "dds:" + await _ficha_auth_cached(key, lambda: _ficha_dds_check(keyword), client_key)


async def _ficha_auth(token: str, client_key: str) -> str:
    """Token → user id. Cache positiva (5 min) e negativa (401, 60 s); verificações novas no Supabase limitadas
    por IP E por um teto global (o IP pode ser falsificado, o teto não)."""
    return await _ficha_auth_cached(hashlib.sha256(token.encode()).hexdigest(), lambda: _ficha_check_token(token),
                                    client_key, max_expires=_jwt_exp(token))


async def _ficha_auth_cached(key: str, check, client_key: str, max_expires: float | None = None) -> str:
    """Cache + limites à volta de `check()` (corrotina que devolve a identidade ou levanta FichaAuthError).
    `key` já é um hash; `max_expires` corta a cache positiva (o `exp` do JWT)."""
    now = time.time()
    neg = _ficha_auth_neg_cache.get(key)
    if neg is not None:
        if neg > now:
            raise FichaAuthError(401, "unauthorized")
        del _ficha_auth_neg_cache[key]
    cached = _ficha_auth_cache.get(key)
    if cached and cached[1] > now:
        return cached[0]
    wait = _ficha_auth_limiter.hit(client_key) or _ficha_auth_global_limiter.hit("global")
    if wait:
        raise FichaAuthError(429, "rate_limited", retry_after=wait)
    try:
        uid = await check()
    except FichaAuthError as e:
        if e.status == 401:
            _bounded_put(_ficha_auth_neg_cache, key, now + FICHA_ROLL_AUTH_NEG_TTL, now, lambda v: v)
        raise
    expires = now + FICHA_ROLL_AUTH_TTL
    if max_expires is not None:
        expires = min(expires, max_expires)
    if expires > now:
        _bounded_put(_ficha_auth_cache, key, (uid, expires), now, lambda v: v[1])
    return uid


async def _read_limited(request: web.Request, limit: int) -> bytes | None:
    """Lê o corpo até `limit` bytes; None se passar disso (mesmo sem Content-Length)."""
    if request.content_length is not None and request.content_length > limit:
        return None
    buf = bytearray()
    while True:
        chunk = await request.content.read(limit + 1 - len(buf))
        if not chunk:
            return bytes(buf)
        buf += chunk
        if len(buf) > limit:
            return None


def _client_key(request: web.Request) -> str:
    """IP do cliente para o limite por IP: X-Real-IP (posto pelo proxy do Railway) ou o hop MAIS À DIREITA do
    X-Forwarded-For (o que o proxy acrescentou — o da esquerda é o que o cliente quiser). Mesmo assim pode ser
    falsificável; por isso existe também o teto global em _ficha_auth."""
    real = request.headers.get("X-Real-IP", "").strip()
    if real:
        return real[:64]
    fwd = request.headers.get("X-Forwarded-For", "")
    hops = [h.strip() for h in fwd.split(",") if h.strip()]
    return (hops[-1][:64] if hops else "") or (request.remote or "?")


def _reject_json_constant(name: str):
    raise ValueError(f"{name} not allowed")  # NaN / Infinity


def _json_err(status: int, code: str, **extra) -> web.Response:
    return web.json_response({"ok": False, "error": code, **extra}, status=status)


def _rate_limited(wait: float) -> web.Response:
    retry = max(1, math.ceil(wait))  # segundos inteiros, no corpo e no header
    resp = _json_err(429, "rate_limited", retry_after=retry)
    resp.headers["Retry-After"] = str(retry)
    return resp


async def _handle_ficha_roll(request: web.Request) -> web.StreamResponse:
    auth = request.headers.get("Authorization")
    dds_key = dds_keyword(auth)  # ficha do /dds: palavra-chave em vez de conta
    token = None if dds_key is not None else bearer_token(auth)
    if token is None and dds_key is None:
        return _json_err(401, "unauthorized")
    raw = await _read_limited(request, FICHA_ROLL_MAX_BODY)
    if raw is None:
        return _json_err(413, "payload_too_large")
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (ValueError, UnicodeDecodeError):
        return _json_err(400, "invalid_json")
    try:
        payload = ficha_roll_validate(data)
    except FichaRollError as e:
        return _json_err(400, "invalid_payload", detail=str(e))
    try:
        if dds_key is not None:
            uid = await _ficha_dds_auth(dds_key, _client_key(request))  # "dds:<personagem>"
        else:
            uid = await _ficha_auth(token, _client_key(request))
    except FichaAuthError as e:
        if e.status == 429:
            return _rate_limited(e.retry_after)
        return _json_err(e.status, e.code)
    wait = _ficha_roll_limiter.hit(uid)
    if wait:
        return _rate_limited(wait)

    await ready_event.wait()
    if dds_key is not None:
        # /dds: sempre o canal da campanha; `sheet` não escolhe nada
        resp = await _ficha_send_cached("dds", DDS_ROLL_CHANNEL_ID, payload)
        if isinstance(resp, web.Response):
            return resp
        msg, channel = resp
        logging.info("ficha-roll: dds character=%s kind=%s channel=%s → msg %s",
                     uid[4:], payload["kind"], channel.id, msg.id)
        return web.json_response({"ok": True, "message_id": str(msg.id), "channel_id": str(channel.id)})
    binding = ficha_link_binding(uid, payload["sheet"]) if payload.get("sheet") else None
    if binding is not None:
        # ficha ligada (/ficha_ligar): verificado a cada rolagem que quem ligou e o bot ainda podem escrever lá
        try:
            channel = await _ficha_member_channel(binding["by"], int(binding["channel"]))
        except FichaDiscordTransient as e:
            logging.warning("ficha-roll: Discord unavailable checking linked channel (%s)", e)
            return _json_err(503, "channel_unavailable")
        if channel is None:
            return _json_err(403, "channel_not_allowed")
        try:
            msg = await channel.send(embed=ficha_roll_embed(payload), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            logging.warning("ficha-roll: linked channel %s refused send (%s)", channel.id, e.status)
            return _json_err(502, "discord_error")
    else:
        resp = await _ficha_send_default(payload)
        if isinstance(resp, web.Response):
            return resp
        msg, channel = resp
    logging.info("ficha-roll: user=%s kind=%s channel=%s → msg %s", uid, payload["kind"], channel.id, msg.id)
    return web.json_response({"ok": True, "message_id": str(msg.id), "channel_id": str(channel.id)})


_ficha_member_cache: dict[tuple[int, str], tuple[object, float]] = {}  # (guild, discord id) → (membro|None, expira)


class FichaDiscordTransient(Exception):
    """O Discord falhou agora (5xx, 429, rede): não quer dizer que o canal ou a pessoa não servem."""


async def _ficha_member(guild, discord_id: str):
    """O membro no servidor (sem intent de membros: fetch, com cache de 60 s). None se não está lá."""
    key, now = (guild.id, discord_id), time.time()
    hit = _ficha_member_cache.get(key)
    if hit and hit[1] > now:
        return hit[0]
    member = guild.get_member(int(discord_id))
    if member is None:
        try:
            member = await guild.fetch_member(int(discord_id))
        except (discord.NotFound, discord.Forbidden):
            member = None
        except discord.HTTPException as e:
            raise FichaDiscordTransient(e.status)  # sem cache: tenta de novo da próxima vez
    _bounded_put(_ficha_member_cache, key, (member, now + 60), now, lambda v: v[1])
    return member


def _ficha_channel_ok(channel, member, me) -> bool:
    if channel is None or member is None or me is None:
        return False
    if getattr(channel, "type", None) == discord.ChannelType.private_thread:
        return False  # o discord.py não vê quem está numa thread privada
    thread = isinstance(channel, discord.Thread)
    mine, bots = channel.permissions_for(member), channel.permissions_for(me)
    return (mine.view_channel and (mine.send_messages_in_threads if thread else mine.send_messages)
            and bots.view_channel and bots.embed_links and (bots.send_messages_in_threads if thread else bots.send_messages))


def _ficha_guild_ok(guild) -> bool:
    return (not FICHA_GUILD_IDS or guild.id in FICHA_GUILD_IDS) and feature_enabled(guild.id, "ficha_roll")


async def _ficha_resolve_quiet(channel_id: int):
    """Como _resolve_channel, sem stack trace no log (os ids vêm de fora e podem não existir)."""
    ch = bot.get_channel(channel_id)
    if ch is None:
        try:
            ch = await bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.InvalidData):
            return None
        except discord.HTTPException as e:
            raise FichaDiscordTransient(e.status)
    return ch


async def _ficha_can_post(channel, discord_id: str | None) -> bool:
    """A conta do Discord e o bot podem escrever neste canal (servidor permitido, ficha_roll ligado)?"""
    guild = getattr(channel, "guild", None)
    if not discord_id or guild is None or not _ficha_guild_ok(guild):
        return False
    member = await _ficha_member(guild, discord_id)
    return _ficha_channel_ok(channel, member, guild.me)


async def _ficha_member_channel(discord_id: str | None, channel_id: int):
    """O canal, se a conta do Discord pode escrever nele (e o bot também); senão None."""
    if not discord_id:
        return None
    channel = await _ficha_resolve_quiet(channel_id)
    return channel if await _ficha_can_post(channel, discord_id) else None


async def _ficha_default_info() -> dict | None:
    """O canal das fichas não ligadas, como a ficha o mostra: {id, name, guild} ou None."""
    default_id, _ = ficha_target_channel_id()
    try:
        ch = await _ficha_resolve_quiet(default_id)
    except FichaDiscordTransient:
        ch = None
    if ch is None:
        return None
    return {"id": str(ch.id), "name": getattr(ch, "name", "?"),
            "guild": getattr(getattr(ch, "guild", None), "name", "")}


async def _ficha_link_info(binding: dict) -> dict:
    """A ligação como a ficha a mostra: {id, name, guild, usable}; nome e servidor vêm do Discord quando dá."""
    try:
        ch = await _ficha_resolve_quiet(int(binding["channel"]))
        usable = ch is not None and await _ficha_can_post(ch, binding["by"])
    except FichaDiscordTransient:
        ch, usable = None, True  # não deu para saber agora: não assusta a ficha com "não aceita mais"
    guild = getattr(ch, "guild", None)
    return {"id": binding["channel"],
            "name": getattr(ch, "name", None) or binding["channel"],
            "guild": getattr(guild, "name", None) or str(binding.get("guild") or ""),
            "usable": usable}


def ficha_link_validate(data) -> dict:
    """Corpo do POST /webhook/ficha-link: {action, sheet, name?}. Campos desconhecidos são ignorados."""
    if not isinstance(data, dict):
        raise FichaRollError("body must be a JSON object")
    action = data.get("action")
    if not isinstance(action, str) or action not in FICHA_LINK_ACTIONS:
        raise FichaRollError(f"action must be one of {list(FICHA_LINK_ACTIONS)}")
    sheet = _ficha_sheet_field(data.get("sheet"))
    if sheet is None:
        raise FichaRollError("sheet is required")
    return {"action": action, "sheet": sheet,
            "name": _ficha_text(data.get("name"), "name", max_len=FICHA_LINK_NAME_MAX)}


async def _handle_ficha_link(request: web.Request) -> web.StreamResponse:
    token = bearer_token(request.headers.get("Authorization"))
    if token is None:
        return _json_err(401, "unauthorized")
    raw = await _read_limited(request, FICHA_LINK_MAX_BODY)
    if raw is None:
        return _json_err(413, "payload_too_large")
    try:
        body = ficha_link_validate(json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant))
    except FichaRollError as e:
        return _json_err(400, "invalid_payload", detail=str(e))
    except (ValueError, UnicodeDecodeError):
        return _json_err(400, "invalid_payload", detail="invalid JSON")
    try:
        uid = await _ficha_auth(token, _client_key(request))
    except FichaAuthError as e:
        if e.status == 429:
            return _rate_limited(e.retry_after)
        return _json_err(e.status, e.code)
    wait = _ficha_link_limiter.hit(uid)
    if wait:
        return _rate_limited(wait)
    sheet = body["sheet"]
    if body["action"] == "code":
        code = ficha_link_new_code(uid, sheet, body["name"])
        if code is None:
            logging.warning("ficha-link: %d pending codes — refusing new ones", len(_ficha_link_codes))
            return _json_err(503, "busy")
        return web.json_response({"ok": True, "code": code, "expires_in": FICHA_LINK_CODE_TTL})
    await ready_event.wait()
    if body["action"] == "unlink":
        ficha_link_unlink(uid, sheet)
        return web.json_response({"ok": True, "linked": None, "pending": False, "default": await _ficha_default_info()})
    binding = ficha_link_binding(uid, sheet)
    return web.json_response({"ok": True,
                              "linked": await _ficha_link_info(binding) if binding else None,
                              "pending": ficha_link_pending(uid, sheet),
                              "default": await _ficha_default_info()})


async def _ficha_send_default(payload: dict):
    """Envia no canal padrão. Devolve (msg, canal) ou uma web.Response de erro."""
    return await _ficha_send_cached("default", ficha_target_channel_id()[0], payload)


async def _ficha_send_cached(slot: str, channel_id: int, payload: dict):
    """Envia num canal fixo guardado em cache em _ficha_roll_channels[slot] ("default" ou "dds").
    Devolve (msg, canal) ou uma web.Response de erro."""
    cached = _ficha_roll_channels.get(slot)
    if cached is not None and getattr(cached, "id", None) != channel_id:
        cached = None  # o canal mudou (/ficha_canal_padrao)
    channel = cached or await _resolve_channel(channel_id)
    if channel is None:
        _ficha_roll_channels.pop(slot, None)
        return _json_err(503, "channel_unavailable")
    _ficha_roll_channels[slot] = channel
    guild = getattr(channel, "guild", None)
    if guild is not None and not feature_enabled(guild.id, "ficha_roll"):
        return _json_err(503, "disabled")
    try:
        msg = await channel.send(embed=ficha_roll_embed(payload), allowed_mentions=discord.AllowedMentions.none())
    except (discord.NotFound, discord.Forbidden) as e:
        _ficha_roll_channels.pop(slot, None)  # canal apagado / sem permissão: volta a resolver no próximo pedido
        logging.warning("ficha-roll: channel %s refused send (%s) — cache cleared", channel_id, e.status)
        return _json_err(502, "discord_error")
    except discord.HTTPException as e:
        logging.warning("ficha-roll: Discord send failed (%s)", e.status)
        return _json_err(502, "discord_error")
    return msg, channel


async def _ficha_roll_startup_check() -> None:
    """Só log: o canal padrão das rolagens existe e o bot pode escrever lá? Nunca envia nada."""
    legacy = _config.get("ficha_roll", {}).get("users")
    if isinstance(legacy, dict) and legacy:
        logging.info("ficha-roll: %d legacy per-player channel choices (/ficha_canal) in the config — ignored", len(legacy))
    default_id = ficha_target_channel_id()[0]
    channel = await _resolve_channel(default_id)
    if channel is None:
        logging.warning("ficha-roll: channel %s NOT accessible — rolls will fail (503)", default_id)
        return
    guild = getattr(channel, "guild", None)
    if guild is None or guild.me is None:
        logging.warning("ficha-roll: channel %s is not a guild channel", default_id)
        return
    perms = channel.permissions_for(guild.me)
    level = logging.INFO if (perms.view_channel and perms.send_messages and perms.embed_links) else logging.WARNING
    logging.log(level, "ficha-roll: channel #%s (%s) in %s — view=%s send_messages=%s embed_links=%s ficha_roll_enabled=%s",
                getattr(channel, "name", "?"), channel.id, guild.name, perms.view_channel, perms.send_messages,
                perms.embed_links, feature_enabled(guild.id, "ficha_roll"))

# ---- Ficha Paranormal: ligar uma ficha a um canal / canal padrão -------------
FICHA_CANAL_TEXT = {  # mensagens do /ficha_canal_padrao (o /ficha_ligar usa as de FICHA_LINK_TEXT)
    "not_text": "Escolhe um canal de texto deste servidor.",
    "guild_not_allowed": "As rolagens da ficha não podem ir para este servidor.",
    "private_thread": "Threads privadas não dão. Escolhe um canal ou uma thread pública.",
    "user_cannot_post": "Tu não podes escrever em {mention}, por isso não dá para mandar as rolagens para lá.",
    "bot_cannot_post": "Eu não consigo escrever em {mention} (preciso de ver o canal, enviar mensagens e inserir links).",
    "disabled": "As rolagens da ficha estão desativadas neste servidor.",
}
FICHA_LINK_CHANNEL_TYPES = (discord.ChannelType.text, discord.ChannelType.news,
                            discord.ChannelType.public_thread, discord.ChannelType.news_thread,
                            discord.ChannelType.private_thread)  # privada: tem mensagem própria logo a seguir


def _ficha_canal_problem(channel, member, me, texts: dict = FICHA_CANAL_TEXT) -> str | None:
    """O canal serve? A pessoa tem que poder ver e escrever lá, e o bot também (com embeds)."""
    if (channel is None or getattr(channel, "guild", None) is None or me is None
            or getattr(channel, "type", None) not in FICHA_LINK_CHANNEL_TYPES):
        return texts["not_text"]
    if FICHA_GUILD_IDS and channel.guild.id not in FICHA_GUILD_IDS:
        return texts["guild_not_allowed"]
    if channel.type == discord.ChannelType.private_thread:
        return texts["private_thread"]
    mine = channel.permissions_for(member)
    if not (mine.view_channel and (mine.send_messages_in_threads if isinstance(channel, discord.Thread) else mine.send_messages)):
        return texts["user_cannot_post"].format(mention=channel.mention)
    bot_p = channel.permissions_for(me)
    if not (bot_p.view_channel and bot_p.embed_links and
            (bot_p.send_messages_in_threads if isinstance(channel, discord.Thread) else bot_p.send_messages)):
        return texts["bot_cannot_post"].format(mention=channel.mention)
    if not feature_enabled(channel.guild.id, "ficha_roll"):
        return texts["disabled"]
    return None


@bot.tree.command(name="ficha_ligar", description=FICHA_LINK_TEXT["command"])
@app_commands.guild_only()
@app_commands.describe(codigo=FICHA_LINK_TEXT["option"])
async def ficha_ligar_slash(interaction: discord.Interaction, codigo: str):
    ok, text = ficha_link_consume(codigo, interaction.channel, interaction.user,
                                  interaction.guild.me if interaction.guild else None)
    if ok:
        logging.info("ficha-link: sheet linked to channel %s by %s", interaction.channel_id, interaction.user.id)
    await interaction.response.send_message(text, ephemeral=not ok, allowed_mentions=discord.AllowedMentions.none(),
                                            suppress_embeds=True)


@bot.tree.command(name="ficha_canal_padrao", description="(Dono do bot) Canal das rolagens de quem não escolheu nenhum")
@app_commands.guild_only()
@app_commands.describe(canal="O canal padrão. Sem escolher, fica este canal.")
async def ficha_canal_padrao_slash(interaction: discord.Interaction,
                                   canal: discord.TextChannel | discord.Thread | None = None):
    if not await bot.is_owner(interaction.user):
        await interaction.response.send_message("Só o dono do bot pode mudar o canal padrão.", ephemeral=True)
        return
    channel = canal or interaction.channel
    problem = _ficha_canal_problem(channel, interaction.user, interaction.guild.me if interaction.guild else None)
    if problem:
        await interaction.response.send_message(problem, ephemeral=True)
        return
    ficha_set_default_channel(channel.id)
    await interaction.response.send_message(
        f"✅ Rolagens de quem não escolheu canal vão para {channel.mention}.", ephemeral=True)

# ---- /consulta: comando reencaminhado para um serviço HTTP (consulta.py) ------
# Com CONSULTA_URL e CONSULTA_TOKEN definidas, /consulta pedido:<texto> faz POST ao serviço e mostra a resposta
# (texto e, opcionalmente, um botão com link) só a quem pediu. Sem as duas, o comando não é registado.
import consulta as _consulta

CONSULTA = _consulta.config_from_env()
_consulta_limiter = SlidingWindowLimiter(*_consulta.RATE)


def _consulta_view(link: dict | None):
    if not link:
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label=link["label"], url=link["url"]))
    return view


@app_commands.describe(pedido=_consulta.TEXT["option"])
async def consulta_slash(interaction: discord.Interaction, pedido: str):
    none = discord.AllowedMentions.none()
    if CONSULTA is None:  # não registado nesse caso; defesa se for chamado à mão
        await interaction.response.send_message(_consulta.TEXT["unavailable"], ephemeral=True, allowed_mentions=none)
        return
    if _consulta_limiter.hit(str(interaction.user.id)):
        await interaction.response.send_message(_consulta.TEXT["rate_limited"], ephemeral=True, allowed_mentions=none)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    url, token = CONSULTA
    payload = _consulta.build_payload(interaction.user.id, getattr(interaction.user, "display_name", None),
                                      interaction.guild_id, interaction.channel_id, pedido)
    try:
        content, link = await _consulta.forward(url, token, payload)
    except Exception as e:  # rede, timeout, status, JSON: tudo dá a mesma resposta neutra
        logging.warning("consulta: falhou para %s: %s: %s", interaction.user.id, type(e).__name__, e)
        await interaction.followup.send(_consulta.TEXT["unavailable"], ephemeral=True, allowed_mentions=none)
        return
    kw = {"ephemeral": True, "allowed_mentions": none}
    try:
        view = _consulta_view(link)
        if view is not None:
            kw["view"] = view
        await interaction.followup.send(content, **kw)
    except Exception as e:  # o Discord recusou a resposta (ex.: botão inválido): a mesma mensagem neutra
        logging.warning("consulta: resposta recusada para %s: %s: %s", interaction.user.id, type(e).__name__, e)
        await interaction.followup.send(_consulta.TEXT["unavailable"], ephemeral=True, allowed_mentions=none)


if CONSULTA is not None:
    bot.tree.add_command(app_commands.Command(name=_consulta.TEXT["name"], description=_consulta.TEXT["description"],
                                              callback=consulta_slash))
    logging.info("consulta: /consulta ligado")

# ---- ajuda / manual ---------------------------------------------------------
# Compact Avrae-style command reference, grouped by category.
AJUDA_TEXT = """# 📖 Manual do Bot
Bot da campanha — dados, missões, countdowns e agendamento de sessões.
-# `<arg>` = obrigatório · `[arg]` = opcional · 🔒 = só admins/gestores (*Manage Server*)

## 🎲 Dados
- `!roll <dados>` — Rola no formato XdY ± Z. Ex.: `!roll 6d6 + 2`, `!roll 3d20` (também `/roll`)
- `/chatderolagem [canal]` 🔒 — Marca/desmarca um chat de rolagem: lá basta escrever `1d20` ou `3d20 + 1d6 + 1d4 + 12` (etiqueta opcional: `1d20+5 percepção`)

## 🔒 Chats privados 🔒
- `/criarprivado <pessoa> [nome] [categoria]` — Cria um chat que só essa pessoa (e os admins) vê. Vai para a categoria QUARTOS/PRIVADOS, ou para a que escolheres (fica guardada)
- `/addprivado <pessoa> [canal]` — Põe mais alguém num privado (outro jogador, uma conta alternativa). Por omissão, o canal onde estás
- `/removerprivado <pessoa> [canal]` — Tira alguém de um privado

## 🎫 Autorole 🔒
- `/autorole [cargo]` — Liga/desliga um cargo que o Ajudante dá a quem entra no servidor (pessoas, não bots). Sem cargo, mostra a lista

## 🎬 Missões
- `!mission <id>` — Envia o ficheiro da missão. Ex.: `!mission 001` (também `/mission`)

## ⏳ Countdown
- `!countdown <tempo> [legenda]` — Timer ao vivo, atualizado a cada segundo. Ex.: `!countdown 1h30m Início do evento`
- `!countdown stop` — Para o countdown ativo
- `!countdown` — Ajuda detalhada do countdown (também `/countdown`, `/countdown_stop`)
-# Tempos: `90`, `90s`, `5m`, `1h30m`, `mm:ss`, `hh:mm:ss` · máx. 24h · um por servidor

## 🗓️ Sessões 🔒
- `/session_propose <title> <when> [chapter] [subtitle] [deadline]` — Propõe uma data e pede ✅/❌ até um prazo; quem não responder leva lembrete no chat pessoal
- `/session_announce <title> <when> [chapter] [subtitle]` — Anúncio de hype para sessão já marcada
- `/session_status` — Vê quem confirmou / falta responder
- `/session_cancel` — Cancela a sessão ativa
- `/session_setup [role] [timezone] [remind_hours_before]` — Configura role a pingar, fuso e antecedência do lembrete
- `/session_player <player> [personal_channel]` — Regista um jogador e o seu chat pessoal
- `/session_players` · `/session_player_remove <player>` — Lista / remove jogadores
-# Datas: `AAAA-MM-DD HH:MM` (fuso do servidor), `DD/MM/AAAA HH:MM`, timestamp Unix ou `<t:...:F>` colado
-# Automático: resumo no deadline → lembrete 24h antes → "É HOJE!" → fecho 3h depois

## 🕵️ Ficha Paranormal
- `/ficha_convite <email>` — Libera o teu e-mail no site da ficha (ordemcodex.xyz). Resposta só para ti · um e-mail por pessoa
- `/ficha_ligar <codigo>` — Liga uma ficha do site a este canal: as rolagens dela aparecem aqui. O código está na ficha, em **Ligar a um canal** (vale 10 min)
- `/ficha_canal_padrao [canal]` — 🔒 Dono do bot: canal das fichas que não estão ligadas a nenhum

## 🛠️ Utilidades
- `!config` 🔒 — Liga/desliga funções neste servidor. Ex.: `!config disable roll` (também `/config`)
- `/send_message <canal> [mensagem]` 🔒 — Fala pelo bot; sem mensagem abre caixa de texto multilinha
- `!ajuda` — Mostra esta lista (também `/ajuda`)
- `!manual` — Recebe esta lista por DM (também `/manual`)"""

def _split_discord_chunks(text: str, limit: int = 1900) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        # start a fresh chunk on top-level sections to keep them together
        if line.startswith("## ") and len(current) > limit // 2:
            chunks.append(current)
            current = ""
        if len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = ""
        current += line + "\n"
    if current.strip():
        chunks.append(current)
    return chunks

@bot.command(name="ajuda")
async def ajuda_cmd(ctx):
    """Mostra a lista de comandos."""
    for chunk in _split_discord_chunks(AJUDA_TEXT):
        await ctx.send(chunk)

@bot.tree.command(name="ajuda", description="Ver a lista de comandos do bot")
async def ajuda_slash(interaction: discord.Interaction):
    chunks = _split_discord_chunks(AJUDA_TEXT)
    await interaction.response.send_message(chunks[0], ephemeral=True)
    for chunk in chunks[1:]:
        await interaction.followup.send(chunk, ephemeral=True)

def _manual_chunks() -> list[str]:
    return _split_discord_chunks(AJUDA_TEXT)

async def _send_manual(user: discord.User | discord.Member) -> bool:
    try:
        for chunk in _manual_chunks():
            await user.send(chunk)
        return True
    except discord.Forbidden:
        return False
    except discord.HTTPException:
        logging.exception("Failed to DM manual to %s", user)
        return False

@bot.command(name="manual")
async def manual_cmd(ctx):
    """Envia o manual do bot por DM."""
    ok = await _send_manual(ctx.author)
    if ok:
        try:
            await ctx.message.add_reaction("📬")
        except discord.HTTPException:
            pass
    else:
        await ctx.send("Não consegui enviar DM — verifica se tens DMs abertas para membros deste servidor.")

@bot.tree.command(name="manual", description="Receber o manual do Ajudante por DM")
async def manual_slash(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    ok = await _send_manual(interaction.user)
    if ok:
        await interaction.followup.send("📬 Manual enviado por DM!", ephemeral=True)
    else:
        await interaction.followup.send(
            "Não consegui enviar DM — verifica se tens DMs abertas para membros deste servidor.",
            ephemeral=True,
        )

# ---- graceful shutdown -----------------------------------------------------
def _shutdown(*_):
    logging.info("Shutting down...")
    try:
        bot.loop.create_task(bot.close())
    finally:
        sys.exit(0)

if __name__ == "__main__":  # `python bot.py` (Procfile); importar o módulo (testes) não arranca o bot
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    bot.run(TOKEN)