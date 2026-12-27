import os, re, json, random

QUIZ_DIR = os.path.join(os.path.dirname(__file__), "quizzes")

QUIZ_CATALOG = {
    "quiz1":  ("Fundamentals of Extension", ["fundamental", "fundamentals", "extension", "part 1", "ch1", "quiz 1", "quiz1"]),
    "quiz2":  ("Extension Fundamentals (Basic)", ["basic", "principles", "learning", "dale", "part 2", "ch2", "quiz 2", "quiz2"]),
    "quiz3":  ("Communication", ["communication", "comm", "model", "models", "barriers", "ch3", "quiz 3", "quiz3"]),
    "quiz4":  ("Diffusion & Adoption", ["diffusion", "adoption", "innovation", "rogers", "adopter", "ch4", "quiz 4", "quiz4"]),
    "quiz5":  ("Extension Teaching Methods", ["teaching", "method", "methods", "av", "visual", "demo", "ch5", "quiz 5", "quiz5"]),
    "quiz6":  ("Farm Journalism", ["journalism", "farm journalism", "media", "radio", "tv", "news", "ch6", "quiz 6", "quiz6"]),
    "quiz7":  ("Management & Extension Mgmt", ["management", "mgmt", "leadership", "motivation", "planning", "ch7", "quiz 7", "quiz7"]),
    "quiz8":  ("Research Methodology", ["research", "methodology", "stats", "sampling", "validity", "ch8", "quiz 8", "quiz8"]),
    "quiz9":  ("ICT in Extension", ["ict", "computer", "internet", "ai", "app", "portal", "ch9", "quiz 9", "quiz9"]),
    "quiz10": ("Entrepreneurship", ["entrepreneurship", "entrepreneur", "startup", "msme", "agripreneur", "ch10", "quiz 10", "quiz10"]),
    "quiz11": ("Market-Led Extension", ["market", "market-led", "marketing", "supply chain", "contract farming", "fpo", "ch11", "quiz 11", "quiz11"]),
    "quiz12": ("Training & HRD", ["training", "hrd", "hrm", "capacity building", "tna", "kolb", "ch12", "quiz 12", "quiz12"]),
    "quiz13": ("Programme Planning", ["programme", "program", "planning", "cpm", "pert", "pra", "rra", "ch13", "quiz 13", "quiz13"]),
    "quiz14": ("Gender Sensitization & Mainstreaming", ["gender", "women", "mainstreaming", "sensitization", "shg", "wid", "gad", "ch14", "quiz 14", "quiz14"]),
    "quiz15": ("Monitoring & Evaluation", ["monitoring", "evaluation", "impact", "lfa", "psm", "did", "rdd", "cipp", "kirkpatrick", "ch15", "quiz 15", "quiz15"]),
    "quiz16": ("Programmes & Schemes", ["programme", "scheme", "schemes", "rural development", "cdp", "t&v", "atma", "kvk", "pm-kisan", "pmfby", "ch16", "quiz 16", "quiz16"]),
    "quiz17": ("ICAR Programmes & Projects", ["icar", "nahep", "natp", "naip", "nicra", "arya", "ready", "mgmg", "atari", "ch17", "quiz 17", "quiz17"]),
    "quiz18": ("Concepts & International Organizations", ["organization", "organizations", "fao", "ifpri", "ifad", "wto", "cgiar", "aesa", "itk", "organic", "zbnf", "ch18", "quiz 18", "quiz18"]),
}

_CACHE = {}

def _load_quiz_questions(slug):
    """HTML file ke andar se quizData array parse karke list of dicts lautata hai."""
    if slug in _CACHE:
        return _CACHE[slug]

    path = os.path.join(QUIZ_DIR, f"{slug}.html")
    if not os.path.exists(path):
        return []

    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        html = f.read()

    pattern = re.compile(
        r'q:\s*"((?:[^"\\]|\\.)*)"\s*,\s*'
        r'opts:\s*\[(.*?)\]\s*,\s*'
        r'ans:\s*(\d+)\s*,\s*'
        r'exp:\s*"((?:[^"\\]|\\.)*)"',
        re.DOTALL
    )

    items = []
    for m in pattern.finditer(html):
        q_text = m.group(1).replace(r'\n', '\n').replace(r'\"', '"').strip()
        opts_raw = m.group(2)
        opts = [o.replace(r'\"', '"').strip() for o in re.findall(r'"((?:[^"\\]|\\.)*)"', opts_raw)]
        ans = int(m.group(3))
        exp = m.group(4).replace(r'\n', ' ').replace(r'\"', '"').strip()
        exp = re.sub(r'\[cite:[^\]]*\]', '', exp).strip()

        if len(opts) >= 2 and 0 <= ans < len(opts):
            items.append({
                "q": q_text[:295] + ("..." if len(q_text) > 295 else ""),
                "opts": [o[:95] + ("..." if len(o) > 95 else "") for o in opts[:4]],
                "ans": ans,
                "exp": exp[:195] + ("..." if len(exp) > 195 else "")
            })

    _CACHE[slug] = items
    return items


def find_quiz_slug(query):
    """User ke topic/chapter text se best matching quiz slug dhoondta hai."""
    q = (query or "").lower().strip()
    if not q:
        return None
    for slug, (title, keywords) in QUIZ_CATALOG.items():
        if q == slug or q in title.lower():
            return slug
        if any(k in q for k in keywords):
            return slug
    return None


def get_random_questions(slug, count=5):
    """Telegram Poll ke liye random questions lautata hai."""
    all_q = _load_quiz_questions(slug)
    if not all_q:
        return []
    return random.sample(all_q, min(count, len(all_q)))


def get_quiz_url(slug, base_url="https://agri-bot-j3bw.onrender.com"):
    """Direct clickable web link banata hai."""
    return f"{base_url.rstrip('/')}/quiz/{slug}"
