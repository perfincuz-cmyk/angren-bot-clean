# -*- coding: utf-8 -*-
import telebot
import requests
from telebot import types
import logging
import time
import os
import json
import uuid
from datetime import datetime, timezone
import hashlib
import sqlite3
from urllib.parse import urlparse

# Optional S3/R2 (S3-compatible) storage
# pip install boto3
try:
    import boto3  # type: ignore
except Exception:
    boto3 = None

# Logging ni sozlash
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ==================== ENV / CONFIG ====================

# Optional .env support (local development)
try:
    from dotenv import load_dotenv  # type: ignore

    load_dotenv()
except Exception:
    pass

# Enable middleware BEFORE creating bot
from telebot import apihelper

apihelper.ENABLE_MIDDLEWARE = True

BOT_TOKEN = os.getenv('BOT_TOKEN')
if not BOT_TOKEN:
    # Extra fallback: try local file 'bot_token.txt' (one line)
    try:
        if os.path.exists('bot_token.txt'):
            BOT_TOKEN = open('bot_token.txt', 'r', encoding='utf-8').read().strip()
    except Exception:
        BOT_TOKEN = None

if not BOT_TOKEN:
    raise RuntimeError(
        'BOT_TOKEN env topilmadi. PyCharmda Run -> Edit Configurations -> Environment variables ga BOT_TOKEN qo\'ying, '         'yoki loyihada bot_token.txt (1 qator token) yarating, yoki .env faylga BOT_TOKEN=... yozing.'
    )

bot = telebot.TeleBot(BOT_TOKEN)

# ==================== ADMIN KONFIGURATSIYASI ====================
ADMIN_ID = 1465081866
ADMIN_IDS = [ADMIN_ID]

# ==================== MINIMAL + PRO FEATURES ====================
RATE_LIMIT_SECONDS = float(os.getenv('RATE_LIMIT_SECONDS', '0.6'))
LOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO').upper()

# ==================== S3/R2 STORAGE (OPTIONAL) ====================
S3_ENDPOINT_URL = os.getenv('S3_ENDPOINT_URL')  # e.g. https://<accountid>.r2.cloudflarestorage.com
S3_REGION = os.getenv('S3_REGION', 'auto')
S3_BUCKET = os.getenv('S3_BUCKET')
S3_ACCESS_KEY_ID = os.getenv('S3_ACCESS_KEY_ID') or os.getenv('AWS_ACCESS_KEY_ID')
S3_SECRET_ACCESS_KEY = os.getenv('S3_SECRET_ACCESS_KEY') or os.getenv('AWS_SECRET_ACCESS_KEY')
S3_PUBLIC_BASE_URL = os.getenv('S3_PUBLIC_BASE_URL')  # optional CDN/base URL
KEEP_LOCAL_FILES = os.getenv('KEEP_LOCAL_FILES', '1') not in ('0', 'false', 'False')
FORCE_REMOTE_STORAGE = os.getenv('FORCE_REMOTE_STORAGE', '1') not in ('0', 'false', 'False')
# FORCE_REMOTE_STORAGE=1 bo'lsa: barcha media R2/S3 ga yuklanadi va URL saqlanadi (lokal emas)
if FORCE_REMOTE_STORAGE:
    KEEP_LOCAL_FILES = False

_s3_client = None


def s3_is_configured() -> bool:
    return bool(boto3 and S3_BUCKET and S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY)


def get_s3_client():
    global _s3_client
    if _s3_client is not None:
        return _s3_client
    if not s3_is_configured():
        return None
    _s3_client = boto3.client(
        's3',
        endpoint_url=S3_ENDPOINT_URL or None,
        region_name=S3_REGION or None,
        aws_access_key_id=S3_ACCESS_KEY_ID,
        aws_secret_access_key=S3_SECRET_ACCESS_KEY,
    )
    return _s3_client


def upload_bytes_to_s3(data: bytes, key: str, content_type=None) -> dict:
    client = get_s3_client()
    if client is None:
        raise RuntimeError('S3 client is not configured')
    extra = {}
    if content_type:
        extra['ContentType'] = content_type
    client.put_object(Bucket=S3_BUCKET, Key=key, Body=data, **extra)
    if S3_PUBLIC_BASE_URL:
        url = S3_PUBLIC_BASE_URL.rstrip('/') + '/' + key
    elif S3_ENDPOINT_URL:
        base = S3_ENDPOINT_URL.rstrip('/')
        url = f"{base}/{S3_BUCKET}/{key}"
    else:
        url = ''
    return {'s3_key': key, 's3_url': url}


def build_public_url(s3_key: str = '', s3_url: str = '') -> str:
    """Return a URL that Telegram (and browsers) can fetch.

    Priority:
    1) S3_PUBLIC_BASE_URL + key (recommended for Cloudflare R2.dev / custom domain)
    2) Stored s3_url (may be empty or non-public depending on endpoint)
    """
    if s3_key and S3_PUBLIC_BASE_URL:
        return S3_PUBLIC_BASE_URL.rstrip('/') + '/' + s3_key.lstrip('/')
    if s3_url:
        return s3_url
    return ''


def _guess_filename_from_url(url: str, fallback: str = 'file.bin') -> str:
    try:
        p = urlparse(url)
        name = os.path.basename(p.path)
        return name or fallback
    except Exception:
        return fallback


def send_media_from_url(chat_id: int, url: str, media_kind: str, caption: str = None, parse_mode: str = None,
                        filename: str = None):
    """Download a file from URL and re-upload to Telegram.

    This is the most reliable way with Cloudflare R2 because Telegram sometimes rejects direct URLs
    depending on headers/content-type.
    """
    if not url:
        raise RuntimeError('Empty URL')

    filename = filename or _guess_filename_from_url(url)

    # Stream download (avoid writing to disk)
    r = requests.get(url, stream=True, timeout=45, headers={'User-Agent': 'Mozilla/5.0'})
    r.raise_for_status()

    tg_file = types.InputFile(r.raw, file_name=filename)

    if media_kind == 'photo':
        bot.send_photo(chat_id, tg_file, caption=caption, parse_mode=parse_mode)
    elif media_kind == 'video':
        bot.send_video(chat_id, tg_file, caption=caption, parse_mode=parse_mode)
    else:
        bot.send_document(chat_id, tg_file, caption=caption, parse_mode=parse_mode)


def save_file_record(user_id: int, tg_file_id: str, file_unique_id: str, file_name: str, mime_type: str, file_size: int,
                     s3_key: str, s3_url: str):
    try:
        ensure_ops_tables()
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO bot_files(user_id, tg_file_id, file_unique_id, file_name, mime_type, file_size, s3_key, s3_url) VALUES(?,?,?,?,?,?,?,?)",
            (user_id, tg_file_id, file_unique_id, file_name, mime_type, file_size, s3_key, s3_url)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.debug(f'file record save failed: {e}')


_last_msg_ts = {}  # user_id -> last time
_broadcast_waiting = {}  # admin_id -> True (waiting next message)


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def ensure_ops_tables():
    """Operational tables: users stats + events (safe to call multiple times)."""
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cur = conn.cursor()
    cur.execute('''
        CREATE TABLE IF NOT EXISTS bot_users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            last_name TEXT,
            language TEXT,
            first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            messages_count INTEGER DEFAULT 0
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS bot_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            event_type TEXT,
            payload TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS bot_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            tg_file_id TEXT,
            file_unique_id TEXT,
            file_name TEXT,
            mime_type TEXT,
            file_size INTEGER,
            s3_key TEXT,
            s3_url TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.commit()
    # News tables
    cur.execute('''
        CREATE TABLE IF NOT EXISTS news (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_published INTEGER DEFAULT 1,
            media_type TEXT,
            media_tg_file_id TEXT,
            media_url TEXT
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS news_i18n (
            news_id INTEGER,
            lang TEXT,
            title TEXT,
            body TEXT,
            PRIMARY KEY(news_id, lang)
        )
    ''')

    conn.close()


def upsert_user_stats(message):
    try:
        u = message.from_user
        user_id = u.id
        # get_user_lang may exist later in file; fallback to Telegram code
        lang = None
        if 'get_user_lang' in globals():
            try:
                lang = get_user_lang(user_id)
            except Exception:
                lang = None
        lang = lang or (getattr(u, 'language_code', None) or 'uz')
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cur = conn.cursor()
        cur.execute('''
            INSERT INTO bot_users(user_id, username, first_name, last_name, language, messages_count)
            VALUES(?,?,?,?,?,1)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name,
                last_name=excluded.last_name,
                language=excluded.language,
                last_seen=CURRENT_TIMESTAMP,
                messages_count=bot_users.messages_count + 1
        ''', (user_id, u.username, u.first_name, u.last_name, lang))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.debug(f'user stats update failed: {e}')


@bot.middleware_handler(update_types=['message'])
def middleware_message(bot_instance, message):
    """Anti-flood + stats. Return {'cancel_update': True} to stop processing."""
    try:
        uid = message.from_user.id
        now = time.time()
        prev = _last_msg_ts.get(uid, 0.0)
        if RATE_LIMIT_SECONDS > 0 and (now - prev) < RATE_LIMIT_SECONDS:
            try:
                bot_instance.send_message(message.chat.id, '⏱️ Iltimos, biroz sekinroq yuboring.')
            except Exception:
                pass
            return {'cancel_update': True}
        _last_msg_ts[uid] = now
        upsert_user_stats(message)
    except Exception as e:
        logger.debug(f'middleware error: {e}')
    return None


@bot.message_handler(commands=['stats'])
def cmd_stats(message):
    uid = message.from_user.id
    if not is_admin(uid):
        try:
            bot.send_message(message.chat.id, get_text('not_admin', uid))
        except Exception:
            bot.send_message(message.chat.id, '❌ Bu amalni faqat admin bajarishi mumkin!')
        return

    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cur = conn.cursor()
        cur.execute('SELECT COUNT(*) FROM bot_users')
        users = cur.fetchone()[0]
        cur.execute('SELECT COALESCE(SUM(messages_count),0) FROM bot_users')
        msgs = cur.fetchone()[0]
        cur.execute('SELECT user_id, username, messages_count FROM bot_users ORDER BY messages_count DESC LIMIT 5')
        top = cur.fetchall()
        conn.close()

        top_lines = []
        for u_id, uname, cnt in top:
            label = ('@' + uname) if uname else str(u_id)
            top_lines.append(f"- {label}: {cnt}")

        text_msg = (
                f"📊 *Statistika*\n\n"
                f"👥 Userlar: *{users}*\n"
                f"💬 Xabarlar: *{msgs}*\n\n"
                "🏆 Top 5:\n"
                + ("\n".join(top_lines) if top_lines else "—")
        )
        bot.send_message(message.chat.id, text_msg, parse_mode='Markdown')
    except Exception as e:
        bot.send_message(message.chat.id, f"❌ Stats xatolik: {e}")


# ==================== INLINE ADMIN PANEL (GUI) ====================

def admin_panel_markup(user_id: int):
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(
        types.InlineKeyboardButton(get_text('admin_btn_stats', user_id), callback_data='adm:stats'),
        types.InlineKeyboardButton(get_text('admin_btn_broadcast', user_id), callback_data='adm:broadcast'),
    )
    m.add(
        types.InlineKeyboardButton(get_text('admin_btn_users', user_id), callback_data='adm:users'),
        types.InlineKeyboardButton(get_text('admin_btn_cancel', user_id), callback_data='adm:cancel'),
    )
    return m


@bot.message_handler(commands=['admin'])
def cmd_admin(message):
    uid = message.from_user.id
    if not is_admin(uid):
        bot.send_message(message.chat.id, get_text('not_admin', uid))
        return
    bot.send_message(message.chat.id, get_text('admin_panel_title', uid), reply_markup=admin_panel_markup(uid))


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith('adm:'))
def cb_admin(call):
    uid = call.from_user.id
    if not is_admin(uid):
        bot.answer_callback_query(call.id, get_text('not_admin', uid))
        return

    action = call.data.split(':', 1)[1]

    if action == 'stats':
        # reuse stats text
        try:
            conn = sqlite3.connect(DB_NAME, timeout=10)
            cur = conn.cursor()
            cur.execute('SELECT COUNT(*) FROM bot_users')
            users = cur.fetchone()[0]
            cur.execute('SELECT COALESCE(SUM(messages_count),0) FROM bot_users')
            msgs = cur.fetchone()[0]
            cur.execute('SELECT user_id, username, messages_count FROM bot_users ORDER BY messages_count DESC LIMIT 5')
            top = cur.fetchall()
            conn.close()

            top_lines = []
            for u_id, uname, cnt in top:
                label = ('@' + uname) if uname else str(u_id)
                top_lines.append(f"- {label}: {cnt}")

            text_msg = (
                    f"📊 *{get_text('stats_title', uid)}*\n\n"
                    f"👥 {get_text('stats_users', uid)}: *{users}*\n"
                    f"💬 {get_text('stats_messages', uid)}: *{msgs}*\n\n"
                    f"🏆 {get_text('stats_top', uid)}:\n"
                    + ("\n".join(top_lines) if top_lines else "—")
            )
            bot.edit_message_text(text_msg, call.message.chat.id, call.message.message_id, parse_mode='Markdown',
                                  reply_markup=admin_panel_markup(uid))
        except Exception as e:
            bot.answer_callback_query(call.id, f"Stats xatolik: {e}")

    elif action == 'broadcast':
        _broadcast_waiting[uid] = True
        bot.send_message(call.message.chat.id, get_text('broadcast_prompt', uid))
        bot.answer_callback_query(call.id)

    elif action == 'users':
        try:
            conn = sqlite3.connect(DB_NAME, timeout=10)
            cur = conn.cursor()
            cur.execute('SELECT COUNT(*) FROM bot_users')
            users = cur.fetchone()[0]
            conn.close()
            bot.answer_callback_query(call.id, get_text('admin_users_count', uid).format(users=users), show_alert=True)
        except Exception as e:
            bot.answer_callback_query(call.id, f"xatolik: {e}")

    elif action == 'cancel':
        _broadcast_waiting.pop(uid, None)
        bot.answer_callback_query(call.id, get_text('broadcast_cancelled', uid))

    else:
        bot.answer_callback_query(call.id)


@bot.message_handler(commands=['broadcast'])
def cmd_broadcast(message):
    uid = message.from_user.id
    if not is_admin(uid):
        bot.send_message(message.chat.id, get_text('not_admin', uid) if 'get_text' in globals() else '❌ Admin emas')
        return
    _broadcast_waiting[uid] = True
    bot.send_message(message.chat.id, get_text('broadcast_prompt',
                                               uid) if 'get_text' in globals() else '📣 Broadcast uchun xabar yuboring (matn / photo / video / document). Bekor qilish: /cancel')


@bot.message_handler(commands=['cancel'])
def cmd_cancel(message):
    uid = message.from_user.id
    if uid in _broadcast_waiting:
        _broadcast_waiting.pop(uid, None)
        bot.send_message(message.chat.id,
                         get_text('broadcast_cancelled', uid) if 'get_text' in globals() else '✅ Bekor qilindi.')


def _iter_all_user_ids():
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cur = conn.cursor()
    try:
        cur.execute('SELECT user_id FROM bot_users')
        return [r[0] for r in cur.fetchall()]
    finally:
        conn.close()


@bot.message_handler(func=lambda m: m.from_user and (m.from_user.id in _broadcast_waiting),
                     content_types=['text', 'photo', 'video', 'document'])
def handle_broadcast_any(message):
    uid = message.from_user.id
    if not is_admin(uid):
        _broadcast_waiting.pop(uid, None)
        return

    _broadcast_waiting.pop(uid, None)

    user_ids = _iter_all_user_ids()

    ok = 0
    fail = 0

    # Determine content type and payload
    try:
        if message.content_type == 'text':
            payload = ('text', message.text)
        elif message.content_type == 'photo':
            # largest photo
            file_id = message.photo[-1].file_id
            caption = message.caption or ''
            payload = ('photo', file_id, caption)
        elif message.content_type == 'video':
            file_id = message.video.file_id
            caption = message.caption or ''
            payload = ('video', file_id, caption)
        elif message.content_type == 'document':
            file_id = message.document.file_id
            caption = message.caption or ''
            payload = ('document', file_id, caption)
        else:
            bot.send_message(message.chat.id, get_text('broadcast_unsupported',
                                                       uid) if 'get_text' in globals() else '❌ Bu turdagi xabarni broadcast qila olmayman.')
            return
    except Exception as e:
        bot.send_message(message.chat.id, f"❌ Broadcast payload xatolik: {e}")
        return

    for to_id in user_ids:
        try:
            if payload[0] == 'text':
                bot.send_message(to_id, payload[1])
            elif payload[0] == 'photo':
                bot.send_photo(to_id, payload[1], caption=payload[2] or None)
            elif payload[0] == 'video':
                bot.send_video(to_id, payload[1], caption=payload[2] or None)
            elif payload[0] == 'document':
                bot.send_document(to_id, payload[1], caption=payload[2] or None)
            ok += 1
        except Exception:
            fail += 1

    bot.send_message(message.chat.id, (
        get_text('broadcast_done', uid) if 'get_text' in globals() else '✅ Broadcast tugadi.') + f"\n✅ {ok} | ❌ {fail}")


def run_bot_polling():
    """Resilient polling with exponential backoff"""
    delay = 2
    while True:
        try:
            logger.info('✅ Polling start...')
            bot.infinity_polling(timeout=30, long_polling_timeout=20)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            logger.exception(f'Polling xatolik: {e}')
            logger.info("⏳ %ss dan so'ng qayta urinaman..." % delay)
            time.sleep(delay)
            delay = min(delay * 2, 60)


def run_bot():
    """If WEBHOOK_URL is set -> webhook, else polling"""
    webhook_url = os.getenv('WEBHOOK_URL')
    if webhook_url:
        try:
            bot.remove_webhook()
        except Exception:
            pass
        path = os.getenv('WEBHOOK_PATH', '/telegram')
        full = webhook_url.rstrip('/') + path
        bot.set_webhook(url=full)
        logger.info('✅ Webhook set: %s' % full)
        from flask import Flask, request
        app = Flask(__name__)

        @app.route(path, methods=['POST'])
        def telegram_webhook():
            update = telebot.types.Update.de_json(request.stream.read().decode('utf-8'))
            bot.process_new_updates([update])
            return 'OK'

        host = os.getenv('WEBHOOK_HOST', '0.0.0.0')
        port = int(os.getenv('WEBHOOK_PORT', '8080'))
        app.run(host=host, port=port)
    else:
        run_bot_polling()


# ==================== BAZA SOZLAMALARI ====================
DOCUMENTS_DIR = "documents"
os.makedirs(DOCUMENTS_DIR, exist_ok=True)
DOCUMENTS_DB = "documents_db.json"

LAND_AREAS_DIR = "land_areas"
os.makedirs(LAND_AREAS_DIR, exist_ok=True)

COMPANIES_DIR = "companies"
os.makedirs(COMPANIES_DIR, exist_ok=True)

DB_NAME = "angren_eiz.db"

# ==================== TILLAR ====================
LANGUAGES = {
    'uz': "🇺🇿 O'zbek",
    'ru': "🇷🇺 Русский",
    'en': "🇬🇧 English",
    'zh': "🇨🇳 中文"
}

# ==================== HUDUDLAR (YER MAYDONLARI) ====================
REGIONS = {
    'angren_city': {
        'uz': "🏙️ Angren shahar",
        'ru': "🏙️ Ангрен город",
        'en': "🏙️ Angren city",
        'zh': "🏙️ 安格伦市"
    },
    'ohangaron_district': {
        'uz': "🏘️ Ohangaron tumani",
        'ru': "🏘️ Охангарон район",
        'en': "🏘️ Ohangaron district",
        'zh': "🏘️ 奥汉加伦区"
    },
    'ohangaron_city': {
        'uz': "🏙️ Ohangaron shahri",
        'ru': "🏙️ Охангарон город",
        'en': "🏙️ Ohangaron city",
        'zh': "🏙️ 奥汉加伦市"
    }
}

# ==================== MATNLAR ====================
TEXTS = {
    'welcome': {
        'uz': "🏭 *Angren EIZ Rasmiy Botiga xush kelibsiz!*",
        'ru': "🏭 *Добро пожаловать в официальный бот Angren EIZ!*",
        'en': "🏭 *Welcome to Angren EIZ Official Bot!*",
        'zh': "🏭 *欢迎来到安格伦经济特区官方机器人!*"
    },
    'select_language': {
        'uz': "🌐 *Iltimos, tilni tanlang:*",
        'ru': "🌐 *Пожалуйста, выберите язык:*",
        'en': "🌐 *Please select language:*",
        'zh': "🌐 *请选择语言:*"
    }
    ,
    'admin_panel_title': {
        'uz': "🛠️ *Admin panel*",
        'ru': "🛠️ *Админ-панель*",
        'en': "🛠️ *Admin panel*",
        'zh': "🛠️ *管理面板*"
    },
    'admin_btn_stats': {
        'uz': "📊 Statistika",
        'ru': "📊 Статистика",
        'en': "📊 Stats",
        'zh': "📊 统计"
    },
    'admin_btn_broadcast': {
        'uz': "📣 Broadcast",
        'ru': "📣 Рассылка",
        'en': "📣 Broadcast",
        'zh': "📣 群发"
    },
    'admin_btn_users': {
        'uz': "👥 Userlar",
        'ru': "👥 Пользователи",
        'en': "👥 Users",
        'zh': "👥 用户"
    },
    'admin_btn_cancel': {
        'uz': "🛑 Bekor qilish",
        'ru': "🛑 Отмена",
        'en': "🛑 Cancel",
        'zh': "🛑 取消"
    },
    'admin_users_count': {
        'uz': "Hozirgi userlar soni: {users}",
        'ru': "Текущее число пользователей: {users}",
        'en': "Current users: {users}",
        'zh': "当前用户数: {users}"
    },
    'broadcast_prompt': {
        'uz': "📣 Broadcast uchun xabar yuboring (matn / photo / video / document). Bekor qilish: /cancel",
        'ru': "📣 Отправьте сообщение для рассылки (текст/фото/видео/документ). Отмена: /cancel",
        'en': "📣 Send message to broadcast (text/photo/video/document). Cancel: /cancel",
        'zh': "📣 发送要群发的消息（文字/图片/视频/文件）。取消：/cancel"
    },
    'broadcast_cancelled': {
        'uz': "✅ Broadcast bekor qilindi.",
        'ru': "✅ Рассылка отменена.",
        'en': "✅ Broadcast cancelled.",
        'zh': "✅ 已取消群发。"
    },
    'broadcast_done': {
        'uz': "✅ Broadcast tugadi.",
        'ru': "✅ Рассылка завершена.",
        'en': "✅ Broadcast finished.",
        'zh': "✅ 群发完成。"
    },
    'broadcast_unsupported': {
        'uz': "❌ Bu turdagi xabarni broadcast qilib bo'lmaydi.",
        'ru': "❌ Этот тип сообщения нельзя разослать.",
        'en': "❌ This message type can't be broadcast.",
        'zh': "❌ 不支持群发此类型消息。"
    },
    'stats_title': {
        'uz': "Statistika",
        'ru': "Статистика",
        'en': "Statistics",
        'zh': "统计"
    },
    'stats_users': {
        'uz': "Userlar",
        'ru': "Пользователи",
        'en': "Users",
        'zh': "用户"
    },
    'stats_messages': {
        'uz': "Xabarlar",
        'ru': "Сообщения",
        'en': "Messages",
        'zh': "消息"
    },
    'stats_top': {
        'uz': "Top 5",
        'ru': "Топ 5",
        'en': "Top 5",
        'zh': "前5"
    }
    ,
    'menu_lots': {
        'uz': "🗺️ Angren EIZ yer maydonlari",
        'ru': "🗺️ Земельные участки Angren EIZ",
        'en': "🗺️ Angren EIZ land areas",
        'zh': "🗺️ 安格伦经济特区土地"
    },
    'menu_info': {
        'uz': "ℹ️ Ma'lumot",
        'ru': "ℹ️ Информация",
        'en': "ℹ️ Information",
        'zh': "ℹ️ 信息"
    },
    'menu_contact': {
        'uz': "☎️ Aloqa",
        'ru': "☎️ Контакты",
        'en': "☎️ Contact",
        'zh': "☎️ 联系"
    },
    'menu_ai': {
        'uz': "🤖 AI Maslahatchi",
        'ru': "🤖 AI Помощник",
        'en': "🤖 AI Assistant",
        'zh': "🤖 人工智能助手"
    },
    'menu_language': {
        'uz': "🌐 Tilni o'zgartirish",
        'ru': "🌐 Сменить язык",
        'en': "🌐 Change language",
        'zh': "🌐 更改语言"
    },
    'menu_documents': {
        'uz': "📁 Hujjatlar",
        'ru': "📁 Документы",
        'en': "📁 Documents",
        'zh': "📁 文件"
    },
    'menu_news': {
        'uz': "📰 Yangiliklar",
        'ru': "📰 Новости",
        'en': "📰 News",
        'zh': "📰 新闻"
    },

    'menu_investment': {
        'uz': "💰 Investitsiya va biznes",
        'ru': "💰 Инвестиции и бизнес",
        'en': "💰 Investment and business",
        'zh': "💰 投资与商业"
    },
    'menu_benefits': {
        'uz': "🏆 Imtiyozlar",
        'ru': "🏆 Льготы",
        'en': "🏆 Benefits",
        'zh': "🏆 优惠政策"
    },
    'menu_utility_prices': {
        'uz': "⚡ Kommunal to'lov narxlari",
        'ru': "⚡ Цены на коммунальные услуги",
        'en': "⚡ Utility prices",
        'zh': "⚡ 公用事业价格"
    },
    'menu_infrastructure': {
        'uz': "🏗️ Infratuzilma",
        'ru': "🏗️ Инфраструктура",
        'en': "🏗️ Infrastructure",
        'zh': "🏗️ 基础设施"
    },
    'menu_tasks': {
        'uz': "📋 Vazifalar",
        'ru': "📋 Задачи",
        'en': "📋 Tasks",
        'zh': "📋 任务"
    },
    'menu_companies': {
        'uz': "🏢 Faoliyat olib borayotgan korxonalar",
        'ru': "🏢 Действующие предприятия",
        'en': "🏢 Operating companies",
        'zh': "🏢 运营中的企业"
    },
    'doc_upload': {
        'uz': "📤 Hujjat yuklash (Admin)",
        'ru': "📤 Загрузить документ (Админ)",
        'en': "📤 Upload document (Admin)",
        'zh': "📤 上传文件 (管理员)"
    },
    'doc_list': {
        'uz': "📋 Hujjatlar ro'yxati",
        'ru': "📋 Список документов",
        'en': "📋 Documents list",
        'zh': "📋 文件列表"
    },
    'delete_doc': {
        'uz': "🗑️ Hujjatni o'chirish",
        'ru': "🗑️ Удалить документ",
        'en': "🗑️ Delete document",
        'zh': "🗑️ 删除文件"
    },
    'upload_success': {
        'uz': "✅ Hujjat muvaffaqiyatli yuklandi!",
        'ru': "✅ Документ успешно загружен!",
        'en': "✅ Document uploaded successfully!",
        'zh': "✅ 文件上传成功!"
    },
    'upload_error': {
        'uz': "❌ Hujjat yuklashda xatolik",
        'ru': "❌ Ошибка при загрузке документа",
        'en': "❌ Error uploading document",
        'zh': "❌ 文件上传错误"
    },
    'no_docs': {
        'uz': "📭 Hali hech qanday hujjat yuklanmagan",
        'ru': "📭 Документы еще не загружены",
        'en': "📭 No documents uploaded yet",
        'zh': "📭 尚未上传任何文件"
    },
    'select_doc_type': {
        'uz': "📄 Hujjat turini tanlang:",
        'ru': "📄 Выберите тип документа:",
        'en': "📄 Select document type:",
        'zh': "📄 选择文件类型:"
    },
    'enter_doc_name': {
        'uz': "📝 Hujjat nomini kiriting:",
        'ru': "📝 Введите название документа:",
        'en': "📝 Enter document name:",
        'zh': "📝 输入文件名称:"
    },
    'enter_doc_desc': {
        'uz': "📝 Hujjat tavsifini kiriting:",
        'ru': "📝 Введите описание документа:",
        'en': "📝 Enter document description:",
        'zh': "📝 输入文件描述:"
    },
    'cancel_upload': {
        'uz': "❌ Yuklashni bekor qilish",
        'ru': "❌ Отменить загрузку",
        'en': "❌ Cancel upload",
        'zh': "❌ 取消上传"
    },
    'upload_cancelled': {
        'uz': "❌ Hujjat yuklash bekor qilindi",
        'ru': "❌ Загрузка документа отменена",
        'en': "❌ Document upload cancelled",
        'zh': "❌ 文件上传已取消"
    },
    'back_main': {
        'uz': "🔙 Asosiy menyu",
        'ru': "🔙 Главное меню",
        'en': "🔙 Main menu",
        'zh': "🔙 主菜单"
    },
    'ai_wait': {
        'uz': "⏳ AI javobini tayyorlayapman...",
        'ru': "⏳ Подготавливаю ответ AI...",
        'en': "⏳ Preparing AI response...",
        'zh': "⏳ 准备AI回复..."
    },
    'ai_error': {
        'uz': "❌ AI xizmati vaqtincha ishlamayapti",
        'ru': "❌ AI сервис временно не работает",
        'en': "❌ AI service is temporarily unavailable",
        'zh': "❌ AI服务暂时不可用"
    },
    'clear_chat': {
        'uz': "🧹 Suhbatni tozalash",
        'ru': "🧹 Очистить чат",
        'en': "🧹 Clear chat",
        'zh': "🧹 清空聊天"
    },
    'not_admin': {
        'uz': "❌ Bu amalni faqat admin bajarishi mumkin!",
        'ru': "❌ Это действие может выполнять только админ!",
        'en': "❌ Only admin can perform this action!",
        'zh': "❌ 只有管理员可以执行此操作!"
    },
    'delete_success': {
        'uz': "✅ Hujjat muvaffaqiyatli o'chirildi!",
        'ru': "✅ Документ успешно удален!",
        'en': "✅ Document deleted successfully!",
        'zh': "✅ 文件删除成功!"
    },
    'delete_cancelled': {
        'uz': "❌ Hujjat o'chirish bekor qilindi",
        'ru': "❌ Удаление документа отменено",
        'en': "❌ Document deletion cancelled",
        'zh': "❌ 文件删除已取消"
    },
    'delete_error': {
        'uz': "❌ Hujjat o'chirishda xatolik",
        'ru': "❌ Ошибка при удалении документа",
        'en': "❌ Error deleting document",
        'zh': "❌ 删除文件错误"
    },
    'news_menu_title': {
        'uz': "📰 *Yangiliklar*\n\nBo'limni tanlang:",
        'ru': "📰 *Новости*\n\nВыберите раздел:",
        'en': "📰 *News*\n\nChoose a section:",
        'zh': "📰 *新闻*\n\n请选择栏目："
    },
    'news_cat_latest': {
        'uz': "🔥 So‘nggi",
        'ru': "🔥 Последние",
        'en': "🔥 Latest",
        'zh': "🔥 最新"
    },
    'news_cat_announce': {
        'uz': "📌 E’lon",
        'ru': "📌 Объявления",
        'en': "📌 Announcements",
        'zh': "📌 公告"
    },
    'news_cat_event': {
        'uz': "📅 Tadbir",
        'ru': "📅 События",
        'en': "📅 Events",
        'zh': "📅 活动"
    },
    'news_cat_law': {
        'uz': "📎 Qaror",
        'ru': "📎 Решения",
        'en': "📎 Decisions",
        'zh': "📎 决议"
    },
    'news_none': {
        'uz': "📭 Hozircha yangiliklar yo‘q.",
        'ru': "📭 Пока новостей нет.",
        'en': "📭 No news yet.",
        'zh': "📭 暂无新闻。"
    },
    'news_more': {
        'uz': "➡️ Yana",
        'ru': "➡️ Еще",
        'en': "➡️ More",
        'zh': "➡️ 更多"
    },
    'news_prev': {
        'uz': "⬅️ Oldingi",
        'ru': "⬅️ Назад",
        'en': "⬅️ Prev",
        'zh': "⬅️ 上一页"
    },
    'news_next': {
        'uz': "Keyingi ➡️",
        'ru': "Вперед ➡️",
        'en': "Next ➡️",
        'zh': "下一页 ➡️"
    },
    'news_adm_start': {
        'uz': "📰 Yangilik qo‘shish: turini tanlang",
        'ru': "📰 Добавление новости: выберите тип",
        'en': "📰 Add news: choose type",
        'zh': "📰 添加新闻：选择类型"
    },
    'news_adm_enter_title': {
        'uz': "📝 Sarlavhani kiriting:",
        'ru': "📝 Введите заголовок:",
        'en': "📝 Enter title:",
        'zh': "📝 输入标题："
    },
    'news_adm_enter_body': {
        'uz': "📝 Matnni kiriting (to‘liq yoki qisqa):",
        'ru': "📝 Введите текст (полный или краткий):",
        'en': "📝 Enter text (full or short):",
        'zh': "📝 输入正文（完整或简短）："
    },
    'news_adm_saved': {
        'uz': "✅ Yangilik saqlandi!",
        'ru': "✅ Новость сохранена!",
        'en': "✅ News saved!",
        'zh': "✅ 已保存新闻！"
    },
    'news_adm_add_lang': {
        'uz': "➕ Boshqa til qo‘shasizmi?",
        'ru': "➕ Добавить другой язык?",
        'en': "➕ Add another language?",
        'zh': "➕ 添加其他语言？"
    },
    'select_menu': {
        'uz': "Iltimos, menyudan tanlang",
        'ru': "Пожалуйста, выберите из меню",
        'en': "Please select from menu",
        'zh': "请从菜单中选择"
    },
    'land_areas': {
        'uz': "🏞️ Bo'sh yer maydonlari",
        'ru': "🏞️ Свободные земельные участки",
        'en': "🏞️ Vacant land areas",
        'zh': "🏞️ 空地面积"
    },
    'add_land_area': {
        'uz': "➕ Bo'sh yer maydoni qo'shish",
        'ru': "➕ Добавить свободный участок",
        'en': "➕ Add vacant land area",
        'zh': "➕ 添加空地"
    },
    'manage_land_areas': {
        'uz': "⚙️ Bo'sh yer maydonlarini boshqarish",
        'ru': "⚙️ Управление свободными участками",
        'en': "⚙️ Manage vacant land areas",
        'zh': "⚙️ 管理空地"
    },
    'land_area_name': {
        'uz': "📝 Maydon nomini kiriting:",
        'ru': "📝 Введите название участка:",
        'en': "📝 Enter area name:",
        'zh': "📝 输入区域名称:"
    },
    'land_area_size': {
        'uz': "📏 Maydon hajmini kiriting (gektar):",
        'ru': "📏 Введите площадь участка (гектар):",
        'en': "📏 Enter area size (hectares):",
        'zh': "📏 输入区域大小 (公顷):"
    },
    'land_coordinates': {
        'uz': "📍 Koordinatalarni kiriting (masalan: 41.0256, 70.1432):",
        'ru': "📍 Введите координаты (например: 41.0256, 70.1432):",
        'en': "📍 Enter coordinates (e.g.: 41.0256, 70.1432):",
        'zh': "📍 输入坐标 (例如: 41.0256, 70.1432):"
    },
    'land_description': {
        'uz': "📝 Maydon tavsifini kiriting:",
        'ru': "📝 Введите описание участка:",
        'en': "📝 Enter area description:",
        'zh': "📝 输入区域描述:"
    },
    'land_investment': {
        'uz': "💰 Investitsiya talablarini kiriting:",
        'ru': "💰 Введите требования к инвестициям:",
        'en': "💰 Enter investment requirements:",
        'zh': "💰 输入投资要求:"
    },
    'land_contact': {
        'uz': "📞 Mas'ul shaxsni kiriting:",
        'ru': "📞 Введите ответственное лицо:",
        'en': "📞 Enter contact person:",
        'zh': "📞 输入联系人:"
    },
    'land_block_code': {
        'uz': "🏗️ Blok nomini kiriting (ixtiyoriy):",
        'ru': "🏗️ Введите название блока (необязательно):",
        'en': "🏗️ Enter block name (optional):",
        'zh': "🏗️ 输入区块名称（可选）："
    },

    'skip_block': {
        'uz': "➡️ Blokni o'tkazib yuborish",
        'ru': "➡️ Пропустить блок",
        'en': "➡️ Skip block",
        'zh': "➡️ 跳过区块"
    },
    'land_photo': {
        'uz': "📷 Rasm yuklang (ixtiyoriy):",
        'ru': "📷 Загрузите фото (необязательно):",
        'en': "📷 Upload photo (optional):",
        'zh': "📷 上传照片 (可选):"
    },
    'land_success': {
        'uz': "✅ Bo'sh yer maydoni muvaffaqiyatli qo'shildi!",
        'ru': "✅ Свободный участок успешно добавлен!",
        'en': "✅ Vacant land area successfully added!",
        'zh': "✅ 空地添加成功!"
    },
    'land_list': {
        'uz': "📋 Bo'sh yer maydonlari ro'yxati",
        'ru': "📋 Список свободных участков",
        'en': "📋 Vacant land areas list",
        'zh': "📋 空地列表"
    },
    'land_edit': {
        'uz': "✏️ Maydonni tahrirlash",
        'ru': "✏️ Редактировать участок",
        'en': "✏️ Edit area",
        'zh': "✏️ 编辑区域"
    },
    'land_delete': {
        'uz': "🗑️ Maydonni o'chirish",
        'ru': "🗑️ Удалить участок",
        'en': "🗑️ Delete area",
        'zh': "🗑️ 删除区域"
    },
    'no_land_areas': {
        'uz': "📭 Hali hech qanday bo'sh yer maydoni qo'shilmagan",
        'ru': "📭 Свободные участки еще не добавлены",
        'en': "📭 No vacant land areas added yet",
        'zh': "📭 尚未添加任何空地"
    },
    'skip_photo': {
        'uz': "➡️ Rasmni o'tkazib yuborish",
        'ru': "➡️ Пропустить фото",
        'en': "➡️ Skip photo",
        'zh': "➡️ 跳过照片"
    },
    'land_area_status': {
        'uz': "📊 Maydon holati:",
        'ru': "📊 Статус участка:",
        'en': "📊 Area status:",
        'zh': "📊 区域状态:"
    },
    'status_available': {
        'uz': "✅ Mavjud",
        'ru': "✅ Доступен",
        'en': "✅ Available",
        'zh': "✅ 可用"
    },
    'status_reserved': {
        'uz': "⏳ Band qilingan",
        'ru': "⏳ Забронирован",
        'en': "⏳ Reserved",
        'zh': "⏳ 已预订"
    },
    'status_sold': {
        'uz': "💰 Sotilgan",
        'ru': "💰 Продан",
        'en': "💰 Sold",
        'zh': "💰 已售出"
    },
    'land_delete_success': {
        'uz': "✅ Maydon muvaffaqiyatli o'chirildi!",
        'ru': "✅ Участок успешно удален!",
        'en': "✅ Area deleted successfully!",
        'zh': "✅ 区域删除成功!"
    },
    'add_another_language': {
        'uz': "➕ Boshqa til qo'shish",
        'ru': "➕ Добавить другой язык",
        'en': "➕ Add another language",
        'zh': "➕ 添加其他语言"
    },
    'finish_adding': {
        'uz': "✅ Tugatish",
        'ru': "✅ Завершить",
        'en': "✅ Finish",
        'zh': "✅ 完成"
    },
    'choose_language_for_translation': {
        'uz': "🌐 Qaysi tilga ma'lumot qo'shmoqchisiz?",
        'ru': "🌐 На какой язык вы хотите добавить информацию?",
        'en': "🌐 Which language do you want to add information for?",
        'zh': "🌐 您想为哪种语言添加信息？"
    },
    'all_languages_added': {
        'uz': "✅ Barcha tillarda ma'lumotlar saqlandi!",
        'ru': "✅ Информация сохранена на всех языках!",
        'en': "✅ Information saved in all languages!",
        'zh': "✅ 信息已保存为所有语言！"
    },
    'translation_saved': {
        'uz': "✅ {lang} tilidagi ma'lumotlar saqlandi.",
        'ru': "✅ Информация на {lang} языке сохранена.",
        'en': "✅ Information in {lang} language saved.",
        'zh': "✅ {lang} 语言信息已保存。"
    },
    'now_enter_translation_for': {
        'uz': "🌐 Endi {lang} tilida ma'lumotlarni kiritamiz.\n\n{field_text}",
        'ru': "🌐 Теперь вводим информацию на {lang} языке.\n\n{field_text}",
        'en': "🌐 Now enter information in {lang} language.\n\n{field_text}",
        'zh': "🌐 现在输入 {lang} 语言信息。\n\n{field_text}"
    },
    'benefits_info': {
        'uz': """🏆 *Angren EIZ Imtiyozlari*

*Investorlar quyidagi imtiyozlardan foydalanish huquqiga ega:*

💰 *FOYDA SOLIG'I IM TIYOZLARI*
• 3-5 million dollar investitsiya uchun: 3 yil soliqdan ozod
• 5-15 million dollar investitsiya uchun: 5 yil soliqdan ozod  
• 15 million dollar va undan ortiq investitsiya uchun: 10 yil soliqdan ozod

🏗️ *YER, MULK VA SUV SOLIG'I IM TIYOZLARI*
• 0.3-3 million dollar investitsiya uchun: 3 yil soliqdan ozod
• 3-5 million dollar investitsiya uchun: 5 yil soliqdan ozod
• 5-10 million dollar investitsiya uchun: 7 yil soliqdan ozod
• 10 million dollar va undan ortiq investitsiya uchun: 10 yil soliqdan ozod

📞 *Batafsil ma'lumot uchun:* +99871 5028202""",
        'ru': """🏆 *Льготы в Angren EIZ*

*Инвесторы имеют право на следующие льготы:*

💰 *ЛЬГОТЫ ПО НАЛОГУ НА ПРИБЫЛЬ*
• При инвестициях 3-5 млн. долларов: освобождение на 3 года
• При инвестициях 5-15 млн. долларов: освобождение на 5 лет
• При инвестициях 15 млн. долларов и более: освобождение на 10 лет

🏗️ *ЛЬГОТЫ ПО НАЛОГАМ НА ЗЕМЛЮ, ИМУЩЕСТВО И ВОДУ*
• При инвестициях 0.3-3 млн. долларов: освобождение на 3 года
• При инвестициях 3-5 млн. долларов: освобождение на 5 лет
• При инвестициях 5-10 млн. долларов: освобождение на 7 лет
• При инвестициях 10 млн. долларов и более: освобождение на 10 лет

📞 *Подробная информация:* +99871 5028202""",
        'en': """🏆 *Benefits in Angren EIZ*

*Investors are entitled to the following benefits:*

💰 *PROFIT TAX BENEFITS*
• For investments of 3-5 million dollars: 3 years tax exemption
• For investments of 5-15 million dollars: 5 years tax exemption
• For investments of 15 million dollars and more: 10 years tax exemption

🏗️ *LAND, PROPERTY AND WATER TAX BENEFITS*
• For investments of 0.3-3 million dollars: 3 years tax exemption
• For investments of 3-5 million dollars: 5 years tax exemption
• For investments of 5-10 million dollars: 7 years tax exemption
• For investments of 10 million dollars and more: 10 years tax exemption

📞 *Detailed information:* +99871 5028202""",
        'zh': """🏆 *安格伦经济特区优惠政策*

*投资者享有以下优惠政策:*

💰 *利润税优惠*
• 投资3-5百万美元: 免征3年
• 投资5-15百万美元: 免征5年
• 投资15百万美元及以上: 免征10年

🏗️ *土地、财产和水税优惠*
• 投资0.3-3百万美元: 免征3年
• 投资3-5百万美元: 免征5年
• 投资5-10百万美元: 免征7年
• 投资10百万美元及以上: 免征10年

📞 *详细信息:* +99871 5028202"""
    },
    'utility_prices_info': {
        'uz': """⚡ *Kommunal to'lov narxlari va Soliqlar*

*Angren EIZ dagi investorlar uchun asosiy tariflar va soliq stavkalari (QQS siz):*

🔌 *Elektr energiyasi (1 kVt/soat):*
• **1 000 so'm** (~ 0.08 USD)

🔥 *Tabiiy gaz (1 m³):*
• **1 800 so'm** (~ 0.15 USD)

💧 *Ichimlik suvi (1 m³):*
• **16 800 so'm** (~ 1.4 USD)

🚧 *Oqova suv / Kanalizatsiya (1 m³):*
• **3 360 so'm** (~ 0.3 USD)

💧 *Yer usti suvlari (1 m³):*
• **700 so'm** (~ 0.06 USD)

🌊 *Yer osti suvlari (1 m³):*
• **850 so'm** (~ 0.07 USD)

---
💰 *Yer Solig'i*
• **Toshkent viloyatida qishloq xo'jaligiga mo'ljallanmagan yer uchun baza soliq stavkasi (yillik):**
• **40.7 million so'm** (~ 3382 USD)

📞 *Batafsil ma'lumot uchun:* +99871 5028202""",
        'ru': """⚡ *Цены на коммунальные услуги и Налоги*

*Основные тарифы и налоговые ставки для инвесторов в Angren EIZ (без НДС):*

🔌 *Электроэнергия (1 кВт/ч):*
• **1 000 сум** (~ 0.08 USD)

🔥 *Природный газ (1 м³):*
• **1 800 сум** (~ 0.15 USD)

💧 *Питьевая вода (1 м³):*
• **16 800 сум** (~ 1.4 USD)

🚧 *Сточные воды / Канализация (1 м³):*
• **3 360 сум** (~ 0.3 USD)

💧 *Поверхностные воды (1 м³):*
• **700 сум** (~ 0.06 USD)

🌊 *Подземные воды (1 м³):*
• **850 сум** (~ 0.07 USD)

---
💰 *Земельный Налог*
• **Базовая ставка земельного налога для земли несельскохозяйственного назначения в Ташкентской области (годовая):**
• **40.7 млн. сум** (~ 3382 USD)

📞 *Подробная информация:* +99871 5028202""",
        'en': """⚡ *Utility Prices and Taxes*

*Main tariffs and tax rates for investors in Angren FEZ (excluding VAT):*

🔌 *Electricity (1 kWh):*
• **1,000 UZS** (~ 0.08 USD)

🔥 *Natural Gas (1 m³):*
• **1,800 UZS** (~ 0.15 USD)

💧 *Drinking Water (1 m³):*
• **16,800 UZS** (~ 1.4 USD)

🚧 *Wastewater / Sewerage (1 m³):*
• **3,360 UZS** (~ 0.3 USD)

💧 *Surface Water (1 m³):*
• **700 UZS** (~ 0.06 USD)

🌊 *Groundwater (1 m³):*
• **850 UZS** (~ 0.07 USD)

---
💰 *Land Tax*
• **Basic land tax rate for non-agricultural land in Tashkent region (annual):**
• **40.7 million UZS** (~ 3382 USD)

📞 *Contact for information:* +99871 5028202""",
        'zh': """⚡ *公用事业价格和税收*

*安格伦经济特区投资者的主要关税和税率 (不含增值税):*

🔌 *电力 (1千瓦时):*
• **1,000 苏姆** (~ 0.08 美元)

🔥 *天然气 (1立方米):*
• **1,800 苏姆** (~ 0.15 美元)

💧 *饮用水 (1立方米):*
• **16,800 苏姆** (~ 1.4 美元)

🚧 *废水/下水道 (1立方米):*
• **3,360 苏姆** (~ 0.3 美元)

💧 *地表水 (1立方米):*
• **700 苏姆** (~ 0.06 美元)

🌊 *地下水 (1立方米):*
• **850 苏姆** (~ 0.07 美元)

---
💰 *土地税*
• **塔什干地区非农业用地的基本土地税率 (年度):**
• **40.7 百万苏姆** (~ 3382 美元)

📞 *联系方式:* +99871 5028202"""
    },
    'tasks_info': {
        'uz': """*Angren EIZ vazifalari:* - yuqori qo'shilgan qiymatga ega mahsulot ishlab chiqarish bo'yicha zamonaviy, yuqori texnologiyali ishlab chiqarishlarni barpo etish va ularning samarai faoliyat yuritishi uchun investitsiyalar, eng avvalo to'g'ridan to'g'ri investitsiyalarni jalb etish borasida qulay shart-sharoitlarni shakllantirish;
- erkin iqtisodiy zona ga kiruvchi mintaqaning ishlab chiqarish ve resurs salohiyatdan kompleks ve samarali foydalanishni ta'minlash, mineral-xom ashyo resurslarini yanada chuqur qayta ishlash bo'yicha yangi ishlab chiqarishlarni barpo etish;
- erkin iqtisodiy zona ve umuman respublika korxonalari o'rtasida mustahkam kooperatsiya aloqali o'rnatish hamda sanoat kooperatsiyasini rivojlantirish asosida mahalliy xom ashyo ve materiallar negizida yuqori texnologiyali mahsulot ishlab chiqarishni mahalliylashtirish jarayonlarini chuqurlashtirish;
- transport, muhandislik-kommunikatsiya ve ijtimoiy infratuzilmani jadal rivojlantirish hamda ulardan samarali foydalanish, 'Angren' logistika markazi salohiyatini, yuklarni avtomobil ve konteynerlarda tashish borasida yaratilgan tizimni yanada rivojlantirish hamda ulardan keng ko'lamda foydalanishni ta'minlash.""",
        'ru': """*Задачи Angren EIZ:* - формирование благоприятных условий для привлечения инвестиций, прежде всего прямых иностранных инвестиций, создания современных, высокотехнологичных производств, выпускающих конкурентоспособную на внутреннем и мировом рынках продукцию с высокой добавленной стоимостью;
- обеспечение комплексного и эффективного использования производственного и ресурсного потенциала региона, входящего в свободную экономическую зону, создание новых производств по глубокой переработке минерально-сырьевых ресурсов;
- установление прочных кооперационных связей между свободной экономической зоной и предприятиями в целом республики и углубление процессов локализации высокотехнологичной продукции на основе местного сырья и материалов за счет развития промышленной кооперации;
- ускоренное развитие и эффективное использование транспортной, инженерно-коммуникационной и социальной инфраструктуры, дальнейшее развитие потенциала логистического центра 'Ангрен', системы, созданной для перевозки грузов на автомобилях и контейнерах, и обеспечение их широкого использования.""",
        'en': """*Tasks of Angren EIZ:* - creation of favorable conditions for attracting investments, primarily foreign direct investments, for the construction of modern, high-tech production facilities that produce high value-added products and their effective operation;
- ensuring comprehensive and efficient use of the production and resource potential of the region entering the free economic zone, and establishing new production facilities for deeper processing of mineral raw materials;
- establishing strong cooperation ties between the free economic zone and enterprises throughout the republic, and deepening the localization process of high-tech products based on local raw materials and materials through the development of industrial cooperation;
- accelerating the development and efficient use of transport, engineering-communication and social infrastructure, further developing the potential of the 'Angren' logistics center, the system created for transporting goods in vehicles and containers, and ensuring their large-scale use.""",
        'zh': """*安格伦经济特区的任务:* - 为吸引投资创造有利条件，首先是吸引外国直接投资，建设现代化、高科技的生产设施，生产高附加值产品并确保其有效运作；
- 确保进入经济特区的地区生产和资源潜力的全面有效利用，建立新的矿产原材料深加工生产设施；
- 建立自由经济区与整个共和国企业之间的牢固合作关系，通过发展产业合作，深化基于本地原材料和材料的高科技产品本地化进程；
- 加快发展和有效利用交通、工程通信和社会基础设施，进一步发展'安格伦'物流中心的潜力，开发为在汽车和集装箱中运输货物而创建的系统，并确保其广泛使用。"""
    },
    'infra_electricity': {
        'uz': """⚡ *Elektr ta'minoti*

«Angren» erkin iqtisodiy zonasiga yaqin hududlarda 2 ta issiqlik elektr stansiyasi va 1 ta gidro elektr stansiya faoliyat ko'rsatadi.

• «Yangi Angren» IES AJ — quvvati 2 100 MVt  
• «Angren» IES AJ — quvvati 392 MVt  
• «Ohangaron» GES — quvvati 21 MVt""",
        'ru': """⚡ *Электроснабжение*

Вблизи СЭЗ «Ангрен» функционируют 2 ТЭС и 1 ГЭС.

• АО «Новый Ангрен» ТЭС — 2 100 МВт  
• АО «Ангрен» ТЭС — 392 МВт  
• ГЭС «Ахангаран» — 21 МВт""",
        'en': """⚡ *Electricity Supply*

Near Angren FEZ, 2 thermal power plants and 1 hydro power plant operate.

• Yangi Angren TPP — 2,100 MW  
• Angren TPP — 392 MW  
• Ohangaron HPP — 21 MW""",
        'zh': """⚡ *电力供应*

安格伦经济特区附近有2个热电厂和1个水电站。

• 新安格伦热电厂 — 2,100 兆瓦  
• 安格伦热电厂 — 392 兆瓦  
• 奥汉加龙水电站 — 21 兆瓦"""
    },
    'infra_gas': {
        'uz': """🔥 *Gaz ta'minoti*

Ohangaron–Pungan magistral gaz quvuri EIZ hududi orqali o'tadi va barcha sanoat maydonchalariga yuqori bosimdagi gaz tarmoqlari ulangan.

Bosim 2010-yilda qurilgan GTS tomonidan ta'minlanadi.""",
        'ru': """🔥 *Газоснабжение*

Через территорию СЭЗ проходит магистральный газопровод Охангарон–Пунган.

Стабильность давления обеспечивает ГРС, построенная в 2010 году.""",
        'en': """🔥 *Gas Supply*

The Ohangaron–Pungan gas pipeline passes through the FEZ.

Stable pressure is provided by a gas distribution station built in 2010.""",
        'zh': """🔥 *天然气供应*

奥汉加龙-蓬甘天然气主管道穿过经济特区。

压力稳定性由2010年建造的配气站提供。"""
    },
    'infra_roads': {
        'uz': """🚗 *Avtomobil yo'llari*

Angren EIZ orqali Farg'ona vodiysini markaziy hududlar bilan bog'lovchi avtomobil trassasi o'tadi.

Yo'l E-007 va AN-7 yo'nalishlarining bir qismidir.""",
        'ru': """🚗 *Автомобильные дороги*

Через СЭЗ «Ангрен» проходит трасса, соединяющая центр страны с Ферганской долиной.

Она входит в маршруты E-007 и AN-7.""",
        'en': """🚗 *Roads*

A highway connecting central Uzbekistan with the Fergana Valley passes through Angren FEZ.

It is part of the E-007 and AN-7 routes.""",
        'zh': """🚗 *道路*

连接乌兹别克斯坦中部与费尔干纳山谷的高速公路穿过安格伦经济特区。

它是E-007和AN-7路线的一部分。"""
    },
    'infra_railway': {
        'uz': """🚆 *Temir yo'llari*

Angren EIZ hududida 95 km temir yo'l mavjud.

3 stansiya: Aqcha, Angren, Abliq.

2010-yilda liniya elektrlashtirilib, yuk yetkazish muddati 2 baravar qisqardi.""",
        'ru': """🚆 *Железные дороги*

В СЭЗ «Ангрен» имеется 95 км железных дорог.

3 станции: Акча, Ангрен, Аблык.

Электрификация в 2010 году сократила сроки доставки в 2 раза.""",
        'en': """🚆 *Railways*

Angren FEZ has 95 km of railways.

3 stations operate: Aqcha, Angren, Abliq.

Electrification in 2010 reduced delivery time by half.""",
        'zh': """🚆 *铁路*

安格伦经济特区有95公里的铁路。

3个车站: 阿克恰站、安格伦站、阿布里克站。

2010年的电气化使交货时间缩短了一半。"""
    },
    'investment_why': {
        'uz': """💰 *Nima uchun "Angren" EIZga investitsiya kiritish kerak?*

1️⃣ *Soliq imtiyozlari*: «Angren» EIZ hududida alohida soliq rejimi amal qiladi;

2️⃣ *Bojxona imtiyozlari*: O'zbekistonda ishlab chiqarilmaydigan import qilinadigan asbob-uskunalar, butlovchi buyumlar va materiallarga bojxona imtiyozlari mavjud;

3️⃣ *Logistika imkoniyatlari*: Transport-kommunikatsiya aloqasi rivojlangan, «Angren» xalqaro logistika markazi mavjud;

4️⃣ *Tayyor infratuzilma*: Ishlab chiqarish va muhandislik-kommunikatsiya infratuzilmasi mavjud;

5️⃣ *Qulay geografik joylashuv*: Markaziy Osiyo ve MDH bozoriga kirish imkoniyati;

6️⃣ *Bozor imkoniyatlari*: 300 millionga yaqin aholisi bo'lgan Markaziy Osiyo ve MDH mamlakatlari bozoriga kirish mumkin.""",
        'ru': """💰 *Почему стоит инвестировать в "Angren" EIZ?*

1️⃣ *Налоговые льготы*: На территории «Ангрен» EIZ действует особый налоговый режим;

2️⃣ *Таможенные льготы*: Существуют таможенные льготы на импортируемое оборудование, комплектующие и материалы, не производимые в Узбекистане;

3️⃣ *Логистические возможности*: Развита транспортно-коммуникационная связь, существует международный логистический центр «Ангрен»;

4️⃣ *Готовая инфраструктура*: Имеется производственная и инженерно-коммуникационная инфраструктура;

5️⃣ *Удобное географическое расположение*: Доступ к рынкам Центральной Азии и СНГ;

6️⃣ *Рыночные возможности*: Доступ к рынку стран Центральной Азии и СНГ с населением около 300 миллионов человек.""",
        'en': """💰 *Why invest in "Angren" EIZ?*

1️⃣ *Tax benefits*: A special tax regime applies in the "Angren" FEZ territory;

2️⃣ *Customs benefits*: There are customs benefits for imported equipment, components and materials not produced in Uzbekistan;

3️⃣ *Logistics opportunities*: Transport and communication links are developed, the "Angren" international logistics center exists;

4️⃣ *Ready infrastructure*: Production and engineering-communication infrastructure is available;

5️⃣ *Convenient geographical location*: Access to Central Asian and CIS markets;

6️⃣ *Market opportunities*: Access to the Central Asian and CIS markets with a population of about 300 million people.""",
        'zh': """💰 *为什么投资"安格伦"经济特区?*

1️⃣ *税收优惠*: "安格伦"经济特区内实行特殊税收制度；

2️⃣ *海关优惠*: 对乌兹别克斯坦不生产的进口设备、零部件和材料实行海关优惠；

3️⃣ *物流机会*: 交通通信联系发达，设有"安格伦"国际物流中心；

4️⃣ *现成基础设施*: 拥有生产和工程通信基础设施；

5️⃣ *便利的地理位置*: 可进入中亚和独联体市场；

6️⃣ *市场机会*: 可进入人口约3亿的中亚和独联体国家市场。"""
    },
    'investment_start': {
        'uz': """📋 *Biznesni qanday boshlash lozim?*
*Investitsiya buyurtmanomasini berish ve ko'rib chiqish tartibi*

O'zbekiston Respublikasining 2020-yil 17-fevraldagi 604-sonli Qonuniga muvofiq erkin iqtisodiy zonalar hududiga investitsiya loyihasini joylashtirish uchun EIZ Direksiyasiga investitsiya talabnomasini taqdim etiladi.

Investitsiya buyurtmanomasi investor tomonidan maxsus iqtisodiy zonaning direksiyasiga beriladi.

*Investitsiya buyurtmanomasiga quyidagilar ilova qilinadi:*
• yuridik shaxs ustavining va yuridik shaxs davlat ro'yxatdan o'tkazilganligi to'g'risidagi guvohnomaning ko'chirma nusxalari (investor — yuridik shaxs uchun);
• shaxsni tasdiqlovchi hujjatning ko'chirma nusxasi (investor — jismoniy shaxs uchun);
• investitsiya loyihasining biznes-rejasi yoki tekhnik-iqtisodiy asosi;
• investitsiya bitimining loyihasi.

*Investitsiya buyurtmanomasida quyidagilar ko'rsatiladi:*
• yuridik shaxsga berilgan soliq to'lovchining identifikatsiya raqami;
• chet el yuridik shaxsi uchun tegishli chet davlatning qonun hujjatlariga muvofiq soliq to'lovchi identifikatsiya raqamining o'xshashi.

*Chet el yuridik shaxslari uchun:*
Chet el yuridik shaxslari tomonidan taqdim etilgan hujjatlarni legallashtirish talab qilinmaydi, agar:
• hujjatlarga apostil qo'yilgan bo'lsa;
• hujjatlar shartlashayotgan taraflardan birining hududida tayyorlanganligi yoxud muassasa yoki maxsus vakolat berilgan shaxs tomonidan ilarning vakolati doirasida ve belgilangan shaklda tasdiqlanganligi O'zbekiston Respublikasinin xalqaro shartnomalarida belgilangan bo'lsa, bu hujjatlar boshqa shartlashuvchi taraflarning hududlarida biron-bir maxsus guvohnomasiz qabul qilinadi.""",
        'ru': """📋 *Как начать бизнес?*
*Порядок подачи и рассмотрения инвестиционной заявки*

В соответствии с Законом Республики Узбекистан № 604 от 17 февраля 2020 года для размещения инвестиционного проекта на территории свободной экономической зоны в Дирекцию EIZ подается инвестиционная заявка.

Инвестиционная заявка подается инвестором в дирекцию специальной экономической зоны.

*К инвестиционной заявке прилагаются:*
• копии устава юридического лица и свидетельства о государственной регистрации юридического лица (для инвестора - юридического лица);
• копия документа, удостоверяющего личность (для инвестора - физического лица);
• бизнес-план или технико-экономическое обоснование инвестиционного проекта;
• проект инвестиционного соглашения.

*В инвестиционной заявке указываются:*
• идентификационный номер налогоплательщика, присвоенный юридическому лицу;
• для иностранного юридического лица - аналог идентификационного номера налогоплательщика в соответствии с законодательными актами соответствующего иностранного государства.

*Для иностранных юридических лиц:*
Легализация документов, представляемых иностранными юридическими лицами, не требуется, если:
• на документах проставлен апостиль;
• если в международных договорах Республики Узбекистан установлено, что документы, составленные на территории одной из договаривающихся сторон или удостоверенные учреждением или специально уполномоченным лицом в пределах их компетенции и по установленной форме, принимаются на территориях других договаривающихся сторон без какого-либо специального удостоверения.""",
        'en': """📋 *How to start a business?*
*Procedure for submitting and considering investment applications*

In accordance with Law No. 604 of the Republic of Uzbekistan dated February 17, 2020, an investment application is submitted to the FEZ Directorate for placement of an investment project in the free economic zone territory.

The investment application is submitted by the investor to the special economic zone directorate.

*The investment application must be accompanied by:*
• copies of the charter of the legal entity and certificate of state registration of the legal entity (for investor - legal entity);
• copy of identity document (for investor - individual);
• business plan or feasibility study of the investment project;
• draft investment agreement.

*The investment application must indicate:*
• taxpayer identification number assigned to the legal entity;
• for foreign legal entities - equivalent of taxpayer identification number according to the legislative acts of the relevant foreign country.

*For foreign legal entities:*
Legalization of documents submitted by foreign legal entities is not required if:
• an apostille is affixed to the documents;
• if international treaties of the Republic of Uzbekistan establish that documents drawn up in the territory of one of the contracting parties or certified by an institution or specially authorized person within their competence and in the established form are accepted in the territories of other contracting parties without any special certification.""",
        'zh': """📋 *如何开展业务?*
*投资申请提交和审议程序*

根据乌兹别克斯坦共和国2020年2月17日第604号法律，为在经济特区境内安置投资项目，需向经济特区管理局提交投资申请。

投资申请由投资者提交给特别经济区管理局。

*投资申请需附以下文件:*
• 法人章程和法人国家注册证书副本(针对法人投资者)；
• 身份证明文件副本(针对个人投资者)；
• 投资项目的商业计划或技术经济论证；
• 投资协议草案。

*投资申请需注明:*
• 分配给法人的纳税人识别号；
• 对于外国法人，需提供根据相关外国国家法律文件规定的纳税人识别号等效文件。

*对于外国法人:*
如果满足以下条件，则无需对外国法人提交的文件进行认证：
• 文件已加注海牙认证；
• 如果乌兹别克斯坦共和国国际条约规定，在一缔约方领土内制作或由机构或特别授权人在其权限范围内按规定形式认证的文件，在其他缔约方领土内无需任何特别认证即可接受。"""
    },
    'investment_selection': {
        'uz': """📊 *Investitsiya loyihalarini tanlab olish*

Taqdim etilgan investitsiya buyurtmanomasi ve unga ilova qilingan hujjatlarni ko'rib chiqish hamda investitsiya loyihasini EIZ hududida joylashtirish to'g'risidagi qaror EIZ direksiyasi tomonidan *10 ish kunida* qabul qilinadi.""",
        'ru': """📊 *Отбор инвестиционных проектов*

Рассмотрение представленной инвестиционной заявки и приложенных к ней документов и принятие решения о размещении инвестиционного проекта на территории EIZ осуществляется дирекцией EIZ в течение *10 рабочих дней*.""",
        'en': """📊 *Selection of investment projects*

Consideration of the submitted investment application and attached documents and making a decision on placement of the investment project in the FEZ territory is carried out by the FEZ Directorate within *10 working days*.""",
        'zh': """📊 *投资项目筛选*

经济特区管理局将在*10个工作日内*审议提交的投资申请及所附文件，并就投资项目在经济特区境内安置做出决定。"""
    },
    'business_requirements': {
        'uz': """📝 *Biznes-rejaga qo'yiladigan talablar*

Direksiyaga taqdim etiladigan biznes-rejada quyidagi asosiy qoidalar aks etgan bo'lishi kerak:

• Ishlab chiqarish rejalashtirilayotgan mahsulotning nomi, hajmi ve turi;
• Ishlab chiqariladigan mahsulotning taxminiy narxlari ve u sotiladigan bozorlar, eksportga yo'naltirilgan mahsulot ishlab chiqarish hajmlari;
• Taklif etilayotgan loyihani sotish uchun zarur infratuzilmaviy ve muhandislik inshootlari;
• Ishlab chiqarishni oqilona joylashtirish uchun «Angren» EIZ hududi uchastkasining taxminiy o'lchami;
• Loyihani amalga oshirish davrida xom ashyo bazasining hamda xom ashyo ve materiallar bilan ta'minlashning kafolatlangan imkoniyati mavjudligi;
• Ekologik talablarini hisobga olgan holda ishlab chiqarish mo'ljallangan tekhnologiyaning ta'rifi;
• Foydalanish mo'ljallangan savdo rusumi to'g'risida axborot;
• Iqtisodiy samaradorlik hisob-kitoblari, shuningdek loyihani amalga oshirishning eng samarali texnik, tashkiliy ve iqtisodiy yechimi;
• Taxmin qilingan investitsiyalarning hajmi ve turi, qarzga olingan mablag'lar jalb etilgan holda moliyalashtirish manbalari ve taxmin qilingan garov bilan ta'minlash;
• Mahalliylashtirish darajasi ve dastlabki 4 belgidan biri darajasida chiqariladigan xom ashyoga taqqoslash bo'yicha O'zbekiston Respublikasi tashqi iqtisodiy faoliyat tovar nomenklaturasi kodi bo'yicha pirovard mahsulot tovar pozitsiyasining o'zgarishi;
• Ishlab chiqarishda foydalanishga mo'ljallangan tekhnologik asbob-uskunaning xususiyati, uning zamonaviy sifat standartlariga muvofiqligi, loyihada xalqaro standartlarga mos keladigan sifatni boshqarish tiziminin mavjudligi;
• Tashkil etiladigan ish o'rinlari soni; tashkil etilayotgan korxonaning xodimlari shtatini jalb etilgan xodimlar umumiy sonining kamida 95 foizini O'zbekiston Respublikasi fuqarolari orasidan to'ldirish, ularga tajriba ve malaka oshirish imkoniyatini berish.""",
        'ru': """📝 *Требования к бизнес-плану*

Бизнес-план, представляемый в Дирекцию, должен отражать следующие основные положения:

• Наименование, объем и вид планируемой к производству продукции;
• Предполагаемые цены производимой продукции и рынки ее сбыта, объемы производства продукции, ориентированной на экспорт;
• Необходимые для реализации предлагаемого проекта инфраструктурные и инженерные сооружения;
• Предполагаемый размер участка территории «Ангрен» EIZ для рационального размещения производства;
• Наличие гарантированной возможности сырьевой базы и обеспечения сырьем и материалами в период реализации проекта;
• Описание технологии, предназначенной для производства с учетом экологических требований;
• Информация о предполагаемой торговой марке;
• Расчеты экономической эффективности, а также наиболее эффективное техническое, организательное и экономическое решение реализации проекта;
• Объем и виды предполагаемых инвестиций, источники финансирования с привлечением заемных средств и предполагаемое обеспечение залогом;
• Уровень локализации и изменение товарной позиции конечного продукта по коду товарной номенклатуры внешнеэкономической деятельности Республики Узбекистан по сравнению с сырьем на уровне одного из первых четырех знаков;
• Характеристика технологического оборудования, предназначенного для использования в производстве, его соответствие современным стандартам качества, наличие в проекте системы управления качеством, соответствующей международным стандартам;
• Количество создаваемых рабочих мест; заполнение штата сотрудников создаваемого предприятия не менее 95 процентов от общего числа привлекаемых сотрудников гражданами Республики Узбекистан, предоставление им возможности повышения опыта и квалификации.""",
        'en': """📝 *Requirements for the business plan*

The business plan submitted to the Directorate must reflect the following main provisions:

• Name, volume and type of products planned for production;
• Estimated prices of manufactured products and markets for their sale, volumes of production of export-oriented products;
• Infrastructure and engineering structures necessary for the implementation of the proposed project;
• Estimated size of the "Angren" FEZ territory site for rational production placement;
• Availability of guaranteed raw material base and supply of raw materials and materials during project implementation;
• Description of technology intended for production, taking into account environmental requirements;
• Information about the intended trademark;
• Economic efficiency calculations, as well as the most effective technical, organizational and economic solution for project implementation;
• Volume and types of expected investments, sources of financing with attraction of borrowed funds and expected collateral;
• Level of localization and change in the commodity position of the final product according to the commodity nomenclature code of foreign economic activity of the Republic of Uzbekistan compared to raw materials at the level of one of the first four digits;
• Characteristics of technological equipment intended for use in production, its compliance with modern quality standards, presence of a quality management system in the project that complies with international standards;
• Number of jobs to be created; filling the staff of the enterprise being established with citizens of the Republic of Uzbekistan for at least 95 percent of the total number of employees involved, providing them with opportunities for experience and qualification improvement.""",
        'zh': """📝 *商业计划要求*

提交给管理局的商业计划必须反映以下主要规定：

• 计划生产产品的名称、数量和类型；
• 制造产品的估计价格及其销售市场，出口导向产品的生产量；
• 实施拟议项目所需的基础设施和工程结构；
• 用于合理布置生产的"安格伦"经济特区用地估计规模；
• 项目实施期间原材料基地和原材料供应有保障的可能性；
• 考虑环保要求的生产技术描述；
• 关于预期商标的信息；
• 经济效益计算，以及项目实施的最有效技术、组织和经济解决方案；
• 预期投资的规模和类型、吸引借贷资金的资金来源和预期抵押担保；
• 本地化水平以及根据乌兹别克斯坦共和国对外经济活动商品分类编码，最终产品商品位置与前四位数字之一的原材料相比的变化；
• 拟用于生产的技术设备特性、其是否符合现代质量标准、项目中是否存在符合国际标准的质量管理体系；
• 要创造的就业岗位数量；企业员工中乌兹别克斯坦共和国公民至少占招聘员工总数的95%，并为他们提供经验和资格提升的机会。"""
    },
    'participant_criteria': {
        'uz': """📋 *"Angren" EIZ qatnashchisini tanlash mezonlari*

Erkin iqtisodiy zonalar hududida amalga oshirish uchun taklif etiladigan investitsiya loyihalariga doir alohida talablar:

✅ EIZ hududida amalga oshirish uchun taklif etiladigan investitsiya loyihalari O'zbekiston Respublikasida ishlab chiqarilmaydigan yoki O'zbekiston Respublikasida ishlab chiqarish hajmlari ichki bozorning ehtiyojlarini qoplamaydigan yangi mahsulot turlarini ishlab chiqarishni nazarda tutgan bo'lishi kerak.

✅ Investitsiya loyihalari O'zbekiston Respublikasi tashqi iqtisodiy faoliyatining tovar nomenklaturasi kodi bo'yicha yakuniy mahsulot tovar pozitsiyasining dastlabki to'rtta belgilaridan birinin darajasida boshlang'ich xom ashyoga nisbatan o'zgarishini yoki qo'shilgan qiymatga ega mahsulot hajmining kamida o'ttiz foiz darajasida ko'payishini nazarda tutishi kerak.

❌ EIZlarda raqobat muhiti yaratilgan, ichki bozor to'yingan yoki ishlab chiqarish hajmlari ichki bozor ehtiyojlarini qoplaydigan o'xshash mahsulot ishlab chiqaradigan mahalliy ishlab chiqaruvchilar mavjud bo'lgan mahsulot turlarini ishlab chiqarishga doir investitsiya loyihalari amalga oshirilishiga yo'l qo'yilmaydi.

✅ Zamonaviy ishlab chiqarishlarni yaratish yoku amaldagi ishlab chiqarishlarni yuqori tekhnologik asbob-uskunalar ve tekhnologiyalar bilan jihozlagan holda puxta modernizatsiya qilsh;

✅ EIZ ishtirokchilarining xodimlari shtatida O'zbekiston Respublikasi fuqarolari xodimlar umumiy sonining kamida 90% tashkil etishi shart.

⚠️ *Eslatma:* Ushbu talablar to'liq eksportga yo'naltirilgan investitsiya loyihalari uchun tatbiq etilmaydi.""",
        'ru': """📋 *Критерии отбора участников "Angren" EIZ*

Особые требования к инвестиционным проектам, предлагаемым для реализации на территории свободных экономических зон:

✅ Инвестиционные проекты, предлагаемые для реализации на территории EIZ, должны предусматривать производство новых видов продукции, которые не производятся в Республике Узбекистан или объемы производства которых в Республике Узбекистан не покрывают потребности внутреннего рынка.

✅ Инвестиционные проекты должны предусматривать изменение товарной позиции конечного продукта по сравнению с исходным сырьем на уровне одного из первых восьми знаков кода товарной номенклатуры внешнеэкономической деятельности Республики Узбекистан или увеличение объема продукции с добавленной стоимостью не менее чем на тридцать процентов.

❌ Не допускается реализация инвестиционных проектов, связанных с производством видов продукции, по которым в EIZ создана конкурентная среда, внутренний рынок насыщен или существуют местные производители, производящие аналогичную продукцию, объемы производства которых покрывают потребности внутреннего рынка.

✅ Создание современных производств или тщательная модернизация существующих производств с оснащением высокотехнологичным оборудованием и технологиями;

✅ В штате сотрудников участников EIZ граждане Республики Узбекистан должны составлять не менее 90% от общего числа сотрудников.

⚠️ *Примечание:* Данные требования не применяются к полностью экспортно-ориентированным инвестиционным проектам.""",
        'en': """📋 *Selection criteria for "Angren" FEZ participants*

Special requirements for investment projects proposed for implementation in free economic zones:

✅ Investment projects proposed for implementation in the FEZ territory must provide for the production of new types of products that are not produced in the Republic of Uzbekistan or the production volumes of which in the Republic of Uzbekistan do not meet the needs of the domestic market.

✅ Investment projects must provide for a change in the commodity position of the final product compared to the initial raw material at the level of one of the first eight digits of the commodity nomenclature code of foreign economic activity of the Republic of Uzbekistan or an increase in the volume of value-added products by at least thirty percent.

❌ Implementation of investment projects related to the production of types of products for which a competitive environment has been created in the FEZ, the domestic market is saturated, or there are local producers producing similar products, the production volumes of which meet the needs of the domestic market, is not allowed.

✅ Creation of modern production facilities or thorough modernization of existing production facilities with equipping with high-tech equipment and technologies;

✅ In the staff of FEZ participants, citizens of the Republic of Uzbekistan must constitute at least 90% of the total number of employees.

⚠️ *Note:* These requirements do not apply to fully export-oriented investment projects.""",
        'zh': """📋 *"安格伦"经济特区参与者选择标准*

对建议在自由经济区内实施的投资项目的特殊要求：

✅ 建议在经济特区内实施的投资项目必须规定生产乌兹别克斯坦共和国不生产或其生产量不能满足国内市场需求的新产品类型。

✅ 投资项目必须规定最终产品的商品位置相对于初始原材料在乌兹别克斯坦共和国对外经济活动商品分类编码前八位数字之一水平上的变化，或增值产品量至少增加30%。

❌ 不允许实施与生产在经济特区已形成竞争环境、国内市场饱和或存在生产类似产品且生产量满足国内市场需求的本地生产商的产品类型相关的投资项目。

✅ 创建现代化生产设施或对现有生产设施进行彻底现代化改造，配备高科技设备和技术；

✅ 在经济特区参与者的员工中，乌兹别克斯坦共和国公民必须至少占总员工数的90%。

⚠️ *注：* 这些要求不适用于完全出口导向的投资项目。"""
    },
    'prohibited_activities': {
        'uz': """🚫 *EIZ hududida taqiqlangan faoliyat turlari*

Maxsus iqtisodiy zonalar hududida faoliyatning quyidagi turlarini amalga oshirish taqiqlanadi:

• Ekologik standartlarga va mehnatni muhofaza qilish standartlariga javob bermaydigan ishlab chiqarishni;
• Qurol ve o'q-dorilar ishlab chiqarishni, qurol ve o'q-dorilar savdosini;
• Yadroviy materiallar ve radioaktiv moddalar ishlab chiqarishni, yadroviy materiallar ve radioaktiv moddalar savdosini;
• Alkogol va tamaki mahsulotlari ishlab chiqarishni;
• Xom teriga ishlov berishni, hayvonlarni haydab boqishni yoki so'yishni;
• Sement, beton, sement klinkeri, g'isht, temir-beton plitalar ishlab chiqarishni, ko'mir, ohak ve gipsdan mahsulot ishlab chiqarishni;
• Barcha turdagi chiqindilarni qayta ishlash, parchalash, yoqish, gazlashtirish, ularga kimyoviy vositalar bilan ishlov berish, ularni yakuniy ve (yoki) vaqtincha saqlash ve (yoki) yer ostiga ko'mib tashlashni;
• Neftni qayta ishlash zavodlarini, atom elektr stansiyalarini, yadroviy qurilmalarni, radiatsiyaviy manbalarni, qayta ishlangan yadroviy yoqilg'i, radioaktiv moddalar ve chiqindilar, shuningdek boshqa radioaktiv chiqindilarni saqlash, utilizatsiya qilish ve qayta ishlash uchun mo'ljallangan punktlar hamda qurilmalarni joylashtirishni.

⚠️ *Eslatma:* O'zbekiston Respublikasi Prezidentinin yoki O'zbekiston Respublikasi Vazirlar Mahkamasinin qarorlari bilan maxsus iqtisodiy zonalar hududida faoliyatning ayrim turlariga nisbatan taqiq ve cheklovlar joriy etilishi mumkin.""",
        'ru': """🚫 *Виды деятельности, запрещенные на территории EIZ*

На территории специальных экономических зон запрещается осуществление следующих видов деятельности:

• Производство, не соответствующее экологическим стандартам и стандартам охраны труда;
• Производство оружия и боеприпасов, торговля оружием и боеприпасами;
• Производство ядерных материалов и радиоактивных веществ, торговля ядерными материалами и радиоактивными веществами;
• Производство алкогольной и табачной продукции;
• Обработка сырых шкур, отгонное животноводство или убой животных;
• Производство цемента, бетона, цементного клинкера, кирпича, железобетонных плит, производство продукции из угля, извести и гипса;
• Переработка, утилизация, сжигание, газификация, химическая обработка всех видов отходов, их окончательное и (или) временное хранение и (или) захоронение под землей;
• Размещение нефтеперерабатывающих заводов, атомных электростанций, атомных установок, радиационных источников, пунктов и сооружений, предназначенных для хранения, утилизации и переработки отработавшего ядерного топлива, радиоактивных веществ и отходов, а также других радиоактивных отходов.

⚠️ *Примечание:* Решениями Президента Республики Узбекистан или Кабинета Министров Республики Узбекистан могут быть введены запреты и ограничения в отношении отдельных видов деятельности на территории специальных экономических зон.""",
        'en': """🚫 *Types of activities prohibited in the FEZ territory*

The following types of activities are prohibited in the territory of special economic zones:

• Production that does not meet environmental standards and labor protection standards;
• Production of weapons and ammunition, trade in weapons and ammunition;
• Production of nuclear materials and radioactive substances, trade in nuclear materials and radioactive substances;
• Production of alcoholic and tobacco products;
• Processing of raw hides, transhumance or slaughter of animals;
• Production of cement, concrete, cement clinker, bricks, reinforced concrete slabs, production of products from coal, lime and gypsum;
• Processing, disposal, incineration, gasification, chemical treatment of all types of waste, their final and/or temporary storage and/or underground burial;
• Placement of oil refineries, nuclear power plants, nuclear installations, radiation sources, points and facilities intended for storage, disposal and processing of spent nuclear fuel, radioactive substances and waste, as well as other radioactive waste.

⚠️ *Note:* By decisions of the President of the Republic of Uzbekistan or the Cabinet of Ministers of the Republic of Uzbekistan, prohibitions and restrictions may be introduced regarding certain types of activities in the territory of special economic zones.""",
        'zh': """🚫 *经济特区内禁止的活动类型*

特别经济区内禁止从事以下活动：

• 不符合环保标准和劳动保护标准的生产；
• 武器弹药的生产、武器弹药贸易；
• 核材料和放射性物质的生产、核材料和放射性物质贸易；
• 酒精和烟草产品的生产；
• 生皮加工、游牧畜牧业或动物屠宰；
• 水泥、混凝土、水泥熟料、砖、钢筋混凝土板的生产，煤炭、石灰和石膏产品的生产；
• 各类废物的加工、处置、焚烧、气化、化学处理，其最终和/或临时储存和/或地下填埋；
• 炼油厂、核电站、核装置、辐射源、用于储存、处置和处理乏核燃料、放射性物质和废物以及其他放射性废物的站点和设施的安置。

⚠️ *注：* 根据乌兹别克斯坦共和国总统或乌兹别克斯坦共和国内阁的决定，可对特别经济区境内的某些活动类型实行禁令和限制。"""
    },
    'registration_procedure': {
        'uz': """📄 *"Angren" EIZ qatnashchisini ro'yxatdan o'tkazish*

| **Investor** | EIZ qatnashchisini ro'yxatdan o'tkazish. Investor EIZ direksiyasi tomonidan investitsiya loyihasini amalga oshirish maqsadga muvofiqligi to'g'risidagi qarori olingan kundan boshlab, investor tomonidan tashkil etilgan tadbirkorlik subyektini davlat ro'yxatdan o'tkazish uchun EIZ joylashgan hududdagi ro'yxatdan o'tkazuvchi organga hujjatlarni taqdim etadi. | 5 ish kunida |
| **Direksiya va investor** | Yuridik shaxs investitsiya bitimi imzolanganidan ve EIZ ishtirokchilarinin reestriga kiritilganidan keyin EIZ ishtirokchisi maqomini oladi. EIZ ishtirokchilarining reestriga kiritish uchun investor tomonidan tashkil etilgan yuridik shaxs EIZ direksiyasiga yuridik shaxs sifatida davlat ro'yxatdan o'tkazilganlik to'g'risidagi guvohnomaning ko'chirma nusxasini ve EIZ ishtirokchilarinin reestriga kiritilganlik uchun O'zbekiston Respublikasi Vazirlar Mahkamasi tomonidan belgilanadigan miqdordagi to'lovni to'laganligini tasdiqlovchi hujjatni taqdim etadi. | 2 ish kunida |
| **Direksiya** | Yuridik shaxsni EIZ ishtirokchilarinin reestriga kiritadi ve O'zbekiston Respublikasi Vazirlar Mahkamasi tomonidan tasdiqlangan shakldagi EIZ ishtirokchisi guvohnomasini beradi. | EIZ qatnashchisi maqomini olgan kundan boshlab 2 ish kunida |
| **Direksiya** | Yuridik shaxsni EIZ ishtirokchilarinin reestriga kiritilganidan keyin bir ish kuni ichida bu haqda tegishli soliq, bojxona ve statistika organlarini xabardor qiladi. | 1 ish kuni mobaynida""",
        'ru': """📄 *Регистрация участника "Angren" EIZ*

| **Инвестор** | Регистрация участника EIZ. Со дня получения решения дирекции EIZ о целесообразности реализации инвестиционного проекта инвестор представляет в регистрирующий орган по месту нахождения EIZ документы для государственной регистрации созданного инвестором субъекта предпринимательства. | В течение 5 рабочих дней |
| **Дирекция и инвестор** | Юридическое лицо приобретает статус участника EIZ после подписания инвестиционного соглашения и внесения в реестр участников EIZ. Для внесения в реестр участников EIZ созданное инвестором юридическое лицо представляет в дирекцию EIZ копию свидетельства о государственной регистрации в качестве юридического лица и документ, подтверждающий уплату сбора за внесение в реестр участников EIZ в размере, устанавливаемом Кабинетом Министров Республики Узбекистан. | В течение 2 рабочих дней |
| **Дирекция** | Вносит юридическое лицо в реестр участников EIZ и выдает свидетельство участника EIZ по форме, утвержденной Кабинетом Министров Республики Узбекистан. | В течение 2 рабочих дней со дня приобретения статуса участника EIZ |
| **Дирекция** | В течение одного рабочего дня после внесения юридического лица в реестр участников EIZ уведомляет об этом соответствующие налоговые, таможенные и статистические органы. | В течение 1 рабочего дня""",
        'en': """📄 *Registration of "Angren" FEZ participant*

| **Investor** | Registration of FEZ participant. From the day of receiving the decision of the FEZ Directorate on the feasibility of implementing the investment project, the investor submits documents to the registering authority at the location of the FEZ for state registration of the business entity established by the investor. | Within 5 working days |
| **Directorate and investor** | The legal entity acquires the status of FEZ participant after signing the investment agreement and being entered in the register of FEZ participants. For entry into the register of FEZ participants, the legal entity established by the investor submits to the FEZ Directorate a copy of the certificate of state registration as a legal entity and a document confirming payment of the fee for entry into the register of FEZ participants in the amount established by the Cabinet of Ministers of the Republic of Uzbekistan. | Within 2 working days |
| **Directorate** | Enters the legal entity into the register of FEZ participants and issues a FEZ participant certificate in the form approved by the Cabinet of Ministers of the Republic of Uzbekistan. | Within 2 working days from the date of acquiring FEZ participant status |
| **Directorate** | Within one working day after entering the legal entity into the register of FEZ participants, notifies the relevant tax, customs and statistical authorities. | Within 1 working day""",
        'zh': """📄 *"安格伦"经济特区参与者注册*

| **投资者** | 经济特区参与者注册。自收到经济特区管理局关于投资项目实施可行性的决定之日起，投资者向经济特区所在地的注册机构提交文件，以注册投资者设立的商业实体。 | 5个工作日内 |
| **管理局和投资者** | 法人实体在签署投资协议并被列入经济特区参与者名册后获得经济特区参与者资格。为列入经济特区参与者名册，投资者设立的法人实体需向经济特区管理局提交作为法人的国家注册证书副本以及支付乌兹别克斯坦共和国内阁规定金额的经济特区参与者名册录入费的证明文件。 | 2个工作日内 |
| **管理局** | 将法人实体列入经济特区参与者名册，并颁发乌兹别克斯坦共和国内阁批准格式的经济特区参与者证书。 | 自获得经济特区参与者资格之日起2个工作日内 |
| **管理局** | 在将法人实体列入经济特区参与者名册后的一个工作日内，通知相关税务、海关和统计机构。 | 1个工作日内"""
    },
    'land_allocation': {
        'uz': """🏗️ *"Angren" EIZ qatnashchilariga yer uchastkalari ajratish tartibi*

| **Direksiya** | 1. Maxsus iqtisodiy zonalar direksiyalarining qarorlari bilan ma'qullangan investitsiya buyurtmanomalarida belgilangan hajmlardagi yer uchastkalari maxsus iqtisodiy zonalarin direksiyalari tomonidan elektron onlayn-auksionga chiqariladi.<br>2. Elektron onlayn-auksionga chiqariladigan yer uchastkasinin boshlang'ich narxi hamda har yilgi ijara to'lovi miqdori investitsiya buyurtmanomalarini ko'rib chiqish vaqtida Toshkent viloyati hokimligi qarori bilan belgilanadi. | Direksiya qarori bilan tasdiqlangan investitsiya loyihasi ma'qullangandan so'ng 1 ish kunida |
| **Investor** | 1. Auksionda qatnashish uchun elektron ariza topshiradi.<br>2. Auksion savdosida ishtirok etadi. | 1. 30 kun mobaynida<br>2. 1 ish kuni mobaynida |
| **"Elektron onlayn auksionlarni tashkil etish markazi" DUK** | 1. Auksion natijasi haqidaga bayonning bir nusxasini auksion g'olibiga, bir nusxasini tegishli Direksiyaga yuboradi. | 1 ish kuni mobaynida |
| **Direksiya** | 1. Operatordan auksion natijasi haqidaga bayonni olgan vaqtdan boshlab auksion g'olibiga yer maydonini uzoq muddatli ijaraga berish to'g'risida qaror chiqaradi. | 2 ish kuni mobaynida |
| **Direksiya va investor** | 1. Yer ijara shartnomasini imzolaydi. | 3 ish kuni mobaynida""",
        'ru': """🏗️ *Порядок выделения земельных участков участникам "Angren" EIZ*

| **Дирекция** | 1. Земельные участки в объемах, указанных в инвестиционных заявках, утвержденных решениями дирекций специальных экономических зон, выставляются дирекциями специальных экономических зон на электронный онлайн-аукцион.<br>2. Стартовая цена земельного участка, выставляемого на электронный онлайн-аукцион, а также размер ежегодной арендной платы определяются решением хокимията Ташкентской области при рассмотрении инвестиционных заявок. | В течение 1 рабочего дня после утверждения инвестиционного проекта решением Дирекции |
| **Инвестор** | 1. Подает электронную заявку для участия в аукционе.<br>2. Участвует в аукционе. | 1. В течение 30 дней<br>2. В течение 1 рабочего дня |
| **ГУК "Центр организации электронных онлайн-аукционов"** | 1. Направляет один экземпляр протокола о результатах аукциона победителю аукциона, один экземпляр соответствующей Дирекции. | В течение 1 рабочего дня |
| **Дирекция** | 1. С момента получения протокола о результатах аукциона от оператора выносит решение о предоставлении земельного участка победителю аукциона в долгосную аренду. | В течение 2 рабочих дней |
| **Дирекция и инвестor** | 1. Подписывают договор аренды земли. | В течение 3 рабочих дней""",
        'en': """🏗️ *Procedure for allocation of land plots to "Angren" FEZ participants*

| **Directorate** | 1. Land plots in the volumes specified in investment applications approved by decisions of the directorates of special economic zones are put up for electronic online auction by the directorates of special economic zones.<br>2. The starting price of the land plot put up for electronic online auction and the amount of annual rent are determined by the decision of the Tashkent region khokimiyat when considering investment applications. | Within 1 working day after approval of the investment project by the Directorate decision |
| **Investor** | 1. Submits electronic application to participate in the auction.<br>2. Participates in the auction. | 1. Within 30 days<br>2. Within 1 working day |
| **State Unitary Enterprise "Center for Organization of Electronic Online Auctions"** | 1. Sends one copy of the auction results protocol to the auction winner, one copy to the relevant Directorate. | Within 1 working day |
| **Directorate** | 1. From the moment of receiving the auction results protocol from the operator, makes a decision on providing the land plot to the auction winner for long-term lease. | Within 2 working days |
| **Directorate and investor** | 1. Sign the land lease agreement. | Within 3 working days""",
        'zh': """🏗️ *"安格伦"经济特区参与者土地分配程序*

| **管理局** | 1. 特别经济区管理局决定批准的投资申请中规定面积的土地由特别经济区管理局进行电子在线拍卖。<br>2. 电子在线拍卖土地的起拍价和年租金金额在审议投资申请时由塔什干州政府决定确定。 | 管理局决定批准投资项目后1个工作日内 |
| **投资者** | 1. 提交电子申请参加拍卖。<br>2. 参与拍卖。 | 1. 30天内<br>2. 1个工作日内 |
| **国家单一制企业"电子在线拍卖组织中心"** | 1. 将拍卖结果协议书一份发送给拍卖获胜者，一份发送给相关管理局。 | 1个工作日内 |
| **管理局** | 1. 自收到运营商发来的拍卖结果协议书之时起，做出将土地长期租赁给拍卖获胜者的决定。 | 2个工作日内 |
| **管理局和投资者** | 1. 签署土地租赁协议。 | 3个工作日内"""
    },
    'activity_types': {
        'uz': """🏭 *"Angren" EIZ hududidagi faoliyat turlari*

«Angren» EIZ xo'jalik yurituvchi subyektlari faoliyatining asosiy yo'nalishi erkin iqtisodiy zonaga kiruvchi mintaqanin ishlab chiqarish ve resurs salohiyatdan samarali foydalangan holda jahon bozorlarida raqobatbardosh yuqori qo'silgan qiymatga ega keng ko'lamli yuqori tekhnologik mahsulot ishlab chiqarish sifatida belgilab qo'yilgan.

«Angren» EIZ hududida minreal xom ashyo resurslarini chuqur qayta ishlash bo'yicha korxonalarni rivojantirish, mahalliy xom ashyo bazasida yuqori tekhnologik mahsulot ve yaqin kooperatsiya aloqali o'rnatish asosida materiallar ishlab chiqarish hamda erkin iqtisodiy zona korxonalari o'rtasinda va umuman respublika bo'yicha sanoat kooperatsiyasini rivojlantirish uchun barcha shart-sharoitlar yaratilgan.

«Angren» EIZni tashkil etish konsepsiyasidan ve tanlangan mezonlardan kelib chiqqan holda maxsus zona hududida quyidagi tarmoqlar ve yo'nalishlardagi korxonalar joylashtiriladi:

🔌 *Elektr ve elektronika sanoati:*
• Elektrotexnika
• Elektronika
• Maishiy texnika

⚙️ *Mashinasozlik ve avtomobilsozlik:*
• Qishloq xo'jaligi texnikasi
• Qurilish texnikasi
• Avtomobil komponentlari

🧪 *Kimyo ve neft-kimyo sanoati:*
• Polimer mahsulotlari
• Plastmassa mahsulotlari
• Kimyoviy tozalash vositalari

💊 *Farmatsevtika sanoati:*
• Dori-darmonlar
• Tibbiy buyumlar
• Vitaminlar ve qo'shimchalar

🍎 *Oziq-ovqat sanoati:*
• Meva-sabzavot mahsulotlarini chuqur qayta ishlash
• Go'sht ve sut mahsulotlari
• Konserva mahsulotlari

🏗️ *Qurilish materiallari sanoati:*
• Zamonaviy qurilish materiallari
• Issiqlik izolatsiya materiallari
• Dekorativ materiallar

⛏️ *Konchilik sanoati:*
• Foydali qazilmalarni qayta ishlash
• Mineral xom ashyolarni chuqur qayta ishlash

👞 *Charm-poyabzal sanoati:*
• Charm mahsulotlari
• Poyabzal
• Sumkalar ve aksessuarlar

👕 *Yengil sanoat:*
• To'qimachilik
• Tikuvchilik
• Trikotaj

🚚 *Logistika va xizmat ko'rsatish:*
• Omborxona biznesi
• Transport xizmatlari
• Texnik xizmat ko'rsatish

🔬 *Boshqa yuqori tekhnologik sanoatlar:*
• Biotekhnologiyalar
• Axborot tekhnologiyalari
• Yangi materiallar""",
        'ru': """🏭 *Виды деятельности на территории "Angren" EIZ*

Основное направление деятельности хозяйствующих субъектов «Ангрен» EIZ определено как производство широкого спектра высокотехнологичной продукции с высокой добавленной стоимостью, конкурентоспособной на мировых рынках, при эффективном использовании производственного и ресурсного потенциала региона, входящего в свободную экономическую зону.

На территории «Ангрен» EIZ созданы все условия для развития предприятий по глубокой переработке минеральных сырьевых ресурсов, производства материалов на основе местной сырьевой базы с установлением тесных кооперационных связей, а также развития промышленной кооперации между предприятиями свободной экономической зоны и в целом по республике.

Исходя из концепции организации «Ангрен» EIZ и выбранных критериев, на территории специальной зоны размещаются предприятия следующих отраслей и направлений:

🔌 *Электротехническая и электронная промышленность:*
• Электротехника
• Электроника
• Бытовая техника

⚙️ *Машиностроение и автомобилестроение:*
• Сельскохозяйственная техника
• Строительная техника
• Автомобильные компоненты

🧪 *Химическая и нефтехимическая промышленность:*
• Полимерные изделия
• Пластмассовые изделия
• Химические чистящие средства

💊 *Фармацевтическая промышленность:*
• Лекарственные препараты
• Медицинские изделия
• Витамины и добавки

🍎 *Пищевая промышленность:*
• Глубокая переработка плодоовощной продукции
• Мясные и молочные продукты
• Консервные продукты

🏗️ *Промышленность строительных материалов:*
• Современные строительные материалы
• Теплоизоляционные материалы
• Декоративные материалы

⛏️ *Горнодобывающая промышленность:*
• Переработка полезных ископаемых
• Глубокая переработка минерального сырья

👞 *Кожевенно-обувная промышленность:*
• Кожевенные изделия
• Обувь
• Сумки и аксессуары

👕 *Легкая промышленность:*
• Текстиль
• Швейные изделия
• Трикотаж

🚚 *Логистика и услуги:*
• Складской бизнес
• Транспортные услуги
• Техническое обслуживание

🔬 *Другие высокотехнологичные отрасли:*
• Биотехнологии
• Информационные технологии
• Новые материалы""",
        'en': """🏭 *Types of activities in the "Angren" FEZ territory*

The main direction of activity of economic entities of "Angren" FEZ is defined as the production of a wide range of high-tech products with high added value, competitive on world markets, with efficient use of the production and resource potential of the region included in the free economic zone.

All conditions have been created in the "Angren" FEZ territory for the development of enterprises for deep processing of mineral resources, production of materials based on local raw material base with establishment of close cooperation ties, as well as development of industrial cooperation between enterprises of the free economic zone and throughout the republic.

Based on the concept of organization of "Angren" FEZ and selected criteria, enterprises of the following industries and directions are located in the special zone territory:

🔌 *Electrical and electronics industry:*
• Electrical engineering
• Electronics
• Household appliances

⚙️ *Mechanical engineering and automotive industry:*
• Agricultural machinery
• Construction machinery
• Automotive components

🧪 *Chemical and petrochemical industry:*
• Polymer products
• Plastic products
• Chemical cleaning agents

💊 *Pharmaceutical industry:*
• Medicines
• Medical devices
• Vitamins and supplements

🍎 *Food industry:*
• Deep processing of fruit and vegetable products
• Meat and dairy products
• Canned products

🏗️ *Construction materials industry:*
• Modern construction materials
• Thermal insulation materials
• Decorative materials

⛏️ *Mining industry:*
• Processing of minerals
• Deep processing of mineral raw materials

👞 *Leather and footwear industry:*
• Leather goods
• Footwear
• Bags and accessories

👕 *Light industry:*
• Textiles
• Garments
• Knitwear

🚚 *Logistics and services:*
• Warehouse business
• Transport services
• Maintenance services

🔬 *Other high-tech industries:*
• Biotechnology
• Information technology
• New materials""",
        'zh': """🏭 *"安格伦"经济特区境内的活动类型*

"安格伦"经济特区经济实体的主要活动方向被定义为：高效利用进入自由经济区的地区的生产和资源潜力，生产在世界市场上具有竞争力的高附加值高科技产品。

在"安格伦"经济特区境内，已为发展矿产资源深加工企业、基于本地原材料基地建立紧密合作关系生产材料，以及发展自由经济区企业之间乃至整个共和国的产业合作创造了所有条件。

根据"安格伦"经济特区的组织理念和选定标准，特别区内安置以下行业和方向的企业：

🔌 *电气和电子工业:*
• 电气工程
• 电子产品
• 家用电器

⚙️ *机械工程和汽车工业:*
• 农业机械
• 工程机械
• 汽车零部件

🧪 *化学和石化工业:*
• 聚合物产品
• 塑料制品
• 化学清洁剂

💊 *制药工业:*
• 药品
• 医疗器械
• 维生素和补充剂

🍎 *食品工业:*
• 果蔬产品深加工
• 肉奶制品
• 罐头产品

🏗️ *建筑材料工业:*
• 现代建筑材料
• 隔热材料
• 装饰材料

⛏️ *采矿业:*
• 矿物加工
• 矿产资源深加工

👞 *皮革鞋类工业:*
• 皮革制品
• 鞋类
• 箱包和配饰

👕 *轻工业:*
• 纺织品
• 服装
• 针织品

🚚 *物流和服务:*
• 仓储业务
• 运输服务
• 维修服务

🔬 *其他高科技产业:*
• 生物技术
• 信息技术
• 新材料"""
    },

    # ========== KORXONALAR BO'LIMI ==========
    'companies_overview': {
        'uz': """🏢 *"Angren" EIZ hududida faoliyat olib borayotgan korxonalar*

"Angren" Erkin iqtisodiy zona direksiyasi hududida:
Quyidagi sohalar bo'yicha faoliyat olib borayotgan korxonalar:""",
        'ru': """🏢 *Действующие предприятия на территории "Angren" EIZ*

На территории Дирекции "Angren" Свободной экономической зоны:
Предприятия, действующие по следующим отраслям:""",
        'en': """🏢 *Operating companies in "Angren" FEZ territory*

In the territory of "Angren" Free Economic Zone Directorate:
Companies operating in the following industries:""",
        'zh': """🏢 *"安格伦"经济特区境内运营中的企业*

在"安格伦"自由经济区管理局境内:
以下行业运营的企业:"""
    },

    'light_industry': {
        'uz': "👕 Yengil sanoat",
        'ru': "👕 Легкая промышленность",
        'en': "👕 Light industry",
        'zh': "👕 轻工业"
    },

    'chemical_petrochemical': {
        'uz': "🧪 Kimyo va neftkimyo sanoati",
        'ru': "🧪 Химическая и нефтехимическая промышленность",
        'en': "🧪 Chemical and petrochemical industry",
        'zh': "🧪 化学和石化工业"
    },

    'construction_materials': {
        'uz': "🏗️ Qurilish materiallari sanoati",
        'ru': "🏗️ Промышленность строительных материалов",
        'en': "🏗️ Construction materials industry",
        'zh': "🏗️ 建筑材料工业"
    },

    'logistics_services': {
        'uz': "🚚 Logistika xizmati",
        'ru': "🚚 Логистические услуги",
        'en': "🚚 Logistics services",
        'zh': "🚚 物流服务"
    },

    'machinery_parts': {
        'uz': "⚙️ Mashinasozlik va ehtiyot qismlari sanoati",
        'ru': "⚙️ Машиностроение и производство запчастей",
        'en': "⚙️ Machinery manufacturing and parts industry",
        'zh': "⚙️ 机械制造和零部件工业"
    },

    'furniture_paper': {
        'uz': "🪑 Mebel va qog'oz sanoati",
        'ru': "🪑 Мебельная и бумажная промышленность",
        'en': "🪑 Furniture and paper industry",
        'zh': "🪑 家具和造纸工业"
    },

    'metallurgy': {
        'uz': "⚒️ Metallurgiya sanoati",
        'ru': "⚒️ Металлургическая промышленность",
        'en': "⚒️ Metallurgy industry",
        'zh': "⚒️ 冶金工业"
    },

    'oil_chemical': {
        'uz': "🛢️ Neft va kimyo sanoati",
        'ru': "🛢️ Нефтяная и химическая промышленность",
        'en': "🛢️ Oil and chemical industry",
        'zh': "🛢️ 石油和化学工业"
    },

    'food_industry': {
        'uz': "🍎 Oziq ovqat sanoati",
        'ru': "🍎 Пищевая промышленность",
        'en': "🍎 Food industry",
        'zh': "🍎 食品工业"
    },

    'pharmaceutical': {
        'uz': "💊 Farmatsevtika sanoati",
        'ru': "💊 Фармацевтическая промышленность",
        'en': "💊 Pharmaceutical industry",
        'zh': "💊 制药工业"
    },

    'service_industry': {
        'uz': "🏢 Xizmat ko'rsatish sanoati",
        'ru': "🏢 Сфера услуг",
        'en': "🏢 Service industry",
        'zh': "🏢 服务业"
    },

    'leather_footwear': {
        'uz': "👞 Charm poyabzal sanoati",
        'ru': "👞 Кожевенно-обувная промышленность",
        'en': "👞 Leather and footwear industry",
        'zh': "👞 皮革鞋类工业"
    },

    'electrotechnical': {
        'uz': "🔌 Elektrotexnika sanoati",
        'ru': "🔌 Электротехническая промышленность",
        'en': "🔌 Electrotechnical industry",
        'zh': "🔌 电气工业"
    },

    'no_companies': {
        'uz': "📭 Bu sohada hali korxonalar qo'shilmagan",
        'ru': "📭 В этой отрасли пока нет добавленных предприятий",
        'en': "📭 No companies added yet in this industry",
        'zh': "📭 该行业尚未添加任何企业"
    },

    'company_add': {
        'uz': "➕ Korxona qo'shish (Admin)",
        'ru': "➕ Добавить предприятие (Админ)",
        'en': "➕ Add company (Admin)",
        'zh': "➕ 添加企业 (管理员)"
    },

    'company_list': {
        'uz': "📋 Korxonalar ro'yxati",
        'ru': "📋 Список предприятий",
        'en': "📋 Companies list",
        'zh': "📋 企业列表"
    },

    'company_delete': {
        'uz': "🗑️ Korxonani o'chirish",
        'ru': "🗑️ Удалить предприятие",
        'en': "🗑️ Delete company",
        'zh': "🗑️ 删除企业"
    },

    'select_industry': {
        'uz': "🏭 Korxona faoliyat turini tanlang:",
        'ru': "🏭 Выберите вид деятельности предприятия:",
        'en': "🏭 Select company activity type:",
        'zh': "🏭 选择企业活动类型:"
    },

    'enter_city_district': {
        'uz': "🏙️ Shahar (tuman) nomini kiriting:",
        'ru': "🏙️ Введите название города (района):",
        'en': "🏙️ Enter city (district) name:",
        'zh': "🏙️ 输入城市（区）名称:"
    },

    'enter_block_name': {
        'uz': "🏗️ Blok nomini kiriting:",
        'ru': "🏗️ Введите название блока:",
        'en': "🏗️ Enter block name:",
        'zh': "🏗️ 输入区块名称:"
    },

    'enter_company_name': {
        'uz': "🏢 Korxona nomini kiriting:",
        'ru': "🏢 Введите название предприятия:",
        'en': "🏢 Enter company name:",
        'zh': "🏢 输入企业名称:"
    },

    'enter_project_name': {
        'uz': "📋 Loyiha nomini kiriting:",
        'ru': "📋 Введите название проекта:",
        'en': "📋 Enter project name:",
        'zh': "📋 输入项目名称:"
    },

    'enter_project_description': {
        'uz': "📝 Loyiha tavsifini kiriting:",
        'ru': "📝 Введите описание проекта:",
        'en': "📝 Enter project description:",
        'zh': "📝 输入项目描述:"
    },

    'enter_investment_amount': {
        'uz': "💰 Investitsiya miqdorini kiriting (USD):",
        'ru': "💰 Введите сумму инвестиций (USD):",
        'en': "💰 Enter investment amount (USD):",
        'zh': "💰 输入投资金额 (美元):"
    },

    'enter_jobs_created': {
        'uz': "👥 Yaratilgan ish o'rinlari sonini kiriting:",
        'ru': "👥 Введите количество созданных рабочих мест:",
        'en': "👥 Enter number of jobs created:",
        'zh': "👥 输入创造的就业岗位数量:"
    },

    'enter_contact_info': {
        'uz': "📞 Kontakt ma'lumotini kiriting:",
        'ru': "📞 Введите контактную информацию:",
        'en': "📞 Enter contact information:",
        'zh': "📞 输入联系信息:"
    },

    'company_photo': {
        'uz': "📷 Korxona rasmini yuklang (ixtiyoriy):",
        'ru': "📷 Загрузите фото предприятия (необязательно):",
        'en': "📷 Upload company photo (optional):",
        'zh': "📷 上传企业照片 (可选):"
    },

    'company_success': {
        'uz': "✅ Korxona muvaffaqiyatli qo'shildi!",
        'ru': "✅ Предприятие успешно добавлено!",
        'en': "✅ Company successfully added!",
        'zh': "✅ 企业添加成功!"
    },

    'company_delete_success': {
        'uz': "✅ Korxona muvaffaqiyatli o'chirildi!",
        'ru': "✅ Предприятие успешно удалено!",
        'en': "✅ Company successfully deleted!",
        'zh': "✅ 企业删除成功!"
    },

    'upload_allowed_formats': {
        'uz': """⬆️ Endi hujjat yuklang:

Ruxsat etilgan formatlar:
📕 PDF (.pdf)
📘 Word (.doc, .docx)
📗 Excel (.xls, .xlsx)
🖼️ Rasm (.jpg, .jpeg, .png)
📄 Matn (.txt)

Maksimal hajmi: 20 MB""",
        'ru': """⬆️ Теперь загрузите документ:

Разрешенные форматы:
📕 PDF (.pdf)
📘 Word (.doc, .docx)
📗 Excel (.xls, .xlsx)
🖼️ Изображение (.jpg, .jpeg, .png)
📄 Текст (.txt)

Максимальный размер: 20 MB""",
        'en': """⬆️ Now upload document:

Allowed formats:
📕 PDF (.pdf)
📘 Word (.doc, .docx)
📗 Excel (.xls, .xlsx)
🖼️ Image (.jpg, .jpeg, .png)
📄 Text (.txt)

Maximum size: 20 MB""",
        'zh': """⬆️ 现在上传文件:

允许的格式:
📕 PDF (.pdf)
📘 Word (.doc, .docx)
📗 Excel (.xls, .xlsx)
🖼️ 图片 (.jpg, .jpeg, .png)
📄 文本 (.txt)

最大大小: 20 MB"""
    },

    'invalid_format': {
        'uz': "❌ Ruxsat etilmagan fayl formati! Ruxsat etilgan formatlar: PDF, Word, Excel, Rasm, Matn",
        'ru': "❌ Неподдерживаемый формат файла! Разрешенные форматы: PDF, Word, Excel, Изображение, Текст",
        'en': "❌ Unsupported file format! Allowed formats: PDF, Word, Excel, Image, Text",
        'zh': "❌ 不支持的文件格式！允许的格式：PDF、Word、Excel、图片、文本"
    }
}

# ==================== GLOBAL O'ZGARUVCHILAR ====================
user_data = {}
user_states = {}
land_states = {}
company_states = {}
news_states = {}  # admin news upload states

DOCUMENT_TYPES = {
    'uz': ["📄 PDF", "📄 Word", "📄 Excel", "📄 Rasm", "📄 Qonunlar", "📄 Shartnoma", "📄 Hisobot", "📄 Boshqa"],
    'ru': ["📄 PDF", "📄 Word", "📄 Excel", "📄 Изображение", "📄 Законы", "📄 Договор", "📄 Отчет", "📄 Другое"],
    'en': ["📄 PDF", "📄 Word", "📄 Excel", "📄 Image", "📄 Laws", "📄 Contract", "📄 Report", "📄 Other"],
    'zh': ["📄 PDF", "📄 Word", "📄 Excel", "📄 图片", "📄 法律文件", "📄 合同", "📄 报告", "📄 其他"]
}

BLOCK_CODES = {
    'uz': ["🏭 Angren-1", "🏭 Angren-2", "🏭 Aqcha", "🏭 Ohangaron"],
    'ru': ["🏭 Angren-1", "🏭 Angren-2", "🏭 Aqcha", "🏭 Ohangaron"],
    'en': ["🏭 Angren-1", "🏭 Angren-2", "🏭 Aqcha", "🏭 Ohangaron"],
    'zh': ["🏭 Angren-1区", "🏭 Angren-2区", "🏭 Aqcha区", "🏭 Ohangaron区"]
}

# Region-based block filtering (so each region gets its own blocks)
REGION_BLOCK_KEYWORDS = {
    'angren_city': ['Angren-1', 'Angren-2', 'Aqcha'],
    'ohangaron_city': ['Ohangaron'],
    'ohangaron_district': ['Ohangaron'],
}


def get_block_codes_for_region(lang, region_key):
    """Return block code buttons filtered by selected region."""
    codes = BLOCK_CODES.get(lang, BLOCK_CODES.get('uz', []))
    keys = REGION_BLOCK_KEYWORDS.get(region_key)
    if not keys:
        return list(codes)
    out = [c for c in codes if any(k in c for k in keys)]
    return out or list(codes)


INDUSTRY_TYPES = {
    'uz': [
        "👕 Yengil sanoat",
        "🧪 Kimyo va neftkimyo sanoati",
        "🏗️ Qurilish materiallari sanoati",
        "🚚 Logistika xizmati",
        "⚙️ Mashinasozlik va ehtiyot qismlari sanoati",
        "🪑 Mebel va qog'oz sanoati",
        "⚒️ Metallurgiya sanoati",
        "🛢️ Neft va kimyo sanoati",
        "🍎 Oziq ovqat sanoati",
        "💊 Farmatsevtika sanoati",
        "🏢 Xizmat ko'rsatish sanoati",
        "👞 Charm poyabzal sanoati",
        "🔌 Elektrotexnika sanoati"
    ],
    'ru': [
        "👕 Легкая промышленность",
        "🧪 Химическая и нефтехимическая промышленность",
        "🏗️ Промышленность строительных материалов",
        "🚚 Логистические услуги",
        "⚙️ Машиностроение и производство запчастей",
        "🪑 Мебельная и бумажная промышленность",
        "⚒️ Металлургическая промышленность",
        "🛢️ Нефтяная и химическая промышленность",
        "🍎 Пищевая промышленность",
        "💊 Фармацевтическая промышленность",
        "🏢 Сфера услуг",
        "👞 Кожевенно-обувная промышленность",
        "🔌 Электротехническая промышленность"
    ],
    'en': [
        "👕 Light industry",
        "🧪 Chemical and petrochemical industry",
        "🏗️ Construction materials industry",
        "🚚 Logistics services",
        "⚙️ Machinery manufacturing and parts industry",
        "🪑 Furniture and paper industry",
        "⚒️ Metallurgy industry",
        "🛢️ Oil and chemical industry",
        "🍎 Food industry",
        "💊 Pharmaceutical industry",
        "🏢 Service industry",
        "👞 Leather and footwear industry",
        "🔌 Electrotechnical industry"
    ],
    'zh': [
        "👕 轻工业",
        "🧪 化学和石化工业",
        "🏗️ 建筑材料工业",
        "🚚 物流服务",
        "⚙️ 机械制造和零部件工业",
        "🪑 家具和造纸工业",
        "⚒️ 冶金工业",
        "🛢️ 石油和化学工业",
        "🍎 食品工业",
        "💊 制药工业",
        "🏢 服务业",
        "👞 皮革鞋类工业",
        "🔌 电气工业"
    ]
}


# ==================== INDUSTRY TYPE HELPERS (CANONICAL UZ STORAGE) ====================
# We store companies.industry_type as Uzbek (canonical) so filtering works in all UI languages.
# When displaying, we translate canonical Uzbek label to user's language.

def _industry_index_from_uz(industry_uz: str):
    try:
        return (INDUSTRY_TYPES.get('uz') or []).index(industry_uz)
    except Exception:
        return None


def get_industry_display(industry_uz: str, lang: str) -> str:
    idx = _industry_index_from_uz(industry_uz)
    if idx is None:
        return industry_uz or ''
    lst = INDUSTRY_TYPES.get(lang) or INDUSTRY_TYPES.get('uz') or []
    if 0 <= idx < len(lst):
        return lst[idx]
    return industry_uz or ''


def normalize_industry_to_uz(selected_text: str, user_lang: str) -> str:
    """Map industry label in UI language -> canonical Uzbek label.

    IMPORTANT: This must ALWAYS return a non-empty string when selected_text matches a known industry.
    Otherwise filtering becomes unscoped and shows companies from other industries.
    """
    if not selected_text:
        return ''

    lst = INDUSTRY_TYPES.get(user_lang) or INDUSTRY_TYPES.get('uz') or []
    try:
        idx = lst.index(selected_text)
    except ValueError:
        # If we couldn't find it in the current UI language list, try to normalize from any language.
        return normalize_industry_any_to_uz(selected_text)

    uz_lst = INDUSTRY_TYPES.get('uz') or []
    if 0 <= idx < len(uz_lst):
        return uz_lst[idx]
    return selected_text


def normalize_industry_any_to_uz(label: str) -> str:
    """Normalize any known industry label (uz/ru/en/zh) to canonical Uzbek label."""
    if not label:
        return ''
    uz_lst = INDUSTRY_TYPES.get('uz') or []
    for lc in ('uz', 'ru', 'en', 'zh'):
        lst = INDUSTRY_TYPES.get(lc) or []
        try:
            idx = lst.index(label)
        except ValueError:
            continue
        if 0 <= idx < len(uz_lst):
            return uz_lst[idx]
    return label


# ==================== RUXSAT ETILGAN FAYL FORMATLARI ====================
ALLOWED_FILE_TYPES = {
    'pdf': ['application/pdf'],
    'doc': ['application/msword'],
    'docx': ['application/vnd.openxmlformats-officedocument.wordprocessingml.document'],
    'xls': ['application/vnd.ms-excel'],
    'xlsx': ['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'],
    'jpg': ['image/jpeg', 'image/jpg'],
    'jpeg': ['image/jpeg'],
    'png': ['image/png'],
    'txt': ['text/plain']
}


def is_allowed_file_type(mime_type, file_name):
    """
    Fayl formati ruxsat etilganligini tekshirish
    """
    extension = file_name.split('.')[-1].lower() if '.' in file_name else ''

    for ext, mime_list in ALLOWED_FILE_TYPES.items():
        if mime_type in mime_list or extension == ext:
            return ext, mime_type

    return None, None


# ==================== FUNKSIYALAR ====================
def get_user_lang(user_id):
    # Foydalanuvchi tilini olish (RAM -> SQLite fallback)
    try:
        if user_id in user_data and 'language' in user_data[user_id]:
            return user_data[user_id].get('language', 'uz')
    except Exception:
        pass
    try:
        conn = sqlite3.connect(DB_NAME, timeout=5)
        cur = conn.cursor()
        cur.execute('SELECT language FROM bot_users WHERE user_id=?', (user_id,))
        row = cur.fetchone()
        conn.close()
        if row and row[0]:
            return row[0]
    except Exception:
        pass
    return 'uz'


def get_text(key, user_id):
    lang = get_user_lang(user_id)
    return TEXTS.get(key, {}).get(lang, TEXTS.get(key, {}).get('uz', ''))


# ==================== TUGMA MATNINI ANIQLASH (TILGA BOG'LIQ EMAS) ====================
# Eslatma: bot qayta ishga tushganda user_data (RAM) tozalanib ketishi mumkin.
# Shu sabab, foydalanuvchi klaviaturadagi (oldingi tilda) tugmani bosganda ham
# to'g'ri handler ishlashi uchun tugma matnini barcha tillar bo'yicha tekshiramiz.
BUTTON_KEYS = {
    # Main menu
    'menu_lots', 'menu_info', 'menu_contact', 'menu_documents', 'menu_news', 'menu_companies', 'menu_language',
    # Admin / lists
    'doc_upload', 'doc_list', 'delete_doc',
    'add_land_area', 'land_list', 'land_delete',
    'company_add', 'company_list', 'company_delete',
    # Other
    'cancel_upload', 'back_main', 'clear_chat',
    'add_another_language', 'finish_adding', 'skip_photo'
}


def resolve_button_key(user_text: str):
    """Foydalanuvchi yuborgan matn qaysi tugmaga tegishli ekanini aniqlaydi (tilga bog'liq emas).

    Agar bot qayta ishga tushib, user_data dagi til yo'qolsa ham,
    foydalanuvchi eski klaviaturadan (masalan, ru) tugma bosganda handler ishlaydi.
    """
    if not isinstance(user_text, str):
        return None
    t = user_text.strip()
    for key in BUTTON_KEYS:
        langs = TEXTS.get(key, {})
        if not isinstance(langs, dict):
            continue
        for v in langs.values():
            if isinstance(v, str) and t == v.strip():
                return key
    return None


# ==================== HUJJATLAR FUNKSIYALARI ====================
def load_documents():
    if os.path.exists(DOCUMENTS_DB):
        try:
            with open(DOCUMENTS_DB, 'r', encoding='utf-8') as f:
                return json.load(f)
        except:
            return {}
    return {}


def save_documents(docs):
    with open(DOCUMENTS_DB, 'w', encoding='utf-8') as f:
        json.dump(docs, f, ensure_ascii=False, indent=2)


def add_document(doc_id, doc_info):
    docs = load_documents()
    docs[doc_id] = doc_info
    save_documents(docs)


def delete_document(doc_id):
    docs = load_documents()
    if doc_id in docs:
        file_path = docs[doc_id].get('file_path')
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
                logger.info(f"Fayl o'chirildi: {file_path}")
            except Exception as e:
                logger.error(f"Fayl o'chirishda xatolik: {e}")
        del docs[doc_id]
        save_documents(docs)
        return True
    return False


def get_documents_for_language(lang='uz'):
    """Backward-compatible helper.

    Old implementation filtered by doc_info['language'] which caused documents to disappear
    when admin language was not Uzbek.

    Current behavior:
    - lang == 'all' -> returns all docs
    - Otherwise -> returns docs with matching language, BUT also includes docs without language
      (legacy records) and defaults them to Uzbek in UI.
    """
    docs = load_documents()
    if lang == 'all':
        return docs
    filtered_docs = {}
    for doc_id, doc_info in docs.items():
        dlang = doc_info.get('language') or 'uz'
        if dlang == lang:
            filtered_docs[doc_id] = doc_info
    return filtered_docs


# ==================== ADMIN TEKSHIRISH ====================
def is_admin(user_id):
    return user_id in ADMIN_IDS


def show_admin_menu(user_id):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    btn1 = types.KeyboardButton(get_text('doc_upload', user_id))
    btn2 = types.KeyboardButton(get_text('doc_list', user_id))
    btn3 = types.KeyboardButton(get_text('delete_doc', user_id))
    btn4 = types.KeyboardButton(get_text('add_land_area', user_id))
    btn5 = types.KeyboardButton(get_text('land_list', user_id))
    btn6 = types.KeyboardButton(get_text('land_delete', user_id))
    btn7 = types.KeyboardButton(get_text('company_add', user_id))
    btn8 = types.KeyboardButton(get_text('company_list', user_id))
    btn9 = types.KeyboardButton(get_text('company_delete', user_id))
    btn10 = types.KeyboardButton(get_text('back_main', user_id))
    markup.add(btn1, btn2, btn3, btn4, btn5, btn6, btn7, btn8, btn9, btn10)
    return markup


# ==================== SQLITE DATABASE FUNCTIONS ====================
def init_db():
    """
    SQLite ma'lumotlar bazasini yaratish va ko'p tilli strukturani o'rnatish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        # 1. Asosiy land_areas jadvali (area_name ustunisiz)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS land_areas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                region TEXT DEFAULT 'angren_city',
                block_code TEXT NOT NULL DEFAULT '',
                area_size REAL NOT NULL,
                coordinates TEXT NOT NULL,
                photo_path TEXT,
                status TEXT DEFAULT 'available',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # 2. Ko'p tilli tarjimalar jadvali
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS land_area_translations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                land_area_id INTEGER NOT NULL,
                language TEXT NOT NULL,
                area_name TEXT NOT NULL,
                description TEXT,
                investment_required TEXT,
                contact_person TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (land_area_id) REFERENCES land_areas(id) ON DELETE CASCADE,
                UNIQUE(land_area_id, language)
            )
        ''')

        # 2.1 Hudud bo'yicha umumiy yer maydoni ma'lumotlari
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS land_region_info (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                region TEXT NOT NULL,
                block_name TEXT,
                total_area REAL,
                placed_area REAL,
                photo_file_id TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(region)
            )
        ''')

        # 3. Korxonalar jadvali
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS companies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                industry_type TEXT NOT NULL,
                city_district TEXT NOT NULL,
                block_name TEXT NOT NULL,
                photo_path TEXT,
                status TEXT DEFAULT 'active',
                investment_amount REAL,
                jobs_created INTEGER,
                contact_info TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # 4. Korxonalar uchun ko'p tilli tarjimalar jadvali
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS company_translations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL,
                language TEXT NOT NULL,
                company_name TEXT NOT NULL,
                project_name TEXT NOT NULL,
                project_description TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
                UNIQUE(company_id, language)
            )
        ''')

        conn.commit()
        conn.close()
        logger.info("✅ SQLite DB muvaffaqiyatli yangilandi.")

        # Test ma'lumotlarini qo'shish (agar bo'sh bo'lsa)
        add_test_land_areas()
        add_test_companies()

    except Exception as e:
        logger.error(f"❌ SQLite DB ishga tushirishda xatolik: {e}")


def update_database_schema():
    """
    Mavjud ma'lumotlar bazasi strukturasi yangilansin
    """
    try:
        if not os.path.exists(DB_NAME):
            return

        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        # Land areas jadvaliga region ustunini qo'shish (agar yo'q bo'lsa)
        try:
            cursor.execute("PRAGMA table_info(land_areas)")
            cols = [row[1] for row in cursor.fetchall()]
            if 'region' not in cols:
                cursor.execute("ALTER TABLE land_areas ADD COLUMN region TEXT DEFAULT 'angren_city'")
                logger.info("✅ land_areas jadvaliga region ustuni qo'shildi.")
        except Exception as e:
            logger.error(f"land_areas jadvalini yangilashda xatolik: {e}")

        # land_region_info jadvalini yaratish (agar yo'q bo'lsa)
        try:
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='land_region_info'")
            if not cursor.fetchone():
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS land_region_info (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        region TEXT NOT NULL,
                        block_name TEXT,
                        total_area REAL,
                        placed_area REAL,
                        photo_file_id TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(region)
                    )
                ''')
                logger.info("✅ land_region_info jadvali yaratildi.")
        except Exception as e:
            logger.error(f"land_region_info jadvalini yaratishda xatolik: {e}")

        # Korxonalar jadvalini tekshirish
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='companies'")
        if not cursor.fetchone():
            # Jadval yo'q, yaratish
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS companies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    industry_type TEXT NOT NULL,
                    city_district TEXT NOT NULL,
                    block_name TEXT NOT NULL,
                    photo_path TEXT,
                    status TEXT DEFAULT 'active',
                    investment_amount REAL,
                    jobs_created INTEGER,
                    contact_info TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS company_translations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    company_id INTEGER NOT NULL,
                    language TEXT NOT NULL,
                    company_name TEXT NOT NULL,
                    project_name TEXT NOT NULL,
                    project_description TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
                    UNIQUE(company_id, language)
                )
            ''')

            logger.info("✅ Korxonalar jadvali yaratildi.")

        # MIGRATE_COMPANIES_COLUMNS_V2: mavjud bazalarda ustunlar yetishmasa qo'shib chiqamiz
        try:
            cursor.execute("PRAGMA table_info(companies)")
            cols = [r[1] for r in cursor.fetchall()]
            missing_cols = []
            if 'status' not in cols:
                missing_cols.append(("status", "TEXT DEFAULT 'active'"))
            if 'investment_amount' not in cols:
                missing_cols.append(("investment_amount", "REAL"))
            if 'jobs_created' not in cols:
                missing_cols.append(("jobs_created", "INTEGER DEFAULT 0"))
            if 'contact_info' not in cols:
                missing_cols.append(("contact_info", "TEXT"))
            if 'created_at' not in cols:
                missing_cols.append(("created_at", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"))
            if 'updated_at' not in cols:
                missing_cols.append(("updated_at", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"))

            for col, ddl in missing_cols:
                try:
                    cursor.execute(f"ALTER TABLE companies ADD COLUMN {col} {ddl}")
                    logger.info(f"✅ companies jadvaliga {col} ustuni qo'shildi.")
                except Exception as e:
                    logger.warning(f"companies jadvaliga {col} ustunini qo'shishda xatolik: {e}")

            # Eski yozuvlarda status NULL bo'lib qolgan bo'lishi mumkin - active qilib qo'yamiz
            try:
                cursor.execute("UPDATE companies SET status='active' WHERE status IS NULL OR TRIM(status)=''")
            except Exception as _e:
                logger.warning(f"companies status NULL ni yangilashda xatolik: {_e}")

            cursor.execute("PRAGMA table_info(company_translations)")
            tcols = [r[1] for r in cursor.fetchall()]
            if 'project_description' not in tcols:
                try:
                    cursor.execute("ALTER TABLE company_translations ADD COLUMN project_description TEXT")
                    logger.info("✅ company_translations jadvaliga project_description ustuni qo'shildi.")
                except Exception as e:
                    logger.warning(f"company_translations jadvalini yangilashda xatolik: {e}")
        except Exception as e:
            logger.warning(f"companies migratsiyasida xatolik: {e}")

        conn.commit()
        conn.close()

    except Exception as e:
        logger.error(f"❌ Bazani yangilashda xatolik: {e}")


def add_test_land_areas():
    """
    Test uchun ko'p tilli maydonlarni qo'shish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        # Mavjud maydonlarni tekshirish
        cursor.execute("SELECT COUNT(*) FROM land_areas")
        count = cursor.fetchone()[0]

        if count == 0:
            logger.info("⚠️ Bazada maydonlar yo'q. Test maydonlari qo'shilyapti...")

            # Test maydonlari
            test_areas = [
                {
                    'block_code': '🏭 Angren-1',
                    'area_size': 5.2,
                    'coordinates': '41.0256, 70.1432',
                    'photo_path': None,
                    'translations': {
                        'uz': {
                            'area_name': 'A1-01',
                            'description': 'Charm-poyabzal ishlab chiqarish uchun maydon',
                            'investment_required': '500,000 USD',
                            'contact_person': 'Xurshid Xasanov'
                        },
                        'ru': {
                            'area_name': 'A1-01',
                            'description': 'Участок для производства кожаной обуви',
                            'investment_required': '500,000 долларов США',
                            'contact_person': 'Хуршид Хасанов'
                        },
                        'en': {
                            'area_name': 'A1-01',
                            'description': 'Area for leather footwear production',
                            'investment_required': '500,000 USD',
                            'contact_person': 'Khurshid Khasanov'
                        },
                        'zh': {
                            'area_name': 'A1-01',
                            'description': '皮革鞋类生产区',
                            'investment_required': '500,000 美元',
                            'contact_person': 'Khurshid Khasanov'
                        }
                    }
                }
            ]

            for area in test_areas:
                # Asosiy ma'lumotlarni qo'shish
                cursor.execute('''
                    INSERT INTO land_areas (region, block_code, area_size, coordinates, photo_path, status)
                    VALUES (?, ?, ?, ?, ?)
                ''', (
                    area['block_code'],
                    area['area_size'],
                    area['coordinates'],
                    area['photo_path'],
                    'available'
                ))

                area_id = cursor.lastrowid

                # Har bir til uchun tarjimalarni qo'shish
                for lang_code, translation in area['translations'].items():
                    cursor.execute('''
                        INSERT INTO land_area_translations 
                        (land_area_id, language, area_name, description, investment_required, contact_person)
                        VALUES (?, ?, ?, ?, ?, ?)
                    ''', (
                        area_id,
                        lang_code,
                        translation['area_name'],
                        translation['description'],
                        translation['investment_required'],
                        translation['contact_person']
                    ))

            conn.commit()
            logger.info(f"✅ {len(test_areas)} ta test maydoni qo'shildi.")

        conn.close()
    except Exception as e:
        logger.error(f"Test maydonlarini qo'shishda xatolik: {e}")


def add_test_companies():
    """
    Test uchun ko'p tilli korxonalarni qo'shish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        # Mavjud korxonalarni tekshirish
        cursor.execute("SELECT COUNT(*) FROM companies")
        count = cursor.fetchone()[0]

        if count == 0:
            logger.info("⚠️ Bazada korxonalar yo'q. Test korxonalari qo'shilyapti...")

            # Test korxonalari
            test_companies = [
                {
                    'industry_type': '👕 Yengil sanoat',
                    'city_district': 'Angren shahri',
                    'block_name': 'Angren-1',
                    'photo_path': None,
                    'investment_amount': 1500000,
                    'jobs_created': 120,
                    'contact_info': '+99871 5028202',
                    'translations': {
                        'uz': {
                            'company_name': 'O\'zbekiston-Turkiya Textile',
                            'project_name': 'Pambuk tolasini qayta ishlash loyihasi',
                            'project_description': 'Yillik 5,000 tonna pambuk tolasini qayta ishlash quvvatiga ega zamonaviy korxona'
                        },
                        'ru': {
                            'company_name': 'Узбекистан-Турция Текстиль',
                            'project_name': 'Проект переработки хлопкового волокна',
                            'project_description': 'Современное предприятие с мощностью переработки 5,000 тонн хлопкового волокна в год'
                        },
                        'en': {
                            'company_name': 'Uzbekistan-Turkey Textile',
                            'project_name': 'Cotton fiber processing project',
                            'project_description': 'Modern enterprise with processing capacity of 5,000 tons of cotton fiber per year'
                        },
                        'zh': {
                            'company_name': '乌兹别克斯坦-土耳其纺织公司',
                            'project_name': '棉纤维加工项目',
                            'project_description': '年加工能力为5,000吨棉纤维的现代化企业'
                        }
                    }
                },
                {
                    'industry_type': '💊 Farmatsevtika sanoati',
                    'city_district': 'Angren shahri',
                    'block_name': 'Angren-2',
                    'photo_path': None,
                    'investment_amount': 2500000,
                    'jobs_created': 85,
                    'contact_info': '+99871 5028203',
                    'translations': {
                        'uz': {
                            'company_name': 'Angren Pharm',
                            'project_name': 'Dori-darmon ishlab chiqarish loyihasi',
                            'project_description': 'Yillik 10 million dona dori-darmon ishlab chiqarish quvvatiga ega zamonaviy farmatsevtika zavodi'
                        },
                        'ru': {
                            'company_name': 'Ангрен Фарм',
                            'project_name': 'Проект производства лекарственных препаратов',
                            'project_description': 'Современный фармацевтический завод с мощностью производства 10 миллионов единиц лекарств в год'
                        },
                        'en': {
                            'company_name': 'Angren Pharm',
                            'project_name': 'Pharmaceutical production project',
                            'project_description': 'Modern pharmaceutical plant with production capacity of 10 million units of medicines per year'
                        },
                        'zh': {
                            'company_name': '安格伦制药',
                            'project_name': '药品生产项目',
                            'project_description': '年生产能力为1000万单位药品的现代化制药厂'
                        }
                    }
                }
            ]

            for company in test_companies:
                # Asosiy ma'lumotlarni qo'shish
                cursor.execute('''
                    INSERT INTO companies (industry_type, city_district, block_name, photo_path, 
                                          investment_amount, jobs_created, contact_info, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    company['industry_type'],
                    company['city_district'],
                    company['block_name'],
                    company['photo_path'],
                    company['investment_amount'],
                    company['jobs_created'],
                    company['contact_info'],
                    'active'
                ))

                company_id = cursor.lastrowid

                # Har bir til uchun tarjimalarni qo'shish
                for lang_code, translation in company['translations'].items():
                    cursor.execute('''
                        INSERT INTO company_translations 
                        (company_id, language, company_name, project_name, project_description)
                        VALUES (?, ?, ?, ?, ?)
                    ''', (
                        company_id,
                        lang_code,
                        translation['company_name'],
                        translation['project_name'],
                        translation['project_description']
                    ))

            conn.commit()
            logger.info(f"✅ {len(test_companies)} ta test korxonasi qo'shildi.")

        conn.close()
    except Exception as e:
        logger.error(f"Test korxonalarni qo'shishda xatolik: {e}")


def get_land_areas(block_code=None, status='available', language='uz', region=None):
    """
    Tilga qarab maydonlarni olish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        # SQL query
        if block_code:
            query = '''
                SELECT 
                    la.id, la.block_code, la.area_size, la.coordinates, la.photo_path, la.status, la.created_at,
                    lat.area_name, lat.description, lat.investment_required, lat.contact_person
                FROM land_areas la
                LEFT JOIN land_area_translations lat ON la.id = lat.land_area_id AND lat.language = ?
                WHERE la.block_code = ?
                    AND la.status = ?
                    AND (? IS NULL OR la.region = ? OR la.region IS NULL OR la.region = '')
                ORDER BY la.created_at DESC
            '''
            cursor.execute(query, (language, block_code, status, region, region))
        else:
            query = '''
                SELECT 
                    la.id, la.block_code, la.area_size, la.coordinates, la.photo_path, la.status, la.created_at,
                    lat.area_name, lat.description, lat.investment_required, lat.contact_person
                FROM land_areas la
                LEFT JOIN land_area_translations lat ON la.id = lat.land_area_id AND lat.language = ?
                WHERE la.status = ?
                    AND (? IS NULL OR la.region = ? OR la.region IS NULL OR la.region = '')
                ORDER BY la.block_code, la.created_at DESC
            '''
            cursor.execute(query, (language, status, region, region))

        areas = cursor.fetchall()
        conn.close()

        result = []
        for area in areas:
            area_name = area[7]
            if not area_name:
                # Agar tarjima bo'lmasa, o'zbek tilida olish
                conn2 = sqlite3.connect(DB_NAME, timeout=10)
                cursor2 = conn2.cursor()
                cursor2.execute('''
                    SELECT area_name FROM land_area_translations 
                    WHERE land_area_id = ? AND language = 'uz' LIMIT 1
                ''', (area[0],))
                uz_name = cursor2.fetchone()
                if uz_name:
                    area_name = uz_name[0]
                else:
                    area_name = f"Maydon {area[0]}"
                conn2.close()

            result.append({
                'id': area[0],
                'block_code': area[1],
                'area_size': area[2],
                'coordinates': area[3],
                'photo_path': area[4],
                'status': area[5],
                'created_at': area[6],
                'area_name': area_name,
                'description': area[8] or '',
                'investment_required': area[9] or '',
                'contact_person': area[10] or '',
                'language': language
            })
        return result
    except Exception as e:
        logger.error(f"Bazadan maydon ma'lumotlarini olishda xatolik: {e}")
        return []


def get_land_area_by_id(area_id, language='uz'):
    """
    ID va til bo'yicha maydon ma'lumotlarini olish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        cursor.execute('''
            SELECT 
                la.id, la.block_code, la.area_size, la.coordinates, la.photo_path, la.status, la.created_at,
                lat.area_name, lat.description, lat.investment_required, lat.contact_person
            FROM land_areas la
            LEFT JOIN land_area_translations lat ON la.id = lat.land_area_id AND lat.language = ?
            WHERE la.id = ?
        ''', (language, area_id))

        area = cursor.fetchone()
        conn.close()

        if area:
            area_name = area[7]
            if not area_name:
                # Agar tarjima bo'lmasa, o'zbek tilida olish
                conn2 = sqlite3.connect(DB_NAME, timeout=10)
                cursor2 = conn2.cursor()
                cursor2.execute('''
                    SELECT area_name FROM land_area_translations 
                    WHERE land_area_id = ? AND language = 'uz' LIMIT 1
                ''', (area_id,))
                uz_name = cursor2.fetchone()
                if uz_name:
                    area_name = uz_name[0]
                else:
                    area_name = f"Maydon {area_id}"
                conn2.close()

            return {
                'id': area[0],
                'block_code': area[1],
                'area_size': area[2],
                'coordinates': area[3],
                'photo_path': area[4],
                'status': area[5],
                'created_at': area[6],
                'area_name': area_name,
                'description': area[8] or '',
                'investment_required': area[9] or '',
                'contact_person': area[10] or '',
                'language': language
            }

        return None
    except Exception as e:
        logger.error(f"Maydon ma'lumotini olishda xatolik: {e}")
        return None


def add_land_area(area_data, translations=None):
    """
    Ko'p tilli maydon qo'shish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        # Transaction boshlash
        conn.execute("BEGIN TRANSACTION")

        # Asosiy maydon ma'lumotlarini qo'shish
        cursor.execute('''
            INSERT INTO land_areas (region, block_code, area_size, coordinates, photo_path, status)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (
            area_data.get('region', ''),
            area_data.get('block_code', ''),
            area_data.get('area_size', 0),
            area_data.get('coordinates', ''),
            area_data.get('photo_path', None),
            area_data.get('status', 'available')
        ))

        area_id = cursor.lastrowid
        # Agar tarjimalar berilgan bo'lsa
        if translations:
            for lang_code, translation in translations.items():
                # area_name ustuni NOT NULL, lekin endi admin kiritmaydi -> auto nom beramiz
                if lang_code == 'ru':
                    default_name = f"Uchastok #{area_id}"
                elif lang_code == 'en':
                    default_name = f"Area #{area_id}"
                elif lang_code == 'zh':
                    default_name = f"地块 #{area_id}"
                else:
                    default_name = f"Maydon #{area_id}"

                area_name = (translation.get('area_name') or '').strip() or default_name

                cursor.execute('''
                    INSERT INTO land_area_translations
                    (land_area_id, language, area_name, description, investment_required, contact_person)
                    VALUES (?, ?, ?, ?, ?, ?)
                ''', (
                    area_id,
                    lang_code,
                    area_name,
                    (translation.get('description') or '').strip(),
                    '',
                    (translation.get('contact_person') or '').strip()
                ))

        # Transactionni yakunlash
        conn.commit()
        conn.close()
        return area_id

    except sqlite3.OperationalError as e:
        if "database is locked" in str(e):
            logger.warning("Baza bloklangan. Qayta urinib ko'ramiz...")
            time.sleep(0.1)
            # Qayta urinish
            try:
                conn.rollback()
            except:
                pass
            return add_land_area(area_data, translations)
        else:
            logger.error(f"Maydon qo'shishda xatolik: {e}")
            try:
                conn.rollback()
                conn.close()
            except:
                pass
            return None
    except Exception as e:
        logger.error(f"Maydon qo'shishda xatolik: {e}")
        try:
            conn.rollback()
            conn.close()
        except:
            pass
        return None


def delete_land_area(area_id):
    """
    Maydonni o'chirish (CASCADE tufayli tarjimalar ham o'chadi)
    """
    try:
        # Avval rasmni o'chirish
        area = get_land_area_by_id(area_id, 'uz')
        pp = area.get('photo_path') if area else None
        if pp and isinstance(pp, str) and (not pp.startswith('http')) and os.path.exists(pp):
            try:
                os.remove(pp)
                logger.info(f"Maydon rasmi o'chirildi: {pp}")
            except Exception as e:
                logger.warning(f"Rasmni o'chirishda xatolik: {e}")

        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()
        cursor.execute('DELETE FROM land_areas WHERE id = ?', (area_id,))
        rows_affected = cursor.rowcount
        conn.commit()
        conn.close()

        return rows_affected > 0
    except Exception as e:
        logger.error(f"Maydon o'chirishda xatolik: {e}")
        return False


def get_land_area_translations(area_id):
    """
    Maydonning barcha tillardagi tarjimalarini olish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        cursor.execute('''
            SELECT language, area_name, description, investment_required, contact_person
            FROM land_area_translations
            WHERE land_area_id = ?
            ORDER BY language
        ''', (area_id,))

        translations = {}
        for row in cursor.fetchall():
            translations[row[0]] = {
                'area_name': row[1],
                'description': row[2],
                'investment_required': row[3],
                'contact_person': row[4]
            }

        conn.close()
        return translations
    except Exception as e:
        logger.error(f"Tarjimalarni olishda xatolik: {e}")
        return {}


# ==================== KORXONALAR FUNKSIYALARI ====================

# --- i18n helpers for city/block (store as JSON in DB, backward compatible) ---

def _parse_i18n_json(value):
    """Parse JSON dict stored in DB for i18n fields (city_district/block_name).

    Returns dict or None.
    """
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not (s.startswith('{') and s.endswith('}')):
        return None
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def resolve_i18n_field(value, lang: str, fallback: str = 'uz') -> str:
    """Resolve i18n field that may be plain string or JSON dict-string."""
    d = _parse_i18n_json(value)
    if isinstance(d, dict):
        v = d.get(lang) or d.get(fallback)
        if isinstance(v, str) and v.strip():
            return v
        # fallback to any first non-empty string
        for _k, _v in d.items():
            if isinstance(_v, str) and _v.strip():
                return _v
        return ''
    return value if isinstance(value, str) else ''


def collect_i18n_from_translations(translations: dict, field: str, fallback_value: str = '', fallback_lang: str = 'uz'):
    """Collect a {lang: value} mapping from translations dict for a given field.

    - Only non-empty strings are included.
    - If nothing collected, returns {fallback_lang: fallback_value} when fallback_value is non-empty.
    - Returned value is a dict (preferred for saving as JSON) or '' when nothing is available.
    """
    out = {}
    try:
        for lc, tr in (translations or {}).items():
            if isinstance(tr, dict):
                v = tr.get(field)
                if isinstance(v, str) and v.strip():
                    out[lc] = v.strip()
    except Exception:
        pass
    if not out:
        if isinstance(fallback_value, str) and fallback_value.strip():
            return {fallback_lang: fallback_value.strip()}
        return ''
    return out


def build_location_i18n(company_data: dict, translations: dict, fallback_lang: str = 'uz'):
    """Build JSON strings for city_district and block_name from translations.

    We store these fields in companies table as JSON to avoid DB schema changes.
    """
    city_map = {}
    block_map = {}
    for lc, tr in (translations or {}).items():
        if isinstance(tr, dict):
            cd = tr.get('city_district')
            bn = tr.get('block_name')
            if isinstance(cd, str) and cd.strip():
                city_map[lc] = cd.strip()
            if isinstance(bn, str) and bn.strip():
                block_map[lc] = bn.strip()

    # Ensure fallback exists
    if not city_map:
        base = city_val
        if isinstance(base, str) and base.strip():
            city_map[fallback_lang] = base.strip()
    if not block_map:
        base = block_val
        if isinstance(base, str) and base.strip():
            block_map[fallback_lang] = base.strip()

    company_data['city_district'] = json.dumps(city_map, ensure_ascii=False) if city_map else (city_val or '')
    company_data['block_name'] = json.dumps(block_map, ensure_ascii=False) if block_map else (block_val or '')


def get_companies(industry_type=None, language='uz'):
    """
    Tilga qarab korxonalarni olish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        # SQL query
        if industry_type:
            # Legacy-friendly: old records may have industry_type saved in ru/en/zh.
            # We store canonical uz going forward, but match all language variants for this industry.
            variants = []
            try:
                uz_lst = INDUSTRY_TYPES.get('uz') or []
                if industry_type in uz_lst:
                    idx = uz_lst.index(industry_type)
                    for lc in ('uz', 'ru', 'en', 'zh'):
                        lst = INDUSTRY_TYPES.get(lc) or []
                        if 0 <= idx < len(lst):
                            variants.append(lst[idx])
            except Exception:
                pass
            if not variants:
                variants = [industry_type]
            variants = list(dict.fromkeys(variants))  # unique, preserve order
            placeholders = ','.join(['?'] * len(variants))

            query = f'''
                SELECT 
                    c.id, c.industry_type, c.city_district, c.block_name, c.photo_path, 
                    c.status, c.investment_amount, c.jobs_created, c.contact_info, c.created_at,
                    ct.company_name, ct.project_name, ct.project_description
                FROM companies c
                LEFT JOIN company_translations ct ON c.id = ct.company_id AND ct.language = ?
                WHERE c.industry_type IN ({placeholders}) 
                    AND COALESCE(c.status,'active') = 'active'
                ORDER BY c.created_at DESC
            '''
            cursor.execute(query, (language, *variants))
        else:
            query = '''
                SELECT 
                    c.id, c.industry_type, c.city_district, c.block_name, c.photo_path, 
                    c.status, c.investment_amount, c.jobs_created, c.contact_info, c.created_at,
                    ct.company_name, ct.project_name, ct.project_description
                FROM companies c
                LEFT JOIN company_translations ct ON c.id = ct.company_id AND ct.language = ?
                WHERE COALESCE(c.status,'active') = 'active'
                ORDER BY c.industry_type, c.created_at DESC
            '''
            cursor.execute(query, (language,))

        companies = cursor.fetchall()
        conn.close()

        result = []
        for company in companies:
            company_name = company[10]
            if not company_name:
                # Agar tarjima bo'lmasa, o'zbek tilida olish
                conn2 = sqlite3.connect(DB_NAME, timeout=10)
                cursor2 = conn2.cursor()
                cursor2.execute('''
                    SELECT company_name FROM company_translations 
                    WHERE company_id = ? AND language = 'uz' LIMIT 1
                ''', (company[0],))
                uz_name = cursor2.fetchone()
                if uz_name:
                    company_name = uz_name[0]
                else:
                    company_name = f"Korxona {company[0]}"
                conn2.close()

            result.append({
                'id': company[0],
                'industry_type': normalize_industry_any_to_uz(company[1]),
                'city_district': resolve_i18n_field(company[2], language),
                'block_name': resolve_i18n_field(company[3], language),
                'photo_path': company[4],
                'status': company[5],
                'investment_amount': company[6],
                'jobs_created': company[7],
                'contact_info': company[8],
                'created_at': company[9],
                'company_name': company_name,
                'project_name': company[11] or '',
                'project_description': company[12] or '',
                'language': language
            })
        return result
    except Exception as e:
        logger.error(f"Bazadan korxona ma'lumotlarini olishda xatolik: {e}")
        return []


def get_company_by_id(company_id, language='uz'):
    """
    ID va til bo'yicha korxona ma'lumotlarini olish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        cursor.execute('''
            SELECT 
                c.id, c.industry_type, c.city_district, c.block_name, c.photo_path, 
                c.status, c.investment_amount, c.jobs_created, c.contact_info, c.created_at,
                ct.company_name, ct.project_name, ct.project_description
            FROM companies c
            LEFT JOIN company_translations ct ON c.id = ct.company_id AND ct.language = ?
            WHERE c.id = ?
        ''', (language, company_id))

        company = cursor.fetchone()
        conn.close()

        if company:
            company_name = company[10]
            if not company_name:
                # Agar tarjima bo'lmasa, o'zbek tilida olish
                conn2 = sqlite3.connect(DB_NAME, timeout=10)
                cursor2 = conn2.cursor()
                cursor2.execute('''
                    SELECT company_name FROM company_translations 
                    WHERE company_id = ? AND language = 'uz' LIMIT 1
                ''', (company_id,))
                uz_name = cursor2.fetchone()
                if uz_name:
                    company_name = uz_name[0]
                else:
                    company_name = f"Korxona {company_id}"
                conn2.close()

            return {
                'id': company[0],
                'industry_type': normalize_industry_any_to_uz(company[1]),
                'city_district': resolve_i18n_field(company[2], language),
                'block_name': resolve_i18n_field(company[3], language),
                'photo_path': company[4],
                'status': company[5],
                'investment_amount': company[6],
                'jobs_created': company[7],
                'contact_info': company[8],
                'created_at': company[9],
                'company_name': company_name,
                'project_name': company[11] or '',
                'project_description': company[12] or '',
                'language': language
            }

        return None
    except Exception as e:
        logger.error(f"Korxona ma'lumotini olishda xatolik: {e}")
        return None


def add_company(company_data, translations=None):
    """
    Ko'p tilli korxona qo'shish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        # Transaction boshlash
        conn.execute("BEGIN TRANSACTION")

        # city_district va block_name ko'p tilli bo'lishi mumkin (JSON dict-string).
        city_val = company_data.get('city_district', '')
        if isinstance(city_val, dict):
            city_val = json.dumps(city_val, ensure_ascii=False)
        block_val = company_data.get('block_name', '')
        if isinstance(block_val, dict):
            block_val = json.dumps(block_val, ensure_ascii=False)

        # Asosiy korxona ma'lumotlarini qo'shish
        cursor.execute('''
            INSERT INTO companies (industry_type, city_district, block_name, photo_path, 
                                  investment_amount, jobs_created, contact_info, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            company_data.get('industry_type') or '',
            city_val,
            block_val,
            company_data.get('photo_path', None),
            company_data.get('investment_amount', None),
            company_data.get('jobs_created', 0),
            company_data.get('contact_info', None),
            company_data.get('status', 'active')
        ))

        company_id = cursor.lastrowid

        # Agar tarjimalar berilgan bo'lsa
        if translations:
            for lang_code, translation in translations.items():
                cursor.execute('''
                    INSERT INTO company_translations 
                    (company_id, language, company_name, project_name, project_description)
                    VALUES (?, ?, ?, ?, ?)
                ''', (
                    company_id,
                    lang_code,
                    translation.get('company_name', ''),
                    translation.get('project_name', ''),
                    translation.get('project_description', '')
                ))

        # Transactionni yakunlash
        conn.commit()
        conn.close()
        return company_id

    except sqlite3.OperationalError as e:
        if "database is locked" in str(e):
            logger.warning("Baza bloklangan. Qayta urinib ko'ramiz...")
            time.sleep(0.1)
            # Qayta urinish
            try:
                conn.rollback()
            except:
                pass
            return add_company(company_data, translations)
        else:
            logger.error(f"Korxona qo'shishda xatolik: {e}")
            try:
                conn.rollback()
                conn.close()
            except:
                pass
            return None
    except Exception as e:
        logger.error(f"Korxona qo'shishda xatolik: {e}")
        try:
            conn.rollback()
            conn.close()
        except:
            pass
        return None


def delete_company(company_id):
    """
    Korxonani o'chirish (CASCADE tufayli tarjimalar ham o'chadi)
    """
    try:
        # Avval rasmni o'chirish
        company = get_company_by_id(company_id, 'uz')
        pp = company.get('photo_path') if company else None
        if pp and isinstance(pp, str) and (not pp.startswith('http')) and os.path.exists(pp):
            try:
                os.remove(pp)
                logger.info(f"Korxona rasmi o'chirildi: {pp}")
            except Exception as e:
                logger.warning(f"Rasmni o'chirishda xatolik: {e}")

        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()
        cursor.execute('DELETE FROM companies WHERE id = ?', (company_id,))
        rows_affected = cursor.rowcount
        conn.commit()
        conn.close()

        return rows_affected > 0
    except Exception as e:
        logger.error(f"Korxona o'chirishda xatolik: {e}")
        return False


def get_company_translations(company_id):
    """
    Korxonaning barcha tillardagi tarjimalarini olish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        cursor.execute('''
            SELECT language, company_name, project_name, project_description
            FROM company_translations
            WHERE company_id = ?
            ORDER BY language
        ''', (company_id,))

        translations = {}
        for row in cursor.fetchall():
            translations[row[0]] = {
                'company_name': row[1],
                'project_name': row[2],
                'project_description': row[3]
            }

        conn.close()
        return translations
    except Exception as e:
        logger.error(f"Korxona tarjimalarini olishda xatolik: {e}")
        return {}


def get_companies_statistics():
    """
    Korxonalar statistikasini olish
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()

        # Jami aktiv korxonalar soni
        cursor.execute("SELECT COUNT(*) FROM companies WHERE COALESCE(status,'active') = 'active'")
        total_companies = cursor.fetchone()[0]

        # Har bir soha bo'yicha korxonalar soni
        cursor.execute('''
            SELECT industry_type, COUNT(*) as count 
            FROM companies 
            WHERE COALESCE(status,'active') = 'active'
            GROUP BY industry_type
            ORDER BY count DESC
        ''')
        industry_stats = cursor.fetchall()

        # Jami ish o'rinlari
        cursor.execute(
            "SELECT COALESCE(SUM(CAST(COALESCE(jobs_created,0) AS INTEGER)),0) FROM companies WHERE COALESCE(status,'active') = 'active'")
        total_jobs = cursor.fetchone()[0] or 0

        conn.close()

        return {
            'total_companies': total_companies,
            'industry_stats': industry_stats,
            'total_jobs': total_jobs
        }
    except Exception as e:
        logger.error(f"Statistika olishda xatolik: {e}")
        return {
            'total_companies': 0,
            'industry_stats': [],
            'total_jobs': 0
        }


# ==================== ASOSIY MENYU ====================
@bot.message_handler(commands=['start', 'restart'])
def start_command(message):
    user_id = message.from_user.id

    # Barcha user state'larini tozalash
    if user_id in user_data:
        user_data[user_id].pop('ai_history', None)
        user_data[user_id].pop('ai_chat_active', None)

    show_language_menu(message)


def show_language_menu(message):
    markup = types.InlineKeyboardMarkup(row_width=2)
    for lang_code, lang_name in LANGUAGES.items():
        btn = types.InlineKeyboardButton(lang_name, callback_data=f"lang_{lang_code}")
        markup.add(btn)

    welcome_msg = """🏭 *Angren EIZ Official Bot*
🌐 *Iltimos, tilni tanlang / Пожалуйста, выберите язык / Please select language / 请选择语言:*
🇺🇿 O'zbek tili
🇷🇺 Русский язык  
🇬🇧 English
🇨🇳 中文"""

    bot.send_message(
        message.chat.id,
        welcome_msg,
        reply_markup=markup,
        parse_mode="Markdown"
    )


@bot.callback_query_handler(func=lambda call: call.data.startswith('lang_'))
def set_language(call):
    user_id = call.from_user.id
    lang_code = call.data.replace('lang_', '')

    if lang_code in LANGUAGES:
        if user_id not in user_data:
            user_data[user_id] = {}
        user_data[user_id]['language'] = lang_code

        confirm_texts = {
            'uz': f"✅ Til {LANGUAGES[lang_code]} ga o'zgartirildi!",
            'ru': f"✅ Язык изменен на {LANGUAGES[lang_code]}!",
            'en': f"✅ Language changed to {LANGUAGES[lang_code]}!",
            'zh': f"✅ 语言已更改为 {LANGUAGES[lang_code]}!"
        }
        bot.answer_callback_query(call.id, confirm_texts.get(lang_code, confirm_texts['uz']))

        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except:
            pass

        show_main_menu(call.message, user_id)


def show_main_menu(message, user_id=None):
    if not user_id:
        user_id = message.from_user.id

    lang = get_user_lang(user_id)

    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)

    btn1 = types.KeyboardButton(get_text('menu_lots', user_id))
    btn2 = types.KeyboardButton(get_text('menu_info', user_id))
    btn3 = types.KeyboardButton(get_text('menu_contact', user_id))
    btn4 = types.KeyboardButton(get_text('menu_documents', user_id))
    btn_news = types.KeyboardButton(get_text('menu_news', user_id))
    btn5 = types.KeyboardButton(get_text('menu_companies', user_id))
    btn6 = types.KeyboardButton(get_text('menu_language', user_id))

    if False:
        markup.add(btn1, btn2, btn5, btn4, btn_news, btn3, btn7, btn6)
    else:
        markup.add(btn1, btn2, btn5, btn4, btn_news, btn3, btn6)

    if is_admin(user_id):
        admin_note = {
            'uz': "\n\n👑 *Siz admin sifatida tizimga kirgansiz*",
            'ru': "\n\n👑 *Вы вошли в систему как администратор*",
            'en': "\n\n👑 *You are logged in as administrator*",
            'zh': "\n\n👑 *您以管理员身份登录系统*"
        }
    else:
        admin_note = {'uz': '', 'ru': '', 'en': '', 'zh': ''}

    main_texts = {
        'uz': f"""🏭 *Angren EIZ Rasmiy Botiga xush kelibsiz!*
📊 *Mening imkoniyatlarim:*
• 📋 Bo'sh yer maydonlari haqida batafsil ma'lumot
• ℹ️ Angren EIZ faoliyati, vazifalari, investitsiya imkoniyatlari va imtiyozlari
• ☎️ Bog'lanish uchun kontakt ma'lumotlari
• 📁 Rasmiy hujjatlar va shartnomalar
• 🏢 Faoliyat olib borayotgan korxonalar haqida ma'lumot
*Savolingiz bormi? To'g'ridan-to'g'ri yozing yoki menyudan tanlang!*""",
        'ru': f"""🏭 *Добро пожаловать в официальный бот Angren EIZ!*
📊 *Мои возможности:*
• 📋 Подробная информация о свободных земельных участках
• ℹ️ Деятельность, задачи, инвестиционные возможности и льготы Angren EIZ
• ☎️ Контактная информация для связи
• 📁 Официальные документы и договоры
• 🏢 Информация о действующих предприятиях
*Есть вопросы? Напишите напрямую или выберите из меню!*""",
        'en': f"""🏭 *Welcome to Angren EIZ Official Bot!*
📊 *My capabilities:*
• 📋 Detailed information about vacant land areas
• ℹ️ Angren EIZ activities, tasks, investment opportunities and benefits
• ☎️ Contact information for communication
• 📁 Official documents and contracts
• 🏢 Information about operating companies
*Have questions? Write directly or choose from the menu!*""",
        'zh': f"""🏭 *欢迎来到安格伦经济特区官方机器人!*
📊 *我的功能:*
• 📋 关于空地的详细信息
• ℹ️ 安格伦经济特区的活动、任务、投资机会和优惠政策
• ☎️ 联系方式
• 📁 官方文件和合同
• 🏢 关于运营企业的信息
*有问题吗？直接写信或从菜单中选择！*"""
    }

    bot.send_message(
        message.chat.id if hasattr(message, 'chat') else message,
        main_texts.get(lang, main_texts['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )


# ==================== INVESTITSIYA MENYUSINI KO'RSATISH ====================
def show_investment_menu(message, user_id):
    lang = get_user_lang(user_id)

    markup = types.InlineKeyboardMarkup(row_width=2)

    buttons = {
        'uz': [
            ("💰 Nima uchun investitsiya kiritish kerak?", "invest_why"),
            ("📋 Biznesni qanday boshlash?", "invest_start"),
            ("📊 Loyihalarni tanlab olish", "invest_selection"),
            ("📝 Biznes-rej talablari", "invest_requirements"),
            ("📋 Qatnashchi tanlash mezonlari", "invest_criteria"),
            ("🚫 Taqiqlangan faoliyat turlari", "invest_prohibited"),
            ("📄 Ro'yxatdan o'tkazish tartibi", "invest_registration"),
            ("🏗️ Yer uchastkalari ajratish", "invest_land"),
            ("🏭 Faoliyat turlari", "invest_activities")
        ],
        'ru': [
            ("💰 Почему стоит инвестировать?", "invest_why"),
            ("📋 Как начать бизнес?", "invest_start"),
            ("📊 Отбор проектов", "invest_selection"),
            ("📝 Требования к бизнес-плану", "invest_requirements"),
            ("📋 Критерии отбора участников", "invest_criteria"),
            ("🚫 Запрещенные виды деятельности", "invest_prohibited"),
            ("📄 Порядок регистрации", "invest_registration"),
            ("🏗️ Выделение земельных участков", "invest_land"),
            ("🏭 Виды деятельности", "invest_activities")
        ],
        'en': [
            ("💰 Why invest?", "invest_why"),
            ("📋 How to start business?", "invest_start"),
            ("📊 Project selection", "invest_selection"),
            ("📝 Business plan requirements", "invest_requirements"),
            ("📋 Participant selection criteria", "invest_criteria"),
            ("🚫 Prohibited activities", "invest_prohibited"),
            ("📄 Registration procedure", "invest_registration"),
            ("🏗️ Land allocation", "invest_land"),
            ("🏭 Activity types", "invest_activities")
        ],
        'zh': [
            ("💰 为什么投资?", "invest_why"),
            ("📋 如何开展业务?", "invest_start"),
            ("📊 项目筛选", "invest_selection"),
            ("📝 商业计划要求", "invest_requirements"),
            ("📋 参与者选择标准", "invest_criteria"),
            ("🚫 禁止活动类型", "invest_prohibited"),
            ("📄 注册程序", "invest_registration"),
            ("🏗️ 土地分配", "invest_land"),
            ("🏭 活动类型", "invest_activities")
        ]
    }

    for btn_text, callback_data in buttons.get(lang, buttons['uz']):
        btn = types.InlineKeyboardButton(btn_text, callback_data=callback_data)
        markup.add(btn)

    menu_texts = {
        'uz': """💰 *Investitsiya va biznes bo'limi*

Quyidagi mavzulardan birini tanlang:""",
        'ru': """💰 *Раздел Инвестиции и бизнес*

Выберите одну из тем:""",
        'en': """💰 *Investment and business section*

Select one of the topics:""",
        'zh': """💰 *投资与商业部分*

请选择以下主题之一:"""
    }

    bot.send_message(
        message.chat.id,
        menu_texts.get(lang, menu_texts['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )


# ==================== INVESTITSIYA CALLBACK HANDLERLARI ====================
@bot.callback_query_handler(func=lambda call: call.data.startswith('invest_'))
def handle_investment_callbacks(call):
    user_id = call.from_user.id
    lang = get_user_lang(user_id)

    if call.data == "invest_why":
        text_key = 'investment_why'
    elif call.data == "invest_start":
        text_key = 'investment_start'
    elif call.data == "invest_selection":
        text_key = 'investment_selection'
    elif call.data == "invest_requirements":
        text_key = 'business_requirements'
    elif call.data == "invest_criteria":
        text_key = 'participant_criteria'
    elif call.data == "invest_prohibited":
        text_key = 'prohibited_activities'
    elif call.data == "invest_registration":
        text_key = 'registration_procedure'
    elif call.data == "invest_land":
        text_key = 'land_allocation'
    elif call.data == "invest_activities":
        text_key = 'activity_types'
    else:
        bot.answer_callback_query(call.id)
        return

    bot.send_message(
        call.message.chat.id,
        TEXTS[text_key].get(lang, TEXTS[text_key]['uz']),
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)


# ==================== MA'LUMOT MENYUSI (YANGI INLINE UX) ====================
def info_main_markup(user_id: int):
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(
        types.InlineKeyboardButton("🏆 Imtiyozlar", callback_data="info_benefits"),
        types.InlineKeyboardButton("💰 Nega investitsiya?", callback_data="info_why"),
    )
    m.add(
        types.InlineKeyboardButton("⚡ Kommunal narxlar", callback_data="info_utility_prices"),
        types.InlineKeyboardButton("🏗️ Infratuzilma", callback_data="info_infrastructure"),
    )
    m.add(types.InlineKeyboardButton("📋 Qanday boshlash?", callback_data="info_start"))
    m.add(types.InlineKeyboardButton(get_text('back_main', user_id), callback_data="info_home"))
    return m


def info_nav_markup(user_id: int):
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(
        types.InlineKeyboardButton("🔙 Orqaga", callback_data="info_back"),
        types.InlineKeyboardButton("🏠 Asosiy", callback_data="info_home"),
    )
    return m


def show_info_menu(message, user_id):
    lang = get_user_lang(user_id)

    info_texts = {
        'uz': "ℹ️ *Angren EIZ*\n\nInvestorlar va ishlab chiqaruvchilar uchun maxsus iqtisodiy zona.\n\nKerakli bo‘limni tanlang 👇",
        'ru': "ℹ️ *Angren EIZ*\n\nСпециальная экономическая зона для инвесторов и производителей.\n\nВыберите раздел 👇",
        'en': "ℹ️ *Angren EIZ*\n\nA special economic zone for investors and manufacturers.\n\nChoose a section 👇",
        'zh': "ℹ️ *安格伦经济特区*\n\n面向投资者和制造商的经济特区。\n\n请选择栏目 👇"
    }

    bot.send_message(
        message.chat.id,
        info_texts.get(lang, info_texts['uz']),
        reply_markup=info_main_markup(user_id),
        parse_mode="Markdown"
    )


# ==================== HUJJATLAR BO'LIMI ====================
def show_documents_menu(message, user_id):
    lang = get_user_lang(user_id)

    # Admin sees management menu; users immediately receive documents (no list UI)
    if is_admin(user_id):
        markup = show_admin_menu(user_id)

        menu_texts = {
            'uz': """👑 *Admin: Hujjatlar Bo'limi*
Bu yerda hujjatlarni boshqarishingiz mumkin:
📤 *Hujjat yuklash* - Yangi PDF hujjat qo'shish
📋 *Hujjatlar ro'yxati* - Mavjud hujjatlarni ko'rish
🗑️ *Hujjatni o'chirish* - Hujjatni o'chirish
Faqat siz (admin) hujjat yuklash ve o'chirishingiz mumkin.""",
            'ru': """👑 *Админ: Раздел Документы*
Здесь вы можете управлять документами:
📤 *Загрузить документ* - Добавить новый PDF документ
📋 *Список документов* - Просмотр доступных документов
🗑️ *Удалить документ* - Удалить документ
Только вы (админ) можете загружать и удалять документы.""",
            'en': """👑 *Admin: Documents Section*
Here you can manage documents:
📤 *Upload document* - Add new PDF document
📋 *Documents list* - View available documents
🗑️ *Delete document* - Delete document
Only you (admin) can upload and delete documents.""",
            'zh': """👑 *管理员: 文件部分*
在这里您可以管理文件:
📤 *上传文件* - 添加新的PDF文件
📋 *文件列表* - 查看可用文件
🗑️ *删除文件* - 删除文件
只有您(管理员)可以上传和删除文件。"""
        }

        bot.send_message(
            message.chat.id,
            menu_texts.get(lang, menu_texts['uz']),
            reply_markup=markup,
            parse_mode="Markdown"
        )
        return

    # User: show documents list immediately (no extra "documents list" button)
    show_documents_list(message, user_id)


def build_documents_list_ui(user_id: int):
    """Return (text, markup, documents_count).

    IMPORTANT: Documents are stored in Uzbek only. For any UI language we show the same Uzbek documents.
    """
    lang = get_user_lang(user_id)
    # Show ALL documents (documents were historically stored only in Uzbek anyway).
    # Filtering by language caused "only last one" or "no docs" issues when admin UI language changed.
    documents = load_documents()

    if not documents:
        return (None, None, 0)

    # Sort newest first (by upload_date if present)
    def _doc_sort(item):
        _id, info = item
        return info.get('upload_date') or ''

    items = sorted(documents.items(), key=_doc_sort, reverse=True)

    markup = types.InlineKeyboardMarkup(row_width=2)
    for doc_id, doc_info in items:
        doc_name = doc_info.get('name', 'Nomsiz')
        ext = (doc_info.get('file_extension') or '').lower()

        # Fayl turiga qarab ikonka
        file_icons = {
            'pdf': '📕',
            'doc': '📘', 'docx': '📘',
            'xls': '📗', 'xlsx': '📗',
            'jpg': '🖼️', 'jpeg': '🖼️', 'png': '🖼️',
            'txt': '📄'
        }
        icon = file_icons.get(ext, '📄')

        btn_text = f"{icon} {doc_name}"
        if len(btn_text) > 28:
            btn_text = btn_text[:25] + "..."

        markup.add(types.InlineKeyboardButton(btn_text, callback_data=f"view_doc_{doc_id}"))

    # Back to main menu button (inline)
    back_texts = {'uz': '🔙 Asosiy menyu', 'ru': '🔙 Главное меню', 'en': '🔙 Main menu', 'zh': '🔙 主菜单'}
    markup.add(types.InlineKeyboardButton(back_texts.get(lang, back_texts['uz']), callback_data='docs_back_main'))

    list_texts = {
        'uz': f"""📁 *Hujjatlar* ({len(documents)} ta)
Kerakli hujjat nomini tanlang:""",
        'ru': f"""📁 *Документы* ({len(documents)})
Выберите нужный документ:""",
        'en': f"""📁 *Documents* ({len(documents)})
Select the document you need:""",
        'zh': f"""📁 *文件* ({len(documents)}个)
请选择需要的文件:""",
    }
    return (list_texts.get(lang, list_texts['uz']), markup, len(documents))


def show_documents_list(message, user_id):
    text, markup, count = build_documents_list_ui(user_id)
    if count == 0:
        bot.send_message(message.chat.id, get_text('no_docs', user_id))
        return

    bot.send_message(message.chat.id, text, reply_markup=markup, parse_mode="Markdown")


def send_documents_direct(message, user_id):
    # Send all documents directly (no list UI)
    lang = get_user_lang(user_id)
    # Send all stored documents (no language filtering)
    documents = load_documents()

    if not documents:
        bot.send_message(message.chat.id, get_text('no_docs', user_id))
        return

    # Try to sort by upload_date if present
    def _sort_key(item):
        _doc_id, info = item
        return info.get('upload_date') or ''

    items = sorted(documents.items(), key=_sort_key, reverse=True)

    header_texts = {
        'uz': f"""📁 *Hujjatlar* ({len(items)} ta)
Quyida barcha hujjatlar yuboriladi:""",
        'ru': f"""📁 *Документы* ({len(items)})
Ниже будут отправлены все документы:""",
        'en': f"""📁 *Documents* ({len(items)})
All documents will be sent below:""",
        'zh': f"""📁 *文件* ({len(items)}个)
下面将发送所有文件："""
    }

    bot.send_message(message.chat.id, header_texts.get(lang, header_texts['uz']), parse_mode='Markdown')

    file_icons = {
        'pdf': '📕',
        'doc': '📘', 'docx': '📘',
        'xls': '📗', 'xlsx': '📗',
        'jpg': '🖼️', 'jpeg': '🖼️', 'png': '🖼️',
        'txt': '📄'
    }

    for doc_id, doc_info in items:
        try:
            ext = (doc_info.get('file_extension') or '').lower()
            file_path = doc_info.get('file_path') or ''
            s3_key = doc_info.get('s3_key') or ''
            s3_url = doc_info.get('s3_url') or ''

            icon = file_icons.get(ext, '📄')
            caption = f"""{icon} *{doc_info.get('name', 'Hujjat')}*

{doc_info.get('description', '')}

💾 Format: {ext.upper() if ext else '—'}"""

            # 1) If local exists -> send directly
            if file_path and os.path.exists(file_path):
                with open(file_path, 'rb') as f:
                    if ext in ['jpg', 'jpeg', 'png']:
                        bot.send_photo(message.chat.id, f, caption=caption, parse_mode='Markdown')
                    elif ext in ['mp4', 'mov', 'mkv']:
                        bot.send_video(message.chat.id, f, caption=caption, parse_mode='Markdown')
                    else:
                        bot.send_document(message.chat.id, f, caption=caption, parse_mode='Markdown')
            else:
                # 2) Use S3/R2 public URL
                url = build_public_url(s3_key=s3_key, s3_url=s3_url)
                if not url:
                    # If we can't send, at least show name
                    bot.send_message(message.chat.id, caption, parse_mode='Markdown')
                    continue

                kind = 'document'
                if ext in ['jpg', 'jpeg', 'png']:
                    kind = 'photo'
                elif ext in ['mp4', 'mov', 'mkv']:
                    kind = 'video'

                send_media_from_url(
                    message.chat.id,
                    url,
                    media_kind=kind,
                    caption=caption,
                    parse_mode='Markdown',
                    filename=doc_info.get('file_name') or _guess_filename_from_url(url)
                )

        except Exception as e:
            logger.error(f"Hujjat yuborishda xatolik (bulk): {e}")
            # fall back to text
            try:
                bot.send_message(message.chat.id, f"📄 {doc_info.get('name', 'Hujjat')}")
            except Exception:
                pass

    # Back button for convenience
    try:
        kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
        kb.add(types.KeyboardButton(get_text('back_main', user_id)))
        bot.send_message(message.chat.id, get_text('back_main', user_id), reply_markup=kb)
    except Exception:
        pass


# ==================== KORXONALAR BO'LIMI ====================
def show_companies_menu(message, user_id):
    """
    Korxonalar bo'limini ko'rsatish
    """
    lang = get_user_lang(user_id)
    # Asosiy matn
    overview_text = TEXTS['companies_overview'][lang]

    # Sohalar ro'yxati
    industries = INDUSTRY_TYPES.get(lang, INDUSTRY_TYPES['uz'])

    markup = types.InlineKeyboardMarkup(row_width=2)

    # Har bir soha uchun tugma
    # Eslatma: callback_data 1-64 bayt bo'lishi shart.
    # Emoji/Cyrillic bilan 'industry_key' uzun bo'lib ketib BUTTON_DATA_INVALID bo'lardi.
    # Shuning uchun index ishlatamiz: industry_<idx>
    for idx, industry in enumerate(industries):
        btn_text = industry
        if len(btn_text) > 20:
            btn_text = btn_text[:18] + "..."

        btn = types.InlineKeyboardButton(btn_text, callback_data=f"industry_{idx}")
        markup.add(btn)

    # Admin uchun qo'shimcha tugmalar
    if is_admin(user_id):
        admin_btn1 = types.InlineKeyboardButton(get_text('company_add', user_id), callback_data="add_company")
        admin_btn2 = types.InlineKeyboardButton(get_text('company_delete', user_id),
                                                callback_data="delete_company_menu")
        markup.add(admin_btn1, admin_btn2)

    full_text = overview_text
    bot.send_message(
        message.chat.id,
        full_text,
        reply_markup=markup,
        parse_mode="Markdown"
    )


def show_companies_by_industry(call, industry_type_key):
    """
    Tanlangan soha bo'yicha korxonalarni ko'rsatish
    """
    user_id = call.from_user.id
    lang = get_user_lang(user_id)

    # Soha nomini topish
    industries = INDUSTRY_TYPES.get(lang, INDUSTRY_TYPES['uz'])
    industry_type = None

    # Yangi format: industry_<idx>
    if str(industry_type_key).isdigit():
        idx = int(industry_type_key)
        if 0 <= idx < len(industries):
            industry_type = industries[idx]

    # Eski format bilan ham moslik (old callback_data)
    if not industry_type:
        for industry in industries:
            industry_key = industry.replace(" ", "_").replace("-", "_").lower()
            if industry_key == industry_type_key:
                industry_type = industry
                break

    if not industry_type:
        bot.answer_callback_query(call.id, "❌ Soha topilmadi!")
        return

    # UI'dagi soha nomi (tanlangan til) va DB uchun canonical (uz) soha nomi
    industry_display = industry_type
    industry_db = normalize_industry_to_uz(industry_type, lang)

    # Korxonalarni olish (industry_type DB'da doim uz canonical saqlanadi)
    companies = get_companies(industry_type=industry_db, language=lang)

    if not companies:
        bot.send_message(
            call.message.chat.id,
            TEXTS['no_companies'][lang],
            parse_mode="Markdown"
        )
        bot.answer_callback_query(call.id)
        return

    # Korxonalar ro'yxati
    markup = types.InlineKeyboardMarkup(row_width=2)

    for company in companies:
        company_name = company['company_name']
        btn_text = f"🏢 {company_name}"
        if len(btn_text) > 30:
            btn_text = btn_text[:27] + "..."

        btn = types.InlineKeyboardButton(btn_text, callback_data=f"view_company_{company['id']}")
        markup.add(btn)

    # Orqaga tugmasi
    back_btn = types.InlineKeyboardButton("🔙 Orqaga", callback_data="back_to_companies")
    markup.add(back_btn)

    # Soha nomi va korxonalar soni
    industry_texts = {
        'uz': f"🏢 *{industry_display}* ({len(companies)} ta korxona)\n\nQuyidagi korxonalardan birini tanlang:",
        'ru': f"🏢 *{industry_display}* ({len(companies)} предприятий)\n\nВыберите одно из предприятий:",
        'en': f"🏢 *{industry_display}* ({len(companies)} companies)\n\nSelect one of the companies:",
        'zh': f"🏢 *{industry_display}* ({len(companies)} 家企业)\n\n请选择以下企业之一:"
    }

    bot.edit_message_text(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        text=industry_texts.get(lang, industry_texts['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )

    bot.answer_callback_query(call.id)


def show_company_details(call, company_id):
    """
    Korxona tafsilotlarini ko'rsatish
    """
    user_id = call.from_user.id
    lang = get_user_lang(user_id)

    try:
        company_id = int(company_id)
        company = get_company_by_id(company_id, lang)

        if not company:
            # Agar bu tilda ma'lumot bo'lmasa, o'zbek tilidagi ma'lumotni ko'rsatish
            company = get_company_by_id(company_id, 'uz')
            if not company:
                bot.answer_callback_query(call.id, "❌ Korxona topilmadi!")
                return

        # Soha nomini foydalanuvchi tilida ko'rsatish (DB'da uz canonical saqlanadi)
        display_industry = get_industry_display(company.get('industry_type', ''), lang)

        # Har bir til uchun matn shablonlari
        company_texts = {
            'uz': f"""🏢 *Korxona Ma'lumotlari*

📝 *Korxona nomi:* {company['company_name']}
📋 *Loyiha nomi:* {company['project_name']}
🏙️ *Shahar (tuman):* {company['city_district']}
🏗️ *Blok:* {company['block_name']}
👥 *Yaratilgan ish o'rinlari:* {company['jobs_created']}""",

            'ru': f"""🏢 *Информация о Предприятии*

📝 *Название предприятия:* {company['company_name']}
📋 *Название проекта:* {company['project_name']}
🏙️ *Город (район):* {company['city_district']}
🏗️ *Блок:* {company['block_name']}
👥 *Созданные рабочие места:* {company['jobs_created']}""",

            'en': f"""🏢 *Company Information*

📝 *Company name:* {company['company_name']}
📋 *Project name:* {company['project_name']}
🏙️ *City (district):* {company['city_district']}
🏗️ *Block:* {company['block_name']}
👥 *Jobs created:* {company['jobs_created']}""",

            'zh': f"""🏢 *企业信息*

📝 *企业名称:* {company['company_name']}
📋 *项目名称:* {company['project_name']}
🏙️ *城市 (区):* {company['city_district']}
🏗️ *区块:* {company['block_name']}
👥 *创造的就业岗位:* {company['jobs_created']}"""
        }

        text_to_send = company_texts.get(lang, company_texts['uz'])

        pp = company.get('photo_path')
        if pp and isinstance(pp, str) and pp.startswith('http'):
            try:
                bot.send_photo(call.message.chat.id, pp, caption=text_to_send, parse_mode="Markdown")
            except Exception as e:
                logger.error(f"Korxona rasmi (URL) yuborishda xatolik: {e}")
                bot.send_message(call.message.chat.id, text_to_send, parse_mode="Markdown")
        elif pp and isinstance(pp, str) and os.path.exists(pp):
            try:
                with open(pp, 'rb') as photo:
                    bot.send_photo(call.message.chat.id, photo, caption=text_to_send, parse_mode="Markdown")
            except Exception as e:
                logger.error(f"Korxona rasmini yuborishda xatolik: {e}")
                bot.send_message(call.message.chat.id, text_to_send, parse_mode="Markdown")
        else:
            bot.send_message(call.message.chat.id, text_to_send, parse_mode="Markdown")

    except Exception as e:
        logger.error(f"Korxona ma'lumotlarini olishda xatolik: {e}")
        bot.answer_callback_query(call.id, "❌ Korxona ma'lumotlarini olishda xatolik!")
        return

    bot.answer_callback_query(call.id)


def start_company_upload(message, user_id):
    """
    Ko'p tilli korxona qo'shishni boshlash
    """
    if not is_admin(user_id):
        bot.send_message(message.chat.id, get_text('not_admin', user_id))
        return

    if user_id in company_states:
        company_states.pop(user_id)

    lang = get_user_lang(user_id)

    company_states[user_id] = {
        'uploading': True,
        'step': 'select_industry',
        'company_data': {},
        'translations': {},
        'original_lang': lang,
        'current_lang': lang,
        'current_step': 'enter_city',
        'user_original_lang': lang  # Foydalanuvchi asl tili
    }

    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    industries = INDUSTRY_TYPES.get(lang, INDUSTRY_TYPES['uz'])

    for industry in industries:
        markup.add(types.KeyboardButton(industry))

    cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
    markup.add(cancel_btn)

    bot.send_message(
        message.chat.id,
        get_text('select_industry', user_id),
        reply_markup=markup
    )


def handle_company_upload_state(message, user_id):
    """
    Ko'p tilli korxona qo'shish holatini boshqarish
    """
    if not is_admin(user_id) or user_id not in company_states or not company_states[user_id].get('uploading', False):
        return

    state = company_states[user_id]
    step = state['step']
    company_data = state['company_data']
    translations = state.get('translations', {})
    current_lang = state.get('current_lang', get_user_lang(user_id))
    user_original_lang = state.get('user_original_lang', get_user_lang(user_id))

    # Hozirgi tilni saqlash
    current_user_lang = get_user_lang(user_id)

    if message.text == get_text('cancel_upload', user_id):
        # Rasmlarni tozalash
        if 'photo_path' in company_data and company_data['photo_path'] and os.path.exists(company_data['photo_path']):
            try:
                os.remove(company_data['photo_path'])
            except:
                pass

        # Asl tilga qaytarish
        user_data[user_id]['language'] = user_original_lang

        company_states.pop(user_id)
        bot.send_message(message.chat.id, get_text('upload_cancelled', user_id))
        show_main_menu(message, user_id)
        return

    # Soha tanlash
    if step == 'select_industry':
        lang = get_user_lang(user_id)
        industries = INDUSTRY_TYPES.get(lang, INDUSTRY_TYPES['uz'])

        if message.text in industries:
            # DB'da soha nomi doim uz canonical saqlansin (tilga bog'liq bo'lmasin)
            company_data['industry_type'] = normalize_industry_to_uz(message.text, lang)
            state['step'] = 'enter_city'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            bot.send_message(
                message.chat.id,
                get_text('enter_city_district', user_id),
                reply_markup=markup
            )
        else:
            bot.send_message(message.chat.id, "❌ Iltimos, faoliyat turini menyudan tanlang!")

    # Shahar nomini kiritish
    elif step == 'enter_city':
        if message.text and len(message.text.strip()) > 0:
            company_data['city_district'] = message.text.strip()
            state['step'] = 'enter_block'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            bot.send_message(
                message.chat.id,
                get_text('enter_block_name', user_id),
                reply_markup=markup
            )
        else:
            bot.send_message(message.chat.id, "❌ Iltimos, shahar (tuman) nomini kiriting!")

    # Blok nomini kiritish
    elif step == 'enter_block':
        if message.text and len(message.text.strip()) > 0:
            company_data['block_name'] = message.text.strip()
            state['step'] = 'enter_jobs'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            bot.send_message(
                message.chat.id,
                get_text('enter_jobs_created', user_id),
                reply_markup=markup
            )
        else:
            bot.send_message(message.chat.id, "❌ Iltimos, blok nomini kiriting!")

    # Ish o'rinlari sonini kiritish
    elif step == 'enter_jobs':
        try:
            jobs = int(message.text)
            if jobs <= 0:
                bot.send_message(message.chat.id, "❌ Ish o'rinlari soni 0 dan katta bo'lishi kerak!")
                return

            company_data['jobs_created'] = jobs
            state['step'] = 'enter_translation'

            # Original til uchun shahar/blokni tarjima jadvaliga ham saqlab qo'yamiz
            orig_lc = state.get('original_lang', get_user_lang(user_id))
            translations.setdefault(orig_lc, {})
            translations[orig_lc].setdefault('city_district', company_data.get('city_district', ''))
            translations[orig_lc].setdefault('block_name', company_data.get('block_name', ''))

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            # Endi birinchi til uchun ma'lumotlarni so'rash
            state['current_lang'] = state['original_lang']  # Userning asl tilidan boshlash
            state['current_step'] = 'enter_company_name'

            lang_name = LANGUAGES.get(state['current_lang'], state['current_lang'])
            field_text = get_text('enter_company_name', user_id)

            # User tilini vaqtincha o'zgartirish
            user_data.setdefault(user_id, {}).update(
                {'language': state.get('current_lang', user_data.get(user_id, {}).get('language', 'uz'))})

            bot.send_message(
                message.chat.id,
                TEXTS['now_enter_translation_for'][state['current_lang']].format(
                    lang=lang_name,
                    field_text=field_text
                ),
                reply_markup=markup
            )
        except ValueError:
            bot.send_message(message.chat.id, "❌ Iltimos, faqat raqam kiriting!")

    # Tarjima ma'lumotlarini kiritish
    elif step == 'enter_translation':
        current_lang = state['current_lang']
        current_step = state['current_step']

        # User tilini vaqtincha o'zgartirish
        user_data[user_id]['language'] = current_lang

        # Matnni tekshirish
        if not message.text or len(message.text.strip()) == 0:
            bot.send_message(message.chat.id, "❌ Iltimos, ma'lumot kiriting!")
            return

        # Hozirgi til uchun tarjimalar jadvalini yaratish (agar yo'q bo'lsa)
        if current_lang not in translations:
            translations[current_lang] = {}

        # Bosqichga qarab ma'lumotlarni saqlash
        if current_step == 'enter_city_district':
            translations[current_lang]['city_district'] = message.text.strip()
            state['current_step'] = 'enter_block_name_i18n'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            lang_name = LANGUAGES.get(current_lang, current_lang)
            field_text = get_text('enter_block_name', user_id)

            bot.send_message(
                message.chat.id,
                TEXTS['now_enter_translation_for'][current_lang].format(
                    lang=lang_name,
                    field_text=field_text
                ),
                reply_markup=markup
            )

        elif current_step == 'enter_block_name_i18n':
            translations[current_lang]['block_name'] = message.text.strip()
            state['current_step'] = 'enter_company_name'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            lang_name = LANGUAGES.get(current_lang, current_lang)
            field_text = get_text('enter_company_name', user_id)

            bot.send_message(
                message.chat.id,
                TEXTS['now_enter_translation_for'][current_lang].format(
                    lang=lang_name,
                    field_text=field_text
                ),
                reply_markup=markup
            )

        elif current_step == 'enter_company_name':
            translations[current_lang]['company_name'] = message.text.strip()
            state['current_step'] = 'enter_project_name'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            lang_name = LANGUAGES.get(current_lang, current_lang)
            field_text = get_text('enter_project_name', user_id)

            bot.send_message(
                message.chat.id,
                TEXTS['now_enter_translation_for'][current_lang].format(
                    lang=lang_name,
                    field_text=field_text
                ),
                reply_markup=markup
            )

        elif current_step == 'enter_project_name':
            translations[current_lang]['project_name'] = message.text.strip()

            # Hozirgi til uchun barcha ma'lumotlar saqlandi (loyiha tavsifi olib tashlandi)
            lang_name = LANGUAGES.get(current_lang, current_lang)

            # User tilini qaytarish
            user_data[user_id]['language'] = user_original_lang

            # Yangi til qo'shish yoki tugatishni so'rash
            state['step'] = 'ask_more_languages'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            add_another_btn = types.KeyboardButton(get_text('add_another_language', user_id))
            finish_btn = types.KeyboardButton(get_text('finish_adding', user_id))
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(add_another_btn, finish_btn, cancel_btn)

            bot.send_message(
                message.chat.id,
                TEXTS['translation_saved'][user_original_lang].format(lang=lang_name) +
                f"\n\n{get_text('add_another_language', user_id)} yoki {get_text('finish_adding', user_id)}?",
                reply_markup=markup
            )

            # (enter_project_description bosqichi olib tashlandi)
            translations[current_lang]['project_description'] = message.text.strip()

            # Hozirgi til uchun barcha ma'lumotlar saqlandi
            lang_name = LANGUAGES.get(current_lang, current_lang)

            # User tilini qaytarish
            user_data[user_id]['language'] = user_original_lang

            # Yangi til qo'shish yoki tugatishni so'rash
            state['step'] = 'ask_more_languages'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            add_another_btn = types.KeyboardButton(get_text('add_another_language', user_id))
            finish_btn = types.KeyboardButton(get_text('finish_adding', user_id))
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(add_another_btn, finish_btn, cancel_btn)

            bot.send_message(
                message.chat.id,
                TEXTS['translation_saved'][user_original_lang].format(lang=lang_name) +
                f"\n\n{get_text('add_another_language', user_id)} yoki {get_text('finish_adding', user_id)}?",
                reply_markup=markup
            )

    # Yangi til qo'shish yoki tugatishni so'rash
    elif step == 'ask_more_languages':
        user_data[user_id]['language'] = user_original_lang

        if message.text == get_text('add_another_language', user_id):
            # Hali qo'shilmagan tillarni topish
            added_languages = list(translations.keys())
            available_languages = [lang for lang in LANGUAGES.keys() if lang not in added_languages]

            if not available_languages:
                bot.send_message(message.chat.id, get_text('all_languages_added', user_id))
                # Rasm yuklash bosqichiga o'tish
                state['step'] = 'upload_photo'

                markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
                cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
                skip_btn = types.KeyboardButton(get_text('skip_photo', user_id))
                markup.add(skip_btn, cancel_btn)

                bot.send_message(
                    message.chat.id,
                    get_text('company_photo', user_id),
                    reply_markup=markup
                )
                return

            # Yangi tilni tanlashni so'rash
            markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)

            for lang_code in available_languages:
                markup.add(types.KeyboardButton(LANGUAGES[lang_code]))

            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            bot.send_message(
                message.chat.id,
                get_text('choose_language_for_translation', user_id),
                reply_markup=markup
            )
            state['step'] = 'select_new_language'

        elif message.text == get_text('finish_adding', user_id):
            # Rasm yuklash bosqichiga o'tish
            state['step'] = 'upload_photo'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            skip_btn = types.KeyboardButton(get_text('skip_photo', user_id))
            markup.add(skip_btn, cancel_btn)

            bot.send_message(
                message.chat.id,
                get_text('company_photo', user_id),
                reply_markup=markup
            )

    # Yangi tilni tanlash
    elif step == 'select_new_language':
        # Qaysi til tanlanganligini aniqlash
        selected_lang_code = None
        for lang_code, lang_name in LANGUAGES.items():
            if message.text == lang_name:
                selected_lang_code = lang_code
                break

        if selected_lang_code and selected_lang_code not in translations:
            # Yangi bosqichga o'tish
            state['step'] = 'enter_translation'
            state['current_lang'] = selected_lang_code
            state['current_step'] = 'enter_city_district'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            lang_name = LANGUAGES.get(selected_lang_code, selected_lang_code)
            field_text = get_text('enter_city_district', user_id)

            # User tilini vaqtincha o'zgartirish
            user_data[user_id]['language'] = selected_lang_code

            bot.send_message(
                message.chat.id,
                TEXTS['now_enter_translation_for'][selected_lang_code].format(
                    lang=lang_name,
                    field_text=field_text
                ),
                reply_markup=markup
            )
        else:
            bot.send_message(message.chat.id, "❌ Iltimos, menyudan tilni tanlang!")

    # Rasm yuklash (skip qilish)
    elif step == 'upload_photo' and message.text == get_text('skip_photo', user_id):
        # Asl tilga qaytarish
        user_data[user_id]['language'] = user_original_lang

        # Korxonani saqlash
        company_data['photo_path'] = None
        # Shahar va blokni ko'p tilli saqlash (JSON)
        company_data['city_district'] = collect_i18n_from_translations(translations, 'city_district',
                                                                       company_data.get('city_district', ''),
                                                                       state.get('original_lang', 'uz'))
        company_data['block_name'] = collect_i18n_from_translations(translations, 'block_name',
                                                                    company_data.get('block_name', ''),
                                                                    state.get('original_lang', 'uz'))
        company_id = add_company(company_data, translations)

        if company_id:
            disp_lang = get_user_lang(user_id)
            city_disp = resolve_i18n_field(company_data.get('city_district', ''), disp_lang,
                                           state.get('original_lang', 'uz'))
            block_disp = resolve_i18n_field(company_data.get('block_name', ''), disp_lang,
                                            state.get('original_lang', 'uz'))
            success_texts = {
                'uz': f"""✅ *Korxona muvaffaqiyatli qo'shildi!*
🏙️ *Shahar:* {city_disp}
🏗️ *Blok:* {block_disp}
👥 *Ish o'rinlari:* {company_data['jobs_created']} ta
📸 *Rasm bilan*
🌐 *Tarjimalar:* {len(translations)} ta til
Korxona ID: {company_id}""",
                'ru': f"""✅ *Предприятие успешно добавлено!*
🏙️ *Город:* {city_disp}
🏗️ *Блок:* {block_disp}
👥 *Рабочие места:* {company_data['jobs_created']}
📸 *С фото*
🌐 *Переводы:* {len(translations)} языков
ID предприятия: {company_id}""",
                'en': f"""✅ *Company successfully added!*
🏙️ *City:* {city_disp}
🏗️ *Block:* {block_disp}
👥 *Jobs created:* {company_data['jobs_created']}
📸 *With photo*
🌐 *Translations:* {len(translations)} languages
Company ID: {company_id}""",
                'zh': f"""✅ *企业添加成功!*
🏙️ *城市:* {city_disp}
🏗️ *区块:* {block_disp}
👥 *创造的工作岗位:* {company_data['jobs_created']}
📸 *带照片*
🌐 *翻译:* {len(translations)} 种语言
企业ID: {company_id}""",
            }

            bot.send_message(
                message.chat.id,
                success_texts.get(get_user_lang(user_id), success_texts['uz']),
                parse_mode='Markdown'
            )

            company_states.pop(user_id, None)
            show_main_menu(message, user_id)
        else:
            bot.reply_to(message, "❌ Korxona qo'shishda xatolik!")
            company_states.pop(user_id, None)


def handle_company_photo_upload(message, user_id):
    """Korxona rasmini yuklash (photo yoki document sifatida kelgan rasm).

    - photo: message.photo[-1]
    - document: message.document (faqat image/*)

    Saqlash strategiyasi:
    1) Agar R2/S3 sozlangan bo'lsa -> S3 ga yuklab, public URL ni photo_path ga yozadi
    2) Aks holda -> lokalga saqlab, file path ni photo_path ga yozadi
    """
    if not is_admin(user_id) or user_id not in company_states or company_states[user_id].get('step') != 'upload_photo':
        return

    state = company_states[user_id]
    company_data = state['company_data']
    translations = state.get('translations', {})

    try:
        # 1) Telegramdan faylni olish
        file_id = None
        file_name = None
        content_type = None

        if getattr(message, 'photo', None):
            ph = message.photo[-1]
            file_id = ph.file_id
            file_name = 'company_photo.jpg'
            content_type = 'image/jpeg'
        elif getattr(message, 'document', None):
            doc = message.document
            # faqat rasm bo'lsa qabul qilamiz
            if not (doc.mime_type or '').startswith('image/'):
                bot.reply_to(message, get_text('upload_photo_prompt', user_id))
                return
            file_id = doc.file_id
            file_name = doc.file_name or 'company_image'
            content_type = doc.mime_type or 'application/octet-stream'
        else:
            bot.reply_to(message, get_text('upload_photo_prompt', user_id))
            return

        file_info = bot.get_file(file_id)
        downloaded_file = bot.download_file(file_info.file_path)

        # R2/S3 majburiy (lokal saqlash o'chirilgan)
        if FORCE_REMOTE_STORAGE and not s3_is_configured():
            bot.reply_to(message,
                         "❌ R2/S3 sozlanmagan. Iltimos .env da S3/R2 sozlamalarini kiriting (S3_ENDPOINT_URL, S3_BUCKET, S3_ACCESS_KEY, S3_SECRET_KEY, S3_PUBLIC_BASE_URL).")
            return

        # ext aniqlash
        ext = 'jpg'
        if file_name and '.' in file_name:
            ext_candidate = file_name.rsplit('.', 1)[-1].lower()
            if ext_candidate in ('jpg', 'jpeg', 'png', 'webp'):
                ext = 'jpg' if ext_candidate == 'jpeg' else ext_candidate
        if content_type == 'image/png':
            ext = 'png'
        elif content_type == 'image/webp':
            ext = 'webp'

        # 2) R2/S3 ga yuklash (majburiy)
        file_hash = hashlib.md5(f"{user_id}_{time.time()}".encode()).hexdigest()[:10]
        key = f"companies/company_{file_hash}.{ext}"
        res = upload_bytes_to_s3(downloaded_file, key=key, content_type=content_type)
        photo_url = build_public_url(s3_key=res.get('s3_key', ''), s3_url=res.get('s3_url', ''))
        if not photo_url:
            raise RuntimeError('R2/S3 ga yuklandi, lekin public URL topilmadi')

        company_data['photo_path'] = photo_url

        # Shahar va blokni ko'p tilli saqlash (JSON)
        company_data['city_district'] = collect_i18n_from_translations(translations, 'city_district',
                                                                       company_data.get('city_district', ''),
                                                                       state.get('original_lang', 'uz'))
        company_data['block_name'] = collect_i18n_from_translations(translations, 'block_name',
                                                                    company_data.get('block_name', ''),
                                                                    state.get('original_lang', 'uz'))

        # Asl tilga qaytarish
        user_original_lang = state.get('user_original_lang', get_user_lang(user_id))
        user_data[user_id]['language'] = user_original_lang

        company_id = add_company(company_data, translations)
        if company_id:
            disp_lang = get_user_lang(user_id)
            city_disp = resolve_i18n_field(company_data.get('city_district', ''), disp_lang,
                                           state.get('original_lang', 'uz'))
            block_disp = resolve_i18n_field(company_data.get('block_name', ''), disp_lang,
                                            state.get('original_lang', 'uz'))
            success_texts = {
                'uz': f"""✅ *Korxona muvaffaqiyatli qo'shildi!*
🏙️ *Shahar:* {city_disp}
🏗️ *Blok:* {block_disp}
👥 *Ish o'rinlari:* {company_data['jobs_created']} ta
📸 *Rasm bilan*
🌐 *Tarjimalar:* {len(translations)} ta til
Korxona ID: {company_id}""",
                'ru': f"""✅ *Предприятие успешно добавлено!*
🏙️ *Город:* {city_disp}
🏗️ *Блок:* {block_disp}
👥 *Рабочие места:* {company_data['jobs_created']}
📸 *С фото*
🌐 *Переводы:* {len(translations)} языков
ID предприятия: {company_id}""",
                'en': f"""✅ *Company successfully added!*
🏙️ *City:* {city_disp}
🏗️ *Block:* {block_disp}
👥 *Jobs created:* {company_data['jobs_created']}
📸 *With photo*
🌐 *Translations:* {len(translations)} languages
Company ID: {company_id}""",
                'zh': f"""✅ *企业添加成功!*
🏙️ *城市:* {city_disp}
🏗️ *区块:* {block_disp}
👥 *创造的工作岗位:* {company_data['jobs_created']}
📸 *带照片*
🌐 *翻译:* {len(translations)} 种语言
企业ID: {company_id}""",
            }

            bot.send_message(
                message.chat.id,
                success_texts.get(get_user_lang(user_id), success_texts['uz']),
                parse_mode='Markdown'
            )

            company_states.pop(user_id, None)
            show_main_menu(message, user_id)
        else:
            bot.reply_to(message, "❌ Korxona qo'shishda xatolik!")
            company_states.pop(user_id, None)

    except Exception as e:
        logger.error(f"Rasm yuklashda xatolik: {e}")
        bot.reply_to(message, "❌ Rasm yuklashda xatolik!")
        # state'ni o'chirmaymiz, user qayta rasm yuborishi yoki skip qilishi mumkin
        # company_states.pop(user_id, None)


def show_delete_companies_menu(message, user_id):
    """
    Korxonani o'chirish menyusini ko'rsatish
    """
    if not is_admin(user_id):
        bot.send_message(message.chat.id, get_text('not_admin', user_id))
        return

    lang = get_user_lang(user_id)

    # Sohalar ro'yxati
    industries = INDUSTRY_TYPES.get(lang, INDUSTRY_TYPES['uz'])

    markup = types.InlineKeyboardMarkup(row_width=2)

    # Har bir soha uchun tugma
    # callback_data 1-64 bayt bo'lishi shart, shuning uchun index ishlatamiz
    for idx, industry in enumerate(industries):
        btn_text = industry
        if len(btn_text) > 20:
            btn_text = btn_text[:18] + "..."

        btn = types.InlineKeyboardButton(btn_text, callback_data=f"delete_industry_{idx}")
        markup.add(btn)

    back_btn = types.InlineKeyboardButton("🔙 Orqaga", callback_data="back_to_admin_companies")
    markup.add(back_btn)

    delete_texts = {
        'uz': "🗑️ *Korxonani O'chirish*\n\nO'chirmoqchi bo'lgan korxona sohasini tanlang:",
        'ru': "🗑️ *Удаление Предприятия*\n\nВыберите отрасль предприятия для удаления:",
        'en': "🗑️ *Delete Company*\n\nSelect the industry of the company to delete:",
        'zh': "🗑️ *删除企业*\n\n选择要删除的企业行业:"
    }

    bot.send_message(
        message.chat.id,
        delete_texts.get(lang, delete_texts['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )


def show_companies_for_deletion(call, industry_type_key):
    """
    O'chirish uchun korxonalar ro'yxatini ko'rsatish
    """
    user_id = call.from_user.id

    if not is_admin(user_id):
        bot.answer_callback_query(call.id, get_text('not_admin', user_id))
        return

    lang = get_user_lang(user_id)

    # Soha nomini topish
    industries = INDUSTRY_TYPES.get(lang, INDUSTRY_TYPES['uz'])
    industry_type = None

    # Yangi format: industry_<idx>
    if str(industry_type_key).isdigit():
        idx = int(industry_type_key)
        if 0 <= idx < len(industries):
            industry_type = industries[idx]

    # Eski format bilan ham moslik (old callback_data)
    if not industry_type:
        for industry in industries:
            industry_key = industry.replace(" ", "_").replace("-", "_").lower()
            if industry_key == industry_type_key:
                industry_type = industry
                break

    if not industry_type:
        bot.answer_callback_query(call.id, "❌ Soha topilmadi!")
        return

    industry_display = industry_type
    industry_db = normalize_industry_to_uz(industry_type, lang)

    # Korxonalarni olish
    companies = get_companies(industry_type=industry_db, language=lang)

    if not companies:
        bot.send_message(
            call.message.chat.id,
            TEXTS['no_companies'][lang],
            parse_mode="Markdown"
        )
        bot.answer_callback_query(call.id)
        return

    # Korxonalar ro'yxati
    markup = types.InlineKeyboardMarkup(row_width=1)

    for company in companies:
        company_name = company['company_name']
        btn_text = f"🗑️ {company_name}"
        if len(btn_text) > 30:
            btn_text = btn_text[:27] + "..."

        btn = types.InlineKeyboardButton(btn_text, callback_data=f"delete_company_{company['id']}")
        markup.add(btn)

    # Orqaga tugmasi
    back_btn = types.InlineKeyboardButton("🔙 Orqaga", callback_data="delete_company_menu")
    markup.add(back_btn)

    # Soha nomi va korxonalar soni
    industry_texts = {
        'uz': f"🗑️ *{industry_display}* ({len(companies)} ta korxona)\n\nO'chirmoqchi bo'lgan korxonani tanlang:",
        'ru': f"🗑️ *{industry_display}* ({len(companies)} предприятий)\n\nВыберите предприятие для удаления:",
        'en': f"🗑️ *{industry_display}* ({len(companies)} companies)\n\nSelect company to delete:",
        'zh': f"🗑️ *{industry_display}* ({len(companies)} 家企业)\n\n选择要删除的企业:"
    }

    bot.edit_message_text(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        text=industry_texts.get(lang, industry_texts['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )

    bot.answer_callback_query(call.id)


def confirm_delete_company(call, company_id):
    """
    Korxonani o'chirishni tasdiqlash
    """
    user_id = call.from_user.id

    if not is_admin(user_id):
        bot.answer_callback_query(call.id, get_text('not_admin', user_id))
        return

    try:
        company_id = int(company_id)
        lang = get_user_lang(user_id)
        company = get_company_by_id(company_id, lang)

        if not company:
            # Agar so'ralgan tilda ma'lumot bo'lmasa, o'zbek tilida olish
            company = get_company_by_id(company_id, 'uz')
            if not company:
                bot.answer_callback_query(call.id, "❌ Korxona topilmadi!")
                return

        display_industry = get_industry_display(company.get('industry_type', ''), lang)

        markup = types.InlineKeyboardMarkup(row_width=2)

        confirm_btn_text = "✅ Ha, o'chirish" if lang == 'uz' else (
            "✅ Да, удалить" if lang == 'ru' else ("✅ Yes, delete" if lang == 'en' else "✅ 是的，删除"))
        cancel_btn_text = "❌ Bekor qilish" if lang == 'uz' else (
            "❌ Отменить" if lang == 'ru' else ("❌ Cancel" if lang == 'en' else "❌ 取消"))

        confirm_btn = types.InlineKeyboardButton(confirm_btn_text, callback_data=f"confirm_delete_company_{company_id}")
        cancel_btn = types.InlineKeyboardButton(cancel_btn_text, callback_data="cancel_delete_company")

        markup.add(confirm_btn, cancel_btn)

        confirm_texts = {
            'uz': f"""⚠️ *Korxonani o'chirishni tasdiqlaysizmi?*
🏢 *Korxona nomi:* {company['company_name']}
📋 *Loyiha nomi:* {company['project_name']}
🏙️ *Shahar:* {company['city_district']}
🏗️ *Blok:* {company['block_name']}
👥 *Ish o'rinlari:* {company['jobs_created']} ta
Bu amalni orqaga qaytarib bo'lmaydi!""",
            'ru': f"""⚠️ *Подтверждаете удаление предприятия?*
🏢 *Название предприятия:* {company['company_name']}
📋 *Название проекта:* {company['project_name']}
🏙️ *Город:* {company['city_district']}
🏗️ *Блок:* {company['block_name']}
👥 *Рабочие места:* {company['jobs_created']}
Это действие нельзя отменить!""",
            'en': f"""⚠️ *Confirm company deletion?*
🏢 *Company name:* {company['company_name']}
📋 *Project name:* {company['project_name']}
🏙️ *City:* {company['city_district']}
🏗️ *Block:* {company['block_name']}
👥 *Jobs created:* {company['jobs_created']}
This action cannot be undone!""",
            'zh': f"""⚠️ *确认删除企业?*
🏢 *企业名称:* {company['company_name']}
📋 *项目名称:* {company['project_name']}
🏙️ *城市:* {company['city_district']}
🏗️ *区块:* {company['block_name']}
👥 *创造的工作岗位:* {company['jobs_created']}
此操作无法撤销!"""
        }

        bot.send_message(
            call.message.chat.id,
            confirm_texts.get(lang, confirm_texts['uz']),
            reply_markup=markup,
            parse_mode="Markdown"
        )

        bot.answer_callback_query(call.id)

    except ValueError:
        bot.answer_callback_query(call.id, "❌ Noto'g'ri korxona ID!")
    except Exception as e:
        logger.error(f"Korxonani o'chirishni tasdiqlashda xatolik: {e}")
        bot.answer_callback_query(call.id, "❌ Xatolik yuz berdi!")


# ==================== HUJJATNI O'CHIRISH MENYUSI ====================
def show_delete_documents_menu(message, user_id):
    if not is_admin(user_id):
        bot.send_message(message.chat.id, get_text('not_admin', user_id))
        return

    lang = get_user_lang(user_id)
    # Admin should see ALL uploaded documents regardless of current UI language
    documents = load_documents()

    if not documents:
        bot.send_message(message.chat.id, get_text('no_docs', user_id))
        return

    # Sort newest first
    def _doc_sort(item):
        _id, info = item
        return info.get('upload_date') or ''

    items = sorted(documents.items(), key=_doc_sort, reverse=True)

    markup = types.InlineKeyboardMarkup(row_width=2)

    for doc_id, doc_info in items:
        doc_name = doc_info.get('name', 'Nomsiz')
        btn_text = f"🗑️ {doc_name}"
        if len(btn_text) > 30:
            btn_text = btn_text[:27] + "..."

        btn = types.InlineKeyboardButton(btn_text, callback_data=f"delete_doc_{doc_id}")
        markup.add(btn)

    back_btn = types.InlineKeyboardButton("🔙 Orqaga", callback_data="back_to_docs")
    markup.add(back_btn)

    delete_texts = {
        'uz': f"""🗑️ *Hujjatni O'chirish* ({len(documents)} ta)
O'chirmoqchi bo'lgan hujjatni tanlang:
⚠️ *Diqqat:* O'chirilgan hujjatni tiklab bo'lmaydi!""",
        'ru': f"""🗑️ *Удалить Документ* ({len(documents)})
Выберите документ для удаления:
⚠️ *Внимание:* Удаленный документ нельзя восстановить!""",
        'en': f"""🗑️ *Delete Document* ({len(documents)})
Select document to delete:
⚠️ *Warning:* Deleted document cannot be recovered!""",
        'zh': f"""🗑️ *删除文件* ({len(documents)}个)
选择要删除的文件:
⚠️ *注意:* 已删除的文件无法恢复!"""
    }

    bot.send_message(
        message.chat.id,
        delete_texts.get(lang, delete_texts['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )


def confirm_delete_document(call, doc_id):
    user_id = call.from_user.id

    if not is_admin(user_id):
        bot.answer_callback_query(call.id, get_text('not_admin', user_id))
        return

    documents = load_documents()

    if doc_id not in documents:
        bot.answer_callback_query(call.id, "❌ Hujjat topilmadi!")
        return

    doc_info = documents[doc_id]
    doc_name = doc_info.get('name', 'Nomsiz hujjat')

    markup = types.InlineKeyboardMarkup(row_width=2)

    confirm_btn = types.InlineKeyboardButton("✅ Ha, o'chirish", callback_data=f"confirm_delete_{doc_id}")
    cancel_btn = types.InlineKeyboardButton("❌ Bekor qilish", callback_data="cancel_delete")

    markup.add(confirm_btn, cancel_btn)

    lang = get_user_lang(user_id)

    confirm_texts = {
        'uz': f"""⚠️ *Hujjatni o'chirishni tasdiqlaysizmi?*
📄 *Hujjat nomi:* {doc_name}
📁 *Turi:* {doc_info.get('type_name', "Noma'lum")}
📏 *Hajmi:* {doc_info.get('file_size', 0) // 1024} KB
👤 Yuklagan: {doc_info.get('uploader_name', 'Admin')}
📅 *Yuklangan sana:* {doc_info.get('upload_date', "Noma'lum")}
Bu amalni orqaga qaytarib bo'lmaydi!""",
        'ru': f"""⚠️ *Подтверждаете удаление документа?*
📄 *Название:* {doc_name}
📁 *Тип:* {doc_info.get('type_name', 'Неизвестно')}
📏 *Размер:* {doc_info.get('file_size', 0) // 1024} KB
👤 Загрузил: {doc_info.get('uploader_name', 'Админ')}
📅 *Дата загрузки:* {doc_info.get('upload_date', 'Неизвестно')}
Это действие нельзя отменить!""",
        'en': f"""⚠️ *Confirm document deletion?*
📄 *Document name:* {doc_name}
📁 *Type:* {doc_info.get('type_name', 'Unknown')}
📏 *Size:* {doc_info.get('file_size', 0) // 1024} KB
👤 Uploaded by: {doc_info.get('uploader_name', 'Admin')}
📅 *Upload date:* {doc_info.get('upload_date', 'Unknown')}
This action cannot be undone!""",
        'zh': f"""⚠️ *确认删除文件?*
📄 *文件名:* {doc_name}
📁 *类型:* {doc_info.get('type_name', '未知')}
📏 *大小:* {doc_info.get('file_size', 0) // 1024} KB
👤 上传者: {doc_info.get('uploader_name', '管理员')}
📅 *上传日期:* {doc_info.get('upload_date', '未知')}
此操作无法撤销!"""
    }

    bot.send_message(
        call.message.chat.id,
        confirm_texts.get(lang, confirm_texts['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )

    bot.answer_callback_query(call.id)


# ==================== ADMIN HUJJAT YUKLASH ====================
def start_document_upload(message, user_id):
    if not is_admin(user_id):
        bot.send_message(message.chat.id, get_text('not_admin', user_id))
        return

    user_states[user_id] = {
        'uploading': True,
        'step': 'select_type',
        'doc_data': {
            # IMPORTANT: store documents as Uzbek by default so they are visible to all users
            # (the UI already shows the same documents for any language).
            'language': 'uz',
            'uploaded_by': user_id,
            'upload_date': datetime.now().isoformat(),
            'uploader_name': message.from_user.first_name
        }
    }

    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    doc_types = DOCUMENT_TYPES.get(get_user_lang(user_id), DOCUMENT_TYPES['uz'])

    for doc_type in doc_types:
        markup.add(types.KeyboardButton(doc_type))

    cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
    markup.add(cancel_btn)

    bot.send_message(
        message.chat.id,
        get_text('select_doc_type', user_id),
        reply_markup=markup
    )


# ==================== PDF YUKLASH HANDLERI ====================
@bot.message_handler(content_types=['document'])
def handle_document_upload(message):
    user_id = message.from_user.id

    if not is_admin(user_id):
        bot.reply_to(message, get_text('not_admin', user_id))
        return

    if user_id in user_states and user_states[user_id].get('uploading', False) and user_states[user_id][
        'step'] == 'wait_for_file':
        # Hujjat yuklash
        handle_document_upload_state(message, user_id)
    elif user_id in company_states and company_states[user_id].get('uploading', False) and company_states[user_id][
        'step'] == 'upload_photo':
        # Korxona rasmini yuklash
        handle_company_photo_upload(message, user_id)
    else:
        bot.reply_to(message, "❌ Yuklashni boshlash uchun avval tegishli tugmasini bosing!")


def handle_document_upload_state(message, user_id):
    """
    Hujjat yuklash holatini boshqarish
    """
    if not is_admin(user_id):
        bot.reply_to(message, get_text('not_admin', user_id))
        user_states.pop(user_id, None)
        return

    state = user_states[user_id]

    if state['step'] == 'wait_for_file':
        if message.document:
            # Fayl formatini tekshirish
            mime_type = message.document.mime_type
            file_name = message.document.file_name or "file"

            ext, mime = is_allowed_file_type(mime_type, file_name)

            if not ext:
                allowed_exts = ", ".join(ALLOWED_FILE_TYPES.keys())
                bot.reply_to(message, f"❌ Ruxsat etilmagan fayl formati! Ruxsat etilgan formatlar: {allowed_exts}")
                return

            try:
                file_info = bot.get_file(message.document.file_id)
                downloaded_file = bot.download_file(file_info.file_path)

                # Agar R2/S3 sozlanmagan bo'lsa — lokal saqlaymiz (fallback)
                s3_enabled = s3_is_configured()

                # Xavfsiz fayl nomi
                original_name = message.document.file_name or f"document_{int(time.time())}.{ext}"
                safe_name = ''.join(c for c in original_name if c.isalnum() or c in ' .-_()').rstrip()
                file_hash = hashlib.md5(f"{user_id}_{time.time()}".encode()).hexdigest()[:8]
                stored_name = f"{file_hash}_{safe_name}"
                file_path = os.path.join(DOCUMENTS_DIR, stored_name)

                # S3/R2 bo'lsa — yuklaymiz, bo'lmasa lokal saqlaymiz
                meta = {'s3_key': '', 's3_url': ''}
                if s3_enabled:
                    dt = datetime.now(timezone.utc).strftime('%Y/%m/%d')
                    s3_key = f"telegram/documents/{dt}/{stored_name}"
                    meta = upload_bytes_to_s3(downloaded_file, s3_key, content_type=mime)
                else:
                    os.makedirs(DOCUMENTS_DIR, exist_ok=True)
                    with open(file_path, 'wb') as f:
                        f.write(downloaded_file)

                state['doc_data']['s3_key'] = meta.get('s3_key')
                state['doc_data']['s3_url'] = meta.get('s3_url')

                save_file_record(
                    user_id=user_id,
                    tg_file_id=message.document.file_id,
                    file_unique_id=getattr(message.document, 'file_unique_id', '') or '',
                    file_name=original_name or '',
                    mime_type=mime or '',
                    file_size=int(message.document.file_size or 0),
                    s3_key=meta.get('s3_key') or '',
                    s3_url=meta.get('s3_url') or ''
                )

                # Lokal yo'l (S3 bo'lmasa)
                state['doc_data']['file_path'] = '' if s3_enabled else file_path
                state['doc_data']['file_name'] = original_name
                state['doc_data']['file_size'] = message.document.file_size
                state['doc_data']['file_extension'] = ext
                state['doc_data']['mime_type'] = mime

                state['step'] = 'enter_name'

                markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
                cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
                markup.add(cancel_btn)

                file_type_icons = {
                    'pdf': '📕',
                    'doc': '📘',
                    'docx': '📘',
                    'xls': '📗',
                    'xlsx': '📗',
                    'jpg': '🖼️',
                    'jpeg': '🖼️',
                    'png': '🖼️',
                    'txt': '📄'
                }

                icon = file_type_icons.get(ext, '📄')

                bot.send_message(
                    message.chat.id,
                    f"{icon} {original_name} fayli muvaffaqiyatli yuklandi!\n\n{get_text('enter_doc_name', user_id)}",
                    reply_markup=markup
                )

            except Exception as e:
                logger.error(f"Fayl yuklashda xatolik: {e}")
                bot.reply_to(message, get_text('upload_error', user_id))
                user_states.pop(user_id, None)
        else:
            bot.reply_to(message, "❌ Iltimos, hujjat yuklang!")
    else:
        bot.reply_to(message, "❌ Hujjat yuklashni boshlash uchun avval 📤 tugmasini bosing!")


# ==================== YUKLASH HOLATINI BOSHQARISH ====================
def handle_upload_state(message, user_id):
    if not is_admin(user_id):
        bot.send_message(message.chat.id, get_text('not_admin', user_id))
        user_states.pop(user_id, None)
        return

    state = user_states[user_id]
    step = state['step']
    doc_data = state['doc_data']

    if message.text == get_text('cancel_upload', user_id):
        user_states.pop(user_id)
        bot.send_message(message.chat.id, get_text('upload_cancelled', user_id))
        show_documents_menu(message, user_id)
        return

    if step == 'select_type':
        lang = get_user_lang(user_id)
        doc_types = DOCUMENT_TYPES.get(lang, DOCUMENT_TYPES['uz'])

        if message.text in doc_types:
            doc_data['type_name'] = message.text
            doc_data['type_id'] = doc_types.index(message.text)

            state['step'] = 'wait_for_file'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            bot.send_message(
                message.chat.id,
                get_text('upload_allowed_formats', user_id),
                reply_markup=markup
            )
        else:
            bot.send_message(message.chat.id, "❌ Iltimos, menyudan turini tanlang!")

    elif step == 'enter_name':
        if message.text and len(message.text.strip()) > 0:
            doc_data['name'] = message.text.strip()
            state['step'] = 'enter_desc'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            bot.send_message(
                message.chat.id,
                get_text('enter_doc_desc', user_id),
                reply_markup=markup
            )
        else:
            bot.send_message(message.chat.id, "❌ Iltimos, hujjat nomini kiriting!")

    elif step == 'enter_desc':
        if message.text and len(message.text.strip()) > 0:
            doc_data['description'] = message.text.strip()

            # Use stable unique ID to avoid overwriting when documents are deleted
            doc_id = uuid.uuid4().hex
            add_document(doc_id, doc_data)

            # Fayl turiga qarab ikonka
            ext = doc_data.get('file_extension', '').lower()
            file_icons = {
                'pdf': '📕',
                'doc': '📘', 'docx': '📘',
                'xls': '📗', 'xlsx': '📗',
                'jpg': '🖼️', 'jpeg': '🖼️', 'png': '🖼️',
                'txt': '📄'
            }
            icon = file_icons.get(ext, '📄')

            success_texts = {
                'uz': f"""✅ {icon} *Hujjat muvaffaqiyatli yuklandi!*

📄 *Nomi:* {doc_data['name']}
📁 *Turi:* {doc_data['type_name']}
💾 *Format:* {doc_data['file_extension'].upper()}
📏 *Hajmi:* {doc_data['file_size'] // 1024} KB
👤 *Yuklagan:* {doc_data['uploader_name']}
📅 *Sana:* {datetime.now().strftime('%d.%m.%Y %H:%M')}

Hujjat foydalanuvchilar uchun mavjud.""",
                'ru': f"""✅ {icon} *Документ успешно загружен!*

📄 *Название:* {doc_data['name']}
📁 *Тип:* {doc_data['type_name']}
💾 *Формат:* {doc_data['file_extension'].upper()}
📏 *Размер:* {doc_data['file_size'] // 1024} KB
👤 *Загрузил:* {doc_data['uploader_name']}
📅 *Дата:* {datetime.now().strftime('%d.%m.%Y %H:%M')}

Документ доступен для пользователей.""",
                'en': f"""✅ {icon} *Document uploaded successfully!*

📄 *Name:* {doc_data['name']}
📁 *Type:* {doc_data['type_name']}
💾 *Format:* {doc_data['file_extension'].upper()}
📏 *Size:* {doc_data['file_size'] // 1024} KB
👤 *Uploaded by:* {doc_data['uploader_name']}
📅 *Date:* {datetime.now().strftime('%d.%m.%Y %H:%M')}

Document is available for users.""",
                'zh': f"""✅ {icon} *文件上传成功!*

📄 *名称:* {doc_data['name']}
📁 *类型:* {doc_data['type_name']}
💾 *格式:* {doc_data['file_extension'].upper()}
📏 *大小:* {doc_data['file_size'] // 1024} KB
👤 *上传者:* {doc_data['uploader_name']}
📅 *日期:* {datetime.now().strftime('%Y年%m月%d日 %H:%M')}

文件已对用户可用。"""
            }

            bot.send_message(
                message.chat.id,
                success_texts.get(get_user_lang(user_id), success_texts['uz']),
                reply_markup=show_admin_menu(user_id),
                parse_mode="Markdown"
            )
            user_states.pop(user_id)
        else:
            bot.send_message(message.chat.id, "❌ Iltimos, hujjat tavsifini kiriting!")


# ==================== BO'SH YER MAYDONLARI QO'SHISH ====================
def start_land_area_upload(message, user_id, region=None):
    """    Ko'p tilli bo'sh yer maydoni qo'shishni boshlash (HUDUD bo'yicha).

    Eslatma: blok tanlash bosqichi olib tashlangan.
    block_code DB ustuni NOT NULL bo'lgani uchun avtomatik "" (bo'sh) saqlanadi.
    """
    if not is_admin(user_id):
        bot.send_message(message.chat.id, get_text('not_admin', user_id))
        return

    if user_id in land_states:
        land_states.pop(user_id)

    lang = get_user_lang(user_id)
    region_key = region or 'angren_city'

    land_states[user_id] = {
        'region': region_key,
        'uploading': True,
        'step': 'enter_size',
        'area_data': {
            'region': region_key,
            'block_code': ''  # blok tanlash yo'q
        },
        'translations': {},
        'original_lang': lang,
        'current_lang': lang,
        'current_step': 'enter_description',
        'user_original_lang': lang
    }

    markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
    cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
    markup.add(cancel_btn)

    # HUDUD nomini ham ko'rsatib yuboramiz (chalkashmasin)
    try:
        region_label = get_region_label(region_key, lang)
    except Exception:
        region_label = region_key

    prompt = get_text('land_area_size', user_id)
    try:
        if lang == 'uz':
            prompt = f"{region_label} uchun maydon hajmini kiriting (gektar):"
        elif lang == 'ru':
            prompt = f"Введите площадь участка (гектар) для: {region_label}"
        elif lang == 'en':
            prompt = f"Enter area size (hectares) for: {region_label}"
        elif lang == 'zh':
            prompt = f"请输入 {region_label} 的面积(公顷):"
    except Exception:
        pass

    bot.send_message(message.chat.id, prompt, reply_markup=markup)


def handle_land_area_upload_state(message, user_id):
    # Ensure in-memory session exists (bot restart / new user safety)
    if user_id not in user_data or not isinstance(user_data.get(user_id), dict):
        user_data[user_id] = {}
    user_data[user_id].setdefault('language', get_user_language(user_id) if 'get_user_language' in globals() else 'uz')
    user_data[user_id].setdefault('state', {})
    """
    Ko'p tilli bo'sh yer maydoni qo'shish holatini boshqarish
    """
    if not is_admin(user_id) or user_id not in land_states or not land_states[user_id].get('uploading', False):
        return

    state = land_states[user_id]
    # Ensure region is persisted into area_data for DB filtering/listing
    try:
        if isinstance(state, dict):
            area_data = state.get('area_data')
            if isinstance(area_data, dict):
                area_data.setdefault('region', state.get('region', ''))
    except Exception:
        pass

    area_data = state['area_data']
    step = state['step']

    # Backward-compat: old sessions had 'select_block'. Now blok tanlash yo'q.
    if step == 'select_block':
        area_data.setdefault('block_code', '')
        state['step'] = 'enter_size'
        step = 'enter_size'
    translations = state.get('translations', {})
    current_lang = state.get('current_lang', get_user_lang(user_id))
    user_original_lang = state.get('user_original_lang', get_user_lang(user_id))

    # Hozirgi tilni saqlash
    current_user_lang = get_user_lang(user_id)

    if message.text == get_text('cancel_upload', user_id):
        # Rasmlarni tozalash
        if 'photo_path' in area_data and area_data['photo_path'] and os.path.exists(area_data['photo_path']):
            try:
                os.remove(area_data['photo_path'])
            except:
                pass

        # Asl tilga qaytarish
        user_data[user_id]['language'] = user_original_lang

        land_states.pop(user_id)
        bot.send_message(message.chat.id, get_text('upload_cancelled', user_id))
        show_main_menu(message, user_id)
        return
    # Hajmni kiritish
    if step == 'enter_size':
        try:
            size = float(message.text.replace(',', '.'))
            if size <= 0:
                bot.send_message(message.chat.id, "❌ Hajm 0 dan katta bo'lishi kerak!")
                return

            area_data['area_size'] = size
            state['step'] = 'enter_coordinates'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            bot.send_message(
                message.chat.id,
                get_text('land_coordinates', user_id),
                reply_markup=markup
            )
        except ValueError:
            bot.send_message(message.chat.id, "❌ Iltimos, faqat raqam kiriting (masalan: 10.5)!")

    # Koordinatalarni kiritish
    elif step == 'enter_coordinates':
        if message.text and len(message.text.strip()) > 0:
            area_data['coordinates'] = message.text.strip()

            # Blok tanlash yo'q: admin blok nomini matn bilan kiritadi (ixtiyoriy)
            state['step'] = 'enter_block_name'
            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            skip_block_btn = types.KeyboardButton(get_text('skip_block', user_id))
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(skip_block_btn, cancel_btn)

            bot.send_message(
                message.chat.id,
                get_text('land_block_code', user_id),
                reply_markup=markup
            )
        else:
            bot.send_message(message.chat.id, "❌ Iltimos, koordinatalarni kiriting!")

    # Blok nomini kiritish (ixtiyoriy)
    elif step == 'enter_block_name':
        if message.text == get_text('skip_block', user_id):
            area_data['block_code'] = ''
        else:
            area_data['block_code'] = (message.text or '').strip()

        # Endi birinchi til uchun ma'lumotlarni so'rash
        state['step'] = 'enter_translation'
        state['current_lang'] = state['original_lang']  # Userning asl tilidan boshlash
        state['current_step'] = 'enter_description'

        markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
        cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
        markup.add(cancel_btn)

        lang_name = LANGUAGES.get(state['current_lang'], state['current_lang'])
        field_text = get_text('land_description', user_id)

        # User tilini vaqtincha o'zgartirish
        user_data.setdefault(user_id, {}).update(
            {'language': state.get('current_lang', user_data.get(user_id, {}).get('language', 'uz'))})

        bot.send_message(
            message.chat.id,
            TEXTS['now_enter_translation_for'][state['current_lang']].format(
                lang=lang_name,
                field_text=field_text
            ),
            reply_markup=markup
        )

    # Tarjima ma'lumotlarini kiritish
    elif step == 'enter_translation':
        current_lang = state['current_lang']
        current_step = state['current_step']

        # User tilini vaqtincha o'zgartirish
        user_data[user_id]['language'] = current_lang

        # Matnni tekshirish
        if not message.text or len(message.text.strip()) == 0:
            bot.send_message(message.chat.id, "❌ Iltimos, ma'lumot kiriting!")
            return

        # Hozirgi til uchun tarjimalar jadvalini yaratish (agar yo'q bo'lsa)
        if current_lang not in translations:
            translations[current_lang] = {}

        # Bosqichga qarab ma'lumotlarni saqlash
        if current_step == 'enter_description':
            translations[current_lang]['description'] = message.text.strip()
            state['current_step'] = 'enter_contact'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            lang_name = LANGUAGES.get(current_lang, current_lang)
            field_text = get_text('land_contact', user_id)

            bot.send_message(
                message.chat.id,
                TEXTS['now_enter_translation_for'][current_lang].format(
                    lang=lang_name,
                    field_text=field_text
                ),
                reply_markup=markup
            )

        elif current_step == 'enter_contact':
            translations[current_lang]['contact_person'] = message.text.strip()

            # Hozirgi til uchun barcha ma'lumotlar saqlandi
            lang_name = LANGUAGES.get(current_lang, current_lang)

            # User tilini qaytarish
            user_data[user_id]['language'] = user_original_lang

            # Yangi til qo'shish yoki tugatishni so'rash
            state['step'] = 'ask_more_languages'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            add_another_btn = types.KeyboardButton(get_text('add_another_language', user_id))
            finish_btn = types.KeyboardButton(get_text('finish_adding', user_id))
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(add_another_btn, finish_btn, cancel_btn)

            bot.send_message(
                message.chat.id,
                TEXTS['translation_saved'][user_original_lang].format(lang=lang_name) +
                f"\n\n{get_text('add_another_language', user_id)} yoki {get_text('finish_adding', user_id)}?",
                reply_markup=markup
            )

    # Yangi til qo'shish yoki tugatishni so'rash
    elif step == 'ask_more_languages':
        user_data[user_id]['language'] = user_original_lang

        if message.text == get_text('add_another_language', user_id):
            # Hali qo'shilmagan tillarni topish
            added_languages = list(translations.keys())
            available_languages = [lang for lang in LANGUAGES.keys() if lang not in added_languages]

            if not available_languages:
                bot.send_message(message.chat.id, get_text('all_languages_added', user_id))
                # Rasm yuklash bosqichiga o'tish
                state['step'] = 'upload_photo'

                markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
                cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
                skip_btn = types.KeyboardButton(get_text('skip_photo', user_id))
                markup.add(skip_btn, cancel_btn)

                bot.send_message(
                    message.chat.id,
                    get_text('land_photo', user_id),
                    reply_markup=markup
                )
                return

            # Yangi tilni tanlashni so'rash
            markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)

            for lang_code in available_languages:
                markup.add(types.KeyboardButton(LANGUAGES[lang_code]))

            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            bot.send_message(
                message.chat.id,
                get_text('choose_language_for_translation', user_id),
                reply_markup=markup
            )
            state['step'] = 'select_new_language'

        elif message.text == get_text('finish_adding', user_id):
            # Rasm yuklash bosqichiga o'tish
            state['step'] = 'upload_photo'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            skip_btn = types.KeyboardButton(get_text('skip_photo', user_id))
            markup.add(skip_btn, cancel_btn)

            bot.send_message(
                message.chat.id,
                get_text('land_photo', user_id),
                reply_markup=markup
            )

    # Yangi tilni tanlash
    elif step == 'select_new_language':
        # Qaysi til tanlanganligini aniqlash
        selected_lang_code = None
        for lang_code, lang_name in LANGUAGES.items():
            if message.text == lang_name:
                selected_lang_code = lang_code
                break

        if selected_lang_code and selected_lang_code not in translations:
            # Yangi bosqichga o'tish
            state['step'] = 'enter_translation'
            state['current_lang'] = selected_lang_code
            state['current_step'] = 'enter_description'

            markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
            cancel_btn = types.KeyboardButton(get_text('cancel_upload', user_id))
            markup.add(cancel_btn)

            lang_name = LANGUAGES.get(selected_lang_code, selected_lang_code)
            field_text = get_text('land_description', user_id)

            # User tilini vaqtincha o'zgartirish
            user_data[user_id]['language'] = selected_lang_code

            bot.send_message(
                message.chat.id,
                TEXTS['now_enter_translation_for'][selected_lang_code].format(
                    lang=lang_name,
                    field_text=field_text
                ),
                reply_markup=markup
            )
        else:
            bot.send_message(message.chat.id, "❌ Iltimos, menyudan tilni tanlang!")

    # Rasm yuklash (skip qilish)
    elif step == 'upload_photo' and message.text == get_text('skip_photo', user_id):
        # Asl tilga qaytarish
        user_data[user_id]['language'] = user_original_lang

        # Maydonni saqlash
        area_data['photo_path'] = None  # Ensure region is stored for filtering/listing
        area_data.setdefault('region', state.get('region'))
        area_id = add_land_area(area_data, translations)
        if area_id:
            try:
                region_label = get_region_label(area_data.get('region') or state.get('region') or 'angren_city',
                                                get_user_lang(user_id))
            except Exception:
                region_label = area_data.get('region') or state.get('region') or 'angren_city'
            success_texts = {
                'uz': f"""✅ *Bo'sh yer maydoni muvaffaqiyatli qo'shildi!*
📌 *Hudud:* {region_label}
🏗️ *Blok:* {area_data['block_code']}
📏 *Hajmi:* {area_data['area_size']} gektar
📍 *Koordinatalar:* {area_data['coordinates']}
🌐 *Tarjimalar:* {len(translations)} ta til
Maydon ID: {area_id}""",
                'ru': f"""✅ *Свободный участок успешно добавлен!*
🏗️ *Блок:* {area_data['block_code']}
📏 *Площадь:* {area_data['area_size']} гектар
📍 *Координаты:* {area_data['coordinates']}
🌐 *Переводы:* {len(translations)} языков
ID участка: {area_id}""",
                'en': f"""✅ *Vacant land area successfully added!*
🏗️ *Block:* {area_data['block_code']}
📏 *Size:* {area_data['area_size']} hectares
📍 *Coordinates:* {area_data['coordinates']}
🌐 *Translations:* {len(translations)} languages
Area ID: {area_id}""",
                'zh': f"""✅ *空地添加成功!*
🏗️ *Блок:* {area_data['block_code']}
📏 *Размер:* {area_data['area_size']} гектаров
📍 *Координаты:* {area_data['coordinates']}
🌐 *Переводы:* {len(translations)} языков
ID участка: {area_id}"""
            }

            bot.send_message(
                message.chat.id,
                success_texts.get(get_user_lang(user_id), success_texts['uz']),
                parse_mode="Markdown"
            )

            land_states.pop(user_id)
            region_key = area_data.get('region') or state.get('region') or 'angren_city'
            try:
                show_region_menu(message.chat.id, user_id, region_key)
            except Exception:
                show_main_menu(message, user_id)
        else:
            bot.send_message(message.chat.id, "❌ Maydon qo'shishda xatolik!")
            land_states.pop(user_id, None)


# ==================== ANGREN EIZ YER MAYDONLARI (HUDUDLAR) ====================
region_info_states = {}  # user_id -> state


def get_region_label(region_key, lang):
    return REGIONS.get(region_key, {}).get(lang, region_key)


def get_region_info(region_key):
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT block_name, total_area, placed_area, photo_file_id, updated_at FROM land_region_info WHERE region = ? LIMIT 1",
            (region_key,))
        row = cursor.fetchone()
        conn.close()
        if not row:
            return None
        return {
            'block_name': row[0],
            'total_area': row[1],
            'placed_area': row[2],
            'photo_file_id': row[3],
            'updated_at': row[4]
        }
    except Exception as e:
        logger.error(f"Region info olishda xatolik: {e}")
        return None


def upsert_region_info(region_key, block_name, total_area, placed_area, photo_file_id=None):
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO land_region_info (region, block_name, total_area, placed_area, photo_file_id)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(region) DO UPDATE SET
                block_name=excluded.block_name,
                total_area=excluded.total_area,
                placed_area=excluded.placed_area,
                photo_file_id=excluded.photo_file_id,
                updated_at=CURRENT_TIMESTAMP
        ''', (region_key, block_name, total_area, placed_area, photo_file_id))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Region info saqlashda xatolik: {e}")
        return False


def show_land_regions_menu(message, user_id):
    lang = get_user_lang(user_id)
    markup = types.InlineKeyboardMarkup(row_width=1)
    for key in ['angren_city', 'ohangaron_district', 'ohangaron_city']:
        markup.add(types.InlineKeyboardButton(get_region_label(key, lang), callback_data=f"land_region_{key}"))

    title = {
        'uz': "🗺️ *Angren EIZ yer maydonlari*\nHududni tanlang:",
        'ru': "🗺️ *Земельные участки Angren EIZ*\nВыберите территорию:",
        'en': "🗺️ *Angren EIZ land areas*\nSelect a region:",
        'zh': "🗺️ *安格伦经济特区土地*\n请选择区域:"
    }

    bot.send_message(message.chat.id, title.get(lang, title['uz']), reply_markup=markup, parse_mode="Markdown")


def show_region_menu(chat_id, user_id, region_key, message_id=None):
    """Region bo'limi: hudud bosilganda statistika + faqat 'Bo'sh yer maydoni' tugmasi."""
    lang = get_user_lang(user_id)
    region_label = get_region_label(region_key, lang)

    # Statik ko'rsatkichlar (foydalanuvchi talabiga asosan)
    stats = {
        'angren_city': {
            'uz': """Umumiy maydoni - 391,83 Ga
Loyiha joylashtirilgan yer maydoni - 373,58 Ga
Bo'sh yer maydoni - 18,25 Ga""",
            'ru': """Общая площадь - 391,83 га
Площадь с размещенными проектами - 373,58 га
Свободная площадь - 18,25 га""",
            'en': """Total area - 391.83 ha
Area with projects - 373.58 ha
Vacant land - 18.25 ha""",
            'zh': """总面积 - 391.83 公顷
项目用地 - 373.58 公顷
空地面积 - 18.25 公顷""",
        },
        'ohangaron_district': {
            'uz': """Umumiy maydoni - 280,85 Ga
Loyiha joylashtirilgan yer maydoni - 253,95 Ga
Bo'sh yer maydoni - 26,9 Ga""",
            'ru': """Общая площадь - 280,85 га
Площадь с размещенными проектами - 253,95 га
Свободная площадь - 26,9 га""",
            'en': """Total area - 280.85 ha
Area with projects - 253.95 ha
Vacant land - 26.9 ha""",
            'zh': """总面积 - 280.85 公顷
项目用地 - 253.95 公顷
空地面积 - 26.9 公顷""",
        },
        'ohangaron_city': {
            'uz': """Umumiy maydoni - 230,83 Ga
Loyiha joylashtirilgan yer maydoni - 223,65 Ga
Bo'sh yer maydoni - 7,18 Ga""",
            'ru': """Общая площадь - 230,83 га
Площадь с размещенными проектами - 223,65 га
Свободная площадь - 7,18 га""",
            'en': """Total area - 230.83 ha
Area with projects - 223.65 ha
Vacant land - 7.18 ha""",
            'zh': """总面积 - 230.83 公顷
项目用地 - 223.65 公顷
空地面积 - 7.18 公顷""",
        },
    }

    body = stats.get(region_key, {}).get(lang) or stats.get(region_key, {}).get('uz') or ''

    title = {
        'uz': f"📊 *{region_label}*\n\n{body}\n\nBo'sh yer maydonlarini ko'rish uchun quyidagi bo'limni bosing:",
        'ru': f"📊 *{region_label}*\n\n{body}\n\nЧтобы посмотреть свободные участки, нажмите кнопку ниже:",
        'en': f"📊 *{region_label}*\n\n{body}\n\nTo view vacant land areas, press the button below:",
        'zh': f"📊 *{region_label}*\n\n{body}\n\n要查看空地，请点击下面的按钮：",
    }

    markup = types.InlineKeyboardMarkup(row_width=1)
    vacant_btn_text = {
        'uz': "🏞️ Bo'sh yer maydoni",
        'ru': "🏞️ Свободные участки",
        'en': "🏞️ Vacant land",
        'zh': "🏞️ 空地",
    }
    back_btn_text = {
        'uz': "🔙 Orqaga",
        'ru': "🔙 Назад",
        'en': "🔙 Back",
        'zh': "🔙 返回",
    }

    markup.add(types.InlineKeyboardButton(vacant_btn_text.get(lang, vacant_btn_text['uz']),
                                          callback_data=f"region_vacant_{region_key}"))
    markup.add(
        types.InlineKeyboardButton(back_btn_text.get(lang, back_btn_text['en']), callback_data="back_to_regions"))

    # Admin controls: add/delete vacant land in this region
    if is_admin(user_id):
        add_txt = {
            'uz': "➕ Maydon qo'shish",
            'ru': "➕ Добавить участок",
            'en': "➕ Add area",
            'zh': "➕ 添加区域",
        }
        del_txt = {
            'uz': "🗑️ Maydon o'chirish",
            'ru': "🗑️ Удалить участок",
            'en': "🗑️ Delete area",
            'zh': "🗑️ 删除区域",
        }
        markup.add(
            types.InlineKeyboardButton(add_txt.get(lang, add_txt['uz']), callback_data=f"add_vacant_{region_key}"))
        markup.add(
            types.InlineKeyboardButton(del_txt.get(lang, del_txt['uz']), callback_data=f"del_vacant_{region_key}"))

    if message_id:
        bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=title.get(lang, title['uz']),
                              reply_markup=markup, parse_mode="Markdown")
    else:
        bot.send_message(chat_id, title.get(lang, title['uz']), reply_markup=markup, parse_mode="Markdown")


def show_region_info(call, region_key):
    user_id = call.from_user.id
    lang = get_user_lang(user_id)
    info = get_region_info(region_key)
    region_label = get_region_label(region_key, lang)

    if not info:
        body = {
            'uz': f"📌 *{region_label}*\n\nHozircha ma'lumot kiritilmagan.",
            'ru': f"📌 *{region_label}*\n\nПока нет данных.",
            'en': f"📌 *{region_label}*\n\nNo data yet.",
            'zh': f"📌 *{region_label}*\n\n暂无数据。"
        }
    else:
        body = {
            'uz': f"📌 *{region_label}*\n\n🏷️ *Blok nomi:* {info.get('block_name') or '-'}\n📏 *Umumiy yer maydoni:* {info.get('total_area') or 0} га\n🏗️ *Loyiha joylashtirilgan maydon:* {info.get('placed_area') or 0} га",
            'ru': f"📌 *{region_label}*\n\n🏷️ *Блок:* {info.get('block_name') or '-'}\n📏 *Общая площадь:* {info.get('total_area') or 0} га\n🏗️ *Размещено проектов:* {info.get('placed_area') or 0} га",
            'en': f"📌 *{region_label}*\n\n🏷️ *Block:* {info.get('block_name') or '-'}\n📏 *Total land:* {info.get('total_area') or 0} ha\n🏗️ *Projects placed:* {info.get('placed_area') or 0} ha",
            'zh': f"📌 *{region_label}*\n\n🏷️ *区块:* {info.get('block_name') or '-'}\n📏 *总面积:* {info.get('total_area') or 0} 公顷\n🏗️ *已使用:* {info.get('placed_area') or 0} 公顷"
        }

    markup = types.InlineKeyboardMarkup(row_width=1)
    if is_admin(user_id):
        edit_text = {"uz": "➕/✏️ Ma'lumot kiritish", "ru": "➕/✏️ Добавить/изменить", "en": "➕/✏️ Add/Edit",
                     "zh": "➕/✏️ 添加/编辑"}
        markup.add(types.InlineKeyboardButton(edit_text.get(lang, edit_text['uz']),
                                              callback_data=f"edit_region_info_{region_key}"))
    markup.add(types.InlineKeyboardButton("🔙 Back", callback_data=f"land_region_{region_key}"))

    bot.edit_message_text(chat_id=call.message.chat.id, message_id=call.message.message_id,
                          text=body.get(lang, body['uz']), reply_markup=markup, parse_mode="Markdown")

    # Rasm bo'lsa alohida yuboramiz
    if info and info.get('photo_file_id'):
        try:
            bot.send_photo(call.message.chat.id, info['photo_file_id'])
        except Exception as e:
            logger.error(f"Region info photo yuborishda xatolik: {e}")


def start_region_info_upload(message, user_id, region_key):
    region_info_states[user_id] = {
        'uploading': True,
        'region': region_key,
        'step': 'block_name',
        'data': {}
    }
    lang = get_user_lang(user_id)
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
    markup.add(types.KeyboardButton(get_text('cancel_upload', user_id)))

    bot.send_message(
        message.chat.id,
        {'uz': "🏷️ Blok nomini kiriting:", 'ru': "🏷️ Введите название блока:", 'en': "🏷️ Enter block name:",
         'zh': "🏷️ 输入区块名称:"}.get(lang, "🏷️ Blok nomini kiriting:"),
        reply_markup=markup
    )


def handle_region_info_upload_state(message, user_id):
    state = region_info_states.get(user_id)
    if not state:
        return

    if message.text == get_text('cancel_upload', user_id):
        region_info_states.pop(user_id, None)
        show_main_menu(message, user_id)
        return

    step = state['step']
    lang = get_user_lang(user_id)

    if step == 'block_name':
        state['data']['block_name'] = (message.text or '').strip()
        state['step'] = 'total_area'
        bot.send_message(message.chat.id,
                         {'uz': '📏 Umumiy yer maydonini (gektar) kiriting:', 'ru': '📏 Введите общую площадь (га):',
                          'en': '📏 Enter total land (ha):', 'zh': '📏 输入总面积(公顷):'}.get(lang))

    elif step == 'total_area':
        try:
            state['data']['total_area'] = float((message.text or '').replace(',', '.'))
        except Exception:
            bot.send_message(message.chat.id,
                             {'uz': '❌ Raqam kiriting (masalan 25.5)', 'ru': '❌ Введите число (например 25.5)',
                              'en': '❌ Enter a number (e.g. 25.5)', 'zh': '❌ 请输入数字(例如 25.5)'}.get(lang))
            return
        state['step'] = 'placed_area'
        bot.send_message(message.chat.id, {'uz': '🏗️ Loyiha joylashtirilgan yer maydonini (gektar) kiriting:',
                                           'ru': '🏗️ Введите размещенную площадь (га):',
                                           'en': '🏗️ Enter placed area (ha):', 'zh': '🏗️ 输入已使用面积(公顷):'}.get(
            lang))

    elif step == 'placed_area':
        try:
            state['data']['placed_area'] = float((message.text or '').replace(',', '.'))
        except Exception:
            bot.send_message(message.chat.id,
                             {'uz': '❌ Raqam kiriting (masalan 10)', 'ru': '❌ Введите число (например 10)',
                              'en': '❌ Enter a number (e.g. 10)', 'zh': '❌ 请输入数字(例如 10)'}.get(lang))
            return
        state['step'] = 'photo'
        markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
        markup.add(types.KeyboardButton('⏭️ O‘tkazib yuborish'),
                   types.KeyboardButton(get_text('cancel_upload', user_id)))
        bot.send_message(message.chat.id, {'uz': '🖼️ Rasm yuboring (ixtiyoriy) yoki "O‘tkazib yuborish" bosing:',
                                           'ru': '🖼️ Отправьте фото (необязательно) или нажмите "Пропустить":',
                                           'en': '🖼️ Send a photo (optional) or press "Skip":',
                                           'zh': '🖼️ 发送照片(可选)或点击“跳过”:'}[
            lang if lang in ['uz', 'ru', 'en', 'zh'] else 'uz'], reply_markup=markup)

    elif step == 'photo':
        if message.text and 'o‘tkazib' in message.text.lower():
            photo_id = None
        else:
            bot.send_message(message.chat.id, {'uz': '❌ Iltimos, rasm yuboring yoki "O‘tkazib yuborish" bosing.',
                                               'ru': '❌ Отправьте фото или нажмите "Пропустить".',
                                               'en': '❌ Send a photo or press "Skip".',
                                               'zh': '❌ 请发送照片或点击“跳过”。'}.get(lang))
            return

        data = state['data']
        ok = upsert_region_info(state['region'], data.get('block_name'), data.get('total_area'),
                                data.get('placed_area'), photo_id)
        if ok:
            bot.send_message(message.chat.id,
                             {'uz': '✅ Saqlandi!', 'ru': '✅ Сохранено!', 'en': '✅ Saved!', 'zh': '✅ 已保存!'}.get(lang))
        else:
            bot.send_message(message.chat.id,
                             {'uz': '❌ Saqlashda xatolik!', 'ru': '❌ Ошибка сохранения!', 'en': '❌ Save error!',
                              'zh': '❌ 保存出错!'}.get(lang))

        region_info_states.pop(user_id, None)
        show_main_menu(message, user_id)


# ==================== YER MAYDONLARI RO'YXATI VA KO'RISH ====================
def show_land_areas_list(message, user_id, region=None):
    """
    Foydalanuvchi tiliga qarab maydonlarni ko'rsatish
    """
    lang = get_user_lang(user_id)
    areas = get_land_areas(status='available', language=lang, region=region)

    if not areas:
        bot.send_message(message.chat.id, get_text('no_land_areas', user_id))
        return

    grouped_areas = {}
    for area in areas:
        if area['block_code'] not in grouped_areas:
            grouped_areas[area['block_code']] = []
        grouped_areas[area['block_code']].append(area)

    response_text = {
        'uz': "🏞️ *Mavjud Bo'sh Yer Maydonlari*",
        'ru': "🏞️ *Доступные Свободные Земельные Участки*",
        'en': "🏞️ *Available Vacant Land Areas*",
        'zh': "🏞️ *可用的空地*"
    }

    bot.send_message(
        message.chat.id,
        response_text.get(lang, response_text['uz']),
        parse_mode="Markdown"
    )

    # Admin quick actions (Add/Delete)
    if is_admin(user_id):
        region_key = region or 'angren_city'
        m_admin = types.InlineKeyboardMarkup(row_width=2)
        add_txt = {
            'uz': "➕ Qo'shish",
            'ru': "➕ Добавить",
            'en': "➕ Add",
            'zh': "➕ 添加",
        }
        del_txt = {
            'uz': "🗑️ O'chirish",
            'ru': "🗑️ Удалить",
            'en': "🗑️ Delete",
            'zh': "🗑️ 删除",
        }
        back_txt = {
            'uz': "🔙 Orqaga",
            'ru': "🔙 Назад",
            'en': "🔙 Back",
            'zh': "🔙 返回",
        }
        m_admin.add(
            types.InlineKeyboardButton(add_txt.get(lang, add_txt['uz']), callback_data=f"add_vacant_{region_key}"),
            types.InlineKeyboardButton(del_txt.get(lang, del_txt['uz']), callback_data=f"del_vacant_{region_key}"),
        )
        m_admin.add(
            types.InlineKeyboardButton(back_txt.get(lang, back_txt['uz']), callback_data=f"land_region_{region_key}"))
        bot.send_message(message.chat.id, "🛠️ Admin", reply_markup=m_admin)

    for block_code, block_areas in grouped_areas.items():
        block_text = f"🏗️ *{block_code}* ({len(block_areas)} ta maydon)"
        bot.send_message(message.chat.id, block_text, parse_mode="Markdown")

        block_markup = types.InlineKeyboardMarkup(row_width=2)
        for area in block_areas:
            btn_text = f"🏞️ #{area['id']} ({area['area_size']} ha)"
            if len(btn_text) > 30:
                btn_text = btn_text[:27] + "..."

            btn = types.InlineKeyboardButton(btn_text, callback_data=f"view_area_{area['id']}")
            block_markup.add(btn)

        bot.send_message(
            message.chat.id,
            get_text('select_menu', user_id),
            reply_markup=block_markup
        )


# ==================== YER MAYDONINI O'CHIRISH MENYUSI ====================
def show_delete_land_areas_menu(message, user_id, region=None):
    if not is_admin(user_id):
        bot.send_message(message.chat.id, get_text('not_admin', user_id))
        return

    lang = get_user_lang(user_id)
    areas = get_land_areas(status='available', language=lang, region=region)

    if not areas:
        bot.send_message(message.chat.id, get_text('no_land_areas', user_id))
        return

    markup = types.InlineKeyboardMarkup(row_width=1)

    for area in areas:
        btn_text = f"🗑️ #{area['id']} ({area['area_size']} ha)"
        if len(btn_text) > 30:
            btn_text = btn_text[:27] + "..."

        btn = types.InlineKeyboardButton(btn_text, callback_data=f"delete_area_{area['id']}")
        markup.add(btn)

    back_btn = types.InlineKeyboardButton("🔙 Orqaga", callback_data="back_to_admin_land")
    markup.add(back_btn)

    delete_texts = {
        'uz': f"""🗑️ *Bo'sh Yer Maydonini O'chirish* ({len(areas)} ta)
O'chirmoqchi bo'lgan maydonni tanlang:
⚠️ *Diqqat:* O'chirilgan maydonni tiklab bo'lmaydi!""",
        'ru': f"""🗑️ *Удаление Свободного Участка* ({len(areas)})
Выберите участок для удаления:
⚠️ *Внимание:* Удаленный участок нельзя восстановить!""",
        'en': f"""🗑️ *Delete Vacant Land Area* ({len(areas)})
Select area to delete:
⚠️ *Warning:* Deleted area cannot be recovered!""",
        'zh': f"""🗑️ *删除空地* ({len(areas)}个)
选择要删除的区域:
⚠️ *注意:* 已删除的区域无法恢复!"""
    }

    bot.send_message(
        message.chat.id,
        delete_texts.get(lang, delete_texts['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )


def confirm_delete_land_area(call, area_id):
    user_id = call.from_user.id

    if not is_admin(user_id):
        bot.answer_callback_query(call.id, get_text('not_admin', user_id))
        return

    try:
        area_id = int(area_id)
        lang = get_user_lang(user_id)
        area = get_land_area_by_id(area_id, lang)

        if not area:
            # Agar so'ralgan tilda ma'lumot bo'lmasa, o'zbek tilida olish
            area = get_land_area_by_id(area_id, 'uz')
            if not area:
                bot.answer_callback_query(call.id, "❌ Maydon topilmadi!")
                return

        markup = types.InlineKeyboardMarkup(row_width=2)

        confirm_btn_text = "✅ Ha, o'chirish" if lang == 'uz' else (
            "✅ Да, удалить" if lang == 'ru' else ("✅ Yes, delete" if lang == 'en' else "✅ 是的，删除"))
        cancel_btn_text = "❌ Bekor qilish" if lang == 'uz' else (
            "❌ Отменить" if lang == 'ru' else ("❌ Cancel" if lang == 'en' else "❌ 取消"))

        confirm_btn = types.InlineKeyboardButton(confirm_btn_text, callback_data=f"confirm_delete_area_{area_id}")
        cancel_btn = types.InlineKeyboardButton(cancel_btn_text, callback_data="cancel_delete_area")

        markup.add(confirm_btn, cancel_btn)

        confirm_texts = {
            'uz': f"""⚠️ *Bo'sh yer maydonini o'chirishni tasdiqlaysizmi?*
🆔 *ID:* {area_id}
🏗️ *Blok:* {area['block_code']}
📏 *Hajmi:* {area['area_size']} gektar
📍 *Koordinatalar:* {area['coordinates']}
📝 *Tavsif:* {area['description'][:100]}...
📞 *Mas'ul shaxs:* {area['contact_person']}
Bu amalni orqaga qaytarib bo'lmaydi!""",
            'ru': f"""⚠️ *Подтверждаете удаление свободного участка?*
🆔 *ID:* {area_id}
🏗️ *Блок:* {area['block_code']}
📏 *Площадь:* {area['area_size']} гектар
📍 *Координаты:* {area['coordinates']}
📝 *Описание:* {area['description'][:100]}...
📞 *Ответственное лицо:* {area['contact_person']}
Это действие нельзя отменить!""",
            'en': f"""⚠️ *Confirm vacant land area deletion?*
🆔 *ID:* {area_id}
🏗️ *Block:* {area['block_code']}
📏 *Size:* {area['area_size']} hectares
📍 *Coordinates:* {area['coordinates']}
📝 *Description:* {area['description'][:100]}...
📞 *Contact person:* {area['contact_person']}
This action cannot be undone!""",
            'zh': f"""⚠️ *确认删除空地?*
🆔 *ID:* {area_id}
🏗️ *区块:* {area['block_code']}
📏 *大小:* {area['area_size']} 公顷
📍 *坐标:* {area['coordinates']}
📝 *描述:* {area['description'][:100]}...
📞 *联系人:* {area['contact_person']}
此操作无法撤销!"""
        }

        bot.send_message(
            call.message.chat.id,
            confirm_texts.get(lang, confirm_texts['uz']),
            reply_markup=markup,
            parse_mode="Markdown"
        )

        bot.answer_callback_query(call.id)

    except ValueError:
        bot.answer_callback_query(call.id, "❌ Noto'g'ri maydon ID!")
    except Exception as e:
        logger.error(f"Maydonni o'chirishni tasdiqlashda xatolik: {e}")
        bot.answer_callback_query(call.id, "❌ Xatolik yuz berdi!")


# ==================== ANGREN EIZ YER MAYDONLARI CALLBACKLARI ====================
@bot.callback_query_handler(func=lambda call: call.data.startswith('land_region_'))
def cb_land_region(call):
    user_id = call.from_user.id
    region_key = call.data.replace('land_region_', '', 1)
    show_region_menu(call.message.chat.id, user_id, region_key, message_id=call.message.message_id)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data == 'back_to_regions')
def cb_back_to_regions(call):
    user_id = call.from_user.id
    lang = get_user_lang(user_id)

    markup = types.InlineKeyboardMarkup(row_width=1)
    for key in ['angren_city', 'ohangaron_district', 'ohangaron_city']:
        markup.add(types.InlineKeyboardButton(get_region_label(key, lang), callback_data=f"land_region_{key}"))

    title = {
        'uz': "🗺️ *Angren EIZ yer maydonlari*\nHududni tanlang:",
        'ru': "🗺️ *Земельные участки Angren EIZ*\nВыберите территорию:",
        'en': "🗺️ *Angren EIZ land areas*\nSelect a region:",
        'zh': "🗺️ *安格伦经济特区土地*\n请选择区域:"
    }

    bot.edit_message_text(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        text=title.get(lang, title['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith('region_info_'))
def cb_region_info(call):
    region_key = call.data.replace('region_info_', '', 1)
    show_region_info(call, region_key)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith('edit_region_info_'))
def cb_edit_region_info(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        bot.answer_callback_query(call.id, get_text('not_admin', user_id))
        return
    region_key = call.data.replace('edit_region_info_', '', 1)
    bot.answer_callback_query(call.id)
    # Yangi xabar orqali state boshlaymiz
    start_region_info_upload(call.message, user_id, region_key)


def show_region_vacant_menu(call, region_key):
    """DEPRECATED: old intermediate menu (Ro'yxat).
    Now it directly shows the vacant land list for the region.
    """
    user_id = call.from_user.id
    bot.answer_callback_query(call.id)
    # Show list immediately (no intermediate 'Ro'yxat' step)
    show_land_areas_list(call.message, user_id, region=region_key)


@bot.callback_query_handler(func=lambda call: call.data.startswith('region_vacant_'))
def cb_region_vacant(call):
    """When user taps 'Bo'sh yer maydoni' under a region, show the vacant land list immediately (no 'Ro'yxat' menu)."""
    user_id = call.from_user.id
    region_key = call.data.replace('region_vacant_', '', 1)
    bot.answer_callback_query(call.id)
    show_land_areas_list(call.message, user_id, region=region_key)


@bot.callback_query_handler(func=lambda call: call.data.startswith('list_vacant_'))
def cb_list_vacant(call):
    """Backward compatibility: if any old buttons still exist, show the list immediately."""
    user_id = call.from_user.id
    region_key = call.data.replace('list_vacant_', '', 1)
    bot.answer_callback_query(call.id)
    show_land_areas_list(call.message, user_id, region=region_key)


@bot.callback_query_handler(func=lambda call: call.data.startswith('add_vacant_'))
def cb_add_vacant(call):
    user_id = call.from_user.id
    region_key = call.data.replace('add_vacant_', '', 1)
    if not is_admin(user_id):
        bot.answer_callback_query(call.id, get_text('not_admin', user_id))
        return
    bot.answer_callback_query(call.id)
    start_land_area_upload(call.message, user_id, region=region_key)


@bot.callback_query_handler(func=lambda call: call.data.startswith('del_vacant_'))
def cb_del_vacant(call):
    user_id = call.from_user.id
    region_key = call.data.replace('del_vacant_', '', 1)
    if not is_admin(user_id):
        bot.answer_callback_query(call.id, get_text('not_admin', user_id))
        return
    bot.answer_callback_query(call.id)
    show_delete_land_areas_menu(call.message, user_id, region=region_key)


# ==================== CALBACK HANDLERLAR ====================
@bot.callback_query_handler(func=lambda call: call.data.startswith('block_'))
def handle_block_selection(call):
    user_id = call.from_user.id
    lang = get_user_lang(user_id)

    if call.data == "block_angren1":
        block_texts = {
            'uz': """🏭 *Angren-1 Blok*
📍 *Joylashuvi:* Angren shahar, sharqiy hudud
📏 *Umumiy maydoni:* 100 gektar
🏗️ *Loyihalar turi:* Farmatsevtika, oziq-ovqat, charm-poyabzal va yuqori tekhnologiyali ishlab chiqarish.
Bo'sh yer maydonlarini ko'rish uchun quyidagi tugmani bosing:""",
            'ru': """🏭 *Блок Angren-1*
📍 *Расположение:* г. Ангрен, восточный район
📏 *Общая площадь:* 100 гектаров
🏗️ *Тип проектов:* Фармацевтика, пищевая, кожевенно-обувная и высокотехнологичные производства.
Нажмите кнопку ниже, чтобы просмотреть свободные участки:""",
            'en': """🏭 *Angren-1 Block*
📍 *Location:* Angren city, eastern district
📏 *Total area:* 100 hectares
🏗️ *Project type:* Pharmaceutical, food, leather and footwear and high-tech production.
Click the button below to view vacant land areas:""",
            'zh': """🏭 *安格伦-1区*
📍 *位置:* 安格伦市，东部地区
📏 *总面积:* 100 公顷
🏗️ *项目类型:* 制药、食品、皮革鞋类和先进制造业。
点击下面的按钮查看空地:"""
        }

        markup = types.InlineKeyboardMarkup()
        view_btn = types.InlineKeyboardButton("👀 Maydonlarni ko'rish", callback_data="show_angren1_areas")
        markup.add(view_btn)

        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=block_texts.get(lang, block_texts['uz']),
            reply_markup=markup,
            parse_mode="Markdown"
        )

    elif call.data == "block_angren2":
        block_texts = {
            'uz': """🏭 *Angren-2 Blok*
📍 *Joylashuvi:* Angren shahar, sharqiy tuman
📏 *Umumiy maydoni:* 200 gektar
🏗️ *Loyihalar turi:* Yengil sanoat va yig'ish korxonalari.
Bo'sh yer maydonlarini ko'rish uchun quyidagi tugmani bosing:""",
            'ru': """🏭 *Блок Angren-2*
📍 *Расположение:* г. Ангрен, восточный район
📏 *Общая площадь:* 200 гектаров
🏗️ *Тип проектов:* Легкая промышленность и сборочные предприятия
Нажмите кнопку ниже, чтобы просмотреть свободные участки:""",
            'en': """🏭 *Angren-2 Block*
📍 *Location:* Angren city, eastern district
📏 *Total area:* 200 hectares
🏗️ *Project type:* Light industry and assembly enterprises
Click the button below to view vacant land areas:""",
            'zh': """🏭 *安格伦-2区*
📍 *位置:* 安格伦市，东部地区
📏 *总面积:* 200 公顷
🏗️ *项目类型:* 轻工业和装配企业
点击下面的按钮查看空地:"""
        }

        markup = types.InlineKeyboardMarkup()
        view_btn = types.InlineKeyboardButton("👀 Maydonlarni ko'rish", callback_data="show_angren2_areas")
        markup.add(view_btn)

        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=block_texts.get(lang, block_texts['uz']),
            reply_markup=markup,
            parse_mode="Markdown"
        )

    elif call.data == "block_aqcha":
        block_texts = {
            'uz': """🏭 *Aqcha Blok*
📍 *Joylashuvi:* Angren shahar, Aqcha hududi
📏 *Umumiy maydoni:* 50 gektar
🏗️ *Loyihalar turi:* Kichik va o'rta biznes loyihalari.
Bo'sh yer maydonlarini ko'rish uchun quyidagi tugmani bosing:""",
            'ru': """🏭 *Блок Акча*
📍 *Расположение:* г. Ангрен, район Акча
📏 *Общая площадь:* 50 гектаров
🏗️ *Тип проектов:* Проекты малого и среднего бизнеса.
Нажмите кнопку ниже, чтобы просмотреть свободные участки:""",
            'en': """🏭 *Aqcha Block*
📍 *Location:* Angren city, Aqcha area
📏 *Total area:* 50 hectares
🏗️ *Project type:* Small and medium business projects.
Click the button below to view vacant land areas:""",
            'zh': """🏭 *阿克恰区*
📍 *位置:* 安格伦市，阿克恰地区
📏 *总面积:* 50 公顷
🏗️ *项目类型:* 中小型商业项目。
点击下面的按钮查看空地:"""
        }

        markup = types.InlineKeyboardMarkup()
        view_btn = types.InlineKeyboardButton("👀 Maydonlarni ko'rish", callback_data="show_aqcha_areas")
        markup.add(view_btn)

        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=block_texts.get(lang, block_texts['uz']),
            reply_markup=markup,
            parse_mode="Markdown"
        )

    elif call.data == "block_ohangaron":
        block_texts = {
            'uz': """🏭 *Ohangaron Blok*
📍 *Joylashuvi:* Angren shahar, Ohangaron hududi
📏 *Umumiy maydoni:* 150 gektar
🏗️ *Loyihalar turi:* Og'ir sanoat, qurilish materiallari va tog'-kon sanoati.
Bo'sh yer maydonlarini ko'rish uchun quyidagi tugmani bosing:""",
            'ru': """🏭 *Блок Охангар*
📍 *Расположение:* г. Ангрен, район Охангар
📏 *Общая площадь:* 150 гектаров
🏗️ *Тип проектов:* Тяжелая промышленность, строительные материалы и горнодобывающая промышленность.
Нажмите кнопку ниже, чтобы просмотреть свободные участки:""",
            'en': """🏭 *Ohangaron Block*
📍 *Location:* Angren city, Ohangaron area
📏 *Total area:* 150 hectares
🏗️ *Project type:* Heavy industry, construction materials and mining industry.
Click the button below to view vacant land areas:""",
            'zh': """🏭 *奥汉加尔区*
📍 *位置:* 安格伦市，奥汉加尔地区
📏 *总面积:* 150 公顷
🏗️ *项目类型:* 重工业、建筑材料和采矿业。
点击下面的按钮查看空地:"""
        }

        markup = types.InlineKeyboardMarkup()
        view_btn = types.InlineKeyboardButton("👀 Maydonlarni ko'rish", callback_data="show_ohangaron_areas")
        markup.add(view_btn)

        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=block_texts.get(lang, block_texts['uz']),
            reply_markup=markup,
            parse_mode="Markdown"
        )

    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith('show_'))
def handle_show_areas(call):
    user_id = call.from_user.id
    lang = get_user_lang(user_id)

    block_map = {
        'show_angren1_areas': '🏭 Angren-1',
        'show_angren2_areas': '🏭 Angren-2',
        'show_aqcha_areas': '🏭 Aqcha',
        'show_ohangaron_areas': '🏭 Ohangaron'
    }

    if call.data in block_map:
        block_code = block_map[call.data]
        areas = get_land_areas(block_code=block_code, status='available', language=lang)

        if not areas:
            no_areas_texts = {
                'uz': f"""🏭 *{block_code} Blok*
📍 *Hozirda mavjud bo'sh yer maydonlari yo'q*
Boshqa bloklarni ko'rish uchun menyudan tanlang.""",
                'ru': f"""🏭 *Блок {block_code}*
📍 *В настоящее время свободных участков нет*
Выберите другой блок из меню.""",
                'en': f"""🏭 *{block_code} Block*
📍 *Currently no vacant land areas available*
Select another block from the menu.""",
                'zh': f"""🏭 *{block_code} 区*
📍 *目前没有可用的空地*
从菜单中选择其他区块。"""
            }

            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text=no_areas_texts.get(lang, no_areas_texts['uz']),
                parse_mode="Markdown"
            )
            return

        markup = types.InlineKeyboardMarkup(row_width=2)

        for area in areas:
            btn_text = f"🏞️ #{area['id']} ({area['area_size']} ha)"
            if len(btn_text) > 30:
                btn_text = btn_text[:27] + "..."

            btn = types.InlineKeyboardButton(btn_text, callback_data=f"view_area_{area['id']}")
            markup.add(btn)

        back_btn = types.InlineKeyboardButton("🔙 Orqaga", callback_data="back_to_blocks")
        markup.add(back_btn)

        block_texts = {
            'uz': f"""🏗️ *{block_code} Blokidagi Bo'sh Yer Maydonlari* ({len(areas)} ta)
Quyidagi maydonlardan birini tanlang:""",
            'ru': f"""🏗️ *Свободные Земельные Участки в Блоке {block_code}* ({len(areas)})
Выберите один из следующих участков:""",
            'en': f"""🏗️ *Vacant Land Areas in {block_code} Block* ({len(areas)})
Select one of the following areas:""",
            'zh': f"""🏗️ *{block_code} 区内的空地* ({len(areas)}个)
请选择以下区域之一:"""
        }

        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=block_texts.get(lang, block_texts['uz']),
            reply_markup=markup,
            parse_mode="Markdown"
        )

    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data == "back_to_blocks")
def handle_back_to_blocks(call):
    user_id = call.from_user.id
    lang = get_user_lang(user_id)

    markup = types.InlineKeyboardMarkup(row_width=2)

    block_buttons = {
        'uz': [
            ("🏭 Angren-1", "block_angren1"),
            ("🏭 Angren-2", "block_angren2"),
            ("🏭 Aqcha", "block_aqcha"),
            ("🏭 Ohangaron", "block_ohangaron")
        ],
        'ru': [
            ("🏭 Angren-1", "block_angren1"),
            ("🏭 Angren-2", "block_angren2"),
            ("🏭 Aqcha", "block_aqcha"),
            ("🏭 Ohangaron", "block_ohangaron")
        ],
        'en': [
            ("🏭 Angren-1", "block_angren1"),
            ("🏭 Angren-2", "block_angren2"),
            ("🏭 Aqcha", "block_aqcha"),
            ("🏭 Ohangaron", "block_ohangaron")
        ],
        'zh': [
            ("🏭 Angren-1区", "block_angren1"),
            ("🏭 Angren-2区", "block_angren2"),
            ("🏭 Aqcha区", "block_aqcha"),
            ("🏭 Ohangaron区", "block_ohangaron")
        ]
    }

    for btn_text, callback_data in block_buttons.get(lang, block_buttons['uz']):
        btn = types.InlineKeyboardButton(btn_text, callback_data=callback_data)
        markup.add(btn)

    menu_texts = {
        'uz': "*📋 Bo'sh yer maydonlari*\n\nLoyihangiz uchun mos blokni tanlang:",
        'ru': "*📋 Свободные земельные участки*\n\nВыберите подходящий блок для вашего проекта:",
        'en': "*📋 Vacant land areas*\n\nSelect the appropriate block for your project:",
        'zh': "*📋 空地*\n\n为您的项目选择合适的区块:"
    }

    bot.edit_message_text(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        text=menu_texts.get(lang, menu_texts['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith('view_doc_'))
def view_document_callback(call):
    user_id = call.from_user.id
    doc_id = call.data.replace('view_doc_', '')
    documents = load_documents()

    if doc_id not in documents:
        bot.answer_callback_query(call.id, "❌ Hujjat topilmadi!")
        return

    doc_info = documents[doc_id]

    # Show info only (do NOT send the file automatically)
    lang = get_user_lang(user_id)
    ext = (doc_info.get('file_extension') or '').lower()
    file_icons = {
        'pdf': '📕',
        'doc': '📘', 'docx': '📘',
        'xls': '📗', 'xlsx': '📗',
        'jpg': '🖼️', 'jpeg': '🖼️', 'png': '🖼️',
        'txt': '📄'
    }
    icon = file_icons.get(ext, '📄')

    info_texts = {
        'uz': f"""{icon} *{doc_info.get('name', 'Hujjat')}*

📝 *Tavsif:* {doc_info.get('description', '—')}
💾 *Format:* {ext.upper() if ext else '—'}
📅 *Sana:* {doc_info.get('upload_date', '—')}
""",
        'ru': f"""{icon} *{doc_info.get('name', 'Документ')}*

📝 *Описание:* {doc_info.get('description', '—')}
💾 *Формат:* {ext.upper() if ext else '—'}
📅 *Дата:* {doc_info.get('upload_date', '—')}
""",
        'en': f"""{icon} *{doc_info.get('name', 'Document')}*

📝 *Description:* {doc_info.get('description', '—')}
💾 *Format:* {ext.upper() if ext else '—'}
📅 *Date:* {doc_info.get('upload_date', '—')}
""",
        'zh': f"""{icon} *{doc_info.get('name', '文件')}*

📝 *说明:* {doc_info.get('description', '—')}
💾 *格式:* {ext.upper() if ext else '—'}
📅 *日期:* {doc_info.get('upload_date', '—')}
""",
    }

    markup = types.InlineKeyboardMarkup(row_width=2)
    # Optional: user can request the actual file
    btn_texts = {
        'download': {'uz': '📥 Yuklab olish', 'ru': '📥 Скачать', 'en': '📥 Download', 'zh': '📥 下载'},
        'back': {'uz': '⬅️ Orqaga', 'ru': '⬅️ Назад', 'en': '⬅️ Back', 'zh': '⬅️ 返回'}
    }
    markup.add(
        types.InlineKeyboardButton(btn_texts['download'].get(lang, btn_texts['download']['uz']),
                                   callback_data=f"download_doc_{doc_id}"),
        types.InlineKeyboardButton(btn_texts['back'].get(lang, btn_texts['back']['uz']), callback_data="documents")
    )

    bot.edit_message_text(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        text=info_texts.get(lang, info_texts['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data == 'documents')
def documents_back_to_list_callback(call):
    """Back to documents names list."""
    user_id = call.from_user.id
    text, markup, count = build_documents_list_ui(user_id)
    if count == 0:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=get_text('no_docs', user_id),
        )
        bot.answer_callback_query(call.id)
        return

    bot.edit_message_text(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        text=text,
        reply_markup=markup,
        parse_mode='Markdown'
    )
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data == 'docs_back_main')
def docs_back_main_callback(call):
    """Inline back to main menu from documents list."""
    user_id = call.from_user.id
    try:
        # We show main menu as a new message to keep reply keyboard consistent.
        show_main_menu(call.message, user_id)
    except Exception:
        pass
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith('download_doc_'))
def download_document_callback(call):
    """Send the selected document only when user explicitly requests it."""
    user_id = call.from_user.id
    doc_id = call.data.replace('download_doc_', '')
    documents = load_documents()

    if doc_id not in documents:
        bot.answer_callback_query(call.id, "❌ Hujjat topilmadi!")
        return

    doc_info = documents[doc_id]

    try:
        ext = (doc_info.get('file_extension') or '').lower()
        file_path = doc_info.get('file_path') or ''
        s3_key = doc_info.get('s3_key') or ''
        s3_url = doc_info.get('s3_url') or ''

        file_icons = {
            'pdf': '📕',
            'doc': '📘', 'docx': '📘',
            'xls': '📗', 'xlsx': '📗',
            'jpg': '🖼️', 'jpeg': '🖼️', 'png': '🖼️',
            'txt': '📄'
        }
        icon = file_icons.get(ext, '📄')

        caption = f"{icon} *{doc_info.get('name', 'Hujjat')}*\n\n{doc_info.get('description', '')}\n\n💾 Format: {ext.upper() if ext else '—'}"

        if file_path and os.path.exists(file_path):
            with open(file_path, 'rb') as file:
                if ext in ['jpg', 'jpeg', 'png']:
                    bot.send_photo(call.message.chat.id, file, caption=caption, parse_mode="Markdown")
                elif ext in ['mp4', 'mov', 'mkv']:
                    bot.send_video(call.message.chat.id, file, caption=caption, parse_mode="Markdown")
                else:
                    bot.send_document(call.message.chat.id, file, caption=caption, parse_mode="Markdown")
        else:
            url = build_public_url(s3_key=s3_key, s3_url=s3_url)
            if not url:
                raise FileNotFoundError("Local file yo'q va S3/R2 URL topilmadi")

            kind = 'document'
            if ext in ['jpg', 'jpeg', 'png']:
                kind = 'photo'
            elif ext in ['mp4', 'mov', 'mkv']:
                kind = 'video'

            send_media_from_url(
                call.message.chat.id,
                url,
                media_kind=kind,
                caption=caption,
                parse_mode="Markdown",
                filename=doc_info.get('file_name') or _guess_filename_from_url(url)
            )

        bot.answer_callback_query(call.id, "✅ Yuborildi!")
    except Exception as e:
        logger.error(f"Hujjat yuborishda xatolik: {e}")
        bot.answer_callback_query(call.id, "❌ Hujjatni yuborishda xatolik!")


@bot.callback_query_handler(func=lambda call: call.data.startswith('view_area_'))
def view_land_area_callback(call):
    """
    Tilga qarab maydon ma'lumotlarini ko'rsatish
    """
    user_id = call.from_user.id
    area_id = int(call.data.replace('view_area_', ''))
    lang = get_user_lang(user_id)  # Foydalanuvchi tilini olish

    try:
        # Tilga qarab maydon ma'lumotlarini olish
        area = get_land_area_by_id(area_id, lang)
        if not area:
            # Agar bu tilda ma'lumot bo'lmasa, o'zbek tilidagi ma'lumotni ko'rsatish
            area = get_land_area_by_id(area_id, 'uz')
            if not area:
                bot.answer_callback_query(call.id, "❌ Maydon topilmadi!")
                return

        status_texts = {
            'available': get_text('status_available', user_id),
            'reserved': get_text('status_reserved', user_id),
            'sold': get_text('status_sold', user_id)
        }

        # Har bir til uchun matn shablonlari
        area_texts = {
            'uz': f"""🏞️ *Bo'sh Yer Maydoni*
🆔 *ID:* {area_id}
🏗️ *Blok:* {area['block_code']}
📏 *Hajmi:* {area['area_size']} gektar
📍 *Koordinatalar:* `{area['coordinates']}`
📝 *Tavsif:* {area['description']}
📞 *Mas'ul shaxs:* {area['contact_person']}
📍 *Google Maps:* https://www.google.com/maps/search/?api=1&query={area['coordinates']}""",

            'ru': f"""🏞️ *Свободный Участок*
🆔 *ID:* {area_id}
🏗️ *Блок:* {area['block_code']}
📏 *Площадь:* {area['area_size']} гектар
📍 *Координаты:* `{area['coordinates']}`
📝 *Описание:* {area['description']}
📞 *Ответственное лицо:* {area['contact_person']}
📍 *Google Maps:* https://www.google.com/maps/search/?api=1&query={area['coordinates']}""",

            'en': f"""🏞️ *Vacant Land Area*
🆔 *ID:* {area_id}
🏗️ *Block:* {area['block_code']}
📏 *Size:* {area['area_size']} hectares
📍 *Coordinates:* `{area['coordinates']}`
📝 *Description:* {area['description']}
📞 *Contact person:* {area['contact_person']}
📍 *Google Maps:* https://www.google.com/maps/search/?api=1&query={area['coordinates']}""",

            'zh': f"""🏞️ *空地*
🆔 *ID:* {area_id}
🏗️ *区块:* {area['block_code']}
📏 *大小:* {area['area_size']} 公顷
📍 *坐标:* `{area['coordinates']}`
📝 *描述:* {area['description']}
📞 *联系人:* {area['contact_person']}
📍 *Google Maps:* https://www.google.com/maps/search/?api=1&query={area['coordinates']}"""
        }

        # Tildan qat'iy nazar, matnni yuborish
        text_to_send = area_texts.get(lang, area_texts['uz'])

        pp = area.get('photo_path')
        if pp and isinstance(pp, str) and pp.startswith('http'):
            try:
                bot.send_photo(
                    call.message.chat.id,
                    pp,
                    caption=text_to_send,
                    parse_mode="Markdown"
                )
            except Exception as e:
                logger.error(f"Rasm (URL) yuborishda xatolik: {e}")
                bot.send_message(call.message.chat.id, text_to_send, parse_mode="Markdown")
        elif pp and isinstance(pp, str) and os.path.exists(pp):
            try:
                with open(pp, 'rb') as photo:
                    bot.send_photo(
                        call.message.chat.id,
                        photo,
                        caption=text_to_send,
                        parse_mode="Markdown"
                    )
            except Exception as e:
                logger.error(f"Rasm yuborishda xatolik: {e}")
                bot.send_message(call.message.chat.id, text_to_send, parse_mode="Markdown")
        else:
            bot.send_message(call.message.chat.id, text_to_send, parse_mode="Markdown")

    except Exception as e:
        logger.error(f"Maydon ma'lumotlarini olishda xatolik: {e}")
        bot.answer_callback_query(call.id, "❌ Maydon ma'lumotlarini olishda xatolik!")
        return

    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith('industry_'))
def handle_industry_selection(call):
    """
    Soha tanlashni boshqarish
    """
    industry_type_key = call.data.replace('industry_', '')
    show_companies_by_industry(call, industry_type_key)


@bot.callback_query_handler(func=lambda call: call.data.startswith('view_company_'))
def handle_view_company(call):
    """
    Korxona ma'lumotlarini ko'rsatish
    """
    company_id = call.data.replace('view_company_', '')
    show_company_details(call, company_id)


@bot.callback_query_handler(func=lambda call: call.data == "back_to_companies")
def handle_back_to_companies(call):
    """
    Korxonalar menyusiga qaytish
    """
    user_id = call.from_user.id
    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except:
        pass
    show_companies_menu(call.message, user_id)


@bot.callback_query_handler(func=lambda call: call.data == "add_company")
def handle_add_company(call):
    """
    Korxona qo'shishni boshlash
    """
    user_id = call.from_user.id
    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except:
        pass
    start_company_upload(call.message, user_id)


@bot.callback_query_handler(func=lambda call: call.data == "delete_company_menu")
def handle_delete_company_menu(call):
    """
    Korxona o'chirish menyusini ko'rsatish
    """
    user_id = call.from_user.id
    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except:
        pass
    show_delete_companies_menu(call.message, user_id)


@bot.callback_query_handler(func=lambda call: call.data.startswith('delete_industry_'))
def handle_delete_industry_selection(call):
    """
    O'chirish uchun soha tanlash
    """
    industry_type_key = call.data.replace('delete_industry_', '')
    show_companies_for_deletion(call, industry_type_key)


@bot.callback_query_handler(func=lambda call: call.data.startswith('delete_company_'))
def handle_delete_company_selection(call):
    """
    Korxonani o'chirishni tanlash
    """
    company_id = call.data.replace('delete_company_', '')
    confirm_delete_company(call, company_id)


@bot.callback_query_handler(func=lambda call: call.data.startswith('confirm_delete_company_'))
def handle_confirm_delete_company(call):
    """
    Korxonani o'chirishni tasdiqlash
    """
    user_id = call.from_user.id

    if not is_admin(user_id):
        bot.answer_callback_query(call.id, get_text('not_admin', user_id))
        return

    try:
        company_id = int(call.data.replace('confirm_delete_company_', ''))

        if delete_company(company_id):
            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text=get_text('company_delete_success', user_id),
                parse_mode="Markdown"
            )
            time.sleep(2)
            bot.delete_message(call.message.chat.id, call.message.message_id)
            show_admin_menu(call.message, user_id)
        else:
            bot.answer_callback_query(call.id, get_text('delete_error', user_id))

    except Exception as e:
        logger.error(f"Korxona o'chirishda xatolik: {e}")
        bot.answer_callback_query(call.id, f"❌ Xatolik: {str(e)[:50]}")


@bot.callback_query_handler(func=lambda call: call.data == "cancel_delete_company")
def handle_cancel_delete_company(call):
    """
    Korxonani o'chirishni bekor qilish
    """
    user_id = call.from_user.id
    bot.edit_message_text(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        text=get_text('delete_cancelled', user_id),
        parse_mode="Markdown"
    )
    time.sleep(2)
    bot.delete_message(call.message.chat.id, call.message.message_id)
    show_delete_companies_menu(call.message, user_id)


@bot.callback_query_handler(func=lambda call: call.data == "back_to_admin_companies")
def handle_back_to_admin_companies(call):
    """
    Admin menyusiga qaytish
    """
    user_id = call.from_user.id
    bot.delete_message(call.message.chat.id, call.message.message_id)
    show_admin_menu(call.message, user_id)


@bot.message_handler(content_types=['photo'])
def handle_photo_upload(message):
    user_id = message.from_user.id

    # Korxona rasmini yuklash
    if user_id in company_states and company_states[user_id].get('uploading', False) and company_states[user_id][
        'step'] == 'upload_photo':
        handle_company_photo_upload(message, user_id)
    # Yer maydoni rasmini yuklash
    elif user_id in land_states and land_states[user_id].get('uploading', False) and land_states[user_id][
        'step'] == 'upload_photo':
        try:
            photo = message.photo[-1]
            file_info = bot.get_file(photo.file_id)
            downloaded_file = bot.download_file(file_info.file_path)

            # R2/S3 majburiy (lokal saqlash o'chirilgan)
            if FORCE_REMOTE_STORAGE and not s3_is_configured():
                bot.reply_to(message, "❌ R2/S3 sozlanmagan. Yer maydoni rasmi uchun S3/R2 sozlamalarini kiriting.")
                return
            # 1) R2 (S3-compatible) ga yuklash (majburiy)
            file_hash = hashlib.md5(f"{user_id}_{time.time()}".encode()).hexdigest()[:10]
            key = f"land_areas/land_{file_hash}.jpg"
            res = upload_bytes_to_s3(downloaded_file, key=key, content_type='image/jpeg')
            photo_url = build_public_url(s3_key=res.get('s3_key', ''), s3_url=res.get('s3_url', ''))
            if not photo_url:
                raise RuntimeError('R2/S3 ga yuklandi, lekin public URL topilmadi')

            # DBga saqlanadigan qiymat: public URL
            land_states[user_id]['area_data']['photo_path'] = photo_url

            # Asl tilga qaytarish
            user_original_lang = land_states[user_id].get('user_original_lang', get_user_lang(user_id))
            user_data[user_id]['language'] = user_original_lang

            area_id = add_land_area(land_states[user_id]['area_data'], land_states[user_id].get('translations', {}))

            if area_id:
                success_texts = {
                    'uz': f"""✅ *Bo'sh yer maydoni muvaffaqiyatli qo'shildi!*
🏗️ *Blok:* {land_states[user_id]['area_data']['block_code']}
📏 *Hajmi:* {land_states[user_id]['area_data']['area_size']} gektar
📍 *Koordinatalar:* {land_states[user_id]['area_data']['coordinates']}
🌐 *Tarjimalar:* {len(land_states[user_id].get('translations', {}))} ta til
📸 *Rasm bilan*
Maydon ID: {area_id}""",
                    'ru': f"""✅ *Свободный участок успешно добавлен!*
🏗️ *Блок:* {land_states[user_id]['area_data']['block_code']}
📏 *Площадь:* {land_states[user_id]['area_data']['area_size']} гектар
📍 *Координаты:* {land_states[user_id]['area_data']['coordinates']}
🌐 *Переводы:* {len(land_states[user_id].get('translations', {}))} языков
📸 *С фото*
ID участка: {area_id}""",
                    'en': f"""✅ *Vacant land area successfully added!*
🏗️ *Block:* {land_states[user_id]['area_data']['block_code']}
📏 *Size:* {land_states[user_id]['area_data']['area_size']} hectares
📍 *Coordinates:* {land_states[user_id]['area_data']['coordinates']}
🌐 *Translations:* {len(land_states[user_id].get('translations', {}))} languages
📸 *With photo*
Area ID: {area_id}""",
                    'zh': f"""✅ *空地添加成功!*
🏗️ *Блок:* {land_states[user_id]['area_data']['block_code']}
📏 *Размер:* {land_states[user_id]['area_data']['area_size']} гектаров
📍 *Координаты:* {land_states[user_id]['area_data']['coordinates']}
🌐 *Переводы:* {len(land_states[user_id].get('translations', {}))} языков
📸 *С фото*
ID участка: {area_id}"""
                }

                bot.send_message(
                    message.chat.id,
                    success_texts.get(get_user_lang(user_id), success_texts['uz']),
                    parse_mode="Markdown"
                )

                land_states.pop(user_id)
                show_main_menu(message, user_id)
            else:
                bot.reply_to(message, "❌ Maydon qo'shishda xatolik!")
                land_states.pop(user_id, None)

        except Exception as e:
            logger.error(f"Rasm yuklashda xatolik: {e}")
            bot.reply_to(message, "❌ Rasm yuklashda xatolik!")
            land_states.pop(user_id, None)



    # Hudud bo'yicha yer maydoni (region info) uchun rasm
    elif user_id in region_info_states and region_info_states[user_id].get('uploading', False) and region_info_states[
        user_id].get('step') == 'photo':
        try:
            photo_id = message.photo[-1].file_id
            data = region_info_states[user_id].get('data', {})
            region_key = region_info_states[user_id].get('region')

            ok = upsert_region_info(
                region_key,
                data.get('block_name'),
                data.get('total_area'),
                data.get('placed_area'),
                photo_id
            )
            lang = get_user_lang(user_id)
            if ok:
                bot.send_message(message.chat.id,
                                 {'uz': '✅ Saqlandi!', 'ru': '✅ Сохранено!', 'en': '✅ Saved!', 'zh': '✅ 已保存!'}.get(
                                     lang))
            else:
                bot.send_message(message.chat.id,
                                 {'uz': '❌ Saqlashda xatolik!', 'ru': '❌ Ошибка сохранения!', 'en': '❌ Save error!',
                                  'zh': '❌ 保存出错!'}.get(lang))

        except Exception as e:
            logger.error(f"Region info rasm qabul qilishda xatolik: {e}")
            bot.reply_to(message, "❌ Rasm yuklashda xatolik!")

        finally:
            region_info_states.pop(user_id, None)
            show_main_menu(message, user_id)


# ==================== ADMIN CALBACK HANDLERLAR ====================
@bot.callback_query_handler(func=lambda call: call.data.startswith(
    ('delete_doc_', 'confirm_delete_', 'delete_docs_menu', 'back_to_docs', 'delete_area_',
     'confirm_delete_area_', 'cancel_delete_area', 'back_to_admin_land')))
def handle_admin_callbacks(call):
    user_id = call.from_user.id

    # Hujjatlar uchun callbacklar
    if call.data == "delete_docs_menu":
        show_delete_documents_menu(call.message, user_id)
        bot.answer_callback_query(call.id)

    elif call.data.startswith("delete_doc_"):
        doc_id = call.data.replace("delete_doc_", "")
        confirm_delete_document(call, doc_id)

    elif call.data.startswith("confirm_delete_") and not call.data.startswith(
            "confirm_delete_area_") and not call.data.startswith("confirm_delete_company_"):
        if not is_admin(user_id):
            bot.answer_callback_query(call.id, get_text('not_admin', user_id))
            return

        doc_id = call.data.replace("confirm_delete_", "")

        if delete_document(doc_id):
            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text=get_text('delete_success', user_id),
                parse_mode="Markdown"
            )
            time.sleep(2)
            bot.delete_message(call.message.chat.id, call.message.message_id)
            show_documents_menu(call.message, user_id)
        else:
            bot.answer_callback_query(call.id, get_text('delete_error', user_id))

    elif call.data == "cancel_delete":
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=get_text('delete_cancelled', user_id),
            parse_mode="Markdown"
        )
        time.sleep(2)
        bot.delete_message(call.message.chat.id, call.message.message_id)
        show_documents_menu(call.message, user_id)

    elif call.data == "back_to_docs":
        bot.delete_message(call.message.chat.id, call.message.message_id)
        show_documents_menu(call.message, user_id)

    # Maydonni o'chirish
    elif call.data.startswith("delete_area_"):
        area_id = call.data.replace("delete_area_", "")
        confirm_delete_land_area(call, area_id)

    elif call.data.startswith("confirm_delete_area_"):
        if not is_admin(user_id):
            bot.answer_callback_query(call.id, get_text('not_admin', user_id))
            return

        try:
            area_id = int(call.data.replace("confirm_delete_area_", ""))

            if delete_land_area(area_id):
                bot.edit_message_text(
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    text=get_text('land_delete_success', user_id),
                    parse_mode="Markdown"
                )
                time.sleep(2)
                bot.delete_message(call.message.chat.id, call.message.message_id)
                show_admin_menu(call.message, user_id)
            else:
                bot.answer_callback_query(call.id, get_text('delete_error', user_id))

        except Exception as e:
            logger.error(f"Maydon o'chirishda xatolik: {e}")
            bot.answer_callback_query(call.id, f"❌ Xatolik: {str(e)[:50]}")

    elif call.data == "cancel_delete_area":
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=get_text('delete_cancelled', user_id),
            parse_mode="Markdown"
        )
        time.sleep(2)
        bot.delete_message(call.message.chat.id, call.message.message_id)
        show_delete_land_areas_menu(call.message, user_id)

    elif call.data == "back_to_admin_land":
        bot.delete_message(call.message.chat.id, call.message.message_id)
        show_admin_menu(call.message, user_id)


# ==================== INFRASTRUKTURA HANDLERLARI ====================
@bot.callback_query_handler(func=lambda call: call.data == "info_infrastructure")
def show_infrastructure_menu(call):
    user_id = call.from_user.id
    lang = get_user_lang(user_id)

    button_texts = {
        'uz': ["⚡ Elektr ta'minoti", "🔥 Gaz ta'minoti", "🚗 Avtomobil yo'llari", "🚆 Temir yo'llari"],
        'ru': ["⚡ Электроснабжение", "🔥 Газоснабжение", "🚗 Автомобильные дороги", "🚆 Железные дороги"],
        'en': ["⚡ Electricity Supply", "🔥 Gas Supply", "🚗 Roads", "🚆 Railways"],
        'zh': ["⚡ 电力供应", "🔥 天然气供应", "🚗 道路", "🚆 铁路"]
    }

    texts = button_texts.get(lang, button_texts['uz'])

    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton(texts[0], callback_data="infra_electricity"),
        types.InlineKeyboardButton(texts[1], callback_data="infra_gas"),
        types.InlineKeyboardButton(texts[2], callback_data="infra_roads"),
        types.InlineKeyboardButton(texts[3], callback_data="infra_railway")
    )
    markup.add(types.InlineKeyboardButton("🔙 Orqaga", callback_data="info_back"))

    bot.send_message(
        call.message.chat.id,
        get_text('menu_infrastructure', user_id),
        reply_markup=markup
    )
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("infra_"))
def show_infrastructure_text(call):
    user_id = call.from_user.id
    bot.send_message(
        call.message.chat.id,
        get_text(call.data, user_id),
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)


# ==================== INFO CALLBACK HANDLERLARI ====================
@bot.callback_query_handler(func=lambda call: call.data.startswith('info_'))
def handle_info_callbacks(call):
    user_id = call.from_user.id
    lang = get_user_lang(user_id)

    if call.data == "info_tasks":
        bot.send_message(call.message.chat.id, TEXTS['tasks_info'].get(lang, TEXTS['tasks_info']['uz']),
                         parse_mode="Markdown", reply_markup=info_nav_markup(user_id))
        bot.answer_callback_query(call.id)

    elif call.data == "info_investment":
        show_investment_menu(call.message, user_id)
        bot.answer_callback_query(call.id)

    elif call.data == "info_benefits":
        bot.send_message(
            call.message.chat.id,
            TEXTS['benefits_info'].get(lang, TEXTS['benefits_info']['uz']),
            parse_mode="Markdown",
            reply_markup=info_nav_markup(user_id)
        )
        bot.answer_callback_query(call.id)

    elif call.data == "info_utility_prices":
        bot.send_message(
            call.message.chat.id,
            TEXTS['utility_prices_info'].get(lang, TEXTS['utility_prices_info']['uz']),
            parse_mode="Markdown",
            reply_markup=info_nav_markup(user_id)
        )
        bot.answer_callback_query(call.id)

    elif call.data == "info_why":
        short = {
            'uz': "💰 *Nega Angren EIZ?*\n\n✅ Soliq va bojxona imtiyozlari\n✅ Tayyor infratuzilma\n✅ Qulay logistika\n✅ Markaziy Osiyo bozoriga chiqish",
            'ru': "💰 *Почему Angren EIZ?*\n\n✅ Налоговые и таможенные льготы\n✅ Готовая инфраструктура\n✅ Удобная логистика\n✅ Выход на рынки Центральной Азии",
            'en': "💰 *Why Angren FEZ?*\n\n✅ Tax & customs benefits\n✅ Ready infrastructure\n✅ Strong logistics\n✅ Access to Central Asia markets",
            'zh': "💰 *为什么选择安格伦经济特区？*\n\n✅ 税收与海关优惠\n✅ 现成基础设施\n✅ 物流便利\n✅ 进入中亚市场"
        }
        bot.send_message(call.message.chat.id, short.get(lang, short['uz']), parse_mode="Markdown",
                         reply_markup=info_nav_markup(user_id))
        bot.answer_callback_query(call.id)

    elif call.data == "info_start":
        short = {
            'uz': "📋 *Biznesni qanday boshlash?*\n\n1️⃣ Ariza (investitsiya loyihasi)\n2️⃣ Biznes-reja / TEO\n3️⃣ Direksiya ko‘rib chiqadi\n4️⃣ Shartnoma imzolanadi\n5️⃣ Ish boshlanadi 🚀",
            'ru': "📋 *Как начать бизнес?*\n\n1️⃣ Заявка (инвестпроект)\n2️⃣ Бизнес-план / ТЭО\n3️⃣ Рассмотрение дирекцией\n4️⃣ Подписание договора\n5️⃣ Старт проекта 🚀",
            'en': "📋 *How to start?*\n\n1️⃣ Submit an application\n2️⃣ Business plan / Feasibility study\n3️⃣ Review by the Directorate\n4️⃣ Sign the agreement\n5️⃣ Start operations 🚀",
            'zh': "📋 *如何开始？*\n\n1️⃣ 提交申请\n2️⃣ 商业计划/可研\n3️⃣ 管委会审核\n4️⃣ 签署协议\n5️⃣ 启动项目 🚀"
        }
        bot.send_message(call.message.chat.id, short.get(lang, short['uz']), parse_mode="Markdown",
                         reply_markup=info_nav_markup(user_id))
        bot.answer_callback_query(call.id)

    elif call.data == "info_back":
        show_info_menu(call.message, user_id)
        bot.answer_callback_query(call.id)

    elif call.data == "info_home":
        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        show_main_menu(call.message, user_id)
        bot.answer_callback_query(call.id)

    elif call.data == "info_infrastructure":
        button_texts = {
            'uz': ["⚡ Elektr ta'minoti", "🔥 Gaz ta'minoti", "🚗 Avtomobil yo'llari", "🚆 Temir yo'llari"],
            'ru': ["⚡ Электроснабжение", "🔥 Газоснабжение", "🚗 Автомобильные дороги", "🚆 Железные дороги"],
            'en': ["⚡ Electricity Supply", "🔥 Gas Supply", "🚗 Roads", "🚆 Railways"],
            'zh': ["⚡ 电力供应", "🔥 天然气供应", "🚗 道路", "🚆 铁路"]
        }

        texts = button_texts.get(lang, button_texts['uz'])

        markup = types.InlineKeyboardMarkup(row_width=1)
        markup.add(
            types.InlineKeyboardButton(texts[0], callback_data="infra_electricity"),
            types.InlineKeyboardButton(texts[1], callback_data="infra_gas"),
            types.InlineKeyboardButton(texts[2], callback_data="infra_roads"),
            types.InlineKeyboardButton(texts[3], callback_data="infra_railway")
        )

        bot.send_message(
            call.message.chat.id,
            get_text('menu_infrastructure', user_id),
            reply_markup=markup
        )
        bot.answer_callback_query(call.id)


# ==================== AI FUNKSIYALARI ====================
def start_ai_chat(message, user_id):
    if not False:
        bot.send_message(message.chat.id, get_text('ai_error', user_id))
        return

    if user_id not in user_data:
        user_data[user_id] = {}

    lang = get_user_lang(user_id)

    user_data[user_id]['ai_history'] = []
    user_data[user_id]['ai_chat_active'] = True

    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    btn1 = types.KeyboardButton(get_text('clear_chat', user_id))
    btn2 = types.KeyboardButton(get_text('back_main', user_id))
    markup.add(btn1, btn2)

    start_texts = {
        'uz': """🤖 *AI Maslahatchi*
*Xush kelibsiz!* Men Angren EIZ bo'yicha ma'lumotlarga asoslanib sizning savollaringizga javob beraman.
Suhbatni yakunlash uchun "🔙 Asosiy menyu" ni bosing.
Suhbat tarixini tozalash uchun "🧹 Suhbatni tozalash" ni bosing.""",
        'ru': """🤖 *AI Помощник*
*Добро пожаловать!* Я отвечу на ваши вопросы на основе информации о Angren EIZ.
Нажмите "🔙 Главное меню", чтобы закончить чат.
Нажмите "🧹 Очистить чат", чтобы очистить историю чата.""",
        'en': """🤖 *AI Assistant*
*Welcome!* I will answer your questions based on information about Angren FEZ.
Click "🔙 Main menu" to end the chat.
Click "🧹 Clear chat" to clear the chat history.""",
        'zh': """🤖 *人工智能助手*
*欢迎！* 我将根据安格伦经济特区的信息回答您的问题。
点击"🔙 主菜单"结束聊天。
点击"🧹 清空聊天"清除聊天记录。"""
    }

    bot.send_message(
        message.chat.id,
        start_texts.get(lang, start_texts['uz']),
        reply_markup=markup,
        parse_mode="Markdown"
    )


def clear_ai_chat(message, user_id):
    if user_id in user_data and user_data[user_id].get('ai_chat_active'):
        user_data[user_id].pop('ai_history', None)
        user_data[user_id]['ai_chat_active'] = False

        clear_texts = {
            'uz': "✅ Suhbat tarixi muvaffaqiyatli tozalandi. Yangi suhbatni boshlashingiz mumkin.",
            'ru': "✅ История чата успешно очищена. Вы можете начать новый чат.",
            'en': "✅ Chat history successfully cleared. You can start a new conversation.",
            'zh': "✅ 聊天记录已成功清除。您可以开始新的对话。"
        }
        bot.send_message(message.chat.id, clear_texts.get(get_user_lang(user_id), clear_texts['uz']))
        start_ai_chat(message, user_id)
    else:
        bot.send_message(message.chat.id, "❌ Siz AI suhbatida emassiz!")


# ==================== YANGILIKLAR (NEWS) ====================
NEWS_TYPES = {
    'latest': 'news_cat_latest',
    'announce': 'news_cat_announce',
    'event': 'news_cat_event',
    'law': 'news_cat_law'
}


def _news_cat_label(user_id: int, ntype: str) -> str:
    key = NEWS_TYPES.get(ntype, 'news_cat_latest')
    return get_text(key, user_id)


def add_news_record(ntype: str, i18n: dict, media_type: str = None, media_tg_file_id: str = None,
                    media_url: str = None) -> int:
    ensure_ops_tables()
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO news(type, is_published, media_type, media_tg_file_id, media_url) VALUES(?,?,?,?,?)",
        (ntype, 1, media_type, media_tg_file_id, media_url)
    )
    news_id = cur.lastrowid
    for lang, payload in i18n.items():
        title = (payload or {}).get('title')
        body = (payload or {}).get('body')
        if title or body:
            cur.execute(
                "INSERT OR REPLACE INTO news_i18n(news_id, lang, title, body) VALUES(?,?,?,?)",
                (news_id, lang, title or '', body or '')
            )
    conn.commit()
    conn.close()
    return int(news_id)


def list_news(ntype: str, limit: int = 5, offset: int = 0):
    ensure_ops_tables()
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cur = conn.cursor()
    cur.execute(
        "SELECT id, created_at FROM news WHERE is_published=1 AND type=? ORDER BY datetime(created_at) DESC, id DESC LIMIT ? OFFSET ?",
        (ntype, limit, offset)
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def get_news_i18n(news_id: int, lang: str):
    ensure_ops_tables()
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cur = conn.cursor()
    cur.execute("SELECT title, body FROM news_i18n WHERE news_id=? AND lang=?", (news_id, lang))
    row = cur.fetchone()
    if not row:
        cur.execute("SELECT title, body FROM news_i18n WHERE news_id=? AND lang='uz'", (news_id,))
        row = cur.fetchone()
    conn.close()
    if row:
        return row[0] or '', row[1] or ''
    return '', ''


def show_news_menu(message, user_id: int):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(get_text('news_cat_latest', user_id), callback_data='news:cat:latest:0'),
        types.InlineKeyboardButton(get_text('news_cat_announce', user_id), callback_data='news:cat:announce:0'),
        types.InlineKeyboardButton(get_text('news_cat_event', user_id), callback_data='news:cat:event:0'),
        types.InlineKeyboardButton(get_text('news_cat_law', user_id), callback_data='news:cat:law:0')
    )
    kb.add(types.InlineKeyboardButton(get_text('back_main', user_id), callback_data='back_main'))
    bot.send_message(message.chat.id, get_text('news_menu_title', user_id), reply_markup=kb, parse_mode='Markdown')


def _news_list_markup(user_id: int, ntype: str, page: int, has_more: bool):
    kb = types.InlineKeyboardMarkup(row_width=2)
    limit = 5
    offset = page * limit
    rows = list_news(ntype, limit=limit, offset=offset)

    lang = get_user_lang(user_id)
    for news_id, created_at in rows:
        title, _body = get_news_i18n(int(news_id), lang)
        title = title.strip() or f"#{news_id}"
        kb.add(types.InlineKeyboardButton(f"📰 {title[:60]}", callback_data=f"news:view:{news_id}:{ntype}:{page}"))

    nav = []
    if page > 0:
        nav.append(
            types.InlineKeyboardButton(get_text('news_prev', user_id), callback_data=f"news:cat:{ntype}:{page - 1}"))
    if has_more:
        nav.append(
            types.InlineKeyboardButton(get_text('news_next', user_id), callback_data=f"news:cat:{ntype}:{page + 1}"))
    if nav:
        kb.row(*nav)

    kb.add(types.InlineKeyboardButton(get_text('back_main', user_id), callback_data='back_main'))
    return kb, rows


def show_news_list(chat_id: int, user_id: int, ntype: str, page: int = 0, edit_message_id: int = None):
    limit = 5
    offset = page * limit
    rows = list_news(ntype, limit=limit, offset=offset)
    has_more = len(list_news(ntype, limit=1, offset=offset + limit)) > 0

    if not rows and page == 0:
        bot.send_message(chat_id, get_text('news_none', user_id))
        return

    kb, _ = _news_list_markup(user_id, ntype, page, has_more)
    header = f"{_news_cat_label(user_id, ntype)}"
    txt = f"{header}\n\n" + ("" if rows else get_text('news_none', user_id))

    try:
        if edit_message_id:
            bot.edit_message_text(txt, chat_id, edit_message_id, reply_markup=kb)
        else:
            bot.send_message(chat_id, txt, reply_markup=kb)
    except Exception:
        bot.send_message(chat_id, txt, reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith('news:cat:'))
def cb_news_cat(call):
    user_id = call.from_user.id
    try:
        _p = call.data.split(':')
        ntype = _p[2]
        page = int(_p[3])
    except Exception:
        ntype, page = 'latest', 0
    show_news_list(call.message.chat.id, user_id, ntype, page=page, edit_message_id=call.message.message_id)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith('news:view:'))
def cb_news_view(call):
    user_id = call.from_user.id
    lang = get_user_lang(user_id)
    try:
        _p = call.data.split(':')
        news_id = int(_p[2])
        ntype = _p[3]
        page = int(_p[4])
    except Exception:
        bot.answer_callback_query(call.id)
        return

    title, body = get_news_i18n(news_id, lang)
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cur = conn.cursor()
    cur.execute("SELECT created_at, media_type, media_tg_file_id, media_url FROM news WHERE id=?", (news_id,))
    row = cur.fetchone()
    conn.close()

    created_at = row[0] if row else ''
    media_type = row[1] if row else None
    media_id = row[2] if row else None
    media_url = row[3] if row else None

    text_msg = f"📰 *{title}*\n📅 {created_at}\n\n{body}".strip()

    back_kb = types.InlineKeyboardMarkup()
    back_kb.add(types.InlineKeyboardButton(get_text('news_more', user_id), callback_data=f"news:cat:{ntype}:{page}"))
    back_kb.add(types.InlineKeyboardButton(get_text('back_main', user_id), callback_data='back_main'))

    try:
        if media_type and media_id:
            if media_type == 'photo':
                bot.send_photo(call.message.chat.id, media_id, caption=text_msg, parse_mode='Markdown',
                               reply_markup=back_kb)
            elif media_type == 'video':
                bot.send_video(call.message.chat.id, media_id, caption=text_msg, parse_mode='Markdown',
                               reply_markup=back_kb)
            else:
                bot.send_document(call.message.chat.id, media_id, caption=text_msg, parse_mode='Markdown',
                                  reply_markup=back_kb)
        elif media_url:
            bot.send_message(call.message.chat.id, text_msg + f"\n\n🔗 {media_url}", parse_mode='Markdown',
                             reply_markup=back_kb)
        else:
            bot.send_message(call.message.chat.id, text_msg, parse_mode='Markdown', reply_markup=back_kb)
    except Exception:
        bot.send_message(call.message.chat.id, text_msg, reply_markup=back_kb)

    bot.answer_callback_query(call.id)


# ---- Back to main menu (inline) ----
@bot.callback_query_handler(func=lambda c: c.data == 'back_main')
def cb_back_main_inline(call):
    user_id = call.from_user.id
    # Try to remove the inline message (optional)
    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception:
        pass
    show_main_menu(call.message, user_id)
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass


# ---- Admin: add news (multilang) ----
@bot.message_handler(commands=['news_add'])
def cmd_news_add(message):
    user_id = message.from_user.id
    if not is_admin(user_id):
        bot.send_message(message.chat.id, get_text('not_admin', user_id))
        return

    news_states[user_id] = {'step': 'type', 'i18n': {}, 'type': None}
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(get_text('news_cat_latest', user_id), callback_data='newsadm:type:latest'),
        types.InlineKeyboardButton(get_text('news_cat_announce', user_id), callback_data='newsadm:type:announce'),
        types.InlineKeyboardButton(get_text('news_cat_event', user_id), callback_data='newsadm:type:event'),
        types.InlineKeyboardButton(get_text('news_cat_law', user_id), callback_data='newsadm:type:law')
    )
    bot.send_message(message.chat.id, get_text('news_adm_start', user_id), reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith('newsadm:type:'))
def cb_newsadm_type(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        bot.answer_callback_query(call.id)
        return
    ntype = call.data.split(':', 2)[2]
    st = news_states.get(user_id)
    if not st:
        news_states[user_id] = {'step': 'title', 'i18n': {}, 'type': ntype}
    else:
        st['type'] = ntype
        st['step'] = 'title'
        st['lang'] = 'uz'
    bot.answer_callback_query(call.id)
    bot.send_message(call.message.chat.id, get_text('news_adm_enter_title', user_id))


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith('newsadm:addlang:'))
def cb_newsadm_addlang(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        bot.answer_callback_query(call.id)
        return
    lang = call.data.split(':', 2)[2]
    st = news_states.get(user_id)
    if not st:
        bot.answer_callback_query(call.id)
        return
    st['lang'] = lang
    st['step'] = 'title'
    bot.answer_callback_query(call.id)
    bot.send_message(call.message.chat.id, get_text('news_adm_enter_title', user_id))


@bot.callback_query_handler(func=lambda c: c.data == 'newsadm:finish')
def cb_newsadm_finish(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        bot.answer_callback_query(call.id)
        return
    st = news_states.get(user_id)
    if not st or not st.get('type'):
        bot.answer_callback_query(call.id)
        return
    # Ensure uz exists
    if 'uz' not in st['i18n']:
        st['i18n']['uz'] = {'title': '', 'body': ''}
    add_news_record(st['type'], st['i18n'])
    news_states.pop(user_id, None)
    bot.answer_callback_query(call.id)
    bot.send_message(call.message.chat.id, get_text('news_adm_saved', user_id))


def handle_news_upload_state(message, user_id: int):
    st = news_states.get(user_id)
    if not st:
        return
    lang = st.get('lang', 'uz')
    step = st.get('step')
    if step == 'title':
        st.setdefault('i18n', {})
        st['i18n'].setdefault(lang, {})['title'] = message.text.strip()
        st['step'] = 'body'
        bot.send_message(message.chat.id, get_text('news_adm_enter_body', user_id))
        return
    if step == 'body':
        st.setdefault('i18n', {})
        st['i18n'].setdefault(lang, {})['body'] = message.text.strip()
        st['step'] = 'post_body'
        kb = types.InlineKeyboardMarkup(row_width=2)
        # offer other languages
        kb.add(
            types.InlineKeyboardButton("🇷🇺 Русский", callback_data='newsadm:addlang:ru'),
            types.InlineKeyboardButton("🇬🇧 English", callback_data='newsadm:addlang:en'),
            types.InlineKeyboardButton("🇨🇳 中文", callback_data='newsadm:addlang:zh')
        )
        kb.add(types.InlineKeyboardButton(get_text('finish_adding', user_id), callback_data='newsadm:finish'))
        bot.send_message(message.chat.id, get_text('news_adm_add_lang', user_id), reply_markup=kb)
        return


# ==================== MATNLI XABARLARNI QABUL QILISH ====================
@bot.message_handler(content_types=['text'])
def handle_message(message):
    user_id = message.from_user.id
    user_text = message.text
    lang = get_user_lang(user_id)
    resolved_key = resolve_button_key(user_text)

    # 1. Yuklash holati
    if user_id in news_states:
        handle_news_upload_state(message, user_id)
        return

    if user_id in user_states and user_states[user_id].get('uploading', False):
        handle_upload_state(message, user_id)
        return

    if user_id in land_states and land_states[user_id].get('uploading', False):
        handle_land_area_upload_state(message, user_id)
        return

    if user_id in company_states and company_states[user_id].get('uploading', False):
        handle_company_upload_state(message, user_id)
        return

    if user_id in region_info_states and region_info_states[user_id].get('uploading', False):
        handle_region_info_upload_state(message, user_id)
        return

    # 2. Maxsus menyu tugmalari
    elif resolved_key == 'menu_lots':
        show_land_regions_menu(message, user_id)

    elif resolved_key == 'menu_info':
        show_info_menu(message, user_id)

    elif resolved_key == 'menu_contact':
        contact_texts = {
            'uz': """☎️ *Aloqa Ma'lumotlari*
*Angren EIZ Direktorati:*
📍 *Manzil:* Angren shahri, A.Temur 7
📞 *Telefon:* +99871 5028202
📧 *Email:* sizangren@gmail.com
🌐 *Veb-sayt:* [www.fez.uz](http://www.fez.uz)""",
            'ru': """☎️ *Контактная Информация*
*Дирекция Angren EIZ:*
📍 *Адрес:* г. Ангрен, А.Темур 7
📞 *Телефон:* +99871 5028202
📧 *Email:* sizangren@gmail.com
🌐 *Веб-сайт:* [www.fez.uz](http://www.fez.uz)""",
            'en': """☎️ *Contact Information*
*Angren EIZ Directorate:*
📍 *Address:* Angren city, A.Temur 7
📞 *Phone:* +99871 5028202
📧 *Email:* sizangren@gmail.com
🌐 *Website:* [www.fez.uz](http://www.fez.uz)""",
            'zh': """☎️ *联系信息*
*安格伦经济特区管理局:*
📍 *地址:* 安格伦市, A.Temur 7
📞 *电话:* +99871 5028202
📧 *邮箱:* sizangren@gmail.com
🌐 *网站:* [www.fez.uz](http://www.fez.uz)"""
        }
        bot.send_message(message.chat.id, contact_texts.get(lang, contact_texts['uz']), parse_mode="Markdown")

    elif resolved_key == 'menu_documents':
        show_documents_menu(message, user_id)

    elif resolved_key == 'menu_news':
        show_news_menu(message, user_id)

    elif resolved_key == 'menu_companies':
        show_companies_menu(message, user_id)

    elif resolved_key == 'menu_language':
        show_language_menu(message)

    elif resolved_key == 'doc_list':
        send_documents_direct(message, user_id)

    # Admin funksiyalari
    elif resolved_key == 'doc_upload':
        if is_admin(user_id):
            start_document_upload(message, user_id)
        else:
            bot.send_message(message.chat.id, get_text('not_admin', user_id))
    elif resolved_key == 'delete_doc':
        if is_admin(user_id):
            show_delete_documents_menu(message, user_id)
        else:
            bot.send_message(message.chat.id, get_text('not_admin', user_id))

    # Bo'sh yer maydonlari admin funksiyalari
    elif resolved_key == 'add_land_area':
        if is_admin(user_id):
            start_land_area_upload(message, user_id)
        else:
            bot.send_message(message.chat.id, get_text('not_admin', user_id))
    elif resolved_key == 'land_list':
        show_land_areas_list(message, user_id)

    elif resolved_key == 'land_delete':
        if is_admin(user_id):
            show_delete_land_areas_menu(message, user_id)
        else:
            bot.send_message(message.chat.id, get_text('not_admin', user_id))

    elif resolved_key == 'company_add':
        if is_admin(user_id):
            start_company_upload(message, user_id)
        else:
            bot.send_message(message.chat.id, get_text('not_admin', user_id))
    elif resolved_key == 'company_list':
        show_companies_menu(message, user_id)

    elif resolved_key == 'company_delete':
        if is_admin(user_id):
            show_delete_companies_menu(message, user_id)
        else:
            bot.send_message(message.chat.id, get_text('not_admin', user_id))

    elif resolved_key == 'cancel_upload':
        if user_id in user_states:
            user_states.pop(user_id)
        if user_id in land_states:
            if land_states[user_id]['step'] == 'upload_photo' and land_states[user_id]['area_data'].get('photo_path'):
                try:
                    os.remove(land_states[user_id]['area_data']['photo_path'])
                except:
                    pass
            # Asl tilga qaytarish
            user_data[user_id]['language'] = land_states[user_id].get('user_original_lang', 'uz')
            land_states.pop(user_id)

        if user_id in company_states:
            if company_states[user_id]['step'] == 'upload_photo' and company_states[user_id]['company_data'].get(
                    'photo_path'):
                try:
                    os.remove(company_states[user_id]['company_data']['photo_path'])
                except:
                    pass
            # Asl tilga qaytarish
            user_data[user_id]['language'] = company_states[user_id].get('user_original_lang', 'uz')
            company_states.pop(user_id)

        bot.send_message(message.chat.id, get_text('upload_cancelled', user_id))
        show_main_menu(message, user_id)

    elif resolved_key == 'skip_photo':
        if user_id in land_states and land_states[user_id]['step'] == 'upload_photo':
            area_data = land_states[user_id]['area_data']
            translations = land_states[user_id].get('translations', {})
            user_original_lang = land_states[user_id].get('user_original_lang', get_user_lang(user_id))
            lang = get_user_lang(user_id)

            # Asl tilga qaytarish
            user_data[user_id]['language'] = user_original_lang

            # Maydonni saqlash (rasm skip qilindi)
            area_data['photo_path'] = None
            # Region avvalroq area_data ga yozilgan bo'lishi kerak; bo'lmasa bo'sh qolsin
            area_data.setdefault('region', land_states[user_id].get('region', area_data.get('region', '')))
            area_id = add_land_area(area_data, translations)

            if area_id:
                success_texts = {
                    'uz': f"✅ {get_text('land_success', user_id)}\nID: {area_id}",
                    'ru': f"✅ {get_text('land_success', user_id)}\nID: {area_id}",
                    'en': f"✅ {get_text('land_success', user_id)}\nID: {area_id}",
                    'zh': f"✅ {get_text('land_success', user_id)}\nID: {area_id}",
                }
                bot.send_message(message.chat.id, success_texts.get(lang, success_texts['uz']))
                region_key = area_data.get('region') or land_states.get(user_id, {}).get('region') or 'angren_city'
                land_states.pop(user_id, None)
                # Saqlangandan so'ng foydalanuvchini aynan o'sha hudud menyusiga qaytaramiz
                try:
                    show_region_menu(message.chat.id, user_id, region_key)
                except Exception:
                    show_main_menu(message, user_id)
            else:
                bot.send_message(message.chat.id, "❌ Maydon qo'shishda xatolik!")
                land_states.pop(user_id, None)
        elif user_id in company_states and company_states[user_id]['step'] == 'upload_photo':
            company_data = company_states[user_id]['company_data']
            lang = get_user_lang(user_id)
            translations = company_states[user_id].get('translations', {})
            user_original_lang = company_states[user_id].get('user_original_lang', get_user_lang(user_id))

            # Asl tilga qaytarish
            user_data[user_id]['language'] = user_original_lang

            company_data['photo_path'] = None
            # Shahar va blokni ko'p tilli saqlash (JSON)
            company_data['city_district'] = collect_i18n_from_translations(translations, 'city_district',
                                                                           company_data.get('city_district', ''),
                                                                           company_states[user_id].get('original_lang',
                                                                                                       'uz'))
            company_data['block_name'] = collect_i18n_from_translations(translations, 'block_name',
                                                                        company_data.get('block_name', ''),
                                                                        company_states[user_id].get('original_lang',
                                                                                                    'uz'))
            company_id = add_company(company_data, translations)

            if company_id:
                success_texts = {
                    'uz': f"✅ {get_text('company_success', user_id)}\nID: {company_id}",
                    'ru': f"✅ {get_text('company_success', user_id)}\nID: {company_id}",
                    'en': f"✅ {get_text('company_success', user_id)}\nID: {company_id}",
                    'zh': f"✅ {get_text('company_success', user_id)}\nID: {company_id}"
                }
                bot.send_message(message.chat.id, success_texts.get(lang, success_texts['uz']))
                company_states.pop(user_id)
                show_main_menu(message, user_id)
            else:
                bot.send_message(message.chat.id, "❌ Korxona qo'shishda xatolik!")
                company_states.pop(user_id, None)
        else:
            bot.send_message(message.chat.id, get_text('select_menu', user_id))

    elif resolved_key == 'back_main':
        show_main_menu(message, user_id)

    else:
        bot.send_message(message.chat.id, get_text('select_menu', user_id))


# ==================== BOTNI ISHGA TUSHIRISH ====================
if __name__ == "__main__":
    # Yangilash va ishga tushirish
    update_database_schema()
    init_db()

    logger.info("Bot ishga tushdi...")
    ensure_ops_tables()
    run_bot()