import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    Update,
)
from telegram.error import NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

# ==========================================
#               CONFIGURATION
# ==========================================
BOT_TOKEN = "9270268795:AAEFWE7kmgzpgqTI6Gn-EzqzeraEQ1sJNSk"
SECOND_CHANNEL_ID = -1005793294021  # সেকেন্ড চ্যানেলের Chat ID
ALLOWED_USER_ID = 8325962934  # আপনার Telegram User ID

# সেকেন্ড চ্যানেলের পাবলিক ইউজারনেম থাকলে দিন (যেমন "my_second_channel"), প্রাইভেট হলে None রাখুন
SECOND_CHANNEL_USERNAME: Optional[str] = None

# Python Telethon Userbot দিয়ে অটো-কন্টিনিউ করতে চাইলে True করুন (এর জন্য Telethon সেশন লাগবে)
ENABLE_USERBOT_AUTO_CONTINUE = False
API_ID = 36604100
API_HASH = "444eabc9027eb33fa50ea3df561481a1"
USER_SESSION_NAME = "auto_continue_session"

# লিংক (যেমন Google Drive বা অন্য লিংক) রাখতে চাইলে False রাখুন
STRIP_URLS = False
STRIP_USERNAMES = False

# ডিসক্লেইমার যা প্রতিটি ক্যাপশন/টেক্সটের শেষে যুক্ত হবে
FOOTER_DISCLAIMER = "\n\n📚 Educational purpose only."

# যেসব শব্দ থাকলে অটো হাইড (mask) হবে (case-insensitive)
MASK_WORDS = [
    "violence", "kill", "murder", "blood", "gore", "fight", "attack",
    "weapon", "gun", "bomb", "abuse", "nsfw", "18+", "leak",
    "copyright", "dmca", "piracy", "crack", "hack", "exploit", "malware",
]

# যেসব শব্দ থাকলে পোস্ট একেবারেই ব্লক হবে (সেকেন্ড চ্যানেলে যাবে না)
HARD_BLOCK_WORDS = [
    "csam", "suicide", "self-harm", "terrorism",
]

MIN_DELAY_SEC = 2.0
MAX_RETRIES = 6
RETRY_BASE_DELAY_SEC = 3.0
MEDIA_GROUP_COLLECT_DELAY_SEC = 0.8

LOG_FILE = "posts_log.jsonl"
STATE_FILE = "session_state.json"

# ==========================================
#             LOGGING & GLOBALS
# ==========================================
logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

post_queue: asyncio.Queue = asyncio.Queue()
pending_groups: Dict[str, Dict] = {}
pending_groups_lock = asyncio.Lock()

last_post_time = 0.0
last_successful_post_link: Optional[str] = None
awaiting_continue_prompt: bool = False
active_source_chat_id: Optional[int] = None
active_source_last_msg_id: Optional[int] = None
auto_continue_enabled: bool = False


# ==========================================
#             HELPER FUNCTIONS
# ==========================================
def build_channel_post_link(chat_id: int, message_id: int, username: Optional[str] = None) -> str:
    if username:
        return f"https://t.me/{username.lstrip('@')}/{message_id}"
    chat_str = str(chat_id)
    if chat_str.startswith("-100"):
        internal_id = chat_str[4:]
        return f"https://t.me/c/{internal_id}/{message_id}"
    return f"https://t.me/c/{abs(chat_id)}/{message_id}"


def save_state() -> None:
    try:
        data = {
            "last_successful_post_link": last_successful_post_link,
            "active_source_chat_id": active_source_chat_id,
            "active_source_last_msg_id": active_source_last_msg_id,
            "auto_continue_enabled": auto_continue_enabled,
        }
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"Failed to save state: {e}")


def load_state() -> None:
    global last_successful_post_link, active_source_chat_id, active_source_last_msg_id, auto_continue_enabled
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        last_successful_post_link = data.get("last_successful_post_link")
        active_source_chat_id = data.get("active_source_chat_id")
        active_source_last_msg_id = data.get("active_source_last_msg_id")
        auto_continue_enabled = bool(data.get("auto_continue_enabled", False))
    except Exception as e:
        logger.warning(f"Failed to load state: {e}")


def find_hard_block_word(text: str) -> Optional[str]:
    if not text:
        return None
    lower = text.lower()
    for word in HARD_BLOCK_WORDS:
        if word.lower() in lower:
            return word
    return None


def sanitize_text(raw_text: str) -> str:
    text = raw_text or ""

    if STRIP_URLS:
        text = re.sub(r"https?://[^\s]+", "", text, flags=re.IGNORECASE)

    if STRIP_USERNAMES:
        text = re.sub(r"@[a-zA-Z0-9_]{3,}", "", text)

    for word in MASK_WORDS:
        clean = word.strip()
        if not clean:
            continue
        pattern = re.compile(re.escape(clean), re.IGNORECASE)
        text = pattern.sub(lambda m: "█" * min(len(m.group(0)), 8), text)

    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()

    if len(text) > 0:
        if "educational purpose only" not in text.lower():
            text = f"{text}{FOOTER_DISCLAIMER}"
    else:
        text = FOOTER_DISCLAIMER.strip()

    return text


def is_forwarded_message(msg: Message) -> bool:
    return bool(
        getattr(msg, "forward_origin", None)
        or getattr(msg, "forward_from_chat", None)
        or getattr(msg, "forward_sender_name", None)
        or getattr(msg, "forward_from", None)
    )


def get_forward_source_chat_id(msg: Message) -> Optional[int]:
    if getattr(msg, "forward_from_chat", None):
        return msg.forward_from_chat.id
    origin = getattr(msg, "forward_origin", None)
    if origin and getattr(origin, "chat", None):
        return origin.chat.id
    return None


def get_forward_source_message_id(msg: Message) -> Optional[int]:
    if getattr(msg, "forward_from_message_id", None):
        return msg.forward_from_message_id
    origin = getattr(msg, "forward_origin", None)
    if origin and getattr(origin, "message_id", None):
        return origin.message_id
    return None


def append_log(entry: dict) -> None:
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        logger.warning(f"Failed to write log: {e}")


async def send_last_successful_link_notice(context: ContextTypes.DEFAULT_TYPE, notify_chat_id: int, reason: str = "") -> None:
    reason_line = f"\n⚠️ কারণ: {reason}" if reason else ""
    if last_successful_post_link:
        msg_txt = (
            f"🛑 প্রসেস থেমে গেছে বা আটকে গেছে!{reason_line}\n\n"
            f"✅ সেকেন্ড চ্যানেলে সর্বশেষ সফল পোস্টের লিংক:\n{last_successful_post_link}"
        )
    else:
        msg_txt = f"🛑 প্রসেস থেমে গেছে বা আটকে গেছে!{reason_line}\n\nℹ️ এখনো কোনো পোস্ট সফলভাবে পাঠানো হয়নি।"

    try:
        await context.bot.send_message(chat_id=notify_chat_id, text=msg_txt)
    except Exception as e:
        logger.error(f"Could not send last link notice: {e}")


async def run_with_retry(coro_factory, context: ContextTypes.DEFAULT_TYPE, notify_chat_id: int, label: str):
    attempt = 0
    while True:
        try:
            return await coro_factory()
        except RetryAfter as err:
            attempt += 1
            if attempt > MAX_RETRIES:
                raise
            wait_sec = float(err.retry_after) + 1.5
            logger.warning(f"[{label}] RetryAfter {err.retry_after}s, retrying ({attempt}/{MAX_RETRIES})")
            try:
                await context.bot.send_message(
                    chat_id=notify_chat_id,
                    text=f"⏳ রেট লিমিট ({err.retry_after}s)। {wait_sec:.0f}s পর আবার চেষ্টা করা হচ্ছে ({attempt}/{MAX_RETRIES})...",
                )
            except Exception:
                pass
            await asyncio.sleep(wait_sec)
        except (TimedOut, NetworkError) as err:
            attempt += 1
            if attempt > MAX_RETRIES:
                raise
            wait_sec = RETRY_BASE_DELAY_SEC * attempt
            logger.warning(f"[{label}] Network/Timeout error: {err}. Retrying ({attempt}/{MAX_RETRIES}) in {wait_sec}s")
            try:
                await context.bot.send_message(
                    chat_id=notify_chat_id,
                    text=f"🔄 নেট/কানেকশন সমস্যার কারণে আবার চেষ্টা করা হচ্ছে ({attempt}/{MAX_RETRIES}) — {wait_sec:.0f}s পর...",
                )
            except Exception:
                pass
            await asyncio.sleep(wait_sec)
        except TelegramError:
            raise


def build_media_group_items(messages: List[Message], shared_caption: str) -> List:
    items = []
    caption_attached = False

    for msg in messages:
        cap = ""
        if not caption_attached and shared_caption:
            cap = shared_caption[:1024]
            caption_attached = True

        if msg.photo:
            best_photo = msg.photo[-1]
            items.append(InputMediaPhoto(media=best_photo.file_id, caption=cap or None))
        elif msg.video:
            items.append(InputMediaVideo(media=msg.video.file_id, caption=cap or None))
        elif msg.document:
            items.append(InputMediaDocument(media=msg.document.file_id, caption=cap or None))
        elif msg.audio:
            items.append(InputMediaAudio(media=msg.audio.file_id, caption=cap or None))

    return items


async def send_single_message_item(msg: Message, cleaned_text: str, context: ContextTypes.DEFAULT_TYPE) -> Message:
    if msg.photo:
        best_photo = msg.photo[-1]
        return await context.bot.send_photo(
            chat_id=SECOND_CHANNEL_ID,
            photo=best_photo.file_id,
            caption=cleaned_text[:1024] if cleaned_text else None,
        )
    if msg.video:
        return await context.bot.send_video(
            chat_id=SECOND_CHANNEL_ID,
            video=msg.video.file_id,
            caption=cleaned_text[:1024] if cleaned_text else None,
        )
    if msg.document:
        return await context.bot.send_document(
            chat_id=SECOND_CHANNEL_ID,
            document=msg.document.file_id,
            caption=cleaned_text[:1024] if cleaned_text else None,
        )
    if msg.audio:
        return await context.bot.send_audio(
            chat_id=SECOND_CHANNEL_ID,
            audio=msg.audio.file_id,
            caption=cleaned_text[:1024] if cleaned_text else None,
        )
    if msg.animation:
        return await context.bot.send_animation(
            chat_id=SECOND_CHANNEL_ID,
            animation=msg.animation.file_id,
            caption=cleaned_text[:1024] if cleaned_text else None,
        )
    if msg.text:
        return await context.bot.send_message(
            chat_id=SECOND_CHANNEL_ID,
            text=cleaned_text[:4096],
        )

    return await context.bot.copy_message(
        chat_id=SECOND_CHANNEL_ID,
        from_chat_id=msg.chat_id,
        message_id=msg.message_id,
    )


async def run_userbot_remaining_messages(context: ContextTypes.DEFAULT_TYPE, notify_chat_id: int) -> None:
    global last_successful_post_link, active_source_last_msg_id

    if not ENABLE_USERBOT_AUTO_CONTINUE or not active_source_chat_id or not active_source_last_msg_id:
        return

    try:
        from telethon import TelegramClient
    except ImportError:
        await send_last_successful_link_notice(context, notify_chat_id, "Telethon ইনস্টল করা নেই।")
        return

    client = TelegramClient(USER_SESSION_NAME, API_ID, API_HASH)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            await send_last_successful_link_notice(
                context,
                notify_chat_id,
                "Userbot সেশন অনুমোদিত নয়। সিরিয়ালে পরবর্তী মেসেজগুলো বটে ফরওয়ার্ড করতে থাকুন।",
            )
            return

        await client.get_dialogs(limit=100)
        entity = await client.get_input_entity(active_source_chat_id)
        msgs = await client.get_messages(entity, min_id=active_source_last_msg_id, limit=500)
        ordered_msgs = sorted([m for m in msgs if m and getattr(m, "id", None)], key=lambda x: x.id)

        for u_msg in ordered_msgs:
            if not auto_continue_enabled:
                await send_last_successful_link_notice(context, notify_chat_id, "প্রসেস বন্ধ করা হয়েছে।")
                return

            raw_txt = getattr(u_msg, "message", "") or ""
            if find_hard_block_word(raw_txt):
                continue

            cleaned_txt = sanitize_text(raw_txt)
            temp_path = None
            try:
                if getattr(u_msg, "media", None):
                    temp_path = await run_with_retry(
                        lambda m=u_msg: client.download_media(m, file="temp_dl/"),
                        context,
                        notify_chat_id,
                        "userbot_download",
                    )
                    if temp_path and os.path.exists(temp_path):
                        def _upload_doc():
                            with open(temp_path, "rb") as doc_file:
                                return context.bot.send_document(
                                    chat_id=SECOND_CHANNEL_ID,
                                    document=doc_file,
                                    caption=cleaned_txt[:1024],
                                )

                        sent = await run_with_retry(_upload_doc, context, notify_chat_id, "userbot_upload")
                        last_successful_post_link = build_channel_post_link(
                            SECOND_CHANNEL_ID, sent.message_id, SECOND_CHANNEL_USERNAME
                        )
                elif raw_txt.strip():
                    sent = await run_with_retry(
                        lambda c=cleaned_txt: context.bot.send_message(
                            chat_id=SECOND_CHANNEL_ID,
                            text=c[:4096],
                        ),
                        context,
                        notify_chat_id,
                        "userbot_text",
                    )
                    last_successful_post_link = build_channel_post_link(
                        SECOND_CHANNEL_ID, sent.message_id, SECOND_CHANNEL_USERNAME
                    )

                active_source_last_msg_id = u_msg.id
                save_state()
                await asyncio.sleep(MIN_DELAY_SEC)
            finally:
                if temp_path and os.path.exists(temp_path):
                    try:
                        os.remove(temp_path)
                    except Exception:
                        pass

        await context.bot.send_message(
            chat_id=notify_chat_id,
            text=f"✅ সিরিয়াল প্রসেস সম্পন্ন হয়েছে!\n🔗 সর্বশেষ পোস্টের লিংক: {last_successful_post_link or 'N/A'}",
        )
    except Exception as err:
        await send_last_successful_link_notice(context, notify_chat_id, str(err))
    finally:
        if client.is_connected():
            await client.disconnect()


# ==========================================
#        QUEUE WORKER & GROUP FLUSHER
# ==========================================
async def flush_media_group_after_delay(group_key: str, context: ContextTypes.DEFAULT_TYPE) -> None:
    await asyncio.sleep(MEDIA_GROUP_COLLECT_DELAY_SEC)
    async with pending_groups_lock:
        group_data = pending_groups.pop(group_key, None)

    if not group_data:
        return

    sorted_msgs = sorted(group_data["messages"], key=lambda m: m.message_id)
    await post_queue.put({
        "kind": "album",
        "messages": sorted_msgs,
        "chat_id": group_data["chat_id"],
        "is_first_post": group_data.get("is_first_post", False),
    })


async def queue_worker(context: ContextTypes.DEFAULT_TYPE) -> None:
    global last_post_time, last_successful_post_link, awaiting_continue_prompt
    global active_source_chat_id, active_source_last_msg_id

    logger.info("Serial queue worker started.")

    while True:
        job = await post_queue.get()
        chat_id = job["chat_id"]
        is_first_post = bool(job.get("is_first_post", False))

        try:
            if job["kind"] == "album":
                msgs: List[Message] = job["messages"]
                combined_raw = "\n".join(
                    [m.caption or m.text or "" for m in msgs if (m.caption or m.text)]
                ).strip()

                blocked_word = find_hard_block_word(combined_raw)
                if blocked_word:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f'🛑 হার্ড ব্লক: অ্যালবামে ঝুঁকিপূর্ণ শব্দ ("{blocked_word}") পাওয়া গেছে। সেকেন্ড চ্যানেলে পাঠানো হয়নি।',
                    )
                    continue

                now = time.monotonic()
                wait_needed = (last_post_time + MIN_DELAY_SEC) - now
                if wait_needed > 0:
                    await asyncio.sleep(wait_needed)

                cleaned_text = sanitize_text(combined_raw)
                media_items = build_media_group_items(msgs, cleaned_text)

                if not media_items:
                    sent_ids = []
                    for idx, single_m in enumerate(msgs):
                        cap = cleaned_text if idx == 0 else sanitize_text("")
                        sent_m = await run_with_retry(
                            lambda sm=single_m, c=cap: send_single_message_item(sm, c, context),
                            context,
                            chat_id,
                            "album_fallback_item",
                        )
                        sent_ids.append(sent_m.message_id)
                    last_post_time = time.monotonic()
                    last_successful_post_link = build_channel_post_link(
                        SECOND_CHANNEL_ID, sent_ids[-1], SECOND_CHANNEL_USERNAME
                    )
                else:
                    sent_list = await run_with_retry(
                        lambda: context.bot.send_media_group(
                            chat_id=SECOND_CHANNEL_ID,
                            media=media_items,
                        ),
                        context,
                        chat_id,
                        "send_media_group",
                    )
                    last_post_time = time.monotonic()
                    sent_ids = [m.message_id for m in sent_list]
                    last_successful_post_link = build_channel_post_link(
                        SECOND_CHANNEL_ID, sent_ids[-1], SECOND_CHANNEL_USERNAME
                    )

                src_chat = get_forward_source_chat_id(msgs[0])
                src_msg_id = get_forward_source_message_id(msgs[-1])
                if src_chat:
                    active_source_chat_id = src_chat
                if src_msg_id:
                    active_source_last_msg_id = src_msg_id
                save_state()

                append_log({
                    "time": datetime.now(timezone.utc).isoformat(),
                    "type": "media_group",
                    "secondChannelMsgIds": sent_ids,
                    "postLink": last_successful_post_link,
                    "finalText": cleaned_text,
                })

                if is_first_post:
                    awaiting_continue_prompt = True
                    keyboard = InlineKeyboardMarkup([
                        [
                            InlineKeyboardButton("✅ হ্যাঁ, কন্টিনিউ করুন", callback_data="cont_yes"),
                            InlineKeyboardButton("🛑 না, এখানেই থামুন", callback_data="cont_no"),
                        ]
                    ])
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"✅ প্রথম পোস্ট ({len(sent_ids)}টি ফাইল) সেকেন্ড চ্যানেলে পোস্ট হয়েছে!\n"
                            f"🔗 লিংক: {last_successful_post_link}\n\n"
                            "এরপর কি সিরিয়াল অনুযায়ী বাকি পোস্টগুলো কন্টিনিউ করতে চান?"
                        ),
                        reply_markup=keyboard,
                    )
                else:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"✅ {len(sent_ids)}টি ফাইল সিরিয়ালে পোস্ট হয়েছে (IDs: {sent_ids})",
                    )

            else:
                msg: Message = job["message"]
                original_text = msg.caption if msg.caption is not None else (msg.text or "")

                blocked_word = find_hard_block_word(original_text)
                if blocked_word:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f'🛑 হার্ড ব্লক: মেসেজে ঝুঁকিপূর্ণ শব্দ ("{blocked_word}") পাওয়া গেছে। সেকেন্ড চ্যানেলে পাঠানো হয়নি।',
                    )
                    continue

                now = time.monotonic()
                wait_needed = (last_post_time + MIN_DELAY_SEC) - now
                if wait_needed > 0:
                    await asyncio.sleep(wait_needed)

                cleaned_text = sanitize_text(original_text)
                sent_msg = await run_with_retry(
                    lambda: send_single_message_item(msg, cleaned_text, context),
                    context,
                    chat_id,
                    "send_single",
                )
                last_post_time = time.monotonic()
                last_successful_post_link = build_channel_post_link(
                    SECOND_CHANNEL_ID, sent_msg.message_id, SECOND_CHANNEL_USERNAME
                )

                src_chat = get_forward_source_chat_id(msg)
                src_msg_id = get_forward_source_message_id(msg)
                if src_chat:
                    active_source_chat_id = src_chat
                if src_msg_id:
                    active_source_last_msg_id = src_msg_id
                save_state()

                append_log({
                    "time": datetime.now(timezone.utc).isoformat(),
                    "type": "single",
                    "secondChannelMsgId": sent_msg.message_id,
                    "postLink": last_successful_post_link,
                    "finalText": cleaned_text,
                })

                if is_first_post:
                    awaiting_continue_prompt = True
                    keyboard = InlineKeyboardMarkup([
                        [
                            InlineKeyboardButton("✅ হ্যাঁ, কন্টিনিউ করুন", callback_data="cont_yes"),
                            InlineKeyboardButton("🛑 না, এখানেই থামুন", callback_data="cont_no"),
                        ]
                    ])
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"✅ প্রথম পোস্ট সেকেন্ড চ্যানেলে পোস্ট হয়েছে!\n"
                            f"🔗 লিংক: {last_successful_post_link}\n\n"
                            "এরপর কি সিরিয়াল অনুযায়ী মেইন চ্যানেলের সব পোস্ট কন্টিনিউ করতে চান?"
                        ),
                        reply_markup=keyboard,
                    )
                else:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"✅ সিরিয়ালে পোস্ট হয়েছে (ID: {sent_msg.message_id})",
                    )

        except Exception as err:
            logger.error(f"Worker error: {err}")
            await send_last_successful_link_notice(context, chat_id, str(err))
        finally:
            post_queue.task_done()


# ==========================================
#       HANDLERS (COMMAND, FORWARD & CALLBACK)
# ==========================================
async def reset_session_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global awaiting_continue_prompt, active_source_chat_id, active_source_last_msg_id, auto_continue_enabled
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or user.id != ALLOWED_USER_ID:
        return

    awaiting_continue_prompt = False
    active_source_chat_id = None
    active_source_last_msg_id = None
    auto_continue_enabled = False
    save_state()
    await msg.reply_text("✅ সেশন রিসেট করা হয়েছে। এখন নতুন চ্যানেলের প্রথম পোস্ট ফরওয়ার্ড করতে পারেন।")


async def handle_forwarded_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global awaiting_continue_prompt, active_source_chat_id, auto_continue_enabled

    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return

    if user.id != ALLOWED_USER_ID:
        return

    if awaiting_continue_prompt and msg.text and not is_forwarded_message(msg):
        ans = msg.text.strip().lower()
        if ans in {"হ্যাঁ", "ha", "yes", "y", "continue", "ok"}:
            awaiting_continue_prompt = False
            auto_continue_enabled = True
            save_state()
            await msg.reply_text(
                "▶️ কন্টিনিউ সক্রিয় করা হয়েছে! সিরিয়াল অনুযায়ী পরবর্তী পোস্টগুলো ফরওয়ার্ড করতে থাকুন।"
            )
            if ENABLE_USERBOT_AUTO_CONTINUE:
                context.application.create_task(run_userbot_remaining_messages(context, msg.chat_id))
            return
        if ans in {"না", "na", "no", "n", "stop"}:
            awaiting_continue_prompt = False
            auto_continue_enabled = False
            save_state()
            await send_last_successful_link_notice(context, msg.chat_id, "প্রসেস এখানেই থামানো হয়েছে।")
            return

    if not is_forwarded_message(msg):
        await msg.reply_text("⚠️ অনুগ্রহ করে মেইন চ্যানেল থেকে কোনো মেসেজ ফরওয়ার্ড করে পাঠান।")
        return

    src_chat = get_forward_source_chat_id(msg)
    is_first = False
    if active_source_chat_id is None and not auto_continue_enabled:
        is_first = True
        active_source_chat_id = src_chat
        save_state()

    if msg.media_group_id:
        group_key = f"{msg.chat_id}:{msg.media_group_id}"
        async with pending_groups_lock:
            if group_key not in pending_groups:
                pending_groups[group_key] = {
                    "chat_id": msg.chat_id,
                    "messages": [msg],
                    "is_first_post": is_first,
                    "task": asyncio.create_task(flush_media_group_after_delay(group_key, context)),
                }
            else:
                pending_groups[group_key]["messages"].append(msg)
        return

    await post_queue.put({
        "kind": "single",
        "message": msg,
        "chat_id": msg.chat_id,
        "is_first_post": is_first,
    })


async def handle_continue_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global awaiting_continue_prompt, auto_continue_enabled

    query = update.callback_query
    if not query or not query.from_user:
        return
    if query.from_user.id != ALLOWED_USER_ID:
        await query.answer("অনুমতি নেই।", show_alert=True)
        return

    await query.answer()
    chat_id = query.message.chat_id

    if query.data == "cont_yes":
        awaiting_continue_prompt = False
        auto_continue_enabled = True
        save_state()
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=chat_id,
            text="▶️ কন্টিনিউ শুরু হয়েছে! এখন সিরিয়াল অনুযায়ী পরবর্তী পোস্টগুলো পাঠাতে থাকুন।"
        )
        if ENABLE_USERBOT_AUTO_CONTINUE:
            context.application.create_task(run_userbot_remaining_messages(context, chat_id))

    elif query.data == "cont_no":
        awaiting_continue_prompt = False
        auto_continue_enabled = False
        save_state()
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await send_last_successful_link_notice(context, chat_id, "প্রসেস বন্ধ করা হয়েছে।")


async def post_init(application: Application) -> None:
    load_state()
    dummy_context = ContextTypes.DEFAULT_TYPE(application=application)
    application.create_task(queue_worker(dummy_context))


def main() -> None:
    request = HTTPXRequest(
        connect_timeout=20.0,
        read_timeout=90.0,
        write_timeout=90.0,
        pool_timeout=20.0,
    )

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(request)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("reset", reset_session_command))
    app.add_handler(CallbackQueryHandler(handle_continue_callback, pattern="^cont_"))
    app.add_handler(MessageHandler(~filters.COMMAND, handle_forwarded_message))

    logger.info("Updated serial forward bot is running...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
