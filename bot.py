import os
import re
import sqlite3
import logging
import asyncio
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import html
import hashlib
from html.parser import HTMLParser
from urllib.parse import urlparse

import httpx

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, ReplyKeyboardMarkup
from telegram.error import TelegramError, BadRequest, Forbidden
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)


# ==================================================
# 日志
# ==================================================
logging.basicConfig(level=os.environ.get('LOG_LEVEL', 'INFO').upper(), format='%(asctime)s | %(levelname)s | %(name)s | %(message)s')
logger = logging.getLogger('avgood_bot')

# ==================================================
# Bot Token
# ==================================================
BOT_TOKEN = os.environ["BOT_TOKEN"]


# ==================================================
# 管理员 Telegram ID
# ==================================================
ADMIN_ID = int(os.environ.get("ADMIN_ID", "9205520175"))

# ==================================================
# 客服群 ID
# ==================================================
SUPPORT_GROUP_ID = int(os.environ.get("SUPPORT_GROUP_ID", "-1004473160615"))
CUSTOMER_BOT_USERNAME = os.environ.get("CUSTOMER_BOT_USERNAME", "sheng0181bot").strip().lstrip("@")

def enabled(name, default=True):
    return os.environ.get(name, str(default)).strip().lower() == "true"

BASKETBALL_ENABLED = enabled("BASKETBALL_ENABLED", False)
ADS_ENABLED = enabled("ADS_ENABLED")
# Separate customer database when moving to a different forum; existing default remains intact.


# ==================================================
# 客服系统持久化数据库
# ==================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "bot_data.db" if SUPPORT_GROUP_ID == -1004473160615 else f"bot_data_{abs(SUPPORT_GROUP_ID)}.db"))

def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn

def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS customer_topics (
                customer_id INTEGER PRIMARY KEY,
                topic_id INTEGER NOT NULL UNIQUE
            )
        """)
        columns = conn.execute("PRAGMA table_info(customer_topics)").fetchall()
        if not any(column["name"] == "card_message_id" for column in columns):
            conn.execute("ALTER TABLE customer_topics ADD COLUMN card_message_id INTEGER")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS customer_agents (
                customer_id INTEGER PRIMARY KEY,
                agent_id INTEGER NOT NULL,
                agent_name TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS registered_groups (
                chat_id INTEGER PRIMARY KEY,
                chat_title TEXT NOT NULL,
                chat_type TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                registered_by INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS basketball_cache (
                cache_key TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS lottery_delivered (
                chat_id INTEGER NOT NULL,
                lottery_type TEXT NOT NULL,
                issue TEXT NOT NULL,
                PRIMARY KEY (chat_id, lottery_type, issue)
            )
        """)
        conn.commit()

def log_exception(action, exc, *, chat_id=None, user_id=None):
    logger.exception(
        "%s | chat_id=%s | user_id=%s | error=%s",
        action, chat_id, user_id, exc
    )


def save_registered_group(chat_id, chat_title, chat_type, registered_by):
    with db_connect() as conn:
        conn.execute("""
            INSERT INTO registered_groups(
                chat_id, chat_title, chat_type, enabled, registered_by
            )
            VALUES(?, ?, ?, 1, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                chat_title=excluded.chat_title,
                chat_type=excluded.chat_type,
                enabled=1,
                registered_by=excluded.registered_by,
                updated_at=CURRENT_TIMESTAMP
        """, (chat_id, chat_title or "未命名群组", chat_type, registered_by))
        conn.commit()


def get_registered_groups():
    with db_connect() as conn:
        return conn.execute("""
            SELECT chat_id, chat_title, chat_type
            FROM registered_groups
            WHERE enabled = 1
            ORDER BY chat_id
        """).fetchall()


def disable_registered_group(chat_id):
    with db_connect() as conn:
        conn.execute(
            "UPDATE registered_groups SET enabled=0, updated_at=CURRENT_TIMESTAMP WHERE chat_id=?",
            (chat_id,)
        )
        conn.commit()


def get_customer_topic(customer_id):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT topic_id FROM customer_topics WHERE customer_id = ?",
            (customer_id,)
        ).fetchone()
        return row["topic_id"] if row else None

def save_customer_topic(customer_id, topic_id):
    with db_connect() as conn:
        conn.execute("""
            INSERT INTO customer_topics(customer_id, topic_id)
            VALUES(?, ?)
            ON CONFLICT(customer_id) DO UPDATE SET topic_id=excluded.topic_id, card_message_id=NULL
        """, (customer_id, topic_id))
        conn.commit()

def get_customer_by_topic(topic_id):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT customer_id FROM customer_topics WHERE topic_id = ?",
            (topic_id,)
        ).fetchone()
        return row["customer_id"] if row else None

def get_customer_agent(customer_id):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT agent_id, agent_name FROM customer_agents WHERE customer_id = ?",
            (customer_id,)
        ).fetchone()
        if not row:
            return None, None
        return row["agent_id"], row["agent_name"]

def claim_customer(customer_id, user):
    with db_connect() as conn:
        conn.execute("""
            INSERT INTO customer_agents(customer_id, agent_id, agent_name)
            VALUES (?, ?, ?)
            ON CONFLICT(customer_id) DO NOTHING
        """, (customer_id, user.id, user.full_name))
        owner = conn.execute(
            "SELECT agent_id, agent_name FROM customer_agents WHERE customer_id=?",
            (customer_id,)
        ).fetchone()
    if owner["agent_id"] == user.id:
        return f"✅ 客服【{user.full_name}】已接入，可以回复客户。"
    return f"该客户已由【{owner['agent_name']}】接待。"


async def is_support_admin(bot, user):
    try:
        member = await bot.get_chat_member(SUPPORT_GROUP_ID, user.id)
        if member.status in ("administrator", "creator"):
            return True
    except TelegramError as exc:
        logger.warning("客服管理员身份查询失败：%s", exc)
    try:
        admins = await bot.get_chat_administrators(SUPPORT_GROUP_ID)
        return any(admin.user.id == user.id for admin in admins)
    except TelegramError as exc:
        logger.warning("客服群管理员名单查询失败：%s", exc)
        return False


def release_customer_agent_db(customer_id):
    with db_connect() as conn:
        conn.execute(
            "DELETE FROM customer_agents WHERE customer_id = ?",
            (customer_id,)
        )
        conn.commit()


def get_db_cache(cache_key: str):
    """从数据库账本里查缓存"""
    with db_connect() as conn:
        row = conn.execute(
            "SELECT data, updated_at FROM basketball_cache WHERE cache_key = ?",
            (cache_key,)
        ).fetchone()
        
        if not row:
            return None
        
        try:
            cached_at = datetime.fromisoformat(row["updated_at"])
            if cached_at.tzinfo is None:
                cached_at = cached_at.replace(tzinfo=timezone.utc)
            
            cache_age = (china_now() - cached_at).total_seconds()
            if cache_age < BASKETBALL_CACHE_TTL:
                return json.loads(row["data"])
        except Exception:
            pass
            
    return None

def set_db_cache(cache_key: str, data: list):
    """把数据保存到数据库账本里"""
    try:
        now_str = china_now().isoformat()
        data_str = json.dumps(data, ensure_ascii=False, default=str)
        with db_connect() as conn:
            conn.execute("""
                INSERT INTO basketball_cache(cache_key, data, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    data = excluded.data,
                    updated_at = excluded.updated_at
            """, (cache_key, data_str, now_str))
            conn.commit()
    except Exception as e:
        logger.error(f"写入篮球数据库缓存失败 | key={cache_key} | error={e}")

init_db()



# ==================================================
# 定时群发广告配置
# ==================================================
AD_TEXT = """🎉 盛优汇｜三重福利惊喜来袭！

🎁 新人首存豪礼
首存彩金、包赔福利二选一！

💎 每日互动赚T币
签到聊天积累T币，
兑换彩金、TG会员及精美礼品！

🏆 每月积分排行榜
活跃排名前30名均有奖励，
最高可领588元彩金！

✨ 每日互动有惊喜，月月冲榜赢福利！

📩 福利兑换及活动详情，请联系： @sheng0181bot
👑 盛优汇｜精彩不停，福利不断！"""

GROUP_ADS = {
    -1003074632804: {
        "text": AD_TEXT,
        "image": "ad1.png",
    },
    -1001450562025: {
        "text": AD_TEXT,
        "image": "ad2.png",
    },
    -1001336592970: {
        "text": AD_TEXT,
        "image": "ad3.png",
    },
}

ACTIVE_GROUPS = set(GROUP_ADS.keys())
# ============================================================
# 定时群发广告任务
# ============================================================
async def send_scheduled_ads(context: ContextTypes.DEFAULT_TYPE):
    print("🚨 【测试日志】定时广告任务被触发了！")
    
    default_ad = next(iter(GROUP_ADS.values()), None)
    if not default_ad:
        logger.warning("没有可用的默认广告配置，跳过本轮群发")
        return

    for row in get_registered_groups():
        chat_id = row["chat_id"]
        data = GROUP_ADS.get(chat_id, default_ad)
        ad_text = customer_text(data["text"])
        ad_image_name = data.get("image")

        sent_message = None  # 用于接收发送成功后的消息对象
        try:
            ad_image_path = os.path.join(BASE_DIR, ad_image_name) if ad_image_name else ""
            if ad_image_path and os.path.exists(ad_image_path):
                with open(ad_image_path, "rb") as photo:
                    # 💡 获取发出的图文消息对象
                    sent_message = await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=photo,
                        caption=ad_text,
                        reply_markup=get_inline_keyboard(),
                    )
            else:
                # 💡 获取发出的纯文字消息对象
                sent_message = await context.bot.send_message(
                    chat_id=chat_id,
                    text=ad_text,
                    reply_markup=get_inline_keyboard(),
                )
            
            logger.info("定时广告发送成功 | chat_id=%s | message_id=%s", chat_id, sent_message.message_id)

            # ⏰ 核心新增：注册一个 50 分钟（50 * 60 = 3000 秒）后执行的删除任务
            if context.job_queue and sent_message:
                context.job_queue.run_once(
                    delete_ad_callback,
                    when=3000,  # 3000秒 = 50分钟
                    data={
                        "chat_id": chat_id,
                        "message_id": sent_message.message_id
                    }
                )

        except Forbidden as e:
            logger.error("机器人已无权访问群组，自动停用 | chat_id=%s | %s", chat_id, e)
            disable_registered_group(chat_id)
        except BadRequest as e:
            logger.error("Telegram 拒绝广告消息 | chat_id=%s | %s", chat_id, e)
        except TelegramError as e:
            log_exception("定时广告发送失败", e, chat_id=chat_id)
        except Exception as e:
            log_exception("定时广告未知异常", e, chat_id=chat_id)

async def delete_ad_callback(context: ContextTypes.DEFAULT_TYPE):
    """到达 50 分钟后自动删除广告的任务"""
    job_data = context.job.data
    chat_id = job_data["chat_id"]
    message_id = job_data["message_id"]
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        logger.info("定时广告已满 50 分钟自动删除成功 | chat_id=%s | message_id=%s", chat_id, message_id)
    except Exception as e:
        # 如果消息已经被手动删除了，或者机器人权限不够，这里捕获异常，防止程序报错崩溃
        logger.warning("定时删除广告失败或已被删除 | chat_id=%s | message_id=%s", chat_id, message_id)

# ============================================================
# Telegram 菜单及按钮
# ============================================================
async def setup_bot_commands(application):
    await application.bot.set_my_commands([
        BotCommand("start", "🏠 开始使用"),
        BotCommand("register", "📝 注册平台"),
        BotCommand("newbie", "🎁 新人彩金"),
        BotCommand("checkin", "📅 签到彩金"),
        BotCommand("deposit", "💰 日存彩金"),
        BotCommand("invite", "👥 推荐好礼"),
        BotCommand("explore", "🗺 探索秘境"),
    ])

MAIN_REPLY_KEYBOARD = [
    ["📝 注册平台", "🎁 新人彩金"],
    ["📅 签到彩金", "💰 日存彩金"],
    ["👥 推荐好礼", "🗺 探索秘境"],
]

MAIN_REPLY_MARKUP = ReplyKeyboardMarkup(
    MAIN_REPLY_KEYBOARD,
    resize_keyboard=True,
    is_persistent=True,
)

def customer_text(text):
    return text.replace("@sheng0181bot", "@" + CUSTOMER_BOT_USERNAME)

def get_inline_keyboard():
    bot_username = CUSTOMER_BOT_USERNAME
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📝 注册平台", url=f"https://t.me/{bot_username}?start=register"),
            InlineKeyboardButton("🎁 新人彩金", url=f"https://t.me/{bot_username}?start=newbie")
        ],
        [
            InlineKeyboardButton("📅 签到彩金", url=f"https://t.me/{bot_username}?start=checkin"),
            InlineKeyboardButton("💰 日存彩金", url=f"https://t.me/{bot_username}?start=deposit")
        ],
        [
            InlineKeyboardButton("👥 推荐好礼", url=f"https://t.me/{bot_username}?start=invite"),
            InlineKeyboardButton("🗺 探索秘境", url=f"https://t.me/{bot_username}?start=explore")
        ]
    ])

def get_support_control_keyboard(customer_id, current_agent_name=None):
    if current_agent_name:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(f"🔒 已由 【{current_agent_name}】 接待", callback_data="none")],
            [InlineKeyboardButton("🔓 释放/转交客户", callback_data=f"release_agent_{customer_id}")]
        ])
    else:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("📥 点击接入接待", callback_data=f"take_agent_{customer_id}")]
        ])

def get_support_card_id(customer_id, thread_id):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT card_message_id FROM customer_topics WHERE customer_id=? AND topic_id=?",
            (customer_id, thread_id),
        ).fetchone()
    return row["card_message_id"] if row else None


def customer_keyboard(customer_id):
    owner, name = get_customer_agent(customer_id)
    return get_support_control_keyboard(customer_id, (name or str(owner)) if owner is not None else None)


async def send_support_panel(bot, thread_id, customer_id, notice=""):
    owner, name = get_customer_agent(customer_id)
    if owner is None:
        name = None
        status = "📥 等待客服接待。"
    else:
        name = name or str(owner)
        status = f"🔒 已由【{name}】接待。"
    keyboard = get_support_control_keyboard(customer_id, name)
    card_id = get_support_card_id(customer_id, thread_id)
    if card_id:
        try:
            await bot.edit_message_reply_markup(
                chat_id=SUPPORT_GROUP_ID, message_id=card_id, reply_markup=keyboard,
            )
        except TelegramError as exc:
            if "message is not modified" not in str(exc).lower():
                logger.info("更新客户名片按钮失败：%s", exc)
    await bot.send_message(
        chat_id=SUPPORT_GROUP_ID,
        message_thread_id=thread_id,
        text=(notice or status) + "\n客服操作：/take 接待 · /release 释放 · /panel 查看状态",
    )


async def ensure_customer_topic(context: ContextTypes.DEFAULT_TYPE, user):
    customer_id = user.id
    username = f"@{user.username}" if user.username else "未设置"
    topic_id = get_customer_topic(customer_id)
    if topic_id is None:
        try:
            topic = await context.bot.create_forum_topic(
                chat_id=SUPPORT_GROUP_ID, name=f"👤 {user.full_name}",
            )
            topic_id = topic.message_thread_id
            save_customer_topic(customer_id, topic_id)
        except Exception as exc:
            log_exception("创建客户话题失败", exc, chat_id=SUPPORT_GROUP_ID, user_id=customer_id)
            return None

    if get_support_card_id(customer_id, topic_id):
        return topic_id

    try:
        card_msg = await context.bot.send_message(
            chat_id=SUPPORT_GROUP_ID,
            message_thread_id=topic_id,
            text=(
                "👤 客户咨询名片\n\n"
                f"👤 姓名：{user.full_name}\n"
                f"🔹 用户名：{username}\n"
                f"🆔 Telegram ID：{user.id}\n\n"
                "📌 点击下方按钮，或单独发送 /take 接待。发送 /release 可释放客户。"
            ),
            reply_markup=customer_keyboard(customer_id)
        )
        with db_connect() as conn:
            conn.execute(
                "UPDATE customer_topics SET card_message_id=? WHERE customer_id=? AND topic_id=?",
                (card_msg.message_id, customer_id, topic_id),
            )
        try:
            await context.bot.pin_chat_message(
                chat_id=SUPPORT_GROUP_ID,
                message_id=card_msg.message_id
            )
        except Exception:
            pass
    except Exception as e:
        log_exception("发送客户名片失败", e, chat_id=SUPPORT_GROUP_ID, user_id=customer_id)

    return topic_id


async def notify_customer_action(context: ContextTypes.DEFAULT_TYPE, user, action_name):
    if not user or user.is_bot:
        return
    topic_id = await ensure_customer_topic(context, user)
    if topic_id:
        try:
            text = f"👆 客户点击了按钮：【 {action_name} 】"
            await context.bot.send_message(
                chat_id=SUPPORT_GROUP_ID,
                message_thread_id=topic_id,
                text=text,
            )
        except Exception as e:
            log_exception("同步客户按钮点击到群组失败", e, chat_id=SUPPORT_GROUP_ID, user_id=user.id)


async def send_feature_content(update_or_query, image_filename, text_content):
    text_content = customer_text(text_content)
    if hasattr(update_or_query, "message") and update_or_query.message:
        target_message = update_or_query.message
    else:
        target_message = update_or_query

    image_path = os.path.join(BASE_DIR, image_filename)

    if os.path.exists(image_path):
        with open(image_path, "rb") as photo:
            try:
                await target_message.reply_photo(
                    photo=photo,
                    caption=text_content,
                    reply_markup=get_inline_keyboard()
                )
                return
            except Exception:
                pass
    
    await target_message.reply_text(
        text=text_content,
        reply_markup=get_inline_keyboard()
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat
    args = context.args  

    if chat.type == "private":
        message = update.effective_message
        command = ""
        if message and message.text:
            command = message.text.split()[0].split("@")[0].lstrip("/")
        param = args[0] if args else command
        button_mapping = {
            "register": ("📝 注册平台", "register.png", (
            "👑 优客体育｜新人专属福利 🎉\n"
            "🎁 福利已上线，注册即可参与精彩活动！\n"
            "💰 首存彩金加码\n"
            "🧧 专属包赔活动\n"
            "⚽️ 热门赛事推荐\n"
            "🎯 竞猜互动奖励\n"
            "🎁 神秘隐藏福利\n"
            "━━━━━━━━━━━━━━\n"
            "🌐 优客体育官方网站\n"
            "🔗 https://kt0jn0b8.vip\n"
            "\n"    
            "🌐 备用官方网站1\n"    
            "🔗 https://uk511.vip\n"
            "\n"
            "🌐 备用官方网站2\n"    
            "🔗 https://uk533.vip\n"
            "\n"  
            "注册完成联系： @sheng0181bot 领取专区新人红包"
        )),
            "newbie": ("🎁 新人彩金", "newbie.png", (
            "👑 优客体育｜新用户专属福利来袭！🎉\n"
            "🔥 新人豪礼上线，首存彩金惊喜加码！\n"
            "🎁 新人专享 · 双重福利任选\n"
            "💰 首存送彩金，最高赠送 888元\n"
            "🛡 专属包赔福利，更多活动权益等你解锁\n"
            "⚽️ 足球、篮球、电竞，精彩赛事不断！\n"
            "✨ 新用户专属福利，精彩不容错过！"
        )),
            "checkin": ("📅 签到彩金", "checkin.png", (
            "👑 盛优汇｜每日签到福利 🎉\n"
            "⚽️ 精彩赛事不停歇，每日签到享好礼！\n"
            "🎁 签到奖励 · 惊喜不断\n"
            "💰 每日签到可领 8元\n"
            "🎊 连续签到7天，奖励 38元\n"
            "🏆 连续签到15天，奖励 88元\n"
            "💎 连续签到30天，奖励高达 288元\n"
            "✨ 坚持签到，解锁更多专属福利！"
        )),
            "deposit": ("💰 日存彩金", "deposit.png", (
            "🎉 日存福利已开启，天天存，天天领！\n"
            "每日充值即可享受专属福利，金额越高，惊喜越多！\n"
            "安全可靠，到账迅速，福利天天都有，精彩赛事不断！\n"
            "选择盛优汇，让每一笔存款都更有价值！"
        )),
            "invite": ("👥 推荐好礼", "invite.png", (
            "👑 盛优汇｜邀请好友专属福利 🎉\n"
            "🎁 好友同行，双重福利二选一！\n"
            "🤝 邀请好友加入，解锁专属推荐奖励！\n"
            "💰 好友首存 · 专属彩金\n"
            "🔥 好友首存满200元，即有机会领取58元彩金！\n"
            "💎 奖励随首存档位提升，最高可达588元！\n"
            "🛡 专属包赔 · 福利加码\n"
            "🎯 包赔福利最高可达1200元！"
        )),
            "explore": ("🗺 探索秘境", "explore.png", (
            "👑 盛优汇｜神秘福利即将开启！🎉\n"
            "🔒 福利秘境暂未开放，敬请期待！\n"
            "🎁 神秘惊喜正在筹备中\n"
            "✨ 全新福利活动，精彩即将揭晓\n"
            "⚽️ 热门赛事不断，更多精彩值得期待！"
        )),
        }
        if param in button_mapping:
            name, img, text = button_mapping[param]
            await notify_customer_action(context, user, name)
            await send_feature_content(update, img, text)
            return

        welcome_text = (
            "👋 欢迎来到盛优汇体育平台！\n"
            "\n"
            "🔥 请直接在对话框发送消息咨询，或点击下方按钮选择您需要体验的服务"
        )
    
        start_image = os.path.join(BASE_DIR, "start.png")
        if os.path.exists(start_image):
            with open(start_image, "rb") as photo:
                await update.message.reply_photo(
                    photo=photo,
                    caption=welcome_text,
                    reply_markup=get_inline_keyboard()
                )
        else:
            await update.message.reply_text(
                text=welcome_text,
                reply_markup=get_inline_keyboard()
            )
    
        if chat.type == "private":
            await update.message.reply_text(
                "👇 您也可以直接使用下方固定键盘：",
                reply_markup=MAIN_REPLY_MARKUP
            )


async def groupid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message
    chat = update.effective_chat

    if not user or not message or user.id != ADMIN_ID:
        if message:
            await message.reply_text("❌ 你没有权限使用 /groupid。")
        return

    if not chat or chat.type not in ("group", "supergroup"):
        await message.reply_text("❌ /groupid 只能在群组或超级群组中使用。")
        return

    try:
        bot_member = await context.bot.get_chat_member(
            chat_id=chat.id,
            user_id=context.bot.id
        )
        if bot_member.status not in ("administrator", "creator"):
            await message.reply_text("❌ 机器人必须是本群管理员，才能登记并发送定时广告。")
            return

        save_registered_group(
            chat_id=chat.id,
            chat_title=chat.title or "未命名群组",
            chat_type=chat.type,
            registered_by=user.id,
        )
        ACTIVE_GROUPS.add(chat.id)

        await message.reply_text(
            "✅ 群组登记成功！\n\n"
            f"📌 群组名称：{chat.title or '未命名'}\n"
            f"🆔 Chat ID：{chat.id}\n"
            f"📂 类型：{chat.type}\n\n"
            "⏰ 已加入每小时定时广告任务。"
        )
    except TelegramError as e:
        log_exception("群组登记失败", e, chat_id=chat.id, user_id=user.id)
        await message.reply_text("❌ 群组登记失败，请确认机器人是群管理员并重试。")


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await update.message.reply_text(
        f"👤 你的 Telegram 信息\n\n"
        f"姓名：{user.full_name}\n"
        f"用户名：@{user.username if user.username else '未设置'}\n"
        f"Telegram ID：{user.id}"
    )


async def admin_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("❌ 你没有管理员权限。")
        return

    await update.message.reply_text(
        "👑 管理员权限验证成功！\n\n"
        "你现在是这个机器人的管理员。"
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    data = query.data

    if data.startswith("take_agent_") or data.startswith("release_agent_"):
        if not query.message or query.message.chat.id != SUPPORT_GROUP_ID:
            await query.answer("请在客服群的客户话题里操作。", show_alert=True)
            return
        if not await is_support_admin(context.bot, user):
            await query.answer("未能确认客服群管理员身份。", show_alert=True)
            return

        action, _, customer = data.split("_")
        customer_id = int(customer)
        if get_customer_by_topic(query.message.message_thread_id) != customer_id:
            await query.answer("请在对应客户的当前话题操作。", show_alert=True)
            return

        thread_id = query.message.message_thread_id
        card_id = get_support_card_id(customer_id, thread_id)
        if card_id and query.message.message_id != card_id:
            await query.answer("请使用客户名片上的接待按钮。", show_alert=True)
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except TelegramError as exc:
                logger.info("移除旧消息按钮失败：%s", exc)
            return

        if action == "take":
            notice = claim_customer(customer_id, user)
        else:
            release_customer_agent_db(customer_id)
            notice = "🔓 该客户已被释放。"
        await query.answer(notice, show_alert=True)
        await send_support_panel(context.bot, thread_id, customer_id, notice)
        return

    if data == "none":
        await query.answer("ℹ️ 此客户已有管理员正在接待中", show_alert=True)
        return

    button_mapping = {
        "register": ("📝 注册平台", "register.png", (
        "👑 优客体育｜新人专属福利 🎉\n"
        "🎁 福利已上线，注册即可参与精彩活动！\n"
        "💰 首存彩金加码\n"
        "🧧 专属包赔活动\n"
        "⚽️ 热门赛事推荐\n"
        "🎯 竞猜互动奖励\n"
        "🎁 神秘隐藏福利\n"
        "━━━━━━━━━━━━━━\n"
        "🌐 优客体育官方网站\n"
        "🔗 https://kt0jn0b8.vip\n"
        "\n"    
        "🌐 备用官方网站1\n"    
        "🔗 https://uk511.vip\n"
        "\n"
        "🌐 备用官方网站2\n"    
        "🔗 https://uk533.vip\n"
        "\n"  
        "注册完成联系： @sheng0181bot 领取专区新人红包"
    )),
        "newbie": ("🎁 新人彩金", "newbie.png", (
        "👑 优客体育｜新用户专属福利来袭！🎉\n"
        "🔥 新人豪礼上线，首存彩金惊喜加码！\n"
        "🎁 新人专享 · 双重福利任选\n"
        "💰 首存送彩金，最高赠送 888元\n"
        "🛡 专属包赔福利，更多活动权益等你解锁\n"
        "⚽️ 足球、篮球、电竞，精彩赛事不断！\n"
        "✨ 新用户专属福利，精彩不容错过！"
    )),
        "checkin": ("📅 签到彩金", "checkin.png", (
        "👑 盛优汇｜每日签到福利 🎉\n"
        "⚽️ 精彩赛事不停歇，每日签到享好礼！\n"
        "🎁 签到奖励 · 惊喜不断\n"
        "💰 每日签到可领 8元\n"
        "🎊 连续签到7天，奖励 38元\n"
        "🏆 连续签到15天，奖励 88元\n"
        "💎 连续签到30天，奖励高达 288元\n"
        "✨ 坚持签到，解锁更多专属福利！"
    )),
        "deposit": ("💰 日存彩金", "deposit.png", (
        "🎉 日存福利已开启，天天存，天天领！\n"
        "每日充值即可享受专属福利，金额越高，惊喜越多！\n"
        "安全可靠，到账迅速，福利天天都有，精彩赛事不断！\n"
        "选择盛优汇，让每一笔存款都更有价值！"
    )),
        "invite": ("👥 推荐好礼", "invite.png", (
        "👑 盛优汇｜邀请好友专属福利 🎉\n"
        "🎁 好友同行，双重福利二选一！\n"
        "🤝 邀请好友加入，解锁专属推荐奖励！\n"
        "💰 好友首存 · 专属彩金\n"
        "🔥 好友首存满200元，即有机会领取58元彩金！\n"
        "💎 奖励随首存档位提升，最高可达588元！\n"
        "🛡 专属包赔 · 福利加码\n"
        "🎯 包赔福利最高可达1200元！"
    )),
        "explore": ("🗺 探索秘境", "explore.png", (
        "👑 盛优汇｜神秘福利即将开启！🎉\n"
        "🔒 福利秘境暂未开放，敬请期待！\n"
        "🎁 神秘惊喜正在筹备中\n"
        "✨ 全新福利活动，精彩即将揭晓\n"
        "⚽️ 热门赛事不断，更多精彩值得期待！"
    )),
    }

    if data in button_mapping:
        name, img, text = button_mapping[data]
        await notify_customer_action(context, user, name)
        bot_username = CUSTOMER_BOT_USERNAME
        text = customer_text(text)
        
        try:
            image_path = os.path.join(BASE_DIR, img)
            if os.path.exists(image_path):
                with open(image_path, "rb") as photo:
                    await context.bot.send_photo(
                        chat_id=user.id,
                        photo=photo,
                        caption=text,
                        reply_markup=get_inline_keyboard()
                    )
            else:
                await context.bot.send_message(
                    chat_id=user.id,
                    text=text,
                    reply_markup=get_inline_keyboard()
                )
            await query.answer("✅ 已成功私发给您，请注意查收！", show_alert=True)
        except (Forbidden, TelegramError):
            await query.answer(
                f"❌ 发送失败！请先点击 @{bot_username} 给机器人发送一条消息，然后再来群里点按钮。",
                show_alert=True
            )

async def handle_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user

    if not message or not user or user.is_bot:
        return

    if update.effective_chat.type in ["group", "supergroup"]:
        ACTIVE_GROUPS.add(update.effective_chat.id)
        return

    if update.effective_chat.type != "private":
        return

    # 1. 检查用户点击的是不是底部固定菜单按钮的文本
    text_to_feature = {
        "📝 注册平台": ("📝 注册平台", "register.png", (
        "👑 优客体育｜新人专属福利 🎉\n"
        "🎁 福利已上线，注册即可参与精彩活动！\n"
        "💰 首存彩金加码\n"
        "🧧 专属包赔活动\n"
        "⚽️ 热门赛事推荐\n"
        "🎯 竞猜互动奖励\n"
        "🎁 神秘隐藏福利\n"
        "━━━━━━━━━━━━━━\n"
        "🌐 优客体育官方网站\n"
        "🔗 https://kt0jn0b8.vip\n"
        "\n"
        "🌐 备用官方网站1\n"
        "🔗 https://uk511.vip\n"
        "\n"
        "🌐 备用官方网站2\n"
        "🔗 https://uk533.vip\n"
        "\n"
        "注册完成联系： @sheng0181bot 领取专区新人红包"
    )),
        "🎁 新人彩金": ("🎁 新人彩金", "newbie.png", (
        "👑 优客体育｜新用户专属福利来袭！🎉\n"
        "🔥 新人豪礼上线，首存彩金惊喜加码！\n"
        "🎁 新人专享 · 双重福利任选\n"
        "💰 首存送彩金，最高赠送 888元\n"
        "🛡 专属包赔福利，更多活动权益等你解锁\n"
        "⚽️ 足球、篮球、电竞，精彩赛事不断！\n"
        "✨ 新用户专属福利，精彩不容错过！"
    )),
        "📅 签到彩金": ("📅 签到彩金", "checkin.png", (
        "👑 盛优汇｜每日签到福利 🎉\n"
        "⚽️ 精彩赛事不停歇，每日签到享好礼！\n"
        "🎁 签到奖励 · 惊喜不断\n"
        "💰 每日签到可领 8元\n"
        "🎊 连续签到7天，奖励 38元\n"
        "🏆 连续签到15天，奖励 88元\n"
        "💎 连续签到30天，奖励高达 288元\n"
        "✨ 坚持签到，解锁更多专属福利！"
    )),
        "💰 日存彩金": ("💰 日存彩金", "deposit.png", (
        "🎉 日存福利已开启，天天存，天天领！\n"
        "每日充值即可享受专属福利，金额越高，惊喜越多！\n"
        "安全可靠，到账迅速，福利天天都有，精彩赛事不断！\n"
        "选择盛优汇，让每一笔存款都更有价值！"
    )),
        "👥 推荐好礼": ("👥 推荐好礼", "invite.png", (
        "👑 盛优汇｜邀请好友专属福利 🎉\n"
        "🎁 好友同行，双重福利二选一！\n"
        "🤝 邀请好友加入，解锁专属推荐奖励！\n"
        "💰 好友首存 · 专属彩金\n"
        "🔥 好友首存满200元，即有机会领取58元彩金！\n"
        "💎 奖励随首存档位提升，最高可达588元！\n"
        "🛡 专属包赔 · 福利加码\n"
        "🎯 包赔福利最高可达1200元！"
    )),
        "🗺 探索秘境": ("🗺 探索秘境", "explore.png", (
        "👑 盛优汇｜神秘福利即将开启！🎉\n"
        "🔒 福利秘境暂未开放，敬请期待！\n"
        "🎁 神秘惊喜正在筹备中\n"
        "✨ 全新福利活动，精彩即将揭晓\n"
        "⚽️ 热门赛事不断，更多精彩值得期待！"
    )),
    }

    if message.text in text_to_feature:
        name, img, text = text_to_feature[message.text]
        await notify_customer_action(context, user, name)
        await send_feature_content(update, img, text)
        return

    # 2. 如果不是菜单按钮，则是普通咨询，转发给客服群
    topic_id = await ensure_customer_topic(context, user)
    if not topic_id:
        return

    try:
        await context.bot.copy_message(
            chat_id=SUPPORT_GROUP_ID,
            from_chat_id=user.id,
            message_id=message.message_id,
            message_thread_id=topic_id,
        )
    except Exception as e:
        # 如果报错是因为话题找不到（被手动删了）
        if "Message thread not found" in str(e):
            # 从数据库中删掉这个失效的旧话题记录
            with db_connect() as conn:
                conn.execute("DELETE FROM customer_topics WHERE customer_id = ?", (user.id,))
                conn.commit()
            
            # 重新获取/创建一个新话题并发送
            new_topic_id = await ensure_customer_topic(context, user)
            if new_topic_id:
                try:
                    await context.bot.copy_message(
                        chat_id=SUPPORT_GROUP_ID,
                        from_chat_id=user.id,
                        message_id=message.message_id,
                        message_thread_id=new_topic_id,
                    )
                    return
                except Exception as inner_e:
                    log_exception("重试转发客户消息失败", inner_e, chat_id=SUPPORT_GROUP_ID, user_id=user.id)
        else:
            log_exception("转发客户消息失败", e, chat_id=SUPPORT_GROUP_ID, user_id=user.id)


async def delete_notification_callback(context: ContextTypes.DEFAULT_TYPE):
    job_data = context.job.data
    try:
        await context.bot.delete_message(chat_id=job_data["chat_id"], message_id=job_data["message_id"])
    except Exception:
        pass


async def support_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if not message or not user or not chat or chat.id != SUPPORT_GROUP_ID:
        return

    thread_id = message.message_thread_id
    if not thread_id:
        return

    customer_id = get_customer_by_topic(thread_id)
    if customer_id is None:
        return

    if message.sender_chat:
        await message.reply_text("请切换到个人账号发言。开启匿名管理的客服，请先关闭“保持匿名”再操作。")
        return
    if not await is_support_admin(context.bot, user):
        await message.reply_text("未能确认你的客服群管理员身份，请核对本群管理员名单后重试。")
        return
    command = message.text.strip().split()[0].split("@")[0].lower()
    notice = ""
    if command in ("/take", "接待客户"):
        notice = claim_customer(customer_id, user)
    elif command in ("/release", "释放客户"):
        release_customer_agent_db(customer_id)
        notice = "🔓 该客户已被释放。"
    await send_support_panel(context.bot, thread_id, customer_id, notice)


async def admin_reply_customer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if not message or not user or not chat or chat.id != SUPPORT_GROUP_ID:
        return

    thread_id = message.message_thread_id
    if not thread_id:
        return

    customer_id = get_customer_by_topic(thread_id)
    if customer_id is None:
        return

    if message.sender_chat:
        if message.sender_chat.id == chat.id:
            await message.reply_text("匿名发言无法确认是哪位客服，消息未转发。请切换到个人身份后重发。")
        return
    if not await is_support_admin(context.bot, user):
        await message.reply_text("消息未转发：未能确认你的客服群管理员身份，请核对管理员名单后重试。")
        return

    assigned_agent, assigned_agent_name = get_customer_agent(customer_id)

    if assigned_agent is None:
        await chat.send_message(
            "这条回复尚未发给客户。请点击客户名片上的接待按钮，或单独发送 /take，接入后请重发刚才的回复。",
            message_thread_id=thread_id,
        )
        return

    # 2. 如果已被其他管理员接单，而当前说话的人不是接单人 -> 拦截并提示
    if assigned_agent != user.id:
        try:
            await message.delete()  # 删掉越权发送的消息
        except Exception:
            pass
            
        try:
            sent_err = await chat.send_message(
                f"⚠️ 提示：当前客户正由【{assigned_agent_name}】接待中，如需强行接单或转交请点击释放按钮或发送 /release。",
                message_thread_id=thread_id
            )
            if context.job_queue:
                context.job_queue.run_once(delete_notification_callback, when=10, data={"chat_id": chat.id, "message_id": sent_err.message_id})
        except Exception:
            pass
        return

    try:
        await context.bot.copy_message(
            chat_id=customer_id,
            from_chat_id=SUPPORT_GROUP_ID,
            message_id=message.message_id,
        )
    except TelegramError as exc:
        log_exception("客服回复发送失败", exc, chat_id=customer_id, user_id=user.id)
        await message.reply_text("发送未获确认，请核实客户是否收到，并确认客户仍可接收机器人消息。")
        return
    sent_msg = await chat.send_message("✅ 已发送给客户。", message_thread_id=thread_id)
    if context.job_queue:
        context.job_queue.run_once(delete_notification_callback, when=10, data={"chat_id": chat.id, "message_id": sent_msg.message_id})


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"AvGood Bot is running!")

    def log_message(self, format, *args):
        pass

def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()

# ==================================================
# 超全球队中英文对照字典（含 NBA、欧洲欧冠豪门、国际国家队）
# ==================================================
TEAM_NAME_ZH = {
    # --- 常见测试与东南亚队伍 ---
    "Binan Tatak Gel": "比南塔塔克",
    "San Juan Knights": "圣胡安骑士",
    "Nhatrang Dolphins": "芽庄海豚",
    "Da Nang Dragons": "岘港龙",

    # --- NBA 东部联盟 (15支) ---
    "Boston Celtics": "波士顿凯尔特人",
    "Brooklyn Nets": "布鲁克林篮网",
    "New York Knicks": "纽约尼克斯",
    "Philadelphia 76ers": "费城76人",
    "Toronto Raptors": "多伦多猛龙",
    "Chicago Bulls": "芝加哥公牛",
    "Cleveland Cavaliers": "克利夫兰骑士",
    "Detroit Pistons": "底特律活塞",
    "Indiana Pacers": "印第安纳步行者",
    "Milwaukee Bucks": "密尔沃基雄鹿",
    "Atlanta Hawks": "亚特兰大老鹰",
    "Charlotte Hornets": "夏洛特黄蜂",
    "Miami Heat": "迈阿密热火",
    "Orlando Magic": "奥兰多魔术",
    "Washington Wizards": "华盛顿奇才",

    # --- NBA 西部联盟 (15支) ---
    "Denver Nuggets": "丹佛掘金",
    "Minnesota Timberwolves": "明尼苏达森林狼",
    "Oklahoma City Thunder": "俄克拉荷马城雷霆",
    "Portland Trail Blazers": "波特兰开拓者",
    "Utah Jazz": "犹他爵士",
    "Golden State Warriors": "金州勇士",
    "Los Angeles Clippers": "洛杉矶快船",
    "Los Angeles Lakers": "洛杉矶湖人",
    "Phoenix Suns": "菲尼克斯太阳",
    "Sacramento Kings": "萨克拉门托国王",
    "Dallas Mavericks": "达拉斯独行侠",
    "Houston Rockets": "休斯顿火箭",
    "Memphis Grizzlies": "孟菲斯灰熊",
    "New Orleans Pelicans": "新奥尔良鹈鹕",
    "San Antonio Spurs": "圣安东尼奥马刺",

    # --- 欧洲篮球联赛 (EuroLeague 常见豪门) ---
    "Real Madrid": "皇家马德里",
    "FC Barcelona": "巴塞罗那",
    "Anadolu Efes": "安纳托利亚艾菲斯",
    "Anadolu Efes Istanbul": "伊斯坦布尔艾菲斯",
    "Fenerbahce": "费内巴切",
    "Fenerbahce Beko Istanbul": "费内巴切",
    "Olympiacos": "奥林匹亚科斯",
    "Olympiacos Piraeus": "奥林匹亚科斯",
    "Panathinaikos": "帕纳辛纳科斯",
    "Panathinaikos AKTOR Athens": "帕纳辛纳科斯",
    "Monaco": "摩纳哥",
    "AS Monaco": "摩纳哥",
    "FC Bayern Munich": "拜仁慕尼黑",
    "Armani Olimpia Milan": "米兰阿玛尼",
    "Virtus Bologna": "博洛尼亚维图斯",
    "Crvena Zvezda": "贝尔格莱德红星",
    "Crvena Zvezda Meridianbet Belgrade": "贝尔格莱德红星",
    "Partizan": "贝尔格莱德游击",
    "Partizan Mozzart Bet Belgrade": "贝尔格莱德游击",
    "Maccabi Tel Aviv": "特拉维夫马卡比",
    "Baskonia": "巴斯克尼亚",
    "Kosner Baskonia Vitoria-Gasteiz": "巴斯克尼亚",
    "Zalgiris Kaunas": "考纳斯扎尔吉里斯",
    "ALBA Berlin": "柏林阿尔巴",
    "Paris Basketball": "巴黎篮球",

    # --- 常见国家队 ---
    "China": "中国",
    "USA": "美国",
    "Spain": "西班牙",
    "France": "法国",
    "Serbia": "塞尔维亚",
    "Australia": "澳大利亚",
    "Canada": "加拿大",
    "Germany": "德国",
    "Turkey": "土耳其",
    "Czech Republic": "捷克",
    "Greece": "希腊",
    "Italy": "意大利",
    "Lithuania": "立陶宛",
    "Argentina": "阿根廷",
    "Brazil": "巴西",
    "Japan": "日本",
    "South Korea": "韩国",
    "Philippines": "菲律宾",
}

def translate_team(english_name):
    if not english_name:
        return "未知球队"
    return TEAM_NAME_ZH.get(english_name.strip(), english_name)

# ============================================================
# 篮球赛事配置与抓取
# ============================================================
BASKETBALL_API_URL = "https://v1.basketball.api-sports.io"
BASKETBALL_API_KEY = os.environ.get("BASKETBALL_API_KEY", "").strip()
CHINA_TZ = ZoneInfo("Asia/Shanghai")

BASKETBALL_TOP_N = 2
BASKETBALL_HTTP_TIMEOUT = 15.0
BASKETBALL_MIN_RECENT_GAMES = 3
BASKETBALL_CACHE_TTL = 6 * 60 * 60

BASKETBALL_TEAM_CACHE = {}
BASKETBALL_H2H_CACHE = {}

BASKETBALL_FINISHED_STATUSES = {
    "FT", "AOT", "CANC", "ABD", "AWD", "WO", "POST", "PST", "LIVE", "Q1",
    "Q2", "Q3", "Q4", "OT", "HT", "INT", "BT", "SUSP"
}

def china_now():
    return datetime.now(CHINA_TZ)

def parse_api_datetime(value):
    if not value:
        return None
    raw = str(value).strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(CHINA_TZ)

def normalize_game_status(game):
    status = game.get("status") or {}
    return str(status.get("short") or status.get("long") or "").upper().strip()

def is_future_game(game, now=None):
    now = now or china_now()
    game_dt = parse_api_datetime(game.get("date"))
    if not game_dt:
        return False
    status = normalize_game_status(game)
    if status in BASKETBALL_FINISHED_STATUSES:
        return False
    return game_dt > now

def get_team_info(game, side):
    teams = game.get("teams") or {}
    team = teams.get(side) or {}
    return team.get("id"), team.get("name") or "未知球队"

async def basketball_api_get(client, endpoint, params):
    if not BASKETBALL_API_KEY:
        raise RuntimeError("未配置 BASKETBALL_API_KEY 环境变量")
    url = f"{BASKETBALL_API_URL}{endpoint}"
    headers = {"x-apisports-key": BASKETBALL_API_KEY}
    response = await client.get(url, headers=headers, params=params)
    if response.status_code == 429:
        raise RuntimeError("篮球 API 请求过于频繁（429）")
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError("篮球 API 返回内容不是有效 JSON") from exc
    errors = payload.get("errors")
    if errors:
        raise RuntimeError(f"篮球 API 返回错误：{errors}")
    return payload.get("response") or []

async def fetch_today_games(client):
    now_date = china_now()
    today = now_date.date().isoformat()
    # 获取当前的年份作为赛季，例如 "2026"
    current_season = str(now_date.year)
    
    # 加上 season 参数，满足 api-sports.io 接口的要求
    games = await basketball_api_get(client, "/games", {
        "date": today,
        "season": current_season
    })
    
    now = china_now()
    selected = []
    seen = set()

    for game in games:
        game_id = game.get("id")
        home_id, home_name = get_team_info(game, "home")
        away_id, away_name = get_team_info(game, "away")

        if not home_id or not away_id:
            continue
        if not is_future_game(game, now):
            continue

        key = game_id or (home_id, away_id, game.get("date"))
        if key in seen:
            continue
        seen.add(key)

        game["_home_id"] = home_id
        game["_away_id"] = away_id
        game["_home_name"] = home_name
        game["_away_name"] = away_name
        game["_china_datetime"] = parse_api_datetime(game.get("date"))
        selected.append(game)

    selected.sort(key=lambda item: item["_china_datetime"])
    return selected

def extract_game_result(game, team_id):
    teams = game.get("teams") or {}
    scores = game.get("scores") or {}
    home = teams.get("home") or {}
    away = teams.get("away") or {}
    home_score = (scores.get("home") or {}).get("total")
    away_score = (scores.get("away") or {}).get("total")

    if home_score is None or away_score is None:
        return None
    try:
        home_score = float(home_score)
        away_score = float(away_score)
    except (TypeError, ValueError):
        return None

    if team_id == home.get("id"):
        points_for, points_against = home_score, away_score
    elif team_id == away.get("id"):
        points_for, points_against = away_score, home_score
    else:
        return None

    result = "W" if points_for > points_against else ("L" if points_for < points_against else "D")
    return {
        "result": result,
        "points_for": points_for,
        "points_against": points_against,
        "home_id": home.get("id"),
        "away_id": away.get("id"),
    }

async def fetch_team_recent_games(client, team_id):
    cache_key = f"team_recent_{team_id}"
    cached_data = get_db_cache(cache_key)
    if cached_data:
        for item in cached_data:
            if isinstance(item.get("date"), str):
                item["date"] = datetime.fromisoformat(item["date"])
        return cached_data

    try:
        games = await basketball_api_get(client, "/games", {"team": team_id})
    except Exception as exc:
        logger.warning("获取球队近期比赛失败 | team_id=%s | %s", team_id, exc)
        return []

    completed = []
    now = china_now()
    for game in games:
        game_dt = parse_api_datetime(game.get("date"))
        if not game_dt or game_dt >= now:
            continue
        result = extract_game_result(game, team_id)
        if not result:
            continue
        result["date"] = game_dt
        completed.append(result)

    completed.sort(key=lambda item: item["date"], reverse=True)
    completed = completed[:5]
    set_db_cache(cache_key, completed)
    return completed

async def fetch_head_to_head(client, home_id, away_id):
    cache_key = tuple(sorted((home_id, away_id)))
    db_key = f"h2h_{home_id}_{away_id}"
    cached_data = get_db_cache(db_key)
    if cached_data:
        for item in cached_data:
            if isinstance(item.get("date"), str):
                item["date"] = datetime.fromisoformat(item["date"])
        return cached_data

    try:
        games = await basketball_api_get(client, "/games", {"h2h": f"{home_id}-{away_id}"})
    except Exception as exc:
        logger.warning("获取 H2H 失败 | home=%s | away=%s | %s", home_id, away_id, exc)
        return []

    completed = []
    now = china_now()
    for game in games:
        game_dt = parse_api_datetime(game.get("date"))
        if not game_dt or game_dt >= now:
            continue
        home = (game.get("teams") or {}).get("home") or {}
        scores = game.get("scores") or {}
        home_score = (scores.get("home") or {}).get("total")
        away_score = (scores.get("away") or {}).get("total")
        if home_score is None or away_score is None:
            continue
        try:
            home_score, away_score = float(home_score), float(away_score)
        except (TypeError, ValueError):
            continue
        if home_score == away_score:
            continue
        winner = home.get("id") if home_score > away_score else away.get("id")
        completed.append({"date": game_dt, "winner": winner})

    completed.sort(key=lambda item: item["date"], reverse=True)
    completed = completed[:5]
    set_db_cache(db_key, completed)
    return completed

def summarize_recent(games):
    if not games:
        return {"wins": 0, "losses": 0, "win_rate": 0.0, "avg_points": 0.0, "avg_allowed": 0.0}
    wins = sum(1 for item in games if item["result"] == "W")
    total = len(games)
    avg_points = sum(item["points_for"] for item in games) / total
    avg_allowed = sum(item["points_against"] for item in games) / total
    return {
        "wins": wins,
        "losses": total - wins,
        "win_rate": wins / total * 100,
        "avg_points": avg_points,
        "avg_allowed": avg_allowed,
    }

def home_away_summary(games, team_id, want_home):
    filtered = [item for item in games if (item.get("home_id") == team_id) == want_home]
    return summarize_recent(filtered[:5])

def calculate_recommendation(home, away, home_recent, away_recent, h2h):
    home_sum = summarize_recent(home_recent)
    away_sum = summarize_recent(away_recent)
    home_score, away_score = 0.0, 0.0

    home_score += home_sum["win_rate"] * 0.45
    away_score += away_sum["win_rate"] * 0.45

    max_points = max(home_sum["avg_points"], away_sum["avg_points"], 1.0)
    home_score += home_sum["avg_points"] / max_points * 100 * 0.35
    away_score += away_sum["avg_points"] / max_points * 100 * 0.35

    home_ha = home_away_summary(home_recent, home["id"], True)
    away_ha = home_away_summary(away_recent, away["id"], False)
    home_score += home_ha["win_rate"] * 0.10
    away_score += away_ha["win_rate"] * 0.10

    if h2h:
        home_h2h_wins = sum(1 for item in h2h if item["winner"] == home["id"])
        away_h2h_wins = sum(1 for item in h2h if item["winner"] == away["id"])
        total_h2h = home_h2h_wins + away_h2h_wins
        if total_h2h:
            home_score += home_h2h_wins / total_h2h * 100 * 0.10
            away_score += away_h2h_wins / total_h2h * 100 * 0.10

    if home_score >= away_score:
        return home["name"], home_score, away_score
    return away["name"], home_score, away_score

def format_percent(value):
    return f"{value:.0f}"

def format_points(value):
    return f"{value:.1f}"

async def analyze_game(client, game):
    home_id, away_id = game["_home_id"], game["_away_id"]
    home = {"id": home_id, "name": translate_team(game["_home_name"])}
    away = {"id": away_id, "name": translate_team(game["_away_name"])}

    home_recent, away_recent, h2h = await asyncio.gather(
        fetch_team_recent_games(client, home_id),
        fetch_team_recent_games(client, away_id),
        fetch_head_to_head(client, home_id, away_id)
    )

    if len(home_recent) < BASKETBALL_MIN_RECENT_GAMES or len(away_recent) < BASKETBALL_MIN_RECENT_GAMES:
        return None

    recommendation, home_score, away_score = calculate_recommendation(home, away, home_recent, away_recent, h2h)
    if not recommendation:
        return None

    home_summary = summarize_recent(home_recent)
    away_summary = summarize_recent(away_recent)
    home_ha = home_away_summary(home_recent, home["id"], True)
    away_ha = home_away_summary(away_recent, away["id"], False)

    return {
        "time": game["_china_datetime"].strftime("%H:%M"),
        "home": home["name"],
        "away": away["name"],
        "recommendation": recommendation,
        "home_recent_count": len(home_recent),
        "away_recent_count": len(away_recent),
        "home_wins": home_summary["wins"],
        "home_losses": home_summary["losses"],
        "away_wins": away_summary["wins"],
        "away_losses": away_summary["losses"],
        "home_win_rate": home_summary["win_rate"],
        "away_win_rate": away_summary["win_rate"],
        "home_avg_points": home_summary["avg_points"],
        "away_avg_points": away_summary["avg_points"],
        "home_ha_win_rate": home_ha["win_rate"],
        "away_ha_win_rate": away_ha["win_rate"],
        "h2h_count": len(h2h),
        "home_score": home_score,
        "away_score": away_score,
    }

def format_basketball_message(analyses):
    if not analyses:
        return "🏀 今日篮球赛事精选\n\n暂无符合数据条件赛事。"

    blocks = ["🏀 今日篮球赛事精选"]
    for item in analyses[:BASKETBALL_TOP_N]:
        home_form = f"{item['home_wins']}胜{item['home_losses']}负"
        away_form = f"{item['away_wins']}胜{item['away_losses']}负"

        if item["home_avg_points"] > item["away_avg_points"]:
            attack_text = f"{item['home']}场均得分 {format_points(item['home_avg_points'])}，进攻略占优势。"
        elif item["away_avg_points"] > item["home_avg_points"]:
            attack_text = f"{item['away']}场均得分 {format_points(item['away_avg_points'])}，进攻略占优势。"
        else:
            attack_text = "双方场均得分接近，进攻差距较小。"

        blocks.append(
            f"⏰ 比赛时间：{item['time']}\n"
            f"🔹 比赛队伍：{item['home']} vs {item['away']}\n"
            f"🎯 球队推荐：{item['recommendation']}\n"
            f"📊 近况参考：\n"
            f"🔥 {item['home']}：近{item['home_recent_count']}场 {home_form}，胜率 {format_percent(item['home_win_rate'])}%\n"
            f"🔥 {item['away']}：近{item['away_recent_count']}场 {away_form}，胜率 {format_percent(item['away_win_rate'])}%\n"
            f"🔥 进攻表现：{attack_text}\n"
            "💡 综合参考：近期战绩、进攻表现为主，主客场与交手为辅。\n"
            "⚠️ 以上为赛事数据参考，不代表比赛结果。"
        )
    return "\n\n".join(blocks)

async def test_basketball_manual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id != ADMIN_ID:
        await update.message.reply_text("❌ 你没有权限执行此操作。")
        return

    await update.message.reply_text("🔄 正在手动获取篮球赛事并生成测试消息，请稍候...")
    if not BASKETBALL_API_KEY:
        await update.message.reply_text("❌ 错误：未配置 BASKETBALL_API_KEY 环境变量。")
        return

    try:
        async with httpx.AsyncClient(timeout=BASKETBALL_HTTP_TIMEOUT) as client:
            games = await fetch_today_games(client)
            if not games:
                message_text = "🏀 今日篮球赛事数据分析\n\n今日暂无符合条件的未开赛篮球比赛。"
            else:
                games = games[:3]
                tasks = [analyze_game(client, game) for game in games]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                analyses = [res for res in results if isinstance(res, dict)]
                message_text = format_basketball_message(analyses)

        await update.message.reply_text(text=message_text, reply_markup=get_inline_keyboard())
    except Exception as exc:
        logger.exception("手动触发篮球测试异常：%s", exc)
        await update.message.reply_text(f"❌ 测试发送失败，发生异常：{exc}")


# ============================================================
# 时间段精准控制逻辑
# ============================================================
def is_allowed_time():
    """判断当前时间是否在发送窗口：08:00 以及 14:00 到次日 04:00 的每 2 小时"""
    now = china_now()
    hour = now.hour
    minute = now.minute
    allowed_hours = [8, 14, 16, 18, 20, 22, 0]
    return hour in allowed_hours and 0 <= minute <= 5

async def basketball_scheduler_task(context: ContextTypes.DEFAULT_TYPE):
    """每小时被唤醒一次，检查时间是否符合，符合则执行"""
    if is_allowed_time():
        logger.info("达到预定发送时间，开始执行篮球推荐任务...")
        await send_basketball_recommendations(context)
    else:
        logger.info("当前时间不在发送窗口，跳过篮球推荐任务。")


async def send_basketball_recommendations(context: ContextTypes.DEFAULT_TYPE):
    if not BASKETBALL_API_KEY:
        logger.error("篮球任务未执行：缺少 BASKETBALL_API_KEY 环境变量")
        return

    try:
        async with httpx.AsyncClient(timeout=BASKETBALL_HTTP_TIMEOUT) as client:
            games = await fetch_today_games(client)

            if not games:
                message_text = "🏀 今日篮球赛事数据分析\n\n今日暂无符合条件的未开赛篮球比赛。"
            else:
                games = games[:3]
                tasks = [analyze_game(client, game) for game in games]
                results = await asyncio.gather(*tasks, return_exceptions=True)

                analyses = [res for res in results if isinstance(res, dict)]
                message_text = format_basketball_message(analyses)

        for row in get_registered_groups():
            chat_id = row["chat_id"]
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=message_text,
                    reply_markup=get_inline_keyboard(),
                )
                logger.info("篮球赛事数据分析发送成功 | chat_id=%s", chat_id)
            except Forbidden:
                disable_registered_group(chat_id)
            except TelegramError as exc:
                log_exception("篮球赛事数据分析发送失败", exc, chat_id=chat_id)
            except Exception as exc:
                log_exception("篮球赛事数据分析未知异常", exc, chat_id=chat_id)

    except Exception as exc:
        logger.exception("篮球赛事任务异常：%s", exc)



# ==================================================
# 港澳六合彩：结构化数据解析、逐群去重及管理员诊断
# ==================================================
LOTTERY_SPECS = (
    ("hk", "香港六合彩", "HK_LOTTERY_ENABLED", "HK_LOTTERY_PRIMARY_URL", "https://info.cld.hkjc.com/graphql/base/", "HK_LOTTERY_SECONDARY_URL", "https://www.lotobao.com/tools/loto/hk/mark6", "HK_LOTTERY_POSTER"),
    ("new_macau", "新澳门六合彩", "NEW_MACAU_LOTTERY_ENABLED", "NEW_MACAU_PRIMARY_URL", "https://api3.marksix6.net/lottery_api.php?type=newMacau", "NEW_MACAU_SECONDARY_URL", "", "NEW_MACAU_LOTTERY_POSTER"),
    ("old_macau", "老澳门六合彩", "OLD_MACAU_LOTTERY_ENABLED", "OLD_MACAU_PRIMARY_URL", "https://www.lotobao.com/tools/loto/mo/old_mark6", "OLD_MACAU_SECONDARY_URL", "https://api3.marksix6.net/lottery_api.php?type=oldMacau", "OLD_MACAU_LOTTERY_POSTER"),
)
LOTTERY_CHECK_START_HOUR = int(os.environ.get("LOTTERY_CHECK_START_HOUR", "20"))
LOTTERY_CHECK_START_MINUTE = int(os.environ.get("LOTTERY_CHECK_START_MINUTE", "0"))
LOTTERY_CHECK_END_HOUR = int(os.environ.get("LOTTERY_CHECK_END_HOUR", "1"))
LOTTERY_CHECK_END_MINUTE = int(os.environ.get("LOTTERY_CHECK_END_MINUTE", "30"))

def lottery_window_open(now):
    minute = now.hour * 60 + now.minute
    start = LOTTERY_CHECK_START_HOUR * 60 + LOTTERY_CHECK_START_MINUTE
    end = LOTTERY_CHECK_END_HOUR * 60 + LOTTERY_CHECK_END_MINUTE
    return start <= minute <= end if start <= end else minute >= start or minute <= end

# Calendar dates are Gregorian dates of Lunar New Year (HKO calendar).
# Use lunar year, not Gregorian Jan 1, when assigning the zodiac to ball 01.
LOTTERY_LUNAR_NEW_YEAR = {
    2025: (1, 29), 2026: (2, 17), 2027: (2, 6),
    2028: (1, 26), 2029: (2, 13), 2030: (2, 3),
}
LOTTERY_ANIMALS = ("鼠", "牛", "虎", "兔", "龙", "蛇", "马", "羊", "猴", "鸡", "狗", "猪")
LOTTERY_ANIMAL_EMOJI = ("🐭", "🐮", "🐯", "🐰", "🐲", "🐍", "🐴", "🐑", "🐵", "🐔", "🐶", "🐷")
LOTTERY_RED = {1, 2, 7, 8, 12, 13, 18, 19, 23, 24, 29, 30, 34, 35, 40, 45, 46}
LOTTERY_BLUE = {3, 4, 9, 10, 14, 15, 20, 25, 26, 31, 36, 37, 41, 42, 47, 48}
LOTTERY_GREEN = {5, 6, 11, 16, 17, 21, 22, 27, 28, 32, 33, 38, 39, 43, 44, 49}

def parse_lottery_draw_date(value):
    if value is None or isinstance(value, bool):
        return None
    value = str(value).strip()
    try:
        if re.fullmatch(r"\d{8}", value):
            return datetime.strptime(value, "%Y%m%d").date()
        if re.fullmatch(r"\d{10}|\d{13}", value):
            timestamp = int(value) / (1000 if len(value) == 13 else 1)
            return datetime.fromtimestamp(timestamp, ZoneInfo("Asia/Shanghai")).date()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}[+-]\d{2}:\d{2}", value):
            return date.fromisoformat(value[:10])
        normalized = value.replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-")
        try:
            dt = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone(ZoneInfo("Asia/Shanghai"))
            return dt.date()
        except ValueError:
            match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?", normalized)
            if match:
                return date(*(int(part) for part in match.groups()))
    except (OverflowError, OSError, ValueError):
        return None
    return None

def lottery_zodiac(number, draw_date):
    boundary = LOTTERY_LUNAR_NEW_YEAR.get(draw_date.year)
    if not boundary:
        return "❔", "待核实"
    lunar_year = draw_date.year - int((draw_date.month, draw_date.day) < boundary)
    index = ((lunar_year - 2020) - (number - 1)) % 12
    return LOTTERY_ANIMAL_EMOJI[index], LOTTERY_ANIMALS[index]

def lottery_wave(number):
    if number in LOTTERY_RED:
        return "🔴", "红波"
    if number in LOTTERY_BLUE:
        return "🔵", "蓝波"
    if number in LOTTERY_GREEN:
        return "🟢", "绿波"
    raise ValueError("特码不在01—49范围")

# Official HKJC result-query protocol. Keep TLS certificate verification enabled.
HKJC_RESULT_ENDPOINT = "https://info.cld.hkjc.com/graphql/base/"
HKJC_RESULT_QUERY = """query marksixResult($lastNDraw: Int, $startDate: String, $endDate: String, $drawType: LotteryDrawType) {
  lotteryDraws(lastNDraw: $lastNDraw, startDate: $startDate, endDate: $endDate, drawType: $drawType) {
    ...lotteryDrawsFragment
  }
}

fragment lotteryDrawsFragment on LotteryDraw {
  id
  year
  no
  openDate
  closeDate
  drawDate
  status
  snowballCode
  snowballName_en
  snowballName_ch
  lotteryPool {
    sell
    status
    totalInvestment
    jackpot
    unitBet
    estimatedPrize
    derivedFirstPrizeDiv
    lotteryPrizes {
      type
      winningUnit
      dividend
    }
  }
  drawResult {
    drawnNo
    xDrawnNo
  }
}"""
HKJC_LEGACY_URL = "https://api3.marksix6.net/lottery_api.php?type=hk"
LOTTERY_WEB_HK = "https://www.lotobao.com/tools/loto/hk/mark6"
LOTTERY_WEB_OLD = "https://www.lotobao.com/tools/loto/mo/old_mark6"
LOTTERY_LEGACY_OLD = "https://api3.marksix6.net/lottery_api.php?type=oldMacau"
LOTTERY_WEB_OLD_ALT = "https://lotobao.com/loto/mo/old_mark6"
LOTTERY_WEB_HOMEHK = "https://homehk.org/marksix"

def lottery_target_date(now):
    """Use the evening's draw date throughout the overnight polling window."""
    start = LOTTERY_CHECK_START_HOUR * 60 + LOTTERY_CHECK_START_MINUTE
    end = LOTTERY_CHECK_END_HOUR * 60 + LOTTERY_CHECK_END_MINUTE
    minute = now.hour * 60 + now.minute
    return now.date() - timedelta(days=1) if start > end and minute <= end else now.date()

def lottery_canonical_issue(issue, draw_date):
    if not draw_date or issue is None:
        return None
    raw = str(issue).strip()
    long = re.fullmatch(r"(20\d{2})\s*[-/]?\s*(\d{3})", raw)
    short = re.fullmatch(r"(\d{2})\s*[-/]\s*(\d{1,3})", raw)
    if long:
        year, period = (int(n) for n in long.groups())
    elif short:
        yy, period = (int(n) for n in short.groups())
        year = draw_date.year // 100 * 100 + yy
    elif re.fullmatch(r"\d{1,3}", raw):
        year, period = draw_date.year, int(raw)
    else:
        return None
    return f"{year:04d}{period:03d}" if year == draw_date.year and 1 <= period <= 366 else None

def lottery_balls(value):
    if value is None:
        return []
    parts = value if isinstance(value, (list, tuple)) else re.split(r"[,，+＋|\s]+", str(value).strip())
    if not parts or not all(re.fullmatch(r"\d{1,2}", str(x).strip()) for x in parts):
        return []
    return [int(x) for x in parts]

def lottery_valid_record(issue, nums, draw_date):
    if len(nums) != 7 or len(set(nums)) != 7 or not all(1 <= n <= 49 for n in nums):
        return None
    canonical = lottery_canonical_issue(issue, draw_date)
    if canonical is None:
        return None
    return canonical, tuple(nums), draw_date

def lottery_record_key(record):
    return record[0], tuple(sorted(record[1][:6])), record[1][6]

def lottery_latest_record(records):
    """Select the most recent dated record; fail closed on contradictory copies."""
    if not records:
        return None
    newest = max(record[2] for record in records)
    recent = [record for record in records if record[2] == newest]
    if len({lottery_record_key(record) for record in recent}) != 1:
        return None
    return recent[0]

def parse_lottery_json(payload):
    """Only select complete, dated result records, not arbitrary page numbers."""
    def nodes(value):
        if isinstance(value, dict):
            yield value
            for child in value.values():
                yield from nodes(child)
        elif isinstance(value, list):
            for child in value:
                yield from nodes(child)
    def first(node, keys):
        return next((node[k] for k in keys if k in node and node[k] is not None), None)
    records = []
    for node in nodes(payload):
        issue = first(node, ("draw_number", "issue", "period", "expect", "issueNo", "drawNo", "draw_no"))
        raw = first(node, ("numbers", "main_numbers", "openCode", "open_code", "opencode", "result", "lotteryNumbers"))
        extra = first(node, ("special", "special_number", "tema", "specialNumber"))
        if issue is None or raw is None:
            continue
        nums = lottery_balls(raw)
        if len(nums) == 6 and extra is not None:
            nums += lottery_balls(extra)
        draw_date = None
        for key in ("draw_date", "drawDate", "draw_time", "drawTime", "open_date", "openDate", "open_time", "openTime", "opentime", "lotteryDate", "lotteryTime", "date"):
            draw_date = parse_lottery_draw_date(node.get(key))
            if draw_date is not None:
                break
        record = lottery_valid_record(issue, nums, draw_date)
        if record:
            records.append(record)
    return lottery_latest_record(records)

def parse_hkjc_result(payload):
    if not isinstance(payload, dict) or payload.get("errors"):
        return None
    data = payload.get("data")
    draws = data.get("lotteryDraws") if isinstance(data, dict) else None
    records = []
    for draw in draws if isinstance(draws, list) else []:
        if not isinstance(draw, dict):
            continue
        result = draw.get("drawResult")
        if not isinstance(result, dict) or not result.get("drawnNo") or result.get("xDrawnNo") is None:
            continue
        draw_date = parse_lottery_draw_date(draw.get("drawDate"))
        try:
            year = int(draw["year"])
            if draw_date and 0 <= year < 100 and year == draw_date.year % 100:
                year = draw_date.year
            issue = f"{year:04d}{int(draw['no']):03d}"
        except (KeyError, TypeError, ValueError):
            continue
        nums = lottery_balls(result["drawnNo"]) + lottery_balls(result["xDrawnNo"])
        record = lottery_valid_record(issue, nums, draw_date)
        if record:
            records.append(record)
    return lottery_latest_record(records)

class LotteryVisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template", "noscript"):
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(data.strip())

def parse_lotobao_result(html_body, kind):
    """Only read the named lottery's labelled latest result section."""
    if kind not in ("hk", "old_macau"):
        return None
    parser = LotteryVisibleText()
    parser.feed(html_body)
    text = re.sub(r"\s+", " ", " ".join(parser.parts))
    title_pattern = (r"港彩\s*[-–—]\s*六合彩" if kind == "hk"
                     else r"澳彩\s*[-–—]\s*老澳[門门]六合彩")
    title = re.search(title_pattern, text)
    if not title:
        return None
    section = text[title.end():]
    heading = re.search(r"今期[開开]彩[結结]果\s*[-–—:：]\s*(\d{2,4})\s*/\s*(\d{1,3})\s*期\s*[（(]\s*(\d{4}-\d{1,2}-\d{1,2})\s*[）)]", section)
    if not heading:
        return None
    yy, period, stamp = heading.groups()
    draw_date = parse_lottery_draw_date(stamp)
    # Restrict to the result directly below the labelled date; never scrape an unlabelled sequence.
    tail = section[heading.end():heading.end()+420]
    older_heading = re.search(r"\d{1,2}月\d{1,2}日|今期[開开]彩[結结]果", tail)
    if older_heading:
        tail = tail[:older_heading.start()]
    balls_pattern = r"(?<!\d)" + r"\s+".join([r"(\d{1,2})"] * 6) + r"\s*[＋+]\s*(\d{1,2})(?!\d)"
    records = []
    for match in re.finditer(balls_pattern, tail):
        record = lottery_valid_record(f"{yy}/{period.zfill(3)}", [int(x) for x in match.groups()], draw_date)
        if record:
            records.append(record)
        if len(records) == 2:
            break
    return lottery_latest_record(records)

def parse_homehk_result(html_body):
    parser = LotteryVisibleText()
    parser.feed(html_body)
    text = re.sub(r"\s+", " ", " ".join(parser.parts))
    heading = re.search(r"最近收錄的攪珠結果\s*第\s*(\d{2})\s*/\s*(\d{1,3})\s*期\s*(\d{4}年\d{1,2}月\d{1,2}日)", text)
    if not heading:
        return None
    yy, period, stamp = heading.groups()
    tail = text[heading.end():heading.end()+180]
    nums = re.match(r"\s*" + r"\s+".join([r"(\d{1,2})"] * 6) + r"\s*特[別别][號号][碼码]?\s*(\d{1,2})(?!\d)", tail)
    if not nums:
        return None
    return lottery_valid_record(f"{yy}/{period}", [int(x) for x in nums.groups()], parse_lottery_draw_date(stamp))

async def fetch_hkjc_source(client, url):
    query = os.environ.get("HKJC_GRAPHQL_QUERY", HKJC_RESULT_QUERY)
    target = lottery_target_date(china_now())
    variables = {"drawType": "All", "startDate": (target-timedelta(days=10)).strftime("%Y%m%d"), "endDate": target.strftime("%Y%m%d")}
    body = {"operationName": "marksixResult", "variables": variables, "query": query,
            "extensions": {"persistedQuery": {"version": 1, "sha256Hash": hashlib.sha256(query.encode("utf-8")).hexdigest()}}}
    try:
        response = await client.post(url, json=body, headers={"Origin": "https://bet.hkjc.com", "Accept": "application/json"}, follow_redirects=False)
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and payload.get("errors"):
            return None, "官方GraphQL未返回结果（查询可能受限）"
        result = parse_hkjc_result(payload)
        return result, "解析成功" if result else "未取得有效开奖记录"
    except (httpx.HTTPError, ValueError, TypeError) as error:
        return None, f"获取或解析失败（{type(error).__name__}）"

async def fetch_lottery_source(client, url, kind):
    if not url:
        return None, "未配置"
    try:
        host = (urlparse(url).hostname or "").lower()
        if kind == "hk" and host == "info.cld.hkjc.com":
            return await fetch_hkjc_source(client, url)
        response = await client.get(url, follow_redirects=True)
        response.raise_for_status()
        if host in ("lotobao.com", "www.lotobao.com"):
            final_host = (urlparse(str(response.url)).hostname or "").lower()
            if final_host not in ("lotobao.com", "www.lotobao.com"):
                return None, "备用网页跳转到其他站点"
            result = parse_lotobao_result(response.text, kind)
        elif kind == "hk" and host in ("homehk.org", "www.homehk.org"):
            final_host = (urlparse(str(response.url)).hostname or "").lower()
            if final_host not in ("homehk.org", "www.homehk.org"):
                return None, "备用网页跳转到其他站点"
            result = parse_homehk_result(response.text)
        else:
            result = parse_lottery_json(response.json())
        return result, "解析成功" if result else "未取得有效日期、期号和7个号码"
    except (httpx.HTTPError, ValueError, TypeError) as error:
        return None, f"获取或解析失败（{type(error).__name__}）"

def lottery_freshness(kind, record, target):
    if record is None:
        return "无有效开奖"
    issue, _, draw_date = record
    if draw_date != target:
        return f"旧记录 {issue}期（{draw_date}）" if draw_date < target else f"未来记录 {issue}期（{draw_date}）"
    if kind in ("new_macau", "old_macau") and int(issue[-3:]) != draw_date.timetuple().tm_yday:
        return f"期号与开奖日期不匹配 {issue}期（{draw_date}）"
    return None

async def load_lottery(client, spec, target=None):
    kind, _, _, primary_key, primary_default, secondary_key, secondary_default, _ = spec
    target = target or lottery_target_date(china_now())
    primary = os.environ.get(primary_key, primary_default).strip()
    secondary = os.environ.get(secondary_key, secondary_default).strip()
    # Upgrade the previous default HKJC HTML link to its structured API.
    if kind == "hk" and (urlparse(primary).hostname or "").lower() == "bet.hkjc.com":
        primary = HKJC_RESULT_ENDPOINT
    candidates = [("主源", primary), ("备用", secondary)]
    if kind == "hk":
        candidates.extend([("网页备用", LOTTERY_WEB_HK), ("另一结果网页", LOTTERY_WEB_HOMEHK), ("旧接口", HKJC_LEGACY_URL)])
    if kind == "old_macau":
        candidates.extend([("网页备用", LOTTERY_WEB_OLD), ("备用网页路径", LOTTERY_WEB_OLD_ALT), ("旧接口", LOTTERY_LEGACY_OLD)])
    sources = []
    seen = set()
    for label, url in candidates:
        if url and url not in seen:
            sources.append((label, url))
            seen.add(url)
    outcomes = await asyncio.gather(*(fetch_lottery_source(client, url, kind) for _, url in sources))
    current = []
    status = [f"目标开奖日：{target}"]
    for (label, url), (record, message) in zip(sources, outcomes):
        problem = lottery_freshness(kind, record, target)
        status.append(f"{label}（{urlparse(url).hostname}）：{problem if record and problem else message if problem else '当期有效'}")
        if not problem:
            current.append((label, record, (urlparse(url).hostname or "").lower().removeprefix("www.")))
    if not current:
        return None, "；".join(status) + "；等待当期开奖，不发布旧数据"
    if len({lottery_record_key(record) for _, record, _ in current}) != 1:
        return None, "；".join(status) + "；当期多个来源不一致，停止发布"
    label, record, _ = current[0]
    independent = {host for _, _, host in current}
    return record, "；".join(status) + f"；采用{label}" + ("（多个来源当期一致）" if len(independent)>1 else "（仅一个当期来源）")

def lottery_text(name, result, now=None):
    issue, nums, source_date = result
    now = now or china_now()
    today = now.date()
    # A date must be supplied by the result record, not fabricated from a period number.
    valid_source_date = source_date is not None and source_date <= today
    shown_date = source_date if valid_source_date else today
    weekday = "一二三四五六日"[shown_date.weekday()]
    date_text = f"{shown_date.year}年{shown_date.month}月{shown_date.day}日（星期{weekday}）"
    if not valid_source_date:
        date_text = "推送日期：" + date_text
    flag = "🇭🇰" if name == "香港六合彩" else "🇲🇴"
    period = str(issue)
    original_year = None
    m = re.fullmatch(r"(20\d{2})[-/]?(\d{3})", period)
    if m:
        original_year, period = int(m.group(1)), m.group(2)
    elif re.fullmatch(r"\d{1,3}", period):
        period = period.zfill(3)
    period_text = f"第{html.escape(period)}期"
    if original_year is not None and (not valid_source_date or original_year != shown_date.year) and original_year != shown_date.year:
        period_text += f"（{original_year}年）"
    special = nums[6]
    animal_icon, animal = lottery_zodiac(special, shown_date)
    animal_note = "" if valid_source_date or animal == "待核实" else "（按推送日期参考）"
    color_icon, color = lottery_wave(special)
    parity = "单" if special % 2 else "双"
    size = "大" if special >= 25 else "小"
    numbers = "".join(f"【{n:02d}】" for n in nums[:6])
    return (
        f"📅 {date_text}\n\n"
        f"━━━━━━━━━━━━━━\n\n"
        f"{flag} <b>{html.escape(name)}｜{period_text}</b>\n\n"
        f"🔢 {numbers}\n\n"
        f"🎯 <b>特别号码：【{special:02d}】</b>\n"
        f"{animal_icon} 生肖：{animal}{animal_note}\n"
        f"{color_icon} 波色：{color}｜单双：{parity}｜大小：{size}"
    )

def pending_lottery_groups(kind, issue):
    with db_connect() as conn:
        return conn.execute("""
            SELECT g.chat_id FROM registered_groups g WHERE g.enabled = 1
            AND NOT EXISTS (SELECT 1 FROM lottery_delivered d WHERE d.chat_id=g.chat_id AND d.lottery_type=? AND d.issue=?)
        """, (kind, issue)).fetchall()

async def lottery_scheduler_task(context):
    now = china_now()
    groups = get_registered_groups()
    if not lottery_window_open(now) or not groups:
        return
    target = lottery_target_date(now)
    async with httpx.AsyncClient(timeout=20.0, headers={"User-Agent": "Mozilla/5.0"}) as client:
        for spec in LOTTERY_SPECS:
            kind, name, flag, *_, poster_key = spec
            if not enabled(flag):
                continue
            result, status = await load_lottery(client, spec, target)
            if result is None:
                logger.warning("%s开奖未发布：%s", name, status)
                continue
            issue = result[0]
            text = lottery_text(name, result)
            poster = os.environ.get(poster_key, "").strip()
            pending = pending_lottery_groups(kind, issue)
            if not pending:
                logger.info("%s开奖 %s期（%s）已经推送，无需重复", name, issue, target)
            for row in pending:
                chat_id = row["chat_id"]
                try:
                    if poster:
                        try:
                            await context.bot.send_photo(chat_id=chat_id, photo=poster, caption=text, parse_mode="HTML")
                        except TelegramError:
                            await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
                    else:
                        await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
                    with db_connect() as conn:
                        conn.execute("INSERT OR IGNORE INTO lottery_delivered VALUES (?,?,?)", (chat_id, kind, issue))
                        conn.commit()
                    logger.info("%s开奖推送成功 | %s期 | %s | chat_id=%s", name, issue, target, chat_id)
                except TelegramError as error:
                    logger.warning("%s开奖推送失败：chat=%s %s", name, chat_id, error)

async def test_lottery(update, context):
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        await update.effective_message.reply_text("❌ 你没有管理员权限。")
        return
    lines = ["🎱 彩票数据源检测（不群发，只接受当前开奖日）"]
    async with httpx.AsyncClient(timeout=20.0, headers={"User-Agent": "Mozilla/5.0"}) as client:
        for spec in LOTTERY_SPECS:
            _, name, flag, *_ = spec
            if not enabled(flag):
                lines.append(f"{name}：已关闭")
                continue
            result, status = await load_lottery(client, spec)
            lines.append(f"{name}：{'✅ ' + result[0] + '期' if result else '⏳ 无当前开奖日有效数据'}\n{status}")
    await update.effective_message.reply_text("\n\n".join(lines))

async def preview_lottery(update, context):
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        await update.effective_message.reply_text("❌ 你没有管理员权限。")
        return
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("请在私聊中使用 /previewlottery。")
        return
    await update.effective_message.reply_text("🎱 开奖模板预览（仅私聊，不群发、不写入开奖记录）")
    async with httpx.AsyncClient(timeout=20.0, headers={"User-Agent": "Mozilla/5.0"}) as client:
        for spec in LOTTERY_SPECS:
            _, name, flag, *_ = spec
            if not enabled(flag):
                continue
            result, status = await load_lottery(client, spec)
            if result is None:
                await update.effective_message.reply_text(f"{name}：等待当期开奖或接口更新（不发布旧记录）\n{status}")
                continue
            await update.effective_message.reply_text(lottery_text(name, result), parse_mode="HTML")

# ==================================================
# 主程序
# ==================================================
def main():
    init_db()

    app = (
        Application
        .builder()
        .token(BOT_TOKEN)
        .post_init(setup_bot_commands)
        .build()
    )

    if app.job_queue:
        if ADS_ENABLED:
            app.job_queue.run_repeating(send_scheduled_ads, interval=3600, first=3600, name="scheduled_ads")
        if BASKETBALL_ENABLED:
            app.job_queue.run_repeating(basketball_scheduler_task, interval=3600, first=30, name="basketball")
        if any(enabled(spec[2]) for spec in LOTTERY_SPECS):
            app.job_queue.run_repeating(lottery_scheduler_task, interval=300, first=15, name="lottery", job_kwargs={"max_instances": 1, "coalesce": True})

    logger.info("功能开关：广告=%s 篮球=%s 香港=%s 新澳门=%s 老澳门=%s", ADS_ENABLED, BASKETBALL_ENABLED, *(enabled(spec[2]) for spec in LOTTERY_SPECS))

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("myid", myid))
    app.add_handler(CommandHandler("admin", admin_test))
    app.add_handler(CommandHandler("groupid", groupid))
    if BASKETBALL_ENABLED:
        app.add_handler(CommandHandler("test_basketball", test_basketball_manual))
    app.add_handler(CommandHandler("testlottery", test_lottery))
    app.add_handler(CommandHandler("previewlottery", preview_lottery))
    app.add_handler(CommandHandler(["take", "release", "panel"], support_command))

    app.add_handler(CommandHandler("register", start))
    app.add_handler(CommandHandler("newbie", start))
    app.add_handler(CommandHandler("checkin", start))
    app.add_handler(CommandHandler("deposit", start))
    app.add_handler(CommandHandler("invite", start))
    app.add_handler(CommandHandler("explore", start))
    
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, handle_private_message))
    support_chat = filters.Chat(SUPPORT_GROUP_ID)
    app.add_handler(MessageHandler(support_chat & filters.Regex(r"^\s*(接待客户|释放客户|接待面板)\s*$"), support_command))
    app.add_handler(MessageHandler(support_chat & ~filters.COMMAND & ~filters.StatusUpdate.ALL, admin_reply_customer))

    print("🤖 AvGood Bot 已启动...")

    import threading
    threading.Thread(target=start_health_server, daemon=True).start()

    app.run_polling(
        poll_interval=1,
        timeout=30,
        bootstrap_retries=-1,
        drop_pending_updates=False
    )

if __name__ == "__main__":
    main()
