# Telegram Bot Messages (`src/telegram_bot.py`)

| Line | Style | Message | Use Case |
|---:|---|---|---|
| 82 | HTML | `_missing_details_msg(cmd_name, has_cv)` — `⚡ Almost there! Just need three quick details...` | Shown when `/scrap` or `/scrap_full` is missing `role`, `location`, or `experience`. Dynamically adds resume reminder only if `UploadCV` is empty. |
| 97 | HTML | `_missing_ats_msg(has_cv)` — `⚡ Almost there! Just need the job description...` | Shown when `/ats` is missing a job description (or resume if `UploadCV` is empty). |
| 120 | HTML | `_missing_generate_msg(has_cv)` — `⚡ Almost there! Just need the Job ID...` | Shown when `/generate` is missing a job ID (or resume if `UploadCV` is empty). |
| 142 | HTML | `_usage_text(has_cv)` — `🚀 Next Job — Your AI Career Scout...` | Main help/welcome message for `/start`. Dynamically hides "Step 1: Drop your resume" if a CV is already in `UploadCV`. |
| 348 | HTML | `✅ Resume saved! ...` | Confirmation after user uploads a PDF/DOCX resume to Telegram (and `UploadCV`). |
| 454 | HTML | `✅ Tailored Docs Ready! ...` | Fallback text caption when generated/cached doc binaries are empty. (Otherwise sent as caption on the grouped PDF/DOCX files.) |
| 496 | Plain | `A scrape is already running. Wait for it to finish.` | Shown when user triggers `/scrap` or `/scrap_full` while another scrape is in progress. |
| 507 | Mixed | `Could not parse arguments: {e}\n\n{_usage_text(has_cv)}` | Shown when command arguments for `/scrap` or `/scrap_full` cannot be parsed. |
| 513 | HTML | `_missing_details_msg(cmd_name, has_cv)` | Shown when `/scrap` or `/scrap_full` lacks required `role`, `location`, or `experience`. |
| 524 | Plain | `📄 I just need your resume! Upload a PDF or Word file first, then run that again.` | Shown when `/scrap` or `/scrap_full` runs with no attached, local, or `UploadCV` resume. |
| 529 | Plain | `Starting ({mode})...` | Status message sent when a `/scrap` or `/scrap_full` run begins. |
| 559 | Plain | `Failed (exit {proc.returncode}):\n{err_tail}` | Error message when the scraper subprocess exits with a non-zero code. |
| 564 | HTML | `chunk` (formatted job list) | Sends matched jobs in chunks after `/scrap` finishes. |
| 570 | Plain | `Error: {e}` | Unexpected exception during `/scrap` or `/scrap_full`. |
| 600 | Plain | `Limit must be at least 1.` | Shown when `/data limit 0` or negative number is sent. |
| 603 | Plain | `Limit must be a number.` | Shown when `/data limit abc` (non-numeric) is sent. |
| 606 | Plain | `Try: /data or /data limit 5` | Shown when `/data` receives invalid arguments. |
| 613 | HTML | `chunk` (formatted job list) | Sends saved jobs from MongoDB in chunks for `/data`. |
| 619 | Plain | `DB Error: {e}` | Shown when fetching jobs for `/data` fails. |
| 639 | HTML | `_missing_generate_msg(has_cv)` | Shown when `/generate` has invalid or missing job ID syntax. |
| 645 | Plain | `Job ID must be a number.` | Shown when `/generate id <non-number>` is sent. |
| 650 | HTML | `❌ Job ID {job_id} not found...` | Shown when `/generate` is called with an ID that doesn't exist in `jobScraper`. |
| 678 | Plain | `📄 I just need your resume! Upload a PDF or Word file first, then send /generate again.` | Shown when `/generate` has no cached `DocFiles` and no resume in attachment, local disk, or `UploadCV`. |
| 693 | Plain | `Generation error: {e}` | Unexpected exception during `/generate`. |
| 709 | HTML | `_missing_ats_msg(has_cv)` | Shown when `/ats` is sent without a job description. |
| 714 | Plain | `📄 I just need your resume! Upload a PDF or Word file first, then send /ats again.` | Shown when `/ats` runs with no attached, local, or `UploadCV` resume. |
| 775 | HTML | `📊 ATS / Match Score: {score}/10...` | Displays the ATS evaluation result for `/ats`. |
| 788 | Plain | `ATS Error: {e}` | Unexpected exception during `/ats`. |
| 801 | Plain | `This request expired. Send /ats again.` | Shown when user clicks an inline "Generate" button from an old/expired `/ats` result. |
| 821 | Plain | `Generation error: {e}` | Unexpected exception when generating docs from the `/ats` inline button callback. |
| 832 | HTML | `_usage_text(has_cv)` | Response to `/start` command. |
