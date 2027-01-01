#!/usr/bin/env python3
"""openSource: a full-screen Gemini chat for Termux. Standard library only.
Run:  python openSource.py
"""
import base64, codecs, http.client, io, json, math, os, random, re, select, shutil, signal, subprocess, sys
import termios, threading, time, tty, unicodedata, urllib.error, urllib.request
from pathlib import Path

API = "https://generativelanguage.googleapis.com/v1beta"
KEY_URL = "https://aistudio.google.com/apikey"
HOME = Path.home() / ".gemini-code"
WORK = Path.home() / "gemini-code-files"
FREE = ["gemini-helium", "gemini-3.8-flash"]  # tried in turn if your pick fails
MODELS = {"helium": FREE[0], "flash": FREE[1]}
DEFAULT = "kilo:kilo-auto/free"  # works with no key
LEVELS = ["auto", "minimal", "low", "medium", "high", "max"]
XHIGH = {"gemini-helium"}  # models that can think beyond "high"
HARD = re.compile(r"```|\b(code|bug|error|fix|fail|crash|build|script|app|make|write|create|add|change|why|how|"
                  r"explain|debug|refactor|implement|design|kod|hata|yap|yaz|neden|nas\u0131l)", re.I)
SYSTEM = ("You are openSource, a sharp coding assistant in a Termux terminal on an Android phone. "
          "Give working code in fenced blocks with a language tag. Keep explanations short and lines "
          "narrow. When a block is a whole file, put the file name alone on the line before it. "
          "Answer directly with no preamble and be brief. Before giving code, check it for syntax errors, missing "
          "imports, edge cases and whether it really works on Termux (pkg, no root). Do not invent "
          "APIs or packages; say when you are unsure. Ask one short question only if you cannot proceed. "
          "The user can run your bash, python, javascript, c, cpp or lua blocks in Termux after approving "
          "each one. Runs have no keyboard input, so use non-interactive flags such as pkg install -y. "
          "The output is sent to you with their next message.")
HELP = """/test    check which free models work
/import [path]  attach a text file
/unimport  remove attached files
/model   pick any model
/models  fetch model lists
/key X   add a free key (optional)
/size auto|small|medium|large|full
/history saved chats, /open N, /delete N
/new     new chat
/share   make a link (asks first)
/run [n] run a code block (asks first)
/menu    open the menu (or tap ☰)
/model helium|flash   (Gemini, free key)
/think auto|minimal|low|medium|high|max
   auto: instant chat, light for code
/save    save code from last reply
/copy    copy last reply's code
/clear   new chat
/logout  remove your Gemini key
/quit    exit
Swipe or arrows scroll. Esc stops a reply.
Tap: model, level, copy, run, save, send.
Keyboard: tap the input box, tap again."""


# ---------- files and network ----------
def private_write(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def read(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def error_text(e):
    try:
        return json.loads(e.read())["error"]["message"]
    except Exception:
        return e.reason if isinstance(e.reason, str) else "request failed"


def check_key(key):
    req = urllib.request.Request(API + "/models?pageSize=1", headers={"x-goog-api-key": key})
    urllib.request.urlopen(req, timeout=30).close()


def plain(contents):
    return [{"role": c["role"], "parts": [{"text": p["text"]} for p in c["parts"]
             if p.get("text") and not p.get("thought")]} for c in contents]


def thinking(level, model):
    if level == "max":
        return "XHIGH" if model in XHIGH else "HIGH"
    if level == "minimal" and model != "gemini-helium":
        return "LOW"  # only Helium can go this low
    return level.upper()


def pick_level(text):
    return "low" if len(text) > 300 or HARD.search(text) else "minimal"


RESTING = {}  # model -> time until which it is tried last, so failures don't slow every message


HOST = "generativelanguage.googleapis.com"
IDLE = []  # open connections ready to reuse: (connection, time)
warming = threading.Lock()


def take():
    while IDLE:
        conn, since = IDLE.pop()
        if time.monotonic() - since < 100:
            return conn
        conn.close()
    return None


def warm():
    """Do the slow network handshake before the message is sent."""
    if urllib.request.getproxies() or IDLE or not warming.acquire(blocking=False):
        return

    def go():
        try:
            conn = http.client.HTTPSConnection(HOST, timeout=30)
            conn.connect()
            IDLE.append((conn, time.monotonic()))
        except OSError:
            pass
        finally:
            warming.release()
    threading.Thread(target=go, daemon=True).start()


class Stream:
    def __init__(self, conn, response):
        self.conn, self.response = conn, response

    def __enter__(self):
        return self

    def __iter__(self):
        return iter(self.response)

    def __exit__(self, kind, *rest):
        if kind is None and self.response.isclosed():  # fully read: reuse it
            IDLE.append((self.conn, time.monotonic()))
        else:
            self.conn.close()


def send(req):
    if urllib.request.getproxies():
        return urllib.request.urlopen(req, timeout=600)
    old = take()
    for conn in ([old] if old else []) + [None]:
        conn = conn or http.client.HTTPSConnection(HOST, timeout=600)
        try:
            if conn.sock:
                conn.sock.settimeout(600)
            conn.request("POST", req.full_url.split(HOST, 1)[1], req.data, dict(req.header_items()))
            response = conn.getresponse()
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            if conn is old:
                continue  # the reused connection had gone stale
            raise urllib.error.URLError(e)
        if response.status >= 400:
            body = response.read()
            conn.close()
            raise urllib.error.HTTPError(req.full_url, response.status, response.reason,
                                         response.headers, io.BytesIO(body))
        return Stream(conn, response)


def open_stream(key, model, level, contents):
    """Return (response, model used). Falls back to free models on failure."""
    system = {"parts": [{"text": SYSTEM}]}
    problems = []
    order = [model] + [m for m in FREE if m != model]
    order.sort(key=lambda m: RESTING.get(m, 0) > time.monotonic())
    for name in order:
        code = 0
        bodies = [{"systemInstruction": system, "contents": contents,
                   "generationConfig": {"thinkingConfig": {"thinkingLevel": thinking(level, name)}}},
                  {"systemInstruction": system, "contents": plain(contents)}]
        for body in bodies:
            req = urllib.request.Request(
                f"{API}/models/{name}:streamGenerateContent?alt=sse",
                data=json.dumps(body).encode(),
                headers={"x-goog-api-key": key, "Content-Type": "application/json"})
            try:
                return send(req), name
            except urllib.error.HTTPError as e:
                code = e.code
                problems.append(f"{name}: {code} {error_text(e)}")
                if code != 400:
                    if code in (403, 404, 429):
                        RESTING[name] = time.monotonic() + 300
                    break
        if code not in (400, 403, 404, 429, 500, 503):
            break
    raise RuntimeError("\n".join(dict.fromkeys(problems)))


# ---------- other AI services (all speak the same "chat completions" format) ----------
# id: (name, address, needs a key, free to use, starting models)
PROVIDERS = {
    "kilo": ("Kilo", "https://ai-gateway.kilo.ai/api/v1", False, True, ["kilo-auto/free"]),
    "ovh": ("OVHcloud", "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1", False, True,
            ["gpt-oss-120b", "gpt-oss-20b"]),
    "llm7": ("LLM7", "https://api.llm7.io/v1", False, True, ["gpt-oss:20b"]),
    "ollama": ("Ollama on this phone", "http://127.0.0.1:11434/v1", False, True, []),
    "openrouter": ("OpenRouter", "https://openrouter.ai/api/v1", True, True, ["openrouter/free"]),
}


def split_model(model):
    """'ovh:gpt-oss-20b' -> ('ovh', 'gpt-oss-20b'); Gemini ids have no prefix."""
    head, sep, tail = model.partition(":")
    return (head, tail) if sep and head in PROVIDERS else ("gemini", model)


def short_name(model):
    for short, full in MODELS.items():
        if full == model:
            return short
    return split_model(model)[1].split("/")[-1][:18]


def headers_for(provider, key):
    heads = {"Content-Type": "application/json", "User-Agent": "openSource/1.0",
             "Authorization": "Bearer " + (key or "unused")}
    if provider in ("ovh", "kilo") and not key:
        del heads["Authorization"]  # anonymous access
    return heads


def open_other(provider, key, name, contents):
    messages = [{"role": "system", "content": SYSTEM}]
    for c in contents:
        text = "\n".join(p["text"] for p in c["parts"] if p.get("text") and not p.get("thought"))
        if not PROVIDERS[provider][2]:
            text = SECRETS.sub("[hidden]", text)  # no-account services never get keys
        messages.append({"role": "assistant" if c["role"] == "model" else "user", "content": text})
    body = {"model": name, "messages": messages, "stream": True}
    req = urllib.request.Request(PROVIDERS[provider][1] + "/chat/completions",
                                 data=json.dumps(body).encode(), headers=headers_for(provider, key))
    return urllib.request.urlopen(req, timeout=120)


def list_models(provider, key):
    """Ask a service which models it has right now."""
    if provider == "gemini":
        req = urllib.request.Request(API + "/models?pageSize=1000", headers={"x-goog-api-key": key})
        with urllib.request.urlopen(req, timeout=30) as r:
            found = [m["name"].split("/", 1)[1] for m in json.load(r).get("models", [])
                     if "generateContent" in m.get("supportedGenerationMethods", [])]
        return [m for m in found if m.startswith("gemini") and re.search("flash|helium", m)
                and not re.search("image|tts|live|audio", m)]
    req = urllib.request.Request(PROVIDERS[provider][1] + "/models", headers=headers_for(provider, key))
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r)
    rows = data.get("data", []) if isinstance(data, dict) else data
    ids = [clean(str(row["id"])) for row in rows if "id" in row]
    if provider == "openrouter":
        ids = ["openrouter/free"] + [i for i in ids if i.endswith(":free")]
    if provider == "kilo":
        ids = ["kilo-auto/free"] + [i for i in ids if i.endswith(":free")]
    return [i for i in ids if not re.search("embed|whisper|tts|image|audio|moderation|dall|rerank", i)]


# ---------- text ----------
def clean(s):
    """Strip control characters so replies can't send terminal escape codes."""
    s = s.replace("\t", "    ")
    return "".join(c for c in s if c == "\n" or unicodedata.category(c)[0] != "C")


def cw(c):
    if unicodedata.combining(c):
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def wrap(spans, width, words=True):
    """spans: [(text, style)] -> list of lines, each a list of (char, style)."""
    chars = [(c, st) for text, st in spans for c in text]
    lines, line, used = [], [], 0
    for c, st in chars:
        w = cw(c)
        if not w:
            continue
        if used + w > width:
            cut = next((i for i in range(len(line) - 1, 0, -1) if line[i][0] == " "), 0) if words else 0
            if c != " " and cut > width // 3:
                lines.append(line[:cut])
                line = line[cut + 1:]
            else:
                lines.append(line)
                line = []
            used = sum(cw(x) for x, _ in line)
            if c == " " and words and not line:
                continue
        line.append((c, st))
        used += w
    lines.append(line)
    return lines


def inline(text, base):
    spans = []
    for part in re.split(r"(`[^`\n]+`|\*\*[^*\n]+\*\*)", text):
        if part.startswith("`") and part.endswith("`") and len(part) > 2:
            spans.append((part[1:-1], "chip"))
        elif part.startswith("**") and part.endswith("**") and len(part) > 4:
            spans.append((part[2:-2], "bold"))
        elif part:
            spans.append((part, base))
    return spans


def boxed(line, width):
    """One framed row: │ content │"""
    pad = width - 4 - sum(cw(c) for c, _ in line)
    return [("│", "rule"), (" ", "code")] + line + [(" ", "code")] * (pad + 1) + [("│", "rule")]


def edge(left, items, right, width):
    """A frame edge carrying labels and buttons."""
    line = [(left, "rule"), ("─", "rule")]
    for text, style in items:
        line += [(c, style) for c in text] + [("─", "rule")]
    line = line[:width - 1]
    return line + [("─", "rule")] * (width - 1 - len(line)) + [(right, "rule")]


def markdown(text, width):
    out, fence, block, lang = [], False, -1, ""
    for raw in clean(text).split("\n"):
        mark = re.match(r"\s*```\s*([\w+-]*)", raw)
        if mark and not (fence and mark[1]):
            fence = not fence
            if fence:
                block, lang = block + 1, mark[1].lower()
                label = f" ◇ {lang or 'code'} "[:max(0, width - 14)]
                gap = "─" * max(0, width - len(label) - 13)
                out.append(edge("╭", [(label, "dim"), (gap, "rule"), (" ❐ copy ", f"copy:{block}")], "╮", width))
            else:
                buttons = [(" ❐ copy ", f"copy:{block}")]
                if lang in RUNNERS:
                    buttons.append((" ▶ run ", f"run:{block}"))
                buttons.append((" ↓ save ", f"save:{block}"))
                out.append(edge("╰", buttons, "╯", width))
        elif fence:
            out += [boxed(line, width) for line in wrap([(raw, "code")], width - 4, words=False)]
        elif head := re.match(r"#{1,6}\s+(.*)", raw):
            out += wrap([("◆ " + head[1], "bold")], width)
        else:
            raw = re.sub(r"^(\s*)[-*]\s+", r"\1▪ ", raw)
            out += wrap(inline(raw, "text"), width)
    return out


def code_blocks(text):
    blocks, prev, lines, name, lang = [], "", None, "", ""
    for line in text.split("\n"):
        mark = re.match(r"\s*```\s*([\w+-]*)", line)
        if lines is not None:
            if mark and not mark[1]:
                blocks.append((name, "\n".join(lines) + "\n", lang))
                lines = None
            else:
                lines.append(line)
        elif mark:
            found = re.search(r"([\w-]+\.[A-Za-z0-9]{1,8})[`*:\s]*$", prev)
            ext = {"python": "py", "bash": "sh", "javascript": "js", "kotlin": "kt",
                   "rust": "rs", "": "txt"}.get(mark[1].lower(), mark[1].lower())
            name, lines, lang = (found[1] if found else f"snippet.{ext}"), [], mark[1].lower()
        elif line.strip():
            prev = line
    return blocks


def save_file(name, text):
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".")[:80] or "snippet.txt"
    WORK.mkdir(exist_ok=True)
    stem, ext = os.path.splitext(name)
    path, n = WORK / name, 1
    while path.exists():  # never overwrite
        n += 1
        path = WORK / f"{stem}-{n}{ext}"
    path.write_text(text, encoding="utf-8")
    return f"~/{WORK.name}/{path.name}"


# ---------- running code ----------
RUNNERS = {"bash": ("bash", "sh"), "sh": ("bash", "sh"), "shell": ("bash", "sh"),
           "python": ("python", "py"), "py": ("python", "py"), "javascript": ("node", "js"),
           "js": ("node", "js"), "lua": ("lua", "lua"), "c": ("clang", "c"),
           "cpp": ("clang++", "cpp"), "c++": ("clang++", "cpp")}
RISKY = [(r"\brm\s+-\w*[rf]", "deletes files"), (r"\b(mkfs|dd)\b", "can overwrite data"),
         (r"(curl|wget)[^\n]*\|\s*(ba)?sh", "runs a script from the internet"),
         (r"\.gemini-code", "touches your saved API key"), (r"shutil\.rmtree|os\.remove|unlink", "deletes files"),
         (r"\bsu\b|\bsudo\b", "asks for root"), (r"git\s+push", "uploads to a git remote")]


def command_for(lang, path):
    tool = RUNNERS[lang][0]
    if tool.startswith("clang"):
        return ["bash", "-c", '"$1" "$2" -o "$2.out" && "$2.out"', "run", tool, str(path)]
    return [tool, str(path)]


def plain_output(data):
    text = data.decode("utf-8", "replace")
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text).replace("\r\n", "\n").replace("\r", "\n")
    return clean(text)


def kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


# ---------- Pip, the mascot ----------
FACES = {  # mood: (eyes, mouth)
    "hello": ("^ ^", "▽"), "idle": ("◉ ◉", "‿"), "blink": ("- -", "‿"), "listen": ("◎ ◎", "‿"),
    "happy": ("^ ^", "‿"), "sad": ("; ;", "︵"), "worried": ("o O", "~"), "busy": ("> <", "-"),
    "sleep": ("- -", "o"), "giggle": ("> <", "▽"), "eat": ("^ ^", "o"), "dance": ("^ ^", "▽")}
TICKLES = ["Hehe, that tickles!", "Hi again!", "Ready when you are.", "Boop!", "Let's build something."]


MOOD_COLOR = {"hello": (80, 210, 255), "idle": (80, 210, 255), "listen": (90, 230, 220),
              "talk": (90, 200, 255), "think": (180, 140, 255), "happy": (110, 230, 140),
              "sad": (120, 140, 190), "worried": (255, 170, 70), "busy": (255, 215, 90),
              "sleep": (90, 110, 150), "giggle": (255, 140, 200),
              "eat": (110, 230, 140), "dance": (255, 190, 90)}


SPRITE = ["..C........C....",
          "..CC..YY..CC....",
          "..CHCCAACCHC....",
          "..CHHHHHHHHC....",
          ".BBBBBBBBBBBB...",
          "BBBBBBBBBBBBBB..",
          "BBBBBBBBBBBBBB..",
          "BPPBBBBBBBBPPB..",
          ".BBBBBBBBBBBB.AA",
          "..SSSSSSSSSS...A",
          "..BBBBBBBBBB..AA",
          "..FF......FFAA.."]
EYES = {"open": ("WE", "EE"), "shut": ("BB", "EE"), "happy": ("EE", "BB"), "wide": ("WW", "WE"), "up": ("EE", "WW")}


def shade(rgb, f):
    return tuple(max(0, min(255, int(c * f))) for c in rgb)


def pip(mood, now, gaze=0):
    """Return (rows of (char, colour, background) cells, the small text face)."""
    face = FACES.get(mood, FACES["idle"])
    beat = int(now * 4) % 2
    art = [list(row) for row in SPRITE]
    look, mouth = "open", ["EE"]
    if mood == "eat":
        look, mouth = "happy", ["MMMM", "MMMM"] if int(now * 6) % 2 else [".EE."]
    elif mood in ("happy", "giggle", "hello", "dance"):
        look, mouth = "happy", ["MMMM", ".MM."]
    elif mood == "sleep" or (mood in ("idle", "listen") and now % 4.2 < .2):
        look = "shut"
    elif mood == "worried":
        look = "wide"
    elif mood == "think":
        look = "up" if int(now * 2) % 2 else "open"
    elif mood == "talk":
        mouth = ["MMMM", ".MM."] if int(now * 8) % 2 else [".EE."]

    def stamp(x, y, pixels):
        for i, c in enumerate(pixels):
            if c != ".":
                art[y][x + i] = c

    wink = mood == "idle" and 5 < now % 17 < 5.5
    glance = gaze if gaze else 1 if mood == "idle" and 9 < now % 13 < 10.5 else 0
    for x in (3 + glance, 9 + glance):
        for dy, row in enumerate(EYES[look]):
            stamp(x, 5 + dy, EYES["happy"][dy] if wink and x > 7 else row)
    for dy, row in enumerate(mouth):
        stamp(7 - len(row) // 2, 7 + dy, row.replace("EE", "MM"))
    if mood == "sad":
        stamp(3, 7, "T")
        stamp(3, 8, "T")
    if mood in ("hello", "happy", "giggle", "dance", "eat") and beat:  # wag the tail
        stamp(14, 7, "AA")
        stamp(14, 8, "A.")

    body = MOOD_COLOR.get(mood, MOOD_COLOR["idle"])
    light = (255, 210, 80) if mood not in ("think", "busy", "worried") or beat else (255, 90, 90)
    palette = {"B": body, "H": shade(body, 1.4), "S": shade(body, .65), "C": shade(body, .8),
               "A": (170, 130, 255), "F": (170, 130, 255), "Y": light, "W": (255, 255, 255),
               "E": (20, 24, 40), "M": (120, 30, 70), "P": (255, 120, 165), "T": (80, 180, 255)}
    rows = []
    for y in range(0, len(art), 2):  # two pixels per character cell
        row = []
        for top, low in zip(art[y], art[y + 1]):
            a, b = palette.get(top), palette.get(low)
            if a:
                row.append(("▀", a, b))
            elif b:
                row.append(("▄", b, None))
            else:
                row.append((" ", None, None))
        rows.append(row)
    extra = {"happy": ("✦" if beat else "+", (255, 210, 80)), "think": ("?", (255, 255, 255)),
             "sleep": ("zZ"[beat], (255, 255, 255)), "giggle": ("♥", (255, 120, 165)),
             "worried": ("!", (255, 210, 80)), "busy": ("⌁", (255, 210, 80)),
             "talk": ("♪" if beat else " ", (90, 230, 210))}.get(mood)
    if extra:
        rows[0][14] = (extra[0], extra[1], None)
    return rows, face


# ---------- drawing ----------
def ease(t):
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def ease_io(t):
    return 4 * t * t * t if t < .5 else 1 - (-2 * t + 2) ** 3 / 2


def mix(a, b, t):
    return tuple(int(x + (y - x) * t) for x, y in zip(a, b))


class Blob:
    def __init__(self):
        self.a, self.b = self.spot(), self.spot()
        self.t, self.dur = random.random(), random.uniform(4, 9)
        self.r = random.uniform(.35, .6)
        self.x, self.y = self.a

    @staticmethod
    def spot():
        return random.random(), random.random()

    def step(self, dt):
        self.t += dt / self.dur
        if self.t >= 1:
            self.t, self.a, self.b = 0, self.b, self.spot()
        k = ease_io(self.t)
        self.x = self.a[0] + (self.b[0] - self.a[0]) * k
        self.y = self.a[1] + (self.b[1] - self.a[1]) * k


STYLES = {"text": (222, 222, 222), "bold": (255, 255, 255), "chip": (255, 255, 255),
          "code": (205, 205, 205), "rule": (95, 95, 95), "dim": (128, 128, 128),
          "err": (255, 130, 130), "you": (255, 255, 255), "ai": (175, 175, 175)}


CHATS = HOME / "chats"
PRIVACY = ("No-key models are run by other companies, which may log chats. "
           "Don't send anything private.")


def said(content):
    """The visible text of one stored turn."""
    return "".join(p.get("text", "") for p in content["parts"]
                   if not p.get("thought") and not p.get("text", "").startswith(("[Ran code", "[File ")))


def as_messages(chat):
    return [{"who": "you" if c["role"] == "user" else "ai", "born": 0, "text": said(c)} for c in chat]


def write_chat(chat_id, chat):
    title = " ".join(clean(said(chat[0])).split())[:40] or "chat"
    private_write(CHATS / f"{chat_id}.json", json.dumps({"title": title, "chat": chat}))


def history():
    """Saved chats, newest first: (id, title, turns)."""
    found = []
    paths = sorted(CHATS.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True) if CHATS.exists() else []
    for path in paths:
        try:
            data = json.loads(read(path))
            found.append((path.stem, str(data["title"]), list(data["chat"])))
        except (ValueError, KeyError, TypeError):
            continue
    return found


# ---------- importing files ----------
def load_file(path):
    """Read a text file to attach. Raises ValueError with a plain reason."""
    path = Path(os.path.expanduser(path)).resolve()
    if HOME.resolve() in (path, *path.parents):
        raise ValueError("That folder holds your keys, so it can't be imported.")
    if not path.is_file():
        raise ValueError("No such file: " + str(path))
    if path.stat().st_size > 100_000:
        raise ValueError("Too big. The limit is 100 KB.")
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("Only text and code files can be imported.") from None
    if "\0" in text:
        raise ValueError("Only text and code files can be imported.")
    return clean(path.name).replace("\n", " "), text


def listing(folder):
    """(sub-folders, files) without hidden entries."""
    dirs, files = [], []
    for entry in sorted(folder.iterdir(), key=lambda e: e.name.lower()):
        if not entry.name.startswith("."):
            (dirs if entry.is_dir() else files).append(entry)
    return dirs[:60], files[:100]


# ---------- sharing ----------
SECRETS = re.compile(r"AIza[\w-]{20,}|AQ\.[\w-]{20,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|sk-[\w-]{20,}|"
                     r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)


def transcript(chat, key):
    text = "# openSource chat\n\n" + "\n\n".join(
        f"## {'You' if c['role'] == 'user' else 'openSource'}\n\n{said(c)}" for c in chat) + "\n"
    if key:
        text = text.replace(key, "[hidden]")
    return SECRETS.sub("[hidden]", text)


SIZES = {"auto": (72, 56), "small": (44, 32), "medium": (60, 44), "large": (96, 70), "full": (999, 999)}
ICONS = {"/test": ("✓", (110, 230, 140)), "files": ("+", (90, 200, 255)), "dir": ("▸", (255, 210, 90)),
         "file": ("≡", (200, 200, 200)), "models": ("◈", (90, 200, 255)), "auto": ("»", (110, 230, 140)), "fetch": ("↻", (90, 230, 210)),
         "keys": ("¤", (255, 210, 90)), "use": ("◇", (90, 200, 255)), "key": ("•", (255, 210, 90)), "level": ("✦", (190, 150, 255)), "size": ("↔", (90, 230, 210)),
         "animate": ("≋", (120, 170, 255)), "mascot": ("☻", (255, 140, 200)), "/new": ("✚", (110, 230, 140)),
         "history": ("◷", (255, 210, 90)), "/share": ("⇪", (90, 200, 255)), "/run": ("▶", (110, 230, 140)),
         "/save": ("↓", (255, 170, 80)), "/copy": ("❐", (190, 150, 255)), "/help": ("?", (255, 210, 90)),
         "/logout": ("⏏", (255, 170, 80)), "/quit": ("■", (255, 110, 110)), "close": ("✕", (170, 170, 170)),
         "back": ("‹", (170, 170, 170))}
GROUP_STARTS = {"/new", "/run", "/help"}  # a divider goes above these
FONT = {"o": ["111", "101", "111", "000", "000"], "p": ["111", "101", "111", "100", "100"],
        "e": ["111", "111", "100", "111", "000"], "n": ["111", "101", "101", "000", "000"],
        "S": ["111", "100", "111", "001", "111"], "u": ["101", "101", "111", "000", "000"],
        "r": ["111", "100", "100", "000", "000"], "c": ["111", "100", "111", "000", "000"]}
SPLASH = 3.4  # seconds


def logo():
    """openSource in half-block letters: three rows, 39 columns."""
    rows = []
    for letter in "openSource":
        dots = FONT[letter]
        if letter not in "Sp":  # sit the small letters on the baseline
            dots = ["000"] + [d for d in dots if d != "000"][:4]
        dots = (dots + ["000"] * 6)[:6]
        for i in range(3):
            if len(rows) <= i:
                rows.append("")
            top, low = dots[2 * i], dots[2 * i + 1]
            rows[i] += "".join("█" if a == b == "1" else "▀" if a == "1" else "▄" if b == "1" else " "
                               for a, b in zip(top, low)) + " "
    return [r[:-1] for r in rows]


class App:
    def __init__(self):
        self.key = os.environ.get("GEMINI_API_KEY") or read(HOME / "key")
        old = HOME / "chat.json"  # from the earlier version
        if read(old) not in ("", "[]"):
            try:
                write_chat(str(time.time_ns()), json.loads(read(old)))
                old.unlink()
            except (ValueError, KeyError, TypeError, OSError):
                pass
        saved_chats = history()
        self.chat_id, self.chat = (saved_chats[0][0], saved_chats[0][2]) if saved_chats else (str(time.time_ns()), [])
        self.msgs = as_messages(self.chat)
        self.page, self.shared = "main", None
        self.size, self.splash = "auto", True
        self.auto, self.guest, self.asking_key, self.fetched_news = True, False, "", None
        self.attached, self.petted, self.look = [], [], 0
        stored = self.read_json("settings.json").get("xp", 0)
        self.xp = stored if isinstance(stored, int) else 0
        shared = Path.home() / "storage" / "shared"
        self.folder = shared if shared.is_dir() else Path.home()
        self.keys_ = self.read_json("keys.json")
        self.lists = self.read_json("models.json")
        self.model, self.level = FREE[0], "auto"
        self.input, self.scroll, self.target, self.running = "", 0.0, 0, True
        self.menu, self.pick, self.menu_born, self.animate = False, 0, 0.0, True
        self.ask, self.proc, self.result = None, None, ""
        self.mascot, self.mood = True, ("hello", "Hi! I'm Pip. What are we making?", time.monotonic() + 6)
        self.bg, self.bg_key, self.bg_time = [], None, 0.0
        try:
            saved = json.loads(read(HOME / "settings.json") or "{}")
            if isinstance(saved.get("model"), str):
                self.model = saved["model"]
            if saved.get("level") in LEVELS:
                self.level = saved["level"]
            self.animate = bool(saved.get("animate", True))
            self.mascot = bool(saved.get("mascot", True))
            self.auto = bool(saved.get("auto", True))
            self.guest = bool(saved.get("guest", False))
            if saved.get("size") in SIZES:
                self.size = saved["size"]
        except (ValueError, AttributeError, TypeError):
            pass
        self.job, self.shown, self.energy = None, 0, 0.0
        self.blobs = [Blob() for _ in range(4)]
        self.taps, self.ripples, self.touch, self.typed_at = [], [], True, 0.0
        self.start = self.last = time.monotonic()
        self.prev, self.cache, self.login_note = {}, {}, ""
        provider, name = split_model(self.model)
        if provider == "gemini" and (not self.key or name not in FREE + self.lists.get("gemini", [])):
            self.model = FREE[0] if self.key else DEFAULT
        if not self.key:
            self.guest = True
        self.note("openSource ready. Type /help for commands.")
        if split_model(self.model)[0] != "gemini":
            self.note(PRIVACY)

    def feel(self, mood, words, seconds=4):
        self.mood = (mood, words, time.monotonic() + seconds)

    def feeling(self, now):
        """What Pip is doing and saying right now."""
        if not self.inside:
            return ("hello", "Hi! I'm Pip. Let's sign you in.")
        if self.ask:
            return ("worried", "Read it first, okay?")
        if self.proc:
            return ("busy", "Running it" + "." * (1 + int(now * 3) % 3))
        if self.job:
            if not self.job["full"]:
                return ("think", "Hmm, thinking" + "." * (1 + int(now * 3) % 3))
            return ("talk", "Here's what I've got!")
        mood, words, until = self.mood
        if now < until:
            return (mood, words)
        quiet = now - max(self.typed_at, self.start, until)
        if quiet > 60:
            return ("sleep", "z" * (1 + int(now) % 3))
        if self.input:
            return ("listen", "I'm listening.")
        return ("idle", "Tap me, or ask anything.")

    def note(self, text, who="note"):
        if hasattr(self, "mood"):
            if who == "err":
                self.feel("sad", "Uh oh, something broke.", 6)
            elif text.startswith(("Copied", "Saved", "Signed in")):
                self.feel("happy", text.split()[0].rstrip(":.") + "! Nice.")
            elif text.startswith("Cancelled"):
                self.feel("idle", "Okay, I didn't run it.")
        self.msgs.append({"who": who, "text": text, "born": time.monotonic()})
        self.target = 0

    @staticmethod
    def read_json(name):
        try:
            data = json.loads(read(HOME / name) or "{}")
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    @property
    def inside(self):
        return bool(self.key) or self.guest

    def usable(self, provider):
        if provider == "gemini":
            return bool(self.key)
        return not PROVIDERS[provider][2] or bool(self.keys_.get(provider))

    def all_models(self):
        """(id, tag) for every model the picker offers."""
        gemini = list(dict.fromkeys(list(MODELS.values()) + self.lists.get("gemini", [])))
        out = [(m, "free key") for m in gemini[:20]]
        for pid, (_, _, needs, free, start) in PROVIDERS.items():
            names = list(dict.fromkeys(start + self.lists.get(pid, [])))[:25]
            tag = "free key" if needs else "no key"
            out += [(f"{pid}:{n}", tag) for n in names]
        return sorted(out, key=lambda item: item[1] != "no key")

    def fetch_models(self, only=None):
        targets = [only] if only else ["gemini", *PROVIDERS]
        targets = [t for t in targets if self.usable(t)]
        self.note("Fetching models...")

        def go():
            report = []
            for pid in targets:
                try:
                    found = list_models(pid, self.key if pid == "gemini" else self.keys_.get(pid, ""))
                    self.lists[pid] = found[:40]
                    report.append(f"{pid}: {len(found)}")
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    report.append(f"{pid}: unavailable")
            private_write(HOME / "models.json", json.dumps(self.lists))
            self.fetched_news = "Models found. " + ", ".join(report)
        threading.Thread(target=go, daemon=True).start()

    def use(self, model):
        provider = split_model(model)[0]
        self.model = model
        RESTING.pop(model, None)
        self.save_settings()
        if not self.usable(provider):
            self.ask_key(provider)
        else:
            self.note(f"Model: {split_model(model)[1]} ({provider})")

    def ask_key(self, provider):
        if provider == "gemini":
            self.guest = False
            self.key, self.input = "", ""
            return
        self.asking_key, self.input = provider, ""
        self.note(f"Paste your {PROVIDERS[provider][0]} API key and send. It stays on this phone. "
                  "Send /cancel to skip.")

    def store_key(self, key):
        provider, self.asking_key, self.input = self.asking_key, "", ""
        if key in ("", "/cancel"):
            return self.note("No key saved.")
        if not re.fullmatch(r"[\x21-\x7e]{12,400}", key):
            return self.note("That doesn't look like an API key.", "err")
        self.keys_[provider] = key
        private_write(HOME / "keys.json", json.dumps(self.keys_))
        self.note(f"Saved {PROVIDERS[provider][0]} key.")
        self.fetch_models(provider)

    def backups(self, tried):
        """Free models to fall back on, best first."""
        order = [DEFAULT, "gemini-helium", "ovh:gpt-oss-120b", "llm7:gpt-oss:20b", "openrouter:openrouter/free"]
        return [m for m in order if m not in tried and self.usable(split_model(m)[0])]

    def launch(self, job):
        threading.Thread(target=self.work, args=(job, self.key, job["asked"], job["level"],
                                                 job["contents"]), daemon=True).start()

    def switch(self, why):
        """Drop the current attempt and ask the next free model."""
        old = self.job
        options = self.backups(old["tried"])
        if not self.auto or not options:
            return False
        old["stop"] = True
        new = dict(old, asked=options[0], tried=old["tried"] + [options[0]], full="", parts=[], done=False,
                   error="", used="", stop=False, alive=False, since=time.monotonic())
        self.job = new
        self.note(f"{short_name(old['asked'])} {why}, switching to {short_name(new['asked'])} "
                  f"({split_model(new['asked'])[0]}).")
        self.msgs.remove(new["msg"])
        self.msgs.append(new["msg"])
        self.launch(new)
        return True

    # ----- actions -----
    def submit(self):
        text = self.input.strip()
        if self.asking_key:
            return self.store_key(text)
        if not self.inside:
            return self.sign_in(text)
        if not text or self.job or (self.proc and not text.startswith("/")):
            return
        self.input = ""
        self.set_touch(True)
        if text.startswith("/"):
            return self.command(text)
        user = {"role": "user", "parts": [{"text": text}]}
        if self.result:
            user["parts"].insert(0, {"text": self.result})
            self.result = ""
        shown = text
        for name, body in self.attached:
            user["parts"].append({"text": f"[File {name}]\n~~~~\n{body}\n~~~~"})
            shown += f"\n+ {name}"
        self.attached = []
        self.note(shown, "you")
        self.note("", "ai")
        self.job = {"user": user, "msg": self.msgs[-1], "full": "", "parts": [], "done": False,
                    "error": "", "used": "", "stop": False, "asked": self.model, "level": self.level, "t0": time.monotonic(),
                    "contents": self.chat[-10:] + [user], "tried": [self.model], "alive": False, "since": time.monotonic()}
        self.shown = 0
        self.mood = ("happy", "Done! Anything else?", 0)
        if self.level == "auto":
            self.job["level"] = "low" if len(user["parts"]) > 1 else pick_level(text)
        self.launch(self.job)

    def work(self, job, key, model, level, contents):
        try:
            provider, name = split_model(model)
            if provider == "gemini":
                if not key:
                    raise RuntimeError("Gemini needs a key. Use menu > API keys.")
                response, job["used"] = open_stream(key, name, level, contents)
            else:
                if not self.usable(provider):
                    raise RuntimeError(f"{PROVIDERS[provider][0]} needs a key. Use menu > API keys.")
                response, job["used"] = open_other(provider, self.keys_.get(provider, ""), name, contents), model
            finish = ""
            with response:
                for line in response:
                    if job["stop"]:
                        return
                    if not line.startswith(b"data:"):
                        continue
                    if line[5:].strip() == b"[DONE]":
                        finish = finish or "STOP"
                        continue
                    data = json.loads(line[5:])
                    if "error" in data:
                        err = data["error"]
                        raise RuntimeError(err.get("message", "stream error") if isinstance(err, dict) else str(err))
                    if reason := data.get("promptFeedback", {}).get("blockReason"):
                        raise RuntimeError("Blocked: " + reason)
                    for cand in data.get("candidates", [])[:1]:  # Gemini
                        parts = cand.get("content", {}).get("parts", [])
                        job["parts"] += parts
                        job["alive"] = True
                        job["full"] += "".join(p.get("text", "") for p in parts if not p.get("thought"))
                        finish = cand.get("finishReason", finish)
                    for choice in (data.get("choices") or [])[:1]:  # everyone else
                        delta = choice.get("delta") or {}
                        piece = delta.get("content") or ""
                        job["alive"] = True
                        job["full"] += piece
                        job["parts"] += [{"text": piece}] if piece else []
                        if reason := choice.get("finish_reason"):
                            finish = "STOP" if reason in ("stop", "end_turn") else reason
            if finish != "STOP":
                job["error"] = f"Stopped early: {finish}" if finish else "Reply was cut off."
        except urllib.error.HTTPError as e:
            job["error"] = f"{e.code}: {error_text(e)}"
        except urllib.error.URLError as e:
            job["error"] = f"No connection: {e.reason}"
        except Exception as e:  # shown in the chat, never crashes the screen
            job["error"] = str(e) or type(e).__name__
        job["done"] = True

    def finish(self):
        job, self.job = self.job, None
        if not job["error"]:
            self.feel("happy", "Done! Anything else?")
        job["msg"]["text"] = job["full"]
        if job["used"] and job["used"] != job["asked"] and split_model(job["asked"])[0] == "gemini":
            self.note(f"{job['asked']} failed, so {job['used']} answered.")
        if job["error"]:
            self.note(job["error"], "err")
        if job["full"] and not job["error"]:
            self.xp += 1
            self.save_settings()
            if self.xp % 10 == 0:
                self.feel("dance", f"Level up! I'm level {1 + self.xp // 10}.", 5)
        if job["full"]:
            parts = job["parts"] if not job["error"] else [{"text": job["full"]}]
            self.chat += [job["user"], {"role": "model", "parts": parts}]
            write_chat(self.chat_id, self.chat)
        else:
            self.msgs.remove(job["msg"])

    def load(self, chat_id, chat):
        self.stop()
        self.chat_id, self.chat, self.msgs = chat_id, chat, as_messages(chat)
        self.cache, self.result, self.scroll, self.target = {}, "", 0.0, 0

    # ----- sharing, always after approval -----
    def share(self):
        if not self.chat:
            return self.note("Nothing to share yet.")
        if self.job or self.proc:
            return self.note("Wait for the current task first.")
        if not shutil.which("gh"):
            return self.note("Sharing uses GitHub. Run: pkg install gh, then: gh auth login", "err")
        self.ask = {"code": transcript(self.chat, self.key), "lang": "share", "top": 0,
                    "seen": True, "born": time.monotonic()}

    def upload(self, text):
        try:  # gists are secret (unlisted) unless --public is given
            done = subprocess.run(["gh", "gist", "create", "--filename", "openSource-chat.md", "-"],
                                  input=text, capture_output=True, text=True, timeout=60)
            link = re.search(r"https://gist\.github\.com/\S+", done.stdout)
            self.shared = (link[0], "") if link else ("", clean(done.stderr).strip()[-300:] or "No link returned.")
        except (OSError, subprocess.SubprocessError) as e:
            self.shared = ("", str(e))

    def attach(self, path):
        try:
            name, text = load_file(path)
        except (ValueError, OSError) as e:
            return self.note(str(e), "err")
        if len(self.attached) >= 5:
            return self.note("Five files at most per message.", "err")
        self.attached.append((name, text))
        self.note(f"Imported {name}. It goes with your next message.")
        self.feel("eat", f"Nom! Got {name}.", 4)

    def test_models(self):
        """Ping each usable free model from this phone and keep the fastest."""
        targets = self.backups([])
        self.note("Testing free models...")

        def go():
            report, good = [], []
            ping = [{"role": "user", "parts": [{"text": "Reply with the word ok."}]}]
            for model in targets:
                provider, name = split_model(model)
                began = time.monotonic()
                try:
                    if provider == "gemini":
                        response = open_stream(self.key, name, "low", ping)[0]
                    else:
                        response = open_other(provider, self.keys_.get(provider, ""), name, ping)
                    with response:
                        answered = any(b'"content"' in line or b'"text"' in line for line in response)
                    if not answered:
                        raise ValueError("empty reply")
                    took = time.monotonic() - began
                    good.append((took, model))
                    report.append(f"✓ {provider}: {took:.1f}s")
                except urllib.error.HTTPError as e:
                    report.append(f"× {provider}: {e.code} {clean(error_text(e))[:80]}")
                except Exception as e:  # one broken service must not stop the test
                    report.append(f"× {provider}: {clean(str(getattr(e, 'reason', e)))[:80]}")
            if good:
                self.model = min(good)[1]
                self.save_settings()
                report.append("Using the fastest: " + short_name(self.model))
            else:
                report.append("None answered. Check your internet and try again.")
            self.fetched_news = "\n".join(report)
        threading.Thread(target=go, daemon=True).start()

    # ----- running code, always after approval -----
    def confirm(self, block):
        if self.proc or self.job:
            return self.note("Wait for the current task, or press Esc to stop it.")
        _, code, lang = block
        if lang not in RUNNERS:
            return self.note("I can run bash, python, js, c, cpp and lua blocks only.", "err")
        code = clean(code)  # run exactly what is shown, no hidden characters
        if not shutil.which(RUNNERS[lang][0]):
            tool = {"node": "nodejs", "clang++": "clang", "lua": "lua54"}.get(RUNNERS[lang][0], RUNNERS[lang][0])
            return self.note(f"Not installed. Run: pkg install {tool}", "err")
        self.ask = {"code": code, "lang": lang, "top": 0, "seen": False, "born": time.monotonic()}

    def answer(self, yes):
        ask = self.ask
        if not ask or time.monotonic() - ask["born"] < .4:
            return
        if yes and not ask["seen"]:
            ask["top"] += 8  # read to the end before running
            return
        self.ask = None
        if not yes:
            return self.note("Cancelled. Nothing was shared." if ask["lang"] == "share" else "Cancelled. Nothing ran.")
        if ask["lang"] == "share":
            self.note("Creating link...")
            threading.Thread(target=self.upload, args=(ask["code"],), daemon=True).start()
            return
        folder = WORK / "run"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"run-{time.time_ns()}.{RUNNERS[ask['lang']][1]}"
        path.write_text(ask["code"], encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
        try:
            proc = subprocess.Popen(command_for(ask["lang"], path), cwd=WORK, env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            return self.note(f"Could not run: {e}", "err")
        self.note("running...", "out")
        self.proc = proc
        threading.Thread(target=self.watch, args=(proc, self.msgs[-1]), daemon=True).start()

    def watch(self, proc, msg):
        data, started, ended, fd = b"", time.monotonic(), "", proc.stdout.fileno()
        while True:
            if select.select([fd], [], [], .1)[0]:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                data = (data + chunk)[-8000:]
                msg["text"] = plain_output(data)
                if proc.poll() is None:
                    continue
            if proc.poll() is not None:
                break
            if time.monotonic() - started > 300:
                ended = "stopped after 5 minutes"
                kill(proc)
                break
        kill(proc)  # also ends anything it left in the background
        status = ended or f"exit {proc.wait()}"
        output = plain_output(data).rstrip()
        msg["text"] = f"{output or '(no output)'}\n{'✓' if status == 'exit 0' else '×'} {status}"
        self.result = f"[Ran code, {status}. Output:]\n{output[-4000:]}"
        if status == "exit 0":
            self.feel("happy", "Yay, it worked!", 6)
        else:
            self.feel("sad", "That failed. Ask me to fix it.", 8)
        if self.proc is proc:
            self.proc = None

    def stop(self):
        if self.proc:
            kill(self.proc)
        if self.job:
            self.job.update(stop=True, done=True, error="Stopped.")
            self.shown = len(self.job["full"])
            self.finish()

    def open_browser(self):
        if not shutil.which("termux-open-url"):
            self.login_note = "Open: " + KEY_URL
            return
        subprocess.Popen(["termux-open-url", KEY_URL],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.login_note = "Browser opened. Copy the key, come back, paste."

    def sign_in(self, key):
        if not key:
            return self.open_browser()
        self.input = ""
        if not re.fullmatch(r"[A-Za-z0-9_.\-]{20,400}", key):
            self.login_note = "That doesn't look like an API key."
            return
        self.login_note = "Checking key..."
        self.draw()
        try:
            check_key(key)
        except urllib.error.HTTPError as e:
            self.login_note = error_text(e)
            return
        except (urllib.error.URLError, OSError) as e:
            self.login_note = f"No connection: {getattr(e, 'reason', e)}"
            return
        self.key, self.login_note, self.guest = key, "", False
        if split_model(self.model)[0] != "gemini":
            self.model = FREE[0]
        private_write(HOME / "key", key)
        self.note("Signed in.")

    def command(self, text):
        name, _, arg = text.partition(" ")
        arg = arg.strip().lower()
        if name == "/help":
            self.note(HELP)
        elif name == "/model" and arg in MODELS:
            self.use(MODELS[arg])
        elif name == "/model":
            self.menu, self.page, self.pick, self.menu_born = True, "models", 0, time.monotonic()
        elif name == "/test":
            self.test_models()
        elif name == "/import":
            path = text.partition(" ")[2].strip().strip("'\"")
            if path:
                self.attach(path)
            else:
                self.menu, self.page, self.pick, self.menu_born = True, "files", 0, time.monotonic()
        elif name == "/unimport":
            self.attached = []
            self.note("Removed imported files.")
        elif name == "/models":
            self.fetch_models()
        elif name == "/key":
            if arg in PROVIDERS or arg == "gemini":
                self.ask_key(arg)
            else:
                self.note("Use: /key gemini|" + "|".join(k for k, v in PROVIDERS.items() if v[2]))
        elif name == "/think" and arg in LEVELS:
            self.level = arg
            self.save_settings()
            self.note("Thinking: " + arg)
        elif name == "/think":
            self.note("Use: /think " + "|".join(LEVELS))
        elif name in ("/clear", "/new"):
            self.load(str(time.time_ns()), [])
            self.note("New chat. Old ones are in /history.")
        elif name == "/history":
            saved_chats = history()
            self.note("\n".join(f"{i}. {t}" for i, (_, t, _) in enumerate(saved_chats[:20], 1))
                      + "\n/open N or /delete N" if saved_chats else "No saved chats yet.")
        elif name in ("/open", "/delete"):
            saved_chats = history()
            if not (arg.isdecimal() and 0 < int(arg) <= len(saved_chats)):
                self.note(f"Use: {name} N (see /history)")
            elif name == "/open":
                chat_id, _, chat = saved_chats[int(arg) - 1]
                self.load(chat_id, chat)
            else:
                chat_id = saved_chats[int(arg) - 1][0]
                (CHATS / f"{chat_id}.json").unlink(missing_ok=True)
                if chat_id == self.chat_id:
                    self.load(str(time.time_ns()), [])
                self.note("Deleted.")
        elif name == "/share":
            self.share()
        elif name == "/logout":
            (HOME / "key").unlink(missing_ok=True)
            (HOME / "keys.json").unlink(missing_ok=True)
            self.key, self.keys_, self.guest = "", {}, False
            self.save_settings()
        elif name == "/size":
            if arg in SIZES:
                self.size = arg
                self.save_settings()
                self.note("Size: " + arg)
            else:
                self.note("Use: /size " + "|".join(SIZES))
        elif name == "/menu":
            self.open_menu()
        elif name == "/quit":
            self.running = False
        elif name in ("/save", "/copy", "/run"):
            last = next((m["text"] for m in reversed(self.msgs) if m["who"] == "ai"), "")
            blocks = code_blocks(last)
            if not blocks:
                self.note("No code in the last reply.")
            elif name == "/run":
                number = int(arg) - 1 if arg.isdecimal() else len(blocks) - 1
                if 0 <= number < len(blocks):
                    self.confirm(blocks[number])
                else:
                    self.note("No code block with that number.")
            elif name == "/save":
                self.note("Saved:\n" + "\n".join(save_file(b[0], b[1]) for b in blocks))
            else:
                self.copy("\n".join(b[1] for b in blocks))
        else:
            self.note("Unknown command. Try /help")

    def copy(self, text):
        sys.stdout.write("\x1b]52;c;" + base64.b64encode(text.encode()).decode() + "\x07")
        self.note("Copied.")

    # ----- menu -----
    def items(self):
        if self.page == "history":
            chats = [(t[:24], f"chat:{i}") for i, (_, t, _) in enumerate(history()[:12], 1)]
            return [(t, a, "") for t, a in chats] + [("Back", "back", "")]
        on = {True: "on", False: "off"}
        if self.page == "models":
            rows = [(short_name(m), "use:" + m, f"{split_model(m)[0]} · {tag}") for m, tag in self.all_models()]
            return [("Back", "back", ""), ("Fetch models", "fetch", "↻")] + rows
        if self.page == "keys":
            rows = [("Gemini", "key:gemini", "✓" if self.key else "add")]
            rows += [(v[0].split(" (")[0], "key:" + k, "✓" if self.keys_.get(k) else "add")
                     for k, v in PROVIDERS.items() if v[2]]
            return rows + [("Back", "back", "")]
        if self.page == "files":
            rows = [("Back", "back", ""), (".. up", "dir:" + str(self.folder.parent), ""),
                    ("Home", "dir:" + str(Path.home()), "")]
            try:
                dirs, files = listing(self.folder)
                rows += [(clean(d.name) + "/", "dir:" + str(d), "›") for d in dirs]
                rows += [(clean(f.name), "file:" + str(f), "") for f in files]
            except OSError:
                rows.append(("Can't read. Run termux-setup-storage", "none", ""))
            return rows
        return [("Model", "models", short_name(self.model) + " ›"), ("Thinking", "level", self.level), ("Size", "size", self.size),
                ("Animation", "animate", on[self.animate]), ("Pip", "mascot", on[self.mascot]), ("Auto switch", "auto", on[self.auto]),
                ("Fetch models", "fetch", ""), ("Test models", "/test", ""),
                ("Import file", "files", "›"), ("API keys", "keys", "›"),
                ("New chat", "/new", ""), ("History", "history", "›"), ("Share link", "/share", ""),
                ("Run code", "/run", ""), ("Save code", "/save", ""), ("Copy code", "/copy", ""),
                ("Help", "/help", ""), ("Sign out", "/logout", ""), ("Quit", "/quit", ""),
                ("Close", "close", "")]

    def open_menu(self):
        self.menu, self.pick, self.menu_born, self.page = not self.menu, 0, time.monotonic(), "main"

    def cycle(self, what):
        if what == "level":
            self.level = LEVELS[(LEVELS.index(self.level) + 1) % len(LEVELS)]
        elif what == "size":
            names = list(SIZES)
            self.size = names[(names.index(self.size) + 1) % len(names)]
        elif what == "auto":
            self.auto = not self.auto
        elif what == "mascot":
            self.mascot = not self.mascot
        else:
            self.animate = not self.animate
        self.save_settings()

    def save_settings(self):
        private_write(HOME / "settings.json", json.dumps(
            {"model": self.model, "level": self.level, "animate": self.animate, "mascot": self.mascot, "size": self.size, "auto": self.auto, "guest": self.guest, "xp": self.xp}))

    def choose(self, action):
        if action in ("model", "level", "size", "animate", "mascot", "auto"):
            return self.cycle(action)
        if action.startswith("dir:"):
            self.folder, self.pick = Path(action[4:]), 0
            return
        if action in ("history", "models", "keys", "files", "back"):
            self.page, self.pick = "main" if action == "back" else action, 0
            return
        self.menu = False
        if action.startswith("file:"):
            self.attach(action[5:])
        elif action == "fetch":
            self.fetch_models()
        elif action.startswith("use:"):
            self.stop()
            self.use(action[4:])
        elif action.startswith("key:"):
            self.stop()
            self.ask_key(action[4:])
        elif action.startswith("chat:"):
            self.command("/open " + action[5:])
        elif action != "close":
            self.command(action)

    # ----- touch -----
    def set_touch(self, on):
        if on != self.touch:
            self.touch = on
            sys.stdout.write("\x1b[?1000h\x1b[?1006h" if on else "\x1b[?1000l\x1b[?1006l")

    def tap(self, x, y):
        self.ripples.append((x, y, time.monotonic()))
        self.look = -1 if x < 8 else 1 if x > 18 else 0
        for row, x1, x2, action, arg in self.taps:
            if row == y and x1 <= x < x2:
                break
        else:
            return
        if action == "model":
            self.menu, self.page, self.pick, self.menu_born = True, "models", 0, time.monotonic()
        elif action == "level":
            self.cycle(action)
        elif action == "menu":
            self.open_menu()
        elif action == "pip":
            self.petted = [t for t in self.petted if time.monotonic() - t < 4] + [time.monotonic()]
            if len(self.petted) >= 3:
                self.petted = []
                self.feel("dance", "Dance party!", 5)
            else:
                self.feel("giggle", random.choice(TICKLES), 2.5)
        elif action == "guest":
            self.guest, self.model, self.input, self.login_note = True, DEFAULT, "", ""
            self.save_settings()
            self.note(PRIVACY)
        elif action == "skip":
            self.splash = False
        elif action == "shut":
            self.menu = False
        elif action == "item":
            self.choose(arg)
        elif action == "send":
            self.stop() if self.job or self.proc else self.submit()
        elif action == "answer":
            self.answer(arg)
        elif action == "more":
            self.ask["top"] += 8
        elif action == "browser":
            self.open_browser()
        elif action == "keyboard":
            self.typed_at = time.monotonic()
            self.set_touch(False)
        elif action in ("copy", "save", "run"):
            text, index = arg
            blocks = code_blocks(text)
            if index < len(blocks):
                if action == "copy":
                    self.copy(blocks[index][1])
                elif action == "run":
                    self.confirm(blocks[index])
                else:
                    self.note("Saved: " + save_file(*blocks[index][:2]))

    def keys(self, data):
        for tok in re.findall(r"\x1b\[200~.*?\x1b\[201~|\x1b\[<\d+;\d+;\d+[Mm]|\x1b(?:\[|O)[0-9;]*[~A-Za-z]|.", data, re.S):
            self.typed_at = time.monotonic()
            if self.splash:
                self.splash = False
                if tok.startswith("\x1b") or tok in ("\r", "\n"):
                    continue
            if tok.startswith("\x1b[<"):
                button, x, y = map(int, tok[3:-1].split(";"))
                if button in (64, 65) and self.menu:
                    step = -1 if button == 64 else 1
                    self.pick = max(0, min(len(self.items()) - 1, self.pick + step))
                elif button in (64, 65):  # swipe
                    if self.ask:
                        self.ask["top"] += -2 if button == 64 else 2
                    else:
                        self.target = max(0, self.target + (2 if button == 64 else -2))
                elif button == 0 and tok[-1] == "m":
                    self.tap(x - 1, y - 1)
            elif self.ask:
                if tok in ("y", "Y"):
                    self.answer(True)
                elif tok in ("n", "N", "\x1b", "\x03"):
                    self.note("Cancelled. Nothing was shared." if self.ask["lang"] == "share"
                              else "Cancelled. Nothing ran.")
                    self.ask = None
                elif tok in ("\x1b[A", "\x1bOA", "\x1b[B", "\x1bOB"):
                    self.ask["top"] += -2 if tok.endswith("A") else 2
            elif tok == "\x0f":  # Ctrl+O
                self.open_menu()
            elif self.menu:
                count = len(self.items())
                if tok in ("\x1b[A", "\x1bOA"):
                    self.pick = (self.pick - 1) % count
                elif tok in ("\x1b[B", "\x1bOB"):
                    self.pick = (self.pick + 1) % count
                elif tok in ("\r", "\n"):
                    self.choose(self.items()[self.pick][1])
                elif tok in ("\x1b", "\x03"):
                    self.menu = False
            elif tok.startswith("\x1b[200~"):
                self.input += clean(tok[6:-6].replace("\r\n", "\n").replace("\r", "\n"))
            elif tok in ("\r", "\n"):
                self.submit()
            elif tok in ("\x7f", "\b"):
                self.input = self.input[:-1]
            elif tok == "\x03":
                if self.job or self.proc:
                    self.stop()
                else:
                    self.running = False
            elif tok == "\x04":
                self.running = False
            elif tok == "\x1b":
                self.stop()
            elif tok == "\x15":
                self.input = ""
            elif tok in ("\x1b[A", "\x1bOA", "\x1b[5~"):
                self.target += 10 if tok.endswith("~") else 2
            elif tok in ("\x1b[B", "\x1bOB", "\x1b[6~"):
                self.target = max(0, self.target - (10 if tok.endswith("~") else 2))
            elif tok[0] != "\x1b":
                self.input += clean(tok)
                if self.key and split_model(self.model)[0] == "gemini":
                    warm()

    # ----- one frame -----
    def lines(self, width, now):
        out = []
        for i, m in enumerate(self.msgs):
            key = (id(m), width, m["text"])
            if key not in self.cache:
                who, text = m["who"], m["text"]
                if who == "ai":
                    body = markdown(text, width)
                elif who == "out":
                    rows = [ln for part in text.split("\n")[-60:] for ln in wrap([(part, "code")], width - 4, words=False)]
                    body = ([edge("╭", [(" ⌁ output ", "dim")], "╮", width)] + [boxed(r, width) for r in rows]
                            + [edge("╰", [], "╯", width)])
                else:
                    style = {"note": "dim", "err": "err"}.get(who, "text")
                    body = [ln for part in clean(text).split("\n") for ln in wrap([(part, style)], width)]
                if who in ("you", "ai"):
                    label = "▸ you" if who == "you" else "◈ openSource"
                    body = [[(c, who) for c in label]] + body
                self.cache[key] = body + [[]]
            body = self.cache[key]
            if self.job and m is self.job["msg"]:
                job = self.job
                if not job["full"]:
                    spin = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[int(now * 12) % 10]
                    wait = f"{spin} thinking ({job['level']}) {now - job['t0']:.1f}s"
                    body = body[:1] + [[(c, "dim") for c in wait], []]
                else:
                    if job.get("drawn") != (self.shown, width):  # parse only new text
                        job["drawn"] = (self.shown, width)
                        job["md"] = markdown(job["full"][:self.shown], width)
                    body = body[:1] + job["md"]
                    body[-1] = body[-1] + [("▌", "bold")] if len(body[-1]) < width else body[-1]
                    body = body + [[]]
            age = ease((now - m["born"]) / .1)
            out += [(line, age, m) for line in body]
        return out

    def background(self, cols, rows, x0, y0, w, h):
        aspect = rows * 2 / cols
        lights = [(b.x, b.y * aspect, b.r * b.r * max(1, aspect)) for b in self.blobs]
        out = []
        for y in range(rows):
            row, v = [], y * 2 / cols
            for x in range(0, cols, 2):  # half the sums: two cells share a shade
                u, light = x / cols, 0.0
                for bx, by, r2 in lights:
                    k = 1 - ((u - bx) ** 2 + (v - by) ** 2) / r2
                    if k > 0:
                        light += k * k
                g = min(1.0, light) * 58
                for cx in (x, x + 1)[:cols - x]:
                    inside = x0 <= cx < x0 + w and y0 <= y < y0 + h
                    n = int(9 + g * .28) // 3 * 3 if inside else int(g) // 6 * 6
                    row.append((n, n, n))
            out.append(row)
        return out

    def draw(self):
        now = time.monotonic()
        dt, self.last = min(now - self.last, .1), now
        cols, rows = shutil.get_terminal_size()
        cols, rows = max(cols, 24), max(rows, 10)

        # window opens from the middle with easing
        grow = 1.0 if self.splash else ease((now - self.start - SPLASH) / .25) if now - self.start > SPLASH else 1.0
        cap_w, cap_h = SIZES[self.size]
        ww, wh = min(cols - 2, cap_w), min(rows - 2, cap_h)
        w, h = max(20, int(ww * (.5 + .5 * grow))), max(8, int(wh * (.3 + .7 * grow)))
        x0, y0 = (cols - w) // 2, (rows - h) // 2
        if not self.touch and not self.input and now - self.typed_at > 20:
            self.set_touch(True)
        if self.fetched_news:
            self.note(self.fetched_news)
            self.fetched_news = None
        if self.shared:
            link, problem = self.shared
            self.shared = None
            if link:
                sys.stdout.write("\x1b]52;c;" + base64.b64encode(link.encode()).decode() + "\x07")
                self.note("Link copied:\n" + link)
            else:
                self.note("Share failed: " + problem + "\nSigned in? Run: gh auth login", "err")
        self.taps = []
        self.ripples = [r for r in self.ripples if now - r[2] < .35]
        moving = self.animate and not self.job and now - self.typed_at > .6
        key = (cols, rows, x0, y0, w, h)
        if key != self.bg_key or (moving and now - self.bg_time > .3):
            step = min(now - self.bg_time, .4)
            for b in self.blobs:
                b.step(step)
            self.bg_key, self.bg_time = key, now
            self.bg = self.background(cols, rows, x0, y0, w, h)
        grid = [[[" ", (0, 0, 0), c] for c in row] for row in self.bg]
        for rx, ry, born in self.ripples:  # tap feedback, only near the finger
            age = (now - born) / .35
            for y in range(max(0, ry - 4), min(rows, ry + 5)):
                for x in range(max(0, rx - 8), min(cols, rx + 9)):
                    if abs(math.hypot(x - rx, (y - ry) * 2) - ease(age) * 8) < 1.4:
                        g = grid[y][x][2][0] + int(46 * (1 - age))
                        grid[y][x][2] = (g, g, g)

        def put(x, y, chars, alpha=1.0, fade=None, bg=None, limit=None):
            limit = min(cols, limit if limit is not None else x0 + w - 1)
            for c, style in chars:
                size = cw(c)
                if not size:
                    continue
                if x < 0 or y < 0 or y >= rows or x + size > limit:
                    break
                cell = grid[y][x]
                back = bg or cell[2]
                if style == "chip":
                    back = mix(back, (255, 255, 255), .13)
                elif style == "code":
                    back = mix(back, (0, 0, 0), .6)
                if ":" in style:  # a touch button
                    back = mix(back, (255, 255, 255), .16)
                cell[0], cell[1], cell[2] = c, mix(back, fade or STYLES.get(style, (255, 255, 255)), alpha), back
                if size == 2:
                    grid[y][x + 1] = ["", cell[1], back]
                x += size

        def styled(text, style):
            return [(c, style) for c in text]

        inner, left = w - 4, x0 + 2
        def rule(y, a, b):
            put(x0, y, styled(a + "─" * (w - 2) + b, "rule"), limit=x0 + w)

        for y in range(y0 + 1, y0 + h - 1):
            put(x0, y, styled("│", "rule"))
            put(x0 + w - 1, y, styled("│", "rule"), limit=x0 + w)
        rule(y0, "╭", "╮")
        put(left, y0, styled(" ≡ ", "menu:0"))
        put(left + 4, y0, styled(" ◆ openSource ", "bold"))
        for row in (y0, y0 + 1):
            self.taps.append((row, x0, left + 4, "menu", None))
        name = short_name(self.job["asked"] if self.job else self.model)
        tag = f"{name} · {self.level}"
        if inner > 20 + len(tag):
            tx = x0 + w - 2 - len(tag)
            put(tx - 1, y0, styled(f" {tag} ", "dim"))
            split = tx + len(name) + 1
            for row in (y0, y0 + 1):  # two rows tall, easier to hit
                self.taps += [(row, tx - 1, split, "model", None), (row, split, x0 + w, "level", None)]
        rule(y0 + 1, "├", "┤")

        shown_input = "•" * len(self.input) if not self.inside or self.asking_key else self.input.replace("\n", "⏎")
        typed = wrap([(shown_input + " ", "text")], inner - 8, words=False)[-3:]
        input_top = y0 + h - 1 - len(typed)
        rule(input_top - 1, "├", "┤")
        put(left, input_top, styled("▸", "bold"))
        for i, line in enumerate(typed):
            put(left + 2, input_top + i, line)
            self.taps.append((input_top + i, x0, x0 + w - 7, "keyboard", None))
        put(x0 + w - 7, input_top, styled("  ◼  " if self.job or self.proc else "  ➤  ", "send:0"))
        for row in (input_top - 1, input_top, input_top + 1):
            self.taps.append((row, x0 + w - 7, x0 + w, "send", None))
        cursor_x = left + 2 + sum(cw(c) for c, _ in typed[-1][:-1])
        if cursor_x < x0 + w - 1:
            glow = 1.0
            cy = input_top + len(typed) - 1
            grid[cy][cursor_x][2] = mix(grid[cy][cursor_x][2], (230, 230, 230), glow)
        hint = ("swipe scroll · tap box to type" if w >= 38 else "tap box to type") if self.inside else "tap the link · paste · tap ➤"
        if not self.touch:
            hint = "tap again for keyboard"
        rule(y0 + h - 1, "╰", "╯")
        put(left, y0 + h - 1, styled(f" {hint} ", "dim"))

        top, height = y0 + 2, input_top - y0 - 3
        mood, words = self.feeling(now)
        roomy = height >= (20 if not self.inside else 15) and w >= 40 and self.size != "small"
        if self.mascot and roomy:
            finger = self.look if self.ripples else 0
            art, _ = pip(mood, now, finger)
            hop = int(mood in ("happy", "giggle", "hello") and now % .8 < .4)
            if mood == "dance":
                hop = (0, 1, 2, 1)[int(now * 6) % 4]
            elif mood == "idle" and 20 < now % 40 < 24:  # a little stroll
                hop = (0, 1, 2, 1)[int(now * 3) % 4]
            level, into = 1 + self.xp // 10, self.xp % 10
            for k in range(3 if mood in ("happy", "giggle") else 0):  # floating sparkles
                phase = (now * .9 + k / 3) % 1
                put(left + 16 + k % 2, top + 5 - int(phase * 5), styled("✦♥+"[k], "text"),
                    fade=((255, 210, 80), (255, 120, 165), (90, 230, 210))[k], alpha=1 - phase * .6)
            for i, cells in enumerate(art):
                for dx, (c, fg, back) in enumerate(cells):
                    if fg:
                        put(left + dx + hop, top + i, styled(c, "text"), fade=fg, bg=back)
                self.taps.append((top + i, left, left + 16, "pip", None))
            bubble = wrap([(words, "text")], min(30, inner - 23))[:3]
            size = max(sum(cw(c) for c, _ in ln) for ln in bubble)
            bx, tone = left + 18, MOOD_COLOR.get(mood, (80, 210, 255))
            put(bx, top + 1, styled("╭" + "─" * (size + 2) + "╮", "text"), fade=tone)
            for i, line in enumerate(bubble):
                put(bx - 1, top + 2 + i, styled("╶┤ " if i == 0 else " │ ", "text"), fade=tone)
                put(bx + 2, top + 2 + i, line)
                put(bx + 2 + size, top + 2 + i, styled(" │", "text"), fade=tone)
            put(bx, top + 2 + len(bubble), styled("╰" + "─" * (size + 2) + "╯", "text"), fade=tone)
            put(left + 19, top + 5, styled(f"Lv {level} " + "▰" * (into // 2) + "▱" * (5 - into // 2), "dim"))
            put(x0, top + 6, styled("├" + "┄" * (w - 2) + "┤", "rule"), limit=x0 + w)
            top, height = top + 7, height - 7
        elif self.mascot:  # small screen: just the face
            _, (eyes, mouth) = pip(mood, now)
            put(x0 + w - 10, input_top - 1, styled(f" {eyes[0]}{mouth}{eyes[2]} ", "bold"), fade=MOOD_COLOR.get(mood))
        if not self.inside:
            card = [("◆ Sign in to Gemini", "bold"), ("", "dim"),
                    ("1. Tap: Sign in with Google ↗", "bold"),
                    ("2. Create an API key and copy it", "text"),
                    ("3. Long-press, Paste, tap ➤", "text"), ("", "dim"),
                    ("▶ Or tap: use free AI, no key", "bold"), ("", "dim"),
                    (self.login_note, "err" if "key" in self.login_note.lower() else "dim")]
            body = [ln for text, st in card for ln in wrap([(text, st)], inner)]
            appear = ease((now - self.start) / .35)
            off = max(0, (height - len(body)) // 2) + int((1 - appear) * 4)
            for i, line in enumerate(body[:max(0, height - off)]):
                put(left, top + off + i, line, alpha=appear)
                if "Sign in with Google" in "".join(c for c, _ in line):
                    for row in range(top + off + i - 1, top + off + i + 2):
                        self.taps.append((row, x0, x0 + w, "browser", None))
                if "free AI, no key" in "".join(c for c, _ in line):
                    for row in range(top + off + i - 1, top + off + i + 2):
                        self.taps.append((row, x0, x0 + w, "guest", None))
        elif height > 0:
            if self.job and not self.job["full"]:
                slow = 45 if self.job["level"] in ("high", "max") else 25 if self.job["alive"] else 12
                if self.job["done"] and self.job["error"]:
                    self.switch("failed")
                elif not self.job["done"] and time.monotonic() - self.job["since"] > slow:
                    self.switch("is slow")
            if self.job:
                full = len(self.job["full"])
                self.shown = full  # show text the moment it arrives
                if self.job["done"]:
                    self.finish()
            body = self.lines(inner, now)
            most = max(0, len(body) - height)
            self.target = max(0, min(self.target, most))
            self.scroll += (self.target - self.scroll) * min(1, dt * 30)
            end = len(body) - round(self.scroll)
            for i, (line, age, m) in enumerate(body[max(0, end - height):end]):
                offset = left + int((1 - age) * 5)
                put(offset, top + i, line, alpha=age)
                if self.job and m is self.job["msg"]:
                    continue
                col, spots = offset, {}
                for c, style in line:
                    if ":" in style:
                        spots.setdefault(style, [col, col])[1] = col + 1
                    col += cw(c)
                for style, (x1, x2) in spots.items():
                    action, index = style.split(":")
                    self.taps.append((top + i, x1, x2, action, (m["text"], int(index))))

        if self.menu and self.inside:
            self.taps = [(y, 0, cols, "shut", None) for y in range(rows)]  # tap outside closes
            items = self.items()
            mw = max(20, min(44 if self.page == "models" else 38, w - 4))
            lines = []  # (index or None for a divider)
            roomy_menu = self.page == "main" and h >= len(items) + 9
            for i, item in enumerate(items):
                if roomy_menu and item[1] in GROUP_STARTS:
                    lines.append(None)
                lines.append(i)
            room = max(1, min(len(lines), h - 6))
            at = lines.index(self.pick)
            first = max(0, min(at - room // 2, len(lines) - room))
            k = ease((now - self.menu_born) / .18)
            mx, my = x0 + (w - mw) // 2, y0 + max(1, (h - room - 4) // 2) + int((1 - k) * 3)
            back, edge_x = (22, 22, 26), mx + mw

            def panel(y, chars, shade_=back):
                if 0 <= y < rows:
                    put(mx, y, chars, bg=shade_, limit=edge_x, alpha=k)
                    self.taps.insert(0, (y, mx, edge_x, "none", None))

            def framed(y, a, fill, b):
                panel(y, styled(a + fill * (mw - 2) + b, "rule"))

            title = {"history": " History ", "models": " Models ", "keys": " API keys ",
                     "files": f" {clean(self.folder.name)[-24:] or '/'} "}.get(self.page, " Menu ")
            framed(my, "╭", "─", "╮")
            put(mx + 2, my, styled(title, "bold"), bg=back, limit=edge_x, alpha=k)
            for n, index in enumerate(lines[first:first + room]):
                y = my + 1 + n
                if index is None:
                    framed(y, "├", "┄", "┤")
                    continue
                label, action, value = items[index]
                chosen = index == self.pick
                shade_ = (58, 60, 72) if chosen else back
                icon, colour = ICONS.get(action.split(":")[0], ("▫", (170, 170, 170)))
                panel(y, styled("│" + " " * (mw - 2) + "│", "rule"))
                put(mx + 1, y, styled(" " * (mw - 2), "text"), bg=shade_, limit=edge_x - 1)
                put(mx + 2, y, styled(icon, "text"), bg=shade_, fade=colour, limit=edge_x - 1)
                value_x = edge_x - 2 - sum(cw(c) for c in value)
                put(mx + 5, y, styled(label, "bold" if chosen else "text"), bg=shade_,
                    limit=value_x - 1 if value else edge_x - 2)
                if value:
                    put(value_x, y, styled(value, "dim"), bg=shade_, limit=edge_x - 1)
                if 0 <= y < rows:
                    self.taps.insert(0, (y, mx, edge_x, "item", action))
            bottom = my + 1 + min(room, len(lines))
            framed(bottom, "╰", "─", "╯")
            more = " ↑↓ more " if room < len(lines) else " tap to choose "
            put(mx + 2, bottom, styled(more, "dim"), bg=back, limit=edge_x, alpha=k)

        if self.ask and self.inside:
            self.taps, ask = [], self.ask
            dx, dw, dy, dh = x0 + 1, w - 2, y0 + 2, h - 3
            shade, edge_x = (24, 24, 24), dx + dw
            for i in range(dh):
                put(dx, dy + i, styled(" " * dw, "text"), bg=shade, limit=edge_x)

            def row(y, chars):
                put(dx + 1, y, chars, bg=shade, limit=edge_x)

            found = [why for pattern, why in RISKY if ask["lang"] != "share" and re.search(pattern, ask["code"])]
            sharing = ask["lang"] == "share"
            title = "⇪ Share this chat with a link?" if sharing else f"▶ Run this {ask['lang']} code on your phone?"
            head = wrap([(title, "bold")], dw - 2)
            if sharing:
                head += wrap([("! Secret GitHub gist: anyone with the link can read it.", "err")], dw - 2)
            head += wrap([("! Careful: " + ", ".join(dict.fromkeys(found)), "err")], dw - 2) if found else []
            body = [ln for part in ask["code"].rstrip().split("\n")
                    for ln in wrap([(part, "code")], dw - 2, words=False)]
            room = max(1, dh - len(head) - 4)
            ask["top"] = max(0, min(ask["top"], len(body) - room))
            ask["seen"] = ask["seen"] or ask["top"] + room >= len(body)
            for i, line in enumerate(head):
                row(dy + i, line)
            for i, line in enumerate(body[ask["top"]:ask["top"] + room]):
                row(dy + len(head) + 1 + i, line)
            by = dy + dh - 2
            row(by - 1, styled(f"lines {ask['top'] + 1}-{min(len(body), ask['top'] + room)} of {len(body)}", "dim"))
            run_label = ("  ✓ Share (y)" if sharing else "  ✓ Run (y)  ") if ask["seen"] else "  ↓ Read on  "
            row(by, styled(run_label, "send:0"))
            row(by + 1, styled("", "dim"))
            put(dx + dw - 16, by, styled("  × Cancel (n) ", "send:0"), bg=shade, limit=edge_x)
            for y in (by - 0, by + 1):
                self.taps.append((y, dx, dx + 15, "answer" if ask["seen"] else "more", True))
                self.taps.append((y, dx + dw - 17, edge_x, "answer", False))

        age = now - self.start
        if self.splash and age >= SPLASH:
            self.splash = False
        if self.splash:
            self.taps = [(y, 0, cols, "skip", None) for y in range(rows)]
            leaving = ease((age - SPLASH + .4) / .4)
            for y in range(rows):
                for x in range(cols):
                    v = self.bg[y][x][0] // 3
                    grid[y][x] = [" ", (0, 0, 0), (v, v, v)]
            art, _ = pip("happy" if age > 1.1 else "hello", now)
            mid = rows // 2
            for k in range(46):  # stars flying outwards from the middle
                angle, speed = k * 2.39996, .35 + (k * 37 % 11) / 14
                far = (age * speed + k * .137) % 1
                sx = int(cols / 2 + math.cos(angle) * far * far * cols * .7)
                sy = int(mid + math.sin(angle) * far * far * rows * .7)
                if 0 <= sx < cols and 0 <= sy < rows:
                    put(sx, sy, styled("·•✦"[min(2, int(far * 3))], "text"), limit=cols,
                        fade=((90, 210, 255), (190, 140, 255), (255, 140, 200))[k % 3],
                        alpha=far * (1 - leaving))
            drop = ease(age / .7)
            bounce = int(round(math.sin(min(1, max(0, (age - .7) / .4)) * math.pi)))
            py = int(-6 + (mid - 3) * drop) - bounce
            for i, cells in enumerate(art):
                for dx, (c, fg, under) in enumerate(cells):
                    if fg:
                        put((cols - 16) // 2 + dx, py + i, styled(c, "text"), fade=fg, bg=under,
                            alpha=1 - leaving, limit=cols)
            if .7 < age < 1.3:  # dust puff where Pip lands
                spread = int(ease((age - .7) / .6) * 9)
                for side in (-1, 1):
                    put(cols // 2 + side * (7 + spread), py + 6, styled("∙°", "text"), limit=cols,
                        fade=(200, 200, 220), alpha=1 - (age - .7) / .6)
            art_logo = logo()
            big = cols >= 41
            title = art_logo if big else ["o p e n S o u r c e"[:cols]]
            wide = len(title[0])
            shown = int(wide * ease((age - .5) / .9))
            for i, line in enumerate(title):
                for dx, c in enumerate(line[:shown]):
                    tint = mix((90, 210, 255), (190, 140, 255), dx / wide)
                    sweep = (age - 1.5) * 34  # a light passes over the name
                    edge_glow = (mix(tint, (255, 255, 255), max(0, 1 - (shown - dx) / 5)) if shown < wide
                                 else mix(tint, (255, 255, 255), max(0, 1 - abs(dx - sweep) / 4)))
                    put((cols - wide) // 2 + dx, mid + 4 + i, styled(c, "bold"), fade=edge_glow,
                        alpha=1 - leaving, limit=cols)
            below = mid + 5 + len(title)
            bar = min(24, cols - 6)
            filled = int(bar * ease_io(min(1, age / (SPLASH - .3))))
            for dx in range(bar):
                put((cols - bar) // 2 + dx, below, styled("━", "rule"), limit=cols, alpha=1 - leaving,
                    fade=(90, 210, 255) if dx < filled else (60, 60, 60))
            tagline = "chat · code · run"
            put((cols - len(tagline)) // 2, below + 3, styled(tagline, "dim"), limit=cols,
                alpha=ease((age - 1.7) / .6) * (1 - leaving), fade=(190, 140, 255))
            words = "welcome back" if self.inside else "welcome"
            put((cols - len(words)) // 2, below + 2, styled(words, "dim"), limit=cols,
                alpha=ease((age - 1.1) / .6) * (1 - leaving))

        # only send the cells that changed
        out, style, at = [], None, None
        if self.prev.get("size") != (cols, rows):
            self.prev = {"size": (cols, rows)}
            out.append("\x1b[0m\x1b[2J")
        for y, row in enumerate(grid):
            for x, cell in enumerate(row):
                now_cell = tuple(cell)
                if self.prev.get((x, y)) == now_cell:
                    continue
                self.prev[(x, y)] = now_cell
                c, fg, bg = now_cell
                if not c:
                    continue
                if at != (x, y):
                    out.append(f"\x1b[{y + 1};{x + 1}H")
                if style != (fg, bg):
                    style = (fg, bg)
                    out.append("\x1b[38;2;%d;%d;%d;48;2;%d;%d;%dm" % (fg + bg))
                out.append(c)
                at = (x + cw(c), y)
        sys.stdout.write("".join(out))
        sys.stdout.flush()

    def run(self):
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, lambda *_: setattr(self, "running", False))
        if self.key:
            warm()
        try:
            tty.setraw(fd)
            sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?2004h\x1b[?7l\x1b[?1000h\x1b[?1006h")
            pending = ""
            while self.running:
                busy = self.splash or self.menu or self.job or self.proc or self.ripples or abs(self.target - self.scroll) > .4
                if select.select([fd], [], [], .02 if busy else .1)[0]:
                    pending += decoder.decode(os.read(fd, 65536))
                    while select.select([fd], [], [], 0)[0]:
                        pending += decoder.decode(os.read(fd, 65536))
                    # wait for the rest of a long paste
                    if pending.count("\x1b[200~") <= pending.count("\x1b[201~"):
                        self.keys(pending)
                        pending = ""
                self.draw()
        finally:
            self.stop()
            sys.stdout.write("\x1b[?1000l\x1b[?1006l\x1b[0m\x1b[?7h\x1b[?2004l\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)


if __name__ == "__main__":
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("Run this directly in a terminal.")
    App().run()
