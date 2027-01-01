import asyncio
from contextlib import asynccontextmanager
import html
import os
import shlex
import sys
import tempfile
import uuid
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from src.config import Config
from src.database import DatabaseHandler
from src.tailor_cv.claude_client import get_llm_client
from src.tailor_cv.generator import generate_tailored_documents, sanitize_filename
from src.tailor_cv.pdf_parser import extract_text_from_pdf


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
RESUMES_DIR = os.path.join(DATA_DIR, "generated_resumes")

MISSING_DETAILS_MESSAGE = (
    "⚡ <b>Almost there!</b> Just need three quick details to launch the hunt:\n\n"
    "• 🎯 <b>Role</b>\n"
    "• 📍 <b>Location</b>\n"
    "• ⏳ <b>Experience</b>\n\n"
    "━━━━━━━━━━━━━━━━━━\n"
    "Try sending:\n"
    "<code>{cmd_name} role Software QA Engineer location Pune experience 1 year</code>\n\n"
    "📄 <i>Don’t forget to drop or upload your resume too so I can score matches accurately!</i>"
)

MISSING_ATS_MESSAGE = (
    "⚡ <b>Almost there!</b> Just need two things to check your ATS fit:\n\n"
    "• 📋 <b>Job Description (JD)</b>\n"
    "• 📄 <b>Resume</b> (PDF or Word)\n\n"
    "━━━━━━━━━━━━━━━━━━\n"
    "Try sending:\n"
    "<code>/ats Backend Engineer | Acme | Remote\n"
    "&lt;paste job description&gt;</code>\n\n"
    "📄 <i>Don’t forget to drop or upload your resume too so I can score matches accurately!</i>"
)

MISSING_GENERATE_MESSAGE = (
    "⚡ <b>Almost there!</b> Just need two things to build your tailored docs:\n\n"
    "• 🆔 <b>Job ID</b> (from /data)\n"
    "• 📄 <b>Resume</b> (PDF or Word)\n\n"
    "━━━━━━━━━━━━━━━━━━\n"
    "Try sending:\n"
    "<code>/generate id 12</code>\n\n"
    "📄 <i>Don’t forget to drop or upload your resume too so I can tailor it to that job!</i>"
)

USAGE_TEXT = (
    "🚀 <b>Next Job — Your AI Career Scout</b>\n\n"
    "Yo! I’m <b>Next Job</b>, your personal job-hunting wingman 🤖. "
    "I pull fresh openings from <b>LinkedIn</b> and <b>Glassdoor</b>, rank them against your actual background, "
    "check ATS fit, and whip up tailored resumes + cover letters before you even open a browser ⚡.\n\n"
    "━━━━━━━━━━━━━━━━━━\n"
    "📂 <b>Step 1: Drop your resume</b>\n"
    "Send over your PDF or Word file first 📄 so I know what we’re working with.\n\n"
    "🎮 <b>Step 2: Pick your move</b>\n\n"
    "🎯 <b>Hunt &amp; Score</b>\n"
    "• /scrap — Scan for roles &amp; get match scores\n"
    "  <code>/scrap role Software Engineer location Pune experience 1 year</code>\n"
    "• /scrap_full — Hunt roles &amp; generate tailored docs in one shot 🔥\n"
    "  <code>/scrap_full role Software Engineer location Pune experience 1 year</code>\n\n"
    "📁 <b>Check Your Stash</b>\n"
    "• /data — Pull up your saved matches\n"
    "  <code>/data limit 25</code>\n\n"
    "📑 <b>Polish &amp; Test</b>\n"
    "• /ats — See how a job description stacks up against your resume\n"
    "  <code>/ats Backend Engineer | Acme | Remote</code>\n"
    "  <i>&lt;paste job description&gt;</i>\n"
    "• /generate — Build a tailored resume &amp; cover letter for a saved job ✨\n"
    "  <code>/generate id 12</code>\n\n"
    "━━━━━━━━━━━━━━━━━━\n"
    "💡 <i>Fastest warm-up: upload your resume, then hit /scrap!</i>"
)


def _is_allowed(update: Update) -> bool:
    allowed = os.getenv("TELEGRAM_ALLOWED_USER_ID", "").strip()
    if not allowed:
        return True
    user = update.effective_user
    if user is not None and str(user.id) == allowed:
        return True
    print(f"[Telegram Bot] Blocked message from unauthorized user_id={user.id if user else None}")
    return False


def _parse_flag_args(text: str, required: tuple[str, ...], allowed: tuple[str, ...]) -> tuple[dict, str | None]:
    tokens = shlex.split(text or "")
    if tokens and tokens[0].startswith("/"):
        tokens = tokens[1:]

    parsed = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in allowed:
            if i + 1 >= len(tokens):
                return {}, f"Missing value for {tok}."
            parsed[tok[2:]] = tokens[i + 1].strip()
            i += 2
        else:
            return {}, f"Unknown argument: {tok}"

    missing = [k.capitalize() for k in required if not parsed.get(k)]
    if missing:
        bullets = "\n".join(f"• {m}" for m in missing)
        return {}, f"Almost there! I just need a few details:\n{bullets}"

    if "limit" in parsed:
        try:
            limit = int(parsed["limit"])
            parsed["limit"] = str(max(1, min(limit, 25)))
        except ValueError:
            return {}, "--limit must be a number."

    return parsed, None


def _fetch_jobs_from_db(limit: int) -> list[dict]:
    db = DatabaseHandler(Config.MONGO_URI, Config.DB_NAME, Config.COLLECTION_NAME)
    try:
        return list(
            db.collection.find({"score": {"$gt": 6}})
            .sort("id", 1)
            .limit(limit)
        )
    finally:
        db.close()


def _fetch_job_by_id(job_id: int) -> dict | None:
    db = DatabaseHandler(Config.MONGO_URI, Config.DB_NAME, Config.COLLECTION_NAME)
    try:
        doc = db.collection.find_one({"id": job_id})
        if doc:
            doc["_id"] = str(doc["_id"])
        return doc
    finally:
        db.close()


def _format_jobs(jobs: list[dict], source_label: str = "MongoDB") -> list[str]:
    if not jobs:
        return ["No 7+ scored jobs found in MongoDB."]

    header = (
        "📁 <b>Saved Jobs</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
    )
    entries = []
    for j in jobs:
        job_id = html.escape(str(j.get("id") if j.get("id") is not None else j.get("_id", "?")))
        role = html.escape(str(j.get("title") or "Unknown"))
        company = html.escape(str(j.get("company") or "Unknown"))
        location = html.escape(str(j.get("location") or "N/A"))
        raw_url = str(j.get("url") or j.get("link") or "").strip()
        if raw_url:
            url = html.escape(raw_url, quote=True)
            link_line = f'    🔗 <a href="{url}">View Job</a>'
        else:
            link_line = "    🔗 N/A"

        entries.append(
            f"<b>{job_id}</b>  <b>{role}</b>\n"
            f"    🏢 {company}\n"
            f"    📍 {location}\n"
            f"{link_line}\n\n"
        )

    chunks, current, count = [], header, 0
    for entry in entries:
        if count >= 10 or len(current) + len(entry) > 3800:
            chunks.append(current.rstrip())
            current = entry
            count = 1
        else:
            current += entry
            count += 1
    if current:
        chunks.append(current.rstrip())
    return chunks


async def _download_resume(msg, context: ContextTypes.DEFAULT_TYPE) -> tuple[str | None, bool, str | None]:
    """Returns (cv_path, is_temp_to_delete, error)."""
    doc = msg.document or (msg.reply_to_message.document if msg.reply_to_message else None)
    if not doc:
        saved = context.user_data.get("last_cv_path")
        if saved and os.path.exists(saved):
            return saved, False, None
        return None, False, "Send your resume (PDF/DOCX) first, attach it with caption, or reply to it."

    ext = os.path.splitext(doc.file_name or "resume.pdf")[1].lower()
    if ext not in (".pdf", ".docx"):
        return None, False, "Only PDF or DOCX resume attachments are supported."

    tg_file = await doc.get_file()
    with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
        cv_path = tmp.name
    await tg_file.download_to_drive(cv_path)
    return cv_path, True, None


async def _handle_resume_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Saves a standalone PDF/DOCX upload so the next command can reuse it."""
    msg = update.effective_message
    if not msg or not _is_allowed(update) or not msg.document:
        return

    ext = os.path.splitext(msg.document.file_name or "")[1].lower()
    if ext not in (".pdf", ".docx"):
        return

    old_path = context.user_data.get("last_cv_path")
    if old_path and os.path.exists(old_path):
        os.remove(old_path)

    tg_file = await msg.document.get_file()
    with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
        cv_path = tmp.name
    await tg_file.download_to_drive(cv_path)
    context.user_data["last_cv_path"] = cv_path
    print(f"[Telegram Bot] Saved resume upload: {msg.document.file_name}")
    await msg.reply_text(
        f"Saved resume: {msg.document.file_name}\n"
        "Now send your command (e.g. /scrap, /scrap_full, /ats, or /generate --id <id>)."
    )


@asynccontextmanager
async def _typing_indicator(chat):
    """Keeps Telegram's typing/loading indicator active until the block finishes."""
    stop = asyncio.Event()

    async def _loop():
        while not stop.is_set():
            try:
                await chat.send_action(ChatAction.TYPING)
            except Exception:
                pass
            try:
                await asyncio.wait_for(stop.wait(), timeout=4.0)
            except asyncio.TimeoutError:
                pass

    task = asyncio.create_task(_loop())
    try:
        yield
    finally:
        stop.set()
        task.cancel()


async def _send_generated_files(msg, job: dict, ats_score) -> None:
    title = " ".join(str(job.get("title", "Unknown Title")).split())
    company = " ".join(str(job.get("company", "Unknown Company")).split())
    idx = job.get("id") or 1
    folder = os.path.join(RESUMES_DIR, f"{idx}_{sanitize_filename(company)}_{sanitize_filename(title)}")

    await msg.reply_text(f"Generated docs for '{title}' @ {company}.\nATS Score: {ats_score or 'N/A'}")

    for fname in ("tailored_cv.pdf", "tailored_cv.docx", "cover_letter.pdf", "cover_letter.docx"):
        fpath = os.path.join(folder, fname)
        if os.path.exists(fpath):
            with open(fpath, "rb") as f:
                await msg.reply_document(document=f, filename=fname)


async def _run_scrape(update: Update, context: ContextTypes.DEFAULT_TYPE, no_docs: bool) -> None:
    msg = update.effective_message
    if not msg or not _is_allowed(update):
        return

    text = msg.caption or msg.text or ""
    print(f"[Telegram Bot] Hit: {text}")
    lock: asyncio.Lock = context.bot_data["scrape_lock"]
    if lock.locked():
        await msg.reply_text("A scrape is already running. Wait for it to finish.")
        return

    try:
        parsed, error = _parse_flag_args(
            text,
            required=("role", "location", "experience"),
            allowed=("--role", "--location", "--experience", "--sources", "--limit"),
        )
    except ValueError as e:
        await msg.reply_text(f"Could not parse arguments: {e}\n\n{USAGE_TEXT}", parse_mode=ParseMode.HTML)
        return

    if error:
        cmd_name = "/scrap" if no_docs else "/scrap_full"
        await msg.reply_text(
            MISSING_DETAILS_MESSAGE.format(cmd_name=cmd_name),
            parse_mode=ParseMode.HTML,
        )
        return

    parsed.setdefault("sources", "linkedin,glassdoor")
    parsed.setdefault("limit", "25")

    cv_path, should_delete, err = await _download_resume(msg, context)
    if err:
        await msg.reply_text("📄 I just need your resume! Upload a PDF or Word file first, then run that again.")
        return

    async with lock:
        mode = "scrape + score only" if no_docs else "scrape + score + generate docs"
        await msg.reply_text(
            f"Starting ({mode})...\n"
            f"Role: {parsed['role']} | Location: {parsed['location']} | Exp: {parsed['experience']}\n"
            f"Sources: {parsed['sources']} | Limit: {parsed['limit']}"
        )

        try:
            async with _typing_indicator(msg.chat):
                cmd = [
                    sys.executable, os.path.join(PROJECT_ROOT, "main.py"),
                    "--role", parsed["role"],
                    "--location", parsed["location"],
                    "--experience", parsed["experience"],
                    "--sources", parsed["sources"],
                    "--limit", parsed["limit"],
                    "--cv", cv_path,
                ]
                if no_docs:
                    cmd.append("--no-docs")

                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=PROJECT_ROOT,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, stderr = await proc.communicate()

                if proc.returncode != 0:
                    err_tail = stderr.decode(errors="replace").strip()[-1000:]
                    await msg.reply_text(f"Failed (exit {proc.returncode}):\n{err_tail}")
                    return

                jobs = await asyncio.to_thread(_fetch_jobs_from_db, int(parsed["limit"]))
            for chunk in _format_jobs(jobs):
                await msg.reply_text(
                    chunk,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
        except Exception as e:
            await msg.reply_text(f"Error: {e}")
        finally:
            if should_delete and cv_path and os.path.exists(cv_path):
                os.remove(cv_path)


async def _handle_scrap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _run_scrape(update, context, no_docs=True)


async def _handle_scrap_full(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _run_scrape(update, context, no_docs=False)


async def _handle_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg or not _is_allowed(update):
        return

    print(f"[Telegram Bot] Hit: /data {msg.text or ''}")
    parsed, error = _parse_flag_args(msg.text or "", required=(), allowed=("--limit",))
    if error:
        await msg.reply_text(error)
        return

    limit = int(parsed.get("limit", "25"))
    try:
        async with _typing_indicator(msg.chat):
            jobs = await asyncio.to_thread(_fetch_jobs_from_db, limit)
        for chunk in _format_jobs(jobs):
            await msg.reply_text(
                chunk,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
    except Exception as e:
        await msg.reply_text(f"DB Error: {e}")


async def _handle_generate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg or not _is_allowed(update):
        return

    text = msg.caption or msg.text or ""
    print(f"[Telegram Bot] Hit: {text}")
    parsed, error = _parse_flag_args(text, required=("id",), allowed=("--id",))
    if error:
        await msg.reply_text(MISSING_GENERATE_MESSAGE, parse_mode=ParseMode.HTML)
        return

    try:
        job_id = int(parsed["id"])
    except ValueError:
        await msg.reply_text("--id must be a number.")
        return

    job = await asyncio.to_thread(_fetch_job_by_id, job_id)
    if not job:
        await msg.reply_text(f"Job #{job_id} not found in MongoDB.")
        return

    cv_path, should_delete, err = await _download_resume(msg, context)
    if err:
        await msg.reply_text("📄 I just need your resume! Upload a PDF or Word file first, then send /generate again.")
        return

    await msg.reply_text(f"Generating resume + cover letter for #{job_id} ({job.get('title')})...")
    try:
        async with _typing_indicator(msg.chat):
            os.makedirs(RESUMES_DIR, exist_ok=True)
            ats_score = await asyncio.to_thread(
                generate_tailored_documents,
                cv_path,
                job,
                "claude haiku 4.5",
                RESUMES_DIR,
            )
        await _send_generated_files(msg, job, ats_score)
    except Exception as e:
        await msg.reply_text(f"Generation error: {e}")
    finally:
        if should_delete and cv_path and os.path.exists(cv_path):
            os.remove(cv_path)


async def _handle_ats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg or not _is_allowed(update):
        return

    raw = (msg.caption or msg.text or "").strip()
    print(f"[Telegram Bot] Hit: /ats ({len(raw)} chars)")
    body = raw[len("/ats"):].strip() if raw.startswith("/ats") else raw
    if not body:
        await msg.reply_text(MISSING_ATS_MESSAGE, parse_mode=ParseMode.HTML)
        return

    cv_path, should_delete, err = await _download_resume(msg, context)
    if err:
        await msg.reply_text("📄 I just need your resume! Upload a PDF or Word file first, then send /ats again.")
        return

    first_line, _, rest = body.partition("\n")
    parts = [p.strip() for p in first_line.split("|")]
    title = parts[0] if len(parts) >= 1 and parts[0] else "Custom Job"
    company = parts[1] if len(parts) >= 2 and parts[1] else "Unknown Company"
    location = parts[2] if len(parts) >= 3 else ""
    about_job = rest.strip() or body

    job = {
        "id": 0,
        "title": title,
        "company": company,
        "location": location,
        "about_job": about_job,
        "url": "",
    }

    await msg.reply_text(f"Scoring '{title}' @ {company}...")
    try:
        async with _typing_indicator(msg.chat):
            cv_text = await asyncio.to_thread(extract_text_from_pdf, cv_path)
            client = get_llm_client(model="claude haiku 4.5")
            res = await asyncio.to_thread(client.get_match_score, cv_text, job)
        score = res.get("score")
        explanation = res.get("explanation", "")

        token = uuid.uuid4().hex[:8]
        context.bot_data.setdefault("pending_ats", {})[token] = {
            "job": job,
            "cv_path": cv_path,
            "should_delete": should_delete,
        }

        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("Generate Resume + Cover Letter", callback_data=f"gen:{token}")
        ]])
        await msg.reply_text(
            f"ATS / Match Score: {score}/10\n{explanation}",
            reply_markup=keyboard,
        )
    except Exception as e:
        if should_delete and cv_path and os.path.exists(cv_path):
            os.remove(cv_path)
        await msg.reply_text(f"ATS Error: {e}")


async def _handle_generate_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not _is_allowed(update):
        return
    await query.answer()

    token = (query.data or "").removeprefix("gen:")
    entry = context.bot_data.get("pending_ats", {}).pop(token, None)
    if not entry:
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("This request expired. Send /ats again.")
        return

    cv_path = entry["cv_path"]
    should_delete = entry.get("should_delete", False)
    job = entry["job"]
    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text(f"Generating resume + cover letter for '{job['title']}'...")

    try:
        async with _typing_indicator(query.message.chat):
            os.makedirs(RESUMES_DIR, exist_ok=True)
            ats_score = await asyncio.to_thread(
                generate_tailored_documents,
                cv_path,
                job,
                "claude haiku 4.5",
                RESUMES_DIR,
            )
        await _send_generated_files(query.message, job, ats_score)
    except Exception as e:
        await query.message.reply_text(f"Generation error: {e}")
    finally:
        if should_delete and cv_path and os.path.exists(cv_path):
            os.remove(cv_path)


async def _handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg or not _is_allowed(update):
        return
    await msg.reply_text(USAGE_TEXT, parse_mode=ParseMode.HTML)


def run_telegram_bot() -> None:
    """Starts the continuous Telegram polling loop."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set in .env.")

    app = Application.builder().token(token).build()
    app.bot_data["scrape_lock"] = asyncio.Lock()
    app.bot_data["pending_ats"] = {}

    app.add_handler(CommandHandler("start", _handle_start))
    app.add_handler(CommandHandler("scrap", _handle_scrap))
    app.add_handler(CommandHandler("scrap_full", _handle_scrap_full))
    app.add_handler(CommandHandler("data", _handle_data))
    app.add_handler(CommandHandler("generate", _handle_generate))
    app.add_handler(CommandHandler("ats", _handle_ats))
    app.add_handler(CallbackQueryHandler(_handle_generate_callback, pattern=r"^gen:"))

    # Handle document attachments whose caption starts with a command
    app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/scrap_full\b"), _handle_scrap_full))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/scrap\b"), _handle_scrap))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/generate\b"), _handle_generate))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/ats\b"), _handle_ats))
    app.add_handler(MessageHandler(filters.Document.ALL, _handle_resume_upload))

    print("[Telegram Bot] Listening for commands (/scrap, /scrap_full, /data, /ats, /generate)... Press Ctrl+C to stop.")
    app.run_polling()
