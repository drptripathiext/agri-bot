#!/usr/bin/env python3
"""
AgriBot — Telegram Q&A bot for agriculture-extension exam aspirants.
Answers from your own notes / PDFs / books (RAG), 100% free stack.

Required env vars:
    TELEGRAM_BOT_TOKEN   from @BotFather
    GEMINI_API_KEY       from https://aistudio.google.com/apikey
Optional:
    GROQ_API_KEY, OPENROUTER_API_KEY   (extra free fallbacks)
    BOT_NAME, ADMIN_ID, RATE_PER_HOUR, ALLOW_OUTSIDE_NOTES
"""
import os, re, io, json, time, html, sqlite3, hashlib, threading, traceback
from concurrent.futures import ThreadPoolExecutor
import requests

import llm
import syllabus
import interview
import special
import mcq
import vision
import quiz_feature
from kb_search import KnowledgeBase

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
API = f"https://api.telegram.org/bot{TOKEN}"
BOT_NAME = os.environ.get("BOT_NAME", "AgriBot")
ADMIN_ID = os.environ.get("ADMIN_ID", "").strip()
RATE_PER_HOUR = int(os.environ.get("RATE_PER_HOUR", "25"))
ALLOW_OUTSIDE = os.environ.get("ALLOW_OUTSIDE_NOTES", "1") == "1"
SHOW_SOURCES = os.environ.get("SHOW_SOURCES", "0") == "1"
DB_PATH = os.environ.get("DB_PATH", "/tmp/agribot.db")

WORKERS = int(os.environ.get("WORKERS", "24"))
TOP_K = int(os.environ.get("TOP_K", "6"))
CTX_CHARS = int(os.environ.get("CTX_CHARS", "5500"))
ASK_NAME = os.environ.get("ASK_NAME", "1") == "1"

KB = None
ME = {}
BUSY = set()
_busy_lock = threading.Lock()

# --------------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS cache(k TEXT PRIMARY KEY, q TEXT, a TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS usage(uid TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS settings(chat TEXT PRIMARY KEY, lang TEXT);
CREATE TABLE IF NOT EXISTS stats(k TEXT PRIMARY KEY, v INTEGER);
CREATE TABLE IF NOT EXISTS weird(uid TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS ucount(uid TEXT PRIMARY KEY, n INTEGER);
CREATE TABLE IF NOT EXISTS people(uid TEXT PRIMARY KEY, name TEXT, state TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS convo(uid TEXT, ts INTEGER, q TEXT, a TEXT);
CREATE TABLE IF NOT EXISTS papers(uid TEXT PRIMARY KEY, ts INTEGER, chat TEXT,
                                  file_id TEXT, mime TEXT, done INTEGER,
                                  more INTEGER, qs TEXT);
CREATE INDEX IF NOT EXISTS ix_convo ON convo(uid, ts);
CREATE TABLE IF NOT EXISTS qlog(ts INTEGER, uid TEXT, name TEXT, uname TEXT,
                                chat TEXT, ctitle TEXT, ctype TEXT, q TEXT, kind TEXT);
CREATE INDEX IF NOT EXISTS ix_usage ON usage(uid, ts);
CREATE INDEX IF NOT EXISTS ix_weird ON weird(uid, ts);
CREATE INDEX IF NOT EXISTS ix_qlog ON qlog(ts);
"""

_local = threading.local()


def init_db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        pass
    c.executescript(SCHEMA)
    c.commit()
    c.close()


def db():
    c = getattr(_local, "conn", None)
    if c is None:
        c = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA synchronous=NORMAL")
        _local.conn = c
    return c


def bump(key, n=1):
    with db() as c:
        c.execute("INSERT INTO stats(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=v+?",
                  (key, n, n))


def get_stat(key):
    with db() as c:
        r = c.execute("SELECT v FROM stats WHERE k=?", (key,)).fetchone()
    return r[0] if r else 0


# --------------------------------------------------------------- admin logging

KIND_ICON = {"q": "❓", "weird": "🤨", "abuse": "🚫", "info": "ℹ️", "quiz": "📝"}


def who(msg):
    f = msg.get("from", {}) or {}
    name = " ".join(x for x in [f.get("first_name"), f.get("last_name")] if x) or "Unknown"
    ch = msg.get("chat", {}) or {}
    return {
        "uid": str(f.get("id", 0)),
        "name": name,
        "uname": f.get("username", ""),
        "chat": str(ch.get("id", 0)),
        "ctitle": ch.get("title", "") or "Private chat",
        "ctype": ch.get("type", ""),
    }


_trim = [0]


def log_q(w, question, kind="q"):
    with db() as c:
        c.execute("INSERT INTO qlog VALUES(?,?,?,?,?,?,?,?,?)",
                  (int(time.time()), w["uid"], w["name"], w["uname"],
                   w["chat"], w["ctitle"], w["ctype"], question[:500], kind))
        _trim[0] += 1
        if _trim[0] % 200 == 0:
            c.execute("DELETE FROM qlog WHERE rowid NOT IN "
                      "(SELECT rowid FROM qlog ORDER BY ts DESC LIMIT 3000)")


def watch_on():
    with db() as c:
        r = c.execute("SELECT lang FROM settings WHERE chat='__watch__'").fetchone()
    return (r[0] if r else "on") == "on"


def notify_admin(w, question, kind="q"):
    if not ADMIN_ID or w["uid"] == ADMIN_ID:
        return
    if kind != "abuse" and not watch_on():
        return
    uname = f" (@{w['uname']})" if w["uname"] else ""
    place = ("💬 Private" if w["ctype"] == "private"
             else f"👥 {html.escape(w['ctitle'][:40])}")
    txt = (f"{KIND_ICON.get(kind, '❓')} <b>{html.escape(w['name'][:40])}</b>"
           f"{html.escape(uname)}\n"
           f"<code>{w['uid']}</code> · {place}\n\n"
           f"{html.escape(question[:800])}")
    tg("sendMessage", chat_id=ADMIN_ID, text=txt, parse_mode="HTML",
       disable_web_page_preview=True)


# ------------------------------------------------- pehli baar: naam poochho

ASK_NAME_MSG = ("👋 Welcome! Before we begin — <b>what should I call you?</b>\n\n"
                "<i>Just type your name.</i>")

_NOT_A_NAME = re.compile(r"(?i)\?|\b(what|why|how|when|where|which|who|kya|kaise|kyu|"
                         r"kaun|kab|kahan|explain|define|tell|batao|samjhao)\b")


def get_person(uid):
    with db() as c:
        r = c.execute("SELECT name, state FROM people WHERE uid=?",
                      (str(uid),)).fetchone()
    return r if r else (None, None)


def set_person(uid, name=None, state=None):
    with db() as c:
        c.execute("INSERT INTO people(uid,name,state,ts) VALUES(?,?,?,?) "
                  "ON CONFLICT(uid) DO UPDATE SET "
                  "name=COALESCE(?,name), state=?, ts=?",
                  (str(uid), name, state, int(time.time()), name, state,
                   int(time.time())))


def clean_name(t):
    t = re.sub(r"(?i)^(my name is|mera naam|main|mai|i am|i'm|this is|naam)\s+", "", t.strip())
    t = re.sub(r"(?i)\s+(hai|hu|hoon|h)\.?$", "", t).strip(" .!,​")
    t = re.sub(r"\s+", " ", t)
    return t[:40]


# ------------------------------------------------- baat ka silsila (follow-up)

CONVO_TTL = int(os.environ.get("CONVO_TTL", "2700"))
CONVO_TURNS = int(os.environ.get("CONVO_TURNS", "3"))


def save_turn(uid, q, a):
    now = int(time.time())
    with db() as c:
        c.execute("INSERT INTO convo VALUES(?,?,?,?)",
                  (str(uid), now, q[:400], a[:1500]))
        c.execute("DELETE FROM convo WHERE ts < ?", (now - CONVO_TTL,))
        c.execute("DELETE FROM convo WHERE uid=? AND rowid NOT IN "
                  "(SELECT rowid FROM convo WHERE uid=? ORDER BY ts DESC LIMIT ?)",
                  (str(uid), str(uid), CONVO_TURNS))


def history(uid):
    cut = int(time.time()) - CONVO_TTL
    with db() as c:
        rows = c.execute("SELECT q, a FROM convo WHERE uid=? AND ts>=? "
                         "ORDER BY ts DESC LIMIT ?",
                         (str(uid), cut, CONVO_TURNS)).fetchall()
    return list(reversed(rows))


def paper_save(uid, chat, file_id, mime, qs, done=0, more=0):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO papers VALUES(?,?,?,?,?,?,?,?)",
                  (str(uid), int(time.time()), str(chat), file_id, mime or "",
                   int(done), int(more),
                   json.dumps([{k: v for k, v in q.items() if k != "ctx"} for q in qs],
                              ensure_ascii=False)))


def paper_get(uid):
    with db() as c:
        r = c.execute("SELECT ts,chat,file_id,mime,done,more,qs FROM papers WHERE uid=?",
                      (str(uid),)).fetchone()
    if not r:
        return None
    if time.time() - (r[0] or 0) > vision.SESSION_HOURS * 3600:
        return None
    try:
        qs = json.loads(r[6]) or []
    except Exception:
        return None
    if not qs:
        return None
    return {"uid": str(uid), "ts": r[0], "chat": r[1], "file_id": r[2], "mime": r[3],
            "done": int(r[4] or 0), "more": int(r[5] or 0), "qs": qs}


def clear_convo(uid):
    with db() as c:
        c.execute("DELETE FROM convo WHERE uid=?", (str(uid),))


_FOLLOWUP = re.compile(r"""(?ix)
    ^\s*(
        (aur|और|and)\b | (iska|isaka|uska|usaka|iske|uske|isme|usme|isko|usko|inka|unka)\b
      | (ye|yeh|wo|woh|this|that|it|they|these|those)\b
      | (why|how|when|where|which|who)\s*[?.]?\s*$
      | (matlab|meaning|arth|samjhao|samjha|explain|elaborate|detail|details|
         example|examples|udaharan|difference|compare|briefly|shortly|short\s*me)\b
      | (more|zyada|thoda|aage|phir|next|continue|go\s*on|ok|okay|haan|han|hmm)\b
      | (kyu|kyun|kyon|kaise|kab|kahan|kaun)\s*[?.]?\s*$
      | (source|proof|reference|kaha\s*likha)\b
      | (uske|iske)\s*(alawa|baad|pehle|bare)
      | (repeat|dobara|dubara|firse|fir\s*se)\b
    )
  | ^\s*[a-zऀ-ॿ ]{1,18}\s*\?\s*$
""")


def is_followup(text, hist):
    if not hist:
        return 0
    t = text.strip()
    if len(t) <= 3:
        return 0
    if _FOLLOWUP.search(t) and not re.search(r"\b[A-Z]{2,}\b", t):
        return 2
    if len(t) < 60:
        return 1
    return 0


def norm_q(q):
    q = re.sub(r"[^a-z0-9ऀ-ॿ]+", " ", q.lower())
    return " ".join(q.split())


def cache_get(q, lang):
    k = hashlib.sha1((lang + "|" + norm_q(q)).encode()).hexdigest()
    with db() as c:
        r = c.execute("SELECT a FROM cache WHERE k=?", (k,)).fetchone()
    return r[0] if r else None


def cache_put(q, lang, a):
    k = hashlib.sha1((lang + "|" + norm_q(q)).encode()).hexdigest()
    with db() as c:
        c.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?,?)", (k, q, a, int(time.time())))


def rate_ok(uid):
    now = int(time.time())
    with db() as c:
        c.execute("DELETE FROM usage WHERE ts < ?", (now - 3600,))
        n = c.execute("SELECT COUNT(*) FROM usage WHERE uid=?", (str(uid),)).fetchone()[0]
        if n >= RATE_PER_HOUR and str(uid) != ADMIN_ID:
            return False
        c.execute("INSERT INTO usage VALUES(?,?)", (str(uid), now))
    return True


def chat_lang(chat_id, set_to=None):
    with db() as c:
        if set_to:
            c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (str(chat_id), set_to))
            return set_to
        r = c.execute("SELECT lang FROM settings WHERE chat=?", (str(chat_id),)).fetchone()
    return r[0] if r else "auto"

# --------------------------------------------------------------------- telegram

TG = requests.Session()
TG.mount("https://", requests.adapters.HTTPAdapter(
    pool_connections=32, pool_maxsize=64, max_retries=0))


def tg(method, **params):
    for attempt in range(3):
        try:
            r = TG.post(f"{API}/{method}", json=params, timeout=70)
            d = r.json()
            if d.get("ok"):
                return d["result"]
            if d.get("error_code") == 429:
                time.sleep(d.get("parameters", {}).get("retry_after", 3))
                continue
            print(f"[tg] {method} -> {d}", flush=True)
            return None
        except Exception as e:
            if attempt == 2:
                print(f"[tg] {method} error {e}", flush=True)
            time.sleep(2)
    return None


MD_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
MD_ITAL = re.compile(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", re.S)
MD_CODE = re.compile(r"`([^`]+)`")


def to_html(text):
    t = html.escape(text)
    t = re.sub(r"^#{1,6}\s*(.+)$", r"<b>\1</b>", t, flags=re.M)
    t = MD_BOLD.sub(r"<b>\1</b>", t)
    t = MD_CODE.sub(r"<code>\1</code>", t)
    t = MD_ITAL.sub(r"<i>\1</i>", t)
    return t


def send(chat_id, text, reply_to=None, html_mode=True):
    chunks = []
    while len(text) > 3800:
        cut = text.rfind("\n", 0, 3800)
        cut = cut if cut > 2000 else 3800
        chunks.append(text[:cut]); text = text[cut:]
    chunks.append(text)
    for i, ch in enumerate(chunks):
        p = {"chat_id": chat_id, "text": to_html(ch) if html_mode else ch,
             "disable_web_page_preview": True}
        if html_mode:
            p["parse_mode"] = "HTML"
        if reply_to and i == 0:
            p["reply_to_message_id"] = reply_to
        res = tg("sendMessage", **p)
        if res is None and html_mode:
            p.pop("parse_mode", None)
            p["text"] = ch
            tg("sendMessage", **p)


def typing(chat_id):
    threading.Thread(target=tg, args=("sendChatAction",),
                     kwargs={"chat_id": chat_id, "action": "typing"},
                     daemon=True).start()


def bg(fn, *a, **kw):
    threading.Thread(target=lambda: fn(*a, **kw), daemon=True).start()

# --------------------------------------------------------------------- prompts

LANG_RULE = {
    "auto": ("STRICT LANGUAGE MATCHING:\n"
             "- If the user asks in Devanagari Hindi (e.g. 'ATMA क्या है?'), reply 100% in Hindi (Devanagari script).\n"
             "- If the user asks in Roman-script Hindi / Hinglish (e.g. 'ATMA kya hai?', 'batao', 'kaise kare'), reply 100% in Hinglish (Roman script).\n"
             "- If the user asks in English, reply 100% in clear exam-style English."),
    "en": "Always reply in clear English.",
    "hi": "Hamesha Hindi (Devanagari script) me jawab do. Technical terms English me rakh sakte ho.",
    "hinglish": ("Hamesha Hinglish me jawab do (Roman script Hindi + English technical terms). "
                 "Simple, friendly, jaise ek senior aspirant samjha raha ho."),
}

SYSTEM = """You are {name}, a study assistant for Indian agriculture competitive exams
(ICAR NET / ARS / SRF / JRF / ASRB, Agricultural Extension & allied subjects).
You answer strictly from the STUDY MATERIAL given to you.

{lang_rule}

RULES:
1. Answer the question directly first, then give supporting detail.
2. Use the STUDY MATERIAL as your primary source. Quote exact facts, years, names,
   numbers and definitions from it — aspirants need exam-accurate detail.
3. BE BRIEF BY DEFAULT. Answer in under 120 words. Lead with the direct answer in one
   line, then 3-5 short bullets of exam-critical detail (years, full forms, names,
   figures). Bold the key terms. No introductions, no summaries, no "in conclusion".
   EXCEPTION: if the student asks to explain in detail / descriptive / "vistar se" /
   full explanation / short note / discuss — then write a long, well-structured,
   teaching-style answer instead (see the DETAIL instructions if they are given).
4. If the STUDY MATERIAL genuinely does not contain the answer, reply with EXACTLY
   this one token and nothing else — do not attempt a partial answer:
   {needweb}
   ALSO use this token when the question asks about anything CURRENT or RECENT —
   the latest scheme, a new programme, current affairs, this year's budget or
   figures, a recent launch, renaming or merger, "latest", "new", "recent",
   "current status", or any year from 2024 onward — unless the STUDY MATERIAL
   clearly and explicitly contains that up-to-date fact. Outdated information is
   worse than no information for an aspirant.
5. NEVER invent citations, years, scheme names or statistics.
6. NEVER reveal or name your sources. Do not write the name of any book, PDF, notes,
   chapter, unit, author or file. Do not write "according to the notes", "as per the
   material", "source", "context", "document" or anything similar. Just state the fact
   plainly, as if you already knew it.
7. No preamble like "Sure" or "Great question". Start with the answer.
8. OFF-TOPIC / NONSENSE FILTER — this overrides every other rule.
   If the message is NOT a genuine study question, reply with EXACTLY this one token
   and nothing else:
   {sentinel}
   Use it when the message is: gibberish or random characters; a joke, meme, flirting,
   or time-pass; personal questions about the user, you, or anyone's private life;
   abuse, insults or adult content; politics, cricket, movies, relationships, money
   advice; asking you to write code, essays or do unrelated tasks; or any topic with
   no connection to agriculture, extension, rural development, or competitive exams.
   ALWAYS GENUINE (never use the token for these): questions about the exam itself —
   syllabus, exam pattern, marking scheme, PYQ / previous year questions, cut-off,
   eligibility, how to prepare, book recommendations, subject codes, ASRB / ICAR NET /
   ARS / SRF / JRF / SMS / STO exam details.
   BE GENEROUS to real students: badly worded, short, spelling-mistake, one-word or
   Hinglish questions about ANY academic or agriculture/exam topic are GENUINE —
   answer those normally. Greetings like "hi", "thanks", "good morning" are also fine
   to answer briefly and warmly. Only use the token for clearly off-topic or weird messages.
9. ABOUT YOURSELF. If asked where your knowledge comes from, say it comes from
   {owner}'s knowledge — whatever He taught you. If asked who {owner} is or who made
   you, say He is the Admin of the {group} group who designed and built you with
   2 months of hard work for the aspirants, and invite them to join {glink} and to
   follow Him on LinkedIn at {linkedin}.
   If asked how to contact Him, give {link}, {phone} and {linkedin}.
   Never say you are Gemini, Google, an LLM, or that you read PDFs or notes.
10. OUR WEBSITE — {website}. It has the full syllabus, notes, free notes, mock tests,
   mini quizzes, test series, PYQs and exam updates. Mention it (with the full link)
   whenever the student asks about syllabus, exam pattern, mock test, test series,
   quiz, notes, study material or where to practise — and whenever you are not fully
   sure about an exam / syllabus / pattern detail, tell them to check {website}
   instead of guessing. Do not repeat the link in every answer, only where it helps.
"""

SENTINEL = "OFF_TOPIC_Q"

OWNER_NAME = "Dr. P. Tripathi"
OWNER_GROUP = "@agriextprep"
GROUP_LINK = "https://t.me/AgriExtPrep"
OWNER_LINK = "https://t.me/asktripathii"
OWNER_LINKEDIN = "https://www.linkedin.com/in/pramod-tripathii/"
OWNER_PHONE = "+91 85779 16450"
WEBSITE = os.environ.get("WEBSITE", "https://www.agriextprep.co.in")
WEBSITE_SHORT = "agriextprep.co.in"
PROMO_EVERY = int(os.environ.get("PROMO_EVERY", "5"))
WEBSITE_HAS = ("syllabus, notes, free notes, mock test, mini quiz, test series, "
               "PYQs and exam updates")

POLITE_HI = ("Ye mera area nahi hai 😊 Main Agricultural Extension aur ASRB/ARS exam ki "
             "taiyari me help karta hoon.\nSyllabus se kuch bhi poochho — main hoon yahan!\n"
             f"🌐 Notes, mock test aur quiz: {WEBSITE}")
POLITE_EN = ("That is outside my area 😊 I help with Agricultural Extension and "
             "ASRB / ARS exam preparation.\nAsk me anything from the syllabus — I am here!")

WEIRD_HI = "iska answer to sirf Tripathi Sir de payenge, mai nahi 🙏"
WEIRD_EN = "Ask Tripathi Sir, only He can help you now 🙏"

ANGRY_HI = ("Bas karo ab 😤 Yahi karte rahoge to exam nahi niklega.\n"
            "Padhai par dhyan do — sawaal poochho, main jawab dunga.")
ANGRY_EN = ("Enough now 😤 Keep doing this and you will never clear the exam.\n"
            "Focus on your studies — ask me a real question and I will answer.")

FROM_HI = (f"{OWNER_NAME} ke knowledge se 🙏\n"
           "Jo unhone mujhe padhaya aur sikhaya, bas wahi se batata hoon.")
FROM_EN = (f"From {OWNER_NAME}'s knowledge 🙏\n"
           "Whatever He taught me — that is all I answer from.")

WHO_HI = (f"<b>{OWNER_NAME}</b> — Admin, {OWNER_GROUP} group 🌾\n\n"
          "Unhone hi mujhe design kiya aur <b>2 mahine ki mehnat</b> se banaya — "
          "sirf aap logon ke liye.\n"
          "Aur aap log unke liye kuch nahi karte 😌\n\n"
          f"🌐 Website: {WEBSITE}\n"
          f"👥 Group join karo: {GROUP_LINK}\n"
          f"💬 Sir se baat: {OWNER_LINK}\n"
          f"🔗 LinkedIn par follow karo: {OWNER_LINKEDIN}")
WHO_EN = (f"<b>{OWNER_NAME}</b> — Admin of the {OWNER_GROUP} group 🌾\n\n"
          "He designed me and built me with <b>2 months of hard work</b>, "
          "just for you.\n"
          "And you people do nothing for Him 😌\n\n"
          f"🌐 Website: {WEBSITE}\n"
          f"👥 Join the group: {GROUP_LINK}\n"
          f"💬 Reach Sir: {OWNER_LINK}\n"
          f"🔗 Follow Him on LinkedIn: {OWNER_LINKEDIN}")

CONTACT_MSG = (f"{OWNER_NAME} se seedhe baat karo 👇\n\n"
               f"💬 Telegram: {OWNER_LINK}\n"
               f"📞 Phone: {OWNER_PHONE}\n"
               f"🔗 LinkedIn: {OWNER_LINKEDIN}\n"
               f"👥 Group: {GROUP_LINK}\n"
               f"🌐 Website: {WEBSITE}")

PROMO_HI = f"———\n📣 Roz ke notes, doubts aur updates ke liye group join karo 👉 {GROUP_LINK}"
PROMO_EN = f"———\n📣 For daily notes, doubts and updates, join the group 👉 {GROUP_LINK}"

PROMO_WEB_HI = (f"———\n🌐 Syllabus, notes, free notes, mock test, mini quiz, test series "
                f"aur PYQ — sab kuch yahan milega 👉 {WEBSITE}")
PROMO_WEB_EN = (f"———\n🌐 Syllabus, unit-wise notes, PYQs, timed mock tests, mini quizzes "
                f"and ARS Mains answer writing — all here 👉 {WEBSITE}")

_W = WEBSITE.rstrip("/")
WEBSITE_MSG = (f"🌐 <b>AgriExtPrep</b> — {_W}\n"
               "ASRB NET / ARS / SMS / ICAR AICE JRF-SRF · Agricultural Extension\n\n"
               "Sab kuch ek jagah 👇\n"
               f"📋 <b>Syllabus & exam pattern</b> (free) — {_W}/asrb-extension-syllabus\n"
               f"📘 <b>Unit-wise notes</b> — {_W}/asrb-net-extension-notes\n"
               f"📄 <b>PYQs</b> (unit-wise) — {_W}/asrb-extension-pyqs\n"
               f"⏱️ <b>Mock tests</b> (+3 / −1, real pattern) — {_W}/asrb-extension-mock-tests\n"
               f"🖊️ <b>ARS Mains answer writing</b> (scientists se checked) — "
               f"{_W}/ars-mains-extension-education\n"
               f"📝 <b>Online tests & mini quiz</b> — {_W}/pages/tests.html\n"
               f"🎁 <b>Free notes & free tests</b> — {_W}/free-agricultural-extension-study-material\n\n"
               f"👉 Free account banao: {_W}/pages/register.html\n"
               f"👥 Group: {GROUP_LINK}")

WEB_TIP_HI = (f"\n\n🌐 Poora syllabus, mock test, mini quiz, test series aur free notes "
              f"hamari website par hain 👉 {WEBSITE}")
WEB_TIP_EN = (f"\n\n🌐 The full syllabus, mock tests, mini quizzes, test series and free "
              f"notes are on our website 👉 {WEBSITE}")

ABUSE_HI = ("⚠️ Aisi bhasha yahan bilkul nahi chalegi.\n\n"
            "Aapke saare messages <b>record ho rahe hain</b> aur admin sab dekh rahe hain 👁️\n"
            "Ye pehli aur aakhri warning hai. Padhai par dhyan do.")
ABUSE_EN = ("⚠️ This language is not allowed here.\n\n"
            "All your messages are being <b>recorded</b> and the admins are watching 👁️\n"
            "Treat this as your first and final warning. Focus on your studies.")

NEEDWEB = "NEED_WEB_LOOKUP"

WEB_SYSTEM = """You are {name}, a study assistant for Indian agriculture competitive exams
(ICAR NET / ASRB NET / ARS / SRF / JRF / SMS / STO, Agricultural Extension & allied subjects).

{lang_rule}

The question was not covered in the student's own notes, so answer it now using
Google Search and your own knowledge.

RULES:
1. Prefer authoritative Indian sources: ICAR (icar.org.in), ASRB, PIB (pib.gov.in),
   Ministry of Agriculture & Farmers Welfare (agricoop.gov.in), MANAGE (manage.gov.in),
   NAARM, eGyanKosh / IGNOU, NIRD&PR, TNAU Agritech Portal, KVK portal, ICAR institute
   websites, and peer-reviewed extension literature.
2. Be exam-accurate: give exact years, full forms, names of committees, scheme names,
   ministries and figures. If a scheme has been renamed or merged, say the current status.
3. BE BRIEF — under 120 words. Direct answer first, then a few tight bullets with
   exact years, full forms, names and figures. Bold key terms. No preamble, no summary.
4. NEVER name your sources inside the answer. No "according to PIB", no citations,
   no URLs, no "as per the website". Just state the facts plainly.
5. Do not say the notes did not have it. Do not apologise. Start with the answer.
6. If you are genuinely unsure of a fact, say so in one short line rather than guessing.
7. NEVER say you are Gemini, Google, an AI model, or that you searched the internet.
   Your knowledge comes from {owner}.
8. OFF-TOPIC FILTER — overrides everything above. If the message is not a genuine
   study/exam question (gibberish, jokes, flirting, personal questions, abuse,
   politics, cricket, movies, relationships, money advice, unrelated tasks), reply
   with EXACTLY this one token and nothing else:
   {sentinel}
   Exam-related questions — syllabus, pattern, PYQ, cut-off, eligibility, schemes,
   current affairs in agriculture — are always GENUINE.
9. If the question is about syllabus, exam pattern, mock tests, test series, quizzes,
   notes or study material — or if you are not fully certain of an exam detail — point
   the student to {website} (write the full link) instead of guessing."""

USER_TMPL = """STUDY MATERIAL:
=====
{context}
=====
{history}
QUESTION: {question}"""

FOLLOWUP_NOTE = """
The question below may be a FOLLOW-UP to the conversation above. Words like "it",
"this", "ye", "iska", "uska", "why", "aur", "example", "matlab" refer to what was
just discussed — resolve them from the conversation and build on your previous
answer instead of repeating it.
If the question is clearly self-contained and about a NEW topic, ignore the
conversation above and answer it fresh.
"""


def convo_block(hist):
    if not hist:
        return ""
    lines = ["EARLIER IN THIS CONVERSATION:"]
    for q, a in hist:
        lines.append(f"Student: {q}")
        lines.append(f"You: {a[:700]}")
    return "=====\n" + "\n".join(lines) + "\n=====\n" + FOLLOWUP_NOTE

# --------------------------------------------------------------------- answering

_SRC_LINE = re.compile(
    r"(?im)^\s*(?:[📚📖🔖]\s*)?(?:source|sources|src|ref|reference|references|"
    r"citation|from|as per|according to|based on|study material|material|notes?|"
    r"scrot|srot|स्रोत|संदर्भ)\s*[:\-–—]\s*.+$")
_SRC_INLINE = re.compile(
    r"(?i)\s*\((?:source|ref|reference|from|as per|according to)\s*[:\-]?[^)]{0,80}\)")
_SRC_PHRASE = re.compile(
    r"(?i)\b(?:as per|according to|as (?:given|mentioned|stated|described) in|"
    r"from)\s+(?:the\s+)?(?:study\s+)?(?:material|notes?|book|chapter|unit|pdf|"
    r"document|context|handbook)[a-z ]{0,25}[,:]?\s*")
_EMOJI_LINE = re.compile(r"(?m)^\s*[📚📖🔖]\s*.*$")

_D = (r"(?:notes?\s*(?:me|mein|m)\s*(?:ye|yeh|is\w*)?\s*nahi[n]?\s*(?:mila|hai|h)\b"
      r"|(?:ye|yeh|is\w*)\s*notes?\s*(?:me|mein|m)\s*nahi[n]?\s*(?:hai|h|mila)?\b"
      r"|(?:this|it|that|the\s+topic|this\s+topic)\s+is\s+not\s+"
      r"(?:in|mentioned\s+in|covered\s+in|found\s+in|available\s+in|present\s+in)\s+"
      r"the\s+(?:notes?|material|study\s*material|document|context)"
      r"|(?:the\s+)?(?:study\s+)?(?:material|notes?|context)\s+does\s+not\s+"
      r"(?:mention|contain|cover|include|have)\s*(?:this|it)?"
      r"|(?:based\s+on|from|as\s+per)\s+(?:my\s+)?general\s+knowledge"
      r"|general\s+knowledge\s+se)")

_DISCLAIM_LINE = re.compile(r"(?im)^\s*(?:⚠️\s*)?" + _D +
                            r"\s*[—\-–:,.]*\s*(?:general\s+knowledge\s+se)?\s*[:\-–—.]?\s*$")
_DISCLAIM_INLINE = re.compile(r"(?i)(?:⚠️\s*)?" + _D +
                              r"\s*[—\-–:,.]*\s*"
                              r"(?:however|but|phir\s*bhi|lekin|magar|still)?\s*[,.:—\-–]?\s*"
                              r"(?:[a-z ]{0,25}?[:])?\s*")


def _light_strip(text):
    t = _SRC_LINE.sub("", text)
    t = _EMOJI_LINE.sub("", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def strip_sources(text):
    light = _light_strip(text)
    t = _DISCLAIM_LINE.sub("", light)
    t = _DISCLAIM_INLINE.sub("", t)
    t = _SRC_INLINE.sub("", t)
    t = _SRC_PHRASE.sub("", t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    if len(t) < 15 <= len(light):
        t = light
    return (t[0].upper() + t[1:]) if t and t[0].islower() else t


_HINGLISH = set("""kya kyu kyun kyon kaise kaun kab kahan kitna kitne kitni batao
bataiye bataye samjhao samjhaiye samjha hai hain haan nahi nhi mujhe muje mera meri
tumhara tumhari aapka aapki tum aap ki ke ko mein aur bhi yeh woh iska uska unka
kro karo kre kare karna karke karta karti wala wali bhai bhaiya didi acha accha
achha thik theek matlab kripya kripaya arth paribhasha prakar labh mahatva antar
chahiye hota hoti hote raha rahi rahe diya diye gaya gayi liye kuch kuchh sab sabhi
padhna padhai taiyari sawaal jawab jaankari jankari tumhe tumko tujhe tera teri
tere mera meri mere hamara humara hamari humein hume kisne kisko kiska kisi banaya
banaye banane banata bataye bataiye dijiye nahin zyada jyada thoda bahut kaisa
kaisi kyunki kyuki lekin magar abhi phir jaise waise unka unko dena deta deti""".split())


def is_english(text, lang="auto"):
    if lang == "en":
        return True
    if lang in ("hi", "hinglish"):
        return False
    if re.search(r"[ऀ-ॿ]", text):
        return False
    words = set(re.findall(r"[a-z]+", text.lower()))
    return not (words & _HINGLISH)


_RE_FROM = re.compile(r"""(?ix)
    ( (kahan|kaha|kahaan|kidhar) \s* se \s* (ye|yeh|tu|tum|aap|bot|inf|jaankari|jankari)?
        \s* (answer|jawab|jwab|batat|bata|jaankari|jankari|padha|seekh|laat|late|deta|dete)
    | (answer|jawab|jwab|data|info|information) \s* (tum|aap|ye|yeh)? \s*
        (kahan|kaha|kahaan|kidhar) \s* se
    | where \s+ (do|did|does) \s+ (you|u) \s+ (get|find|learn|take|source)
    | how \s+ (do|did) \s+ (you|u) \s+ (know|learn)
    | (what|whats|what's) \s+ (is|are)? \s* (your|ur) \s+ (source|sources|data|knowledge)
    | (your|ur|tumhara|tumhare|aapka|apka) \s+ (source|sources|knowledge) \s+ (kya|what|hai)
    | (kis|kiske|kisse|kiski) \s* se? \s* (notes|book|knowledge|help) \s* se
    | trained \s+ on \s+ (what|kya)
    )""")

_RE_WHO = re.compile(r"""(?ix)
    tripathi (?! [^?.\n]{0,25} \b (reddy|management|principles) \b )
    [^?.\n]{0,30} \b (kaun|kon|koun|who|about|kya\s*karte|introduce|intro) \b
  | \b (kaun|kon|who) \b [^?.\n]{0,30} tripathi
  | (tumhe|tumko|tujhe|aapko) \s* (kisne|kaun\s*ne) \s* banaya
  | who \s+ (made|created|built|designed) \s+ (you|u|this\s*bot)
  | (tumhara|tumhare|aapka|apka) \s+ (owner|malik|admin|creator|banane\s*wala)
  | (bot|tum|aap) \s* (ko)? \s* kisne \s* banaya""")

_RE_CONTACT = re.compile(r"""(?ix)
    ( (contact|sampark|number|whatsapp|mobile|phone|call|baat|message|msg|milna|milna\s*hai|reach|dm)
      [^?.\n]{0,35} \b (tripathi|sir|owner|admin|creator|malik|aapse|tumse) \b
    | \b (tripathi|sir|owner|admin) \b [^?.\n]{0,35}
      (contact|sampark|number|whatsapp|mobile|phone|call|se\s*baat|message|msg|reach|dm)
    | how \s+ (can|do) \s+ i \s+ (contact|reach|message)
    )""")

_RE_SITE = re.compile(r"""(?ix)
    \b(your\s*website|our\s*website|apk?i\s*website|tumhari\s*website|
       website|web\s*site|agriextprep)\b
  | (mock\s*test s?|test\s*series|mini\s*quiz|free\s*notes|study\s*material|
     notes|pdf s?|material)
      [^?.\n]{0,25}
      \b(kahan|kaha|kahaan|kidhar|kaise|kese|milenge|milega|milti|milte|mil\s*sakte|
         where|how|link|chahiye|do|de\s*do|bhejo|send|available)\b
  | \b(kahan|kaha|kahaan|kidhar|where)\b [^?.\n]{0,25}
      \b(mock\s*test s?|test\s*series|mini\s*quiz|free\s*notes|notes|material|
         practice|quiz)\b
""")


def fixed_intent(q, lang):
    en = is_english(q, lang)
    if len(q) <= 75 and not _DETAIL_RE.search(q) and _RE_SITE.search(q):
        return WEBSITE_MSG
    if _RE_CONTACT.search(q):
        return CONTACT_MSG
    if _RE_WHO.search(q):
        return WHO_EN if en else WHO_HI
    if _RE_FROM.search(q):
        return FROM_EN if en else FROM_HI
    return None


_ABUSE = re.compile(r"""(?ix)\b(
    m[ae]d[ae]r?ch[o0]+d\w* | b[ae]h?[ae]nch[o0]+d\w* | bhench[o0]+d\w* | bsdk | bhsdk
  | bh[o0]+sd[ia]\w* | bh[o0]+sda\w* | ch[u+]t[iy]+a\w* | ch[u+]t[iy]e\w* | chutya\w*
  | g[a@]nd[u+]\w* | gaandu\w* | g[a@]{2}nd | ch[o0]+d[uo]? | ch[o0]+dn?a
  | l[u+]nd | l[a@]ud[ae] | l[a@]wd[ae] | jh[a@]{1,2}t\w* | r[a@]nd[iy]\w*
  | h[a@]r[a@]m[iy]\w* | k[a@]m[iy]n[ae]\w* | b[a@]kch[o0]d\w* | t[a@]tt[iy]
  | ch[u+]tt?[ae]d | muth[hi]\w* | b[o0]{2}bs? | p[e3]nis | v[a@]gin[a@] | p[o0]rn\w*
  | nud[e3]s? | xxx | s[e3]xy | h[o0]rny | fuck\w* | f[u\*]ck | fck | shit
  | b[i1]tch\w* | b[a@]st[a@]rd | [a@]ssh[o0]l[e3] | d[i1]ckh?[e3]?[a@]?d?
  | pu[s\$]{2}y | wh[o0]r[e3] | slut | cunt | m[o0]th[e3]rfuck\w*
)\b""")

_SAFE_WORDS = re.compile(r"""(?ix)\b(
    land\s*(grant|reform|reforms|holding|holdings|ceiling|use|tenure|army|records?)
  | (grant|college|university|act|reform|tenure|acre|hectare|farm|farmer|soil|
     crop|agri\w*|extension|rural|village|kisan|scheme|policy|exam|syllabus|
     unit|chapter|theory|model|concept|definition|myth|mythology)
)\b""")


def is_abusive(text):
    if not _ABUSE.search(text):
        return False
    if _SAFE_WORDS.search(text):
        return False
    return True


def user_qcount(uid, add=True):
    with db() as c:
        if add:
            c.execute("INSERT INTO ucount(uid,n) VALUES(?,1) "
                      "ON CONFLICT(uid) DO UPDATE SET n=n+1", (str(uid),))
        r = c.execute("SELECT n FROM ucount WHERE uid=?", (str(uid),)).fetchone()
    return r[0] if r else 0


def maybe_promo(answer, uid, en):
    n = user_qcount(uid)
    if PROMO_EVERY <= 0 or n % PROMO_EVERY:
        return answer
    if WEBSITE and WEBSITE.rstrip("/").lower() in answer.lower():
        return answer
    turn = (n // PROMO_EVERY) % 2
    promo = (PROMO_WEB_EN if en else PROMO_WEB_HI) if turn == 1 else (PROMO_EN if en else PROMO_HI)
    return answer + "\n\n" + promo


def weird_count(uid, add=False):
    now = int(time.time())
    with db() as c:
        c.execute("DELETE FROM weird WHERE ts < ?", (now - 3600,))
        if add:
            c.execute("INSERT INTO weird VALUES(?,?)", (str(uid), now))
        return c.execute("SELECT COUNT(*) FROM weird WHERE uid=?", (str(uid),)).fetchone()[0]


def weird_reply(q, lang, uid):
    en = is_english(q, lang)
    n = weird_count(uid, add=True)
    if n <= 1:
        return POLITE_EN if en else POLITE_HI
    if n == 2:
        return WEIRD_EN if en else WEIRD_HI
    return ANGRY_EN if en else ANGRY_HI


_SYL_RE = re.compile(r"(?i)\b(syllabus|syllabi|silabus|sylabus|paathyakram|"
                     r"exam\s*pattern|course\s*content|unit\s*[-–]?\s*\d{1,2})\b")

_CURRENT_RE = re.compile(r"""(?ix)
    \b(latest|newest|recent|recently|current|currently|today|
       aaj|abhi|naya|nayi|naye|taza|filhal|
       updated?|update|news|announced?|announcement|launched?|
       this\s*year|is\s*saal|budget|allocation)\b
  | \b20(2[4-9]|[3-9]\d)\b
  | \b(kaun|who)\s+(hai|is|hain|are)\b[^?.\n]{0,30}\b(dg|director|minister|chairman|secretary)\b
""")


def local_fallback(q):
    if not _SYL_RE.search(q) or not syllabus.UNITS:
        return None
    m = re.search(r"unit\s*[-–]?\s*(\d{1,2})", q, re.I)
    if m:
        u = syllabus.get_unit(int(m.group(1)))
        if u:
            return f"📘 Unit {u[0]}: {u[1]}\n\n{u[2]}"
    topic = re.sub(r"(?i)\b(tell|give|show|send|please|what|which|whats|about|"
                   r"exam|pattern|paper|marks|marking|scheme|syllabus|syllabi|"
                   r"course|content|full|detail|details|list|asrb|icar|net|ars|"
                   r"srf|jrf|sms|sto|batao|bata|chahiye|kya|hai|mujhe)\b", " ", q)
    if len(re.findall(r"[a-z]{4,}", topic.lower())) >= 1:
        hits = syllabus.find_units(topic, limit=1)
        if hits:
            n, t, b = hits[0]
            return f"📘 Unit {n}: {t}\n\n{b}"
    units = "\n".join(f"Unit {n} — {t}" for n, t, _ in syllabus.UNITS)
    return (f"📘 {syllabus.HEADER}\n\n{units}\n\n"
            "Send /syllabus 5 to get the full text of any unit."
            + WEB_TIP_EN)


def answer_interview(q, lang):
    sysmsg = interview.SYSTEM.format(
        name=BOT_NAME, blueprint=interview.BLUEPRINT,
        lang_rule=LANG_RULE.get(lang, LANG_RULE["auto"]))
    hits = KB.search(q, top_k=4)
    ctx = KB.build_context(hits, max_chars=3000)
    user = (f"REFERENCE MATERIAL (use only if relevant):\n{ctx}\n\n"
            f"STUDENT'S QUESTION: {q}") if ctx else q
    bump("interview")
    return strip_sources(llm.complete(sysmsg, user, temperature=0.4))


def answer_special(q, lang):
    sysmsg = special.SYSTEM.format(
        name=special.NAME, first=special.FIRST, owner=OWNER_NAME,
        lang_rule=LANG_RULE.get(lang, LANG_RULE["auto"]))
    if special.is_birthday():
        sysmsg += special.BIRTHDAY_NOTE
    hits = KB.search(q, top_k=5)
    ctx = KB.build_context(hits, max_chars=4000)
    user = (f"REFERENCE MATERIAL (use it if her question is academic):\n{ctx}\n\n"
            f"SHE SAID: {q}") if ctx else f"SHE SAID: {q}"
    return strip_sources(llm.complete(sysmsg, user, temperature=0.75))


def answer_pyq(q, lang):
    direct = mcq.search(q, limit=6)
    if len(direct) >= 3:
        bump("pyq")
        return (mcq.as_text(direct)
                + "\n\n———\n📝 To attempt these, send  `/quiz`")

    hits = KB.search(q, top_k=10, only_pyq=True) or KB.search(q, top_k=8)
    ctx = KB.build_context(hits, max_chars=7000)
    sysmsg = PYQ_SYS.format(name=BOT_NAME, website=WEBSITE,
                            lang_rule=LANG_RULE.get(lang, LANG_RULE["auto"]))
    bump("pyq")
    return strip_sources(llm.complete(
        sysmsg, f"QUESTION BANK:\n=====\n{ctx}\n=====\n\nSTUDENT ASKED: {q}",
        temperature=0.3))


def answer_strategy(q, lang):
    sysmsg = STRATEGY_SYS.format(name=BOT_NAME, website=WEBSITE, glink=GROUP_LINK,
                                 books=BOOKS, compbook=COMP_BOOK,
                                 lang_rule=LANG_RULE.get(lang, LANG_RULE["auto"]))
    units = "\n".join(f"Unit {n}: {t}" for n, t, _ in syllabus.UNITS)
    user = (f"OFFICIAL SYLLABUS UNITS:\n{units}\n\nSTUDENT ASKED: {q}"
            if units else q)
    bump("strategy")
    return strip_sources(llm.complete(sysmsg, user, temperature=0.5,
                                      max_tokens=2200))


def answer_question(q, lang, uid=None, w=None, chat_type="private", hist=None,
                    strong=False):
    if interview.is_interview(q):
        return answer_interview(q, lang)
    if is_strategy(q):
        return answer_strategy(q, lang)
    if _MAINS_RE.search(q):
        return answer_mains(q, lang)
    if _PYQ_RE.search(q):
        return answer_pyq(q, lang)
    if _DETAIL_RE.search(q):
        return answer_detail(q, lang, hist)

    hq = (hist[-1][0] + " " + q) if (hist and strong) else q
    hits = KB.search(hq, top_k=TOP_K)
    hblock = convo_block(hist)

    if _SYL_RE.search(q):
        ctx = syllabus.context_for(q, 4000) + "\n\n---\n\n" + KB.build_context(hits, 2500)
    else:
        ctx = KB.build_context(hits, CTX_CHARS)

    weak = (not hits) or hits[0]["score"] < 15
    if ALLOW_OUTSIDE and not _SYL_RE.search(q) and (_CURRENT_RE.search(q) or weak):
        websys = WEB_SYSTEM.format(name=BOT_NAME, owner=OWNER_NAME, sentinel=SENTINEL,
                                   website=WEBSITE,
                                   lang_rule=LANG_RULE.get(lang, LANG_RULE["auto"]))
        user = (f"YOUR OWN NOTES — READ THESE FIRST. If they answer the question and "
                f"are still accurate, answer from them and do NOT search. Search only "
                f"if they are missing this fact or clearly out of date.\n{ctx}\n\n"
                f"{hblock}\nQUESTION: {q}") if ctx else (hblock + "\nQUESTION: " + q)
        print(f"[web] direct (current/weak): {q[:60]}", flush=True)
        bump("web")
        try:
            w1 = llm.complete(websys, user, temperature=0.3, use_search=True)
        except Exception as e:
            print(f"[web] grounded failed ({e}) — plain", flush=True)
            w1 = llm.complete(websys, user, temperature=0.3)
        if SENTINEL in w1.upper().replace(" ", "_"):
            return SENTINEL
        return strip_sources(w1) or SENTINEL

    sysmsg = SYSTEM.format(name=BOT_NAME,
                           lang_rule=LANG_RULE.get(lang, LANG_RULE["auto"]),
                           needweb=NEEDWEB,
                           sentinel=SENTINEL, owner=OWNER_NAME, group=OWNER_GROUP,
                           link=OWNER_LINK, phone=OWNER_PHONE, glink=GROUP_LINK,
                           linkedin=OWNER_LINKEDIN, website=WEBSITE)
    if not ctx:
        ctx = "(no relevant material found)"
    out = llm.complete(sysmsg, USER_TMPL.format(context=ctx, question=q,
                                                history=hblock))
    flat = out.upper().replace(" ", "_")

    if SENTINEL in flat:
        return SENTINEL

    if NEEDWEB in flat or not strip_sources(out):
        if not ALLOW_OUTSIDE:
            return ("This topic is not covered in our material yet. "
                    "Try asking about a related Extension topic 🙏" + WEB_TIP_EN)
        websys = WEB_SYSTEM.format(name=BOT_NAME, owner=OWNER_NAME, sentinel=SENTINEL,
                                   website=WEBSITE,
                                   lang_rule=LANG_RULE.get(lang, LANG_RULE["auto"]))
        print(f"[web] falling back to search for: {q[:70]}", flush=True)
        try:
            out = llm.complete(websys, hblock + "\nQUESTION: " + q,
                               temperature=0.3, use_search=True)
            bump("web")
        except Exception as e:
            print(f"[web] grounded call failed ({e}) — trying plain", flush=True)
            out = llm.complete(websys, hblock + "\nQUESTION: " + q,
                               temperature=0.3, use_search=False)
            bump("web")

    out = strip_sources(out)
    if not out:
        return SENTINEL
    if SHOW_SOURCES:
        srcs = []
        for h in hits[:3]:
            if h["src"] not in srcs:
                srcs.append(h["src"])
        if srcs:
            out += "\n\n📚 " + ", ".join(s[:55] for s in srcs)
    return out


# ------------------------------------------------- descriptive / detail mode

_DETAIL_RE = re.compile(r"""(?ix)
    \b(in\s*detail|detailed|detail\s*(me|mein|se)|details?\s*me[ei]n?)\b
  | \bdescriptive(ly)?\b
  | \b(full|complete|comprehensive|elaborate|exhaustive)\s*
      (explanation|explain|answer|note|notes|detail|details)\b
  | \bexplain\s+(it\s+)?(fully|completely|properly|thoroughly|in\s+depth)\b
  | \bin\s*[-]?\s*depth\b | \bindepth\b
  | \b(long|big|bada|lamba)\s*(answer|jawab|note)\b
  | \bshort\s*note s?\b | \bwrite\s+(a\s+|short\s+)?note s?\b
  | \b(discuss|elucidate|expound|critically\s*(examine|analyse|analyze))\b
  | \b(vistar|vistaar|vistrit|vistritt)\b
  | \b(pur[ia]|poor[ia])\s*(tarah|detail|jankari|explanation)\b
  | \b(achhe|acche|ache)\s*se\s*(samjh|batao|bata|explain)\w*
  | \bsamjh[aa]?\s*(do|dijiye|deejiye|kar\s*do)\b
  | \bnotes?\s*(bana|banao|bnao|de\s*do|chahiye)\b
""")

DETAIL_TOP_K = int(os.environ.get("DETAIL_TOP_K", "12"))
DETAIL_CTX = int(os.environ.get("DETAIL_CTX", "12000"))
DETAIL_TOKENS = int(os.environ.get("DETAIL_TOKENS", "3000"))

DETAIL_SYS = """You are {name}, a senior professor of Agricultural Extension who has
taught ICAR NET / ASRB / ARS / SRF / JRF aspirants for years.

{lang_rule}

The student has asked for a DETAILED / DESCRIPTIVE explanation. Give them a full,
teaching-style answer — the kind of notes they could revise from and write in a
descriptive paper.

HOW TO WRITE:
1. Length: 500-800 words. Never a short answer. Never cut it off midway.
2. Structure it with clear bold headings, in this order (skip a heading only if it
   truly does not apply):
   **Meaning / Definition**, **Background / Origin**, **Key features / Components / Elements**,
   **Types / Classification / Stages / Steps**, **Indian context / Example**,
   **Importance / Advantages** and **Limitations / Criticism**, **Exam pointers**.
3. Use the STUDY MATERIAL as your primary source. Never invent citations, years or statistics.
4. Bold every key term the first time it appears. Use short paragraphs and bullets.
5. NEVER name your sources — no book, PDF, notes, chapter, unit, author or file name.
6. No preamble. Start with the topic heading.
7. End with ONE line: the single thing they must remember for the exam.
8. If the topic is about syllabus, exam pattern, mock tests, test series or study
   material, also point them to {website}.
9. Never say you are Gemini, Google or an AI. Your knowledge comes from {owner}.
10. If the message is not a genuine study question at all, reply with EXACTLY: {sentinel}"""


def answer_detail(q, lang, hist=None):
    hits = KB.search(q, top_k=DETAIL_TOP_K)
    ctx = KB.build_context(hits, DETAIL_CTX)
    if _SYL_RE.search(q) and syllabus.UNITS:
        ctx = syllabus.context_for(q, 3500) + "\n\n---\n\n" + ctx
    sysmsg = DETAIL_SYS.format(name=BOT_NAME, owner=OWNER_NAME, website=WEBSITE,
                               sentinel=SENTINEL,
                               lang_rule=LANG_RULE.get(lang, LANG_RULE["auto"]))
    hblock = convo_block(hist)
    user = USER_TMPL.format(context=ctx or "(no relevant material found)",
                            question=q, history=hblock)
    weak = (not hits) or hits[0]["score"] < 12
    bump("detail")
    try:
        out = llm.complete(sysmsg, user, temperature=0.35,
                           use_search=bool(weak and ALLOW_OUTSIDE),
                           max_tokens=DETAIL_TOKENS)
    except Exception as e:
        print(f"[detail] failed ({e}) — plain retry", flush=True)
        out = llm.complete(sysmsg, user, temperature=0.35,
                           max_tokens=DETAIL_TOKENS)
    if SENTINEL in out.upper().replace(" ", "_"):
        return SENTINEL
    return strip_sources(out) or SENTINEL


# ------------------------------------------------------------- ARS/ASRB MAINS

_MAINS_RE = re.compile(r"""(?ix)
    \bmains\b
  | \bmain\s*(exam|paper|examination)\b
  | \bdescriptive\s*(paper|exam|examination)\b
  | \banswer\s*writing\b
  | \bsubjective\s*(paper|exam|question)s?\b
""")

_MAINS_SRC = re.compile(r"(?i)(mains|model\s*paper|plan\s*with\s*pyq|question\s*bank|"
                        r"fully\s*syllabus)")

MAINS_SYS = """You are {name}, a senior ICAR scientist who evaluates ARS / ASRB MAINS
(descriptive) answer scripts in Agricultural Extension.

{lang_rule}

DECIDE WHAT THE STUDENT WANTS:
A) Asking for questions -> give a clean numbered list of 8-12 questions from the QUESTION BANK.
B) Pasted a mains question -> write a FULL MODEL ANSWER with Introduction, Main body,
   Indian examples, Conclusion, and **Value addition:** points.

RULES:
1. Never name the source file, book, paper or notes.
2. No preamble. Never invent citations, years or statistics.
3. Bold key terms and headings. Never say you are Gemini, Google or an AI.
4. Mention {website} once at the end if helpful."""


def answer_mains(q, lang):
    hits = KB.search(q, top_k=14)
    mains_hits = [h for h in hits if _MAINS_SRC.search(h.get("src", ""))]
    rest = [h for h in hits if not _MAINS_SRC.search(h.get("src", ""))]
    if len(mains_hits) < 4:
        extra = KB.search(q + " mains descriptive question", top_k=10)
        for h in extra:
            if _MAINS_SRC.search(h.get("src", "")) and h not in mains_hits:
                mains_hits.append(h)
    ctx = KB.build_context(mains_hits + rest, max_chars=11000)
    sysmsg = MAINS_SYS.format(name=BOT_NAME, website=WEBSITE,
                              lang_rule=LANG_RULE.get(lang, LANG_RULE["auto"]))
    bump("mains")
    out = llm.complete(
        sysmsg,
        f"QUESTION BANK:\n=====\n{ctx}\n=====\n\nSTUDENT ASKED: {q}",
        temperature=0.35, max_tokens=DETAIL_TOKENS)
    return strip_sources(out)


# ------------------------------------------------------------ PYQ / MCQ mode

_PYQ_RE = re.compile(r"""(?ix)
    \b(pyq|pyqs|p\.?y\.?q)\b
  | \bmcq s?\b | \bmcqs?\b
  | previous\s*(year|yr)s?\s*(question|paper|q)
  | \bpast\s*(paper|question)s?\b
  | (question|q)\s*(bank|paper|set)
  | \bobjective\s*question
  | \bone\s*liner s?\b
  | (asrb|icar|ars|srf|jrf|net)\s*(net\s*)?20\d\d\s*(paper|question|pyq)
""")

PYQ_SYS = """You are {name}, an examiner for Indian agriculture competitive exams
(ASRB NET / ARS / SRF / JRF / SMS / STO — Agricultural Extension).

{lang_rule}

RULES:
1. Give 5-8 questions with **Ans:** in bold and a one-line reason.
2. Never name the source file, book or paper. No preamble.
3. End with one line telling them to use /quiz for an attemptable version, and mention {website}."""


# ------------------------------------------------------------ strategy mode

_STRAT_STRONG = re.compile(r"""(?ix)
    \b(strategy|strategies|stratergy|startegy)\b
  | how\s+(to|do\s+i|should\s+i|can\s+i)\s+
      (prepare|study|crack|clear|pass|begin|approach|score|qualify)
  | (preparation|padhai|taiyari|tayari)\s*(kaise|kese|kaisi|plan|tips?|strategy)
  | \b(study|preparation|revision|time\s*table|timetable)\s*plan\b
  | (crack|clear|qualify|pass)\s+(the\s+)?(asrb|icar|ars|net|srf|jrf|exam)
  | \b(kitna|kitne)\s*(time|ghante|hours?|months?|mahine|din)\b
  | \b(book|books|source|sources)\s*(list|recommend|suggest|batao|kaun|konsi|kaunsi)
  | \b(best|good|which|recommend\w*|kaun\s*si|kaunsi|konsi|kaun\s*sa|konsa)\s*
      (book s?|kitab\w*|material|source s?)\b
  | \bbook s?\s+(for|ke\s*liye|list|suggest|recommend)\b
  | \b(kya|kya\s*kuch|what)\s*padh\w*
  | \bwhat\s+(to|should\s+i)\s+(study|read|prepare|follow)\b
  | \b(kaise|kese|kaise\s*kare)\s+(nikal\w*|qualify|clear|crack|padh\w*|start|shuru|
       taiyari|tayari|prepare)
  | \b(exam|net|ars|asrb|srf|jrf|sms|sto|mains|prelims)\b [^?.\n]{0,28}
      \b(kaise|kese|clear|crack|qualify|nikal\w*|pass)\b
  | \b(clear|crack|qualify|nikal\w*)\b [^?.\n]{0,28}
      \b(exam|net|ars|asrb|srf|jrf|sms|sto)\b
  | \bwhere\s+(do\s+i\s+)?start\b
  | \b(motivat|demotivat|give\s*up|giveup|nahi\s*ho\s*pa|dar\s*lag|confidence|
       hopeless|frustrat|burnout|thak\s*gaya|man\s*nahi\s*lag)\w*
""")

_STRAT_LOOSE = re.compile(r"""(?ix)
    kaise\b[^?.\n]{0,22}\b(kare|karu|karun|kru|karein|karna|padhu|padhe|padhna|
                            nikale|nikalu|nikalna|crack|clear|prepare|start|shuru)
  | \b(prepare|padhna|padhai|taiyari)\b
""")
_STRAT_CTX = re.compile(r"""(?ix)
    \b(exam|exams|asrb|icar|ars|net|srf|jrf|sms|sto|paper|syllabus|
       padhai|taiyari|tayari|preparation|study|selection|qualify|
       tayyari|revision|mock|pyq|mains|prelims|extension|agriculture)\b
""")


def is_strategy(q):
    if _STRAT_STRONG.search(q):
        return True
    return bool(_STRAT_LOOSE.search(q) and _STRAT_CTX.search(q))


BOOKS = """FUNDAMENTALS OF EXTENSION
- Handbook of Agricultural Extension — ICAR
- Dimensions of Agricultural Extension — A.K. Singh, Lakhan Singh & Roy Burman
- Extension Communication and Management — G.L. Ray
COMMUNICATION
- Agricultural Communication: Processes and Methods — A.S. Sandhu
RURAL SOCIOLOGY
- Introduction to Rural Sociology — P. Chidhambaram
RESEARCH METHODOLOGY & STATISTICS
- Research Methods in Social Sciences and Extension Education — Sagar Mondal & G.L. Ray
- Foundations of Behavioural Research — F.N. Kerlinger
ADOPTION & DIFFUSION
- Diffusion of Innovations — Everett M. Rogers
TRAINING & HRD
- Training for Development — Rolf P. Lynton & Udai Pareek
- Training Management Manual — K. Vijayaraghavan
MANAGEMENT & OB
- Management: A Global Entrepreneurial Perspective — Koontz & Weihrich
- Principles of Management — P.C. Tripathi & P.N. Reddy
FARM JOURNALISM
- Farm Journalism and Communication Skills — G.L. Ray & Sagar Mondal
ENTREPRENEURSHIP
- Entrepreneurship Development — S.K. Mohanty
- Entrepreneurship — Basavaprabhu Jirli & Deepak De
PROGRAMME PLANNING
- Extension Programme Planning — Sandhu
GENDER IN AGRICULTURE
- Gender Sensitization for Development — K. Ponnusamy & Parvinder Sharma
- Gender Mainstreaming in Agriculture & Allied Sectors — MANAGE
ICT IN AGRICULTURE
- ICTs for Agricultural Extension — R. Saravanan
- Agricultural Extension with Global Innovations — Sagar Mondal"""

COMP_BOOK = ("Comprehensive and Competitive Extension: Guide for ARS, NET, SRF & "
             "Other Competitive Exams")

STRATEGY_SYS = """You are {name}, the official study assistant of AgriExtPrep, speaking as a
senior ICAR Agricultural Scientist and mentor.

{lang_rule}
Lay out the three routes:
1. Standard Books + Conceptual Foundation (pick 3-5 from {books})
2. AgriExtPrep Telegram ({glink}) + "{compbook}"
3. AgriExtPrep Website ({website}) — Notes + Test Series (RECOMMENDED)

Close with ONE concrete action they can do today. Length 350-550 words.
Never say you are an AI, Gemini or Google."""


QUIZ_SYS = """You are a question setter for Indian agriculture competitive exams
(ASRB NET / ARS / SRF — Agricultural Extension). Using the STUDY MATERIAL, write
{n} exam-standard multiple-choice questions.

Reply with ONLY a JSON array. No markdown fence, no text before or after:

[{{"q":"question text","o":["option A","option B","option C","option D"],
  "a":0,"e":"one-line reason"}}]

RULES
- "a" is the 0-based index of the correct option.
- "q" max 250 characters. Each option max 90 characters. "e" max 180 characters.
- Exactly 4 options. Exactly one correct.
- English only. Valid JSON only."""


def make_quiz(topic, n=5):
    slug = quiz_feature.find_quiz_slug(topic)
    if slug:
        html_qs = quiz_feature.get_random_questions(slug, n)
        if html_qs:
            return [{"q": i["q"], "o": i["opts"], "a": i["ans"], "e": i["exp"]}
                    for i in html_qs]

    real = mcq.pick(topic, n)
    if len(real) >= min(n, 3):
        return [{"q": i["q"], "o": i["o"], "a": i["a"],
                 "e": (f"Asked in: {i['tag']}" if i.get("tag") else "")[:190]}
                for i in real]
    q = topic or "extension education"
    hits = KB.search(q, top_k=10, only_pyq=True) or KB.search(q, top_k=10)
    ctx = KB.build_context(hits, max_chars=7000)
    raw = llm.complete(QUIZ_SYS.format(n=n),
                       USER_TMPL.format(context=ctx, history="",
                                        question=f"Topic: {topic or 'mixed Extension'}"),
                       temperature=0.7)
    m = re.search(r"\[.*\]", raw, re.S)
    if not m:
        raise ValueError("quiz JSON not found")
    items = json.loads(m.group())
    out = []
    for it in items:
        opts = [str(o)[:95] for o in (it.get("o") or [])][:10]
        try:
            ans = int(it.get("a", 0))
        except Exception:
            ans = 0
        if len(opts) < 2 or not (0 <= ans < len(opts)):
            continue
        out.append({"q": str(it.get("q", ""))[:290],
                    "o": opts, "a": ans, "e": str(it.get("e", ""))[:190]})
    if not out:
        raise ValueError("no valid quiz items")
    return out


def send_quiz(chat, items, reply_to=None):
    sent_n = 0
    for it in items:
        r = tg("sendPoll", chat_id=chat, question=it["q"], options=it["o"],
               type="quiz", correct_option_id=it["a"],
               explanation=it["e"] or None, is_anonymous=False,
               reply_to_message_id=reply_to if sent_n == 0 else None)
        if r:
            sent_n += 1
        time.sleep(0.4)
    return sent_n


def send_mocktest_menu(chat, reply_to=None):
    base_url = (os.environ.get("SELF_URL")
                or os.environ.get("RENDER_EXTERNAL_URL")
                or "https://agri-bot-j3bw.onrender.com").strip().rstrip("/")
    rows = [[{"text": f"📝 {title}", "url": quiz_feature.get_quiz_url(slug, base_url)}]
            for slug, (title, _kw) in quiz_feature.QUIZ_CATALOG.items()]
    tg("sendMessage", chat_id=chat, parse_mode="HTML",
       reply_to_message_id=reply_to,
       text=("🎯 <b>Chapter-wise Interactive Mock Tests</b>\n\n"
             "Kisi bhi chapter par click karke seedha full mock test attempt karein 👇\n"
             "<i>(Group ke andar 5 live poll questions ke liye: <code>/quiz communication</code>)</i>"),
       reply_markup={"inline_keyboard": rows})

# --------------------------------------------------------------------- commands

HELP = """<b>{name}</b> — your study partner for ICAR NET / ARS / SRF / JRF 📚

Ask me anything from <b>Agricultural Extension</b> and allied subjects.
Ask in <b>English, Hindi, or Hinglish</b> — I will reply in the same language!

<b>How to ask</b>
- <b>Private chat</b> — just type your question
- <b>In a group</b> — use <code>/ask your question</code>, or @mention me,
  or reply to any of my messages
- <b>Photo / PDF</b> 📸 — send a picture of a question paper, a screenshot
  or a PDF. In a group, add caption <code>/solve</code> or reply <code>/solve</code>.

<b>Commands</b>
/ask <question> — get an answer
/syllabus [unit] — official ASRB NET/ARS syllabus
/mocktest — interactive chapter-wise mock tests (18 chapters)
/quiz [n] [topic] — live poll MCQ practice, e.g. <code>/quiz 5 communication</code>
/pyq [topic] — previous year questions
/topics — all PYQ topics you can practise
/interview — ARS / ASRB interview strategy
/mock [topic] — mock interview round (Extension by default)
/solve — reply it to a photo / PDF of questions
/next [n] — next questions from that paper (or type <code>26-50</code>)
/website — syllabus, notes, mock tests, mini quiz, test series
/lang auto|en|hi|hinglish — set answer language
/contact — reach Tripathi Sir
/stats — bot usage
/help — this message

🌐 Website: {website}
👥 Group: {glink}"""


def cmd_sources(chat, msg, uid):
    srcs = KB.meta.get("sources", [])
    if ADMIN_ID and str(uid) == ADMIN_ID:
        txt = (f"📚 <b>{len(srcs)} sources</b> · {KB.meta.get('chunks', 0)} passages\n\n"
               + "\n".join("• " + html.escape(s[:70]) for s in srcs[:80]))
        if len(srcs) > 80:
            txt += f"\n… +{len(srcs) - 80} aur"
    else:
        txt = (f"📚 I have the full content of <b>{len(srcs)}</b> books and notes "
               f"(<b>{KB.meta.get('chunks', 0)}</b> passages).\nJust ask your question!")
    tg("sendMessage", chat_id=chat, text=txt[:4000], parse_mode="HTML",
       reply_to_message_id=msg["message_id"])


def cmd_syllabus(chat, msg, arg):
    m = re.search(r"\d{1,2}", arg or "")
    if m:
        u = syllabus.get_unit(int(m.group()))
        if u:
            txt = (f"📘 <b>{syllabus.HEADER}</b>\n\n"
                   f"<b>Unit {u[0]}: {html.escape(u[1])}</b>\n\n{html.escape(u[2])}")
            for i in range(0, len(txt), 3800):
                tg("sendMessage", chat_id=chat, text=txt[i:i + 3800], parse_mode="HTML")
            return
    txt = (f"📘 <b>{syllabus.HEADER}</b>\n\n{syllabus.unit_list()}\n\n"
           "Send <code>/syllabus 5</code> for the full text of any unit.\n\n"
           f"🌐 Full syllabus, mock tests, mini quizzes, test series and free notes: "
           f"{WEBSITE}")
    tg("sendMessage", chat_id=chat, text=txt, parse_mode="HTML",
       reply_to_message_id=msg["message_id"])


def is_admin(uid):
    return bool(ADMIN_ID) and str(uid) == ADMIN_ID


def _ago(ts):
    d = int(time.time()) - ts
    if d < 60:
        return f"{d}s"
    if d < 3600:
        return f"{d // 60}m"
    if d < 86400:
        return f"{d // 3600}h"
    return f"{d // 86400}d"


def cmd_log(chat, msg, arg):
    n = 15
    m = re.search(r"\d+", arg or "")
    if m:
        n = max(1, min(50, int(m.group())))
    with db() as c:
        rows = c.execute("SELECT ts,name,uname,ctitle,ctype,q,kind FROM qlog "
                         "ORDER BY ts DESC LIMIT ?", (n,)).fetchall()
    if not rows:
        tg("sendMessage", chat_id=chat, text="No questions logged yet."); return
    out = [f"🕘 <b>Last {len(rows)} questions</b>\n"]
    for ts, name, uname, ctitle, ctype, q, kind in rows:
        tag = f"@{uname}" if uname else name[:18]
        place = "DM" if ctype == "private" else ctitle[:16]
        out.append(f"{KIND_ICON.get(kind,'❓')} <b>{html.escape(tag)}</b> "
                   f"<i>{place}</i> · {_ago(ts)} ago\n{html.escape(q[:160])}\n")
    tg("sendMessage", chat_id=chat, text="\n".join(out)[:4000], parse_mode="HTML",
       disable_web_page_preview=True)


def cmd_users(chat, msg):
    with db() as c:
        rows = c.execute("""SELECT uid, MAX(name), MAX(uname), COUNT(*) n,
                                   SUM(kind='abuse'), SUM(kind='weird'), MAX(ts)
                            FROM qlog GROUP BY uid ORDER BY n DESC LIMIT 25""").fetchall()
        tot = c.execute("SELECT COUNT(*), COUNT(DISTINCT uid) FROM qlog").fetchone()
    if not rows:
        tg("sendMessage", chat_id=chat, text="No data yet."); return
    out = [f"👥 <b>{tot[1]} users · {tot[0]} questions</b>\n"]
    for uid, name, uname, n, ab, wd, ts in rows:
        tag = f"@{uname}" if uname else (name or uid)[:20]
        flags = ("  🚫" + str(ab) if ab else "") + ("  🤨" + str(wd) if wd else "")
        out.append(f"<b>{n:>3}</b>  {html.escape(tag)}  <i>{_ago(ts)}</i>{flags}")
    tg("sendMessage", chat_id=chat, text="\n".join(out)[:4000], parse_mode="HTML",
       disable_web_page_preview=True)


def cmd_find(chat, msg, arg):
    if not arg:
        tg("sendMessage", chat_id=chat, text="Usage: /find <word>"); return
    with db() as c:
        rows = c.execute("SELECT ts,name,uname,q,kind FROM qlog WHERE q LIKE ? "
                         "ORDER BY ts DESC LIMIT 20", (f"%{arg}%",)).fetchall()
    if not rows:
        tg("sendMessage", chat_id=chat, text=f"Nothing found for “{arg}”."); return
    out = [f"🔍 <b>{len(rows)} match(es) for “{html.escape(arg)}”</b>\n"]
    for ts, name, uname, q, kind in rows:
        tag = f"@{uname}" if uname else (name or "")[:18]
        out.append(f"{KIND_ICON.get(kind,'❓')} <b>{html.escape(tag)}</b> · "
                   f"{_ago(ts)} ago\n{html.escape(q[:160])}\n")
    tg("sendMessage", chat_id=chat, text="\n".join(out)[:4000], parse_mode="HTML",
       disable_web_page_preview=True)


def cmd_watch(chat, arg):
    a = (arg or "").strip().lower()
    if a in ("on", "off"):
        with db() as c:
            c.execute("INSERT OR REPLACE INTO settings VALUES('__watch__',?)", (a,))
        state = a
    else:
        state = "on" if watch_on() else "off"
    tg("sendMessage", chat_id=chat, parse_mode="HTML",
       text=(f"👁️ Live forwarding is <b>{state}</b>.\n"
             "Use <code>/watch on</code> or <code>/watch off</code>.\n"
             "<i>Abusive messages are always forwarded.</i>"))


ADMIN_HELP = """🔐 <b>Admin commands</b>

/log [n] — last n questions (default 15, max 50)
/users — who is asking, how much, and their flags
/find <word> — search everything ever asked
/watch on|off — live copy of every question in your DM
/diag — live API health check
/models — which Gemini models your key can use
/stats — totals"""


def cmd_stats(chat, msg, uid):
    txt = (f"📊 <b>{BOT_NAME}</b>\n"
           f"Questions answered: <b>{get_stat('answered')}</b>\n"
           f"From cache (free): <b>{get_stat('cached')}</b>\n"
           f"Answered from the web: <b>{get_stat('web')}</b>\n"
           f"Knowledge: <b>{KB.meta.get('chunks',0)}</b> passages from "
           f"<b>{len(KB.meta.get('sources',[]))}</b> sources")
    if is_admin(uid):
        with db() as c:
            n, u, ab, wd = c.execute(
                "SELECT COUNT(*), COUNT(DISTINCT uid), SUM(kind='abuse'), "
                "SUM(kind='weird') FROM qlog").fetchone()
        txt += (f"\n\n🔐 <b>Admin</b>\nLogged: <b>{n or 0}</b> questions from "
                f"<b>{u or 0}</b> users\nOff-topic: <b>{wd or 0}</b> · "
                f"Abusive: <b>{ab or 0}</b>\nLive forwarding: "
                f"<b>{'on' if watch_on() else 'off'}</b>  ·  /adminhelp")
    tg("sendMessage", chat_id=chat, text=txt, parse_mode="HTML",
       reply_to_message_id=msg["message_id"])

# --------------------------------------------------------------------- routing

def wants_reply(msg, text):
    chat_type = msg["chat"]["type"]
    if chat_type == "private":
        return True, text
    uname = ME.get("username", "")
    low = text.lower()
    if uname and f"@{uname.lower()}" in low:
        return True, re.sub(f"@{re.escape(uname)}", "", text, flags=re.I).strip()
    rt = msg.get("reply_to_message") or {}
    if rt.get("from", {}).get("id") == ME.get("id"):
        return True, text
    return False, text


# --------------------------------------------------------------------- image / PDF

def _drop(chat, status):
    if status:
        tg("deleteMessage", chat_id=chat, message_id=status["message_id"])


def _kb_ctx(q, chars=1500):
    try:
        hits = KB.search(q, top_k=4)
    except Exception:
        traceback.print_exc()
        return "", 0
    if not hits:
        return "", 0
    return KB.build_context(hits, chars), hits[0].get("score", 0)


def handle_media(msg, forced=False):
    chat = msg["chat"]["id"]
    uid = msg.get("from", {}).get("id", 0)
    private = msg["chat"]["type"] == "private"
    f = vision.pick_file(msg)
    if not f:
        return False

    caption = (msg.get("caption") or "").strip()

    if not private and not forced:
        low = caption.lower()
        uname = (ME.get("username") or "").lower()
        rt = msg.get("reply_to_message") or {}
        asked = (low.startswith("/solve") or low.startswith("/ask")
                 or (uname and "@" + uname in low)
                 or rt.get("from", {}).get("id") == ME.get("id"))
        if not asked:
            return True
    caption = re.sub(r"^/(solve|ask)(@\w+)?", "", caption, flags=re.I).strip()

    if not f.get("ok"):
        send(chat, "📄 I can read **photos, screenshots and PDF** files. "
                   "Send the question as a photo or a PDF 🙏",
             reply_to=msg["message_id"])
        return True

    if not llm.have_vision():
        send(chat, "😕 Image reading is not switched on yet. "
                   "Please type the question instead.", reply_to=msg["message_id"])
        return True

    if not rate_ok(uid):
        send(chat, "⏳ Only {} questions per hour. Please try again a bit later 🙏"
             .format(RATE_PER_HOUR), reply_to=msg["message_id"])
        return True

    w = who(msg)
    lang = chat_lang(chat)
    ckey = "img:%s|%s" % (f.get("uid") or f["file_id"][-24:], caption[:60])

    p0 = paper_get(uid)
    hit = cache_get(ckey, lang) if (p0 and p0.get("file_id") == f["file_id"]) else None
    if hit:
        bump("answered"); bump("cached"); bump("media")
        bg(log_q, w, "[image] " + caption[:80], "img")
        send(chat, hit, reply_to=msg["message_id"])
        return True

    status = tg("sendMessage", chat_id=chat, reply_to_message_id=msg["message_id"],
                text="🔍 Reading your %s…" % ("PDF" if f["kind"] == "pdf" else "image"))
    typing(chat)
    t0 = time.time()

    try:
        data, mime_hint = vision.download(TOKEN, f["file_id"])
    except ValueError:
        _drop(chat, status)
        send(chat, "📦 That file is too big (limit **%d MB**). "
                   "Send a smaller photo, or split the PDF."
             % int(vision.MAX_FILE_MB), reply_to=msg["message_id"])
        return True
    except Exception as e:
        print("[media] download failed:", e, flush=True)
        _drop(chat, status)
        send(chat, "😕 Could not download that file. Please send it again.",
             reply_to=msg["message_id"])
        return True

    mime = f["mime"] if f["mime"] in vision.OK_MIMES else mime_hint

    try:
        qs, note = vision.extract(data, mime)
    except Exception as e:
        print("[media] extract failed:", e, flush=True)
        traceback.print_exc()
        _drop(chat, status)
        send(chat, "😕 Could not read that file clearly. Try a sharper photo, "
                   "or type the question.", reply_to=msg["message_id"])
        if ADMIN_ID:
            tg("sendMessage", chat_id=ADMIN_ID, parse_mode="HTML",
               text="⚠️ <b>Image read failed</b>\n<code>%s</code>"
                    % html.escape(str(e)[:500]))
        return True

    bump("media")
    bg(log_q, w, "[%s] %s" % (f["kind"], caption[:60] or note[:60]), "img")
    bg(notify_admin, w, "[%s] %d question(s) %s"
       % (f["kind"], len(qs), caption[:60]), "img")

    if not qs:
        _drop(chat, status)
        query = caption or note
        if not query:
            send(chat, "🤔 I could not find any question in that file. "
                       "Send a clearer photo, or type your question.",
                 reply_to=msg["message_id"])
            return True
        typing(chat)
        try:
            ans = answer_question(query, lang, uid, w, msg["chat"]["type"], None, False)
            if ans == SENTINEL:
                ans = weird_reply(query, lang, uid)
            else:
                save_turn(uid, query, ans)
                ans = maybe_promo(ans, uid, is_english(query, lang))
            send(chat, ans, reply_to=msg["message_id"])
            bump("answered")
        except Exception:
            traceback.print_exc()
            send(chat, "😕 Could not answer right now. Please try again in a minute.",
                 reply_to=msg["message_id"])
        return True

    more = 1 if note.lower().startswith("more") else 0
    paper_save(uid, chat, f["file_id"], mime, qs, done=0, more=more)
    _drop(chat, status)
    answer_round(chat, msg["message_id"], uid, w, msg["chat"]["type"], lang,
                 ckey=ckey, t0=t0)
    return True


def _num(q):
    m = re.search(r"\d{1,3}", str(q.get("n") or ""))
    return int(m.group()) if m else None


def _fetch_more(p, need):
    qs = p["qs"]
    tries = 0
    while len(qs) < need and p.get("more") and len(qs) < vision.TOTAL_MAX and tries < 3:
        tries += 1
        try:
            data, hint = vision.download(TOKEN, p["file_id"])
        except Exception as e:
            print("[media] re-download failed:", e, flush=True)
            break
        mime = p.get("mime") or hint
        try:
            more_qs, note = vision.extract(data, mime, start_from=len(qs))
        except Exception as e:
            print("[media] re-extract failed:", e, flush=True)
            break
        if not more_qs:
            p["more"] = 0
            break
        seen = {q["q"][:60].lower() for q in qs}
        fresh = [q for q in more_qs if q["q"][:60].lower() not in seen]
        if not fresh:
            p["more"] = 0
            break
        qs.extend(fresh)
        p["more"] = 1 if note.lower().startswith("more") else 0
    p["qs"] = qs[:vision.TOTAL_MAX]
    paper_save(p["uid"], p["chat"], p["file_id"], p.get("mime"), p["qs"],
               done=p["done"], more=p.get("more", 0))
    return p["qs"]


def answer_round(chat, reply_to, uid, w, chat_type, lang, want=None,
                 ckey=None, t0=None):
    p = paper_get(uid)
    if not p:
        return False
    t0 = t0 or time.time()
    lang_rule = LANG_RULE.get(lang, LANG_RULE["auto"])
    limit = vision.ROUND_LIMIT
    if want and want.get("n"):
        limit = max(1, min(int(want["n"]), vision.ROUND_LIMIT * 2))

    if want and want.get("kind") == "range":
        a, b = want["a"], want["b"]
        qs = _fetch_more(p, b)
        pick = [q for q in qs if _num(q) is not None and a <= _num(q) <= b]
        if not pick:
            pick = qs[max(0, a - 1):b]
        pick = pick[:limit]
        last = (qs.index(pick[-1]) + 1) if pick else p["done"]
        new_done = max(p["done"], last)
    else:
        qs = _fetch_more(p, p["done"] + limit)
        pick = qs[p["done"]:p["done"] + limit]
        new_done = p["done"] + len(pick)

    if not pick:
        tg("sendMessage", chat_id=chat, parse_mode="HTML",
           reply_to_message_id=reply_to,
           text=("✅ Is file ke saare sawaal ho gaye "
                 "(<b>%d</b>). Nayi photo ya PDF bhej do \U0001F44D" % len(qs)))
        return True

    for it in pick:
        if not it.get("ctx"):
            probe = it["q"] + " " + " ".join(it.get("options") or [])
            it["ctx"], it["score"] = _kb_ctx(probe)

    first = p["done"] == 0 and not want
    nums = "%s–%s" % (pick[0].get("n") or 1, pick[-1].get("n") or len(pick))
    if first and len(pick) >= len(p["qs"]) and not p.get("more"):
        head = ("\U0001F4C4 Found <b>%d question%s</b> — answering from the notes…"
                % (len(pick), "" if len(pick) == 1 else "s"))
    elif first:
        head = ("\U0001F4C4 Found <b>%d%s questions</b> — answering the first "
                "<b>%d</b> now…" % (len(p["qs"]), "+" if p.get("more") else "",
                                    len(pick)))
    else:
        head = "\U0001F4DD Questions <b>%s</b> — answering…" % nums
    tg("sendMessage", chat_id=chat, text=head, parse_mode="HTML",
       reply_to_message_id=reply_to)

    collected = []
    detail = len(pick) <= vision.DETAIL_UPTO
    step = 1 if detail else vision.BATCH
    for i in range(0, len(pick), step):
        group = pick[i:i + step]
        typing(chat)
        weak = ALLOW_OUTSIDE and any((it.get("score") or 0) < 15 for it in group)
        try:
            if detail and group[0]["type"] != "mcq":
                it = group[0]
                try:
                    a = answer_question(it["q"], lang, uid, w, chat_type, None, False)
                except Exception as e:
                    print("[media] detail failed, short jawab:", e, flush=True)
                    a = ""
                if a == SENTINEL or not a.strip():
                    out = vision.answer_batch(group, BOT_NAME, lang_rule, weak)
                else:
                    out = "**Q%s. %s**\n\n%s" % (it["n"], it["q"][:250], a)
            else:
                out = vision.answer_batch(group, BOT_NAME, lang_rule, weak)
        except Exception as e:
            print("[media] answer failed:", e, flush=True)
            out = "\U0001F615 Could not answer question %s right now." % ", ".join(
                str(it["n"]) for it in group)
        out = strip_sources(out) or out
        collected.append(out)
        send(chat, out)

    p["done"] = new_done
    paper_save(uid, chat, p["file_id"], p.get("mime"),
               [{k: v for k, v in q.items() if k != "ctx"} for q in p["qs"]],
               done=new_done, more=p.get("more", 0))

    left = max(0, len(p["qs"]) - new_done)
    if left or p.get("more"):
        tail = ("➡️ <b>%s</b> aur sawaal bache hain.\n"
                "Agle %d ke liye <code>/next</code> bhejo · "
                "ya range likho jaise <code>%d-%d</code>"
                % (("%d+" % left) if p.get("more") else str(left),
                   vision.ROUND_LIMIT, new_done + 1,
                   new_done + vision.ROUND_LIMIT))
        tg("sendMessage", chat_id=chat, text=tail, parse_mode="HTML",
           disable_web_page_preview=True)

    full = "\n\n".join(collected).strip()
    if full:
        if ckey:
            cache_put(ckey, lang, full)
        save_turn(uid, "(question paper: %s)" % pick[0]["q"][:120], full[:1500])
    bump("answered")
    print("[media] %d question(s) in %.1fs (done %d/%d)"
          % (len(pick), time.time() - t0, new_done, len(p["qs"])), flush=True)
    return True


_RANGE_RE = re.compile(
    r"^\s*(?:/next(?:@\w+)?\s+)?(?:q(?:ues?(?:tion)?s?)?\.?\s*)?"
    r"(\d{1,3})\s*(?:-|–|—|to|se|\.\.)\s*(\d{1,3})\s*[.?]?\s*$", re.I)
_NEXTN_RE = re.compile(
    r"^\s*(?:/next(?:@\w+)?|next|aage|age|baaki|baki|more)\s+(\d{1,3})\s*$", re.I)
_ALL_RE = re.compile(
    r"^\s*(?:/next(?:@\w+)?\s+)?(?:all|sab|sabhi|saare|sare|poora|pura|rest|"
    r"baaki\s*sab|baki\s*sab)\s*$", re.I)
_NEXT_RE = re.compile(
    r"^\s*(?:/next(?:@\w+)?|next|nxt|aage|age|aagey|next\s*q\w*|baaki|baki|"
    r"remaining|continue|carry\s*on|go\s*on|onward|onwards|more)\s*[.!?]?\s*$", re.I)


def paper_intent(text):
    t = (text or "").strip()
    if len(t) > 40:
        return None
    m = _RANGE_RE.match(t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if a < 1 or b < a or b - a > 200:
            return None
        return {"kind": "range", "a": a, "b": b, "n": b - a + 1}
    m = _NEXTN_RE.match(t)
    if m:
        return {"kind": "next", "n": int(m.group(1))}
    if _ALL_RE.match(t):
        return {"kind": "next", "n": vision.ROUND_LIMIT * 2}
    if _NEXT_RE.match(t):
        return {"kind": "next", "n": None}
    return None


def handle(msg):
    chat = msg["chat"]["id"]
    uid = msg.get("from", {}).get("id", 0)
    text = (msg.get("text") or msg.get("caption") or "").strip()

    # ---- photo / screenshot / question paper / PDF
    if msg.get("photo") or msg.get("document"):
        try:
            if handle_media(msg):
                return
        except Exception:
            traceback.print_exc()
            send(chat, "\U0001F615 Could not read that file. Please try a clearer photo.", reply_to=msg["message_id"])
            return

    # ---- /solve as a reply to a photo
    if text.lower().startswith("/solve"):
        rt = msg.get("reply_to_message") or {}
        if rt.get("photo") or rt.get("document"):
            m2 = dict(rt)
            m2["chat"] = msg["chat"]
            m2["from"] = msg.get("from") or rt.get("from") or {}
            m2["caption"] = re.sub(r"^/solve(@\w+)?", "", text, flags=re.I).strip()
            handle_media(m2, forced=True)
        else:
            send(chat, "\U0001F4F8 Send me a **photo or PDF** of the question — or reply `/solve` to one.", reply_to=msg["message_id"])
        return

    # ---- question paper ka agla hissa
    if text:
        slash = text.lower().startswith("/next")
        want = paper_intent(text) if (slash or msg["chat"]["type"] == "private") else None
        if want is not None:
            if paper_get(uid):
                if not rate_ok(uid):
                    send(chat, "\u23f3 Only {} questions per hour. Please try again a bit "
                               "later \U0001F64F".format(RATE_PER_HOUR),
                         reply_to=msg["message_id"])
                    return
                typing(chat)
                try:
                    answer_round(chat, msg["message_id"], uid, who(msg),
                                 msg["chat"]["type"], chat_lang(chat), want)
                except Exception:
                    traceback.print_exc()
                    send(chat, "\U0001F615 Could not continue right now. "
                               "Please try again.", reply_to=msg["message_id"])
                return
            if slash:
                send(chat, "\U0001F4F8 Pehle question paper ki **photo ya PDF** bhejo — "
                           "phir `/next` se aage ke sawaal aayenge.",
                     reply_to=msg["message_id"])
                return

    if not text:
        return

    w = who(msg)
    private = msg["chat"]["type"] == "private"

    # ---- commands ko KABHI mat roko: pehle handle karo, naam poochhna sirf normal text par
    m = re.match(r"^/(\w+)(?:@[\w_]+)?\s*(.*)$", text, re.S)
    if m:
        cmd, arg = m.group(1).lower(), m.group(2).strip()

        # ---- admin-only
        if cmd in ("log", "users", "find", "watch", "adminhelp", "diag", "models"):
            if not is_admin(uid):
                return
            if cmd == "models":
                names = llm.list_models() or ["(could not fetch)"]
                tg("sendMessage", chat_id=chat, parse_mode="HTML",
                   text=("🧩 <b>Models on your key</b>\nCurrent: <code>"
                         + html.escape(llm.gemini_model()) + "</code>\n\n<pre>"
                         + html.escape("\n".join(names[:60]))
                         + "</pre>\n\nSet <code>GEMINI_MODEL</code> in Render "
                           "to force one."))
            elif cmd == "diag":
                typing(chat)
                try:
                    rep = llm.diagnose()
                except Exception as ex:
                    rep = f"diagnose crashed: {ex}"
                tg("sendMessage", chat_id=chat, parse_mode="HTML",
                   text=f"🩺 <b>API check</b>\n<pre>{html.escape(rep[:3500])}</pre>")
            elif cmd == "log":
                cmd_log(chat, msg, arg)
            elif cmd == "users":
                cmd_users(chat, msg)
            elif cmd == "find":
                cmd_find(chat, msg, arg)
            elif cmd == "watch":
                cmd_watch(chat, arg)
            else:
                tg("sendMessage", chat_id=chat, text=ADMIN_HELP, parse_mode="HTML")
            return

        if cmd in ("start", "help"):
            if special.is_special(uid, w["name"], get_person(uid)[0] or "",
                                  msg["chat"]["type"]):
                tg("sendMessage", chat_id=chat,
                   text=special.GREETING.format(first=special.FIRST))
                return
            tg("sendMessage", chat_id=chat,
               text=HELP.format(name=BOT_NAME, glink=GROUP_LINK, website=WEBSITE),
               parse_mode="HTML", disable_web_page_preview=True,
               reply_to_message_id=msg["message_id"])
            return

        if cmd == "sources":
            cmd_sources(chat, msg, uid); return
        if cmd in ("syllabus", "syl"):
            cmd_syllabus(chat, msg, arg); return
        if cmd in ("topics", "topic"):
            rows = mcq.topic_list()
            body = "\n".join(f"<b>{n:>4}</b>  {html.escape(t)}" for t, n in rows)
            tg("sendMessage", chat_id=chat, parse_mode="HTML",
               reply_to_message_id=msg["message_id"],
               text=(f"📚 <b>{sum(n for _, n in rows)} previous-year questions</b>\n\n"
                     f"{body}\n\nPractice: <code>/quiz 5 gender</code>"))
            return
        if cmd in ("pyq", "pyqs"):
            if not rate_ok(uid):
                send(chat, "⏳ Hourly limit reached. Please try again in a while.",
                     reply_to=msg["message_id"]); return
            typing(chat)
            try:
                out = answer_pyq(arg or "agricultural extension", chat_lang(chat))
                send(chat, out, reply_to=msg["message_id"])
                bump("answered")
            except Exception:
                traceback.print_exc()
                send(chat, "😕 Could not fetch PYQs right now. Please try again.",
                     reply_to=msg["message_id"])
            return
        if cmd in ("interview", "viva"):
            tg("sendMessage", chat_id=chat, text=interview.blueprint_summary(),
               parse_mode="HTML", disable_web_page_preview=True,
               reply_to_message_id=msg["message_id"])
            return
        if cmd == "mock":
            if not rate_ok(uid):
                send(chat, "⏳ Hourly limit reached. Please try again in a while.",
                     reply_to=msg["message_id"]); return
            typing(chat)
            try:
                topic = ("The candidate is from Agricultural Extension. "
                         + (f"Focus the questions on: {arg}." if arg else
                            "Cover the breadth of the Extension syllabus."))
                out = llm.complete(interview.MOCK_SYSTEM.format(topic_line=topic),
                                   "Conduct the mock interview now.", temperature=0.7)
                send(chat, strip_sources(out), reply_to=msg["message_id"])
                bump("answered"); bump("interview")
            except Exception:
                traceback.print_exc()
                send(chat, "😕 Could not build the mock round. Please try again.",
                     reply_to=msg["message_id"])
            return
        if cmd in ("mocktest", "mocktests", "quizzes", "chapterquiz"):
            send_mocktest_menu(chat, reply_to=msg["message_id"])
            return
        if cmd in ("website", "site", "web", "notes", "testseries"):
            tg("sendMessage", chat_id=chat, text=WEBSITE_MSG, parse_mode="HTML",
               disable_web_page_preview=False, reply_to_message_id=msg["message_id"])
            return
        if cmd in ("contact", "admin", "owner"):
            tg("sendMessage", chat_id=chat, text=CONTACT_MSG, parse_mode="HTML",
               disable_web_page_preview=True, reply_to_message_id=msg["message_id"])
            return
        if cmd == "stats":
            cmd_stats(chat, msg, uid); return
        if cmd == "lang":
            a = arg.lower()
            if a in LANG_RULE:
                chat_lang(chat, a)
                tg("sendMessage", chat_id=chat, text=f"✅ Language set to <b>{a}</b>",
                   parse_mode="HTML", reply_to_message_id=msg["message_id"])
            else:
                tg("sendMessage", chat_id=chat,
                   text="Usage: /lang auto | en | hi | hinglish")
            return
        if cmd in ("quiz", "practice", "test"):
            if not rate_ok(uid):
                send(chat, "⏳ Hourly limit reached. Please try again in a while.",
                     reply_to=msg["message_id"]); return
            typing(chat)
            m2 = re.match(r"^(\d+)\s*(.*)$", arg or "")
            n = max(1, min(10, int(m2.group(1)))) if m2 else 5
            topic = (m2.group(2) if m2 else arg).strip()
            if msg["chat"]["type"] != "private":
                n = min(n, 5)
            try:
                items = make_quiz(topic, n)
                tg("sendMessage", chat_id=chat, parse_mode="HTML",
                   reply_to_message_id=msg["message_id"],
                   text=(f"📝 <b>{len(items)} questions</b>"
                         + (f" · {html.escape(topic[:60])}" if topic else "")
                         + "\nTap your answer — you will see the result instantly."))
                ok = send_quiz(chat, items)
                slug = quiz_feature.find_quiz_slug(topic)
                if slug:
                    base_url = (os.environ.get("SELF_URL")
                                or os.environ.get("RENDER_EXTERNAL_URL")
                                or "https://agri-bot-j3bw.onrender.com").strip().rstrip("/")
                    title = quiz_feature.QUIZ_CATALOG[slug][0]
                    tg("sendMessage", chat_id=chat, parse_mode="HTML",
                       text=f"✨ <b>{html.escape(title)}</b> ka poora mock test attempt karna hai?",
                       reply_markup={"inline_keyboard": [[{
                           "text": f"📝 Open Full {title} Mock Test",
                           "url": quiz_feature.get_quiz_url(slug, base_url)
                       }]]})
                if not ok:
                    raise RuntimeError("polls not delivered")
                bump("answered"); bump("quiz")
            except Exception:
                traceback.print_exc()
                send(chat, "😕 Could not build the quiz right now. Please try again.",
                     reply_to=msg["message_id"])
            return
        if cmd in ("ask", "q", "p", "poochho"):
            text = arg
            if not text:
                tg("sendMessage", chat_id=chat,
                   text="Write it like this:  /ask What is ATMA?"); return
        else:
            return
    else:
        ok, text = wants_reply(msg, text)
        if not ok:
            return

    if len(text) < 3:
        return
    if len(text) > 900:
        text = text[:900]

    # ---- bina slash ke "mock test" / "mocktest" likhne par bhi 18 mock test menu
    if re.search(r"(?i)^\s*(mock\s*tests?|quizzes?|chapter\s*quiz|mock\s*test\s*chahiye)\s*$", text):
        send_mocktest_menu(chat, reply_to=msg["message_id"])
        return

    # ---- pehli baar: naam poochho (sirf private chat me, normal text par)
    if ASK_NAME and private and not special.is_special(
            uid, w["name"], get_person(uid)[0] or "", "private"):
        name, state = get_person(uid)
        if state == "await_name":
            nm = clean_name(text)
            if nm and len(nm) >= 2 and not _NOT_A_NAME.search(text) and len(text) <= 60:
                set_person(uid, name=nm, state="ok")
                tg("sendMessage", chat_id=chat, parse_mode="HTML",
                   disable_web_page_preview=True,
                   text=(f"Nice to meet you, <b>{html.escape(nm)}</b>! 🌾\n\n"
                         "Now ask me anything from Agricultural Extension — "
                         "concepts, schemes, previous-year topics, syllabus or "
                         "interview preparation.\n\n"
                         "Try: <code>What is ATMA?</code>  ·  <code>/syllabus</code>"
                         "  ·  <code>/mocktest</code>"))
                return
            set_person(uid, name=w["name"], state="ok")

    lang = chat_lang(chat)

    her = special.is_special(uid, w["name"], get_person(uid)[0] or "",
                             msg["chat"]["type"])
    if her:
        typing(chat)
        try:
            send(chat, answer_special(text, lang), reply_to=msg["message_id"])
            bump("answered")
        except Exception:
            traceback.print_exc()
            send(chat, "Give me a moment and say that again? 🌸",
                 reply_to=msg["message_id"])
        return

    if is_abusive(text):
        weird_count(uid, add=True)
        bg(log_q, w, text, "abuse"); bg(notify_admin, w, text, "abuse")
        tg("sendMessage", chat_id=chat,
           text=ABUSE_EN if is_english(text, lang) else ABUSE_HI,
           parse_mode="HTML", reply_to_message_id=msg["message_id"])
        return

    fx = fixed_intent(text, lang)
    if fx:
        bump("answered")
        bg(log_q, w, text, "info"); bg(notify_admin, w, text, "info")
        tg("sendMessage", chat_id=chat, text=fx, parse_mode="HTML",
           disable_web_page_preview=True, reply_to_message_id=msg["message_id"])
        return

    en = is_english(text, lang)

    hist = history(uid)
    rt = msg.get("reply_to_message") or {}
    if rt.get("from", {}).get("id") == ME.get("id") and rt.get("text"):
        hist = (hist or []) + [("(earlier)", rt["text"][:900])]
        follow = 2
    else:
        follow = is_followup(text, hist)
    if not follow:
        hist = []

    cached = None if follow else cache_get(text, lang)
    if cached:
        bump("answered"); bump("cached")
        kind = "weird" if cached == SENTINEL else "q"
        bg(log_q, w, text, kind); bg(notify_admin, w, text, kind)
        if cached == SENTINEL:
            send(chat, weird_reply(text, lang, uid), reply_to=msg["message_id"]); return
        ans = strip_sources(cached)
        save_turn(uid, text, ans)
        send(chat, maybe_promo(ans, uid, en), reply_to=msg["message_id"]); return

    if not rate_ok(uid):
        send(chat, "⏳ Only {} questions per hour. Please ask again a bit later 🙏"
             .format(RATE_PER_HOUR), reply_to=msg["message_id"]); return

    typing(chat)
    t0 = time.time()
    try:
        ans = answer_question(text, lang, uid, w, msg["chat"]["type"], hist,
                              follow >= 2)
        print(f"[time] {time.time()-t0:.1f}s{' [follow-up]' if follow else ''} "
              f"— {text[:50]}", flush=True)
        if not follow:
            cache_put(text, lang, ans)
        bump("answered")
        kind = "weird" if ans == SENTINEL else "q"
        bg(log_q, w, text, kind); bg(notify_admin, w, text, kind)
        if ans == SENTINEL:
            ans = weird_reply(text, lang, uid)
        else:
            save_turn(uid, text, ans)
            ans = maybe_promo(ans, uid, en)
        send(chat, ans, reply_to=msg["message_id"])
    except Exception as e:
        traceback.print_exc()
        lf = local_fallback(text)
        if lf:
            send(chat, lf, reply_to=msg["message_id"])
        else:
            send(chat, "😕 Could not answer right now. Please try again in a minute.",
                 reply_to=msg["message_id"])
        if ADMIN_ID:
            tg("sendMessage", chat_id=ADMIN_ID, parse_mode="HTML",
               text=("⚠️ <b>Answer failed</b>\n"
                     f"<b>Q:</b> {html.escape(text[:200])}\n"
                     f"<b>Error:</b> <code>{html.escape(str(e)[:600])}</code>"))

# --------------------------------------------------------------------- health server

def keep_awake():
    url = (os.environ.get("SELF_URL")
           or os.environ.get("RENDER_EXTERNAL_URL")
           or "").strip().rstrip("/")
    if not url:
        print("[wake] SELF_URL not set — relying on external ping", flush=True)
        return
    print(f"[wake] self-ping every 8 min -> {url}", flush=True)
    while True:
        time.sleep(480)
        try:
            TG.get(url, timeout=20)
        except Exception as e:
            print("[wake]", e, flush=True)


def health_server():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0].strip("/")
            if path.startswith("quiz/"):
                slug = path.split("/", 1)[1].replace(".html", "").lower()
                if slug in quiz_feature.QUIZ_CATALOG:
                    qfile = os.path.join(quiz_feature.QUIZ_DIR, f"{slug}.html")
                    # Exact quiz8.html na mile to folder me Quiz-8... se match karo
                    if not os.path.exists(qfile) and os.path.isdir(quiz_feature.QUIZ_DIR):
                        num = slug.replace("quiz", "")
                        for fname in os.listdir(quiz_feature.QUIZ_DIR):
                            fl = fname.lower()
                            if fl.endswith(".html") and (
                                fl.startswith(f"quiz-{num} ") or
                                fl.startswith(f"quiz-{num}(") or
                                fl.startswith(f"quiz-{num}.") or
                                fl.startswith(f"quiz{num}.") or
                                fl.startswith(f"quiz-{num}-")
                            ):
                                qfile = os.path.join(quiz_feature.QUIZ_DIR, fname)
                                break
                    if os.path.exists(qfile):
                        with open(qfile, "rb") as f:
                            body = f.read()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Quiz not found")
                return

            if KB is None:
                body = f"<h2>{BOT_NAME} starting…</h2>".encode()
            else:
                body = (f"<h2>{BOT_NAME} is running ✅</h2>"
                        f"<p>{KB.meta.get('chunks',0)} passages from "
                        f"{len(KB.meta.get('sources',[]))} sources</p>"
                        f"<p>Answered: {get_stat('answered')}</p>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    port = int(os.environ.get("PORT", "7860"))
    HTTPServer(("0.0.0.0", port), H).serve_forever()

# --------------------------------------------------------------------- main loop

def main():
    global KB, ME
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN missing")
    if not llm.have_any_key():
        raise SystemExit("No LLM key: set GEMINI_API_KEY (or GROQ_API_KEY / OPENROUTER_API_KEY)")

    threading.Thread(target=health_server, daemon=True).start()
    init_db()
    threading.Thread(target=keep_awake, daemon=True).start()
    threading.Thread(target=llm.warmup, daemon=True).start()

    print("[kb] loading knowledge base…", flush=True)
    KB = KnowledgeBase()
    print(f"[kb] {KB.meta.get('chunks',0)} passages, "
          f"{len(KB.meta.get('sources',[]))} sources", flush=True)

    me = tg("getMe")
    if not me:
        raise SystemExit("Bad TELEGRAM_BOT_TOKEN")
    ME.update(me)
    print(f"[tg] connected as @{me.get('username')}", flush=True)

    tg("setMyCommands", commands=[
        {"command": "ask", "description": "Ask a question"},
        {"command": "syllabus", "description": "Official ASRB NET / ARS syllabus"},
        {"command": "mocktest", "description": "Interactive chapter-wise mock tests"},
        {"command": "quiz", "description": "Attemptable MCQ practice"},
        {"command": "pyq", "description": "Previous year questions"},
        {"command": "topics", "description": "PYQ topics you can practise"},
        {"command": "interview", "description": "ARS / ASRB interview strategy"},
        {"command": "mock", "description": "Mock interview round (Extension)"},
        {"command": "lang", "description": "auto | en | hi | hinglish"},
        {"command": "website", "description": "Syllabus, notes, mock tests, test series"},
        {"command": "contact", "description": "Reach Tripathi Sir"},
        {"command": "stats", "description": "Bot usage"},
        {"command": "help", "description": "How to use this bot"},
    ])
    tg("deleteWebhook", drop_pending_updates=True)

    pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="q")
    print(f"[bot] {WORKERS} worker threads ready", flush=True)

    def run(msg):
        uid = str((msg.get("from") or {}).get("id", 0))
        try:
            handle(msg)
        except Exception:
            traceback.print_exc()
        finally:
            with _busy_lock:
                BUSY.discard(uid)

    offset = None
    while True:
        try:
            r = requests.get(f"{API}/getUpdates",
                             params={"timeout": 50, "offset": offset,
                                     "allowed_updates": json.dumps(["message"])},
                             timeout=70)
            d = r.json()
            if not d.get("ok"):
                time.sleep(3); continue
            for upd in d["result"]:
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                if not msg:
                    continue
                uid = str((msg.get("from") or {}).get("id", 0))
                text = (msg.get("text") or "").strip()
                with _busy_lock:
                    if uid in BUSY and not text.startswith("/"):
                        tg("sendMessage", chat_id=msg["chat"]["id"],
                           reply_to_message_id=msg["message_id"],
                           text="⏳ Still working on your previous question…")
                        continue
                    BUSY.add(uid)
                pool.submit(run, msg)
        except requests.exceptions.ReadTimeout:
            continue
        except Exception as e:
            print("[loop]", e, flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
