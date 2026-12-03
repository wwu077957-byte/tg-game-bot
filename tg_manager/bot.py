from __future__ import annotations

import asyncio
import io
import logging
import os
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from dotenv import load_dotenv
from telegram import (
    InputMediaPhoto,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MessageEntity,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telethon import TelegramClient, events, functions, types
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession

from .storage import Store
from .auto_reply import SCENE_LABELS, choose_scene, local_datetime, normalize_config, offline_reason, render_template, scene_labels
from .ai_reply import generate_contextual_reply
from .picker import build_account_picker, parse_picker_callback
from .countries import (
    PhoneInputError,
    all_countries,
    get_country,
    normalize_phone_for_country,
    search_countries,
)

load_dotenv()
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("tg_account_manager")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_ID_RAW = os.getenv("TELEGRAM_API_ID", "").strip()
API_HASH = os.getenv("TELEGRAM_API_HASH", "").strip()
DB_PATH = os.getenv("DATABASE_PATH", "data/tg_manager.sqlite3").strip()
SESSION_KEY = os.getenv("SESSION_ENCRYPTION_KEY", "").strip()
POLLING_ENABLED = os.getenv("POLLING_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-flash").strip() or "deepseek-flash"

if not BOT_TOKEN or not API_ID_RAW or not API_HASH or not SESSION_KEY:
    raise RuntimeError("Set BOT_TOKEN, TELEGRAM_API_ID, TELEGRAM_API_HASH and SESSION_ENCRYPTION_KEY in .env")
try:
    API_ID = int(API_ID_RAW)
except ValueError as exc:
    raise RuntimeError("TELEGRAM_API_ID must be an integer") from exc

store = Store(DB_PATH, SESSION_KEY)

# Conversation state, OTPs, and client objects are intentionally memory-only.
# OTPs and 2FA passwords are never written to SQLite or logs.
@dataclass
class Flow:
    state: str
    login_method: str | None = None
    client: TelegramClient | None = None
    phone: str | None = None
    phone_code_hash: str | None = None
    selected_country: str | None = None
    country_matches: list[str] = field(default_factory=list)
    country_page: int = 0
    current_code_type: Any = None
    next_code_type: Any = None
    resend_ready_at: float = 0.0
    resend_attempts: int = 0
    qr_login: Any = None
    task: asyncio.Task | None = None
    started_at: float = field(default_factory=time.monotonic)
    qr_refresh_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


@dataclass
class AutoFlow:
    state: str
    account_id: int
    scene: str | None = None
    started_at: float = field(default_factory=time.monotonic)


FLOW_TTL_SECONDS = 600
COUNTRY_PAGE_SIZE = 8


def flow_is_expired(flow: Flow) -> bool:
    return time.monotonic() - flow.started_at > FLOW_TTL_SECONDS


flows: dict[int, Flow] = {}
auto_flows: dict[int, AutoFlow] = {}
pending_human_challenges: dict[int, tuple[int, list[int], float, int, int]] = {}
monitors: dict[tuple[int, int], tuple[TelegramClient, asyncio.Task]] = {}
auto_reply_locks: dict[tuple[int, int], asyncio.Lock] = {}
auto_sending_peers: set[tuple[int, int]] = set()
private_message_notifications: set[tuple[int, int, int]] = set()
recent_device_alerts: dict[tuple[int, int], float] = {}
login_code_notifications: set[tuple[int, int, int]] = set()
account_health_task: asyncio.Task | None = None
NEW_DEVICE_FALLBACK_POLL_SECONDS = 60
LOGIN_CODE_RECENCY_SECONDS = 15 * 60
ACCOUNT_HEALTH_CHECK_INTERVAL_SECONDS = 24 * 60 * 60
ACCOUNT_HEALTH_CHECK_RPC_TIMEOUT_SECONDS = 8
ACCOUNT_HEALTH_CHECK_CONCURRENCY = 3
AUTO_NOTIFICATION_KEYS = ("notify_private_messages", "notify_auto_reply_sent", "notify_new_device", "notify_login_code")


def has_account_notifications(config: dict[str, Any] | None) -> bool:
    return bool(config and any(config.get(key, False) for key in AUTO_NOTIFICATION_KEYS))
last_qr_login_attempt: dict[int, float] = {}
LOGIN_COOLDOWN_SECONDS = max(30, int(os.getenv("LOGIN_COOLDOWN_SECONDS", "60")))
OFFICIAL_CHANNEL_ID = "@dro8r"
OFFICIAL_CHANNEL_URL = "https://t.me/dro8r"
CUSTOM_EMOJI_ENABLED = False
CUSTOM_EMOJI_IDS = {
    "🔔": "6039486778597970865",
    "✅": "5774022692642492953",
    "💬": "6030784887093464891",
    "🖥": "5942734685976138521",
    "⚙️": "5904258298764334001",
    "🔎": "6032850693348399258",
    "🔁": "6030657343744644592",
    "⬅️": "5960671702059848143",
    "❌": "6030757850274336631",
    "❓": "6030848053177486888",
    "🔒": "6037249452824072506",
    "🛡": "6030537007350944596",
    "👤": "6032994772321309200",
    "👥": "6032609071373226027",
    "🏠": "6042137469204303531",
    "🌐": "5776233299424843260",
    "🗂": "5766994197705921104",
}
CUSTOM_EMOJI_ALIASES = {
    "🤖": "💬",
    "📱": "👤",
    "📁": "🗂",
    "💻": "🖥",
    "🧾": "🗂",
    "🗑": "❌",
    "❔": "❓",
    "🔳": "🔒",
    "🔐": "🔒",
    "🔄": "🔁",
}
CUSTOM_EMOJI_BY_ID = {value: key for key, value in CUSTOM_EMOJI_IDS.items()}


def canonicalize_ui_icon(text: str) -> str:
    for original, replacement in sorted(CUSTOM_EMOJI_ALIASES.items(), key=lambda item: len(item[0]), reverse=True):
        if text == original or text.startswith(original + " "):
            return replacement + text[len(original):]
    return text


def _leading_icon(text: str) -> tuple[str, str, str] | None:
    for icon, emoji_id in sorted(CUSTOM_EMOJI_IDS.items(), key=lambda item: len(item[0]), reverse=True):
        if text == icon or text.startswith(icon + " "):
            return icon, emoji_id, text[len(icon):].lstrip()
    return None


def make_inline_button(text: str, **kwargs: Any) -> InlineKeyboardButton:
    text = canonicalize_ui_icon(text)
    icon = _leading_icon(text)
    if CUSTOM_EMOJI_ENABLED and icon and icon[2]:
        try:
            return InlineKeyboardButton(icon[2], icon_custom_emoji_id=icon[1], **kwargs)
        except TypeError:
            pass
    return InlineKeyboardButton(text, **kwargs)


def make_keyboard_button(text: str) -> KeyboardButton:
    text = canonicalize_ui_icon(text)
    icon = _leading_icon(text)
    if CUSTOM_EMOJI_ENABLED and icon and icon[2]:
        try:
            return KeyboardButton(icon[2], icon_custom_emoji_id=icon[1])
        except TypeError:
            pass
    return KeyboardButton(text)


def normalize_menu_text(text: str) -> str:
    """Match both Unicode-icon and custom-emoji reply-keyboard button text."""
    text = canonicalize_ui_icon((text or "").strip())
    if text.startswith("🔢 "):
        return text[len("🔢 "):].strip()
    icon = _leading_icon(text)
    return icon[2].strip() if icon else text


def fallback_reply_markup(markup: Any) -> Any:
    if isinstance(markup, InlineKeyboardMarkup):
        rows = []
        for row in markup.inline_keyboard:
            buttons = []
            for button in row:
                data = button.to_dict()
                emoji_id = data.pop("icon_custom_emoji_id", None)
                if emoji_id in CUSTOM_EMOJI_BY_ID:
                    data["text"] = CUSTOM_EMOJI_BY_ID[emoji_id] + " " + data.get("text", "")
                data.pop("api_kwargs", None)
                buttons.append(InlineKeyboardButton(**data))
            rows.append(buttons)
        return InlineKeyboardMarkup(rows)
    if isinstance(markup, ReplyKeyboardMarkup):
        rows = []
        for row in markup.keyboard:
            buttons = []
            for button in row:
                data = button.to_dict()
                emoji_id = data.pop("icon_custom_emoji_id", None)
                if emoji_id in CUSTOM_EMOJI_BY_ID:
                    data["text"] = CUSTOM_EMOJI_BY_ID[emoji_id] + " " + data.get("text", "")
                data.pop("api_kwargs", None)
                buttons.append(KeyboardButton(**data))
            rows.append(buttons)
        options = markup.to_dict()
        options.pop("keyboard", None)
        options.pop("api_kwargs", None)
        return ReplyKeyboardMarkup(rows, **options)
    return markup


def _custom_emoji_entities(text: str) -> list[MessageEntity] | None:
    icon = _leading_icon(text)
    if not icon:
        return None
    length = len(icon[0].encode("utf-16-le")) // 2
    return [MessageEntity(MessageEntity.CUSTOM_EMOJI, offset=0, length=length, custom_emoji_id=icon[1])]


def _custom_emoji_rejected(error: BadRequest) -> bool:
    message = str(error).casefold()
    return "custom emoji" in message or "custom_emoji" in message


async def reply_ui_text(message: Any, text: str, **kwargs: Any) -> Any:
    global CUSTOM_EMOJI_ENABLED
    text = canonicalize_ui_icon(text)
    original_entities = kwargs.get("entities")
    original_markup = kwargs.get("reply_markup")
    if CUSTOM_EMOJI_ENABLED and isinstance(text, str) and not kwargs.get("parse_mode"):
        emoji_entities = _custom_emoji_entities(text)
        if emoji_entities:
            kwargs["entities"] = list(original_entities or []) + emoji_entities
    try:
        return await message.reply_text(text, **kwargs)
    except BadRequest as exc:
        if not CUSTOM_EMOJI_ENABLED or not _custom_emoji_rejected(exc):
            raise
        CUSTOM_EMOJI_ENABLED = False
        if original_entities is None:
            kwargs.pop("entities", None)
        else:
            kwargs["entities"] = original_entities
        if original_markup is not None:
            kwargs["reply_markup"] = fallback_reply_markup(original_markup)
        return await message.reply_text(text, **kwargs)


async def send_ui_message(bot: Any, **kwargs: Any) -> Any:
    global CUSTOM_EMOJI_ENABLED
    text = kwargs.get("text")
    if isinstance(text, str):
        text = canonicalize_ui_icon(text)
        kwargs["text"] = text
    original_entities = kwargs.get("entities")
    original_markup = kwargs.get("reply_markup")
    if CUSTOM_EMOJI_ENABLED and isinstance(text, str) and not kwargs.get("parse_mode"):
        emoji_entities = _custom_emoji_entities(text)
        if emoji_entities:
            kwargs["entities"] = list(original_entities or []) + emoji_entities
    try:
        return await bot.send_message(**kwargs)
    except BadRequest as exc:
        if not CUSTOM_EMOJI_ENABLED or not _custom_emoji_rejected(exc):
            raise
        CUSTOM_EMOJI_ENABLED = False
        if original_entities is None:
            kwargs.pop("entities", None)
        else:
            kwargs["entities"] = original_entities
        if original_markup is not None:
            kwargs["reply_markup"] = fallback_reply_markup(original_markup)
        return await bot.send_message(**kwargs)


async def verify_custom_emoji_support(application: Application) -> bool:
    global CUSTOM_EMOJI_ENABLED
    # The bot is public; never send a startup probe to an arbitrary user's chat.
    CUSTOM_EMOJI_ENABLED = False
    return False


def ui_text(language: str, chinese: str, english: str) -> str:
    """Choose UI copy without changing stored language or user-authored content."""
    return english if language == "en" else chinese


def qr_refresh_keyboard(language: str) -> InlineKeyboardMarkup:
    label = ui_text(language, "🔁 刷新二维码", "🔁 Refresh QR code")
    return InlineKeyboardMarkup([[make_inline_button(label, callback_data="qr:refresh")]])


def qr_login_caption(language: str) -> str:
    return ui_text(
        language,
        "用你本人已登录的 Telegram 官方客户端扫描此二维码。二维码等同登录授权，请勿转发或截图分享。如账号启用 2FA，扫描后会在此私聊要求输入密码。\n二维码过期？点击下方“刷新二维码”。",
        "Scan this QR code with the official Telegram client where you are logged in. The QR code is equivalent to login authorization; do not forward or share screenshots. If the account has 2FA enabled, you will be asked for the password in this private chat after scanning.\nExpired? Tap “Refresh QR code” below.",
    )


def qr_code_buffer(url: str) -> io.BytesIO:
    import qrcode

    image = qrcode.make(url)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer


def menu_for(language: str) -> ReplyKeyboardMarkup:
    if language == "en":
        rows = [
            ["👤 My accounts"],
            ["🔒 QR login", "📱 Phone code login"],
            ["🔢 Login codes"],
            ["🗂 Groups", "🖥 Devices"],
            ["🛡 2FA status", "🔐 Account status"],
            ["🔎 Search"],
            ["💬 Auto-reply", "🔔 Safety alerts"],
            ["🗂 Activity", "❌ Trash"],
            [ui_text(language, '🌐 语言 / Language', '🌐 Language'), "❓ Help"],
        ]
        placeholder = "Choose a feature or send a command"
    else:
        rows = [
            ["👤 账号列表"],
            ["🔒 QR 登录", "📱 手机号验证码"],
            ["🔢 获取验证码"],
            ["🗂 账号分组", "🖥 设备会话"],
            ["🛡 2FA 状态", "🔐 状态总览"],
            ["🔎 搜索账号"],
            [ui_text(language, '💬 自动回复', '💬 Auto-reply'), ui_text(language, '🔔 通知与健康', '🔔 Safety alerts & health')],
            [ui_text(language, '🗂 操作记录', '🗂 Activity'), ui_text(language, '❌ 回收站', '❌ Trash')],
            [ui_text(language, '🌐 语言 / Language', '🌐 Language'), "❓ 帮助"],
        ]
        placeholder = "选择功能或发送命令"
    keyboard = [[make_keyboard_button(label) for label in row] for row in rows]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, input_field_placeholder=placeholder)


MENU = menu_for("zh")


def menu_for_user(user_id: int) -> ReplyKeyboardMarkup:
    return menu_for(store.get_language(user_id))


def country_start_keyboard(language: str) -> InlineKeyboardMarkup:
    labels = [
        (("美国", "United States"), "+1", "US"),
        (("加拿大", "Canada"), "+1", "CA"),
        (("中国", "China"), "+86", "CN"),
        (("英国", "United Kingdom"), "+44", "GB"),
    ]
    rows = []
    for index in range(0, len(labels), 2):
        rows.append([
            make_inline_button(
                f"{names[0] if language == 'zh' else names[1]} {calling_code}",
                callback_data=f"ctry:select:{region}",
            )
            for names, calling_code, region in labels[index : index + 2]
        ])
    rows.append([
        make_inline_button(
            ui_text(language, "🔎 搜索国家/地区", "🔎 Search countries/regions"),
            callback_data="ctry:search",
        )
    ])
    rows.append([
        make_inline_button(
            ui_text(language, "🌍 浏览全部国家/地区", "🌍 Browse all countries/regions"),
            callback_data="ctry:all:0",
        )
    ])
    return InlineKeyboardMarkup(rows)


def country_results_keyboard(regions: list[str], page: int, language: str) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(regions) + COUNTRY_PAGE_SIZE - 1) // COUNTRY_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    rows = []
    for region in regions[page * COUNTRY_PAGE_SIZE : (page + 1) * COUNTRY_PAGE_SIZE]:
        country = get_country(region)
        if country:
            name = country.name if language == "zh" else country.english_name
            rows.append([
                make_inline_button(
                    f"{name} {country.calling_code}",
                    callback_data=f"ctry:select:{country.region}",
                )
            ])
    navigation = []
    if page > 0:
        navigation.append(make_inline_button("‹ 上一页" if language == "zh" else "‹ Previous", callback_data=f"ctry:page:{page - 1}"))
    if page + 1 < total_pages:
        navigation.append(make_inline_button("下一页 ›" if language == "zh" else "Next ›", callback_data=f"ctry:page:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([
        make_inline_button(
            "🔎 重新搜索" if language == "zh" else "🔎 Search again",
            callback_data="ctry:search",
        )
    ])
    return InlineKeyboardMarkup(rows)


def code_delivery_guidance(code_type: Any, language: str) -> str:
    if isinstance(code_type, types.auth.SentCodeTypeApp):
        return ui_text(language, "投递方式：Telegram 官方服务消息。请在该账号其他已登录设备上查看与 777000 的对话。", "Delivery: Telegram service message. Check the chat with 777000 on another device already logged into this account.")
    if isinstance(code_type, types.auth.SentCodeTypeSms):
        return ui_text(language, "投递方式：短信。请检查此号码对应的 SIM 卡、拦截箱及双卡收件卡槽。", "Delivery: SMS. Check the SIM for this number, blocked messages, and the correct SIM slot on dual-SIM phones.")
    if isinstance(code_type, types.auth.SentCodeTypeCall):
        return ui_text(language, "投递方式：语音电话。请接听来电并按语音提示记录验证码。", "Delivery: phone call. Answer the call and note the code as instructed.")
    if isinstance(code_type, types.auth.SentCodeTypeFlashCall):
        pattern = getattr(code_type, "pattern", "")
        extra = f" Telegram 返回的来电匹配规则：{pattern}。" if pattern and language == "zh" else (f" Telegram's caller-ID pattern: {pattern}." if pattern else "")
        return ("投递方式：闪呼，电话可能响一声后挂断；按 Telegram 要求核对来电号码。" if language == "zh" else "Delivery: flash call, which may ring once and end; follow Telegram's caller-ID instructions.") + extra
    if isinstance(code_type, types.auth.SentCodeTypeMissedCall):
        return ui_text(language, "投递方式：未接来电。查看来电记录，并按 Telegram 要求使用号码末尾数字。", "Delivery: missed call. Check call history and use the ending digits as Telegram instructs.")
    if isinstance(code_type, types.auth.SentCodeTypeEmailCode):
        pattern = getattr(code_type, "email_pattern", "")
        return ui_text(language, f"投递方式：邮箱。Telegram 显示的地址：{pattern}。" if pattern else "投递方式：邮箱。请检查 Telegram 账号绑定的登录邮箱。", f"Delivery: email. Telegram shows: {pattern}." if pattern else "Delivery: email. Check the login email linked to this Telegram account.")
    if isinstance(code_type, types.auth.SentCodeTypeSmsWord):
        return ui_text(language, "投递方式：短信单词码；请原样输入短信中的单词。", "Delivery: SMS word code; enter the word exactly as received.")
    if isinstance(code_type, types.auth.SentCodeTypeSmsPhrase):
        return ui_text(language, "投递方式：短信短语码；请原样输入短信中的完整短语。", "Delivery: SMS phrase code; enter the full phrase exactly as received.")
    if isinstance(code_type, types.auth.SentCodeTypeFragmentSms):
        return ui_text(language, "投递方式：Telegram 指向 Fragment。本 Bot 不会访问外部钱包/网站；请按官方客户端提示继续，或改用二维码登录。", "Delivery: Telegram points to Fragment. This bot will not access external wallets or websites; continue in Telegram's official client or use QR login.")
    if isinstance(code_type, types.auth.SentCodeTypeFirebaseSms):
        return ui_text(language, "投递方式：Telegram 官方移动端 Firebase 验证，需要官方应用设备证明，Bot 无法代办。仅当 Telegram 提供下一通道时才可等待后手动重发，否则请用官方客户端或二维码登录。", "Delivery: Telegram's mobile Firebase verification requires official-app device attestation, which this bot cannot provide. Resend manually only if Telegram supplies a next delivery method; otherwise use the official client or QR login.")
    if isinstance(code_type, types.auth.SentCodeTypeSetUpEmailRequired):
        return ui_text(language, "Telegram 要求先设置或验证登录邮箱；请在官方客户端完成后再重新开始。", "Telegram requires a login email to be set up or verified first; complete that in the official client before restarting.")
    return ui_text(language, "Telegram 返回了此 Bot 不支持的投递方式；请在官方客户端继续，或改用二维码登录。", "Telegram returned a delivery method this bot does not support; continue in the official client or use QR login.")


def code_type_label(code_type: Any, language: str) -> str:
    labels = {
        "CodeTypeSms": ("短信", "SMS"),
        "CodeTypeCall": ("语音电话", "phone call"),
        "CodeTypeFlashCall": ("闪呼", "flash call"),
        "CodeTypeMissedCall": ("未接来电", "missed call"),
        "CodeTypeFragmentSms": ("Fragment", "Fragment"),
    }
    pair = labels.get(type(code_type).__name__)
    return (pair[0] if language == "zh" else pair[1]) if pair else f"Telegram {type(code_type).__name__}"


def phone_input_error_text(error: PhoneInputError, language: str) -> str:
    if language == "zh":
        return str(error)
    message = str(error)
    if "分机号" in message:
        return "Send the mobile number only; extensions are not supported."
    if "更像是" in message:
        return "This number appears to belong to a different country/region. Check the number or select the correct region."
    if "有效号码范围" in message:
        return "This number is not in a recognized valid range for the selected country/region. Check it or select another region."
    if "长度或结构" in message:
        return "The number length or structure does not match the selected country/region. Check it or select another region."
    if "只能包含数字" in message:
        return "Use digits and ordinary phone separators only; an international number may start with +."
    if "无法按所选" in message:
        return "The number could not be parsed for the selected country/region. Check it or select another region."
    return "The selected country/region is not supported. Select another region."


def is_private(update: Update) -> bool:
    return bool(update.effective_chat and update.effective_chat.type == "private" and update.effective_user)


async def ignore_non_private_chat(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    """Stop every group/supergroup/channel update before any handler can reply."""
    chat = update.effective_chat
    if chat and chat.type != "private":
        raise ApplicationHandlerStop


def is_channel_member(member: Any) -> bool:
    status = getattr(member, "status", None)
    return status in {"member", "administrator", "creator"} or (
        status == "restricted" and bool(getattr(member, "is_member", False))
    )


def human_challenge(user_id: int, language: str) -> tuple[str, InlineKeyboardMarkup]:
    current = pending_human_challenges.get(user_id)
    if not current or current[2] <= time.monotonic():
        left, right = random.randint(2, 9), random.randint(1, 9)
        answer = left + right
        choices = {answer}
        while len(choices) < 4:
            choices.add(random.randint(2, 18))
        options = list(choices)
        random.shuffle(options)
        pending_human_challenges[user_id] = (answer, options, time.monotonic() + 600, left, right)
        current = pending_human_challenges[user_id]
    left, right = current[3], current[4]
    question = f"一次性人机验证：{left} + {right} 等于多少？" if language == "zh" else f"One-time human check: what is {left} + {right}?"
    keyboard = InlineKeyboardMarkup([
        [make_inline_button(str(value), callback_data=f"human:{value}") for value in current[1][:2]],
        [make_inline_button(str(value), callback_data=f"human:{value}") for value in current[1][2:]],
    ])
    return question, keyboard


async def human_captcha_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_private(update):
        return
    if store.is_human_verified(user.id):
        await query.answer(ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '已验证 / Already verified', 'Already verified'))
        return
    challenge = pending_human_challenges.get(user.id)
    try:
        selected = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        selected = -1
    if not challenge or challenge[2] <= time.monotonic():
        pending_human_challenges.pop(user.id, None)
        await query.answer(ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '验证已过期，请重新验证。 / Check expired.', 'Verification expired. Please verify again.'), show_alert=True)
        if query.message:
            prompt, keyboard = human_challenge(user.id, store.get_language(user.id))
            await reply_ui_text(query.message, prompt, reply_markup=keyboard)
        return
    if selected != challenge[0] or selected not in challenge[1]:
        pending_human_challenges.pop(user.id, None)
        await query.answer(ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '答案不正确，再试一次。 / Try again.', 'Incorrect answer. Try again.'), show_alert=True)
        if query.message:
            prompt, keyboard = human_challenge(user.id, store.get_language(user.id))
            await reply_ui_text(query.message, prompt, reply_markup=keyboard)
        return
    store.mark_human_verified(user.id)
    pending_human_challenges.pop(user.id, None)
    await query.answer(ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '验证通过 / Verified', 'Verified'))
    if await require_private(update, context.bot) and query.message:
        language = store.get_language(user.id)
        confirmation = "人机验证和频道验证都已通过，可以开始使用。" if language == "zh" else "Human and channel checks passed. You can now use the bot."
        await reply_ui_text(query.message, confirmation, reply_markup=menu_for(language))


def language_keyboard(current: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            make_inline_button("🌐 中文 ✓" if current == "zh" else "🌐 中文", callback_data="lang:zh"),
            make_inline_button("🌐 English ✓" if current == "en" else "🌐 English", callback_data="lang:en"),
        ]]
    )


async def language_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    current = store.get_language(owner_id(update))
    prompt = "选择机器人语言：" if current == "zh" else "Choose the bot language:"
    await reply_ui_text(update.effective_message, prompt, reply_markup=language_keyboard(current))


async def language_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_private(update):
        return
    if not await require_private(update, context.bot):
        await query.answer()
        return
    language = (query.data or "").split(":", 1)[-1]
    if language not in {"zh", "en"}:
        await query.answer("Invalid language", show_alert=True)
        return
    store.set_language(user.id, language)
    await query.answer(ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '已切换 / Updated', 'Updated'))
    if query.message:
        await query.message.edit_text("语言已切换为中文。" if language == "zh" else "Language changed to English.")
        await reply_ui_text(query.message,
            "语言已切换为中文。" if language == "zh" else "Language changed to English.",
            reply_markup=menu_for(language),
        )


async def channel_check_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_private(update):
        return
    if not await require_private(update, context.bot):
        await query.answer()
        return
    language = store.get_language(user.id)
    await query.answer(ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '验证通过 / Verified', 'Verified'))
    if query.message:
        await reply_ui_text(query.message,
            "已验证加入官方频道，现在可以使用机器人了。" if language == "zh"
            else "Membership verified. You can now use the bot.",
            reply_markup=menu_for(language),
        )


def consume_qr_login_cooldown(user_id: int) -> int:
    now = time.monotonic()
    remaining = LOGIN_COOLDOWN_SECONDS - (now - last_qr_login_attempt.get(user_id, 0.0))
    if remaining > 0:
        return int(remaining) + 1
    last_qr_login_attempt[user_id] = now
    return 0


async def require_private(update: Update, bot: Any) -> bool:
    user = update.effective_user
    if not user:
        return False
    if not is_private(update):
        return False
    if not store.is_human_verified(user.id):
        question, keyboard = human_challenge(user.id, store.get_language(user.id))
        if update.effective_message:
            await reply_ui_text(update.effective_message, question, reply_markup=keyboard)
        return False
    try:
        member = await bot.get_chat_member(OFFICIAL_CHANNEL_ID, user.id)
    except Exception as exc:
        log.info("Channel membership check unavailable (%s)", type(exc).__name__)
        message = "暂时无法核验频道成员，请稍后重试。" if store.get_language(user.id) == "zh" else "Membership check is temporarily unavailable. Please try again shortly."
    else:
        if is_channel_member(member):
            return True
        message = "使用前请先加入官方频道。" if store.get_language(user.id) == "zh" else "Join the official channel before using the bot."
    if update.effective_message:
        await reply_ui_text(update.effective_message,
            message,
            reply_markup=InlineKeyboardMarkup([[
                make_inline_button("🔒 加入官方频道 / Join", url=OFFICIAL_CHANNEL_URL),
                make_inline_button("✅ 我已加入，重新检查 / Check", callback_data="channel:check"),
            ]]),
        )
    return False


async def require_callback_access(update: Update, query: Any, bot: Any) -> bool:
    user = update.effective_user
    if not user or not is_private(update):
        return False
    if not await require_private(update, bot):
        await query.answer()
        return False
    return True


def owner_id(update: Update) -> int:
    assert update.effective_user is not None
    return update.effective_user.id


async def delete_user_input(update: Update) -> bool:
    message = update.effective_message
    if not message:
        return False
    try:
        await message.delete()
        return True
    except Exception:
        return False


async def send_secret_handling_note(update: Update, removed: bool) -> None:
    if not removed and update.effective_message:
        await reply_ui_text(update.effective_message,
            ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '我没有把这段验证码/密码写入账号数据库或日志；Telegram 未允许机器人删除该消息。请你手动删除刚才的消息。', 'I did not write this verification code or password to the account database or logs; Telegram did not allow the bot to delete this message. Please delete the message manually.')
        )


async def cleanup_flow(user_id: int) -> None:
    flow = flows.pop(user_id, None)
    if not flow:
        return
    if flow.task and flow.task is not asyncio.current_task() and not flow.task.done():
        flow.task.cancel()
    if flow.client:
        try:
            await flow.client.disconnect()
        except Exception:
            pass


def format_account(row: dict[str, Any], language: str = "zh") -> str:
    phone = Store.mask_phone(row["phone"])
    label = (row.get("label") or "").strip()
    group = row.get("group_name")
    bits = [f"#{row['id']} · {phone}"]
    if label:
        bits.append(label)
    if group:
        bits.append(ui_text(language, f"分组：{group}", f"Group: {group}"))
    return " — ".join(bits)


def utf16_code_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def profile_text_link(text: str, start: int, end: int, telegram_id: int) -> MessageEntity:
    return MessageEntity(
        MessageEntity.TEXT_LINK,
        offset=utf16_code_units(text[:start]),
        length=utf16_code_units(text[start:end]),
        url=f"tg://user?id={int(telegram_id)}",
    )


def build_account_list(
    rows: list[dict[str, Any]], identities: list[dict[str, Any] | None], language: str
) -> tuple[str, list[MessageEntity], InlineKeyboardMarkup]:
    heading = ui_text(language, "👤 你的账号（仅你可见）", "👤 Your accounts (visible only to you)")
    hint = ui_text(
        language,
        "点击 Telegram 显示名打开资料；按钮可查看 username 和数字 ID。",
        "Tap a Telegram display name to open the profile; use its button to view username and numeric ID.",
    )
    text = heading + "\n" + hint + "\n\n"
    entities: list[MessageEntity] = []
    keyboard: list[list[InlineKeyboardButton]] = []
    for index, row in enumerate(rows):
        identity = identities[index] if index < len(identities) else None
        profile_id = identity.get("id") if identity else None
        display_name = " ".join(str(identity.get("display_name") or "").split()) if identity else ""
        if not display_name:
            display_name = " ".join(str(row.get("label") or "").split())
        if not display_name:
            display_name = ui_text(language, "名称不可用", "Name unavailable")
        if index:
            text += "\n"
        prefix = f"#{row['id']} · {Store.mask_phone(row['phone'])} · "
        name_start = len(text) + len(prefix)
        text += prefix + display_name
        if profile_id:
            entities.append(profile_text_link(text, name_start, len(text), int(profile_id)))
        button_label = ui_text(language, f"👤 查看用户名和 ID · #{row['id']}", f"👤 Username & ID · #{row['id']}")
        keyboard.append([make_inline_button(button_label, callback_data=f"acctinfo:{int(row['id'])}")])
    return text, entities, InlineKeyboardMarkup(keyboard)


async def read_account_identity(owner_id: int, account_id: int) -> dict[str, Any] | None:
    session = store.get_session(owner_id, account_id)
    if not session:
        log.info("No stored Telegram session is available for profile lookup of account %s", account_id)
        return None
    client = TelegramClient(StringSession(session), API_ID, API_HASH)
    stage = "connect"
    try:
        await asyncio.wait_for(client.connect(), timeout=8)
        stage = "get_me"
        me = await asyncio.wait_for(client.get_me(), timeout=8)
        if not me:
            log.info("Telegram profile lookup found no authorized user for account %s", account_id)
            return None
        name = " ".join(part for part in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if part)
        return {
            "id": int(me.id),
            "username": getattr(me, "username", None),
            "display_name": " ".join(name.split()),
        }
    except Exception as exc:
        log.info(
            "Telegram profile lookup failed for account %s at %s (%s)",
            account_id,
            stage,
            type(exc).__name__,
        )
        return None
    finally:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=5)
        except Exception:
            pass


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    name = update.effective_user.first_name if update.effective_user else "朋友"
    language = store.get_language(owner_id(update))
    if language == "en":
        greeting = (
            f"🔐 TGVault account manager\nHi, {name}. You can only see and manage accounts you added.\n\n"
            "Choose phone verification-code login where Telegram permits (/add), or QR login (/qr). Before either method, the bot explains the risks and asks for your consent. Verification codes and 2FA passwords are not saved.\n"
            "Use the menu below, or send /help."
        )
    else:
        greeting = (
            ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '🔐 多情Yon账号管理\n你好，{0}。每位使用者只能看到和操作自己添加的账号。\n\n可使用 /add 通过手机号验证码登录（Telegram 允许时），或用 /qr 扫描二维码登录。每种方式都会先说明托管风险并请求你的明确同意；验证码和 2FA 密码不会写入数据库或日志。\n选择下方菜单，或发送 /help 查看命令。', '🔐 TGVault account manager\nHi, {0}. Each user can only see and manage accounts they added.\n\nChoose phone verification-code login where Telegram permits (/add), or QR login (/qr). Both methods explain the custody risks and ask for your explicit consent first; verification codes and 2FA passwords are not stored.\nChoose an option below, or send /help to view commands.').format(name)
        )
    await reply_ui_text(update.effective_message,
        greeting,
        reply_markup=menu_for_user(owner_id(update)),
    )


async def accounts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    rows = store.list_accounts(owner_id(update))
    language = store.get_language(owner_id(update))
    if not rows:
        await reply_ui_text(update.effective_message, ui_text(language, '目前没有已添加的账号。使用 /add 通过手机号验证码登录，或 /qr 扫描二维码添加本人账号。', 'You have no accounts yet. Use /add for phone-code login or /qr to add your own account by scanning a QR code.'), reply_markup=menu_for_user(owner_id(update)))
        return
    user_id = owner_id(update)
    semaphore = asyncio.Semaphore(3)

    async def bounded_lookup(row: dict[str, Any]) -> dict[str, Any] | None:
        async with semaphore:
            return await read_account_identity(user_id, int(row["id"]))

    identities = await asyncio.gather(*(bounded_lookup(row) for row in rows))
    text, entities, keyboard = build_account_list(rows, identities, language)
    await reply_ui_text(
        update.effective_message,
        text,
        entities=entities,
        reply_markup=keyboard,
    )
    await reply_ui_text(
        update.effective_message,
        ui_text(language, "继续使用下方菜单。", "Continue with the menu below."),
        reply_markup=menu_for_user(user_id),
    )
    store.audit(owner_id(update), "accounts_viewed", None, "account list")


async def account_info_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not await require_callback_access(update, query, context.bot):
        return
    try:
        account_id = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer(ui_text(store.get_language(user.id), "无效的账号。", "Invalid account."), show_alert=True)
        return
    if not store.get_account(user.id, account_id):
        await query.answer(ui_text(store.get_language(user.id), "找不到此账号。", "Account not found."), show_alert=True)
        return
    await query.answer()
    if not query.message:
        return
    language = store.get_language(user.id)
    identity = await read_account_identity(user.id, account_id)
    if not identity:
        message = ui_text(
            language,
            f"无法读取账号 #{account_id} 的 Telegram 资料。账号记录和会话未作修改，请稍后重试。",
            f"Could not read the Telegram profile for account #{account_id}. The account record and session were not changed; please try again later.",
        )
        await reply_ui_text(query.message, message)
        return
    name = " ".join(str(identity.get("display_name") or "").split()) or ui_text(language, "名称不可用", "Name unavailable")
    username = f"@{identity['username']}" if identity.get("username") else ui_text(language, "未设置", "Not set")
    if language == "zh":
        name_label = "显示名："
        text = f"👤 账号 #{account_id}\n{name_label}{name}\nUsername：{username}\n数字 ID：{identity['id']}"
    else:
        name_label = "Display name: "
        text = f"👤 Account #{account_id}\n{name_label}{name}\nUsername: {username}\nNumeric ID: {identity['id']}"
    start = text.index(name_label) + len(name_label)
    entities = [profile_text_link(text, start, start + len(name), int(identity["id"]))]
    await reply_ui_text(query.message, text, entities=entities)
    store.audit(user.id, "account_profile_viewed", account_id, "username and Telegram ID")


async def add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user_id = owner_id(update)
    await cleanup_flow(user_id)
    flows[user_id] = Flow(state="consent", login_method="phone")
    language = store.get_language(user_id)
    await reply_ui_text(
        update.effective_message,
        ui_text(
            language,
            "手机号验证码登录前的重要说明：Bot 和服务器运营者能够访问可用的 Telegram 登录会话，并可借此访问该账号允许的 Telegram 功能。会话虽加密存储，但这不是端到端加密；请只在你信任运营者和服务器时继续，并且只登录你本人拥有的账号。\n\n如理解并同意，请发送 /consent；否则发送 /cancel。",
            "Important notice before phone-code login: the bot and server operator can access available Telegram login sessions and may use them to access the Telegram functions permitted for that account. Although the session is encrypted at rest, this is not end-to-end encryption. Continue only if you trust the operator and server, and log in only to an account you own.\n\nIf you understand and agree, send /consent; otherwise send /cancel.",
        ),
    )


async def qr_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user_id = owner_id(update)
    flow = flows.get(user_id)
    if not flow or flow.state != "qr_authorized" or flow.login_method != "qr":
        await cleanup_flow(user_id)
        flows[user_id] = Flow(state="consent", login_method="qr")
        await reply_ui_text(update.effective_message,
            ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '二维码登录前的重要说明：Bot 和服务器运营者能够访问可用的 Telegram 登录会话，并可借此访问该账号允许的 Telegram 功能。会话虽加密存储，但这不是端到端加密；请只在你信任运营者和服务器时继续，并且只登录你本人拥有的账号。\n\n如理解并同意，请发送 /consent；否则发送 /cancel。', 'Important notice before QR login: The bot and server operator can access available Telegram login sessions and may use them to access the Telegram functions permitted for that account. Although the session is stored encrypted, this is not end-to-end encryption; continue only if you trust the operator and server, and log in only to an account you own.\n\nIf you understand and agree, send /consent; otherwise send /cancel.')
        )
        return
    wait_seconds = consume_qr_login_cooldown(user_id)
    if wait_seconds:
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '为避免触发 Telegram 登录限制，请约 {0} 秒后再发起登录。', 'To avoid triggering Telegram login limits, please wait about {0} seconds before starting login again.').format(wait_seconds))
        await cleanup_flow(user_id)
        return
    wait_seconds = store.begin_auth_attempt(user_id, "code", account_phone="qr")
    if wait_seconds:
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", 'Telegram 要求二维码登录冷却，请再等约 {0} 秒。', 'Telegram requires a cooldown for QR login; please wait about {0} more seconds.').format(wait_seconds))
        await cleanup_flow(user_id)
        return
    await cleanup_flow(user_id)
    client = TelegramClient(StringSession(), API_ID, API_HASH)
    try:
        await client.connect()
        qr = await client.qr_login()
        flow = Flow(state="qr_wait", client=client, qr_login=qr)
        flows[user_id] = flow
        flow.task = asyncio.create_task(wait_for_qr(user_id, flow, context.application))
        language = store.get_language(user_id)
        await update.effective_message.reply_photo(
            photo=qr_code_buffer(qr.url),
            caption=qr_login_caption(language),
            reply_markup=qr_refresh_keyboard(language),
        )
        store.audit(user_id, "qr_login_started", None, "QR flow started")
    except FloodWaitError as exc:
        store.defer_auth_attempt(user_id, "code", exc.seconds, account_phone="qr")
        await cleanup_flow(user_id)
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", 'Telegram 要求等待 {0} 秒；已记录等待时间，不会提前重试。', 'Telegram requires waiting {0} seconds; the wait time has been recorded and there will be no early retry.').format(exc.seconds))
    except Exception:
        await cleanup_flow(user_id)
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '无法启动二维码登录，请稍后重试。', 'Unable to start QR login. Please try again later.'))


async def country_picker_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    if not await require_callback_access(update, query, context.bot):
        return

    user_id = user.id
    language = store.get_language(user_id)
    flow = flows.get(user_id)
    data = query.data or ""
    if not flow or flow.login_method != "phone":
        await query.answer(ui_text(language, "手机号登录流程已过期，请发送 /add。", "Phone login has expired. Send /add to restart."), show_alert=True)
        return
    if flow_is_expired(flow):
        await cleanup_flow(user_id)
        await query.answer(ui_text(language, "登录流程已过期，请重新发送 /add。", "The login flow expired. Send /add to restart."), show_alert=True)
        return

    if data == "ctry:change":
        if flow.state != "phone":
            await query.answer(ui_text(language, "当前不能更换国家/地区。", "You cannot change the country/region at this step."), show_alert=True)
            return
        flow.state = "country"
        flow.selected_country = None
        flow.country_matches = ["US", "CA", "CN", "GB"]
        flow.country_page = 0
        await query.answer()
        if query.message:
            await query.edit_message_text(
                ui_text(language, "重新选择号码所属国家/地区：", "Select the country/region for the number again:"),
                reply_markup=country_start_keyboard(language),
            )
        return
    if flow.state not in {"country", "country_results"}:
        await query.answer(ui_text(language, "国家选择已过期，请重新发送 /add。", "Country selection expired. Send /add to restart."), show_alert=True)
        return
    if data == "ctry:search":
        flow.state = "country_search"
        await query.answer()
        if query.message:
            await query.edit_message_text(ui_text(language, "请发送国家/地区名称（中文或英文）或国际区号，例如 +1。", "Send a country/region name or calling code, for example +1."))
        return
    if data == "ctry:all:0":
        flow.country_matches = [country.region for country in all_countries()]
        flow.country_page = 0
        flow.state = "country_results"
    elif data.startswith("ctry:page:"):
        try:
            page = int(data.rsplit(":", 1)[1])
        except ValueError:
            await query.answer(ui_text(language, "页面无效。", "Invalid page."), show_alert=True)
            return
        pages = max(1, (len(flow.country_matches) + COUNTRY_PAGE_SIZE - 1) // COUNTRY_PAGE_SIZE)
        if page < 0 or page >= pages:
            await query.answer(ui_text(language, "页面已过期，请重新搜索。", "Page expired. Search again."), show_alert=True)
            return
        flow.country_page = page
        flow.state = "country_results"
    elif data.startswith("ctry:select:"):
        region = data.rsplit(":", 1)[1].upper()
        if region not in flow.country_matches or not get_country(region):
            await query.answer(ui_text(language, "国家选择无效或已过期。", "Invalid or expired country selection."), show_alert=True)
            return
        country = get_country(region)
        assert country is not None
        flow.selected_country = region
        flow.state = "phone"
        flow.started_at = time.monotonic()
        await query.answer(ui_text(language, "已选择", "Selected"))
        if query.message:
            name = country.name if language == "zh" else country.english_name
            await query.edit_message_text(
                ui_text(
                    language,
                    f"已选择：{name}（{country.calling_code}）。\n请发送手机号，可输入本地格式，也可输入以 + 开头的完整国际号码。美国与加拿大虽共用 +1，仍会按号段校验。发送 /cancel 可取消。",
                    f"Selected: {name} ({country.calling_code}).\nSend the phone number in local format or as a full international number starting with +. The US and Canada share +1, so the number plan will also be checked. Send /cancel to cancel.",
                ),
                reply_markup=InlineKeyboardMarkup([[
                    make_inline_button(ui_text(language, "更换国家/地区", "Change country/region"), callback_data="ctry:change")
                ]]),
            )
        return
    else:
        await query.answer(ui_text(language, "按钮无效或已过期。", "Invalid or expired button."), show_alert=True)
        return

    pages = max(1, (len(flow.country_matches) + COUNTRY_PAGE_SIZE - 1) // COUNTRY_PAGE_SIZE)
    await query.answer()
    if query.message:
        await query.edit_message_text(
            ui_text(language, "请选择国家/地区（第 {0}/{1} 页）：", "Choose a country/region (page {0}/{1}):").format(flow.country_page + 1, pages),
            reply_markup=country_results_keyboard(flow.country_matches, flow.country_page, language),
        )


async def qr_refresh_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    if not await require_callback_access(update, query, context.bot):
        return

    user_id = user.id
    language = store.get_language(user_id)
    flow = flows.get(user_id)
    if not flow or flow.state != "qr_wait" or not flow.client or not flow.qr_login:
        await query.answer(
            ui_text(language, '没有可刷新的二维码。请发送 /qr 重新开始。', 'There is no active QR code to refresh. Send /qr to start again.'),
            show_alert=True,
        )
        return
    if flow_is_expired(flow):
        await cleanup_flow(user_id)
        await query.answer(
            ui_text(language, '二维码登录流程已超时，请发送 /qr 并再次确认。', 'The QR login flow expired. Send /qr and confirm again.'),
            show_alert=True,
        )
        return

    async with flow.qr_refresh_lock:
        if flows.get(user_id) is not flow or flow.state != "qr_wait":
            await query.answer(
                ui_text(language, '当前二维码登录已结束。', 'This QR login has already ended.'),
                show_alert=True,
            )
            return
        old_task = flow.task
        if old_task and old_task is not asyncio.current_task() and not old_task.done():
            old_task.cancel()
            try:
                await old_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        try:
            await flow.qr_login.recreate()
        except FloodWaitError as exc:
            store.defer_auth_attempt(user_id, "code", exc.seconds, account_phone="qr")
            if flows.get(user_id) is flow and flow.state == "qr_wait":
                flow.task = asyncio.create_task(wait_for_qr(user_id, flow, context.application))
            await query.answer(
                ui_text(language, 'Telegram 要求等待 {0} 秒后才能刷新二维码；请稍后再点。', 'Telegram requires a {0}-second wait before refreshing the QR code. Please try again later.').format(exc.seconds),
                show_alert=True,
            )
            return
        except Exception:
            if flows.get(user_id) is flow and flow.state == "qr_wait":
                flow.task = asyncio.create_task(wait_for_qr(user_id, flow, context.application))
            await query.answer(
                ui_text(language, '刷新失败，当前登录流程仍保留；请稍后再试。', 'Could not refresh the QR code. The current login flow is still active; please try again later.'),
                show_alert=True,
            )
            return

        if flows.get(user_id) is not flow or flow.state != "qr_wait":
            await query.answer(
                ui_text(language, '当前二维码登录已结束。', 'This QR login has already ended.'),
                show_alert=True,
            )
            return

        flow.task = asyncio.create_task(wait_for_qr(user_id, flow, context.application))
        try:
            await query.edit_message_media(
                media=InputMediaPhoto(media=qr_code_buffer(flow.qr_login.url), caption=qr_login_caption(language)),
                reply_markup=qr_refresh_keyboard(language),
            )
        except Exception:
            sent_new_qr = False
            if query.message:
                try:
                    await query.message.reply_photo(
                        photo=qr_code_buffer(flow.qr_login.url),
                        caption=qr_login_caption(language),
                        reply_markup=qr_refresh_keyboard(language),
                    )
                    sent_new_qr = True
                    try:
                        await query.edit_message_reply_markup(reply_markup=None)
                    except Exception:
                        pass
                except Exception:
                    pass
            if not sent_new_qr:
                await cleanup_flow(user_id)
                try:
                    await query.answer(
                        ui_text(language, '无法显示新二维码，登录流程已取消；请稍后重新发送 /qr。', 'The new QR code could not be displayed, so the login flow was canceled. Send /qr again later.'),
                        show_alert=True,
                    )
                except Exception:
                    pass
                return
            try:
                await query.answer(ui_text(language, '已刷新，新二维码已另发。', 'Refreshed. The new QR code was sent in a separate message.'))
            except Exception:
                pass
            return

        try:
            await query.answer(ui_text(language, '二维码已刷新。', 'QR code refreshed.'))
        except Exception:
            pass


async def consent_login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user_id = owner_id(update)
    flow = flows.get(user_id)
    if not flow or flow.state != "consent" or flow.login_method not in {"phone", "qr"}:
        await reply_ui_text(update.effective_message,
            ui_text(store.get_language(user_id), '当前没有等待确认的登录流程。请发送 /add 使用手机号验证码，或发送 /qr 使用二维码。', 'There is no login awaiting confirmation. Send /add for phone-code login or /qr for QR login.')
        )
        return
    flow.started_at = time.monotonic()
    if flow.login_method == "phone":
        flow.state = "country"
        flow.country_matches = ["US", "CA", "CN", "GB"]
        flow.country_page = 0
        language = store.get_language(user_id)
        await reply_ui_text(
            update.effective_message,
            ui_text(
                language,
                "➕ 添加本人 Telegram 账号\n先选择号码所属国家/地区；你也可以搜索中文名、英文名或国际区号。美国和加拿大共用 +1，稍后仍会按号段核对。",
                "➕ Add your own Telegram account\nFirst choose the country/region for the number. You can also search by local/English name or calling code. The US and Canada share +1; the number plan will be checked as well.",
            ),
            reply_markup=country_start_keyboard(language),
        )
        return
    flow.state = "qr_authorized"
    await qr_start(update, context)


async def wait_for_qr(user_id: int, flow: Flow, application: Application) -> None:
    try:
        remaining = max(1.0, FLOW_TTL_SECONDS - (time.monotonic() - flow.started_at))
        await flow.qr_login.wait(timeout=remaining)
        if flows.get(user_id) is not flow:
            return
        await finish_login(user_id, flow, application, phone_hint="二维码登录")
    except SessionPasswordNeededError:
        if flows.get(user_id) is flow:
            flow.state = "qr_password"
            await send_ui_message(
                application.bot,
                chat_id=user_id,
                text=ui_text(store.get_language(user_id), '此账号启用了两步验证。请在此私聊发送 2FA 密码；系统不会保存该密码。处理后请删除聊天中的密码消息。', 'This account has two-step verification enabled. Send the 2FA password in this private chat; the system will not save it. After processing, delete the password message from the chat.'),
            )
    except FloodWaitError as exc:
        if flows.get(user_id) is flow:
            store.defer_auth_attempt(user_id, "code", exc.seconds, account_phone="qr")
            await cleanup_flow(user_id)
            await send_ui_message(application.bot, chat_id=user_id, text=ui_text(store.get_language(user_id), 'Telegram 要求等待 {0} 秒；已记录该等待时间，不会自动重试。', 'Telegram requires waiting {0} seconds; the wait time has been recorded and there will be no automatic retry.').format(exc.seconds))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if flows.get(user_id) is flow:
            await cleanup_flow(user_id)
            if isinstance(exc, asyncio.TimeoutError):
                message = ui_text(store.get_language(user_id), '二维码登录已超时，重新发送 /qr 获取新二维码。', 'QR login has timed out. Send /qr again to get a new QR code.')
            else:
                message = ui_text(store.get_language(user_id), '二维码登录未完成，请重新发送 /qr。', 'QR login was not completed. Please send /qr again.')
            try:
                await send_ui_message(application.bot, chat_id=user_id, text=message)
            except Exception:
                pass


async def finish_login(user_id: int, flow: Flow, application: Application, phone_hint: str | None = None) -> None:
    if not flow.client:
        await cleanup_flow(user_id)
        return
    try:
        me = await flow.client.get_me()
        phone = getattr(me, "phone", None) or phone_hint or ""
        if not phone:
            raise RuntimeError("Telegram did not return an account phone number")
        session_string = StringSession.save(flow.client.session)
        auth_scope = flow.phone or "qr"
        store.clear_auth_attempts(user_id, "code", auth_scope)
        store.clear_auth_attempts(user_id, "password", auth_scope)
        account_id = store.add_account(user_id, phone, "", session_string)
        display = Store.mask_phone(phone)
        alerts = store.alerts_enabled(user_id)
        await send_ui_message(
            application.bot,
            chat_id=user_id,
            text=ui_text(store.get_language(user_id), '✅ 已安全添加账号 #{0}（{1}）。会话已加密保存；验证码和 2FA 密码不会保存。', '✅ Account #{0} ({1}) was added securely. The session is stored encrypted; verification codes and 2FA passwords are not saved.').format(account_id, display)
            + (ui_text(store.get_language(user_id), '安全登录提醒已开启。', 'Secure login alerts are enabled.') if alerts else ui_text(store.get_language(user_id), '安全登录提醒当前关闭。', 'Secure login alerts are currently disabled.')),
            reply_markup=menu_for_user(user_id),
        )
        if alerts:
            start_monitor(user_id, account_id, session_string, application)
    except Exception as exc:
        # Do not log or return raw exception text; Telegram exceptions can contain sensitive context.
        log.warning("Account save failed (%s)", type(exc).__name__)
        await send_ui_message(application.bot, chat_id=user_id, text=ui_text(store.get_language(user_id), '登录成功后保存账号失败。请检查配置后重试；未保存任何 2FA 密码。', 'The account could not be saved after login succeeded. Check the configuration and try again; no 2FA passwords were saved.'))
    finally:
        await cleanup_flow(user_id)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    text = (update.effective_message.text or "").strip()
    menu_handlers = {
        "账号列表": accounts,
        "My accounts": accounts,
        "手机号验证码": add_start,
        "Phone code login": add_start,
        "获取验证码": login_code_command,
        "Login codes": login_code_command,
        "QR 登录": qr_start,
        "QR login": qr_start,
        "账号分组": groups,
        "Groups": groups,
        "设备会话": devices,
        "Devices": devices,
        "2FA 状态": twofa,
        "2FA status": twofa,
        "🛡 2FA 状态": twofa,
        "🛡 2FA status": twofa,
        "状态总览": account_status_command,
        "Account status": account_status_command,
        "🔐 状态总览": account_status_command,
        "🔐 Account status": account_status_command,
        "搜索账号": search_prompt,
        "Search": search_prompt,
        "自动回复": auto_reply_entry,
        "Auto-reply": auto_reply_entry,
        "通知与健康": settings,
        "Safety alerts": settings,
        "Safety alerts & health": settings,
        "操作记录": audit,
        "Activity": audit,
        "回收站": trash,
        "Trash": trash,
        "帮助": help_command,
        "Help": help_command,
        "语言 / Language": language_command,
        "Language": language_command,
    }
    menu_handler = menu_handlers.get(normalize_menu_text(text))
    if menu_handler:
        await menu_handler(update, context)
        return
    user_id = owner_id(update)
    auto_flow = auto_flows.get(user_id)
    if auto_flow:
        if time.monotonic() - auto_flow.started_at > FLOW_TTL_SECONDS:
            auto_flows.pop(user_id, None)
            expired = "Auto-reply setup expired. Open /autoreply again." if store.get_language(user_id) == "en" else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '自动回复设置已超时取消，请重新打开 /autoreply。', 'Auto-reply setup expired and was canceled; open /autoreply again.')
            await reply_ui_text(update.effective_message, expired)
            return
        if auto_flow.state == "simple_reply":
            if not text or len(text) > 1000:
                prompt = "Reply must be 1–1000 characters. Send it again, or /cancel." if store.get_language(user_id) == "en" else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '回复内容需为 1–1000 个字符，请重新发送，或用 /cancel 取消。', 'The reply must be 1–1000 characters. Send it again, or use /cancel to cancel.')
                await reply_ui_text(update.effective_message, prompt)
                return
            config = store.get_auto_reply_settings(user_id, auto_flow.account_id)
            if not config:
                auto_flows.pop(user_id, None)
                await reply_ui_text(update.effective_message, "Account not found." if store.get_language(user_id) == "en" else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '没有找到你的这个账号。', 'This account was not found.'))
                return
            if text.strip().casefold() in {"默认", "恢复默认", "default", "reset", "clear"}:
                config["simple_reply"] = ""
            else:
                config["simple_reply"] = text
            store.save_auto_reply_config(user_id, auto_flow.account_id, config)
            store.audit(user_id, "auto_reply_simple_message_changed", auto_flow.account_id, "simple reply updated")
            auto_flows.pop(user_id, None)
            saved = "Reply saved." if store.get_language(user_id) == "en" else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '自动回复内容已保存。', 'Auto-reply content saved.')
            await reply_ui_text(update.effective_message, saved, reply_markup=menu_for_user(user_id))
            return
        if auto_flow.state == "template":
            if not text or len(text) > 1000:
                await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '模板不能为空，最多 1000 个字符；请重新发送。', 'The template cannot be empty and may contain at most 1000 characters; send it again.'))
                return
            config = store.get_auto_reply_settings(user_id, auto_flow.account_id)
            if not config:
                auto_flows.pop(user_id, None)
                await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '没有找到你的这个账号。', 'This account was not found.'))
                return
            config["scenes"][auto_flow.scene or "offline"] = text
            store.save_auto_reply_config(user_id, auto_flow.account_id, config)
            store.audit(user_id, "auto_reply_template_changed", auto_flow.account_id, f"scene={auto_flow.scene}")
            auto_flows.pop(user_id, None)
            await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '场景模板已保存。支持 {name}、{time}、{product}。', 'The scene template was saved. Supported placeholders: {name}, {time}, {product}.'), reply_markup=menu_for_user(owner_id(update)))
            return
        if auto_flow.state == "product":
            if len(text) > 120:
                await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '产品/品牌名最多 120 个字符，请重新发送。', 'The product/brand name may contain at most 120 characters; send it again.'))
                return
            config = store.get_auto_reply_settings(user_id, auto_flow.account_id)
            if not config:
                auto_flows.pop(user_id, None)
                await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '没有找到你的这个账号。', 'This account was not found.'))
                return
            config["product"] = "" if text.strip().casefold() in {"清空", "clear", "-"} else text
            store.save_auto_reply_config(user_id, auto_flow.account_id, config)
            store.audit(user_id, "auto_reply_product_changed", auto_flow.account_id, "product updated")
            auto_flows.pop(user_id, None)
            await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '{product} 的替换内容已保存。', 'The replacement content for {product} was saved.'), reply_markup=menu_for_user(owner_id(update)))
            return
        if auto_flow.state == "thresholds":
            parts = text.split()
            try:
                if len(parts) != 4:
                    raise ValueError
                idle, queue, start_hour, end_hour = map(int, parts)
                if not 1 <= idle <= 1440 or not 0 <= queue <= 100 or not 0 <= start_hour <= 23 or not 0 <= end_hour <= 23:
                    raise ValueError
            except ValueError:
                await reply_ui_text(update.effective_message,
                    ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '格式无效。请按“空闲分钟数 排队阈值 夜间开始小时 结束小时”填写，例如：15 3 23 9。', 'Invalid format. Enter “idle minutes queue threshold night start hour end hour”, for example: 15 3 23 9.')
                )
                return
            config = store.get_auto_reply_settings(user_id, auto_flow.account_id)
            if not config:
                auto_flows.pop(user_id, None)
                await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '没有找到你的这个账号。', 'This account was not found.'))
                return
            config.update({"idle_minutes": idle, "queue_threshold": queue, "start_hour": start_hour, "end_hour": end_hour})
            store.save_auto_reply_config(user_id, auto_flow.account_id, config)
            store.audit(user_id, "auto_reply_triggers_changed", auto_flow.account_id, "thresholds updated")
            auto_flows.pop(user_id, None)
            await reply_ui_text(update.effective_message,
                ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '触发条件已保存：连续 {0} 分钟无人工操作；队列阈值 {1}（0 关闭）；夜间 {2:02d}:00–{3:02d}:00。', 'Trigger conditions saved: no human action for {0} consecutive minutes; queue threshold {1} (0 disables it); nighttime period {2:02d}:00–{3:02d}:00.').format(idle, queue, start_hour, end_hour),
                reply_markup=menu_for_user(owner_id(update)),
            )
            return
    flow = flows.get(user_id)
    if not flow:
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '请选择菜单功能，或发送 /help。', 'Select a menu function, or send /help.'), reply_markup=menu_for_user(owner_id(update)))
        return
    if flow_is_expired(flow):
        expired_state = flow.state
        await cleanup_flow(user_id)
        if expired_state in {"consent", "country", "country_search", "country_results", "phone", "code", "password", "qr_authorized", "qr_wait", "qr_password"}:
            await reply_ui_text(update.effective_message,
                ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '登录流程已过期。请重新发送 /add 使用手机号验证码，或 /qr 使用二维码，并再次确认风险。', 'The login flow expired. Send /add for phone-code login or /qr for QR login, then confirm the risks again.')
            )
        else:
            await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '操作已超时取消，请重新开始。', 'The operation timed out and was canceled; start again.'))
        return
    if flow.state == "consent":
        method = "手机号验证码" if flow.login_method == "phone" else "二维码"
        method_en = "phone-code" if flow.login_method == "phone" else "QR"
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", f'若你理解并接受上面的托管风险，请发送 /consent 继续{method}登录；否则发送 /cancel。', f'If you understand and accept the custody risks above, send /consent to continue {method_en} login; otherwise send /cancel.'))
        return
    if flow.state == "country_search":
        matches = search_countries(text)
        if not matches:
            await reply_ui_text(update.effective_message, ui_text(store.get_language(user_id), '没有找到匹配项。请换用中文名、英文名或国际区号搜索；/cancel 可取消。', 'No matches found. Search by country/region name or calling code; /cancel cancels.'))
            return
        flow.country_matches = [country.region for country in matches]
        flow.country_page = 0
        flow.state = "country_results"
        pages = max(1, (len(flow.country_matches) + COUNTRY_PAGE_SIZE - 1) // COUNTRY_PAGE_SIZE)
        await reply_ui_text(
            update.effective_message,
            ui_text(store.get_language(user_id), '找到 {0} 个国家/地区（第 1/{1} 页），请选择：', 'Found {0} countries/regions (page 1/{1}); choose one:').format(len(matches), pages),
            reply_markup=country_results_keyboard(flow.country_matches, 0, store.get_language(user_id)),
        )
        return
    if flow.state in {"country", "country_results"}:
        await reply_ui_text(update.effective_message, ui_text(store.get_language(user_id), '请点选国家/地区按钮；如需搜索，请点“搜索国家/地区”。/cancel 可取消。', 'Choose a country/region with the buttons, or tap “Search countries/regions”. /cancel cancels.'))
        return
    if flow.state == "phone":
        if not flow.selected_country:
            flow.state = "country"
            flow.country_matches = ["US", "CA", "CN", "GB"]
            language = store.get_language(user_id)
            await reply_ui_text(update.effective_message, ui_text(language, '请先选择号码所属国家/地区。', 'Choose the country/region for the number first.'), reply_markup=country_start_keyboard(language))
            return
        language = store.get_language(user_id)
        try:
            phone = normalize_phone_for_country(text, flow.selected_country)
        except PhoneInputError as exc:
            await reply_ui_text(
                update.effective_message,
                phone_input_error_text(exc, language) + (" 请核对号码或重新选择国家。" if language == "zh" else " Check the number or select a different region."),
                reply_markup=InlineKeyboardMarkup([[
                    make_inline_button(ui_text(language, "更换国家/地区", "Change country/region"), callback_data="ctry:change")
                ]]),
            )
            return
        await delete_user_input(update)
        wait_seconds, request_count = store.reserve_phone_code_request(user_id, phone)
        if wait_seconds:
            await send_ui_message(
                context.bot,
                chat_id=user_id,
                text=ui_text(language, '此号码仍在独立发码冷却中，请约 {0} 秒后再试。为避免 Telegram 限流，不会切换账号或提前重试；你也可以发送 /qr 使用二维码。', 'This number is still under its own code-request cooldown. Wait about {0} seconds before trying again. To avoid Telegram limits, the bot will not switch accounts or retry early; you can use /qr instead.').format(wait_seconds),
            )
            return
        flow.phone = phone
        flow.resend_attempts = max(0, request_count - 1)
        client = TelegramClient(StringSession(), API_ID, API_HASH)
        flow.client = client
        try:
            await client.connect()
            result = await client.send_code_request(phone)
            if isinstance(result, types.auth.SentCodePaymentRequired):
                await cleanup_flow(user_id)
                await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, 'Telegram 要求官方客户端完成额外步骤；Bot 不会处理付费或订阅。请使用官方客户端，或发送 /qr。', 'Telegram requires an extra step in the official client; this bot will not handle payments or subscriptions. Use the official client or send /qr.'))
                return
            if isinstance(result, types.auth.SentCodeSuccess):
                await finish_login(user_id, flow, context.application)
                return
            if isinstance(getattr(result, "type", None), types.auth.SentCodeTypeSetUpEmailRequired):
                guidance = code_delivery_guidance(result.type, language)
                await cleanup_flow(user_id)
                await send_ui_message(context.bot, chat_id=user_id, text=guidance + ui_text(language, '完成后请重新发送 /add，或发送 /qr。', ' Complete this in the official client, then send /add again or use /qr.'))
                return
            if not getattr(result, "phone_code_hash", None) or not hasattr(result, "type"):
                raise RuntimeError("Telegram returned an unsupported code-request response")
            flow.phone_code_hash = result.phone_code_hash
            flow.current_code_type = result.type
            flow.next_code_type = result.next_type
            flow.state = "code"
            flow.started_at = time.monotonic()
            delivery = code_delivery_guidance(result.type, language)
            message = ui_text(language, 'Telegram 为 {0} 返回的验证码投递方式：\n{1}\n\n如果该方式已送达，请在此私聊输入验证码；验证码会在处理后尝试删除，不会保存。', 'Telegram returned this verification-code delivery method for {0}:\n{1}\n\nIf it has arrived, enter the code in this private chat. The code will not be stored, and the bot will try to delete your message after processing.').format(Store.mask_phone(phone), delivery)
            if result.next_type is not None:
                delay = max(45, int(result.timeout or 0))
                flow.resend_ready_at = time.monotonic() + delay
                store.defer_phone_code_request(user_id, phone, delay)
                message += ui_text(language, '\n\nTelegram 提供的下一通道：{0}；服务器返回等待 {1} 秒，本 Bot 至少等待 45 秒。若仍未收到，请在等待结束后主动发送 /resend；不会自动重发。', '\n\nTelegram supplied a next method: {0}; its server wait is {1} seconds and this bot waits at least 45 seconds. If the code has not arrived, send /resend yourself after the wait; the bot will not resend automatically.').format(code_type_label(result.next_type, language), int(result.timeout or 0))
            else:
                flow.resend_ready_at = 0.0
                message += ui_text(language, '\n\nTelegram 未提供下一投递通道；本 Bot 不会强制切换或重发。请发送 /qr 使用二维码登录。', '\n\nTelegram did not provide another delivery method; this bot will not force a switch or resend. Use /qr for QR login.')
            await send_ui_message(context.bot, chat_id=user_id, text=message + "\n/cancel")
            store.audit(user_id, "phone_login_started", None, "Phone code request initiated")
        except PhoneNumberInvalidError:
            await cleanup_flow(user_id)
            await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, 'Telegram 判定号码无效。请重新发送 /add 并核对国家和号码；该号码冷却仍会生效。', 'Telegram rejected this phone number. Send /add again and check the country and number; its cooldown still applies.'))
        except FloodWaitError as exc:
            store.defer_phone_code_request(user_id, phone, exc.seconds)
            await cleanup_flow(user_id)
            await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, 'Telegram 要求等待 {0} 秒；已记录此号码的等待时间，不会自动重试或切换账号。等待结束后可发送 /add，或改用 /qr。', 'Telegram requires a {0}-second wait. The wait is saved for this number; the bot will not retry or switch accounts automatically. Afterward, send /add or use /qr.').format(exc.seconds))
        except Exception as exc:
            log.warning("Phone login initialization failed (%s)", type(exc).__name__)
            await cleanup_flow(user_id)
            await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, '无法发起登录请求。已停止此流程且不会自动重试；请稍后检查配置或网络，或使用 /qr。', 'Could not start the login request. This flow has stopped and will not retry automatically; check configuration or network later, or use /qr.'))
        return
    if flow.state in {"code", "password", "qr_password"}:
        removed = await delete_user_input(update)
        await send_secret_handling_note(update, removed)
        secret = text.strip()
        if not secret or secret.startswith("/"):
            await context.bot.send_message(user_id, ui_text(store.get_language(user_id), '输入为空或格式不正确；可发送 /cancel 取消。', 'The input is empty or incorrectly formatted; send /cancel to cancel.'))
            return
        if flow.state == "code":
            await submit_login_code(update, context, flow, secret)
        else:
            await submit_2fa_password(update, context, flow, secret)
        return
    if flow.state == "search":
        flows.pop(user_id, None)
        await run_search(update, text)
        return
    if flow.state == "rename":
        match = re.match(r"^(\d+)\s+(.+)$", text)
        flows.pop(user_id, None)
        if not match:
            await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '格式：账号ID 新备注，例如 2 工作号', 'Format: account ID new label, for example 2 Work account'))
            return
        ok = store.update_label(user_id, int(match.group(1)), match.group(2))
        language = store.get_language(user_id)
        await reply_ui_text(update.effective_message, ui_text(language, '备注已更新。', 'Label updated.') if ok else ui_text(language, '没有找到你的这个账号。', 'This account was not found.'), reply_markup=menu_for_user(user_id))
        return
    if flow.state == "qr_wait":
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '请用 Telegram 官方客户端扫描刚才的二维码，或发送 /cancel。', 'Use the official Telegram client to scan the QR code just shown, or send /cancel.'))
        return


async def submit_login_code(update: Update, context: ContextTypes.DEFAULT_TYPE, flow: Flow, code: str) -> None:
    user_id = owner_id(update)
    language = store.get_language(user_id)
    if not flow.phone:
        await cleanup_flow(user_id)
        await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, '手机号登录流程已失效，请重新发送 /add；或发送 /qr。', 'Phone login has expired. Send /add to restart, or use /qr.'))
        return
    wait_seconds = store.begin_auth_attempt(user_id, "code", account_phone=flow.phone)
    if wait_seconds:
        await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, '验证码尝试正在冷却，请约 {0} 秒后再试；不会自动提交。', 'Code entry is under cooldown. Try again in about {0} seconds; the bot will not submit automatically.').format(wait_seconds))
        return
    try:
        if not flow.client or not flow.phone_code_hash:
            raise RuntimeError("login flow expired")
        await flow.client.sign_in(phone=flow.phone, code=code, phone_code_hash=flow.phone_code_hash)
        await finish_login(user_id, flow, context.application)
    except SessionPasswordNeededError:
        store.clear_auth_attempts(user_id, "code", flow.phone)
        flow.state = "password"
        flow.started_at = time.monotonic()
        await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, '此账号启用了两步验证。请发送 2FA 密码以继续；它不会保存，处理后请删除聊天中的密码消息。', 'This account has two-step verification enabled. Send the 2FA password to continue; it will not be stored. Delete the password message from the chat after processing.'))
    except PhoneCodeInvalidError:
        wait_seconds = store.record_auth_failure(user_id, "code", account_phone=flow.phone)
        if wait_seconds:
            await cleanup_flow(user_id)
            await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, '验证码错误次数已达上限，登录流程已取消；请在 {0} 秒冷却后重新开始。', 'The maximum number of incorrect code attempts was reached, so login was canceled. Restart after the {0}-second cooldown.').format(wait_seconds))
        else:
            await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, '验证码不正确。每次尝试至少间隔 5 秒，达到上限后会暂时锁定。', 'The code is incorrect. Wait at least 5 seconds between attempts; reaching the limit causes a temporary lock.'))
    except PhoneCodeExpiredError:
        store.clear_auth_attempts(user_id, "code", flow.phone)
        await cleanup_flow(user_id)
        await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, '验证码已过期。请发送 /add 重新开始；发码冷却仍会生效。', 'The code expired. Send /add to restart; the code-request cooldown still applies.'))
    except FloodWaitError as exc:
        store.defer_auth_attempt(user_id, "code", exc.seconds, account_phone=flow.phone)
        store.defer_phone_code_request(user_id, flow.phone, exc.seconds)
        await cleanup_flow(user_id)
        await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, 'Telegram 要求等待 {0} 秒；已为该号码记录等待时间。此登录已停止，不会切换账号或自动重试。', 'Telegram requires a {0}-second wait, recorded for this number. This login has stopped; the bot will not switch accounts or retry automatically.').format(exc.seconds))
    except Exception as exc:
        log.warning("Phone code sign-in failed (%s)", type(exc).__name__)
        await cleanup_flow(user_id)
        await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, '登录未完成。此流程已停止；请核对验证码后重新发送 /add。', 'Login was not completed. This flow has stopped; check the code and send /add to restart.'))


async def resend_code(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user_id = owner_id(update)
    language = store.get_language(user_id)
    flow = flows.get(user_id)
    if flow and flow_is_expired(flow):
        await cleanup_flow(user_id)
        await reply_ui_text(update.effective_message, ui_text(language, '登录流程已过期，不能重发旧验证码。请重新发送 /add。', 'The login flow expired, so the old code cannot be resent. Send /add to restart.'))
        return
    if not flow or flow.state != "code" or not flow.client or not flow.phone or not flow.phone_code_hash:
        await reply_ui_text(update.effective_message, ui_text(language, '当前没有可重发的手机号验证码。请发送 /add，或发送 /qr 使用二维码登录。', 'There is no phone code available to resend. Send /add or use /qr.'))
        return
    if flow.next_code_type is None:
        await reply_ui_text(update.effective_message, ui_text(language, 'Telegram 未提供下一投递通道，不能强制重发或切换。请使用 /qr 登录。', 'Telegram did not provide another delivery method; the bot cannot force a resend or switch. Use /qr.'))
        return
    if flow.resend_attempts >= 4:
        await reply_ui_text(update.effective_message, ui_text(language, '已达到最多 4 次显式重发；不会继续请求。请使用 /qr，或稍后重新开始。', 'The maximum of 4 explicit resends has been reached; no more requests will be made. Use /qr or restart later.'))
        return
    remaining = flow.resend_ready_at - time.monotonic()
    if remaining > 0:
        await reply_ui_text(update.effective_message, ui_text(language, 'Telegram 要求先等待，约 {0} 秒后才能发送 /resend。', 'Telegram requires a wait; send /resend in about {0} seconds.').format(int(remaining) + 1))
        return
    wait_seconds, request_count = store.reserve_phone_code_request(user_id, flow.phone)
    if wait_seconds:
        flow.resend_ready_at = max(flow.resend_ready_at, time.monotonic() + wait_seconds)
        await reply_ui_text(update.effective_message, ui_text(language, '此号码仍在独立冷却中，请再等约 {0} 秒。不会切换账号或提前重试。', 'This number is still under its own cooldown; wait about {0} more seconds. The bot will not switch accounts or retry early.').format(wait_seconds))
        return
    flow.resend_attempts = max(flow.resend_attempts + 1, request_count - 1)
    try:
        result = await flow.client(functions.auth.ResendCodeRequest(flow.phone, flow.phone_code_hash))
        if isinstance(result, types.auth.SentCodeSuccess):
            await finish_login(user_id, flow, context.application)
            return
        if isinstance(result, types.auth.SentCodePaymentRequired):
            await cleanup_flow(user_id)
            await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, 'Telegram 要求官方客户端完成额外步骤；Bot 不会处理付费或订阅。请使用官方客户端或 /qr。', 'Telegram requires an extra step in the official client; this bot will not handle payments or subscriptions. Use the official client or /qr.'))
            return
        if isinstance(getattr(result, "type", None), types.auth.SentCodeTypeSetUpEmailRequired):
            guidance = code_delivery_guidance(result.type, language)
            await cleanup_flow(user_id)
            await send_ui_message(context.bot, chat_id=user_id, text=guidance)
            return
        if not getattr(result, "phone_code_hash", None) or not hasattr(result, "type"):
            raise RuntimeError("Telegram returned an unsupported resend result")
        flow.phone_code_hash = result.phone_code_hash
        flow.current_code_type = result.type
        flow.next_code_type = result.next_type
        flow.started_at = time.monotonic()
        message = ui_text(language, 'Telegram 返回的当前验证码投递方式：\n{0}\n\n若已收到，请在此私聊输入；不会自动再次重发。', 'Telegram returned this current code-delivery method:\n{0}\n\nIf the code has arrived, enter it in this private chat. No further automatic resend will occur.')
        message = message.format(code_delivery_guidance(result.type, language))
        if result.next_type is not None:
            delay = max(45, int(result.timeout or 0))
            flow.resend_ready_at = time.monotonic() + delay
            store.defer_phone_code_request(user_id, flow.phone, delay)
            message += ui_text(language, '\n\n下一通道：{0}；等待 {1} 秒（Bot 至少等待 45 秒）。收到后如仍未收到验证码，请在等待结束后主动 /resend。', '\n\nNext method: {0}; wait {1} seconds (at least 45 seconds in this bot). If the code is still missing, send /resend yourself after the wait.').format(code_type_label(result.next_type, language), int(result.timeout or 0))
        else:
            flow.resend_ready_at = 0.0
            message += ui_text(language, '\n\nTelegram 未提供下一通道；不会再次重发，请使用 /qr。', '\n\nTelegram did not provide another method; there will be no further resend. Use /qr.')
        await send_ui_message(context.bot, chat_id=user_id, text=message + "\n/cancel")
    except FloodWaitError as exc:
        store.defer_phone_code_request(user_id, flow.phone, exc.seconds)
        flow.resend_ready_at = time.monotonic() + max(45, int(exc.seconds))
        await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, 'Telegram 要求等待 {0} 秒；此号码已记录等待时间。流程已暂停，不会自动重试或切换账号。', 'Telegram requires waiting {0} seconds; the wait is saved for this number. The flow is paused; the bot will not retry or switch accounts automatically.').format(exc.seconds))
    except PhoneCodeExpiredError:
        await cleanup_flow(user_id)
        await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, '验证码已过期。请发送 /add 重新开始；号码冷却仍会生效。', 'The code expired. Send /add to restart; the number cooldown still applies.'))
    except Exception as exc:
        log.warning("Explicit phone code resend failed (%s)", type(exc).__name__)
        await cleanup_flow(user_id)
        await send_ui_message(context.bot, chat_id=user_id, text=ui_text(language, 'Telegram 未能完成重发。为避免重复请求，此登录流程已停止；请稍后使用 /add 或 /qr。', 'Telegram could not complete the resend. To avoid duplicate requests, this login flow has stopped; try /add or /qr later.'))


async def submit_2fa_password(update: Update, context: ContextTypes.DEFAULT_TYPE, flow: Flow, password: str) -> None:
    user_id = owner_id(update)
    # The phone is known for code login; QR still uses a conservative owner-scoped lock.
    auth_scope = flow.phone or "qr"
    wait_seconds = store.begin_auth_attempt(user_id, "password", account_phone=auth_scope)
    if wait_seconds:
        await context.bot.send_message(user_id, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '2FA 尝试正在冷却，请约 {0} 秒后再试。', '2FA attempts are under cooldown; try again in about {0} seconds.').format(wait_seconds))
        return
    try:
        if not flow.client:
            raise RuntimeError("login flow expired")
        await flow.client.sign_in(password=password)
        await finish_login(user_id, flow, context.application)
    except PasswordHashInvalidError:
        wait_seconds = store.record_auth_failure(user_id, "password", account_phone=auth_scope)
        if wait_seconds:
            await cleanup_flow(user_id)
            await context.bot.send_message(
                user_id,
                ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '2FA 密码连续错误次数已达上限，登录流程已取消；请在 {0} 秒冷却后重新开始。', 'The maximum number of consecutive incorrect 2FA password attempts has been reached and the login flow was canceled; start again after the {0}-second cooldown.').format(wait_seconds),
            )
        else:
            await context.bot.send_message(user_id, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '2FA 密码不正确。每次尝试间至少冷却 5 秒；达到上限后会暂时锁定。/cancel 可取消。', 'The 2FA password is incorrect. There is at least a 5-second cooldown between attempts; reaching the limit will cause a temporary lock. /cancel cancels.'))
    except FloodWaitError as exc:
        store.defer_auth_attempt(user_id, "password", exc.seconds, account_phone=auth_scope)
        await cleanup_flow(user_id)
        await context.bot.send_message(user_id, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", 'Telegram 要求等待 {0} 秒；已记录该账号等待时间，不会提前重试。', 'Telegram requires a wait of {0} seconds; the wait time has been recorded for this account, and there will be no early retry.').format(exc.seconds))
    except Exception as exc:
        log.warning("2FA sign-in failed (%s)", type(exc).__name__)
        await cleanup_flow(user_id)
        await context.bot.send_message(user_id, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '2FA 登录未完成；请稍后重新开始。', '2FA login was not completed; start again later.'))


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user = owner_id(update)
    if auto_flows.pop(user, None) is None:
        await cleanup_flow(user)
    await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '当前操作已取消。', 'The current operation was canceled.'), reply_markup=menu_for_user(owner_id(update)))


async def send_account_picker(update: Update, action: str) -> None:
    user_id = owner_id(update)
    language = store.get_language(user_id)
    rows = store.list_accounts(user_id)
    if not rows:
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '先发送 /qr 扫描二维码添加本人账号。', 'First use /qr to add your own account by scanning a QR code.'), reply_markup=menu_for_user(owner_id(update)))
        return
    titles = {
        "devices": ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '要查看哪个账号的登录设备？', "Which account's login devices do you want to view?"),
        "twofa": ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '要查看哪个账号的 2FA 状态？', "Which account's 2FA status do you want to view?"),
        "code": ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '要查询哪个已添加账号最近收到的登录验证码？', 'Which added account should I check for a recent login code?'),
    }
    await reply_ui_text(update.effective_message,
        titles[action], reply_markup=build_account_picker(rows, action, lambda row: format_account(row, language))
    )


async def groups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    owner = owner_id(update)
    language = store.get_language(owner)
    current = store.list_groups(owner)
    lines = [f"• {g['name']}" for g in current] or [ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '（暂无分组）', '(No groups yet)')]
    await reply_ui_text(update.effective_message,
        ui_text(language, '📁 账号分组', '📁 Account groups') + "\n" + "\n".join(lines) +
        "\n\n" + ui_text(language, '创建：/group_create 分组名\n移动：/move 账号ID 分组名', 'Create: /group_create group name\nMove: /move account ID group name'),
        reply_markup=menu_for_user(owner_id(update)),
    )


async def group_create(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    name = " ".join(context.args).strip()
    if not name:
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '格式：/group_create 分组名', 'Format: /group_create group name'))
        return
    ok = store.create_group(owner_id(update), name)
    await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '分组已创建。', 'Group created.') if ok else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '创建失败：名称为空或该分组已存在。', 'Creation failed: the name is empty or this group already exists.'), reply_markup=menu_for_user(owner_id(update)))


async def move_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    if len(context.args) < 2:
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '格式：/move 账号ID 分组名', 'Format: /move account ID group name'))
        return
    try:
        account_id = int(context.args[0])
    except ValueError:
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '账号 ID 必须是数字。', 'The account ID must be a number.'))
        return
    ok = store.move_to_group(owner_id(update), account_id, " ".join(context.args[1:]))
    await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '已移动账号。', 'Account moved.') if ok else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '未找到你的账号或分组。', 'Your account or group was not found.'), reply_markup=menu_for_user(owner_id(update)))


async def devices(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user_id = owner_id(update)
    if not context.args:
        await send_account_picker(update, "devices")
        return
    try:
        account_id = int(context.args[0])
    except ValueError:
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '格式：/devices 账号ID', 'Format: /devices account ID'))
        return

    await show_devices(user_id, account_id, update.effective_message)


async def login_code_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user_id = owner_id(update)
    if not context.args:
        await send_account_picker(update, "code")
        return
    try:
        account_id = int(context.args[0])
    except ValueError:
        await reply_ui_text(update.effective_message, ui_text(store.get_language(user_id), '格式：/code 账号ID', 'Format: /code account ID'))
        return
    await show_login_code(user_id, account_id, update.effective_message)


async def show_login_code(user_id: int, account_id: int, message: Any) -> None:
    session = store.get_session(user_id, account_id)
    if not session:
        await reply_ui_text(message, ui_text(store.get_language(user_id), '没有找到你的这个账号。', 'This account was not found.'))
        return
    client = TelegramClient(StringSession(session), API_ID, API_HASH)
    try:
        timeout = ACCOUNT_HEALTH_CHECK_RPC_TIMEOUT_SECONDS
        await asyncio.wait_for(client.connect(), timeout=timeout)
        if not await asyncio.wait_for(client.is_user_authorized(), timeout=timeout):
            await reply_ui_text(message, ui_text(store.get_language(user_id), '该账号的已保存会话已失效；请使用官方客户端重新登录并通过 /add 或 /qr 更新会话。', 'The saved session for this account is no longer authorized. Sign in with the official client, then update the session with /add or /qr.'))
            return
        recent_messages = await asyncio.wait_for(client.get_messages(777000, limit=20), timeout=timeout)
        now = datetime.now(timezone.utc)
        for item in recent_messages or []:
            if getattr(item, 'out', False) or int(getattr(item, 'sender_id', 0) or 0) != 777000:
                continue
            received_at = getattr(item, 'date', None)
            if not isinstance(received_at, datetime):
                continue
            if received_at.tzinfo is None:
                received_at = received_at.replace(tzinfo=timezone.utc)
            age = (now - received_at.astimezone(timezone.utc)).total_seconds()
            if age < -60 or age > LOGIN_CODE_RECENCY_SECONDS:
                continue
            code = extract_telegram_login_code(str(getattr(item, 'message', '') or ''))
            if not code:
                continue
            store.audit(user_id, "login_code_checked", account_id, "recent official login code checked")
            label = notification_account_label(user_id, account_id)
            await reply_ui_text(message, ui_text(store.get_language(user_id), '🔐 账号 {0} 最近收到的 Telegram 登录验证码：{1}\n仅在你本人发起登录时使用，绝不要转发给任何人。', '🔐 Recent Telegram login code for account {0}: {1}\nUse it only for a login you initiated; never forward it to anyone.').format(label, code), reply_markup=menu_for_user(user_id))
            return
        await reply_ui_text(message, ui_text(store.get_language(user_id), '该账号的 Telegram 官方服务对话中，最近 15 分钟没有可识别的登录验证码。Telegram 可能把验证码发到短信、电话或官方应用；机器人无法生成验证码。', 'No recognizable login code was found in this account’s Telegram service chat from the last 15 minutes. Telegram may deliver codes by SMS, phone call, or the official app; the bot cannot generate a code.'), reply_markup=menu_for_user(user_id))
    except FloodWaitError as exc:
        await reply_ui_text(message, ui_text(store.get_language(user_id), 'Telegram 要求等待 {0} 秒后再查询。', 'Telegram requires waiting {0} seconds before checking again.').format(exc.seconds))
    except Exception as exc:
        log.info("Login-code lookup failed (%s)", type(exc).__name__)
        await reply_ui_text(message, ui_text(store.get_language(user_id), '无法读取该账号的 Telegram 官方服务对话；请确认会话仍有效。', 'Unable to read this account’s Telegram service chat; check whether the session is still valid.'))
    finally:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=ACCOUNT_HEALTH_CHECK_RPC_TIMEOUT_SECONDS)
        except Exception:
            pass


async def show_devices(user_id: int, account_id: int, message: Any) -> None:
    session = store.get_session(user_id, account_id)
    if not session:
        await reply_ui_text(message, ui_text(store.get_language(user_id), '没有找到你的这个账号。', 'This account was not found.'))
        return
    client = TelegramClient(StringSession(session), API_ID, API_HASH)
    try:
        timeout = ACCOUNT_HEALTH_CHECK_RPC_TIMEOUT_SECONDS
        await asyncio.wait_for(client.connect(), timeout=timeout)
        result = await asyncio.wait_for(client(functions.account.GetAuthorizationsRequest()), timeout=timeout)
        auths = getattr(result, "authorizations", [])
        lines = []
        language = store.get_language(user_id)
        for auth in auths:
            current = ui_text(store.get_language(user_id), '（本会话）', '(This session)') if getattr(auth, "current", False) else ""
            lines.append("• " + authorization_device_label(auth, language) + (" " + current if current else ""))
        store.audit(user_id, "devices_viewed", account_id, "authorization list")
        await reply_ui_text(message, ui_text(language, '💻 Telegram 登录设备', '💻 Telegram login devices') + "\n" + ("\n".join(lines) if lines else ui_text(language, '未返回设备信息。', 'No device information was returned.')) +
            "\n\n" + ui_text(language, '此版本仅查看设备；撤销陌生会话请在 Telegram 官方设置中操作。', 'This version only displays devices; revoke unfamiliar sessions in Telegram settings.'), reply_markup=menu_for_user(user_id))
    except Exception as exc:
        log.warning("Device listing failed (%s)", type(exc).__name__)
        await reply_ui_text(message, ui_text(store.get_language(user_id), '无法读取设备列表；请检查会话是否仍有效。', 'Unable to read the device list; please check whether the session is still valid.'))
    finally:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=ACCOUNT_HEALTH_CHECK_RPC_TIMEOUT_SECONDS)
        except Exception:
            pass


async def twofa(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user_id = owner_id(update)
    if not context.args:
        await send_account_picker(update, "twofa")
        return
    try:
        account_id = int(context.args[0])
    except ValueError:
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '格式：/2fa 账号ID', 'Format: /2fa account ID'))
        return
    await show_twofa(user_id, account_id, update.effective_message)


async def show_twofa(user_id: int, account_id: int, message: Any) -> None:
    session = store.get_session(user_id, account_id)
    if not session:
        await reply_ui_text(message, ui_text(store.get_language(user_id), '没有找到你的这个账号。', 'This account was not found.'))
        return
    client = TelegramClient(StringSession(session), API_ID, API_HASH)
    try:
        timeout = ACCOUNT_HEALTH_CHECK_RPC_TIMEOUT_SECONDS
        await asyncio.wait_for(client.connect(), timeout=timeout)
        result = await asyncio.wait_for(client(functions.account.GetPasswordRequest()), timeout=timeout)
        enabled = bool(getattr(result, "has_password", False))
        language = store.get_language(user_id)
        status = ui_text(language, '已开启', 'Enabled') if enabled else ui_text(language, '未开启', 'Not enabled')
        store.audit(user_id, "twofa_status_checked", account_id, "status only")
        await reply_ui_text(message,
            ui_text(language, '🛡 该账号的两步验证：{0}。\n此版本只读取状态，不读取或修改 2FA 密码。\n如需更改，请使用 Telegram 官方设置。', '🛡 Two-step verification for this account: {0}.\nThis version only reads the status; it does not read or change the 2FA password.\nTo make changes, use Telegram settings.').format(status)
            + (ui_text(language, '建议开启强密码与恢复邮箱。', 'Consider using a strong password and recovery email.') if not enabled else ""),
            reply_markup=menu_for_user(user_id),
        )
    except Exception as exc:
        log.warning("2FA status check failed (%s)", type(exc).__name__)
        await reply_ui_text(message, ui_text(store.get_language(user_id), '无法读取 2FA 状态；请检查会话是否有效。', 'Unable to read 2FA status; please check whether the session is valid.'))
    finally:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=ACCOUNT_HEALTH_CHECK_RPC_TIMEOUT_SECONDS)
        except Exception:
            pass


def format_utc_timestamp(value: Any, language: str) -> str:
    if not isinstance(value, datetime):
        return ui_text(language, "Telegram 未提供", "Not provided by Telegram")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def classify_health_exception(exc: Exception) -> str:
    name = type(exc).__name__
    if name in {"AuthKeyUnregisteredError", "SessionRevokedError", "AuthKeyDuplicatedError"}:
        return "session_invalid"
    if name in {"UserDeactivatedBanError", "PhoneNumberBannedError"}:
        return "banned"
    if name == "UserDeactivatedError":
        return "deactivated"
    if name == "UserRestrictedError":
        return "restricted"
    return "unknown"


async def inspect_account_health(
    user_id: int, account: dict[str, Any], *, include_authorizations: bool = False
) -> dict[str, Any]:
    """Read verifiable account/session signals only; never infer a risk score or online status."""
    account_id = int(account["id"])
    result: dict[str, Any] = {
        "status": "unknown",
        "twofa": None,
        "display_name": None,
        "restriction": "unknown",
        "device_count": None,
    }
    try:
        session = store.get_session(user_id, account_id)
    except Exception as exc:
        log.info("Saved session could not be read for status check (%s)", type(exc).__name__)
        return result
    if not session:
        return result

    client: Any = None
    owns_client = True
    watched = monitors.get((user_id, account_id))
    if watched:
        try:
            if watched[0].is_connected():
                client = watched[0]
                owns_client = False
        except Exception:
            pass
    if client is None:
        try:
            client = TelegramClient(StringSession(session), API_ID, API_HASH)
        except Exception as exc:
            log.info("Status-check client could not be created (%s)", type(exc).__name__)
            return result

    timeout = ACCOUNT_HEALTH_CHECK_RPC_TIMEOUT_SECONDS
    try:
        if owns_client:
            await asyncio.wait_for(client.connect(), timeout=timeout)
        authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=timeout)
        if not authorized:
            result["status"] = "session_invalid"
            return result

        me = await asyncio.wait_for(client.get_me(), timeout=timeout)
        if me is None:
            return result
        first_name = str(getattr(me, "first_name", "") or "").replace("\n", " ").strip()
        last_name = str(getattr(me, "last_name", "") or "").replace("\n", " ").strip()
        result["display_name"] = " ".join(part for part in (first_name, last_name) if part) or None

        restricted = getattr(me, "restricted", None)
        reasons = getattr(me, "restriction_reason", None)
        if restricted is True or reasons:
            result["status"] = "restricted"
            result["restriction"] = "reported"
        else:
            result["status"] = "session_valid"
            if restricted is False:
                result["restriction"] = "not_reported"

        try:
            password = await asyncio.wait_for(
                client(functions.account.GetPasswordRequest()), timeout=timeout
            )
            result["twofa"] = bool(getattr(password, "has_password", False))
        except Exception as exc:
            classified = classify_health_exception(exc)
            if classified in {"session_invalid", "deactivated", "banned", "restricted"}:
                result["status"] = classified

        if include_authorizations:
            try:
                authorizations = await asyncio.wait_for(
                    client(functions.account.GetAuthorizationsRequest()), timeout=timeout
                )
                result["device_count"] = len(getattr(authorizations, "authorizations", []) or [])
            except Exception as exc:
                classified = classify_health_exception(exc)
                if classified in {"session_invalid", "deactivated", "banned", "restricted"}:
                    result["status"] = classified
        return result
    except Exception as exc:
        result["status"] = classify_health_exception(exc)
        log.info("Account health check could not complete (%s)", type(exc).__name__)
        return result
    finally:
        if owns_client and client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=timeout)
            except Exception:
                pass


def health_status_text(status: str, language: str) -> str:
    return {
        "session_valid": ui_text(language, "保存的会话有效", "Saved session is authorized"),
        "session_invalid": ui_text(language, "需要重新授权", "Reauthorization needed"),
        "restricted": ui_text(language, "Telegram 返回限制信号", "Telegram returned a restriction signal"),
        "deactivated": ui_text(language, "Telegram 返回账号停用信号", "Telegram reported account deactivation"),
        "banned": ui_text(language, "Telegram 返回封禁信号", "Telegram reported a ban"),
    }.get(status, ui_text(language, "未知 / 暂时无法读取", "Unknown / temporarily unavailable"))


async def account_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user_id = owner_id(update)
    language = store.get_language(user_id)
    accounts = store.list_accounts(user_id)
    if not accounts:
        await reply_ui_text(
            update.effective_message,
            ui_text(language, "目前没有已添加的账号。", "You have no added accounts yet."),
            reply_markup=menu_for_user(user_id),
        )
        return

    await reply_ui_text(
        update.effective_message,
        ui_text(language, "正在只读检查已添加账号的会话与安全状态…", "Checking saved sessions and security status (read-only)…"),
    )
    semaphore = asyncio.Semaphore(ACCOUNT_HEALTH_CHECK_CONCURRENCY)

    async def inspect_one(account: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        async with semaphore:
            try:
                health = await inspect_account_health(user_id, account, include_authorizations=True)
            except Exception as exc:
                log.info("Status overview item unavailable (%s)", type(exc).__name__)
                health = {"status": "unknown", "twofa": None, "display_name": None, "restriction": "unknown", "device_count": None}
            return account, health

    results = await asyncio.gather(*(inspect_one(account) for account in accounts))
    store.audit(user_id, "account_status_viewed", None, "read-only status overview")
    blocks: list[str] = []
    for account, status in results:
        name = status.get("display_name") or account.get("label") or ui_text(language, "未命名", "Unnamed")
        added_at = account.get("created_at")
        try:
            added = datetime.fromtimestamp(float(added_at), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        except (TypeError, ValueError, OSError):
            added = ui_text(language, "未知", "Unknown")
        twofa = (
            ui_text(language, "已开启", "Enabled") if status.get("twofa") is True else
            ui_text(language, "未开启", "Not enabled") if status.get("twofa") is False else
            ui_text(language, "未知", "Unknown")
        )
        restriction = {
            "reported": ui_text(language, "Telegram 已返回限制标志", "Telegram returned a restriction flag"),
            "not_reported": ui_text(language, "未返回账号级限制标志", "No account-level restriction flag returned"),
        }.get(status.get("restriction"), ui_text(language, "未知 / 未提供", "Unknown / not provided"))
        device_count = status.get("device_count")
        devices = str(device_count) if device_count is not None else ui_text(language, "未知", "Unknown")
        blocks.append(
            ui_text(
                language,
                "👤 #{id} {name}\n手机号：{phone}\n添加时间：{added}\n会话：{session}\n2FA：{twofa}\n授权设备数：{devices}\n限制状态：{restriction}",
                "👤 #{id} {name}\nPhone: {phone}\nAdded: {added}\nSession: {session}\n2FA: {twofa}\nAuthorizations: {devices}\nRestriction: {restriction}",
            ).format(
                id=account["id"], name=name, phone=account["phone"], added=added,
                session=health_status_text(status.get("status", "unknown"), language),
                twofa=twofa, devices=devices, restriction=restriction,
            )
        )

    intro = ui_text(language, "📋 账号状态总览（添加时间不是 Telegram 注册日期）", "📋 Account status (Added time is not Telegram's registration date)")
    note = ui_text(
        language,
        "\n\n说明：会话有效只表示此保存会话当前可访问，不代表手机在线或账号没有私聊/加群限制。只有 Telegram 明确返回的限制标志才会显示；未返回的数据标为未知。设备详情与登录时间/IP/地区请用 /devices 查看。",
        "\n\nNote: an authorized saved session does not mean the phone is online or that private messaging/group joining is unrestricted. Only restriction signals explicitly returned by Telegram are shown; unavailable data is marked unknown. Use /devices for authorization details, login/active time, IP, and region.",
    )
    parts: list[str] = []
    current = intro
    for block in blocks:
        if len(current) + len(block) + len(note) + 2 > 3500 and current != intro:
            parts.append(current)
            current = intro
        current += "\n\n" + block
    parts.append(current + note)
    for part in parts:
        await reply_ui_text(update.effective_message, part, reply_markup=menu_for_user(user_id))


async def search_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    flows[owner_id(update)] = Flow(state="search")
    await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '发送手机号片段、备注或分组名进行搜索。/cancel 取消。', 'Send part of a phone number, a note, or a group name to search. Send /cancel to cancel.'))


async def account_picker_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not await require_callback_access(update, query, context.bot):
        return
    parsed = parse_picker_callback(query.data)
    if not parsed:
        await query.answer(ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '这个账号选择按钮无效或已过期。', 'This account-selection button is invalid or has expired.'), show_alert=True)
        return
    action, account_id = parsed
    await query.answer(ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '正在查询…', 'Querying…'))
    if query.message:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
    message = query.message
    if not message:
        return
    user_id = owner_id(update)
    if action == "devices":
        await show_devices(user_id, account_id, message)
    elif action == "twofa":
        await show_twofa(user_id, account_id, message)
    elif action == "code":
        await show_login_code(user_id, account_id, message)


async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    query = " ".join(context.args).strip()
    if not query:
        await search_prompt(update, context)
        return
    await run_search(update, query)


async def run_search(update: Update, query: str) -> None:
    owner = owner_id(update)
    q = query.casefold()
    hits = [r for r in store.list_accounts(owner) if q in (r["phone"] + " " + (r["label"] or "") + " " + (r["group_name"] or "")).casefold()]
    store.audit(owner, "account_search", None, "search performed")
    language = store.get_language(owner)
    await reply_ui_text(update.effective_message,
        ui_text(language, '🔎 搜索结果', '🔎 Search results') + "\n" + ("\n".join(format_account(r, language) for r in hits) if hits else ui_text(language, '没有匹配的账号。', 'No matching accounts.')),
        reply_markup=menu_for_user(owner_id(update)),
    )


async def settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    on = store.alerts_enabled(owner_id(update))
    state = ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '开启', 'On') if on else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '关闭', 'Off')
    rows = store.list_accounts(owner_id(update))
    health = ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '暂无账号', 'No accounts yet')
    if rows:
        health = ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '你有 {0} 个已添加账号。不会生成综合健康分；可用 /status 查看可验证状态，/devices 查看授权详情。', 'You have {0} added accounts. No overall health score is generated; use /status for verifiable signals and /devices for authorization details.').format(len(rows))
    await reply_ui_text(update.effective_message,
        ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '🔔 安全通知：{0}\n{1}\n\n设置命令：/notify_on 或 /notify_off。开启后会监测新设备登录，并在 Telegram 官方服务对话 777000 收到可识别的登录码时私聊发送；不会转发其他通知正文。/code 可手动查询最近 15 分钟的官方登录码。', "🔔 Safety alerts: {0}\n{1}\n\nUse /notify_on or /notify_off. When enabled, the bot watches for new device logins and privately sends recognizable login codes received from Telegram service chat 777000; other service-message text is not forwarded. Use /code to check for a recent official login code from the last 15 minutes." ).format(state, health),
        reply_markup=menu_for_user(owner_id(update)),
    )


def auto_account_picker(rows: list[dict[str, Any]], language: str) -> InlineKeyboardMarkup:
    keyboard = [[make_inline_button("👤 " + format_account(row, language), callback_data=f"auto:acct:{row['id']}")] for row in rows]
    return InlineKeyboardMarkup(keyboard)


def auto_settings_keyboard(
    account_id: int, enabled: bool, notifications_enabled: bool, contextual_replies_enabled: bool, language: str
) -> InlineKeyboardMarkup:
    if language == "en":
        toggle_label = "🔁 Turn auto-reply off" if enabled else "🔁 Turn auto-reply on"
        edit_label, recent_label, back_label = "⚙️ Change reply message", "🗂 Recent replies", "⬅️ Back to accounts"
        notifications_label = "🔔 Turn notifications off" if notifications_enabled else "🔔 Turn notifications on"
        context_label = "💬 Turn AI context off" if contextual_replies_enabled else "💬 Turn AI context on"
    else:
        toggle_label = ui_text(language, '🔁 关闭自动回复', '🔁 Turn auto-reply off') if enabled else ui_text(language, '🔁 开启自动回复', '🔁 Turn auto-reply on')
        edit_label, recent_label, back_label = ui_text(language, '⚙️ 修改回复内容', '⚙️ Change reply message'), ui_text(language, '🗂 查看最近回复', '🗂 Recent replies'), ui_text(language, '⬅️ 返回账号列表', '⬅️ Back to accounts')
        notifications_label = ui_text(language, '🔔 关闭账号通知', '🔔 Turn notifications off') if notifications_enabled else ui_text(language, '🔔 开启账号通知', '🔔 Turn notifications on')
        context_label = ui_text(language, '💬 关闭 AI 上下文', '💬 Turn AI context off') if contextual_replies_enabled else ui_text(language, '💬 开启 AI 上下文', '💬 Turn AI context on')
    return InlineKeyboardMarkup(
        [
            [make_inline_button(toggle_label, callback_data=f"auto:toggle:{account_id}")],
            [make_inline_button(context_label, callback_data=f"auto:context:{account_id}")],
            [make_inline_button(notifications_label, callback_data=f"auto:notifications:{account_id}")],
            [make_inline_button(edit_label, callback_data=f"auto:content:{account_id}")],
            [make_inline_button(recent_label, callback_data=f"auto:recent:{account_id}")],
            [make_inline_button(back_label, callback_data="auto:list")],
        ]
    )


def auto_scene_keyboard(account_id: int, language: str) -> InlineKeyboardMarkup:
    labels = scene_labels(language)
    icons = {"welcome": "👤", "night": "🔔", "busy": "⚙️", "sales": "🗂", "offline": "💬"}
    rows = [
        [make_inline_button(f"{icons.get(scene, '💬')} {label}", callback_data=f"auto:edit:{account_id}:{scene}")]
        for scene, label in labels.items()
    ]
    rows.append([make_inline_button(ui_text(language, '⬅️ 返回设置', '⬅️ Back to settings'), callback_data=f"auto:acct:{account_id}")])
    return InlineKeyboardMarkup(rows)


async def auto_reply_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    owner = owner_id(update)
    language = store.get_language(owner)
    rows = store.list_accounts(owner)
    if not rows:
        text = "Add your own Telegram account first." if language == "en" else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '先添加本人账号，再开启自动回复。', 'Add your own account first, then turn on auto-reply.')
        await reply_ui_text(update.effective_message, text, reply_markup=menu_for_user(owner))
        return
    prompt = "Choose an account. Auto-reply is OFF until you turn it on." if language == "en" else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '选择账号。自动回复默认关闭，需你手动开启。', 'Choose an account. Auto-reply is off by default; you must turn it on manually.')
    await reply_ui_text(update.effective_message,
        "🤖 Auto-reply\n" + prompt if language == "en" else "🤖 自动回复\n" + prompt,
        reply_markup=auto_account_picker(rows, language),
    )


async def show_auto_reply_settings(message: Any, owner: int, account_id: int) -> None:
    config = store.get_auto_reply_settings(owner, account_id)
    row = store.get_account(owner, account_id)
    if not config or not row:
        await reply_ui_text(message, "Account not found." if store.get_language(owner) == "en" else "没有找到你的这个账号。")
        return
    language = store.get_language(owner)
    status = ("ON" if config["enabled"] else "OFF") if language == "en" else ("已开启" if config["enabled"] else "已关闭")
    reply_type = ("Custom message" if config["simple_reply"] else "Default message") if language == "en" else ("自定义内容" if config["simple_reply"] else "默认内容")
    notifications_enabled = has_account_notifications(config)
    notifications_status = ("ON" if notifications_enabled else "OFF") if language == "en" else ("已开启" if notifications_enabled else "已关闭")
    contextual_status = ("ON" if config["contextual_replies"] else "OFF") if language == "en" else ("已开启" if config["contextual_replies"] else "已关闭")
    if language == "en":
        text = (
            f"🤖 Auto-reply · account #{account_id} ({Store.mask_phone(row['phone'])})\n"
            f"Status: {status}\nReply: {reply_type}\n"
            f"AI context for existing chats: {contextual_status}; new contacts use the fixed message.\n"
            f"Owner alerts (new private messages, sent replies, new logins): {notifications_status}\n"
            "When it replies: at night or when you have not replied for a while.\n\n"
            "It sends messages from this account, only in private chats. It skips groups and bots.\n"
            "Owner alerts contain no private-message text or login codes.\n"
            "Received message text is not stored. If you send a message yourself, auto-reply pauses."
        )
    else:
        text = (
            f"🤖 自动回复 · 账号 #{account_id}（{Store.mask_phone(row['phone'])}）\n"
            f"状态：{status}\n回复内容：{reply_type}\n"
            f"已有私聊的 AI 上下文回复：{contextual_status}；新联系人始终使用固定文案。\n"
            f"账号所有者通知（新私聊、已发送自动回复、新登录）：{notifications_status}\n"
            "触发方式：夜间或一段时间没回复时自动回复。\n\n"
            "会由这个账号发消息，只处理私聊，不回复群组或机器人。\n"
            "所有者通知不含私信正文或登录验证码。\n"
            "不会保存收到的消息内容；你手动发消息后会暂停自动回复。"
        )
    await reply_ui_text(message,
        text,
        reply_markup=auto_settings_keyboard(
            account_id, config["enabled"], notifications_enabled, config["contextual_replies"], language
        ),
    )


async def auto_reply_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not await require_callback_access(update, query, context.bot):
        return
    data = (query.data or "").split(":")
    owner = owner_id(update)
    if len(data) < 2 or data[0] != "auto":
        await query.answer(ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '按钮无效或已过期。', 'The button is invalid or has expired.'), show_alert=True)
        return
    action = data[1]
    await query.answer()
    message = query.message
    if action == "list":
        if message:
            rows = store.list_accounts(owner)
            language = store.get_language(owner)
            if rows:
                prompt = "Choose an account:" if language == "en" else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '请选择账号：', 'Please choose an account:')
                await reply_ui_text(message, prompt, reply_markup=auto_account_picker(rows, language))
            else:
                await reply_ui_text(message, "No accounts added yet." if language == "en" else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '目前没有已添加的账号。', 'No accounts have been added yet.'))
        return
    if action == "all":
        count = store.set_auto_reply_all(owner, True)
        store.audit(owner, "auto_reply_manual_all_on", None, f"accounts={count}")
        for row in store.list_accounts(owner):
            session = store.get_session(owner, row["id"])
            if session:
                start_monitor(owner, row["id"], session, context.application)
        if message:
            await reply_ui_text(message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '已将 {0} 个账号切换为手动自动模式。人工接管某个账号后，该账号会暂停。', 'Switched {0} accounts to manual auto mode. When you take over an account manually, auto-reply for that account pauses.').format(count))
        return
    if len(data) < 3 or not data[2].isdigit():
        if message:
            await reply_ui_text(message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '账号选择无效或已过期。', 'The account selection is invalid or has expired.'))
        return
    account_id = int(data[2])
    config = store.get_auto_reply_settings(owner, account_id)
    if not config:
        if message:
            await reply_ui_text(message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '没有找到你的这个账号。', 'This account was not found.'))
        return
    if action == "acct":
        if message:
            await show_auto_reply_settings(message, owner, account_id)
        return
    if action == "context":
        enabled = not config["contextual_replies"]
        if enabled and not DEEPSEEK_API_KEY:
            if message:
                await reply_ui_text(message,
                    ui_text(
                        store.get_language(owner),
                        '未配置 DeepSeek API 密钥，无法开启 AI 上下文回复。',
                        'DeepSeek API key is not configured, so AI context replies cannot be enabled.',
                    )
                )
            return
        config["contextual_replies"] = enabled
        store.save_auto_reply_config(owner, account_id, config)
        store.audit(owner, "contextual_replies_enabled" if enabled else "contextual_replies_disabled", account_id, "per-account AI context")
        if message:
            await show_auto_reply_settings(message, owner, account_id)
        return
    if action == "notifications":
        enabled = not has_account_notifications(config)
        config.update({key: enabled for key in AUTO_NOTIFICATION_KEYS})
        store.save_auto_reply_config(owner, account_id, config)
        store.audit(owner, "account_notifications_enabled" if enabled else "account_notifications_disabled", account_id, "per-account alerts")
        if enabled:
            session = store.get_session(owner, account_id)
            if session:
                start_monitor(owner, account_id, session, context.application)
        else:
            await stop_monitor_if_unused(owner, account_id)
        if message:
            await show_auto_reply_settings(message, owner, account_id)
        return
    if action == "toggle":
        enabled = not config["enabled"]
        store.set_auto_reply_enabled(owner, account_id, enabled, manual_auto=False)
        store.audit(owner, "auto_reply_enabled" if enabled else "auto_reply_disabled", account_id, "per-account setting")
        if enabled:
            session = store.get_session(owner, account_id)
            if session:
                start_monitor(owner, account_id, session, context.application)
        else:
            await stop_monitor_if_unused(owner, account_id)
        if message:
            await show_auto_reply_settings(message, owner, account_id)
        return
    if action == "templates":
        if message:
            language = store.get_language(owner)
            await reply_ui_text(message, ui_text(language, '选择要编辑的场景模板：', 'Choose the scene template to edit:'), reply_markup=auto_scene_keyboard(account_id, language))
        return
    if action == "content":
        auto_flows[owner] = AutoFlow(state="simple_reply", account_id=account_id)
        if message:
            if store.get_language(owner) == "en":
                prompt = "Send the reply message (up to 1,000 characters). Send “default” to restore the built-in replies, or /cancel to stop."
            else:
                prompt = ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '请发送自动回复内容（最多 1000 字）。发送“默认”可恢复默认话术，/cancel 可取消。', 'Send the auto-reply content (up to 1,000 characters). Send “默认” to restore the default wording, or /cancel to cancel.')
            await reply_ui_text(message, prompt)
        return
    if action == "edit" and len(data) == 4 and data[3] in SCENE_LABELS:
        auto_flows[owner] = AutoFlow(state="template", account_id=account_id, scene=data[3])
        if message:
            language = store.get_language(owner)
            await reply_ui_text(message,
                ui_text(language, '请发送“{0}”模板（最多 1000 字）。可用变量：{{name}}、{{time}}、{{product}}。发送 /cancel 取消。', 'Send the “{0}” template (up to 1,000 characters). Available variables: {{name}}, {{time}}, {{product}}. Send /cancel to cancel.').format(scene_labels(language)[data[3]])
            )
        return
    if action == "limits":
        auto_flows[owner] = AutoFlow(state="thresholds", account_id=account_id)
        if message:
            await reply_ui_text(message,
                ui_text(
                    update.effective_user and store.get_language(update.effective_user.id) or "zh",
                    '当前：空闲 {0} 分钟、队列阈值 {1}（0 关闭队列触发）、夜间 {2:02d}:00–{3:02d}:00。\n发送 4 个数字：空闲分钟数 队列阈值 夜间开始小时 结束小时；例如：1 0 0 0。有效范围：空闲 1–1440 分钟、队列 0–100 条（0 关闭队列触发）、小时 0–23；夜间开始和结束设成同一小时可关闭夜间触发。发送 /cancel 取消。',
                    'Current: idle {0} minutes, queue threshold {1} (0 disables the queue trigger), nighttime {2:02d}:00–{3:02d}:00.\nSend 4 numbers: idle minutes, queue threshold, nighttime start hour, end hour; for example: 1 0 0 0. Valid ranges: idle 1–1,440 minutes, queue 0–100 (0 disables the queue trigger), hours 0–23; use the same start/end hour to disable nighttime triggering. Send /cancel to cancel.',
                ).format(config['idle_minutes'], config['queue_threshold'], config['start_hour'], config['end_hour'])
            )
        return
    if action == "product":
        auto_flows[owner] = AutoFlow(state="product", account_id=account_id)
        if message:
            await reply_ui_text(message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '请发送 {product} 要替换成的产品/品牌名称（最多 120 字）；发送“清空”可移除。发送 /cancel 取消。', 'Send the product/brand name to replace {product} (up to 120 characters); send “清空” to remove it. Send /cancel to cancel.'))
        return
    if action == "mode" and len(data) == 4 and data[3] in {"auto", "sales"}:
        config["scene_mode"] = data[3]
        store.save_auto_reply_config(owner, account_id, config)
        store.audit(owner, "auto_reply_scene_mode_changed", account_id, data[3])
        if message:
            await show_auto_reply_settings(message, owner, account_id)
        return
    if action == "recent":
        items = store.list_auto_reply_messages(owner, account_id, 20)
        language = store.get_language(owner)
        if not items:
            result = f"No auto-replies yet for account #{account_id}." if language == "en" else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '账号 #{0} 暂无自动回复记录。', 'There are no auto-reply records yet for account #{0}.').format(account_id)
        else:
            lines = []
            for item in items:
                when = datetime.fromtimestamp(item["created_at"], timezone.utc).strftime("%m-%d %H:%M UTC")
                label = scene_labels(language).get(item["scene"], item["scene"] or ui_text(language, '离线', 'Offline'))
                if language == "en":
                    lines.append(f"• Chat {item['peer_id']} · message #{item['message_id']} · {label} · {when}")
                else:
                    lines.append(ui_text(language, '• auto=1 · 对话 {0} · Telegram 消息 #{1} · {2} · {3}', '• auto=1 · Chat {0} · Telegram message #{1} · {2} · {3}').format(item['peer_id'], item['message_id'], label, when))
            heading = f"Recent auto-replies for account #{account_id} (message text is not stored):\n" if language == "en" else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '账号 #{0} 最近自动回复（正文未保存）：\n', 'Recent auto-replies for account #{0} (message text is not stored):\n').format(account_id)
            result = heading + "\n".join(lines)
        if message:
            await reply_ui_text(message, result)
        return
    return


async def auto_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user = owner_id(update)
    count = store.set_auto_reply_all(user, True)
    for row in store.list_accounts(user):
        session = store.get_session(user, row["id"])
        if session:
            start_monitor(user, row["id"], session, context.application)
    store.audit(user, "auto_reply_manual_all_on", None, f"accounts={count}")
    await reply_ui_text(update.effective_message,
        ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '已将 {0} 个账号切换为手动自动模式。任一账号人工发消息后，该账号会立即暂停自动回复。', 'Switched {0} accounts to manual auto mode. After you send a message from any account manually, auto-reply for that account pauses immediately.').format(count),
        reply_markup=menu_for_user(owner_id(update)),
    )


async def auto_all_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user = owner_id(update)
    count = store.set_auto_reply_all(user, False)
    for row in store.list_accounts(user):
        await stop_monitor_if_unused(user, row["id"])
    store.audit(user, "auto_reply_all_off", None, f"accounts={count}")
    await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '已关闭 {0} 个账号的自动回复。', 'Auto-reply has been turned off for {0} accounts.').format(count), reply_markup=menu_for_user(owner_id(update)))


async def notify_on(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user = owner_id(update)
    store.set_alerts(user, True)
    for row in store.list_accounts(user):
        session = store.get_session(user, row["id"])
        if session:
            start_monitor(user, row["id"], session, context.application)
    await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '安全通知已开启。新设备登录会逐次提醒；Telegram 官方服务对话 777000 发来的可识别登录验证码会私聊发送，其他消息正文不会转发。机器人不能生成验证码，也不能侦测另一台设备单独退出登录。', 'Safety alerts are on. You will be notified of detected new device logins, and recognizable login codes from Telegram service chat 777000 will be sent privately; other message text is not forwarded. The bot cannot generate codes or detect when another device alone is logged out.'), reply_markup=menu_for_user(owner_id(update)))


async def notify_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user = owner_id(update)
    store.set_alerts(user, False)
    for row in store.list_accounts(user):
        await stop_monitor_if_unused(user, row["id"])
    await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '全局安全通知已关闭；单独启用的账号级通知可能仍会发送。', 'Global safety alerts are now off; account-level notifications enabled separately may still be sent.'), reply_markup=menu_for_user(owner_id(update)))


async def stop_monitor_if_unused(user_id: int, account_id: int) -> None:
    config = store.get_auto_reply_settings(user_id, account_id)
    if store.alerts_enabled(user_id) or account_id in store.active_auto_reply_account_ids(user_id) or has_account_notifications(config):
        return
    pair = (user_id, account_id)
    if pair in monitors:
        client, task = monitors.pop(pair)
        if task and not task.done():
            task.cancel()
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


def start_monitor(user_id: int, account_id: int, session: str, application: Application) -> None:
    key = (user_id, account_id)
    auto_enabled = account_id in store.active_auto_reply_account_ids(user_id)
    notification_enabled = has_account_notifications(store.get_auto_reply_settings(user_id, account_id))
    if key in monitors or not (store.alerts_enabled(user_id) or auto_enabled or notification_enabled):
        return
    task = asyncio.create_task(watch_account(user_id, account_id, session, application, key))
    # A placeholder client is replaced as soon as the coroutine connects.
    monitors[key] = (None, task)  # type: ignore[arg-type]


def notification_account_label(user_id: int, account_id: int) -> str:
    row = store.get_account(user_id, account_id)
    return Store.mask_phone(row["phone"]) if row else f"#{account_id}"


async def send_owner_notification(application: Application | None, user_id: int, text: str) -> bool:
    if application is None:
        return False
    try:
        await send_ui_message(application.bot, chat_id=user_id, text=text)
        return True
    except Exception as exc:
        log.info("Owner notification failed (%s)", type(exc).__name__)
        return False


def extract_telegram_login_code(text: str) -> str | None:
    """Extract only codes labeled as Telegram login codes; never retain the source text."""
    if not text:
        return None
    patterns = (
        r"(?i)\b(?:telegram\s+)?login\s+code\s*[:：]?\s*([0-9]{5,8})\b",
        r"(?i)\bcode\s+to\s+(?:log|sign)\s+in(?:\s+to\s+telegram)?\s*[:：]?\s*([0-9]{5,8})\b",
        r"(?i)\btelegram\s+code\s*[:：]?\s*([0-9]{5,8})\b",
        r"(?:登录|登陆|登入)(?:验证码|代码|码)?\s*(?:是|为|[:：])\s*([0-9]{5,8})\b",
        r"(?:验证码|登录码|登陆码)\s*(?:是|为|[:：])\s*([0-9]{5,8})\b",
        r"(?i)\bкод\s+для\s+входа(?:\s+в\s+telegram)?\s*[:：]?\s*([0-9]{5,8})\b",
        r"(?i)\bкод\s+telegram\s*[:：]?\s*([0-9]{5,8})\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return None


async def handle_login_code_notification(
    event: Any, user_id: int, account_id: int, application: Application | None
) -> bool:
    message = getattr(event, "message", None)
    if not message or getattr(message, "out", False):
        return False
    sender_id = getattr(event, "sender_id", None)
    if sender_id is None:
        sender_id = getattr(message, "sender_id", None)
    try:
        if int(sender_id) != 777000:
            return False
    except (TypeError, ValueError):
        return False
    if not store.get_account(user_id, account_id):
        return False
    config = store.get_auto_reply_settings(user_id, account_id)
    if not (store.alerts_enabled(user_id) or (config and config.get("notify_login_code"))):
        return False
    code = extract_telegram_login_code(str(getattr(message, "message", "") or ""))
    if not code:
        return False
    try:
        message_id = int(getattr(message, "id", 0) or 0)
    except (TypeError, ValueError):
        return False
    if message_id <= 0:
        return False
    key = (user_id, account_id, message_id)
    if key in login_code_notifications:
        return False
    label = notification_account_label(user_id, account_id)
    language = store.get_language(user_id)
    sent = await send_owner_notification(
        application,
        user_id,
        ui_text(
            language,
            '🔐 账号 {0} 收到 Telegram 官方登录验证码：{1}\n仅在你本人发起登录时使用，绝不要转发给任何人。',
            '🔐 Telegram login code for account {0}: {1}\nUse it only for a login you initiated; never forward it to anyone.',
        ).format(label, code),
    )
    if sent:
        login_code_notifications.add(key)
        if len(login_code_notifications) > 5000:
            login_code_notifications.clear()
            login_code_notifications.add(key)
        store.audit(user_id, "login_code_forwarded", account_id, "official login code privately forwarded")
    return sent


def authorization_device_label(authorization: Any, language: str = "zh") -> str:
    clean = lambda field, limit: " ".join(str(getattr(authorization, field, "") or "").split())[:limit]
    device = clean("device_model", 80)
    app_name = clean("app_name", 80)
    app_version = clean("app_version", 40)
    platform = clean("platform", 60)
    system_version = clean("system_version", 60)
    region = clean("region", 80)
    country = clean("country", 80)
    ip = clean("ip", 80)
    created = format_utc_timestamp(getattr(authorization, "date_created", None), language)
    active = format_utc_timestamp(getattr(authorization, "date_active", None), language)
    app = " ".join(part for part in (app_name, app_version) if part)
    platform_label = " ".join(part for part in (platform, system_version) if part)
    location = ", ".join(part for part in (region, country) if part)
    if language == "en":
        return (
            f"Device: {device or 'Unknown device'}; App: {app or 'not provided'}; "
            f"Platform: {platform_label or 'not provided'}; Logged in: {created}; Last active: {active}; "
            f"IP: {ip or 'not provided by Telegram'}; Region: {location or 'not provided by Telegram'}"
        )
    return (
        f"设备：{device or '未知设备'}；应用：{app or '未提供'}；"
        f"平台：{platform_label or '未提供'}；登录时间：{created}；最近活跃：{active}；"
        f"IP：{ip or 'Telegram 未提供'}；地区：{location or 'Telegram 未提供'}"
    )


async def check_new_device_authorizations(
    client: TelegramClient, user_id: int, account_id: int, application: Application
) -> bool:
    config = store.get_auto_reply_settings(user_id, account_id)
    if not config or not (config.get("notify_new_device") or store.alerts_enabled(user_id)):
        return False
    if not store.get_account(user_id, account_id):
        return False
    try:
        result = await asyncio.wait_for(
            client(functions.account.GetAuthorizationsRequest()),
            timeout=ACCOUNT_HEALTH_CHECK_RPC_TIMEOUT_SECONDS,
        )
        authorizations = list(getattr(result, "authorizations", []) or [])
        new_ids = store.update_authorization_snapshot(
            user_id,
            account_id,
            [getattr(item, "hash", 0) for item in authorizations],
        )
        if not new_ids:
            return False
        new_authorizations = []
        for item in authorizations:
            try:
                authorization_id = int(getattr(item, "hash", 0) or 0)
            except (TypeError, ValueError):
                continue
            if authorization_id in new_ids:
                new_authorizations.append(item)
        language = store.get_language(user_id)
        delivered_ids: set[int] = set()
        for item in new_authorizations:
            authorization_id = int(getattr(item, "hash", 0) or 0)
            label = f"#{account_id} ({notification_account_label(user_id, account_id)})"
            text = ui_text(
                language,
                '🔔 账号 {0} 检测到新授权：{1}。如非本人操作，请在 Telegram 官方设置中检查登录设备。',
                '🔔 Account {0}: new authorization detected. {1}. If this was not you, review active sessions in Telegram settings.',
            ).format(label, authorization_device_label(item, language))
            if not await send_owner_notification(application, user_id, text):
                # Keep prior and already-notified IDs; remove only undelivered IDs so polling retries them.
                keep_ids = []
                for authorization in authorizations:
                    try:
                        current_id = int(getattr(authorization, "hash", 0) or 0)
                    except (TypeError, ValueError):
                        continue
                    if current_id not in new_ids or current_id in delivered_ids:
                        keep_ids.append(current_id)
                store.update_authorization_snapshot(user_id, account_id, keep_ids)
                return False
            delivered_ids.add(authorization_id)
        recent_device_alerts[(user_id, account_id)] = time.monotonic()
        store.audit(user_id, "new_device_alert_sent", account_id, "new authorization detected")
        return True
    except FloodWaitError as exc:
        log.info("Authorization check deferred by Telegram FloodWait (%s seconds)", getattr(exc, "seconds", "unknown"))
    except Exception as exc:
        log.info("Authorization check failed (%s)", type(exc).__name__)
    return False


async def handle_new_authorization_update(
    client: TelegramClient, user_id: int, account_id: int, application: Application, _update: Any
) -> None:
    """Immediately re-check active authorizations when Telegram reports a new login."""
    await check_new_device_authorizations(client, user_id, account_id, application)


async def monitor_new_device_authorizations(
    client: TelegramClient, user_id: int, account_id: int, application: Application
) -> None:
    try:
        while True:
            await asyncio.sleep(NEW_DEVICE_FALLBACK_POLL_SECONDS)
            if not client.is_connected():
                return
            await check_new_device_authorizations(client, user_id, account_id, application)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.info("Authorization monitor ended (%s)", type(exc).__name__)


async def recent_private_context(client: TelegramClient, peer_id: int, current_message: Any) -> list[dict[str, str]] | None:
    """Read a bounded text-only slice from this private chat; never persist its contents."""
    try:
        recent = await client.get_messages(peer_id, limit=12)
    except Exception as exc:
        log.info("Private context lookup failed (%s)", type(exc).__name__)
        return None
    entries: list[dict[str, str]] = []
    seen_ids: set[int] = set()
    current_id = int(getattr(current_message, "id", 0) or 0)
    has_prior = False
    for item in reversed(list(recent or [])):
        message_id = int(getattr(item, "id", 0) or 0)
        if message_id and message_id in seen_ids:
            continue
        if message_id:
            seen_ids.add(message_id)
        if message_id != current_id:
            has_prior = True
        content = str(getattr(item, "message", "") or "").strip() or "[non-text message or attachment]"
        role = "assistant" if bool(getattr(item, "out", False)) else "user"
        entries.append({"role": role, "content": content[:800]})
    if current_id not in seen_ids:
        content = str(getattr(current_message, "message", "") or "").strip() or "[new incoming message or attachment]"
        entries.append({"role": "user", "content": content[:800]})
    if not has_prior:
        return None
    return entries[-10:]


async def handle_auto_reply_event(
    event: Any,
    user_id: int,
    account_id: int,
    client: TelegramClient,
    application: Application | None = None,
) -> None:
    message = getattr(event, "message", None)
    if not message or not getattr(event, "is_private", False):
        return
    try:
        peer_id = int(event.chat_id)
    except (TypeError, ValueError):
        return
    if peer_id == 777000:
        return
    marker_key = (account_id, peer_id)
    if getattr(message, "out", False):
        if marker_key in auto_sending_peers or store.is_auto_reply_message(user_id, account_id, peer_id, message.id):
            return
        store.record_auto_reply_human_outgoing(user_id, account_id, peer_id, message.id)
        return

    sender = None
    try:
        sender = await event.get_sender()
    except Exception:
        return
    if getattr(sender, "bot", False) or not getattr(message, "id", None):
        return

    config = store.get_auto_reply_settings(user_id, account_id)
    if not config:
        return
    notification_key = (account_id, peer_id, int(message.id))
    if config.get("notify_private_messages") and notification_key not in private_message_notifications:
        private_message_notifications.add(notification_key)
        if len(private_message_notifications) > 5000:
            private_message_notifications.clear()
        label = notification_account_label(user_id, account_id)
        language = store.get_language(user_id)
        await send_owner_notification(
            application,
            user_id,
            ui_text(
                language,
                '📩 账号 {0} 收到一条新私聊。为保护隐私，消息正文不会转发。',
                '📩 Account {0} received a new private message. The message text is not forwarded.',
            ).format(label),
        )
    if not config["enabled"]:
        return
    lock = auto_reply_locks.setdefault(marker_key, asyncio.Lock())
    async with lock:
        incoming = store.record_auto_reply_incoming(user_id, account_id, peer_id, message.id)
        if not incoming["accepted"]:
            return
        now = time.time()
        reason = offline_reason(
            config,
            enabled=config["enabled"],
            manual_auto=config["manual_auto"],
            last_human_at=config["last_human_at"],
            paused_until=config["paused_until"],
            pending_count=incoming["pending_count"],
            now=now,
        )
        if reason is None:
            return
        local = local_datetime(now, config["tz_offset"])
        local_day = local.strftime("%Y%m%d")
        if not store.claim_auto_reply(
            user_id,
            account_id,
            peer_id,
            cooldown_seconds=config["cooldown_seconds"],
            daily_cap=config["daily_cap"],
            local_day=local_day,
            now=now,
        ):
            return

        try:
            await asyncio.sleep(random.uniform(0.4, 1.2))
            # Recheck after the short delay: a human may have taken over meanwhile.
            latest = store.get_auto_reply_settings(user_id, account_id)
            pending = store.auto_reply_pending_count(user_id, account_id)
            if not latest:
                store.release_auto_reply_claim(account_id, peer_id, claimed_at=now, local_day=local_day)
                return
            reason = offline_reason(
                latest,
                enabled=latest["enabled"],
                manual_auto=latest["manual_auto"],
                last_human_at=latest["last_human_at"],
                paused_until=latest["paused_until"],
                pending_count=pending,
                now=time.time(),
            )
            if reason is None:
                store.release_auto_reply_claim(account_id, peer_id, claimed_at=now, local_day=local_day)
                return
            scene = choose_scene(
                latest,
                first_contact=incoming["first_contact"],
                manual_auto=latest["manual_auto"],
                now=time.time(),
            )
            template = latest.get("simple_reply") or latest["scenes"].get(scene) or latest["scenes"].get("offline", "稍后回复你。")
            name = " ".join(
                part for part in [getattr(sender, "first_name", ""), getattr(sender, "last_name", "")] if part
            ).strip() or "你好"
            text = None
            if latest.get("contextual_replies") and not incoming["first_contact"]:
                context_messages = await recent_private_context(client, peer_id, message)
                if context_messages:
                    text = await generate_contextual_reply(
                        context_messages,
                        api_key=DEEPSEEK_API_KEY,
                        model=DEEPSEEK_MODEL,
                    )
                # The owner may have sent a message while DeepSeek was drafting; never race them.
                latest_after_ai = store.get_auto_reply_settings(user_id, account_id)
                pending = store.auto_reply_pending_count(user_id, account_id)
                if not latest_after_ai or offline_reason(
                    latest_after_ai,
                    enabled=latest_after_ai["enabled"],
                    manual_auto=latest_after_ai["manual_auto"],
                    last_human_at=latest_after_ai["last_human_at"],
                    paused_until=latest_after_ai["paused_until"],
                    pending_count=pending,
                    now=time.time(),
                ) is None:
                    store.release_auto_reply_claim(account_id, peer_id, claimed_at=now, local_day=local_day)
                    return
                latest = latest_after_ai
            if not text:
                text = render_template(template, name=name, now=time.time(), config=latest)
            if not text:
                store.release_auto_reply_claim(account_id, peer_id, claimed_at=now, local_day=local_day)
                return
            auto_sending_peers.add(marker_key)
            sent = await client.send_message(peer_id, text)
            store.record_auto_reply_sent(user_id, account_id, peer_id, sent.id, scene)
            store.audit(user_id, "auto_reply_sent", account_id, f"scene={scene}; reason={reason}")
            if latest.get("notify_auto_reply_sent"):
                label = notification_account_label(user_id, account_id)
                language = store.get_language(user_id)
                await send_owner_notification(
                    application,
                    user_id,
                    ui_text(
                        language,
                        '✅ 账号 {0} 已发送一条自动回复。',
                        '✅ Account {0} sent an automatic reply.',
                    ).format(label),
                )
        except asyncio.CancelledError:
            store.release_auto_reply_claim(account_id, peer_id, claimed_at=now, local_day=local_day)
            raise
        except Exception as exc:
            store.release_auto_reply_claim(account_id, peer_id, claimed_at=now, local_day=local_day)
            log.info("Automatic reply failed (%s)", type(exc).__name__)
        finally:
            auto_sending_peers.discard(marker_key)


async def watch_account(user_id: int, account_id: int, session: str, application: Application, key: tuple[int, int]) -> None:
    client = TelegramClient(StringSession(session), API_ID, API_HASH)
    device_monitor_task: asyncio.Task | None = None
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return
        if key in monitors:
            monitors[key] = (client, asyncio.current_task())  # type: ignore[arg-type]

        config = store.get_auto_reply_settings(user_id, account_id)
        if config and (config.get("notify_new_device") or store.alerts_enabled(user_id)):
            async def on_authorization_update(update: Any) -> None:
                await handle_new_authorization_update(client, user_id, account_id, application, update)

            client.add_event_handler(on_authorization_update, events.Raw(types.UpdateNewAuthorization))
            # First observation establishes a quiet baseline; only later sessions alert.
            await check_new_device_authorizations(client, user_id, account_id, application)
            device_monitor_task = asyncio.create_task(
                monitor_new_device_authorizations(client, user_id, account_id, application)
            )

        async def on_service_message(event: Any) -> None:
            code_sent = await handle_login_code_notification(event, user_id, account_id, application)
            detailed_device_alert = await check_new_device_authorizations(client, user_id, account_id, application)
            if store.alerts_enabled(user_id) and store.get_account(user_id, account_id):
                recent = recent_device_alerts.get((user_id, account_id), 0.0)
                if code_sent or detailed_device_alert or time.monotonic() - recent < 300:
                    return
                try:
                    await send_ui_message(
                        application.bot,
                        chat_id=user_id,
                        text=ui_text(store.get_language(user_id), '🔔 账号 {0} 收到一条 Telegram 官方安全通知；为保护隐私，其他通知正文不会转发。', '🔔 Account {0} received an official Telegram security alert. Other message text is not forwarded to protect privacy.').format(notification_account_label(user_id, account_id)),
                    )
                    store.audit(user_id, "security_alert_sent", account_id, "service notification received")
                except Exception:
                    pass

        async def on_private_message(event: Any) -> None:
            await handle_auto_reply_event(event, user_id, account_id, client, application)

        client.add_event_handler(on_service_message, events.NewMessage(from_users=777000, incoming=True))
        client.add_event_handler(on_private_message, events.NewMessage(incoming=True))
        client.add_event_handler(on_private_message, events.NewMessage(outgoing=True))
        await client.run_until_disconnected()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.info("Security watcher ended (%s)", type(exc).__name__)
    finally:
        if device_monitor_task and not device_monitor_task.done():
            device_monitor_task.cancel()
            try:
                await device_monitor_task
            except asyncio.CancelledError:
                pass
        try:
            await asyncio.wait_for(
                client.disconnect(),
                timeout=ACCOUNT_HEALTH_CHECK_RPC_TIMEOUT_SECONDS,
            )
        except Exception:
            pass
        if monitors.get(key, (None, None))[1] is asyncio.current_task():
            monitors.pop(key, None)


async def audit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    user_id = owner_id(update)
    language = store.get_language(user_id)
    items = store.list_audit(user_id, 20)
    if not items:
        await reply_ui_text(update.effective_message, ui_text(language, '暂时没有操作记录。', 'There is no activity history yet.'), reply_markup=menu_for_user(user_id))
        return
    action_labels = {
        "accounts_viewed": ("查看账号", "Viewed accounts"),
        "qr_login_started": ("发起二维码登录", "Started QR login"),
        "auto_reply_simple_message_changed": ("修改自动回复内容", "Changed auto-reply message"),
        "auto_reply_template_changed": ("修改场景模板", "Changed scene template"),
        "auto_reply_product_changed": ("修改产品名称", "Changed product name"),
        "auto_reply_triggers_changed": ("修改自动回复条件", "Changed auto-reply conditions"),
        "login_code_checked": ("查询登录验证码", "Checked login code"),
        "devices_viewed": ("查看登录设备", "Viewed login devices"),
        "twofa_status_checked": ("查看两步验证状态", "Checked two-step verification"),
        "login_code_forwarded": ("私聊转发登录验证码", "Privately forwarded a login code"),
        "account_search": ("搜索账号", "Searched accounts"),
        "auto_reply_manual_all_on": ("开启全部账号手动自动模式", "Enabled manual auto mode for all accounts"),
        "auto_reply_enabled": ("开启自动回复", "Enabled auto-reply"),
        "auto_reply_disabled": ("关闭自动回复", "Disabled auto-reply"),
        "auto_reply_scene_mode_changed": ("修改自动回复场景模式", "Changed auto-reply scene mode"),
        "auto_reply_all_off": ("关闭全部账号自动回复", "Disabled auto-reply for all accounts"),
        "auto_reply_sent": ("发送自动回复", "Sent an auto-reply"),
        "security_alert_sent": ("收到安全提醒", "Received a security alert"),
        "new_device_alert_sent": ("新设备登录提醒", "New device login alert"),
        "account_notifications_enabled": ("开启账号提醒", "Enabled account alerts"),
        "account_notifications_disabled": ("关闭账号提醒", "Disabled account alerts"),
    }
    lines = []
    for item in items:
        when = datetime.fromtimestamp(item["created_at"], timezone.utc).strftime("%m-%d %H:%M UTC")
        suffix = ui_text(language, ' · 账号 #{0}', ' · Account #{0}').format(item['account_id']) if item["account_id"] else ""
        labels = action_labels.get(item["action"], (item["action"].replace("_", " "), item["action"].replace("_", " ").capitalize()))
        lines.append(f"• {when} · {ui_text(language, *labels)}{suffix}")
    heading = ui_text(language, '🧾 最近操作记录（只记录动作，不含验证码或密码）', '🧾 Recent activity (actions only; no verification codes or passwords)')
    await reply_ui_text(update.effective_message, heading + "\n" + "\n".join(lines), reply_markup=menu_for_user(user_id))


async def trash(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    rows = [r for r in store.list_accounts(owner_id(update), include_deleted=True) if r["deleted_at"]]
    language = store.get_language(owner_id(update))
    if not rows:
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '回收站为空。删除账号使用 /delete 账号ID；恢复使用 /restore 账号ID。', 'The trash is empty. To delete an account, use /delete account ID; to restore one, use /restore account ID.'), reply_markup=menu_for_user(owner_id(update)))
        return
    await reply_ui_text(update.effective_message,
        ui_text(language, '🗑 回收站（仅你可见）', '🗑 Trash (visible only to you)') + "\n"
        + "\n".join(format_account(r, language) for r in rows)
        + "\n\n" + ui_text(language, '恢复：/restore 账号ID', 'Restore: /restore account ID'),
        reply_markup=menu_for_user(owner_id(update)),
    )


async def delete_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    if not context.args or not context.args[0].isdigit():
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '格式：/delete 账号ID（移入回收站，可恢复）', 'Format: /delete account ID (moves it to the trash; can be restored)'))
        return
    user, account_id = owner_id(update), int(context.args[0])
    ok = store.delete_account(user, account_id)
    pair = (user, account_id)
    if pair in monitors:
        client, task = monitors.pop(pair)
        task.cancel()
        if client:
            await client.disconnect()
    await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '账号已移入回收站；会话仍加密保留，可用 /restore 恢复。', 'The account was moved to the trash; its session is still retained in encrypted form and can be restored with /restore.') if ok else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '没有找到你的这个账号。', 'This account was not found.'), reply_markup=menu_for_user(owner_id(update)))


async def restore_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    if not context.args or not context.args[0].isdigit():
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '格式：/restore 账号ID', 'Format: /restore account ID'))
        return
    user, account_id = owner_id(update), int(context.args[0])
    ok = store.restore_account(user, account_id)
    if ok and (
        store.alerts_enabled(user)
        or account_id in store.active_auto_reply_account_ids(user)
        or has_account_notifications(store.get_auto_reply_settings(user, account_id))
    ):
        session = store.get_session(user, account_id)
        if session:
            start_monitor(user, account_id, session, context.application)
    await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '账号已恢复。', 'The account has been restored.') if ok else ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '回收站中没有找到你的这个账号。', 'That account was not found in your trash.'), reply_markup=menu_for_user(owner_id(update)))


async def rename_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    language = store.get_language(owner_id(update))
    if len(context.args) < 2 or not context.args[0].isdigit():
        await reply_ui_text(update.effective_message, ui_text(language, '格式：/rename 账号ID 新备注', 'Format: /rename account ID new label'))
        return
    account_id = int(context.args[0])
    label = " ".join(context.args[1:]).strip()
    ok = store.update_label(owner_id(update), account_id, label)
    await reply_ui_text(update.effective_message, ui_text(language, '账号备注已更新。', 'Account label updated.') if ok else ui_text(language, '没有找到你的这个账号。', 'This account was not found.'), reply_markup=menu_for_user(owner_id(update)))


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private(update, context.bot):
        return
    if store.get_language(owner_id(update)) == "en":
        text = (
            "Commands\n/accounts — my accounts\n/add — add your own account with a phone verification code (where Telegram allows)\n"
            "/resend — manually request the next code-delivery method after Telegram's wait\n/code — check a recent official Telegram login code for an added account\n/qr — add your own Telegram account by QR login\n"
            "If it expires, tap Refresh QR code below the image; no need to restart consent.\n"
            "/groups, /group_create, /move — manage account groups\n/rename — rename an account\n"
            "/devices — Telegram authorization details\n/status — account/session status, 2FA and restriction signals\n/2fa — 2FA status\n/search — find an account\n/trash, /delete, /restore — manage deleted accounts\n"
            "/autoreply — simple per-account auto-reply settings\n/language — switch Chinese/English\n"
            "/notify_on, /notify_off — security alerts, new-device alerts, and official login-code forwarding\n/audit — activity\n/cancel — cancel the current step\n\n"
            "Before first use, complete a one-time human check and join the official channel."
            " Auto-reply is off by default, works only in private chats, and never stores incoming message text."
        )
    else:
        text = (
            "命令说明\n/accounts — 我的账号\n/add — 在 Telegram 允许时用手机号验证码添加本人账号\n"
            "/resend — 按 Telegram 等待时间手动请求下一投递通道\n/code — 查询已添加账号最近收到的官方登录验证码\n/qr — 扫描二维码添加本人账号\n"
            "二维码过期时，点击图片下方“刷新二维码”即可继续，无需重新确认。\n"
            "/groups、/group_create、/move — 管理账号分组\n/rename — 修改账号备注\n"
            "/devices — Telegram 授权设备详情\n/status — 账号会话、2FA 和限制信号总览\n/2fa — 2FA 状态\n/search — 搜索账号\n/trash、/delete、/restore — 管理已删除账号\n"
            "/autoreply — 简单的逐账号自动回复设置\n/language — 切换中文/English\n"
            "/notify_on、/notify_off — 安全通知、新设备提醒和官方登录验证码转发\n/audit — 操作记录\n/cancel — 取消当前步骤\n\n"
            "首次使用需完成一次人机验证并加入官方频道。自动回复默认关闭，只处理私聊，不保存收到的消息正文。"
        )
    await reply_ui_text(update.effective_message, text, reply_markup=menu_for_user(owner_id(update)))


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await require_private(update, context.bot):
        await reply_ui_text(update.effective_message, ui_text(update.effective_user and store.get_language(update.effective_user.id) or "zh", '未知命令，请发送 /help。', 'Unknown command. Please send /help.'), reply_markup=menu_for_user(owner_id(update)))


HEALTH_ALERT_STATES = {"session_invalid", "restricted", "deactivated", "banned"}


def health_alerts_enabled(user_id: int, account_id: int) -> bool:
    config = store.get_auto_reply_settings(user_id, account_id)
    return bool(store.alerts_enabled(user_id) or (config and config.get("notify_new_device")))


async def check_account_health_transition(
    application: Application, user_id: int, account: dict[str, Any], semaphore: asyncio.Semaphore
) -> None:
    async with semaphore:
        result = await inspect_account_health(user_id, account)
    status = result.get("status", "unknown")
    if status not in HEALTH_ALERT_STATES | {"session_valid"}:
        return

    account_id = int(account["id"])
    saved = store.get_account_health_status(user_id, account_id)
    previous = saved.get("status") if saved else None
    changed = previous != status
    if changed and health_alerts_enabled(user_id, account_id) and (
        status in HEALTH_ALERT_STATES or previous in HEALTH_ALERT_STATES
    ):
        language = store.get_language(user_id)
        label = f"#{account_id} ({notification_account_label(user_id, account_id)})"
        if status == "session_valid":
            text = ui_text(
                language,
                "✅ 账号 {0} 的保存会话已恢复可用。此状态不代表手机当前在线。",
                "✅ Account {0}'s saved session is authorized again. This does not mean the phone is currently online.",
            ).format(label)
        elif status == "session_invalid":
            text = ui_text(
                language,
                "⚠️ 账号 {0} 的保存会话已失效或需要重新授权；请检查 Telegram 官方客户端。",
                "⚠️ Account {0}'s saved session is no longer authorized or needs reauthorization; check the official Telegram app.",
            ).format(label)
        elif status == "restricted":
            text = ui_text(
                language,
                "⚠️ Telegram 对账号 {0} 返回了明确的限制信号。此信号本身不能说明哪些功能受限，请在官方客户端核实。",
                "⚠️ Telegram returned an explicit restriction signal for account {0}. This alone does not show which features are limited; verify in the official app.",
            ).format(label)
        elif status == "banned":
            text = ui_text(
                language,
                "⚠️ Telegram 返回账号或号码被封禁的信号（{0}）。请在官方客户端核实。",
                "⚠️ Telegram returned an account or phone-number ban signal for {0}. Verify in the official app.",
            ).format(label)
        else:
            text = ui_text(
                language,
                "⚠️ Telegram 返回账号 {0} 已停用的信号。请在官方客户端核实。",
                "⚠️ Telegram reported account {0} as deactivated. Verify in the official app.",
            ).format(label)
        if not await send_owner_notification(application, user_id, text):
            return
        store.audit(user_id, "account_health_alert_sent", account_id, f"status transition: {previous or 'initial'} -> {status}")

    store.update_account_health_status(user_id, account_id, status)


async def run_daily_account_health_checks(application: Application) -> None:
    semaphore = asyncio.Semaphore(ACCOUNT_HEALTH_CHECK_CONCURRENCY)
    checks = [
        check_account_health_transition(application, user_id, account, semaphore)
        for user_id in store.active_owner_ids()
        for account in store.list_accounts(user_id)
    ]
    results = await asyncio.gather(*checks, return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            log.warning("Scheduled account health check failed (%s)", type(result).__name__)


async def daily_account_health_monitor(application: Application) -> None:
    while True:
        try:
            await run_daily_account_health_checks(application)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Daily account health monitor failed (%s)", type(exc).__name__)
        await asyncio.sleep(ACCOUNT_HEALTH_CHECK_INTERVAL_SECONDS)


async def on_startup(application: Application) -> None:
    global account_health_task
    await verify_custom_emoji_support(application)
    # Restore only the per-account watchers needed for security alerts, auto replies, or account alerts.
    for user_id in store.active_owner_ids():
        auto_ids = set(store.active_auto_reply_account_ids(user_id))
        for row in store.list_accounts(user_id):
            account_id = row["id"]
            notifications = has_account_notifications(store.get_auto_reply_settings(user_id, account_id))
            if not store.alerts_enabled(user_id) and account_id not in auto_ids and not notifications:
                continue
            session = store.get_session(user_id, account_id)
            if session:
                start_monitor(user_id, account_id, session, application)
    if account_health_task is None or account_health_task.done():
        account_health_task = asyncio.create_task(daily_account_health_monitor(application))


async def on_shutdown(application: Application) -> None:
    global account_health_task
    if account_health_task and not account_health_task.done():
        account_health_task.cancel()
        try:
            await account_health_task
        except asyncio.CancelledError:
            pass
    account_health_task = None
    monitor_items = list(monitors.values())
    monitor_tasks = [task for _client, task in monitor_items if task]
    for task in monitor_tasks:
        if not task.done():
            task.cancel()
    if monitor_tasks:
        await asyncio.gather(*monitor_tasks, return_exceptions=True)
    for client, _task in monitor_items:
        if client:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=ACCOUNT_HEALTH_CHECK_RPC_TIMEOUT_SECONDS)
            except Exception:
                pass
    monitors.clear()
    for user_id in list(flows):
        await cleanup_flow(user_id)
    auto_flows.clear()
    auto_reply_locks.clear()
    auto_sending_peers.clear()
    private_message_notifications.clear()
    recent_device_alerts.clear()
    login_code_notifications.clear()


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Do not log exception values/tracebacks or Telegram update bodies; they may contain secrets.
    log.error("Request failed (%s)", type(context.error).__name__ if context.error else "unknown")


def register_handlers(app: Application) -> None:
    # This first-priority guard covers commands, plain text, callbacks, and
    # channel posts alike; non-private chats are ignored without any response.
    app.add_handler(TypeHandler(Update, ignore_non_private_chat), group=-1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("language", language_command))
    app.add_handler(CommandHandler("accounts", accounts))
    app.add_handler(CommandHandler("add", add_start))
    app.add_handler(CommandHandler("qr", qr_start))
    app.add_handler(CommandHandler("consent", consent_login))
    app.add_handler(CommandHandler("resend", resend_code))
    app.add_handler(CommandHandler("code", login_code_command))
    app.add_handler(CommandHandler("groups", groups))
    app.add_handler(CommandHandler("group_create", group_create))
    app.add_handler(CommandHandler("move", move_account))
    app.add_handler(CommandHandler("devices", devices))
    app.add_handler(CommandHandler("status", account_status_command))
    app.add_handler(CommandHandler("2fa", twofa))
    app.add_handler(CommandHandler("search", search_command))
    app.add_handler(CommandHandler("settings", settings))
    app.add_handler(CommandHandler("autoreply", auto_reply_entry))
    app.add_handler(CommandHandler("auto_all", auto_all))
    app.add_handler(CommandHandler("auto_all_off", auto_all_off))
    app.add_handler(CommandHandler("notify_on", notify_on))
    app.add_handler(CommandHandler("notify_off", notify_off))
    app.add_handler(CommandHandler("audit", audit))
    app.add_handler(CommandHandler("trash", trash))
    app.add_handler(CommandHandler("delete", delete_account))
    app.add_handler(CommandHandler("restore", restore_account))
    app.add_handler(CommandHandler("rename", rename_account))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(human_captcha_callback, pattern=r"^human:"))
    app.add_handler(CallbackQueryHandler(channel_check_callback, pattern=r"^channel:"))
    app.add_handler(CallbackQueryHandler(language_callback, pattern=r"^lang:"))
    app.add_handler(CallbackQueryHandler(qr_refresh_callback, pattern=r"^qr:refresh$"))
    app.add_handler(CallbackQueryHandler(country_picker_callback, pattern=r"^ctry:"))
    app.add_handler(CallbackQueryHandler(account_picker_callback, pattern=r"^acctpick:"))
    app.add_handler(CallbackQueryHandler(account_info_callback, pattern=r"^acctinfo:"))
    app.add_handler(CallbackQueryHandler(auto_reply_callback, pattern=r"^auto:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command))


def main() -> None:
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(on_startup).post_shutdown(on_shutdown).build()
    register_handlers(app)
    app.add_error_handler(error_handler)
    if not POLLING_ENABLED:
        log.warning("Telegram polling is paused for a safe platform cutover")
        while True:
            time.sleep(3600)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
