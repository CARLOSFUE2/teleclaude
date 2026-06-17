import asyncio
import json
import logging
import os
import socket
import ssl
import uuid
from dataclasses import dataclass, field

import aiohttp
import certifi
from dotenv import load_dotenv
from telebot import types
from telebot import asyncio_helper as tb_helper
from telebot.async_telebot import AsyncTeleBot

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    TextBlock,
    ToolPermissionContext,
    ToolUseBlock,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("teleclaude")

TOKEN = os.getenv("TELEGRAM_TOKEN")
if not TOKEN:
    raise ValueError("TELEGRAM_TOKEN no está configurado en las variables de entorno")

WORKSPACE = os.getenv("WORKSPACE", "").strip()


def _parse_projects() -> list[tuple[str, str]]:
    """Lista de (etiqueta, ruta). Acepta 'PROJECTS=label=/ruta,/otra/ruta'.
    Si no hay PROJECTS, usa WORKSPACE como único proyecto (si está definido)."""
    projects: list[tuple[str, str]] = []
    raw = os.getenv("PROJECTS", "").strip()
    entries = raw.split(",") if raw else ([WORKSPACE] if WORKSPACE else [])
    for entry in entries:
        entry = entry.strip()
        if not entry:
            continue
        if "=" in entry:
            label, path = entry.split("=", 1)
            label = label.strip()
            path = os.path.expanduser(path.strip())
        else:
            path = os.path.expanduser(entry)
            label = os.path.basename(path.rstrip("/")) or path
        projects.append((label, path))
    return projects


PROJECTS = _parse_projects()

allowed_ids_raw = os.getenv("ALLOWED_CHAT_IDS", "").strip()
ALLOWED_CHAT_IDS = {
    int(x) for x in allowed_ids_raw.split(",") if x.strip().lstrip("-").isdigit()
}

DEFAULT_MODEL = os.getenv("CLAUDE_MODEL", "sonnet").strip() or "sonnet"

VALID_MODES = {"default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto"}
DEFAULT_MODE = os.getenv("PERMISSION_MODE", "default").strip() or "default"
if DEFAULT_MODE not in VALID_MODES:
    DEFAULT_MODE = "default"

_auto_allow_raw = os.getenv(
    "AUTO_ALLOW_TOOLS", "Read,Glob,Grep,NotebookRead,TodoWrite"
)
AUTO_ALLOW_TOOLS = {t.strip() for t in _auto_allow_raw.split(",") if t.strip()}

APPROVAL_TIMEOUT = int(os.getenv("APPROVAL_TIMEOUT", "300") or "300")


def _default_timeout() -> int | None:
    raw_env = os.getenv("CLAUDE_TIMEOUT")
    if raw_env is None:
        return None
    raw = raw_env.strip()
    if raw.lower() in {"0", "off", "none", ""}:
        return None
    try:
        return int(raw)
    except ValueError:
        return 900


DEFAULT_TIMEOUT = _default_timeout()

# Telegram resuelve a IPv6 primero y aiohttp se cuelga si la ruta IPv6 falla
# (recibe getUpdates pero sendMessage da ClientConnectorError/timeout). Forzamos
# IPv4 y un tiempo de conexión corto. Desactivable con TELEGRAM_FORCE_IPV4=0.
FORCE_IPV4 = os.getenv("TELEGRAM_FORCE_IPV4", "1").strip().lower() not in {
    "0", "off", "false", "no"
}


class _IPv4SessionManager(tb_helper.SessionManager):
    async def create_session(self):
        family = socket.AF_INET if FORCE_IPV4 else socket.AF_UNSPEC
        connector = aiohttp.TCPConnector(
            limit=tb_helper.REQUEST_LIMIT,
            ssl=self.ssl_context,
            family=family,
        )
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=300)
        self.session = aiohttp.ClientSession(connector=connector, timeout=timeout)
        return self.session


tb_helper.session_manager = _IPv4SessionManager()

bot = AsyncTeleBot(TOKEN)


async def safe_send(chat_id: int, text: str, reply_markup=None, retries: int = 2):
    """Envía un mensaje tolerando fallos transitorios de red; nunca lanza."""
    for attempt in range(retries + 1):
        try:
            return await bot.send_message(chat_id, text, reply_markup=reply_markup)
        except Exception as exc:
            if attempt < retries:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            log.warning("No se pudo enviar mensaje a %s: %s", chat_id, exc)
            return None


# Límite real de Telegram es 4096; dejamos margen.
TELEGRAM_LIMIT = 4000


def _split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Parte un texto largo en trozos <= limit, cortando en saltos de línea."""
    parts: list[str] = []
    s = text
    while len(s) > limit:
        cut = s.rfind("\n", 0, limit)
        if cut < limit // 2:  # sin un salto de línea útil: corte duro
            parts.append(s[:limit])
            s = s[limit:]
        else:
            parts.append(s[:cut])
            s = s[cut + 1:]  # saltamos el '\n'
    if s:
        parts.append(s)
    return parts


async def send_long(chat_id: int, text: str):
    """Envía un texto, dividiéndolo en varios mensajes si supera el límite."""
    text = text or ""
    if not text.strip():
        await safe_send(chat_id, "✓ (sin contenido)")
        return
    for part in _split_message(text):
        await safe_send(chat_id, part)


@dataclass
class ChatSession:
    chat_id: int
    workspace: str | None = None
    session_id: str | None = None
    model: str = DEFAULT_MODEL
    mode: str = DEFAULT_MODE
    timeout: int | None = DEFAULT_TIMEOUT
    progress: bool = True
    always_allow: set[str] = field(default_factory=set)
    total_cost: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task | None = None
    client: ClaudeSDKClient | None = None


sessions: dict[int, ChatSession] = {}

# request_id -> Future que resuelve la decisión de un botón de permiso.
pending: dict[str, asyncio.Future] = {}


def get_session(chat_id: int) -> ChatSession:
    chat = sessions.get(chat_id)
    if chat is None:
        chat = ChatSession(chat_id=chat_id)
        # Con un solo proyecto (o ninguno), se selecciona automáticamente.
        if len(PROJECTS) == 1:
            chat.workspace = PROJECTS[0][1]
        sessions[chat_id] = chat
    return chat


def _project_label(path: str | None) -> str:
    if path is None:
        return "(sin elegir)"
    for label, p in PROJECTS:
        if p == path:
            return label
    return path


def _project_keyboard(current: str | None = None):
    kb = types.InlineKeyboardMarkup()
    for i, (label, path) in enumerate(PROJECTS):
        mark = "✓ " if path == current else ""
        kb.add(types.InlineKeyboardButton(mark + label, callback_data=f"proj:{i}"))
    return kb


def _is_allowed(chat_id: int) -> bool:
    # Fail-closed: si no hay allowlist configurada, no se permite a nadie.
    return chat_id in ALLOWED_CHAT_IDS


def _truncate(text: str, limit: int = 4000) -> str:
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    return text[:3900] + "\n\n... (truncado)"


def _describe_tool(name: str, tool_input: dict) -> str:
    tool_input = tool_input or {}
    if name == "Bash":
        cmd = (tool_input.get("command") or "").strip()
        return cmd[:300] if cmd else "(comando vacío)"
    if name in {"Write", "Edit", "MultiEdit", "NotebookEdit", "Read"}:
        return tool_input.get("file_path") or tool_input.get("path") or "(sin ruta)"
    if name in {"WebFetch", "WebSearch"}:
        return tool_input.get("url") or tool_input.get("query") or ""
    try:
        blob = json.dumps(tool_input, ensure_ascii=False)
    except Exception:
        blob = str(tool_input)
    return blob[:300]


def _start_text(chat_id: int) -> str:
    return (
        "✓ Inicio\n\n"
        f"Tu chat_id es: {chat_id}\n"
        "Agrega este chat_id en ALLOWED_CHAT_IDS.\n"
        "Luego reinicia el servicio para que tome los valores.\n\n"
        "Cuando estés habilitado, ejecuta /open para iniciar sesión.\n"
    )


def _help_text() -> str:
    return (
        "✓ Sesión abierta — Claude Code vía Telegram\n\n"
        "Escribe cualquier mensaje para pedirle algo a Claude.\n"
        "Cuando Claude quiera hacer algo sensible (ejecutar comandos, "
        "editar archivos...) te lo preguntaré con botones.\n\n"
        "Comandos:\n"
        "- /open o /help: abre sesión y muestra esta ayuda.\n"
        "- /project: elige o cambia el proyecto de trabajo (botones).\n"
        "- /stop, /close, /reset, /new: cierra la sesión (olvida el contexto).\n"
        "- /status: estado de la sesión.\n"
        "- /cancel: cancela la tarea en curso.\n"
        "- /model: cambia el modelo con botones (o /model <nombre>).\n"
        "- /mode: cambia el modo de permisos con botones "
        "(default/plan/auto/acceptEdits/bypass).\n"
        "- /timeout <segundos|off>: configura timeout.\n"
        "- /progress <on|off>: avisos de progreso de herramientas.\n"
        "- /cost: costo acumulado de la sesión.\n\n"
        "Importante: no compartas tu token ni tu .env.\n"
    )


def make_can_use_tool(chat: ChatSession):
    async def can_use_tool(
        tool_name: str, tool_input: dict, context: ToolPermissionContext
    ):
        if tool_name in AUTO_ALLOW_TOOLS or tool_name in chat.always_allow:
            return PermissionResultAllow()

        req_id = uuid.uuid4().hex[:8]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        pending[req_id] = fut

        desc = _describe_tool(tool_name, tool_input)
        keyboard = types.InlineKeyboardMarkup()
        keyboard.add(
            types.InlineKeyboardButton("✅ Permitir", callback_data=f"allow:{req_id}"),
            types.InlineKeyboardButton("❌ Denegar", callback_data=f"deny:{req_id}"),
        )
        keyboard.add(
            types.InlineKeyboardButton(
                "🔁 Permitir siempre", callback_data=f"always:{req_id}"
            )
        )
        prompt_text = (
            f"🔐 Claude quiere usar: {tool_name}\n\n"
            f"{desc}\n\n"
            "¿Autorizas esta acción?"
        )

        sent = await safe_send(chat.chat_id, prompt_text, reply_markup=keyboard)

        try:
            decision = await asyncio.wait_for(fut, APPROVAL_TIMEOUT)
        except asyncio.TimeoutError:
            decision = "timeout"
        finally:
            pending.pop(req_id, None)

        label = {
            "allow": "✅ Permitido",
            "always": "🔁 Permitido (siempre)",
            "deny": "❌ Denegado",
            "timeout": "⌛ Sin respuesta (denegado)",
        }.get(decision, "❌ Denegado")
        if sent is not None:
            try:
                await bot.edit_message_text(
                    f"{prompt_text}\n\n→ {label}",
                    chat_id=chat.chat_id,
                    message_id=sent.message_id,
                )
            except Exception:
                pass

        if decision == "always":
            chat.always_allow.add(tool_name)
            return PermissionResultAllow()
        if decision == "allow":
            return PermissionResultAllow()
        if decision == "timeout":
            return PermissionResultDeny(
                message="El usuario no respondió a tiempo; acción denegada."
            )
        return PermissionResultDeny(message="El usuario denegó esta acción.")

    return can_use_tool


async def run_claude(chat: ChatSession, prompt: str) -> str:
    options = ClaudeAgentOptions(
        cwd=chat.workspace or None,
        model=chat.model,
        resume=chat.session_id,
        permission_mode=chat.mode,
        can_use_tool=make_can_use_tool(chat),
    )

    final: str | None = None
    async with ClaudeSDKClient(options) as client:
        chat.client = client
        try:
            await client.query(prompt)
            async for msg in client.receive_response():
                if isinstance(msg, AssistantMessage):
                    if chat.progress:
                        for block in msg.content:
                            if isinstance(block, ToolUseBlock):
                                await safe_send(
                                    chat.chat_id,
                                    f"💭 usando {block.name}: "
                                    f"{_describe_tool(block.name, block.input)}",
                                )
                elif isinstance(msg, ResultMessage):
                    if msg.session_id:
                        chat.session_id = msg.session_id
                    if msg.total_cost_usd:
                        chat.total_cost += msg.total_cost_usd
                    if msg.is_error:
                        final = f"⚠️ {msg.result or msg.subtype or 'error desconocido'}"
                    else:
                        final = msg.result or "✓ Completado (sin texto)."
        finally:
            chat.client = None

    return final or "✓ Completado."


async def _require_auth(message) -> bool:
    if _is_allowed(message.chat.id):
        return True
    await bot.reply_to(message, "No autorizado. Solicita acceso al administrador.")
    return False


@bot.message_handler(commands=["start"])
async def cmd_start(message):
    await bot.reply_to(message, _truncate(_start_text(message.chat.id)))


@bot.message_handler(commands=["open", "help"])
async def cmd_open(message):
    if not await _require_auth(message):
        return
    chat = get_session(message.chat.id)
    await bot.reply_to(message, _truncate(_help_text()))
    if len(PROJECTS) > 1 and chat.workspace is None:
        await bot.send_message(
            message.chat.id,
            "Elige el proyecto con el que trabajaremos:",
            reply_markup=_project_keyboard(),
        )


@bot.message_handler(commands=["stop", "close", "reset", "new"])
async def cmd_stop(message):
    if not await _require_auth(message):
        return
    chat = get_session(message.chat.id)
    chat.session_id = None
    chat.always_allow.clear()
    await bot.reply_to(message, "✓ Sesión cerrada (contexto olvidado).")


@bot.message_handler(commands=["status"])
async def cmd_status(message):
    if not await _require_auth(message):
        return
    chat = get_session(message.chat.id)
    running = chat.task is not None and not chat.task.done()
    lines = [
        "• Estado de la sesión:",
        f"  - proyecto: {_project_label(chat.workspace)}",
        f"  - ejecutando: {'sí' if running else 'no'}",
        f"  - contexto previo: {'sí' if chat.session_id else 'no'}",
        f"  - modelo: {chat.model}",
        f"  - modo permisos: {chat.mode}",
        f"  - timeout: {chat.timeout if chat.timeout else 'desactivado'}",
        f"  - progreso: {'ON' if chat.progress else 'OFF'}",
        f"  - auto-permitidas: {', '.join(sorted(chat.always_allow)) or '—'}",
    ]
    await bot.reply_to(message, "\n".join(lines))


@bot.message_handler(commands=["cancel"])
async def cmd_cancel(message):
    if not await _require_auth(message):
        return
    chat = get_session(message.chat.id)
    if chat.task is None or chat.task.done():
        await bot.reply_to(message, "No hay ninguna tarea en curso.")
        return
    chat.task.cancel()
    await bot.reply_to(message, "🛑 Cancelando la tarea...")


@bot.message_handler(commands=["project", "projects", "proyecto"])
async def cmd_project(message):
    if not await _require_auth(message):
        return
    chat = get_session(message.chat.id)
    if not PROJECTS:
        await bot.reply_to(
            message,
            "No hay proyectos configurados. Define PROJECTS o WORKSPACE en el .env.",
        )
        return
    await bot.reply_to(
        message,
        f"Proyecto actual: {_project_label(chat.workspace)}\n"
        "Elige con cuál trabajar (cambiarlo reinicia el contexto):",
        reply_markup=_project_keyboard(chat.workspace),
    )


# Opciones para los botones de /model y /mode.
MODEL_CHOICES = [("Opus", "opus"), ("Sonnet", "sonnet"), ("Haiku", "haiku")]
MODE_CHOICES = [
    ("Default", "default"),
    ("Plan", "plan"),
    ("Auto", "auto"),
    ("Accept Edits", "acceptEdits"),
    ("Bypass (sin permisos)", "bypassPermissions"),
]

# Alias tolerantes (minúsculas, sin espacios/guiones) -> modo canónico.
MODE_ALIASES = {
    "default": "default", "normal": "default",
    "plan": "plan",
    "auto": "auto",
    "accept": "acceptEdits", "acceptedits": "acceptEdits",
    "acceptedit": "acceptEdits", "edits": "acceptEdits", "edit": "acceptEdits",
    "bypass": "bypassPermissions", "bypasspermissions": "bypassPermissions",
    "yolo": "bypassPermissions",
    "dontask": "dontAsk",
}


def _norm_mode(raw: str) -> str | None:
    key = raw.strip().lower().replace(" ", "").replace("-", "").replace("_", "")
    return MODE_ALIASES.get(key)


def _choice_keyboard(choices, current, prefix):
    kb = types.InlineKeyboardMarkup()
    for label, value in choices:
        mark = "✓ " if value == current else ""
        kb.add(types.InlineKeyboardButton(mark + label, callback_data=f"{prefix}:{value}"))
    return kb


@bot.message_handler(commands=["model"])
async def cmd_model(message):
    if not await _require_auth(message):
        return
    chat = get_session(message.chat.id)
    parts = message.text.split(maxsplit=1)
    if len(parts) == 1:
        await bot.reply_to(
            message,
            f"Modelo actual: {chat.model}\n"
            "Toca uno o escribe /model <nombre> para otro:",
            reply_markup=_choice_keyboard(MODEL_CHOICES, chat.model, "model"),
        )
        return
    chat.model = parts[1].strip()
    await bot.reply_to(message, f"✓ Modelo: {chat.model} (aplica al próximo mensaje)")


@bot.message_handler(commands=["mode"])
async def cmd_mode(message):
    if not await _require_auth(message):
        return
    chat = get_session(message.chat.id)
    parts = message.text.split(maxsplit=1)
    if len(parts) == 1:
        await bot.reply_to(
            message,
            f"Modo de permisos actual: {chat.mode}\n\n"
            "• default: pregunta lo sensible (botones)\n"
            "• plan: solo planifica, no ejecuta\n"
            "• auto: decide solo según el contexto\n"
            "• acceptEdits: auto-acepta ediciones de archivos\n"
            "• bypassPermissions: hace todo sin preguntar\n\n"
            "Toca una opción:",
            reply_markup=_choice_keyboard(MODE_CHOICES, chat.mode, "mode"),
        )
        return
    mode = _norm_mode(parts[1])
    if not mode:
        await bot.reply_to(
            message,
            "⚠️ Modo inválido. Opciones: default, plan, auto, acceptEdits, bypassPermissions",
        )
        return
    chat.mode = mode
    await bot.reply_to(message, f"✓ Modo de permisos: {chat.mode}")


@bot.message_handler(commands=["timeout"])
async def cmd_timeout(message):
    if not await _require_auth(message):
        return
    chat = get_session(message.chat.id)
    parts = message.text.split()
    if len(parts) == 1:
        current = chat.timeout
        await bot.reply_to(
            message,
            f"• Timeout actual: {current}s" if current else "• Timeout desactivado",
        )
        return
    value = parts[1].strip().lower()
    if value in {"0", "off", "none"}:
        chat.timeout = None
        await bot.reply_to(message, "✓ Timeout desactivado")
        return
    try:
        chat.timeout = int(value)
        await bot.reply_to(message, f"✓ Timeout actualizado: {chat.timeout}s")
    except ValueError:
        await bot.reply_to(message, "⚠️ Uso: /timeout <segundos|off>")


@bot.message_handler(commands=["progress"])
async def cmd_progress(message):
    if not await _require_auth(message):
        return
    chat = get_session(message.chat.id)
    parts = message.text.split()
    if len(parts) == 1:
        await bot.reply_to(
            message, f"• progress {'ON' if chat.progress else 'OFF'}"
        )
        return
    value = parts[1].strip().lower()
    if value in {"on", "1", "true", "si", "sí"}:
        chat.progress = True
        await bot.reply_to(message, "✓ progress ON")
    elif value in {"off", "0", "false", "no"}:
        chat.progress = False
        await bot.reply_to(message, "✓ progress OFF")
    else:
        await bot.reply_to(message, "⚠️ Uso: /progress <on|off>")


@bot.message_handler(commands=["cost"])
async def cmd_cost(message):
    if not await _require_auth(message):
        return
    chat = get_session(message.chat.id)
    await bot.reply_to(message, f"• Costo acumulado de la sesión: ${chat.total_cost:.4f} USD")


@bot.callback_query_handler(func=lambda call: True)
async def on_callback(call):
    data = call.data or ""
    if ":" not in data:
        await bot.answer_callback_query(call.id)
        return
    prefix, value = data.split(":", 1)

    # Botones de permiso: resuelven el Future que espera can_use_tool.
    if prefix in {"allow", "deny", "always"}:
        fut = pending.get(value)
        if fut is None or fut.done():
            await bot.answer_callback_query(call.id, "Esta solicitud ya expiró.")
            return
        fut.set_result(prefix)
        await bot.answer_callback_query(call.id, "Recibido")
        return

    # Botón de selección de proyecto.
    if prefix == "proj":
        if not _is_allowed(call.message.chat.id):
            await bot.answer_callback_query(call.id, "No autorizado.")
            return
        try:
            idx = int(value)
        except ValueError:
            await bot.answer_callback_query(call.id)
            return
        if not (0 <= idx < len(PROJECTS)):
            await bot.answer_callback_query(call.id, "Proyecto inválido.")
            return
        chat = get_session(call.message.chat.id)
        label, path = PROJECTS[idx]
        changed = chat.workspace != path
        chat.workspace = path
        if changed:
            chat.session_id = None  # contexto distinto: empezamos limpio
            chat.always_allow.clear()
        await bot.answer_callback_query(call.id, "Proyecto seleccionado")
        try:
            await bot.edit_message_text(
                f"✓ Proyecto: {label}\n{path}",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
            )
        except Exception:
            pass
        return

    # Botones de /model y /mode.
    if prefix in {"model", "mode"}:
        if not _is_allowed(call.message.chat.id):
            await bot.answer_callback_query(call.id, "No autorizado.")
            return
        chat = get_session(call.message.chat.id)
        if prefix == "model":
            chat.model = value
            text = f"✓ Modelo: {value} (aplica al próximo mensaje)"
        else:
            chat.mode = value
            text = f"✓ Modo de permisos: {value}"
        await bot.answer_callback_query(call.id, "Aplicado")
        try:
            await bot.edit_message_text(
                text, chat_id=call.message.chat.id, message_id=call.message.message_id
            )
        except Exception:
            pass
        return

    await bot.answer_callback_query(call.id)


@bot.message_handler(func=lambda message: True, content_types=["text"])
async def handle_prompt(message):
    text = (message.text or "").strip()
    if not text:
        return
    if not await _require_auth(message):
        return
    if text.startswith("/"):
        await bot.reply_to(message, "Comando desconocido. Usa /help para ver la ayuda.")
        return

    chat = get_session(message.chat.id)
    if len(PROJECTS) > 1 and chat.workspace is None:
        await bot.reply_to(
            message,
            "Primero elige el proyecto con el que trabajaremos:",
            reply_markup=_project_keyboard(),
        )
        return
    if chat.lock.locked():
        await bot.reply_to(
            message,
            "⏳ Ya hay una tarea en curso. Usa /cancel para detenerla o espera a que termine.",
        )
        return

    async def runner():
        async with chat.lock:
            try:
                coro = run_claude(chat, text)
                if chat.timeout:
                    result = await asyncio.wait_for(coro, chat.timeout)
                else:
                    result = await coro
                await send_long(chat.chat_id, result)
            except asyncio.TimeoutError:
                await safe_send(chat.chat_id, "❌ Timeout: la tarea tardó demasiado.")
            except asyncio.CancelledError:
                await safe_send(chat.chat_id, "🛑 Tarea cancelada.")
                raise
            except Exception as exc:
                log.exception("run_claude falló")
                await send_long(chat.chat_id, f"❌ Error: {exc}")

    chat.task = asyncio.create_task(runner())


async def main():
    log.info(
        "teleclaude iniciado | workspace=%s | allowlist=%s | modelo=%s | modo=%s",
        WORKSPACE or "(cwd)",
        sorted(ALLOWED_CHAT_IDS) or "VACÍA (fail-closed: nadie autorizado)",
        DEFAULT_MODEL,
        DEFAULT_MODE,
    )
    await bot.infinity_polling()


if __name__ == "__main__":
    asyncio.run(main())
