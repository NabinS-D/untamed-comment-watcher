#!/usr/bin/env python3
"""Untamed Habits comment watcher.

Sweeps the Untamed Habits Facebook Page every 10 minutes (GitHub Actions cron +
optional external dispatch) and:
1. Adds 1 lively, human, playful first-comment on any new post, video, or reel
   that does not yet have a Page comment.
2. Replies to user comments in an authentic, exciting, engaging human voice
   with natural emojis — grounded in BOTH the commenter's exact words AND the
   full main post context.
3. Supports up to 2 Page replies per user thread (initial reply + 1 final
   follow-up if the user replies back in that thread), then stops forever.

State is persisted by committing state/ back to the repo ONLY when actions
occur (or once every 24h for the dashboard heartbeat), avoiding empty commit spam.

Environment:
    FB_PAGE_TOKEN                (required) Page access token
    FB_PAGE_ID                   (optional) defaults to 1465237933346017
    FB_GRAPH_VERSION             (optional) defaults to v27.0
    GEMINI_API_KEY               (required unless DRY_RUN=1 and no comments needed)
    GEMINI_MODEL                 (optional) defaults to gemini-3.5-flash-lite
    GEMINI_FALLBACK_MODEL        (optional) defaults to gemini-2.5-flash
    DRY_RUN                      "1" = report only, never POST to Facebook (default "1")
    IGNORE_USER_IDS              (optional) comma-separated FB user/page IDs to ignore
    MAX_REPLIES_PER_USER_PER_DAY (optional) defaults to 3
"""

import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

FB_GRAPH_VERSION = os.environ.get("FB_GRAPH_VERSION", "v27.0").strip() or "v27.0"
GRAPH = f"https://graph.facebook.com/{FB_GRAPH_VERSION}"

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"


def _gemini_url(model: str) -> str:
    return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


PAGE_NAME = "Untamed Habits"
PAGE_ID = os.environ.get("FB_PAGE_ID", "1465237933346017").strip() or "1465237933346017"
TOKEN = os.environ.get("FB_PAGE_TOKEN", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
DRY_RUN = os.environ.get("DRY_RUN", "1") == "1"
IGNORE_USER_IDS = {
    x.strip() for x in os.environ.get("IGNORE_USER_IDS", "").split(",") if x.strip()
}
MAX_REPLIES_PER_USER_PER_DAY = int(os.environ.get("MAX_REPLIES_PER_USER_PER_DAY", "3") or "3")

WINDOW_DAYS = 30
MAX_FIRST_COMMENTS = 5
MAX_REPLIES = 15
MAX_REPLIES_PER_THREAD = 2
MAX_PAGES = 4
POSTS_PAGE_LIMIT = 25
COMMENTS_PAGE_LIMIT = 50
MAX_REPLIED_MEMORY = 2000
MAX_REGISTRY_ENTRIES = 1000
DASHBOARD_HEARTBEAT_HOURS = 24

HIDDEN_MIN_CHARS = 4
_HAS_URL = re.compile(
    r"https?://|www\.|\b\w+\.(com|net|org|io|co|xyz|info|biz)/|\bt\.me/|\bwa\.me/",
    re.IGNORECASE,
)
REQUEST_TIMEOUT = 25
GRAPH_RETRIES = 3
GEMINI_RETRIES = 3
CTA_MEMORY = 5
OPENER_MEMORY = 8
MAX_WORDS = 65

STATE_DIR = Path(__file__).parent / "state"
STATE_FILE = STATE_DIR / "state.json"
REGISTRY_FILE = STATE_DIR / "posted_registry.json"
PUBLISHED_JSON = STATE_DIR / "published_posts.json"
PUBLISHED_MD = STATE_DIR / "PUBLISHED_POSTS.md"

CTA_VARIANTS = [
    "Follow Untamed Habits for daily wild moments 🐾",
    "More wild animal chaos tomorrow 😂🦊",
    "New animal moments drop daily 🌿✨",
    "Follow along for your daily wildlife fix 🦝🔥",
    "Daily funny animals — hit follow 👇🐾",
    "Follow for more untamed moments 🦆✨",
]

ANTI_SLOP = (
    "Never use robotic AI phrases or cliché openers: delve, unlock, unleash, "
    "game-changer, cutting-edge, harness, elevate, tapestry, realm, "
    "'isn't just X, it's Y', 'this changes everything', 'here's the thing', "
    "'nailed it', 'spot on', 'great point', 'fascinating point', "
    "'thank you so much', 'thanks so much', 'glad you liked', 'so glad you enjoyed', "
    "'appreciate that', 'it is wild how/that', 'nature always surprises us', "
    "'totally,' as an opener."
)

_ANTI_SLOP_RE = re.compile(
    r"\b(delve|unlock|unleash|game-changer|cutting-edge|harness|elevate|tapestry|realm)\b"
    r"|isn['’]t just\b.{1,60}\bit['’]s\b"
    r"|this changes everything"
    r"|here['’]s the thing"
    r"|it['’]?s?\s+(?:is\s+)?wild\s+(?:that|how|to think)"
    r"|nature always surprises us"
    r"|thank you so much"
    r"|thanks so much"
    r"|that is such a fascinating point"
    r"|^\s*(?:spot on|nailed it|you nailed|glad you liked|so glad you enjoyed|appreciate that|great point|totally(?=[,!]))\b",
    re.IGNORECASE,
)

_HAS_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "]",
    flags=re.UNICODE,
)


class SweepError(Exception):
    pass


# ---------------------------------------------------------------- Graph API

def _request_json(req: urllib.request.Request, label: str, retryable: bool = True) -> dict:
    attempts = GRAPH_RETRIES if retryable else 1
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read().decode())
            except Exception:
                payload = {}
            err = (payload.get("error") or {})
            code = err.get("code")
            msg = err.get("message", str(e))
            if code in (190, 102, 10):
                raise SweepError(f"TOKEN/PERMISSION ERROR (code {code}): {msg}")
            if code in (4, 17):
                raise SweepError(f"RATE LIMITED (code {code}): {msg}")
            if e.code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                time.sleep(2 ** (attempt + 1) + random.uniform(0.2, 0.8))
                continue
            raise SweepError(f"Graph API error on {label}: {msg}")
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt + 1 < attempts:
                time.sleep(2 ** (attempt + 1) + random.uniform(0.2, 0.8))
                continue
            raise SweepError(f"Network error on {label}: {e}")
    raise SweepError(f"Graph API failed after retries on {label}")


def graph(method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
    params = dict(params or {})
    params["access_token"] = TOKEN
    url = f"{GRAPH}/{path}?{urllib.parse.urlencode(params)}"
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    return _request_json(req, f"{method} /{path}", retryable=(method == "GET"))


def graph_paginated(path: str, params: dict | None = None, max_pages: int = MAX_PAGES, stop_if=None) -> list[dict]:
    items: list[dict] = []
    data = graph("GET", path, params=params)
    for page_idx in range(max_pages):
        batch = data.get("data", [])
        items.extend(batch)
        if stop_if and batch and stop_if(batch):
            break
        next_url = (data.get("paging") or {}).get("next")
        if not next_url or page_idx + 1 >= max_pages:
            break
        req = urllib.request.Request(next_url, method="GET")
        data = _request_json(req, f"GET {path} page {page_idx + 2}", retryable=True)
    return items


# ---------------------------------------------------------------- Gemini

def _clean_generated_text(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"(?m)^#{1,6}\s+", "", text)
    text = re.sub(r"\s+\n", "\n", text).strip()
    return text


def _has_complete_ending(text: str) -> bool:
    s = text.rstrip()
    if not s:
        return False
    if s[-1] in (".", "!", "?", "…", "।", ")", '"', "'"):
        return True
    if _HAS_EMOJI_RE.search(s[-2:]):
        return True
    return False


def _validate_generated_text(text: str, finish_reason: str, require_emoji: bool = True) -> str | None:
    if finish_reason == "MAX_TOKENS":
        return "hit MAX_TOKENS (truncated output)"
    if len(text) < 15:
        return "too short"
    words = text.split()
    if len(words) > MAX_WORDS:
        return f"too long ({len(words)} words > {MAX_WORDS})"
    if text[-1] in (",", ";", ":", "-", "—"):
        return f"ends with incomplete punctuation ({text[-1]!r})"
    if not _has_complete_ending(text):
        return "looks truncated (missing terminal punctuation or emoji)"
    if _ANTI_SLOP_RE.search(text):
        return "matched banned AI-slop phrase"
    if require_emoji and not _HAS_EMOJI_RE.search(text):
        return "missing natural emoji"
    return None


def _call_gemini_once(prompt: str, model: str) -> tuple[str, str]:
    if not GEMINI_KEY:
        raise SweepError("GEMINI_API_KEY missing but a comment needs to be written")
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.92, "maxOutputTokens": 800},
    }
    req = urllib.request.Request(
        f"{_gemini_url(model)}?key={urllib.parse.quote(GEMINI_KEY)}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    last_err: Exception | None = None
    for attempt in range(GEMINI_RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                out = json.loads(resp.read().decode())
            break
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt + 1 < GEMINI_RETRIES:
                time.sleep(2 ** (attempt + 1) + random.uniform(0.2, 0.7))
                continue
            raise SweepError(f"Gemini ({model}) HTTP {e.code}: {e.reason}")
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
            if attempt + 1 < GEMINI_RETRIES:
                time.sleep(2 ** (attempt + 1) + random.uniform(0.2, 0.7))
                continue
            raise SweepError(f"Gemini ({model}) network error: {last_err}")

    try:
        cand = out["candidates"][0]
        parts = cand["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
        finish_reason = cand.get("finishReason", "")
    except (KeyError, IndexError, TypeError):
        raise SweepError(f"Gemini ({model}) returned no text: {json.dumps(out)[:300]}")
    return _clean_generated_text(text), finish_reason


def gemini(prompt: str, require_emoji: bool = True) -> str:
    models = [GEMINI_MODEL]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
        models.append(GEMINI_FALLBACK_MODEL)

    last_reason = "unknown"
    for model in models:
        for attempt in range(2):
            extra = "" if attempt == 0 else (
                "\n\nIMPORTANT RETRY NOTE: Previous draft failed quality check "
                f"({last_reason}). Write 1–2 complete, natural, fun, exciting human "
                "plain-text sentences with 1–2 fitting emojis, ending cleanly with "
                "punctuation or an emoji. Zero AI-cliché openers."
            )
            try:
                text, finish_reason = _call_gemini_once(prompt + extra, model=model)
            except SweepError as e:
                last_reason = str(e)
                break
            reason = _validate_generated_text(text, finish_reason, require_emoji=require_emoji)
            if not reason:
                return text
            last_reason = f"{model}: {reason}"
    raise SweepError(f"Gemini output failed validation after retries/fallback: {last_reason}")


VOICE_RULES = f"""You are the real human creator behind the Facebook page "{PAGE_NAME}".
Write comments the way a genuinely excited, witty, warm animal-lover talks
with friends in a comment section — NEVER like an AI bot, corporate brand,
or stiff narrator.

STYLE & ENERGY:
- Playful, lively, warm, and genuinely engaging — celebrate clever wildlife,
  funny animal attitude, and chaotic pet/nature habits.
- Always include 1–2 fitting emojis naturally (never spam 4+ emojis in a row).
- PLAIN TEXT ONLY: Facebook comments do NOT render Markdown — never use
  *asterisks*, #hashes, backticks, or underscores.
- Keep it punchy: 1–2 crisp, complete sentences (roughly 12–42 words total).
- Only mention animal facts you are 100% sure of — never invent fake statistics.
- {ANTI_SLOP}
- Never guess or invent a person's name when Commenter is "a viewer".
- Never mention view counts, "viral", or reposting."""


def _openers_block(recent_openers: list[str] | None) -> str:
    if not recent_openers:
        return ""
    recent_slice = recent_openers[-OPENER_MEMORY:]
    sample = ", ".join(f'"{o}"' for o in recent_slice)
    first_words = []
    for o in recent_slice[-3:]:
        w = o.split()[0] if o.split() else ""
        if w and w not in first_words:
            first_words.append(w)
    fw_note = (
        f" Also do NOT start your first word with: {', '.join(repr(w) for w in first_words)}."
        if first_words
        else ""
    )
    return f"\nVARIETY RULE — Do NOT start with any of these recently used openings: {sample}.{fw_note}\n"


def _extract_opener(text: str) -> str:
    words = re.findall(r"[A-Za-z0-9'’]+", text)
    return " ".join(words[:3]) if words else text[:20]


def _format_comment_cta(text: str, cta: str) -> str:
    """Place the follow CTA cleanly on its own line with no stray '/' or '|' separator."""
    cleaned = re.sub(r"\s*[/|]\s*(?=" + re.escape(cta[:16]) + r")", "\n", text)
    if cta in cleaned:
        idx = cleaned.find(cta)
        body = cleaned[:idx].rstrip(" /|-—\n")
        tail = cleaned[idx:].strip()
        if body:
            return f"{body}\n{tail}"
    return cleaned


def write_comment(caption: str, post_kind: str, cta: str, recent_openers: list[str] | None = None) -> str:
    caption = (caption or "")[:1500] or "(no caption — keep it fun and broadly about clever/funny animals)"
    prompt = f"""{VOICE_RULES}
{_openers_block(recent_openers)}
TASK: Write ONE standalone first-comment on this new {PAGE_NAME} {post_kind} engineered to spark actual human replies.
- Sentence 1: Jump straight into a funny reaction, playful animal inner monologue, or surprising behavior detail tied directly to the post below (1–2 natural emojis).
- Sentence 2: End with ONE punchy, low-friction opinion or A-vs-B debate question that takes 2 seconds to answer (e.g., "Team A or Team B?", "Rate this 1–10?", "Instinct or pure genius?", "Would you run or stay?"). NEVER ask passive yes/no trivia like "Did you know...?" or "Have you ever seen...?".
- 1–2 short, complete sentences total, plain text.
- Put this follow line on a new line at the end (NEVER put "/" or "|" before it):
{cta}

MAIN POST CONTEXT ({post_kind}):
\"\"\"{caption}\"\"\"

Reply with ONLY the comment text."""
    return _format_comment_cta(gemini(prompt, require_emoji=True), cta)


def write_reply(
    caption: str,
    post_kind: str,
    user_comment: str,
    commenter_name: str,
    thread_history: list[tuple[str, str]] | None = None,
    reply_turn: int = 1,
    recent_openers: list[str] | None = None,
) -> str:
    caption = (caption or "")[:1500] or "(no caption)"
    user_comment = (user_comment or "")[:600]
    history_block = ""
    if thread_history:
        formatted = "\n".join(f"- {who}: \"{msg[:240]}\"" for who, msg in thread_history[-4:])
        history_block = f"\nEARLIER IN THIS THREAD (do NOT repeat jokes or points already used):\n{formatted}\n"

    turn_note = (
        "This is your FINAL follow-up reply in this thread (turn 2 of 2). React "
        "like a real person continuing a fun chat, drop one quick witty nod or "
        "funny punchline tied to what they just said, and wrap it up cleanly."
        if reply_turn >= 2
        else "This is your first reply to them. Make it lively, warm, and genuinely "
        "engaging — if it feels natural, toss in a quick playful question or "
        "funny twist that invites them to reply back!"
    )

    if re.search(r"\w", user_comment):
        task = f"""TASK: Reply to this Facebook comment as the human creator behind {PAGE_NAME}.
{turn_note}

HOW TO BALANCE COMMENT + POST CONTEXT:
1. READ THE COMMENTER'S EXACT WORDS FIRST: Directly react to their specific
   joke, story, question, or animal observation — never give a generic reply.
2. CONNECT IT TO THE MAIN POST: Use the full main post context below so your
   reply fits the exact animal and moment in the post.
3. SOUND 100% HUMAN & EXCITING: Conversational rhythm, real humor, 1–2 fitting
   emojis, 1–2 crisp sentences. If they wrote in Hindi, Hinglish, Spanish, or
   another language, reply naturally in that exact same language/style!
4. NO SPAM CTAs: Never tack "Follow our page" onto a reply — keep it pure
   human conversation."""
        comment_block = f"Commenter: {commenter_name}\nTheir comment: \"{user_comment}\""
    else:
        task = f"""TASK: The commenter left a reaction-only comment (emoji, sticker, GIF, or photo — no words).
- NEVER pretend they wrote a sentence.
- Give a warm, playful human nod to their reaction + ONE funny or clever remark
  tied specifically to the animal moment in the main post below.
- Include 1–2 fitting emojis, 1–2 crisp sentences, zero "follow us" CTA spam."""
        comment_block = f"Commenter: {commenter_name}\nTheir comment: (reaction only — no text)"

    prompt = f"""{VOICE_RULES}
{_openers_block(recent_openers)}
{task}
{history_block}
{comment_block}

MAIN POST CONTEXT ({post_kind}):
\"\"\"{caption}\"\"\"

Reply with ONLY the reply text."""
    return gemini(prompt, require_emoji=True)


# ---------------------------------------------------------------- State

def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def pick_cta(state: dict) -> str:
    recent = state.get("recent_ctas", [])
    fresh = [c for c in CTA_VARIANTS if c not in recent]
    if not fresh:
        fresh = CTA_VARIANTS[:]
        state["recent_ctas"] = []
    cta = random.choice(fresh)
    state["recent_ctas"] = (recent + [cta])[-CTA_MEMORY:]
    return cta


def record_opener(state: dict, text: str) -> None:
    opener = _extract_opener(text)
    if not opener:
        return
    recent = state.setdefault("recent_openers", [])
    recent.append(opener)
    state["recent_openers"] = recent[-OPENER_MEMORY:]


def render_published_md(published_list, stats, activity) -> str:
    first, replies, hidden, errors = stats
    lines = [
        f"# {PAGE_NAME} — Published Posts Dashboard",
        "",
        f"_Auto-generated by the comment-watcher sweep. Latest update (UTC): "
        f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} — "
        f"first comments: {first} | replies: {replies} | hidden skipped: {hidden} | errors: {errors}_",
        "",
        f"## Published posts & reels (last {WINDOW_DAYS} days)",
        "",
        "| Post / Reel | Published (UTC) | Type | Page first-comment | Top-level comments |",
        "|---|---|---|---|---|",
    ]
    for p in published_list:
        cap = p["caption"].replace("\n", " ").replace("|", "/") or "(no caption)"
        link = f"[{cap}]({p['permalink']})" if p["permalink"] else cap
        created = p["created_time"].replace("T", " ")[:16]
        fc = "yes" if p["page_first_comment"] else ("—" if not p["scanned"] else "NO")
        lines.append(f"| {link} | {created} | {p['kind']} | {fc} | {p['top_level_comments']} |")

    lines += ["", "## Recent user comments (newest per post, max 5)", ""]
    any_comments = False
    for p in published_list:
        for uc in p["user_comments"]:
            any_comments = True
            when = uc["created_time"].replace("T", " ")[:16]
            msg = uc["message"].replace("\n", " ").replace("|", "/")
            lines.append(f"- `{when}` **{uc['name'] or '(hidden)'}** on {p['kind']} {p['id']}: {msg}")
    if not any_comments:
        lines.append(f"- (none in the last {WINDOW_DAYS} days)")

    lines += ["", "## Watcher activity log (latest 20 actions)", ""]
    if not activity:
        lines.append("- (no actions recorded yet)")
    for a in activity:
        ts = a.get("ts", "")[:16].replace("T", " ")
        kind = "FIRST COMMENT" if a.get("type") == "first_comment" else "REPLY"
        text = (a.get("text") or "").replace("\n", " ")
        lines.append(f"- `{ts}` **{kind}** on `{a.get('target', '')}`: {text}")

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- Sweep

def _parse_dt(dt_str: str) -> datetime | None:
    if not dt_str:
        return None
    try:
        return datetime.strptime(dt_str, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        try:
            dt = datetime.fromisoformat(dt_str)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def created_within(dt_str: str) -> bool:
    dt = _parse_dt(dt_str)
    if dt is None:
        return False
    return dt >= datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)


def seed_state(state: dict, registry: list[dict]) -> None:
    first_commented = state.setdefault("first_commented_posts", {})
    replied_ids = state.setdefault("replied_comment_ids", {})
    state.setdefault("thread_reply_counts", {})
    if not state.get("_seeded_v2"):
        for entry in registry:
            tgt = entry.get("target")
            if not tgt:
                continue
            cid = entry.get("comment_id") or "seeded"
            if entry.get("type") == "first_comment":
                first_commented.setdefault(tgt, cid)
            elif entry.get("type") == "reply":
                replied_ids.setdefault(tgt, cid)
        state["_seeded_v2"] = True


def _trim_dict(d: dict, limit: int = MAX_REPLIED_MEMORY) -> None:
    if len(d) > limit:
        excess = len(d) - limit
        for k in list(d.keys())[:excess]:
            del d[k]


def _is_eligible_comment(msg: str, frm: dict) -> tuple[bool, bool]:
    frm_id = (frm or {}).get("id")
    cleaned = (msg or "").strip()

    if frm_id and frm_id in IGNORE_USER_IDS:
        return False, False
    if _HAS_URL.search(cleaned):
        return False, (not bool(frm_id))

    if frm_id:
        return True, False
    if len(cleaned) < HIDDEN_MIN_CHARS or not re.search(r"\w", cleaned):
        return False, True
    return True, False


def _format_speaker(frm: dict) -> str:
    frm_id = (frm or {}).get("id")
    if frm_id == PAGE_ID:
        return PAGE_NAME
    return (frm or {}).get("name") or "Viewer"


def _human_sleep() -> None:
    if not DRY_RUN:
        time.sleep(random.uniform(2.5, 5.5))


def main() -> int:
    if not TOKEN:
        print("FATAL: FB_PAGE_TOKEN not set")
        return 2

    now_utc = datetime.now(timezone.utc)
    today_key = now_utc.strftime("%Y-%m-%d")
    print(f"=== {PAGE_NAME} sweep | DRY_RUN={DRY_RUN} | model={GEMINI_MODEL} | {now_utc.isoformat()}")

    me = graph("GET", "me", {"fields": "id,name"})
    if me.get("id") != PAGE_ID:
        print(f"FATAL: token resolves to {me.get('id')} ({me.get('name')}), expected {PAGE_ID}")
        return 2
    print(f"[health] OK: {me.get('name')} ({me.get('id')})")

    items: dict[str, dict] = {}
    for kind, edge in (("post", "posts"), ("reel", "video_reels")):
        fields = "id,permalink_url,created_time,message,description" if kind == "reel" \
            else "id,permalink_url,created_time,message"
        try:
            batch = graph_paginated(
                f"{PAGE_ID}/{edge}",
                {"fields": fields, "limit": POSTS_PAGE_LIMIT},
                stop_if=lambda rows: all(not created_within(r.get("created_time", "")) for r in rows),
            )
        except SweepError as e:
            print(f"[warn] could not list {edge}: {e}")
            continue
        for it in batch:
            if "/reel/" in (it.get("permalink_url") or ""):
                it["_kind"] = "reel"
            else:
                it["_kind"] = kind
            reel_match = re.search(r"/reel/(\d+)", it.get("permalink_url") or "")
            key = reel_match.group(1) if reel_match else it["id"].split("_", 1)[-1]
            link = it.get("permalink_url") or ""
            if link.startswith("/"):
                it["permalink_url"] = f"https://www.facebook.com{link}"
            items.setdefault(key, it)

    recent = [it for it in items.values() if created_within(it.get("created_time", ""))]
    recent.sort(key=lambda x: x.get("created_time", ""), reverse=True)
    print(f"[items] {len(items)} fetched, {len(recent)} within {WINDOW_DAYS} days")

    state = load_json(STATE_FILE, {"recent_ctas": []})
    registry = load_json(REGISTRY_FILE, [])
    seed_state(state, registry)
    first_commented = state["first_commented_posts"]
    replied_ids = state["replied_comment_ids"]
    thread_counts = state["thread_reply_counts"]
    thread_last_ts = state.setdefault("thread_last_reply", {})
    user_daily = state.setdefault("user_daily_replies", {})
    for k in list(user_daily.keys()):
        if not k.startswith(f"{today_key}:"):
            del user_daily[k]

    posted_first, posted_replies, hidden, errors = 0, 0, 0, 0
    actions: list[str] = []

    def caption_of(it: dict) -> str:
        return it.get("message") or it.get("description") or ""

    published: dict[str, dict] = {}
    for it in items.values():
        published[it["id"]] = {
            "id": it["id"],
            "kind": it.get("_kind", "post"),
            "created_time": it.get("created_time", ""),
            "permalink": it.get("permalink_url", ""),
            "caption": caption_of(it)[:140],
            "scanned": False,
            "page_first_comment": it["id"] in first_commented,
            "top_level_comments": 0,
            "user_comments": [],
        }

    def post_reply_to_target(
        cap: str,
        post_kind: str,
        target_id: str,
        target_msg: str,
        target_name: str,
        target_user_id: str | None,
        thread_key: str,
        next_count: int,
        thread_history: list[tuple[str, str]],
    ) -> bool:
        nonlocal posted_replies, errors
        if target_id in replied_ids:
            return False
        if target_user_id and MAX_REPLIES_PER_USER_PER_DAY > 0:
            day_user_key = f"{today_key}:{target_user_id}"
            if user_daily.get(day_user_key, 0) >= MAX_REPLIES_PER_USER_PER_DAY:
                return False
        try:
            text = write_reply(
                cap,
                post_kind,
                target_msg,
                target_name,
                thread_history=thread_history,
                reply_turn=next_count,
                recent_openers=state.get("recent_openers", []),
            )
        except SweepError as e:
            print(f"[warn] gemini reply to {target_id}: {e}")
            errors += 1
            return False
        if DRY_RUN:
            record_opener(state, text)
            actions.append(f"REPLY (turn {next_count}/2) to {target_name} on {target_id}:\n    {text}")
        else:
            try:
                res = graph("POST", f"{target_id}/comments", body={"message": text})
            except SweepError as e:
                print(f"[warn] post reply to {target_id}: {e}")
                errors += 1
                return False
            now_iso = datetime.now(timezone.utc).isoformat()
            actions.append(
                f"REPLY (turn {next_count}/2) to {target_name} on {target_id} (id {res.get('id')}):\n    {text}"
            )
            replied_ids[target_id] = res.get("id") or "posted"
            thread_counts[thread_key] = next_count
            thread_last_ts[thread_key] = now_iso
            if target_user_id:
                day_user_key = f"{today_key}:{target_user_id}"
                user_daily[day_user_key] = user_daily.get(day_user_key, 0) + 1
            record_opener(state, text)
            registry.append({
                "ts": now_iso,
                "type": "reply",
                "target": target_id,
                "thread_key": thread_key,
                "turn": next_count,
                "comment_id": res.get("id"),
                "text": text,
            })
        posted_replies += 1
        _human_sleep()
        return True

    try:
        for it in recent:
            if posted_first >= MAX_FIRST_COMMENTS and posted_replies >= MAX_REPLIES:
                break
            iid = it["id"]
            post_kind = it.get("_kind", "post")
            cap = caption_of(it)
            try:
                all_comments = graph_paginated(
                    f"{iid}/comments",
                    {
                        "fields": "id,from{id,name},message,created_time,parent{id}",
                        "filter": "stream",
                        "limit": COMMENTS_PAGE_LIMIT,
                    },
                )
            except SweepError as e:
                print(f"[warn] comments for {iid}: {e}")
                errors += 1
                continue

            all_comments.sort(key=lambda c: c.get("created_time", ""))
            children_by_parent: dict[str, list[dict]] = {}
            comments: list[dict] = []
            for item_c in all_comments:
                par_id = (item_c.get("parent") or {}).get("id")
                if par_id:
                    children_by_parent.setdefault(par_id, []).append(item_c)
                else:
                    comments.append(item_c)

            def descendants_of(root_id: str) -> list[dict]:
                desc: list[dict] = []
                queue = list(children_by_parent.get(root_id, []))
                seen_desc = set()
                while queue:
                    node = queue.pop(0)
                    nid = node["id"]
                    if nid in seen_desc:
                        continue
                    seen_desc.add(nid)
                    desc.append(node)
                    queue.extend(children_by_parent.get(nid, []))
                desc.sort(key=lambda r: r.get("created_time", ""))
                return desc

            page_commented = (iid in first_commented) or any(
                (c.get("from") or {}).get("id") == PAGE_ID for c in comments
            )
            pub = published.get(iid)
            if pub is not None:
                pub["scanned"] = True
                pub["page_first_comment"] = pub["page_first_comment"] or page_commented
                pub["top_level_comments"] = len(comments)
                pub["user_comments"] = [
                    {
                        "name": (c.get("from") or {}).get("name", "") or "(hidden)",
                        "message": (c.get("message") or "(no text)")[:140],
                        "created_time": c.get("created_time", ""),
                    }
                    for c in comments
                    if (c.get("from") or {}).get("id") != PAGE_ID
                ][-5:]

            # --- Pass 1: first comment when post has no Page comment yet
            if not page_commented and posted_first < MAX_FIRST_COMMENTS:
                cta = pick_cta(state)
                try:
                    text = write_comment(cap, post_kind, cta, recent_openers=state.get("recent_openers", []))
                except SweepError as e:
                    print(f"[warn] gemini first-comment for {iid}: {e}")
                    errors += 1
                else:
                    if DRY_RUN:
                        record_opener(state, text)
                        actions.append(f"FIRST COMMENT on {post_kind} {iid}:\n    {text}")
                    else:
                        try:
                            res = graph("POST", f"{iid}/comments", body={"message": text})
                        except SweepError as e:
                            print(f"[warn] post first-comment on {iid}: {e}")
                            errors += 1
                        else:
                            now_iso = datetime.now(timezone.utc).isoformat()
                            actions.append(
                                f"FIRST COMMENT on {post_kind} {iid} (id {res.get('id')}):\n    {text}"
                            )
                            first_commented[iid] = res.get("id") or "posted"
                            if pub is not None:
                                pub["page_first_comment"] = True
                            record_opener(state, text)
                            registry.append({
                                "ts": now_iso,
                                "type": "first_comment",
                                "target": iid,
                                "comment_id": res.get("id"),
                                "text": text,
                            })
                    posted_first += 1
                    _human_sleep()

            # --- Pass 2: replies in threads started by a user comment
            for c in comments:
                if posted_replies >= MAX_REPLIES:
                    break
                frm = c.get("from") or {}
                frm_id = frm.get("id")
                if frm_id == PAGE_ID:
                    continue
                c_msg = (c.get("message") or "").strip()
                eligible, hidden_skip = _is_eligible_comment(c_msg, frm)
                if not eligible:
                    if hidden_skip:
                        hidden += 1
                    continue

                thread_key = c["id"]
                if thread_counts.get(thread_key, 0) >= MAX_REPLIES_PER_THREAD:
                    continue

                thread = descendants_of(c["id"])
                page_replies = [r for r in thread if (r.get("from") or {}).get("id") == PAGE_ID]
                live_answered_parents = {
                    (r.get("parent") or {}).get("id")
                    for r in page_replies
                    if (r.get("parent") or {}).get("id")
                }
                answered_in_thread = sum(
                    1 for r in ([c] + thread)
                    if r["id"] in replied_ids or r["id"] in live_answered_parents
                )
                effective_replies = max(
                    len(page_replies),
                    thread_counts.get(thread_key, 0),
                    answered_in_thread,
                )
                if effective_replies >= MAX_REPLIES_PER_THREAD:
                    thread_counts[thread_key] = effective_replies
                    continue

                if effective_replies == 0:
                    if c["id"] in replied_ids or c["id"] in live_answered_parents:
                        continue
                    post_reply_to_target(
                        cap=cap,
                        post_kind=post_kind,
                        target_id=c["id"],
                        target_msg=c_msg,
                        target_name=frm.get("name", "") or "a viewer",
                        target_user_id=frm_id,
                        thread_key=thread_key,
                        next_count=1,
                        thread_history=[],
                    )
                else:
                    last_page_dt = max(
                        (dt for r in page_replies if (dt := _parse_dt(r.get("created_time", ""))) is not None),
                        default=None,
                    )
                    if last_page_dt is None:
                        st_dt = _parse_dt(thread_last_ts.get(thread_key, ""))
                        if st_dt is not None:
                            last_page_dt = st_dt - timedelta(seconds=5)
                    follow_ups = []
                    for r in thread:
                        r_frm = r.get("from") or {}
                        if r_frm.get("id") == PAGE_ID:
                            continue
                        if r["id"] in replied_ids or r["id"] in live_answered_parents:
                            continue
                        r_eligible, _ = _is_eligible_comment(r.get("message", ""), r_frm)
                        if not r_eligible:
                            continue
                        r_dt = _parse_dt(r.get("created_time", ""))
                        if last_page_dt is not None and r_dt is not None and r_dt <= last_page_dt:
                            continue
                        follow_ups.append(r)

                    if not follow_ups:
                        continue
                    target = max(follow_ups, key=lambda r: r.get("created_time", ""))
                    history = [(frm.get("name") or "Viewer", c_msg)]
                    for r in thread:
                        if r["id"] == target["id"]:
                            break
                        msg = (r.get("message") or "").strip()
                        if msg:
                            history.append((_format_speaker(r.get("from") or {}), msg))
                    t_frm = target.get("from") or {}
                    post_reply_to_target(
                        cap=cap,
                        post_kind=post_kind,
                        target_id=target["id"],
                        target_msg=target.get("message", ""),
                        target_name=t_frm.get("name", "") or "a viewer",
                        target_user_id=t_frm.get("id"),
                        thread_key=thread_key,
                        next_count=2,
                        thread_history=history,
                    )

            # --- Pass 3: replies in threads rooted at the Page's own comments
            for c in comments:
                if posted_replies >= MAX_REPLIES:
                    break
                if (c.get("from") or {}).get("id") != PAGE_ID:
                    continue
                thread = descendants_of(c["id"])
                live_answered_parents = {
                    (r.get("parent") or {}).get("id")
                    for r in thread
                    if (r.get("from") or {}).get("id") == PAGE_ID and (r.get("parent") or {}).get("id")
                }
                by_partner: dict[str, list[dict]] = {}
                for r in thread:
                    r_frm = r.get("from") or {}
                    if r_frm.get("id") == PAGE_ID:
                        continue
                    r_eligible, hidden_skip = _is_eligible_comment(r.get("message", ""), r_frm)
                    if not r_eligible:
                        if hidden_skip:
                            hidden += 1
                        continue
                    partner_id = r_frm.get("id") or "hidden"
                    by_partner.setdefault(partner_id, []).append(r)

                for partner_id, partner_msgs in by_partner.items():
                    if posted_replies >= MAX_REPLIES:
                        break
                    thread_key = f"{c['id']}:{partner_id}"
                    answered_count = sum(
                        1 for r in partner_msgs
                        if r["id"] in replied_ids or r["id"] in live_answered_parents
                    )
                    effective_replies = max(thread_counts.get(thread_key, 0), answered_count)
                    if effective_replies >= MAX_REPLIES_PER_THREAD:
                        thread_counts[thread_key] = effective_replies
                        continue
                    unanswered = [
                        r for r in partner_msgs
                        if r["id"] not in replied_ids and r["id"] not in live_answered_parents
                    ]
                    if not unanswered:
                        continue
                    target = unanswered[-1]
                    history = [(PAGE_NAME, (c.get("message") or "").strip())]
                    for r in thread:
                        if r["id"] == target["id"]:
                            break
                        r_frm = r.get("from") or {}
                        r_id = r_frm.get("id")
                        r_partner = r_id or "hidden"
                        if r_id == PAGE_ID or r_partner == partner_id:
                            msg = (r.get("message") or "").strip()
                            if msg:
                                history.append((_format_speaker(r_frm), msg))
                    t_frm = target.get("from") or {}
                    post_reply_to_target(
                        cap=cap,
                        post_kind=post_kind,
                        target_id=target["id"],
                        target_msg=target.get("message", ""),
                        target_name=t_frm.get("name", "") or "a viewer",
                        target_user_id=t_frm.get("id"),
                        thread_key=thread_key,
                        next_count=effective_replies + 1,
                        thread_history=history,
                    )
    finally:
        had_actions = (posted_first + posted_replies) > 0
        last_dash = _parse_dt(state.get("last_dashboard_update", ""))
        heartbeat_due = (
            last_dash is None
            or (datetime.now(timezone.utc) - last_dash) >= timedelta(hours=DASHBOARD_HEARTBEAT_HOURS)
        )

        if not DRY_RUN and (had_actions or heartbeat_due):
            _trim_dict(first_commented)
            _trim_dict(replied_ids)
            _trim_dict(thread_counts)
            _trim_dict(thread_last_ts)
            if len(registry) > MAX_REGISTRY_ENTRIES:
                registry = registry[-MAX_REGISTRY_ENTRIES:]
            state["last_dashboard_update"] = datetime.now(timezone.utc).isoformat()
            save_json(STATE_FILE, state)
            save_json(REGISTRY_FILE, registry)

            published_list = sorted(published.values(), key=lambda p: p["created_time"], reverse=True)
            save_json(PUBLISHED_JSON, {
                "updated_at": state["last_dashboard_update"],
                "window_days": WINDOW_DAYS,
                "posts": published_list,
            })
            PUBLISHED_MD.write_text(
                render_published_md(
                    published_list,
                    (posted_first, posted_replies, hidden, errors),
                    registry[-20:],
                ),
                encoding="utf-8",
            )

    print("\n=== SUMMARY ===")
    print(f"first comments: {posted_first} | replies: {posted_replies} | hidden skipped: {hidden} | errors: {errors}")
    if actions:
        print("\n".join(actions))
    else:
        print("nothing to do this sweep")
    if DRY_RUN:
        print("\n(DRY RUN — nothing was posted to Facebook)")

    if errors > 0 and (posted_first + posted_replies) == 0:
        return 1
    if errors >= 3:
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SweepError as e:
        print(f"FATAL: {e}")
        sys.exit(2)
