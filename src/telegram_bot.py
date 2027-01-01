import asyncio
from contextlib import asynccontextmanager
import html
import json
import os
import re
import shlex
import sys
import tempfile
import uuid
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    LinkPreviewOptions,
    Update,
)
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
TELEGRAM_STATE_FILE = os.path.join(DATA_DIR, "telegram_state.json")


def _get_saved_cv_path(user_id: int | None) -> str | None:
    if not user_id or not os.path.exists(TELEGRAM_STATE_FILE):
        return None
    try:
        with open(TELEGRAM_STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        path = state.get(str(user_id))
        return path if path and os.path.exists(path) else None
    except Exception:
        return None


def _save_cv_path(user_id: int | None, path: str) -> None:
    if not user_id:
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    state = {}
    if os.path.exists(TELEGRAM_STATE_FILE):
        try:
            with open(TELEGRAM_STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            state = {}
    state[str(user_id)] = path
    with open(TELEGRAM_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)

def _has_uploaded_cv(user_id) -> bool:
    """Lightweight check: True if UploadCV has a CV document for this user_id."""
    if user_id is None:
        return False
    try:
        db = DatabaseHandler(Config.MONGO_URI, Config.DB_NAME, Config.COLLECTION_NAME)
        try:
            return db.upload_cv.find_one({"user_id": str(user_id)}, {"_id": 1}) is not None
        finally:
            db.close()
    except Exception:
        return False


DIVIDER = "━━━━━━━━━━━━━━━━━━"


def _missing_details_msg(cmd_name: str, has_cv: bool) -> str:
    cmd = html.escape(cmd_name.lstrip("/"))
    cv_line = "" if has_cv else "\n\n📄 <i>Don’t forget to attach your PDF or Word resume too.</i>"
    return (
        "⚡ <b>Almost there!</b> Just need three quick details:\n\n"
        "• 🎯 <b>Role</b>\n"
        "• 📍 <b>Location</b>\n"
        "• ⏳ <b>Experience</b>\n"
        f"{DIVIDER}\n"
        f"<i>Eg.</i> <code>/{cmd} role Software Engineer location Pune experience 1 year</code>"
        f"{cv_line}"
    )


def _missing_ats_msg(has_cv: bool) -> str:
    cv_line = "" if has_cv else "\n\n📄 <i>Upload your PDF or Word resume first so I can score the fit.</i>"
    return (
        "⚡ <b>Almost there!</b> Paste the job description to run an ATS check.\n"
        f"{DIVIDER}\n"
        "<i>Eg.</i> <code>/ats Backend Engineer | Acme | Remote</code>\n"
        "<i>&lt;paste job description here&gt;</i>"
        f"{cv_line}"
    )


def _missing_generate_msg(has_cv: bool) -> str:
    cv_line = "" if has_cv else "\n\n📄 <i>Attach your PDF or Word resume first if nothing is saved yet.</i>"
    return (
        "⚡ <b>Almost there!</b> Tell me which saved Job ID to tailor for.\n"
        f"{DIVIDER}\n"
        "<i>Eg.</i> <code>/generate id 12</code>"
        f"{cv_line}"
    )


def _usage_text(has_cv: bool) -> str:
    if has_cv:
        steps = (
            "✅ <b>Resume ready</b> — your saved CV is active for scoring and tailoring.\n\n"
            "🎮 <b>Pick your move</b>\n\n"
        )
        footer = f"{DIVIDER}\n💡 <i>Your CV is on file — send a new PDF/DOCX anytime to replace it.</i>"
    else:
        steps = (
            "📂 <b>Step 1: Drop your resume</b>\n"
            "Send your PDF or Word file first 📄 so I can match roles accurately.\n\n"
            "🎮 <b>Step 2: Pick your move</b>\n\n"
        )
        footer = f"{DIVIDER}\n💡 <i>Fastest warm-up: drop your resume, then hit /scrap.</i>"
    return (
        "🚀 <b>Next Job — Your AI Career Scout</b>\n\n"
        "Yo! I’m <b>Next Job</b>, your personal job-hunting wingman 🤖. "
        "I pull openings from <b>LinkedIn</b> and <b>Glassdoor</b>, score them against your profile, "
        "check ATS fit, and build tailored resumes + cover letters ⚡.\n\n"
        f"{DIVIDER}\n"
        f"{steps}"
        "🎯 <b>Hunt &amp; Score</b>\n"
        "• /scrap — Find and score matching roles\n"
        "  <i>Eg.</i> <code>/scrap role Software Engineer location Pune experience 1 year</code>\n\n"
        # "• /scrap_full — Hunt roles and generate tailored docs in one shot 🔥\n"
        # "  <i>Eg.</i> <code>/scrap_full role Software Engineer location Pune experience 1 year</code>\n\n"
        "📁 <b>Check Your Stash</b>\n"
        "• /data — View saved matching jobs\n"
        "  <i>Eg.</i> <code>/data limit 25</code>\n\n"
        "📑 <b>Polish &amp; Test</b>\n"
        "• /ats — Check a job description against your resume\n"
        "  <i>Eg.</i> <code>/ats Backend Engineer | Acme | Remote</code>\n"
        "  <i>&lt;paste job description here&gt;</i>\n"
        "• /generate — Build a tailored resume and cover letter for a saved job ✨\n"
        "  <i>Eg.</i> <code>/generate id 12</code>\n\n"
        f"{footer}"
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

    allowed_names = {a.lstrip("-").lower() for a in allowed}
    parsed = {}
    i = 0
    while i < len(tokens):
        key = tokens[i].lstrip("-").lower()
        if key in allowed_names:
            j = i + 1
            while j < len(tokens) and tokens[j].lstrip("-").lower() not in allowed_names:
                j += 1
            val = " ".join(tokens[i + 1:j]).strip()
            if not val:
                return {}, f"Missing value for {tokens[i]}."
            parsed[key] = val
            i = j
        else:
            return {}, f"Unknown argument: {tokens[i]}"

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


def _fetch_jobs_from_db(limit: int | None = None, skip: int = 0, min_id: int | None = None) -> tuple[list[dict], int]:
    db = DatabaseHandler(Config.MONGO_URI, Config.DB_NAME, Config.COLLECTION_NAME)
    try:
        query = {"score": {"$gt": 6}}
        if min_id is not None:
            query["id"] = {"$gt": min_id}
        total = db.collection.count_documents(query)
        cursor = db.collection.find(query).sort("id", -1).skip(skip)
        if limit is not None:
            cursor = cursor.limit(limit)
        return list(cursor), total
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


def _format_jobs(jobs: list[dict]) -> list[str]:
    if not jobs:
        return [
            f"📭 <b>No New Jobs Scraped</b>\n"
            f"{DIVIDER}\n"
            "No matching jobs found right now."
        ]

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
        user_id = msg.from_user.id if msg.from_user else None
        saved = context.user_data.get("last_cv_path") or _get_saved_cv_path(user_id)
        if saved and os.path.exists(saved):
            context.user_data["last_cv_path"] = saved
            return saved, False, None
        # Fallback to MongoDB UploadCV collection
        if user_id is not None:
            try:
                db = DatabaseHandler(Config.MONGO_URI, Config.DB_NAME, Config.COLLECTION_NAME)
                cv_doc = db.get_uploaded_cv(str(user_id))
                db.close()
                if cv_doc and cv_doc.get("data"):
                    ext = cv_doc.get("ext", ".pdf")
                    with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
                        tmp.write(bytes(cv_doc["data"]))
                        return tmp.name, True, None
            except Exception as e:
                print(f"[Telegram Bot] UploadCV lookup failed: {e}")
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

    old_path = context.user_data.get("last_cv_path") or _get_saved_cv_path(update.effective_user.id if update.effective_user else None)
    if old_path and os.path.exists(old_path):
        os.remove(old_path)

    os.makedirs(DATA_DIR, exist_ok=True)
    user_id = update.effective_user.id if update.effective_user else "default"
    cv_path = os.path.join(DATA_DIR, f"telegram_resume_{user_id}{ext}")
    tg_file = await msg.document.get_file()
    await tg_file.download_to_drive(cv_path)
    context.user_data["last_cv_path"] = cv_path
    _save_cv_path(update.effective_user.id if update.effective_user else None, cv_path)
    try:
        with open(cv_path, "rb") as f:
            cv_bytes = f.read()
        db = DatabaseHandler(Config.MONGO_URI, Config.DB_NAME, Config.COLLECTION_NAME)
        db.save_uploaded_cv(str(user_id), msg.document.file_name or f"resume{ext}", ext, cv_bytes)
        db.close()
    except Exception as e:
        print(f"[Telegram Bot] Failed to save CV to UploadCV: {e}")
    print(f"[Telegram Bot] Saved resume upload: {msg.document.file_name}")
    await msg.reply_text(
        f"✅ <b>Resume saved!</b>\n"
        f"📄 {html.escape(msg.document.file_name or 'resume')}\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Pick your next move:\n\n"
        "• /scrap — Hunt &amp; score jobs\n"
        # "• /scrap_full — Hunt, score &amp; build docs\n"
        "• /ats — Check ATS fit for a JD\n"
        "• /generate — Build docs for a saved job\n\n"
        "💡 <i>Just send any command above — I’ll use this resume!</i>",
        parse_mode=ParseMode.HTML,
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


async def _send_generated_files(msg, job: dict, ats_score, cached_docs: dict | None = None) -> None:
    raw_title = " ".join(str(job.get("title", "Unknown Title")).split())
    raw_company = " ".join(str(job.get("company", "Unknown Company")).split())
    idx = job.get("id") or 1
    folder = os.path.join(RESUMES_DIR, f"{idx}_{sanitize_filename(raw_company)}_{sanitize_filename(raw_title)}")

    job_id = html.escape(str(job.get("id") if job.get("id") is not None else job.get("_id", "?")))
    role = html.escape(raw_title)
    company = html.escape(raw_company)
    location = html.escape(str(job.get("location") or "N/A"))
    raw_url = str(job.get("url") or job.get("link") or "").strip()
    if raw_url:
        link_line = f'    🔗 <a href="{html.escape(raw_url, quote=True)}">View Job</a>'
    else:
        link_line = "    🔗 N/A"

    caption = (
        "✅ <b>Tailored Docs Ready!</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"<b>{job_id}</b>  <b>{role}</b>\n"
        f"    🏢 {company}\n"
        f"    📍 {location}\n"
        f"{link_line}\n\n"
        f"📊 <b>ATS Score:</b> {html.escape(str(ats_score or 'N/A'))}"
    )

    doc_specs = [
        ("tailored_cv.pdf", "resume_pdf"),
        ("tailored_cv.docx", "resume_docx"),
        ("cover_letter.pdf", "cover_letter_pdf"),
        ("cover_letter.docx", "cover_letter_docx"),
    ]

    if cached_docs is not None:
        items = [(fname, bytes(cached_docs[key])) for fname, key in doc_specs if cached_docs.get(key)]
    else:
        items = []
        for fname, key in doc_specs:
            fpath = os.path.join(folder, fname)
            if os.path.exists(fpath):
                with open(fpath, "rb") as rf:
                    items.append((fname, rf.read()))

        # Save newly generated docs to MongoDB DocFiles
        if items and job.get("id") is not None:
            key_by_fname = dict(doc_specs)
            payload = {key_by_fname[fname]: data for fname, data in items}
            def _save_to_db():
                db = DatabaseHandler(Config.MONGO_URI, Config.DB_NAME, Config.COLLECTION_NAME)
                try:
                    db.save_doc_files(
                        job_id=int(job["id"]),
                        title=raw_title,
                        company=raw_company,
                        resume_pdf=payload.get("resume_pdf"),
                        resume_docx=payload.get("resume_docx"),
                        cover_letter_pdf=payload.get("cover_letter_pdf"),
                        cover_letter_docx=payload.get("cover_letter_docx"),
                        dedup_key=job.get("dedup_key"),
                    )
                finally:
                    db.close()
            try:
                await asyncio.to_thread(_save_to_db)
            except Exception as e:
                print(f"[Telegram Bot] Failed to save generated docs to DocFiles: {e}")

    if not items:
        await msg.reply_text(
            caption,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return

    media = []
    files_to_close = []
    tmp_paths = []
    try:
        for i, (fname, data) in enumerate(items):
            with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(fname)[1]) as tmp:
                tmp.write(data)
                tmp_path = tmp.name
            tmp_paths.append(tmp_path)
            f = open(tmp_path, "rb")
            files_to_close.append(f)
            is_last = i == len(items) - 1
            media.append(
                InputMediaDocument(
                    media=f,
                    filename=fname,
                    caption=caption if is_last else None,
                    parse_mode=ParseMode.HTML if is_last else None,
                )
            )
        await msg.reply_media_group(media=media)
    finally:
        for f in files_to_close:
            f.close()


async def _run_scrape(update: Update, context: ContextTypes.DEFAULT_TYPE, no_docs: bool) -> None:
    msg = update.effective_message
    if not msg or not _is_allowed(update):
        return

    text = msg.caption or msg.text or ""
    print(f"[Telegram Bot] Hit: {text}")
    lock: asyncio.Lock = context.bot_data["scrape_lock"]
    if lock.locked():
        await msg.reply_text(
            "⏳ <b>Already hunting!</b>\n"
            "A scrape is currently in progress. Wait for it to finish before starting another.",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        parsed, error = _parse_flag_args(
            text,
            required=("role", "location", "experience"),
            allowed=("--role", "--location", "--experience", "--sources", "--limit"),
        )
    except ValueError as e:
        has_cv = await asyncio.to_thread(_has_uploaded_cv, update.effective_user.id if update.effective_user else None)
        await msg.reply_text(f"Could not parse arguments: {e}\n\n{_usage_text(has_cv)}", parse_mode=ParseMode.HTML)
        return

    if error:
        cmd_name = "/scrap" if no_docs else "/scrap_full"
        has_cv = await asyncio.to_thread(_has_uploaded_cv, update.effective_user.id if update.effective_user else None)
        await msg.reply_text(
            _missing_details_msg(cmd_name, has_cv),
            parse_mode=ParseMode.HTML,
        )
        return

    parsed.setdefault("sources", "linkedin,glassdoor")
    parsed.setdefault("limit", "25")

    cv_path, should_delete, err = await _download_resume(msg, context)
    if err:
        await msg.reply_text(
            "📄 <b>Resume needed!</b>\n"
            "Drop a PDF or Word file first, then run that command again.",
            parse_mode=ParseMode.HTML,
        )
        return

    async with lock:
        mode = "scrape + score only" if no_docs else "scrape + score + generate docs"
        await msg.reply_text(
            f"🔎 <b>Starting {html.escape(mode)}...</b>\n"
            "Scanning listings and scoring matches against your CV ⚡.\n"
            f"{DIVIDER}\n"
            f"<b>Role:</b> {html.escape(parsed['role'])}\n"
            f"<b>Location:</b> {html.escape(parsed['location'])}\n"
            f"<b>Exp:</b> {html.escape(parsed['experience'])}",
            parse_mode=ParseMode.HTML,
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

                def _get_max_id() -> int:
                    db = DatabaseHandler(Config.MONGO_URI, Config.DB_NAME, Config.COLLECTION_NAME)
                    try:
                        doc = db.collection.find_one({}, {"id": 1}, sort=[("id", -1)])
                        return int(doc["id"]) if doc and doc.get("id") is not None else 0
                    finally:
                        db.close()

                max_id_before = await asyncio.to_thread(_get_max_id)
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=PROJECT_ROOT,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, stderr = await proc.communicate()

                if proc.returncode != 0:
                    err_tail = stderr.decode(errors="replace").strip()[-1000:]
                    await msg.reply_text(
                        f"❌ <b>Scrape hit a snag</b>\n"
                        f"Exited with code {proc.returncode}.\n"
                        f"<i>{html.escape(err_tail)}</i>\n"
                        f"{DIVIDER}\n"
                        "💡 <i>Try again in a bit or check /start for valid commands.</i>",
                        parse_mode=ParseMode.HTML,
                    )
                    return

                jobs, _ = await asyncio.to_thread(_fetch_jobs_from_db, int(parsed["limit"]), 0, max_id_before)
            if not jobs:
                await msg.reply_text(
                    f"📭 <b>No New Jobs Scraped</b>\n"
                    f"{DIVIDER}\n"
                    "No new matching roles were found in this run. Use /data to view saved jobs.",
                    parse_mode=ParseMode.HTML,
                )
                return
            for chunk in _format_jobs(jobs):
                await msg.reply_text(
                    chunk,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
        except Exception as e:
            await msg.reply_text(
                f"❌ <b>Scrape Error</b>\n<i>{html.escape(str(e))}</i>",
                parse_mode=ParseMode.HTML,
            )
        finally:
            if should_delete and cv_path and os.path.exists(cv_path):
                os.remove(cv_path)


async def _handle_scrap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _run_scrape(update, context, no_docs=True)


# async def _handle_scrap_full(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
#     await _run_scrape(update, context, no_docs=False)


async def _handle_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg or not _is_allowed(update):
        return

    print(f"[Telegram Bot] Hit: /data {msg.text or ''}")
    tokens = shlex.split(msg.text or "")
    if tokens and tokens[0].startswith("/"):
        tokens = tokens[1:]

    limit = None
    if tokens:
        if len(tokens) == 2 and tokens[0] in ("limit", "--limit"):
            try:
                limit = int(tokens[1])
                if limit < 1:
                    await msg.reply_text(
                        "⚠️ <b>Limit must be at least 1.</b>\n<i>Eg.</i> <code>/data limit 25</code>",
                        parse_mode=ParseMode.HTML,
                    )
                    return
            except ValueError:
                await msg.reply_text(
                    "⚠️ <b>Limit needs to be a number.</b>\n<i>Eg.</i> <code>/data limit 25</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
        else:
            await msg.reply_text(
                "📁 <b>Check saved jobs</b>\n<i>Eg.</i> <code>/data</code> or <code>/data limit 5</code>",
                parse_mode=ParseMode.HTML,
            )
            return

    batch_size = min(limit, 30) if limit is not None else 30
    try:
        async with _typing_indicator(msg.chat):
            jobs, total = await asyncio.to_thread(_fetch_jobs_from_db, batch_size, 0)
        for chunk in _format_jobs(jobs):
            await msg.reply_text(
                chunk,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        shown = len(jobs)
        if total > shown and limit is None:
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("Want to check rest of the jobs?", callback_data=f"data_more:{shown}")]
            ])
            await msg.reply_text(
                "Want to check rest of the jobs?",
                reply_markup=keyboard,
            )
    except Exception as e:
        await msg.reply_text(
            f"❌ <b>DB Error</b>\n<i>{html.escape(str(e))}</i>",
            parse_mode=ParseMode.HTML,
        )


async def _handle_data_more_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not _is_allowed(update):
        return
    await query.answer()
    try:
        skip = int((query.data or "data_more:0").split(":", 1)[1])
    except ValueError:
        skip = 0

    try:
        async with _typing_indicator(query.message.chat):
            jobs, total = await asyncio.to_thread(_fetch_jobs_from_db, 30, skip)
        if not jobs:
            await query.message.reply_text("✅ <b>No more jobs left.</b>", parse_mode=ParseMode.HTML)
            return
        for chunk in _format_jobs(jobs):
            await query.message.reply_text(
                chunk,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        next_skip = skip + len(jobs)
        if total > next_skip:
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("Want to check rest of the jobs?", callback_data=f"data_more:{next_skip}")]
            ])
            await query.message.reply_text(
                "Want to check rest of the jobs?",
                reply_markup=keyboard,
            )
    except Exception as e:
        await query.message.reply_text(
            f"❌ <b>DB Error</b>\n<i>{html.escape(str(e))}</i>",
            parse_mode=ParseMode.HTML,
        )


async def _handle_generate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg or not _is_allowed(update):
        return

    text = msg.caption or msg.text or ""
    print(f"[Telegram Bot] Hit: {text}")
    tokens = shlex.split(text)
    if tokens and tokens[0].startswith("/"):
        tokens = tokens[1:]

    if len(tokens) == 2 and tokens[0] in ("id", "--id"):
        raw_id = tokens[1]
    elif len(tokens) == 1 and tokens[0].isdigit():
        raw_id = tokens[0]
    else:
        has_cv = await asyncio.to_thread(_has_uploaded_cv, update.effective_user.id if update.effective_user else None)
        await msg.reply_text(_missing_generate_msg(has_cv), parse_mode=ParseMode.HTML)
        return

    try:
        job_id = int(raw_id)
    except ValueError:
        await msg.reply_text(
            "⚠️ <b>Job ID needs to be a number.</b>\n<i>Eg.</i> <code>/generate id 12</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    job = await asyncio.to_thread(_fetch_job_by_id, job_id)
    if not job:
        await msg.reply_text(
            f"❌ <b>Job ID {job_id} not found</b>\n\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Check /data for valid job IDs, then try again:\n"
            "<code>/generate id 12</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    # Check DocFiles first — reuse existing files without regenerating
    try:
        async with _typing_indicator(msg.chat):
            def _fetch_existing_docs(jid: int):
                db = DatabaseHandler(Config.MONGO_URI, Config.DB_NAME, Config.COLLECTION_NAME)
                try:
                    return db.get_doc_files(jid)
                finally:
                    db.close()

            cached = await asyncio.to_thread(_fetch_existing_docs, job_id)
            if cached and any(cached.get(k) for k in ("resume_pdf", "resume_docx", "cover_letter_pdf", "cover_letter_docx")):
                await _send_generated_files(msg, job, job.get("ats_score"), cached_docs=cached)
                return
    except Exception as e:
        print(f"[Telegram Bot] DocFiles cache check failed: {e}")

    cv_path, should_delete, err = await _download_resume(msg, context)
    if err:
        await msg.reply_text(
            "📄 <b>Resume needed!</b>\n"
            "Drop a PDF or Word file first, then send /generate again.",
            parse_mode=ParseMode.HTML,
        )
        return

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
        await msg.reply_text(
            f"❌ <b>Generation Error</b>\n<i>{html.escape(str(e))}</i>",
            parse_mode=ParseMode.HTML,
        )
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
        has_cv = await asyncio.to_thread(_has_uploaded_cv, update.effective_user.id if update.effective_user else None)
        await msg.reply_text(_missing_ats_msg(has_cv), parse_mode=ParseMode.HTML)
        return

    cv_path, should_delete, err = await _download_resume(msg, context)
    if err:
        await msg.reply_text(
            "📄 <b>Resume needed!</b>\n"
            "Drop a PDF or Word file first, then send /ats again.",
            parse_mode=ParseMode.HTML,
        )
        return

    first_line, _, rest = body.partition("\n")
    if "|" in first_line:
        parts = [p.strip() for p in first_line.split("|")]
        title = parts[0] if len(parts) >= 1 and parts[0] else "Custom Job"
        company = parts[1] if len(parts) >= 2 and parts[1] else "Unknown Company"
        location = parts[2] if len(parts) >= 3 else ""
        about_job = rest.strip() or body
    else:
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        company_match = re.search(r"(?im)^company\s*:\s*(.+)$", body)
        title_match = re.search(r"(?im)^(?:title|role|position)\s*:\s*(.+)$", body)
        location_match = re.search(r"(?im)^location\s*:\s*(.+)$", body)

        company = company_match.group(1).strip() if company_match else "Unknown Company"
        location = location_match.group(1).strip() if location_match else ""
        if title_match:
            title = title_match.group(1).strip()
        else:
            title = next(
                (line for line in lines if not re.match(r"(?i)^(company|location)\s*:", line)),
                "Custom Job",
            )
        about_job = body

    job = {
        "id": 0,
        "title": title,
        "company": company,
        "location": location,
        "about_job": about_job,
        "url": "",
    }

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
        explanation_parts = [
            p.strip()
            for p in re.split(r"(?<=[.!?])\s+|\n+", (explanation or "").strip())
            if p.strip()
        ]
        bullets = "\n".join(f"• {html.escape(p)}" for p in explanation_parts) or "• N/A"

        await msg.reply_text(
            f"📊 <b>ATS / Match Score:</b> {html.escape(str(score))}/10\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🏢 <b>{html.escape(company)}</b>\n"
            f"🎯 {html.escape(title)}\n\n"
            "<b>Description:</b>\n"
            f"{bullets}",
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
    except Exception as e:
        if should_delete and cv_path and os.path.exists(cv_path):
            os.remove(cv_path)
        await msg.reply_text(
            f"❌ <b>ATS Error</b>\n<i>{html.escape(str(e))}</i>",
            parse_mode=ParseMode.HTML,
        )


async def _handle_generate_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not _is_allowed(update):
        return
    await query.answer()

    token = (query.data or "").removeprefix("gen:")
    entry = context.bot_data.get("pending_ats", {}).pop(token, None)
    if not entry:
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            "⌛ <b>This button expired.</b>\n"
            "Run /ats again with the job description to generate fresh docs.",
            parse_mode=ParseMode.HTML,
        )
        return

    cv_path = entry["cv_path"]
    should_delete = entry.get("should_delete", False)
    job = entry["job"]
    await query.edit_message_reply_markup(reply_markup=None)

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
        await query.message.reply_text(
            f"❌ <b>Generation Error</b>\n<i>{html.escape(str(e))}</i>",
            parse_mode=ParseMode.HTML,
        )
    finally:
        if should_delete and cv_path and os.path.exists(cv_path):
            os.remove(cv_path)


async def _handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg or not _is_allowed(update):
        return
    has_cv = await asyncio.to_thread(_has_uploaded_cv, update.effective_user.id if update.effective_user else None)
    await msg.reply_text(_usage_text(has_cv), parse_mode=ParseMode.HTML)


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
    # app.add_handler(CommandHandler("scrap_full", _handle_scrap_full))
    app.add_handler(CommandHandler("data", _handle_data))
    app.add_handler(CommandHandler("generate", _handle_generate))
    app.add_handler(CommandHandler("ats", _handle_ats))
    app.add_handler(CallbackQueryHandler(_handle_data_more_callback, pattern=r"^data_more:"))
    app.add_handler(CallbackQueryHandler(_handle_generate_callback, pattern=r"^gen:"))

    # Handle document attachments whose caption starts with a command
    # app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/scrap_full\b"), _handle_scrap_full))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/scrap\b"), _handle_scrap))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/generate\b"), _handle_generate))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/ats\b"), _handle_ats))
    app.add_handler(MessageHandler(filters.Document.ALL, _handle_resume_upload))

    print("[Telegram Bot] Listening for commands (/scrap, /data, /ats, /generate)... Press Ctrl+C to stop.")
    app.run_polling()
