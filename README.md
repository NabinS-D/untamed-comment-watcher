# Untamed Habits Comment Watcher

Automated GitHub Action that sweeps the **Untamed Habits** Facebook Page (`1465237933346017`) every 10 minutes:
- Adds a playful, human, emoji-rich first-comment on new posts & reels.
- Replies to user comments (up to 2 turns per thread) using full post context + the commenter's exact words.
- Skips link spam, caps replies per user per day (`3`), avoids repetitive openers, and only commits `state/` when actions happen (or once every 24h).

## GitHub Setup
1. Create a private GitHub repo (e.g., `NabinS-D/untamed-comment-watcher`) and push this folder.
2. Add **Repository Secrets** (`Settings -> Secrets and variables -> Actions -> Secrets`):
   - `FB_PAGE_TOKEN` — long-lived Page Access Token for Untamed Habits
   - `FB_PAGE_ID` — `1465237933346017`
   - `GEMINI_API_KEY` — your Gemini API key
3. Add **Repository Variable** (`Settings -> Secrets and variables -> Actions -> Variables`):
   - `DRY_RUN` = `1` for your first test run via **Actions -> Run workflow**, then flip to `0` to go live.
