import os
import re
import sys
import uuid
import hashlib
import logging
import tempfile
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import requests
import static_ffmpeg
import telebot

# Configure logging
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger("ConverterBot")

# Environment variables
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    logger.error("BOT_TOKEN environment variable is not set!")

# Whitelisted users (comma-separated IDs or usernames)
ALLOWED_USERS_RAW = os.getenv("ALLOWED_USERS", "").strip()
ALLOWED_SET = {
    x.strip().lower().lstrip('@')
    for x in ALLOWED_USERS_RAW.split(",")
    if x.strip()
}

MAX_FILE_BYTES = 20 * 1024 * 1024
TEMP_DIR = tempfile.gettempdir()
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32] if BOT_TOKEN else ""

bot = telebot.TeleBot(BOT_TOKEN, threaded=False)
http_session = requests.Session()
ffmpeg_semaphore = threading.Semaphore(1)
update_executor = ThreadPoolExecutor(max_workers=4)

# ----------------- Access Control -----------------
def is_user_allowed(user):
    """Checks if the user is in the whitelist."""
    if not ALLOWED_SET:
        return True
    if not user:
        return False
    user_id_str = str(user.id)
    username = (user.username or "").lower().lstrip('@')
    return (user_id_str in ALLOWED_SET) or (bool(username) and username in ALLOWED_SET)

def check_permission(message):
    """Enforces whitelist check and replies if unauthorized."""
    if not is_user_allowed(message.from_user):
        unauth_msg = (
            "⛔ **Access Denied!**\n\n"
            "This bot is private and only authorized users are permitted to use it.\n\n"
            f"👤 **Your User ID:** `{message.from_user.id}`\n"
        )
        if message.from_user.username:
            unauth_msg += f"🔹 **Your Username:** `@{message.from_user.username}`\n"
        unauth_msg += "\nTo request access, please send your User ID to the bot administrator."

        bot.reply_to(message, unauth_msg, parse_mode="Markdown")
        return False
    return True

# ----------------- Helpers -----------------
def download_file_stream(file_id, dest_path):
    """Streams file from Telegram directly to disk to minimize RAM usage."""
    file_info = bot.get_file(file_id)
    if file_info.file_size and file_info.file_size > MAX_FILE_BYTES:
        return False, "⚠️ File exceeds 20 MB. Telegram bots cannot download files larger than 20 MB directly."

    file_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_info.file_path}"
    with http_session.get(file_url, stream=True, timeout=60) as resp:
        resp.raise_for_status()
        downloaded = 0
        with open(dest_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    downloaded += len(chunk)
                    if downloaded > MAX_FILE_BYTES:
                        return False, "⚠️ File exceeds 20 MB."
                    f.write(chunk)
    return True, None

def parse_ffmpeg_duration(stderr_text):
    """Extracts exact duration in seconds from FFmpeg stderr without spawning ffprobe."""
    matches = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", stderr_text)
    if matches:
        h, m, s = matches[-1]
        return max(1, int(round(int(h) * 3600 + int(m) * 60 + float(s))))
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr_text)
    if match:
        h, m, s = match.groups()
        return max(1, int(round(int(h) * 3600 + int(m) * 60 + float(s))))
    return None

def cleanup_files(*paths):
    for path in paths:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

def safe_edit_status(chat_id, msg_id, text):
    try:
        bot.edit_message_text(text, chat_id, msg_id)
    except Exception:
        pass

# ----------------- HTTP Server (Health Check + Webhook) -----------------
class BotHTTPHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Telegram Round Video & Audio Bot is running healthy!")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        if self.path.rstrip("/") != "/webhook":
            self.send_response(404)
            self.end_headers()
            return

        if WEBHOOK_SECRET:
            header_secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if header_secret != WEBHOOK_SECRET:
                self.send_response(403)
                self.end_headers()
                return

        try:
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length <= 0 or content_length > 2 * 1024 * 1024:
                self.send_response(400)
                self.end_headers()
                return

            raw_body = self.rfile.read(content_length)
            update = telebot.types.Update.de_json(raw_body.decode("utf-8"))
            if update:
                update_executor.submit(bot.process_new_updates, [update])

            self.send_response(200)
            self.end_headers()
        except Exception as e:
            logger.error(f"Webhook handling error: {e}")
            self.send_response(500)
            self.end_headers()

    def log_message(self, format, *args):
        return

# ----------------- Telegram Handlers -----------------
@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    if not check_permission(message):
        return

    welcome_text = (
        "Hello! 👋 Welcome to the **Media Converter Bot**.\n\n"
        "✨ **Features:**\n"
        "🎥 **Send Video:** Convert to Telegram Round Video (Video Note)\n"
        "🎵 **Send Audio / Music:** Convert to Telegram Voice Message\n"
        "🗣 **Send Voice Message:** Convert to MP3 Audio file\n"
        "⚪ **Send Video Note:** Convert to standard MP4 Video\n\n"
        "Simply send your file to get started!"
    )
    bot.reply_to(message, welcome_text, parse_mode="Markdown")

@bot.message_handler(commands=['myid'])
def show_id(message):
    bot.reply_to(
        message,
        f"👤 **User ID:** `{message.from_user.id}`\n🔹 **Username:** `@{message.from_user.username}`",
        parse_mode="Markdown"
    )

@bot.message_handler(content_types=['video'])
def handle_video(message):
    if not check_permission(message):
        return
    process_video_conversion(message, message.video.file_id)

@bot.message_handler(content_types=['audio'])
def handle_audio(message):
    if not check_permission(message):
        return
    process_audio_to_voice(message, message.audio.file_id)

@bot.message_handler(content_types=['voice'])
def handle_voice(message):
    if not check_permission(message):
        return
    process_voice_to_audio(message, message.voice.file_id)

@bot.message_handler(content_types=['video_note'])
def handle_video_note(message):
    if not check_permission(message):
        return
    process_videonote_to_video(message, message.video_note.file_id)

@bot.message_handler(content_types=['document'])
def handle_document(message):
    if not check_permission(message):
        return

    mime = (message.document.mime_type or "").lower()
    name = (message.document.file_name or "").lower()

    if mime.startswith('video/') or name.endswith(('.mp4', '.mov', '.mkv', '.avi', '.webm', '.3gp')):
        process_video_conversion(message, message.document.file_id)
    elif mime.startswith('audio/') or name.endswith(('.mp3', '.wav', '.m4a', '.aac', '.flac', '.ogg', '.opus', '.wma', '.amr')):
        process_audio_to_voice(message, message.document.file_id)
    else:
        bot.reply_to(message, "⚠️ Please send a valid audio or video file.")

# ----------------- FFmpeg Processing Functions -----------------
def process_video_conversion(message, file_id):
    """Converts regular video to 1:1 round video note."""
    status_msg = bot.reply_to(message, "⏳ Downloading and preparing video...")
    req_id = uuid.uuid4().hex[:8]
    input_file = os.path.join(TEMP_DIR, f"in_vid_{req_id}.mp4")
    output_file = os.path.join(TEMP_DIR, f"out_vid_{req_id}.mp4")

    try:
        ok, err_msg = download_file_stream(file_id, input_file)
        if not ok:
            safe_edit_status(message.chat.id, status_msg.message_id, err_msg)
            return

        safe_edit_status(message.chat.id, status_msg.message_id, "⚙️ Cropping and converting to round video...")

        # Optimized for low-CPU / 512MB RAM without quality loss:
        # -t 60: stop at 60s max for video notes
        # -r 30: cap at 30fps (halves CPU on 60fps inputs)
        # -threads 2: prevent x264 from spawning excessive host threads
        cmd = [
            "ffmpeg", "-y", "-i", input_file,
            "-t", "60",
            "-vf", "crop='min(iw,ih)':'min(iw,ih)',scale=384:384:flags=bilinear",
            "-r", "30",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-crf", "24",
            "-preset", "superfast",
            "-threads", "2",
            "-c:a", "aac",
            "-b:a", "64k",
            "-movflags", "+faststart",
            output_file
        ]

        with ffmpeg_semaphore:
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        if proc.returncode != 0:
            logger.error(f"FFmpeg error: {proc.stderr.decode('utf-8', errors='ignore')}")
            raise Exception("Failed to process video with FFmpeg.")

        with open(output_file, 'rb') as video_note:
            bot.send_video_note(message.chat.id, video_note, reply_to_message_id=message.message_id)

        bot.delete_message(message.chat.id, status_msg.message_id)

    except Exception as e:
        logger.exception("Error during video conversion")
        safe_edit_status(message.chat.id, status_msg.message_id, f"❌ Error: {str(e)}")
    finally:
        cleanup_files(input_file, output_file)

def process_audio_to_voice(message, file_id):
    """Converts audio/music to Telegram-compatible voice note (OGG Opus)."""
    status_msg = bot.reply_to(message, "⏳ Downloading and preparing audio...")
    req_id = uuid.uuid4().hex[:8]
    input_file = os.path.join(TEMP_DIR, f"in_aud_{req_id}.dat")
    output_file = os.path.join(TEMP_DIR, f"out_voice_{req_id}.ogg")

    try:
        ok, err_msg = download_file_stream(file_id, input_file)
        if not ok:
            safe_edit_status(message.chat.id, status_msg.message_id, err_msg)
            return

        safe_edit_status(message.chat.id, status_msg.message_id, "⚙️ Converting to Telegram Voice Message...")

        cmd = [
            "ffmpeg", "-y", "-i", input_file,
            "-vn",
            "-af", "asetpts=N/SR/TB",
            "-c:a", "libopus",
            "-b:a", "48k",
            "-vbr", "on",
            "-compression_level", "5",
            "-ar", "48000",
            "-ac", "1",
            "-application", "voip",
            "-threads", "1",
            output_file
        ]

        with ffmpeg_semaphore:
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        stderr_text = proc.stderr.decode("utf-8", errors="ignore")
        if proc.returncode != 0:
            logger.error(f"FFmpeg error: {stderr_text}")
            raise Exception("Failed to process audio with FFmpeg.")

        duration_sec = parse_ffmpeg_duration(stderr_text)

        with open(output_file, 'rb') as voice_file:
            bot.send_voice(
                message.chat.id,
                voice_file,
                duration=duration_sec,
                reply_to_message_id=message.message_id
            )

        bot.delete_message(message.chat.id, status_msg.message_id)

    except Exception as e:
        logger.exception("Error during audio conversion")
        safe_edit_status(message.chat.id, status_msg.message_id, f"❌ Error: {str(e)}")
    finally:
        cleanup_files(input_file, output_file)

def process_voice_to_audio(message, file_id):
    """Converts voice note to MP3 audio file."""
    status_msg = bot.reply_to(message, "⏳ Downloading and converting voice to MP3...")
    req_id = uuid.uuid4().hex[:8]
    input_file = os.path.join(TEMP_DIR, f"in_voice_{req_id}.ogg")
    output_file = os.path.join(TEMP_DIR, f"out_audio_{req_id}.mp3")

    try:
        ok, err_msg = download_file_stream(file_id, input_file)
        if not ok:
            safe_edit_status(message.chat.id, status_msg.message_id, err_msg)
            return

        cmd = [
            "ffmpeg", "-y", "-i", input_file,
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            "-threads", "1",
            output_file
        ]
        with ffmpeg_semaphore:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)

        with open(output_file, 'rb') as audio_file:
            bot.send_audio(message.chat.id, audio_file, reply_to_message_id=message.message_id)

        bot.delete_message(message.chat.id, status_msg.message_id)
    except Exception as e:
        logger.exception("Error during voice-to-MP3 conversion")
        safe_edit_status(message.chat.id, status_msg.message_id, f"❌ Error: {str(e)}")
    finally:
        cleanup_files(input_file, output_file)

def process_videonote_to_video(message, file_id):
    """Converts round video note to standard MP4 video."""
    status_msg = bot.reply_to(message, "⏳ Converting video note to MP4...")
    req_id = uuid.uuid4().hex[:8]
    input_file = os.path.join(TEMP_DIR, f"in_vn_{req_id}.mp4")
    output_file = os.path.join(TEMP_DIR, f"out_vn_{req_id}.mp4")

    try:
        ok, err_msg = download_file_stream(file_id, input_file)
        if not ok:
            safe_edit_status(message.chat.id, status_msg.message_id, err_msg)
            return

        cmd = [
            "ffmpeg", "-y", "-i", input_file,
            "-c", "copy",
            output_file
        ]
        with ffmpeg_semaphore:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)

        with open(output_file, 'rb') as vid_file:
            bot.send_video(message.chat.id, vid_file, reply_to_message_id=message.message_id)

        bot.delete_message(message.chat.id, status_msg.message_id)
    except Exception as e:
        logger.exception("Error during video note conversion")
        safe_edit_status(message.chat.id, status_msg.message_id, f"❌ Error: {str(e)}")
    finally:
        cleanup_files(input_file, output_file)

# ----------------- Main Entrypoint -----------------
def main():
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN is empty!")
        sys.exit(1)

    logger.info("Configuring FFmpeg...")
    static_ffmpeg.add_paths()

    port = int(os.getenv("PORT", 10000))
    webhook_base = (
        os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        or os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
    )

    if webhook_base:
        server = ThreadingHTTPServer(("0.0.0.0", port), BotHTTPHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        logger.info(f"HTTP server (Health + Webhook) listening on port {port}.")

        webhook_url = f"{webhook_base}/webhook"
        try:
            logger.info(f"Setting webhook to {webhook_url}...")
            bot.set_webhook(url=webhook_url, secret_token=WEBHOOK_SECRET, drop_pending_updates=False)
        except Exception as e:
            logger.error(f"Failed to configure webhook: {e}")
            sys.exit(1)

        logger.info("Bot is active in Webhook mode.")
        threading.Event().wait()
    else:
        # Local development fallback (Polling)
        server = ThreadingHTTPServer(("0.0.0.0", port), BotHTTPHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            bot.delete_webhook(drop_pending_updates=False)
        except Exception as e:
            logger.warning(f"Failed to clear webhook: {e}")

        logger.info("Bot is active in Polling mode (local)...")
        bot.infinity_polling(skip_pending=False)

if __name__ == "__main__":
    main()
