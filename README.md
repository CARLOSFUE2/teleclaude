# Teleclaude Bot

Bot de Telegram para trabajar de forma remota con el **agente Claude Code** desde un chat. Envías un mensaje, Claude trabaja sobre tu `WORKSPACE`, y cuando quiere hacer algo sensible (ejecutar comandos, editar archivos…) **te pide permiso con botones** en el propio chat.

Es el equivalente a [`telecodex`](../telecodex) pero para Claude, construido sobre el SDK oficial `claude-agent-sdk`, con autorización *fail-closed*, sesiones aisladas por chat y aprobación interactiva de herramientas.

## Requisitos
- Python 3.11+ (recomendado)
- Token de bot de Telegram
- CLI `claude` (Claude Code) instalado y autenticado en el PATH

## Crear el bot en Telegram (BotFather)
Documentación oficial: [Telegram Bots – How do I create a bot?](https://core.telegram.org/bots#how-do-i-create-a-bot)

1. Abre Telegram y busca `@BotFather`.
2. Envía `/newbot` y define nombre y username (debe terminar en `bot`).
3. BotFather te entregará el token. **Guárdalo y no lo publiques.**

## Instalación
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Configuración
Crea un archivo `.env` (ver `.env.example`). Variables:

- `TELEGRAM_TOKEN` (obligatoria): token del bot.
- `ALLOWED_CHAT_IDS` (CSV): IDs de chat autorizados. **Fail-closed**: si lo dejas vacío, no se autoriza a nadie (solo responde `/start`).
- `WORKSPACE`: ruta donde Claude lee, edita y ejecuta. Vacío = directorio actual.
- `PROJECTS` (opcional): varios proyectos separados por coma, cada uno `etiqueta=/ruta` o solo `/ruta`. Si lo defines, el bot pregunta con botones cuál usar al iniciar y puedes cambiarlo con `/project`. Tiene prioridad sobre `WORKSPACE`.
- `CLAUDE_MODEL`: alias del modelo (`opus`, `sonnet`, `haiku`) o nombre completo. Default `sonnet`.
- `PERMISSION_MODE`: modo base (`default`, `acceptEdits`, `bypassPermissions`, …). Default `default`.
- `AUTO_ALLOW_TOOLS` (CSV): herramientas permitidas sin preguntar. Default `Read,Glob,Grep,NotebookRead,TodoWrite`.
- `APPROVAL_TIMEOUT`: segundos para responder un botón antes de denegar. Default 300.
- `CLAUDE_TIMEOUT`: timeout total por tarea (`off`/`0`/`none` para desactivar).

### Flujo de autorización
1. Ejecuta `/start` para ver tu `chat_id` (este comando siempre responde).
2. Agrega ese `chat_id` a `ALLOWED_CHAT_IDS`.
3. Reinicia el servicio.
4. Ejecuta `/open` para iniciar sesión y ver la ayuda.

## Ejecución
```bash
python teleclaude.py
```

## Permisos con botones
Cuando Claude quiere usar una herramienta que **no** está en `AUTO_ALLOW_TOOLS`, el bot te envía un mensaje con:

- **✅ Permitir** — autoriza esta acción.
- **❌ Denegar** — la rechaza; Claude lo sabe y se replantea.
- **🔁 Permitir siempre** — autoriza esta herramienta durante el resto de la sesión.

Las lecturas (`Read`, `Glob`, `Grep`…) se permiten automáticamente para no molestar. Si no respondes antes de `APPROVAL_TIMEOUT`, la acción se deniega.

## Comandos del bot
- `/start`: muestra tu `chat_id` (no requiere autorización).
- `/open`, `/help`: abre sesión y muestra la ayuda.
- `/project`: elige o cambia el proyecto de trabajo (botones). Cambiarlo reinicia el contexto.
- `/stop`, `/close`, `/reset`, `/new`: cierra la sesión (olvida el contexto).
- `/status`: estado de la sesión.
- `/cancel`: cancela la tarea en curso.
- `/model <alias>`: cambia el modelo.
- `/mode <default|acceptEdits|bypassPermissions>`: ajusta la autonomía base.
- `/timeout <segundos|off>`: configura el timeout.
- `/progress <on|off>`: avisos de progreso de herramientas.
- `/cost`: costo acumulado de la sesión (USD).
- Cualquier otro texto se envía a Claude como prompt.

## Seguridad
- **Restringe el acceso** con `ALLOWED_CHAT_IDS`. Sin allowlist no entra nadie.
- **No subas** tu `.env` ni el token al repositorio.
- Cada chat tiene su **propia sesión** de Claude (contexto aislado).
- Revisa con cuidado antes de pulsar **Permitir siempre** o usar `/mode bypassPermissions`.

## Notas
- Si `TELEGRAM_TOKEN` no está configurado, el bot falla al iniciar.
- El contexto de conversación se mantiene por chat reanudando la sesión de Claude (`resume`).
