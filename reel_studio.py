"""
Reel Studio (Telegram).

Two parts, one file:
  python reel_studio.py --bot   light chat bot (runs on Render, kept awake by UptimeRobot)
                                welcome -> song -> lyrics -> Normal / Black & White
                                then it starts the GitHub Actions job below
  python reel_studio.py --job   the editing job (runs in GitHub Actions):
                                downloads the song, edits the reel, shows live 0-100%,
                                sends the finished video
  python reel_studio.py --once song.mp3 [lyrics.txt] [--bw]    local test

Env (bot):  TG_TOKEN, TG_CHAT, GH_TOKEN, GH_REPO (e.g. name/reelbot)
Env (job):  TG_TOKEN, TG_CHAT  + INPUT_FILE_ID, INPUT_LYRICS, INPUT_STYLE, INPUT_MID
"""
import difflib, json, os, random, re, shutil, subprocess, sys, threading, time
from pathlib import Path

# ---------------- SETTINGS ----------------
CLIPS_DIR = Path("clips")
OUT_DIR = Path("output")
WORK_DIR = Path("work")
IN_DIR = Path("incoming")
FONTS_DIR = Path("fonts")          # your own .ttf fonts (optional)

# Lyrics look: white bold serif, NO black stroke, soft shadow only
FONT_EN = os.getenv("FONT_NAME", "DejaVu Serif")
FONT_BN = os.getenv("FONT_NAME_BN", "Noto Serif Bengali")   # used when lyrics are Bangla
FONT_SIZE_PX = 56                  # pixels on a 1080x1920 reel
FONT_SIZE = round(FONT_SIZE_PX * 288 / 1920, 1)             # libass scale (auto)
OUTLINE = 0                        # no black stroke
SHADOW = 1.4                       # soft shadow
LYRIC_MARGIN_V = 0                 # + moves lyrics up, - moves down
LYRIC_FADE_MS = 180
MAX_WORDS_PER_LINE = 6
MAX_CHARS_PER_LINE = 34

# Clip colour (CapCut style numbers)
BRIGHTNESS, BRILLIANCE, SATURATION, FADE = -10, 10, 8, 8
HIGHLIGHTS, SHADOWS, TEMP = (-13, 10), (-3, 3), (-10, 10)   # bot picks one randomly
BW_CONTRAST = 1.08

# Cuts
MIN_SEG, TARGET_SEG, MAX_SEG = 1.2, 2.2, 4.0
DIP = 0.14                         # black dip on lyric change (seconds)
FADE_IN, FADE_OUT = 1.0, 1.5       # start / end of the video

TOKEN = os.getenv("TG_TOKEN", "")
CHAT_ID = os.getenv("TG_CHAT", "")

AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".oga", ".flac", ".opus"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm"}


# ---------------- Progress ----------------
class Progress:
    """Shows a live 0-100% bar in Telegram (edits one message)."""

    def __init__(self, chat=None, title="Video editing has started", mid=None):
        self.chat, self.title = chat, title
        self.mid, self.last_t, self.last_pct = mid, 0.0, -1

    @staticmethod
    def bar(pct):
        n = int(pct / 10)
        return "▓" * n + "░" * (10 - n)

    def text(self, pct, label):
        return (f"🎬 <b>{self.title}</b>\n\n{self.bar(pct)}  <b>{pct}%</b>\n"
                f"<i>{label}</i>")

    def update(self, pct, label, force=False):
        pct = max(0, min(100, int(pct)))
        if pct != getattr(self, "_printed", -1):
            self._printed = pct
            print(f"[{pct:3d}%] {label}")
        if not self.chat:
            return
        now = time.time()
        if not force and (pct == self.last_pct or now - self.last_t < 1.5):
            return
        self.last_t, self.last_pct = now, pct
        if self.mid is None:
            r = tg("sendMessage", chat_id=self.chat, text=self.text(pct, label),
                   parse_mode="HTML")
            self.mid = (r.get("result") or {}).get("message_id")
        else:
            tg("editMessageText", chat_id=self.chat, message_id=self.mid,
               text=self.text(pct, label), parse_mode="HTML")


NOPROG = Progress(None)


# ---------------- Helpers ----------------
def run(cmd, cwd=None):
    r = subprocess.run(cmd, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if r.returncode:
        raise RuntimeError(r.stderr.decode(errors="ignore")[-400:])


def duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True).stdout
    return float(out.strip())


def normalized_clips():
    """Every clip -> 1080x1920, 30fps, no audio. Cached."""
    cache = WORK_DIR / "norm"
    cache.mkdir(parents=True, exist_ok=True)
    found = list(CLIPS_DIR.iterdir()) if CLIPS_DIR.exists() else []
    found += [p for p in Path(".").iterdir() if p.is_file()]
    out_list = []
    for c in sorted(found):
        if c.suffix.lower() not in VIDEO_EXT:
            continue
        out = cache / (c.stem + ".mp4")
        if not out.exists():
            run(["ffmpeg", "-y", "-i", str(c), "-an",
                 "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,"
                        "crop=1080:1920,fps=30",
                 "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
                 "-pix_fmt", "yuv420p", str(out)])
        out_list.append(out)
    if not out_list:
        raise RuntimeError("No clips found. Put your clips in the clips folder.")
    return out_list


# ---------------- Lyrics ----------------
def srt_time(t):
    t = max(t, 0)
    h, rem = divmod(t, 3600)
    m, sec = divmod(rem, 60)
    return f"{int(h):02}:{int(m):02}:{int(sec):02},{int(round((sec % 1) * 1000)) % 1000:03}"


def write_srt(lines, path):
    parts = []
    for i, (st, en, text) in enumerate(lines, 1):
        parts.append(f"{i}\n{srt_time(st)} --> {srt_time(en)}\n"
                     f"{{\\fad({LYRIC_FADE_MS},{LYRIC_FADE_MS})}}{text}\n")
    Path(path).write_text("\n".join(parts), encoding="utf-8")


def split_lyrics(text):
    """User lyrics -> short display lines (keeps the user's own spelling)."""
    lines = []
    for raw in text.replace("\r", "").split("\n"):
        raw = raw.strip()
        if not raw:
            continue
        words = raw.split()
        cur = []
        for w in words:
            if cur and (len(cur) >= MAX_WORDS_PER_LINE
                        or len(" ".join(cur + [w])) > MAX_CHARS_PER_LINE):
                lines.append(cur)
                cur = []
            cur.append(w)
        if cur:
            lines.append(cur)
    return lines            # list of word lists


def norm(w):
    return re.sub(r"[^\w]", "", w.lower(), flags=re.UNICODE)


_model = None


def asr_words(song, hint=""):
    """Whisper word timings: [(start, end, word)]. [] if Whisper is missing."""
    global _model
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return []
    if _model is None:
        _model = WhisperModel("small", compute_type="int8")
    segs, _ = _model.transcribe(str(song), vad_filter=True, word_timestamps=True,
                                initial_prompt=(hint[:400] or None))
    return [(w.start, w.end, w.word.strip()) for s in segs for w in (s.words or [])
            if w.word.strip()]


def align(user_lines, asr, dur):
    """Give every user line a start/end time by matching it to what Whisper heard."""
    flat = [(li, w) for li, ln in enumerate(user_lines) for w in ln]
    n = len(flat)
    t = [None] * n                                   # per word (start, end)
    span0 = asr[0][0] if asr else 0.5
    span1 = asr[-1][1] if asr else max(dur - 1.0, 1.0)
    if asr:
        sm = difflib.SequenceMatcher(None, [norm(a[2]) for a in asr],
                                     [norm(w) for _, w in flat], autojunk=False)
        for i, j, k in sm.get_matching_blocks():
            for x in range(k):
                t[j + x] = (asr[i + x][0], asr[i + x][1])
    hit = [i for i in range(n) if t[i]]
    if len(hit) < max(3, 0.15 * n):                  # too little matched -> even spread
        t = [None] * n
        hit = []
    anchors = [(-1, span0, span0)] + [(i, *t[i]) for i in hit] + [(n, span1, span1)]
    for (ia, _, ea), (ib, sb, _) in zip(anchors, anchors[1:]):
        gap = ib - ia - 1
        for g in range(gap):
            a, b = ea, sb if ib < n else span1
            s = a + (b - a) * g / gap
            e = a + (b - a) * (g + 1) / gap
            t[ia + 1 + g] = (s, max(e, s + 0.1))
    out = []
    for li, ln in enumerate(user_lines):
        idx = [i for i, (l, _) in enumerate(flat) if l == li]
        st, en = t[idx[0]][0], t[idx[-1]][1]
        out.append([st, en, " ".join(ln)])
    for i, row in enumerate(out):                    # keep order, no overlap
        if i:
            row[0] = max(row[0], out[i - 1][0] + 0.2)
        nxt = out[i + 1][0] if i + 1 < len(out) else dur
        row[1] = min(max(row[1], row[0] + 0.8), max(nxt - 0.03, row[0] + 0.3))
    return [tuple(r) for r in out]


def auto_lines(asr):
    """No lyrics given: use what Whisper heard, as short lines."""
    lines, cur = [], []
    for w in asr:
        if cur and (len(cur) >= MAX_WORDS_PER_LINE
                    or len(" ".join(x[2] for x in cur + [w])) > MAX_CHARS_PER_LINE
                    or w[0] - cur[-1][1] > 0.7):
            lines.append(cur)
            cur = []
        cur.append(w)
    if cur:
        lines.append(cur)
    out = []
    for i, ln in enumerate(lines):
        st, en = ln[0][0], ln[-1][1]
        nxt = lines[i + 1][0][0] if i + 1 < len(lines) else en + 1
        out.append((st, min(max(en, st + 0.8), nxt - 0.03), " ".join(x[2] for x in ln)))
    return out


def get_lyrics(song, dur, lyrics_text):
    hint = lyrics_text or ""
    asr = asr_words(song, hint)
    if lyrics_text and lyrics_text.strip():
        lines = align(split_lyrics(lyrics_text), asr, dur)
    else:
        lines = auto_lines(asr)
    if lines:
        write_srt(lines, WORK_DIR / "lyrics.srt")
    return lines


# ---------------- Cuts ----------------
def detect_beats(song):
    try:
        import librosa
    except ImportError:
        return []
    wav = WORK_DIR / "beat.wav"
    run(["ffmpeg", "-y", "-i", str(song), "-ac", "1", "-ar", "22050", str(wav)])
    y, sr = librosa.load(str(wav), sr=22050)
    _, frames = librosa.beat.beat_track(y=y, sr=sr)
    return [float(x) for x in librosa.frames_to_time(frames, sr=sr)]


def plan_cuts(dur, lyrics, beats):
    """Cut at every lyric line change (with a black dip); long lines get beat cuts."""
    cuts = [(0.0, False)]
    for st, _, _ in lyrics:
        if cuts[-1][0] + MIN_SEG < st < dur - MIN_SEG:
            cuts.append((st, True))
    filled, bounds = [], cuts + [(dur, False)]
    for (a, fa), (b, _) in zip(bounds, bounds[1:]):
        filled.append((a, fa))
        t = a
        while b - t > MAX_SEG:
            cand = [x for x in beats if t + MIN_SEG <= x <= b - MIN_SEG]
            nxt = next((x for x in cand if x >= t + TARGET_SEG), None) or t + TARGET_SEG
            if b - nxt < MIN_SEG:
                break
            filled.append((nxt, False))
            t = nxt
    segs = []
    for i, (st, fi) in enumerate(filled):
        en = filled[i + 1][0] if i + 1 < len(filled) else dur
        nf = filled[i + 1][1] if i + 1 < len(filled) else False
        segs.append({"start": st, "dur": en - st, "fade_in": fi, "fade_out": nf})
    return segs


def render_segments(segs, clips, prog):
    segdir = WORK_DIR / "segs"
    shutil.rmtree(segdir, ignore_errors=True)
    segdir.mkdir(parents=True)
    lengths = {c: duration(c) for c in clips}
    pool, last, files = [], None, []
    for i, sg in enumerate(segs):
        if not pool:
            pool = clips[:]
            random.shuffle(pool)
            if pool[0] == last and len(pool) > 1:
                pool[0], pool[1] = pool[1], pool[0]
        c = pool.pop(0)
        last = c
        L, d = lengths[c], sg["dur"]
        off = random.uniform(0, L - d - 0.1) if L > d + 0.3 else 0
        vf = ["null"]
        if sg["fade_in"]:
            vf.append(f"fade=t=in:st=0:d={DIP}")
        if sg["fade_out"]:
            vf.append(f"fade=t=out:st={max(d - DIP, 0):.3f}:d={DIP}")
        out = segdir / f"s{i:04}.mp4"
        run(["ffmpeg", "-y", "-stream_loop", "-1", "-ss", f"{off:.3f}", "-i", str(c),
             "-t", f"{d:.3f}", "-an", "-vf", ",".join(vf),
             "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
             "-pix_fmt", "yuv420p", "-r", "30", str(out)])
        files.append(out)
        prog.update(30 + 40 * (i + 1) / len(segs),
                    f"Cutting clips on the beat ({i + 1}/{len(segs)})")
    (WORK_DIR / "list.txt").write_text(
        "".join(f"file '{f.resolve().as_posix()}'\n" for f in files), encoding="utf-8")


# ---------------- Colour ----------------
def color_filter(bw=False):
    hl, sh, tp = random.choice(HIGHLIGHTS), random.choice(SHADOWS), random.choice(TEMP)
    print(f"Colour: highlights {hl}, shadow {sh}, temp {tp}, bw={bw}")
    if bw:
        eq = f"eq=brightness={BRIGHTNESS * 0.004:.3f}:saturation=0:contrast={BW_CONTRAST}"
    else:
        eq = f"eq=brightness={BRIGHTNESS * 0.004:.3f}:saturation={1 + SATURATION / 100:.2f}"
    black = FADE * 0.005
    shadow_pt = 0.2 + sh * 0.004 + BRILLIANCE * 0.0025
    high_pt = 0.8 + hl * 0.0035
    curves = f"curves=all='0/{black:.3f} 0.2/{shadow_pt:.3f} 0.8/{high_pt:.3f} 1/1'"
    if bw:
        return f"{eq},{curves}"
    t = tp * 0.005
    cb = (f"colorbalance=rs={t:.3f}:rm={t:.3f}:rh={t:.3f}:"
          f"bs={-t:.3f}:bm={-t:.3f}:bh={-t:.3f}")
    return f"{eq},{curves},{cb}"


# ---------------- Final render with live progress ----------------
def final_render(vf, af, song, dur, out, prog):
    cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt",
           "-i", str(song.resolve()), "-map", "0:v", "-map", "1:a",
           "-vf", vf, "-af", af, "-t", f"{dur:.2f}",
           "-c:v", "libx264", "-crf", "23", "-preset", "veryfast",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
           "-movflags", "+faststart", "-progress", "pipe:1", "-nostats",
           str(out.resolve())]
    errf = open(WORK_DIR / "ffmpeg_err.txt", "w")
    p = subprocess.Popen(cmd, cwd=WORK_DIR, stdout=subprocess.PIPE, stderr=errf, text=True)
    for line in p.stdout:
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                sec = int(line.split("=")[1]) / 1_000_000
                prog.update(70 + 25 * min(sec / dur, 1), "Colour grading & final render")
            except ValueError:
                pass
    p.wait()
    errf.close()
    if p.returncode:
        raise RuntimeError((WORK_DIR / "ffmpeg_err.txt").read_text()[-400:])


def make_video(song, bw=False, lyrics_text=None, prog=NOPROG):
    for d in (OUT_DIR, WORK_DIR):
        d.mkdir(exist_ok=True)
    prog.update(2, "Starting up")
    dur = duration(song)

    prog.update(5, "Preparing your clips")
    clips = normalized_clips()

    prog.update(12, "Listening to your song")
    beats = detect_beats(song)

    prog.update(18, "Syncing the lyrics")
    lyrics = get_lyrics(song, dur, lyrics_text)

    prog.update(28, "Planning the cuts")
    segs = plan_cuts(dur, lyrics, beats)
    print(f"{len(segs)} cuts, {len(lyrics)} lyric lines")
    render_segments(segs, clips, prog)

    vf = color_filter(bw)
    if lyrics:
        bengali = bool(re.search(r"[\u0980-\u09FF]", " ".join(l[2] for l in lyrics)))
        font = FONT_BN if bengali else FONT_EN
        style = (f"FontName={font},FontSize={FONT_SIZE},Bold=1,"
                 f"PrimaryColour=&H00FFFFFF&,OutlineColour=&H00000000&,"
                 f"BackColour=&H99000000&,BorderStyle=1,Outline={OUTLINE},Shadow={SHADOW},"
                 f"Alignment=10,MarginL=60,MarginR=60,MarginV={LYRIC_MARGIN_V}")
        fd = f":fontsdir={FONTS_DIR.resolve().as_posix()}" if FONTS_DIR.exists() else ""
        vf += f",subtitles=lyrics.srt:original_size=1080x1920{fd}:force_style='{style}'"
    vf += (f",fade=t=in:st=0:d={FADE_IN},"
           f"fade=t=out:st={max(dur - FADE_OUT, 0):.2f}:d={FADE_OUT}")
    af = (f"loudnorm=I=-14:TP=-1.5:LRA=11,afade=t=in:st=0:d={FADE_IN},"
          f"afade=t=out:st={max(dur - FADE_OUT, 0):.2f}:d={FADE_OUT}")
    out = OUT_DIR / f"{time.strftime('%Y%m%d_%H%M%S')}_{song.stem}.mp4"
    final_render(vf, af, song, dur, out, prog)
    return out


# ---------------- Telegram ----------------
def tg(method, files=None, **data):
    import requests
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}",
                          data=data, files=files, timeout=600)
        return r.json()
    except Exception as e:
        print("Telegram error:", e)
        return {}


def kb(rows):
    return json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row]
                                           for row in rows]})


WELCOME = (
    "✨ <b>Welcome to Reel Studio!</b> ✨\n\n"
    "Send me a song and I'll turn it into a ready-to-post reel: beat-synced cuts, "
    "soft fades and your lyrics, edited just the way you like.\n\n"
    "<b>How it works</b>\n"
    "1️⃣  Send me a song (audio file)\n"
    "2️⃣  Send me the lyrics\n"
    "3️⃣  Pick <b>Normal</b> or <b>Black &amp; White</b>\n"
    "4️⃣  Watch the progress, your reel arrives right here 🎬\n\n"
    "🎵 <i>Send a song to begin.</i>")

state = {"step": None, "file_id": None, "name": "", "dur": 0, "lyrics": None}


def reset():
    state.update(step=None, file_id=None, name="", dur=0, lyrics=None)


def send_video(path):
    size = path.stat().st_size / 1e6
    if size > 50:
        tg("sendMessage", chat_id=CHAT_ID,
           text=f"⚠️ The reel is {size:.0f} MB and Telegram bots can send up to 50 MB.")
        return
    with open(path, "rb") as f:
        tg("sendVideo", files={"video": f}, chat_id=CHAT_ID, supports_streaming="true")


def audio_info(msg):
    """-> (file_id, name, seconds) if the message holds a song, else None."""
    f = msg.get("audio") or msg.get("voice")
    doc = msg.get("document")
    if not f and doc and (doc.get("mime_type", "").startswith("audio/")
                          or Path(doc.get("file_name", "")).suffix.lower() in AUDIO_EXT):
        f = doc
    if not f:
        return None
    return f["file_id"], f.get("file_name") or f.get("title") or "your song", f.get("duration", 0)


def download_file(file_id):
    import requests
    info = tg("getFile", file_id=file_id)
    if not info.get("ok"):
        raise RuntimeError("Could not download the song (Telegram allows up to 20 MB).")
    IN_DIR.mkdir(exist_ok=True)
    fp = info["result"]["file_path"]
    dest = IN_DIR / f"song_{int(time.time())}{Path(fp).suffix or '.mp3'}"
    dest.write_bytes(requests.get(
        f"https://api.telegram.org/file/bot{TOKEN}/{fp}", timeout=300).content)
    return dest


def ask_style():
    state["step"] = "style"
    tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
       text="🎨 <b>Choose the look</b>\n\nHow should I edit this reel?",
       reply_markup=kb([[("🎨 Normal (my edit)", "style:normal")],
                        [("⚫⚪ Black & White", "style:bw")]]))


def start_editing(style):
    """Light bot -> asks GitHub Actions to do the heavy editing."""
    import requests
    prog = Progress(CHAT_ID)
    prog.update(0, "Waking up the editing room", force=True)
    repo, token = os.getenv("GH_REPO", ""), os.getenv("GH_TOKEN", "")
    wf = os.getenv("GH_WORKFLOW", "daily.yml")
    try:
        r = requests.post(
            f"https://api.github.com/repos/{repo}/actions/workflows/{wf}/dispatches",
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/vnd.github+json"},
            json={"ref": "main", "inputs": {
                "file_id": state["file_id"], "lyrics": state["lyrics"] or "",
                "style": style, "mid": str(prog.mid or "")}},
            timeout=30)
        ok = r.status_code == 204
        err = r.text[:200]
    except Exception as e:
        ok, err = False, str(e)
    if not ok:
        tg("sendMessage", chat_id=CHAT_ID,
           text=f"❌ I could not start the editing job.\n{err}")
    reset()


def run_job():
    """Runs inside GitHub Actions."""
    file_id = os.environ["INPUT_FILE_ID"]
    lyrics = os.environ.get("INPUT_LYRICS", "").strip() or None
    bw = os.environ.get("INPUT_STYLE") == "bw"
    mid = os.environ.get("INPUT_MID", "")
    prog = Progress(CHAT_ID, mid=int(mid) if mid.isdigit() else None)
    try:
        prog.update(1, "Downloading your song", force=True)
        song = download_file(file_id)
        out = make_video(song, bw, lyrics, prog)
        prog.update(97, "Sending your video", force=True)
        send_video(out)
        prog.update(100, "Done! Enjoy your reel 🎉", force=True)
    except Exception as e:
        tg("sendMessage", chat_id=CHAT_ID, text=f"❌ Something went wrong:\n{e}")
        sys.exit(1)


def handle(u):
    cb = u.get("callback_query")
    if cb:
        if str(cb["message"]["chat"]["id"]) != str(CHAT_ID):
            return
        tg("answerCallbackQuery", callback_query_id=cb["id"])
        d = cb["data"]
        if d == "skip" and state["step"] == "lyrics":
            state["lyrics"] = None
            ask_style()
        elif d.startswith("style:") and state["step"] == "style":
            state["step"] = "working"
            start_editing("bw" if d == "style:bw" else "normal")
        return
    msg = u.get("message")
    if not msg or str(msg["chat"]["id"]) != str(CHAT_ID):
        return                                           # ignore strangers
    text = (msg.get("text") or "").strip()
    if text.startswith("/start") or text.startswith("/help"):
        tg("sendMessage", chat_id=CHAT_ID, text=WELCOME, parse_mode="HTML")
        return
    if text.startswith("/cancel"):
        reset()
        tg("sendMessage", chat_id=CHAT_ID, text="Cancelled. Send me a new song anytime 🎵")
        return
    info = audio_info(msg)
    if info:
        reset()
        state.update(step="lyrics", file_id=info[0], name=info[1], dur=info[2])
        length = f" ({info[2]}s)" if info[2] else ""
        tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
           text=f"🎵 <b>Song received!</b>{length}\n\n"
                "✍️ Now send me the <b>lyrics</b> as one message, one line per row.\n\n"
                "<i>No lyrics? Tap Skip and I'll listen and write them myself.</i>",
           reply_markup=kb([[("⏭ Skip, detect automatically", "skip")]]))
        return
    if text and state["step"] == "lyrics":
        state["lyrics"] = text
        tg("sendMessage", chat_id=CHAT_ID,
           text=f"✅ Lyrics saved ({len(split_lyrics(text))} lines).")
        ask_style()
        return
    tg("sendMessage", chat_id=CHAT_ID, text="🎵 Send me a song to begin.")


def bot_loop():
    if not TOKEN or not CHAT_ID:
        sys.exit("Set TG_TOKEN and TG_CHAT first.")
    start_keepalive()
    print("Bot is running.")
    offset = None
    while True:
        r = tg("getUpdates", timeout=50, offset=offset)
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            try:
                handle(u)
            except Exception as e:
                print("handler error:", e)
        if not r:
            time.sleep(3)


def start_keepalive():
    """Tiny web page so hosts that expect a port (e.g. Hugging Face Spaces) stay happy."""
    port = os.getenv("PORT") or os.getenv("APP_PORT")
    if not port and not os.getenv("SPACE_ID"):
        return
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Reel Studio bot is running")

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("0.0.0.0", int(port or 7860)), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


if __name__ == "__main__":
    if "--bot" in sys.argv:
        bot_loop()
    elif "--job" in sys.argv:
        run_job()
    elif "--once" in sys.argv:
        args = [a for a in sys.argv[2:] if not a.startswith("--")]
        lyr = Path(args[1]).read_text(encoding="utf-8") if len(args) > 1 else None
        print(make_video(Path(args[0]), "--bw" in sys.argv, lyr))
    else:
        print(__doc__)
