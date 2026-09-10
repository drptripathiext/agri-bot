#!/usr/bin/env python3
"""
vision.py — photo / screenshot / question-paper / PDF support for AgriBot.

Student koi image ya PDF bhejta hai jisme question likha hai:
  1. Gemini multimodal use kar ke us file me se questions padhe jaate hain
     (printed + handwritten dono, OCR install kiye bina)
  2. Har question ke liye bot ke apne notes (BM25 knowledge base) se
     context nikala jaata hai
  3. Jawab pehle notes se, notes me na ho to model ki apni knowledge / web se

Koi nayi dependency nahi — sirf `requests` aur `llm.py` jo pehle se hain.
"""
import json
import os
import re

import requests

import llm

# ------------------------------------------------------------------ settings

MAX_FILE_MB = float(os.environ.get("MEDIA_MAX_MB", "14"))      # Telegram cap 20 MB
ROUND_LIMIT = int(os.environ.get("MEDIA_MAX_Q", "25"))         # ek baar me kitne jawab
EXTRACT_MAX = int(os.environ.get("MEDIA_EXTRACT_MAX", "60"))   # ek vision call me kitne padhe
TOTAL_MAX = int(os.environ.get("MEDIA_TOTAL_MAX", "200"))      # ek file se kul mila kar
DETAIL_UPTO = int(os.environ.get("MEDIA_DETAIL_UPTO", "3"))    # itne tak = detailed
BATCH = int(os.environ.get("MEDIA_BATCH", "8"))                # ek LLM call me kitne
EXTRACT_TOKENS = int(os.environ.get("MEDIA_EXTRACT_TOKENS", "16000"))
SESSION_HOURS = int(os.environ.get("MEDIA_SESSION_HOURS", "12"))   # /next kab tak chale

MAX_QUESTIONS = ROUND_LIMIT          # purana naam, compatibility ke liye

IMAGE_MIMES = {"image/jpeg", "image/jpg", "image/png", "image/webp",
               "image/heic", "image/heif"}
OK_MIMES = IMAGE_MIMES | {"application/pdf"}

EXT_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".webp": "image/webp", ".heic": "image/heic", ".pdf": "application/pdf"}

# ------------------------------------------------------------------ telegram file


def pick_file(msg):
    """Message me se padhne laayak file chuno.

    Wapas: None (koi file nahi) ya dict{file_id, uid, mime, size, kind, ok, name}
    """
    photos = msg.get("photo") or []
    if photos:
        best = max(photos, key=lambda p: (p.get("file_size") or 0, p.get("width") or 0))
        return {"file_id": best["file_id"], "uid": best.get("file_unique_id", ""),
                "mime": "image/jpeg", "size": best.get("file_size") or 0,
                "kind": "photo", "name": "photo.jpg", "ok": True}

    doc = msg.get("document")
    if doc:
        name = (doc.get("file_name") or "").strip()
        mime = (doc.get("mime_type") or "").lower().strip()
        if mime not in OK_MIMES:
            ext = os.path.splitext(name.lower())[1]
            mime = EXT_MIME.get(ext, mime)
        return {"file_id": doc["file_id"], "uid": doc.get("file_unique_id", ""),
                "mime": mime, "size": doc.get("file_size") or 0,
                "kind": "pdf" if mime == "application/pdf" else "photo",
                "name": name or "file", "ok": mime in OK_MIMES}
    return None


def download(token, file_id, max_bytes=None):
    """Telegram se file utha lao -> (bytes, mime_hint)."""
    max_bytes = max_bytes or int(MAX_FILE_MB * 1024 * 1024)
    r = requests.get(f"https://api.telegram.org/bot{token}/getFile",
                     params={"file_id": file_id}, timeout=30).json()
    if not r.get("ok"):
        raise RuntimeError("getFile failed: %s" % str(r)[:200])
    info = r["result"]
    size = info.get("file_size") or 0
    if size and size > max_bytes:
        raise ValueError("too_big")
    path = info["file_path"]
    resp = requests.get(f"https://api.telegram.org/file/bot{token}/{path}",
                        timeout=120)
    resp.raise_for_status()
    data = resp.content
    if len(data) > max_bytes:
        raise ValueError("too_big")
    ext = os.path.splitext(path.lower())[1]
    return data, EXT_MIME.get(ext, "image/jpeg")

# ------------------------------------------------------------------ extraction

EXTRACT_SYS = """You read photos, screenshots, scans and PDFs of Indian agriculture
competitive-exam material (ICAR NET / ASRB NET / ARS / SRF / JRF, Agricultural
Extension and allied subjects) and turn the questions in them into JSON.

Return ONLY a JSON object. No markdown fence, no commentary:
{"questions": [{"n": "1", "q": "the full question text",
                "options": ["A) ...", "B) ...", "C) ...", "D) ..."],
                "type": "mcq"}], "note": ""}

RULES
- Transcribe each question exactly as printed. Handwriting is fine — read it.
  Fix only obvious OCR noise. Keep Hindi text in Hindi.
- "options": keep every choice with its label (A/B/C/D or 1/2/3/4), in order.
  If the question has no choices, use [].
- "type": "mcq" when options exist, "short" for define / one-liner / 2-5 mark
  questions, "long" for essay, mains or "discuss/explain in detail" questions.
- Skip page headers, exam instructions, marks, time, roll-number boxes,
  watermarks and answer keys. Only real questions.
- Take at most MAXQ questions in one go. If the file still has more questions left
  after those, put exactly "more" in "note". If you reached the end of the file,
  leave "note" empty.
- If the file contains NO question at all (a plant photo, a notes page, a chart),
  return {"questions": [], "note": "<one short line describing what it shows>"}.
"""


def _json_block(text):
    """Model ka jawab -> dict (fence / bakwaas hata kar)."""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S)
    i, j = t.find("{"), t.rfind("}")
    if i >= 0 and j > i:
        t = t[i:j + 1]
    try:
        return json.loads(t)
    except Exception:
        # aakhri koshish: trailing comma waghairah
        t2 = re.sub(r",\s*([}\]])", r"\1", t)
        return json.loads(t2)


def _clean(qs, max_q):
    out = []
    for i, q in enumerate(qs, 1):
        if not isinstance(q, dict):
            continue
        text = str(q.get("q") or "").strip()
        if len(text) < 5:
            continue
        opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
        typ = str(q.get("type") or "").lower()
        if typ not in ("mcq", "short", "long"):
            typ = "mcq" if opts else "short"
        out.append({"n": str(q.get("n") or i).strip()[:6] or str(i),
                    "q": text[:800], "options": opts[:8], "type": typ})
        if len(out) >= max_q:
            break
    return out


SKIP_TMPL = """
CONTINUATION — READ THIS CAREFULLY:
The first %d questions of this file have ALREADY been collected. Skip them completely.
Start from question number %d in the file's own order and list up to MAXQ from there.
Keep each question's own printed number in "n".
If nothing is left after the first %d questions, return {"questions": [], "note": ""}.
"""


def extract(data, mime, max_q=None, start_from=0):
    """File me se questions nikalo -> (questions_list, note).

    start_from > 0  ->  utne questions chhod kar aage se padho (agle round ke liye).
    note == "more"  ->  file me abhi aur questions bache hain.
    """
    max_q = max_q or EXTRACT_MAX
    sys_prompt = EXTRACT_SYS
    if start_from > 0:
        sys_prompt += SKIP_TMPL % (start_from, start_from + 1, start_from)
    sys_prompt = sys_prompt.replace("MAXQ", str(max_q))
    ask = ("Extract the questions from this file as JSON."
           if not start_from else
           "Continue: extract the questions AFTER the first %d, as JSON." % start_from)
    raw = llm.vision(sys_prompt, ask, [(data, mime)],
                     temperature=0.05, max_tokens=EXTRACT_TOKENS)
    try:
        d = _json_block(raw)
    except Exception as e:
        print(f"[vision] JSON parse failed: {e} | {raw[:200]}", flush=True)
        return [], ""
    qs = _clean(d.get("questions") or [], max_q)
    return qs, str(d.get("note") or "").strip()[:300]

# ------------------------------------------------------------------ answering

SOLVE_SYS = """You are {name}, a study assistant for Indian agriculture competitive
exams (ICAR NET / ASRB NET / ARS / SRF / JRF, Agricultural Extension & allied
subjects).

{lang_rule}

A student has sent a photo / PDF of exam questions. The questions are listed below.
Each one comes with STUDY MATERIAL taken from the student's own notes and books.

RULES
1. Answer EVERY question, in the same order, using the same number.
2. For an MCQ, exactly two lines:
   <n>) **<correct option label>** <correct option text>
   Why: <one line, max 25 words>
3. For a short / long question:
   <n>) <a tight 2-4 line answer; bullets allowed; bold the key terms>
4. Use the STUDY MATERIAL first. If it does not cover a question, answer from your
   own exam knowledge — but NEVER say the notes are missing, never mention notes,
   material, context, books, sources or that you are an AI.
5. Be exam-accurate: exact years, full forms, committee names, scheme names, figures.
6. If a question is genuinely ambiguous or the text is unreadable, say so in one
   short line for that number only.
7. No preamble, no heading, no closing line. Start directly with the first number.
"""

DESCRIBE_SYS = """You look at a photo or PDF page a student of Indian agriculture
sent. In ONE short line (max 20 words), say what it shows — the topic, crop,
diagram, table or concept. No preamble."""


def block(items):
    """Numbered questions + unka apna context — ek LLM call ke liye."""
    out = []
    for it in items:
        p = ["QUESTION %s: %s" % (it["n"], it["q"])]
        if it.get("options"):
            p.append("OPTIONS: " + " | ".join(it["options"]))
        ctx = (it.get("ctx") or "").strip()
        p.append("STUDY MATERIAL:\n" + (ctx if ctx else "(nothing relevant found)"))
        out.append("\n".join(p))
    return "\n\n-----\n\n".join(out)


def answer_batch(items, name, lang_rule, use_search=False):
    """Ek batch ke sab questions ka chhota jawab — ek hi API call me."""
    sysmsg = SOLVE_SYS.format(name=name, lang_rule=lang_rule)
    return llm.complete(sysmsg, block(items), temperature=0.2,
                        use_search=use_search,
                        max_tokens=min(4000, 260 * len(items) + 300)).strip()


def describe(data, mime):
    """Jis image me koi question nahi — usme hai kya, ek line me."""
    return llm.vision(DESCRIBE_SYS, "What does this show?", [(data, mime)],
                      temperature=0.2, max_tokens=120).strip()
