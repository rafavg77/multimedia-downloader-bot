import os
import json
import socket
import logging
import asyncio
import signal
import time
import html
from datetime import datetime
from typing import Final
from pathlib import Path
from urllib.parse import urlparse, urlunparse
from urllib.request import urlopen, Request
from telegram.error import BadRequest
from telegram.request import HTTPXRequest
from dotenv import load_dotenv
from telegram import BotCommand, Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, CallbackQueryHandler, filters

# Import our modules
from db_manager import (
    init_db, is_user_authorized, is_super_admin, add_authorized_user,
    remove_authorized_user, list_authorized_users, log_unauthorized_attempt,
    get_unauthorized_events, log_download_history, get_download_history,
    get_download_history_stats,
)
from downloader import (
    download_video,
    download_series,
    extract_first_url,
    extract_all_urls,
    get_dramatip_series_info,
    get_dramabox_series_info,
    get_suikora_series_info,
    get_nekoanime_series_info,
    ensure_directories,
    probe_video_metadata,
    transcode_to_telegram_mp4,
    get_platform_folder,
    extract_series_slug,
    notify_jellyfin_library_refresh,
)
from metrics import (
    start_metrics_server, update_uptime, detect_platform,
    record_request, record_unauthorized_attempt, record_download_start,
    record_download_result, record_episode_download, record_series_start,
    record_series_result, update_storage_metrics, record_transcode_start,
    record_transcode_result, record_telegram_upload, set_authorized_users_count,
)
try:
    from api_server import start_api_server, stop_api_server
except ImportError:
    async def start_api_server(*args, **kwargs):
        return None
    async def stop_api_server(*args, **kwargs):
        return None

# Load environment variables
load_dotenv()

# Define directories from environment variables with valores por defecto para Docker
DOWNLOAD_DIR = Path(os.getenv('DOWNLOAD_DIR', '/data/downloads')).resolve()
SAVED_VIDEOS_DIR = Path(os.getenv('SAVED_VIDEOS_DIR', '/data/saved_videos')).resolve()

# Get bot token
TOKEN: Final = os.getenv('BOT_TOKEN')
if not TOKEN:
    raise ValueError("No token provided. Set BOT_TOKEN environment variable")

def _sanitize_url_for_log(raw_url: str) -> str:
    """Remove query/fragment to avoid logging sensitive params."""
    try:
        parsed = urlparse(raw_url)
        return urlunparse(parsed._replace(query="", fragment=""))
    except Exception:
        return raw_url

class _RedactSecretsFilter(logging.Filter):
    def __init__(self, secrets: dict[str, str]):
        super().__init__()
        self._secrets = {k: v for k, v in secrets.items() if v}

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        redacted = message
        changed = False
        for placeholder, secret_val in self._secrets.items():
            if secret_val in redacted:
                redacted = redacted.replace(secret_val, placeholder)
                changed = True
        if changed:
            record.msg = redacted
            record.args = ()
        return True

class _SuppressNoisyLibsFilter(logging.Filter):
    _prefixes = (
        "httpx",
        "httpcore",
        "telegram",
        "telegram.ext",
        "apscheduler",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        return not record.name.startswith(self._prefixes)

def _setup_logging() -> None:
    level_name = (os.getenv("LOG_LEVEL") or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)

    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=level,
        force=True,
    )

    # Silence noisy libraries (and prevent token from appearing in request logs)
    for noisy_logger in (
        "httpx",
        "httpcore",
        "telegram",
        "telegram.ext",
        "apscheduler",
    ):
        lib_logger = logging.getLogger(noisy_logger)
        lib_logger.setLevel(logging.WARNING)
        lib_logger.propagate = True

    redact_filter = _RedactSecretsFilter({
        "<BOT_TOKEN>": TOKEN,
        "<MEDIABOT_API_KEY>": os.getenv("MEDIABOT_API_KEY", "").strip(),
    })
    suppress_filter = _SuppressNoisyLibsFilter()
    for handler in logging.getLogger().handlers:
        handler.addFilter(suppress_filter)
        handler.addFilter(redact_filter)

_setup_logging()
logger = logging.getLogger(__name__)

def _file_size_mb(path: Path) -> float:
    try:
        return path.stat().st_size / (1024 * 1024)
    except Exception:
        return 0.0


async def _telegram_video_kwargs(path: Path) -> dict[str, int]:
    metadata = await probe_video_metadata(path)
    return {key: value for key, value in metadata.items() if key in {"width", "height", "duration"} and value}

TELEGRAM_MAX_UPLOAD_MB = float(os.getenv("TELEGRAM_MAX_UPLOAD_MB", "49"))
STARTUP_NOTIFY_CHAT_ID = int(os.getenv("STARTUP_NOTIFY_CHAT_ID") or os.getenv("SUPER_ADMIN_CHAT_ID") or "0")
SEND_STARTUP_NOTIFICATION = str(os.getenv("SEND_STARTUP_NOTIFICATION", "0")).lower() in {"1", "true", "yes"}
AUTO_SET_BOT_COMMANDS = str(os.getenv("AUTO_SET_BOT_COMMANDS", "1")).lower() in {"1", "true", "yes"}

IPINFO_URL = "https://ipinfo.io/json"
NETWORK_INFO_CALLBACKS = {"show_private_ip", "show_public_ip"}
ADMIN_ADD_STATE_KEY = "admin_add_user_state"
ADMIN_ADD_DRAFT_KEY = "admin_add_user_draft"
ADMIN_ADD_STATE_NAME = "name"
ADMIN_ADD_STATE_CHAT_ID = "chat_id"
ADMIN_ADD_STATE_ROLE = "role"

BOT_COMMANDS = [
    BotCommand("start", "Abrir el menú principal"),
    BotCommand("help", "Ver ayuda y plataformas soportadas"),
    BotCommand("history", "Ver historial de descargas"),
    BotCommand("admin", "Administrar usuarios autorizados"),
    BotCommand("events", "Ver últimos intentos no autorizados"),
]


def _startup_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🏠 IP privada", callback_data="show_private_ip"),
                InlineKeyboardButton("🌐 IP pública", callback_data="show_public_ip"),
            ]
        ]
    )


def _get_private_ip_sync() -> str:
    """Best-effort private/source IP used for outbound LAN traffic."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # No packets are sent; connect selects the local source address.
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    finally:
        sock.close()


async def get_private_ip() -> str:
    try:
        return await asyncio.to_thread(_get_private_ip_sync)
    except Exception as exc:
        logger.warning("private_ip_lookup_failed error=%s", exc)
        return "No disponible"


def _get_public_ipinfo_sync() -> dict:
    request = Request(IPINFO_URL, headers={"User-Agent": "multimedia-downloader-bot/1.0"})
    with urlopen(request, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


async def get_public_ipinfo() -> dict:
    try:
        return await asyncio.to_thread(_get_public_ipinfo_sync)
    except Exception as exc:
        logger.warning("public_ip_lookup_failed error=%s", exc)
        return {"error": str(exc)}


def format_private_ip_message(private_ip: str) -> str:
    return f"🏠 IP privada actual del bot: `{private_ip}`"


def format_public_ip_message(info: dict) -> str:
    if info.get("error"):
        return f"🌐 IP pública: No disponible ({info['error']})"

    lines = [f"🌐 IP pública actual del bot: `{info.get('ip', 'No disponible')}`"]
    details = []
    for label, key in (("Ciudad", "city"), ("Región", "region"), ("País", "country"), ("Org", "org")):
        value = info.get(key)
        if value:
            details.append(f"{label}: {value}")
    if details:
        lines.append("\n" + "\n".join(details))
    return "\n".join(lines)


async def build_network_status_message() -> str:
    private_ip, public_info = await asyncio.gather(get_private_ip(), get_public_ipinfo())
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    pub_ip = html.escape(public_info.get("ip", "No disponible"))
    city = html.escape(public_info.get("city", "N/A"))
    country = html.escape(public_info.get("country", "N/A"))
    org = html.escape(public_info.get("org", "N/A"))

    return (
        "<b>🤖 Estado de Red — multimedia-downloader-bot</b>\n\n"
        "<b>✅ Estado general:</b> ONLINE\n"
        f"<b>🕛 Fecha:</b> <code>{now_str}</code>\n"
        f"<b>📡 IP Privada:</b> <code>{html.escape(private_ip)}</code>\n"
        f"<b>🌐 IP Pública:</b> <code>{pub_ip}</code>\n\n"
        "<b>📊 Geolocalización y Proveedor:</b>\n"
        "🌍 <b>Conectividad</b>\n"
        f" ├ <b>Ubicación:</b> {city}, {country}\n"
        f" └ <b>ISP / Red:</b> <code>{org}</code>"
    )


async def send_startup_notification(application: Application) -> None:
    if not SEND_STARTUP_NOTIFICATION:
        logger.info("Startup notification skipped: SEND_STARTUP_NOTIFICATION disabled")
        return
    if not STARTUP_NOTIFY_CHAT_ID:
        logger.info("Startup notification skipped: STARTUP_NOTIFY_CHAT_ID/SUPER_ADMIN_CHAT_ID not configured")
        return

    try:
        await application.bot.send_message(
            chat_id=STARTUP_NOTIFY_CHAT_ID,
            text=await build_network_status_message(),
            parse_mode="HTML",
            reply_markup=_main_menu(False),
        )
        logger.info("startup_notification_sent chat_id=%s", STARTUP_NOTIFY_CHAT_ID)
    except Exception as exc:
        logger.warning("startup_notification_failed chat_id=%s error=%s", STARTUP_NOTIFY_CHAT_ID, exc)


async def sync_bot_commands(application: Application) -> None:
    """Publish the slash-command menu in Telegram on every deployment/startup."""
    if not AUTO_SET_BOT_COMMANDS:
        logger.info("Bot command sync skipped: AUTO_SET_BOT_COMMANDS disabled")
        return

    try:
        await application.bot.set_my_commands(BOT_COMMANDS)
        logger.info("bot_commands_synced commands=%s", ",".join(command.command for command in BOT_COMMANDS))
    except Exception as exc:
        logger.warning("bot_commands_sync_failed error=%s", exc)

# Ensure directories exist and have correct permissions
if not ensure_directories(DOWNLOAD_DIR, SAVED_VIDEOS_DIR):
    raise ValueError(
        f"Error: No se puede acceder a los directorios de descarga.\n"
        f"Por favor, verifica que los volúmenes de Docker estén correctamente montados:\n"
        f"DOWNLOAD_DIR={DOWNLOAD_DIR}\n"
        f"SAVED_VIDEOS_DIR={SAVED_VIDEOS_DIR}"
    )

for p_sub in ["youtube", "facebook", "tiktok", "dramatip", "dramabox", "suikora", "nekoanime", "instagram", "dailymotion", "twitter"]:
    try:
        (SAVED_VIDEOS_DIR / p_sub).mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        logger.warning(f"No se pudo crear subdirectorio inicial para {p_sub}: {exc}")

async def handle_unauthorized_user(update: Update, command: str = None):
    """Handle unauthorized access attempts."""
    chat_id = update.effective_chat.id
    username = update.effective_user.username if update.effective_user else None
    cmd_text = command or (update.message.text if update.message else "unknown")

    # Track metrics
    record_unauthorized_attempt(cmd_text)

    # Log the unauthorized attempt
    await log_unauthorized_attempt(
        chat_id=chat_id,
        username=username,
        command=cmd_text
    )

    # Send the unauthorized message
    await update.message.reply_text("keep trying script kiddie 😎")
    logger.warning(f"Unauthorized access attempt from chat_id: {chat_id}")

def _main_menu(is_admin: bool) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("🏠 IP privada", callback_data="show_private_ip"), InlineKeyboardButton("🌐 IP pública", callback_data="show_public_ip")],
    ]
    if is_admin:
        rows.append([InlineKeyboardButton("👥 Administración de usuarios", callback_data="admin_users_menu")])
    return InlineKeyboardMarkup(rows)


def _admin_users_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Agregar/actualizar usuario", callback_data="admin_add_user")],
        [InlineKeyboardButton("📋 Ver usuarios", callback_data="admin_list_users")],
        [InlineKeyboardButton("🚫 Ver intentos no autorizados", callback_data="admin_events")],
        [InlineKeyboardButton("⬅️ Volver", callback_data="main_menu")],
    ])


def _admin_role_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👤 Usuario", callback_data="admin_add_role_user")],
        [InlineKeyboardButton("👑 Admin", callback_data="admin_add_role_admin")],
        [InlineKeyboardButton("❌ Cancelar", callback_data="admin_add_cancel")],
    ])


def _admin_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancelar", callback_data="admin_add_cancel")]])


def _clear_admin_add_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(ADMIN_ADD_STATE_KEY, None)
    context.user_data.pop(ADMIN_ADD_DRAFT_KEY, None)


def _role_label(is_admin: bool) -> str:
    return "admin" if is_admin else "usuario"


async def _show_main_menu(chat_id: int, bot, edit_message=None) -> None:
    admin = await is_super_admin(chat_id)
    text = (
        "🎥 *Multimedia Downloader Bot*\n\n"
        "Envíame un enlace de Instagram, Facebook, TikTok, YouTube, Dailymotion o FlixGaze "
        "y te preguntaré qué quieres hacer con él."
    )
    if admin:
        text += "\n\n👑 Tienes habilitado el menú de administración de usuarios."
    if edit_message:
        await edit_message.edit_text(text, reply_markup=_main_menu(admin), parse_mode="Markdown")
    else:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=_main_menu(admin), parse_mode="Markdown")


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command to add authorized users. Only super admins can use this."""
    if not await is_super_admin(update.effective_chat.id):
        await handle_unauthorized_user(update, "/admin")
        return

    record_request("command_admin", "authorized")

    if not context.args:
        await update.message.reply_text("👥 Administración de usuarios", reply_markup=_admin_users_menu())
        return

    if context.args[0].lower() == "remove":
        try:
            removed = await remove_authorized_user(int(context.args[1]))
            if removed:
                users = await list_authorized_users()
                set_authorized_users_count(len(users))
            await update.message.reply_text("✅ Usuario removido." if removed else "⚠️ No se removió el usuario (no existe o es admin semilla).")
        except (IndexError, ValueError):
            await update.message.reply_text("Uso: /admin remove <telegram_id>")
        return

    try:
        chat_id = int(context.args[0])
        username = context.args[1] if len(context.args) > 1 else None
        is_super = context.args[2].lower() in {"true", "admin", "1", "yes"} if len(context.args) > 2 else False
        await add_authorized_user(chat_id, username, is_super)
        users = await list_authorized_users()
        set_authorized_users_count(len(users))
        await update.message.reply_text(f"✅ Usuario {chat_id} guardado como {_role_label(is_super)}.")
    except ValueError:
        await update.message.reply_text("Uso: /admin <telegram_id> [username] [user|admin]\nEjemplo: /admin 123456789 rafa admin")

async def events_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Command to view unauthorized access attempts. Only super admins can use this."""
    if not await is_super_admin(update.effective_chat.id):
        await handle_unauthorized_user(update, "/events")
        return

    record_request("command_events", "authorized")

    events = await get_unauthorized_events(10)  # Get last 10 events
    if not events:
        await update.message.reply_text("No hay intentos no autorizados registrados.")
        return

    message = "Últimos intentos no autorizados:\n\n"
    for event in events:
        chat_id, username, command, timestamp = event
        message += f"🚫 Chat ID: {chat_id}\n"
        message += f"👤 Username: {username or 'N/A'}\n"
        message += f"🔍 Comando: {command}\n"
        message += f"⏰ Fecha: {timestamp}\n"
        message += "------------------------\n"

    await update.message.reply_text(message)

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a message when the command /start is issued."""
    if not await is_user_authorized(update.effective_chat.id):
        await handle_unauthorized_user(update, "/start")
        return

    record_request("command_start", "authorized")
    await _show_main_menu(update.effective_chat.id, context.bot)

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a message when the command /help is issued."""
    if not await is_user_authorized(update.effective_chat.id):
        await handle_unauthorized_user(update, "/help")
        return

    record_request("command_help", "authorized")
    await update.message.reply_text(
        "Simplemente envía un enlace de video y te daré tres opciones:\n\n"
        "1. Descargar y enviar: El video se descargará y te lo enviaré en el chat\n"
        "2. Descargar y guardar: El video se descargará y se guardará en el servidor\n"
        "3. Descargar, guardar y reenviar: El video se guardará y además te lo enviaré\n\n"
        "Plataformas soportadas:\n"
        "- Instagram (posts y reels)\n"
        "- Facebook (videos)\n"
        "- TikTok (videos)\n"
        "- YouTube (videos)\n"
        "- Dailymotion (videos públicos)\n"
        "- FlixGaze (stream HLS del reproductor)"
    )

async def handle_admin_add_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Handle step-by-step admin user creation from chat text."""
    state = context.user_data.get(ADMIN_ADD_STATE_KEY)
    if not state:
        return False

    if not await is_super_admin(update.effective_chat.id):
        _clear_admin_add_flow(context)
        await handle_unauthorized_user(update, "admin_add_flow")
        return True

    text = (update.message.text or "").strip()
    if text.lower() in {"cancelar", "cancel", "/cancel"}:
        _clear_admin_add_flow(context)
        await update.message.reply_text("Operación cancelada.", reply_markup=_admin_users_menu())
        return True

    draft = context.user_data.setdefault(ADMIN_ADD_DRAFT_KEY, {})

    if state == ADMIN_ADD_STATE_NAME:
        if not text:
            await update.message.reply_text("Mándame un nombre o alias válido.", reply_markup=_admin_cancel_keyboard())
            return True
        draft["name"] = text.lstrip("@")
        context.user_data[ADMIN_ADD_STATE_KEY] = ADMIN_ADD_STATE_CHAT_ID
        await update.message.reply_text(
            "Perfecto. Ahora envíame el *Telegram ID numérico* del usuario.\n\n"
            "Nota: para autorizar de forma confiable Telegram requiere el ID; el @username por sí solo no alcanza.",
            reply_markup=_admin_cancel_keyboard(),
            parse_mode="Markdown",
        )
        return True

    if state == ADMIN_ADD_STATE_CHAT_ID:
        try:
            chat_id = int(text)
        except ValueError:
            await update.message.reply_text(
                "Ese valor no parece un Telegram ID numérico. Envíame solo números, por ejemplo: `123456789`.",
                reply_markup=_admin_cancel_keyboard(),
                parse_mode="Markdown",
            )
            return True
        draft["chat_id"] = chat_id
        context.user_data[ADMIN_ADD_STATE_KEY] = ADMIN_ADD_STATE_ROLE
        await update.message.reply_text(
            f"Listo. ¿Qué rol tendrá `{chat_id}`?",
            reply_markup=_admin_role_keyboard(),
            parse_mode="Markdown",
        )
        return True

    return False


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await handle_admin_add_text(update, context):
        return

    text = (update.message.text or "").strip() if update.message else ""
    urls = extract_all_urls(text)
    if len(urls) == 1:
        await handle_url(update, context, extracted_url=urls[0])
        return
    elif len(urls) > 1:
        await handle_batch_urls(update, context, urls=urls)
        return

    logger.info(
        "non_url_text_received chat_id=%s text=%s",
        update.effective_chat.id if update.effective_chat else None,
        text[:60],
    )
    await update.message.reply_text("Envíame un enlace de video válido o usa /start para ver el menú.")


async def handle_batch_urls(update: Update, context: ContextTypes.DEFAULT_TYPE, urls: list[str]) -> None:
    """Handle incoming batch of URLs and show batch action options."""
    if not await is_user_authorized(update.effective_chat.id):
        await handle_unauthorized_user(update)
        return

    MAX_BATCH_URLS = 15
    if len(urls) > MAX_BATCH_URLS:
        urls = urls[:MAX_BATCH_URLS]
        extra_note = f"\n⚠️ <i>Limitado a los primeros {MAX_BATCH_URLS} videos por lote.</i>\n"
    else:
        extra_note = ""

    record_request("batch_url", "authorized")
    chat_id = update.effective_chat.id
    username = update.effective_user.username if update.effective_user else None
    logger.info("batch_urls_received chat_id=%s username=%s count=%d", chat_id, username, len(urls))

    context.user_data['batch_urls'] = urls
    context.user_data.pop('current_url', None)
    context.user_data.pop('series_info', None)

    keyboard = [
        [
            InlineKeyboardButton(f"📤 Descargar y enviar todos ({len(urls)})", callback_data="batch_send"),
            InlineKeyboardButton(f"💾 Descargar y guardar todos ({len(urls)})", callback_data="batch_save"),
        ],
        [
            InlineKeyboardButton(f"📤💾 Guardar y enviar todos ({len(urls)})", callback_data="batch_save_and_send"),
        ],
        [
            InlineKeyboardButton("❌ Cancelar", callback_data="cancel"),
        ],
    ]

    preview_lines = []
    for idx, u in enumerate(urls[:5], 1):
        parsed = urlparse(u)
        short_path = parsed.path[:25] + "..." if len(parsed.path) > 25 else parsed.path
        preview_lines.append(f" {idx}. <code>{html.escape(parsed.netloc + short_path)}</code>")
    if len(urls) > 5:
        preview_lines.append(f" ... y {len(urls) - 5} más.")

    prompt_text = (
        f"📦 <b>Se detectaron {len(urls)} enlaces de video:</b>\n\n"
        + "\n".join(preview_lines) + "\n"
        + extra_note + "\n"
        + "¿Qué quieres hacer con este lote de videos?"
    )

    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text(prompt_text, reply_markup=reply_markup, parse_mode="HTML")


async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE, extracted_url: str | None = None) -> None:
    """Handle incoming URLs and show action options."""
    if not await is_user_authorized(update.effective_chat.id):
        await handle_unauthorized_user(update)
        return

    raw_text = (update.message.text or "").strip() if update.message else ""
    url = extracted_url or extract_first_url(raw_text) or raw_text
    if not url or not url.startswith(("http://", "https://")):
        await update.message.reply_text("Envíame un enlace de video válido o usa /start para ver el menú.")
        return

    record_request("url", "authorized")
    chat_id = update.effective_chat.id
    username = update.effective_user.username if update.effective_user else None
    logger.info(
        "url_received chat_id=%s username=%s url=%s",
        chat_id,
        username,
        _sanitize_url_for_log(url),
    )
    
    # Store URL in user_data for later use
    context.user_data['current_url'] = url
    
    series_info = None
    platform = detect_platform(url)
    if platform == "dramatip":
        try:
            series_info = await asyncio.to_thread(get_dramatip_series_info, url)
        except Exception as e:
            logger.warning(f"Error detectando serie de DramaTip: {e}")
    elif platform == "dramabox":
        try:
            series_info = await asyncio.to_thread(get_dramabox_series_info, url)
        except Exception as e:
            logger.warning(f"Error detectando serie de DramaBox: {e}")
    elif platform == "suikora":
        try:
            series_info = await asyncio.to_thread(get_suikora_series_info, url)
        except Exception as e:
            logger.warning(f"Error detectando serie de Suikora: {e}")
    elif platform == "nekoanime":
        try:
            series_info = await asyncio.to_thread(get_nekoanime_series_info, url)
        except Exception as e:
            logger.warning(f"Error detectando serie de NekoAnime: {e}")

    keyboard = [
        [
            InlineKeyboardButton("📤 Descargar y enviar", callback_data="send"),
            InlineKeyboardButton("💾 Descargar y guardar", callback_data="save")
        ],
        [
            InlineKeyboardButton("📤💾 Descargar, guardar y reenviar", callback_data="save_and_send")
        ]
    ]

    if series_info and series_info.get("total_episodes", 0) > 1:
        context.user_data['series_info'] = series_info
        total = series_info['total_episodes']
        keyboard.append([
            InlineKeyboardButton(f"📦 Descargar todos los episodios ({total}) y guardar", callback_data="save_all")
        ])
        extra_note = ""
        if series_info.get("platform") == "dramabox":
            unlocked = series_info.get("unlocked_count", 0)
            if unlocked < total:
                extra_note = f"\nℹ️ _Capítulos 1-{unlocked} completos (720p). Del {unlocked+1}-{total} DramaBox incluye previsualizaciones (15s)._\n"
        prompt_text = (
            f"📺 *Serie detectada:* {series_info['title']}\n"
            f"📑 *Episodios disponibles:* {total}{extra_note}\n\n"
            f"¿Qué quieres hacer con este contenido?"
        )
    else:
        context.user_data.pop('series_info', None)
        prompt_text = "¿Qué quieres hacer con este video?"

    keyboard.append([
        InlineKeyboardButton("❌ Cancelar", callback_data="cancel")
    ])

    reply_markup = InlineKeyboardMarkup(keyboard)
    
    try:
        await update.message.reply_text(
            prompt_text,
            reply_markup=reply_markup,
            parse_mode="Markdown" if series_info else None
        )
    except BadRequest as exc:
        logger.warning("Markdown parse failed for prompt_text (%s), falling back to plain text", exc)
        await update.message.reply_text(
            prompt_text.replace("*", "").replace("_", ""),
            reply_markup=reply_markup,
        )

async def _send_users_list(query) -> None:
    users = await list_authorized_users()
    if not users:
        await query.edit_message_text("No hay usuarios autorizados.", reply_markup=_admin_users_menu())
        return
    lines = ["👥 *Usuarios autorizados*", ""]
    for user in users:
        username = f"@{user.username}" if user.username else "sin username"
        lines.append(f"• `{user.chat_id}` — {username} — {_role_label(user.is_super_admin)}")
    await query.edit_message_text("\n".join(lines), reply_markup=_admin_users_menu(), parse_mode="Markdown")


async def _send_events_list(query) -> None:
    events = await get_unauthorized_events(10)
    if not events:
        await query.edit_message_text("No hay intentos no autorizados registrados.", reply_markup=_admin_users_menu())
        return
    lines = ["🚫 *Últimos intentos no autorizados*", ""]
    for event in events:
        username = f"@{event.username}" if event.username else "sin username"
        lines.append(f"• `{event.chat_id}` — {username} — `{event.command}`")
    await query.edit_message_text("\n".join(lines), reply_markup=_admin_users_menu(), parse_mode="Markdown")


async def _handle_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    query = update.callback_query
    chat_id = query.message.chat_id
    if query.data == "main_menu":
        await _show_main_menu(chat_id, context.bot, edit_message=query.message)
        return True
    if not query.data.startswith("admin_"):
        return False
    if not await is_super_admin(chat_id):
        await query.answer("Solo admins pueden usar este menú.", show_alert=True)
        return True
    if query.data == "admin_users_menu":
        await query.edit_message_text("👥 *Administración de usuarios*", reply_markup=_admin_users_menu(), parse_mode="Markdown")
    elif query.data == "admin_add_user":
        context.user_data[ADMIN_ADD_STATE_KEY] = ADMIN_ADD_STATE_NAME
        context.user_data[ADMIN_ADD_DRAFT_KEY] = {}
        await query.edit_message_text(
            "➕ *Agregar/actualizar usuario*\n\n"
            "Primero envíame el *nombre o alias* de la persona.",
            reply_markup=_admin_cancel_keyboard(),
            parse_mode="Markdown",
        )
    elif query.data == "admin_add_cancel":
        _clear_admin_add_flow(context)
        await query.edit_message_text("Operación cancelada.", reply_markup=_admin_users_menu())
    elif query.data in {"admin_add_role_user", "admin_add_role_admin"}:
        draft = context.user_data.get(ADMIN_ADD_DRAFT_KEY) or {}
        if context.user_data.get(ADMIN_ADD_STATE_KEY) != ADMIN_ADD_STATE_ROLE or "chat_id" not in draft:
            await query.answer("No hay un alta de usuario en curso.", show_alert=True)
            return True
        is_super = query.data == "admin_add_role_admin"
        await add_authorized_user(int(draft["chat_id"]), draft.get("name"), is_super)
        try:
            users = await list_authorized_users()
            set_authorized_users_count(len(users))
        except Exception:
            pass
        _clear_admin_add_flow(context)
        await query.edit_message_text(
            f"✅ Usuario `{draft['chat_id']}` guardado como *{_role_label(is_super)}*.\n"
            f"Nombre/alias: {draft.get('name') or 'sin nombre'}",
            reply_markup=_admin_users_menu(),
            parse_mode="Markdown",
        )
    elif query.data == "admin_list_users":
        await _send_users_list(query)
    elif query.data == "admin_events":
        await _send_events_list(query)
    return True


def _format_progress(info: dict) -> str:
    total = info.get("total_bytes")
    downloaded = info.get("downloaded_bytes") or 0
    eta = info.get("eta")
    speed = info.get("speed")
    if total:
        pct = min(100.0, downloaded * 100 / total)
        text = f"⬇️ Descargando video... {pct:.1f}%"
    else:
        text = f"⬇️ Descargando video... {downloaded / (1024 * 1024):.1f} MB"
    if eta:
        text += f"\nETA: {eta}s"
    if speed:
        text += f" · {speed / (1024 * 1024):.1f} MB/s"
    return text


async def _process_single_download(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    username: str | None,
    url: str,
    action: str,
    status_message,
    prefix: str = "",
) -> tuple[bool, str]:
    """Downloads, optionally transcodes and sends/saves a single video."""
    platform = detect_platform(url)
    t_download_start = time.time()
    record_download_start(platform)

    platform_folder = get_platform_folder(platform)
    if action in ["save", "save_and_send"]:
        series_slug = extract_series_slug(url, platform)
        if series_slug:
            safe_series_folder = re.sub(r"[^a-zA-Z0-9_-]", "_", series_slug)
            output_dir = SAVED_VIDEOS_DIR / platform_folder / safe_series_folder / "Season 01"
        else:
            output_dir = SAVED_VIDEOS_DIR / platform_folder
    else:
        output_dir = DOWNLOAD_DIR

    try:
        await status_message.edit_text(f"{prefix}⬇️ Descargando video... 0%")
    except Exception:
        pass

    last_progress = {"percent": -1}

    async def progress_callback(info: dict) -> None:
        if info.get("status") not in {"downloading", "finished"}:
            return
        total = info.get("total_bytes")
        downloaded = info.get("downloaded_bytes") or 0
        percent = int(downloaded * 100 / total) if total else 0
        if info.get("status") == "finished":
            percent = 100
        if percent < 100 and percent - last_progress["percent"] < 5:
            return
        last_progress["percent"] = percent
        try:
            await status_message.edit_text(f"{prefix}{_format_progress(info)}")
        except Exception:
            pass

    success, status_msg, video_path = await download_video(url, output_dir, progress_callback=progress_callback)
    download_duration = time.time() - t_download_start

    if not success or not video_path or not video_path.exists():
        record_download_result(
            platform=platform,
            action=action,
            success=False,
            duration=download_duration,
            error_msg=status_msg,
        )
        return False, status_msg

    v_size_bytes = video_path.stat().st_size
    record_download_result(
        platform=platform,
        action=action,
        success=True,
        duration=download_duration,
        size_bytes=v_size_bytes,
    )

    if action == "send":
        try:
            await status_message.edit_text(f"{prefix}📤 Enviando video...")
        except Exception:
            pass

        t_transcode_start = time.time()
        record_transcode_start()
        ok, transcode_msg, send_path = await transcode_to_telegram_mp4(video_path)
        record_transcode_result(
            success=ok,
            duration=time.time() - t_transcode_start,
            skipped=(transcode_msg == "transcode disabled"),
        )
        if not ok:
            send_path = video_path

        size_mb = _file_size_mb(send_path)
        if size_mb > TELEGRAM_MAX_UPLOAD_MB:
            record_telegram_upload("too_large", 0.0)
            try:
                if send_path != video_path:
                    send_path.unlink()
                video_path.unlink()
            except Exception:
                pass
            return False, f"Excede límite de tamaño ({size_mb:.1f} MB > {TELEGRAM_MAX_UPLOAD_MB:.0f} MB)"

        video_kwargs = await _telegram_video_kwargs(send_path)
        t_upload_start = time.time()
        try:
            await context.bot.send_video(
                chat_id=chat_id,
                video=send_path,
                caption="📹 Video descargado",
                width=video_kwargs.get("width"),
                height=video_kwargs.get("height"),
                duration=video_kwargs.get("duration"),
                write_timeout=300.0,
                read_timeout=60.0,
            )
            record_telegram_upload("success", time.time() - t_upload_start)
        except BadRequest as e:
            if "Request Entity Too Large" in str(e):
                record_telegram_upload("failed_413", time.time() - t_upload_start)
            else:
                record_telegram_upload("error", time.time() - t_upload_start)
            return False, f"Telegram rechazó el envío ({e})"
        except Exception as e:
            record_telegram_upload("error", time.time() - t_upload_start)
            return False, f"Error al enviar a Telegram ({e})"
        finally:
            try:
                if send_path != video_path:
                    send_path.unlink()
            finally:
                try:
                    video_path.unlink()
                except Exception:
                    pass

        logger.info("action_success chat_id=%s username=%s action=%s result=sent", chat_id, username, action)
        return True, "Enviado exitosamente a Telegram"

    elif action == "save":
        rel_path = (
            str(video_path.relative_to(SAVED_VIDEOS_DIR))
            if SAVED_VIDEOS_DIR in video_path.parents
            else video_path.name
        )
        update_storage_metrics(output_dir)
        await asyncio.to_thread(notify_jellyfin_library_refresh)
        logger.info("action_success chat_id=%s username=%s action=%s result=saved file=%s", chat_id, username, action, rel_path)
        return True, f"Guardado en {rel_path}"

    else:  # save_and_send
        try:
            await status_message.edit_text(f"{prefix}📤 Enviando video...")
        except Exception:
            pass

        t_transcode_start = time.time()
        record_transcode_start()
        ok, transcode_msg, send_path = await transcode_to_telegram_mp4(video_path)
        record_transcode_result(
            success=ok,
            duration=time.time() - t_transcode_start,
            skipped=(transcode_msg == "transcode disabled"),
        )
        if ok and send_path != video_path:
            try:
                video_path.unlink()
            except Exception:
                pass
            video_path = send_path

        rel_path = (
            str(video_path.relative_to(SAVED_VIDEOS_DIR))
            if SAVED_VIDEOS_DIR in video_path.parents
            else video_path.name
        )
        update_storage_metrics(output_dir)
        await asyncio.to_thread(notify_jellyfin_library_refresh)

        size_mb = _file_size_mb(video_path)
        if size_mb > TELEGRAM_MAX_UPLOAD_MB:
            record_telegram_upload("too_large", 0.0)
            logger.info("action_success chat_id=%s username=%s action=%s result=saved_upload_skipped file=%s", chat_id, username, action, rel_path)
            return True, f"Guardado en {rel_path} (envío omitido por tamaño >{TELEGRAM_MAX_UPLOAD_MB:.0f}MB)"

        video_kwargs = await _telegram_video_kwargs(video_path)
        t_upload_start = time.time()
        try:
            await context.bot.send_video(
                chat_id=chat_id,
                video=video_path,
                caption=f"📹 <b>Video guardado:</b> <code>{html.escape(rel_path)}</code>",
                parse_mode="HTML",
                width=video_kwargs.get("width"),
                height=video_kwargs.get("height"),
                duration=video_kwargs.get("duration"),
                write_timeout=300.0,
                read_timeout=60.0,
            )
            record_telegram_upload("success", time.time() - t_upload_start)
        except BadRequest as e:
            if "Request Entity Too Large" in str(e):
                record_telegram_upload("failed_413", time.time() - t_upload_start)
            else:
                record_telegram_upload("error", time.time() - t_upload_start)
            return True, f"Guardado en {rel_path} (Telegram rechazó el envío: {e})"
        except Exception as e:
            record_telegram_upload("error", time.time() - t_upload_start)
            return True, f"Guardado en {rel_path} (falló envío a Telegram: {e})"

        logger.info("action_success chat_id=%s username=%s action=%s result=saved_and_sent file=%s", chat_id, username, action, video_path.name)
        return True, f"Guardado en {rel_path} y enviado a Telegram"


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle button callbacks."""
    if not await is_user_authorized(update.callback_query.message.chat_id):
        record_request("callback", "unauthorized")
        await update.callback_query.answer("No estás autorizado para usar este bot.")
        await update.callback_query.message.delete()
        return

    record_request("callback", "authorized")
    query = update.callback_query
    await query.answer()

    if await _handle_admin_callback(update, context):
        return

    if query.data in NETWORK_INFO_CALLBACKS:
        chat = update.effective_chat
        if chat is None:
            return
        chat_id = chat.id
        if query.data == "show_private_ip":
            text = format_private_ip_message(await get_private_ip())
        else:
            text = format_public_ip_message(await get_public_ipinfo())
        await context.bot.send_message(chat_id=chat_id, text=text)
        return
    
    if query.data == "cancel":
        context.user_data.pop('current_url', None)
        context.user_data.pop('batch_urls', None)
        context.user_data.pop('series_info', None)
        try:
            await query.edit_message_text("❌ Operación cancelada. No se realizó ninguna descarga.")
        except Exception:
            pass
        return

    if query.data.startswith("batch_"):
        batch_action = query.data.replace("batch_", "")
        urls = context.user_data.get('batch_urls')
        if not urls:
            await query.edit_message_text("❌ No hay lote de videos activo. Envía los enlaces nuevamente.")
            return

        chat_id = query.message.chat_id
        username = update.effective_user.username if update.effective_user else None
        logger.info(
            "batch_action_selected chat_id=%s username=%s action=%s count=%d",
            chat_id,
            username,
            batch_action,
            len(urls),
        )

        total = len(urls)
        message = await query.edit_message_text(f"📦 Iniciando lote de {total} videos...")

        successful = 0
        failed = 0
        results = []

        for idx, u in enumerate(urls, 1):
            prefix = f"[{idx}/{total}] "
            try:
                ok, res_msg = await _process_single_download(
                    context=context,
                    chat_id=chat_id,
                    username=username,
                    url=u,
                    action=batch_action,
                    status_message=message,
                    prefix=prefix,
                )
                if ok:
                    successful += 1
                    results.append(f" ├ <b>Video {idx}:</b> ✅ {html.escape(res_msg)}")
                else:
                    failed += 1
                    results.append(f" ├ <b>Video {idx}:</b> ❌ {html.escape(res_msg)}")
            except Exception as exc:
                failed += 1
                results.append(f" ├ <b>Video {idx}:</b> ❌ Error: {html.escape(str(exc))}")

        context.user_data.pop('batch_urls', None)

        date_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        status_text = "COMPLETADO" if failed == 0 else ("PARCIAL" if successful > 0 else "FALLIDO")
        if results:
            results[-1] = results[-1].replace(" ├ ", " └ ")

        tree_body = "\n".join(results)
        summary_html = (
            f"<b>🎬 Procesamiento de Lote — multimedia-downloader-bot</b>\n\n"
            f"<b>📊 Estado:</b> <code>{status_text} ({successful}/{total})</code>\n"
            f"<b>🕛 Fecha:</b> <code>{date_str}</code>\n\n"
            f"<b>📦 Resumen de Videos:</b>\n"
            f"<pre>\n{tree_body}\n</pre>"
        )

        try:
            await context.bot.send_message(chat_id=chat_id, text=summary_html, parse_mode="HTML")
            await message.delete()
        except Exception:
            await message.edit_text(summary_html, parse_mode="HTML")
        return

    url = context.user_data.get('current_url')
    if not url:
        await query.edit_message_text("❌ Lo siento, hubo un error. Por favor, envía el enlace nuevamente.")
        return

    chat_id = query.message.chat_id
    username = update.effective_user.username if update.effective_user else None
    action = query.data
    logger.info(
        "action_selected chat_id=%s username=%s action=%s url=%s",
        chat_id,
        username,
        action,
        _sanitize_url_for_log(url),
    )
    
    platform = detect_platform(url)
    t_download_start = time.time()
    record_download_start(platform)
    download_recorded = False

    message = await query.edit_message_text("⏳ Procesando el enlace...")
    
    try:
        if query.data == "save_all":
            series_info = context.user_data.get('series_info')
            if not series_info:
                if platform == "dramatip":
                    series_info = await asyncio.to_thread(get_dramatip_series_info, url)
                elif platform == "dramabox":
                    series_info = await asyncio.to_thread(get_dramabox_series_info, url)
                elif platform == "suikora":
                    series_info = await asyncio.to_thread(get_suikora_series_info, url)
                elif platform == "nekoanime":
                    series_info = await asyncio.to_thread(get_nekoanime_series_info, url)

            if not series_info:
                await message.edit_text("❌ No se pudo obtener la información de los episodios de la serie.")
                return

            total_eps = series_info.get("total_episodes", len(series_info.get("episodes", [])))
            series_title = series_info.get("title", "Serie")
            raw_slug = series_info.get("slug", "series")
            series_folder = "".join(c if (c.isalnum() or c in "-_") else "_" for c in raw_slug)
            platform_folder = get_platform_folder(platform)
            output_dir = SAVED_VIDEOS_DIR / platform_folder

            await message.edit_text(
                f"⏳ Iniciando descarga de serie: *{series_title}*\nTotal de episodios: {total_eps}...",
                parse_mode="Markdown",
            )

            last_update_time = [0.0]
            last_reported_ep = [-1]
            last_reported_pct = [-1]
            edit_lock = asyncio.Lock()

            async def series_progress_callback(info: dict) -> None:
                if edit_lock.locked():
                    return
                async with edit_lock:
                    ep = info.get("episode", 1)
                    total = info.get("total_episodes", total_eps)
                    pct = info.get("percent", 0)
                    completed = info.get("completed_count", 0)
                    now = time.time()

                    is_ep_change = (ep != last_reported_ep[0])
                    is_pct_step = (abs(pct - last_reported_pct[0]) >= 20 or pct in (0, 100))
                    is_time_step = (now - last_update_time[0] >= 2.5)

                    if not (is_time_step and (is_ep_change or is_pct_step)):
                        return

                    bar_length = 10
                    filled = int(pct / 100 * bar_length)
                    bar = "█" * filled + "░" * (bar_length - filled)

                    text = (
                        f"📺 *Descargando serie:* {series_title}\n\n"
                        f"📦 *Capítulo {ep}/{total}*: [{bar}] {pct}%\n"
                        f"✅ *Guardados hasta ahora:* {completed}/{total}\n"
                        f"📁 *Destino:* `/data/saved_videos/{platform_folder}/{series_folder}/Season 01/`"
                    )
                    try:
                        await message.edit_text(text, parse_mode="Markdown")
                        last_update_time[0] = time.time()
                        last_reported_ep[0] = ep
                        last_reported_pct[0] = pct
                    except BadRequest as exc:
                        if "Message is not modified" in str(exc):
                            last_update_time[0] = time.time()
                            last_reported_ep[0] = ep
                            last_reported_pct[0] = pct
                    except Exception:
                        pass

            def on_episode_done(ep: int, success: bool, duration: float, size_bytes: int, error_msg: str) -> None:
                record_episode_download(
                    platform=platform,
                    success=success,
                    duration=duration,
                    size_bytes=size_bytes,
                    error_msg=error_msg,
                )

            successful, total_count, paths = await download_series(
                series_info,
                output_dir,
                progress_callback=series_progress_callback,
                episode_done_callback=on_episode_done,
            )
            download_duration = time.time() - t_download_start

            record_series_result(
                platform=platform,
                success=(successful > 0),
                total_episodes=total_count,
                successful_episodes=successful,
                duration=download_duration,
            )
            download_recorded = True
            update_storage_metrics(output_dir)
            if successful > 0:
                await asyncio.to_thread(notify_jellyfin_library_refresh)
            try:
                await log_download_history(
                    chat_id=chat_id,
                    username=username,
                    url=url,
                    platform=platform,
                    action="save_all",
                    status="success" if successful > 0 else "failed",
                    result_file=f"{platform_folder}/{series_folder}/Season 01/ ({successful}/{total_count})",
                    error_message=None if successful > 0 else f"0/{total_count} episodios descargados",
                    duration_seconds=download_duration,
                )
            except Exception as hist_err:
                logger.warning("download_history_write_failed error=%s", hist_err)

            text = (
                f"✅ *¡Descarga de serie completada!*\n\n"
                f"📺 *Serie:* {series_title}\n"
                f"📦 *Capítulos guardados:* {successful}/{total_count}\n"
                f"💾 *Ubicación:* `/data/saved_videos/{platform_folder}/{series_folder}/Season 01/`"
            )
            await message.edit_text(text, parse_mode="Markdown")
            return

        ok, res_msg = await _process_single_download(
            context=context,
            chat_id=chat_id,
            username=username,
            url=url,
            action=action,
            status_message=message,
        )
        if not ok:
            download_recorded = True
            raise Exception(res_msg)

        try:
            await log_download_history(
                chat_id=chat_id,
                username=username,
                url=url,
                platform=platform,
                action=action,
                status="success",
                result_file=res_msg,
                duration_seconds=time.time() - t_download_start,
            )
        except Exception as hist_err:
            logger.warning("download_history_write_failed error=%s", hist_err)

        if action == "send":
            try:
                await message.delete()
            except Exception:
                pass
        elif action == "save":
            await message.edit_text(f"✅ Video guardado exitosamente:\n`{res_msg}`")
        else:  # save_and_send
            await message.edit_text(f"✅ Video procesado exitosamente:\n`{res_msg}`")
            
    except Exception as e:
        if not download_recorded:
            record_download_result(
                platform=platform,
                action=action,
                success=False,
                duration=time.time() - t_download_start,
                error_msg=str(e),
            )
        logger.warning(
            "action_failed chat_id=%s username=%s action=%s error=%s",
            query.message.chat_id,
            update.effective_user.username if update.effective_user else None,
            query.data,
            str(e),
        )
        try:
            await log_download_history(
                chat_id=chat_id,
                username=username,
                url=url,
                platform=platform,
                action=action,
                status="failed",
                error_message=str(e),
                duration_seconds=time.time() - t_download_start,
            )
        except Exception as hist_err:
            logger.warning("download_history_write_failed error=%s", hist_err)
        await message.edit_text(
            "❌ Lo siento, ocurrió un error al procesar el video. "
            "Por favor, verifica que el enlace sea válido."
        )

async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show recent download history in structured HTML tree format."""
    chat_id = update.effective_chat.id
    if not await is_user_authorized(chat_id):
        await log_unauthorized_attempt(
            chat_id,
            update.effective_user.username if update.effective_user else None,
            "/history",
        )
        await update.message.reply_text("🚫 No tienes permiso para usar este bot.")
        return

    admin = await is_super_admin(chat_id)
    limit = 10
    if context.args:
        try:
            limit = max(1, min(30, int(context.args[0])))
        except ValueError:
            limit = 10

    filter_chat_id = None if admin else chat_id
    stats = await get_download_history_stats(chat_id=filter_chat_id)
    rows = await get_download_history(limit=limit, chat_id=filter_chat_id)

    header = "<b>📜 Historial de Descargas — MediaBot</b>\n\n"
    meta = (
        f"<b>📊 Total:</b> <code>{stats['total']}</code> | "
        f"<b>✅ Exitosas:</b> <code>{stats['success']}</code> | "
        f"<b>❌ Fallidas:</b> <code>{stats['failed']}</code>\n"
        f"<b>🔎 Mostrando:</b> <code>últimas {len(rows)}</code>\n\n"
    )

    if not rows:
        await update.message.reply_text(
            header + meta + "<pre>Sin registros en el historial todavía.</pre>",
            parse_mode="HTML",
        )
        return

    lines = ["Registro reciente:"]
    for idx, r in enumerate(rows):
        icon = "✅" if r.status == "success" else "❌"
        ts = r.created_at.strftime("%Y-%m-%d %H:%M") if r.created_at else "-"
        user_label = f"@{r.username}" if r.username else str(r.chat_id)
        short_url = (r.url or "")[:65] + ("..." if len(r.url or "") > 65 else "")
        lines.append(f"{icon} [{ts}] {r.platform} ({r.action}) — {user_label}")
        if r.status == "success":
            detail = (r.result_file or "OK")[:75]
            lines.append(f" ├ URL: {short_url}")
            lines.append(f" └ Resultado: {detail}")
        else:
            err = (r.error_message or "Error")[:75]
            lines.append(f" ├ URL: {short_url}")
            lines.append(f" └ Error: {err}")

    tree_block = html.escape("\n".join(lines))
    msg = f"{header}{meta}<pre>{tree_block}</pre>"
    if len(msg) > 4090:
        msg = msg[:4050] + "\n...</pre>"
    await update.message.reply_text(msg, parse_mode="HTML")


async def shutdown(application: Application, api_runner=None) -> None:
    """Shutdown the bot and HTTP API gracefully."""
    logger.info("Shutting down...")
    try:
        await stop_api_server(api_runner)
    except Exception as e:
        logger.error(f"Error stopping HTTP API: {e}")
    try:
        if application.running:
            await application.updater.stop()
            await application.stop()
            await application.shutdown()
    except Exception as e:
        logger.error(f"Error during shutdown: {e}")

async def main() -> None:
    """Start the bot."""
    if not TOKEN:
        logger.error("No bot token provided!")
        return

    # Initialize the database
    await init_db()

    # Initialize authorized users metric
    try:
        users = await list_authorized_users()
        set_authorized_users_count(len(users))
    except Exception as exc:
        logger.debug("Could not initialize authorized users count metric: %s", exc)

    # Start Prometheus metrics exporter HTTP server
    metrics_port = int(os.getenv("METRICS_PORT", "9099"))
    metrics_host = os.getenv("METRICS_HOST", "0.0.0.0")
    start_metrics_server(port=metrics_port, host=metrics_host)
    try:
        update_storage_metrics(SAVED_VIDEOS_DIR)
    except Exception as exc:
        logger.debug("Initial storage scan failed: %s", exc)
        
    # Start authenticated HTTP download API (reuses bot's download engine & metrics)
    api_runner = None
    try:
        api_runner = await start_api_server(
            download_dir=DOWNLOAD_DIR,
            saved_videos_dir=SAVED_VIDEOS_DIR,
        )
    except Exception as exc:
        logger.error("Failed to start HTTP download API: %s", exc)

    # Initialize Application with extended timeouts for media uploads (up to 50MB)
    request_cfg = HTTPXRequest(
        connection_pool_size=8,
        connect_timeout=30.0,
        read_timeout=60.0,
        write_timeout=300.0,
        pool_timeout=30.0,
    )
    application = Application.builder().token(TOKEN).request(request_cfg).build()

    # Add handlers
    application.add_handler(CommandHandler("admin", admin_command))
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("history", history_command))
    application.add_handler(CommandHandler("events", events_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    application.add_handler(CallbackQueryHandler(button_callback))

    try:
        # Start the bot
        logger.info("Starting bot...")
        await application.initialize()
        await sync_bot_commands(application)
        await application.start()

        # Background task for uptime and storage metrics
        async def _uptime_loop():
            loop_count = 0
            while True:
                try:
                    update_uptime()
                    loop_count += 1
                    if loop_count % 4 == 0:  # Every ~60 seconds
                        update_storage_metrics(SAVED_VIDEOS_DIR)
                except Exception:
                    pass
                await asyncio.sleep(15)

        application.create_task(_uptime_loop())
        
        stop_signal = asyncio.Future()
        
        def signal_handler():
            """Handle stop signals."""
            logger.info("Stop signal received")
            if not stop_signal.done():
                stop_signal.set_result(None)

        # Set up signal handlers
        for sig in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(sig, signal_handler)
        
        # Start polling in background
        application.create_task(application.updater.start_polling(drop_pending_updates=True))
        await send_startup_notification(application)
        
        # Wait for stop signal
        try:
            await stop_signal
        finally:
            # Remove signal handlers and shutdown
            for sig in (signal.SIGINT, signal.SIGTERM):
                asyncio.get_running_loop().remove_signal_handler(sig)
            await shutdown(application, api_runner=api_runner)
            
    except Exception as e:
        logger.error(f"Error running bot: {e}")
        await shutdown(application, api_runner=api_runner)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user")
    except Exception as e:
        logger.error(f"Fatal error: {e}")