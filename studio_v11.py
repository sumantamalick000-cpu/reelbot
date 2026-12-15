"""(v6 = the reel bot, unchanged from v3. The YouTube bot lives in the newest yt_botN.py.)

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
FONT_EN = os.getenv("FONT_NAME", "Sparky Stones")   # font file goes in fonts/
FONT_BN = os.getenv("FONT_NAME_BN", "Noto Serif Bengali")   # used when lyrics are Bangla
FONT_SIZE_PX = 56                  # pixels on a 1080x1920 reel
FONT_SIZE = round(FONT_SIZE_PX * 288 / 1920, 1)             # libass scale (auto)
OUTLINE = 0                        # no stroke
SHADOW = 0                         # no shadow
LYRIC_MARGIN_V = 0                 # + moves lyrics up, - moves down
LYRIC_FADE_MS = 180
MAX_WORDS_PER_LINE = 4             # one short line per screen
MAX_CHARS_PER_LINE = 26

# Clip colour (CapCut style numbers)
BRIGHTNESS, BRILLIANCE, SATURATION, FADE = -10, 10, 8, 8
HIGHLIGHTS, SHADOWS, TEMP = (-13, 10), (-3, 3), (-10, 10)   # bot picks per clip (see grade_for)
BW_CONTRAST = 1.08

# Cuts
MIN_SEG, TARGET_SEG, MAX_SEG = 0.8, 2.2, 4.0
SPEED_MIN, SPEED_MAX = 0.6, 1.5    # speed graph: slow on soft parts, fast on loud parts
SIZE_BUDGET_MB = 47                 # Telegram bots can send up to 50 MB
BRIGHT_EXTRA = -0.02               # "2% darker" on top of brightness -10
SAT_EXTRA = 0.01                   # "1% more colour" on top of saturation +8
MIN_DISPLAY, GAP = 0.7, 0.02      # a lyric screen is shown at least this long, never overlaps
TEXT_MAX_W = 960                   # lyric line never wider than this many pixels
SIZE_SMALL, SIZE_MED, SIZE_LARGE = 46, 56, 68
SNAP = 0.25                        # lyric start snaps to a beat within this many seconds
CLIP_FPS = 60                      # keeps slow-motion smooth
DIP = 0.14                         # black dip on lyric change (seconds)
FADE_IN, FADE_OUT = 1.0, 1.5       # start / end of the video

TOKEN = os.getenv("TG_TOKEN", "")
CHAT_ID = os.getenv("TG_CHAT", "")

AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".oga", ".flac", ".opus"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm"}


# ---------------- Progress ----------------
class Progress:
    """Shows a live 0-100% bar in Telegram (edits one message)."""

    def __init__(self, chat=None, title="Your reel is being made", mid=None):
        self.chat, self.title = chat, title
        self.mid, self.last_t, self.last_pct = mid, 0.0, -1

    @staticmethod
    def bar(pct):
        n = int(pct / 10)
        return "▰" * n + "▱" * (10 - n)

    def text(self, pct, label):
        return (f"🎬 <b>{self.title}</b>\n\n<code>{self.bar(pct)}</code>  <b>{pct}%</b>\n\n"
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


SHAPES = {"916": (1080, 1920), "sq": (1080, 1080)}


def normalized_clips(w=1080, h=1920):
    """Every clip -> w x h (9:16 or 1:1), 60fps, no audio. Cached."""
    cache = WORK_DIR / ("norm60" if (w, h) == (1080, 1920) else f"norm60_{w}x{h}")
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
                 "-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,"
                        f"crop={w}:{h},fps={CLIP_FPS}",
                 "-c:v", "libx264", "-crf", "14", "-preset", "veryfast",
                 "-pix_fmt", "yuv420p", str(out)])
        out_list.append(out)
    if not out_list:
        raise RuntimeError("No clips found. Put your clips in the clips folder.")
    return out_list


def clip_stats(path):
    """Brightness / colour temperature of a clip -> decides highlights, shadow, temp."""
    import numpy as np
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path),
                        "-vf", "fps=1,scale=96:170", "-frames:v", "8",
                        "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                       capture_output=True)
    a = np.frombuffer(r.stdout, dtype=np.uint8)
    n = a.size // (96 * 170 * 3)
    if n == 0:
        return {"p5": 0.2, "p95": 0.7, "br": 1.0}
    a = a[: n * 96 * 170 * 3].reshape(n, 170, 96, 3).astype(float) / 255
    y = 0.2126 * a[..., 0] + 0.7152 * a[..., 1] + 0.0722 * a[..., 2]
    return {"p5": float(np.percentile(y, 5)), "p95": float(np.percentile(y, 95)),
            "br": float(a[..., 2].mean() / max(a[..., 0].mean(), 1e-6))}


# ---------------- Lyrics ----------------
def srt_time(t):
    t = max(t, 0)
    h, rem = divmod(t, 3600)
    m, sec = divmod(rem, 60)
    return f"{int(h):02}:{int(m):02}:{int(sec):02},{int(round((sec % 1) * 1000)) % 1000:03}"


def write_srt(lines, path, fit=None):
    """fit(text) -> font size to use (libass units) or None. Each screen pops in softly."""
    parts = []
    for i, (st, en, text) in enumerate(lines, 1):
        tags = f"\\q2\\fad({LYRIC_FADE_MS},{LYRIC_FADE_MS})\\fscx93\\fscy93\\t(0,260,\\fscx100\\fscy100)"
        fs = fit(text) if fit else None
        if fs:
            tags = f"\\fs{fs}" + tags
        parts.append(f"{i}\n{srt_time(st)} --> {srt_time(en)}\n{{{tags}}}{text}\n")
    Path(path).write_text("\n".join(parts), encoding="utf-8")


def sanitize(lines, dur):
    """Never two lyric screens at once (libass would stack them on top of each other)."""
    out = []
    for st, en, tx in sorted(lines, key=lambda x: x[0]):
        if out:
            st = max(st, out[-1][0] + MIN_DISPLAY)
        if st > dur - 0.4:
            break
        out.append([st, max(en, st + MIN_DISPLAY), tx])
    for i in range(len(out) - 1):
        out[i][1] = min(out[i][1], out[i + 1][0] - GAP)
    if out:
        out[-1][1] = min(out[-1][1], dur)
    return [tuple(x) for x in out]


def split_lyrics(text):
    """User lyrics -> short ONE-line screens (3-4 words), keeps the user's own words.
    Splits at commas first, then evenly, so 'Remember how I died when you started
    walking?' becomes 'Remember how I died' / 'when you started walking?'."""
    chunks = []
    for raw in text.replace("\r", "").split("\n"):
        raw = raw.strip()
        if not raw:
            continue
        parts = [p for p in re.split(r"(?<=[,;:])\s+", raw) if p.strip()]
        merged = []
        for p in parts:                               # tiny pieces join their neighbour
            if merged and len(p.split()) < 2:
                merged[-1] += " " + p
            elif merged and len(merged[-1].split()) < 2:
                merged[-1] += " " + p
            else:
                merged.append(p)
        for part in merged:
            words = part.split()
            k = 1
            if len(words) <= MAX_WORDS_PER_LINE + 1 and len(part) <= MAX_CHARS_PER_LINE:
                chunks.append(words)                  # a short clause stays in one piece
                continue
            while True:
                size = -(-len(words) // k)
                longest = max(len(" ".join(words[i:i + size]))
                              for i in range(0, len(words), size))
                if size <= MAX_WORDS_PER_LINE and longest <= MAX_CHARS_PER_LINE:
                    break
                k += 1
                if k >= len(words):
                    size = 1
                    break
            base, extra = divmod(len(words), k)
            i = 0
            for j in range(k):
                n = base + (1 if j < extra else 0)
                if n:
                    chunks.append(words[i:i + n])
                    i += n
    return chunks


WORD_SECONDS = 0.42                              # how long one sung word takes


def esc(t):
    return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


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
        _model = WhisperModel(os.getenv("WHISPER_MODEL", "small"), compute_type="int8")
    segs, _ = _model.transcribe(str(song), vad_filter=False, word_timestamps=True,
                                condition_on_previous_text=False, temperature=0.0,
                                initial_prompt=(hint[:400] or None))
    words = []
    for sg in segs:
        if getattr(sg, "no_speech_prob", 0) > 0.6 and getattr(sg, "avg_logprob", 0) < -1.0:
            continue                                       # music only, Whisper is guessing
        for w in (sg.words or []):
            if w.word.strip() and getattr(w, "probability", 1.0) >= 0.3:
                words.append((w.start, w.end, w.word.strip()))
    return words


def align(user_lines, asr, dur, span_start=None):
    """Give every user line a start/end time by matching it to what Whisper heard."""
    flat = [(li, w) for li, ln in enumerate(user_lines) for w in ln]
    n = len(flat)
    t = [None] * n                                   # per word (start, end)
    span0 = span_start if span_start is not None else (asr[0][0] if asr else 0.5)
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
        idx = list(range(ia + 1, ib))
        gap = len(idx)
        if not gap:
            continue
        a, b = ea, (sb if ib < n else span1)
        D, rate = b - a, WORD_SECONDS
        placed = False
        if D > gap * rate * 1.6:                     # a long break: do NOT stretch over it
            prev_line = flat[ia][0] if ia >= 0 else None
            next_line = flat[ib][0] if ib < n else None
            front = 0
            while front < gap and prev_line is not None and flat[idx[front]][0] == prev_line:
                front += 1
            back = 0
            while back < gap - front and next_line is not None and flat[idx[gap - 1 - back]][0] == next_line:
                back += 1
            rest = gap - front - back                # whole lines in between: half and half
            front += rest // 2
            f_ids, b_ids = idx[:front], idx[front:]
            f_end = a + len(f_ids) * rate
            b_start = b - len(b_ids) * rate
            if f_end <= b_start + 1e-6:
                for k, wi in enumerate(f_ids):
                    t[wi] = (a + k * rate, a + (k + 1) * rate)
                for k, wi in enumerate(b_ids):
                    t[wi] = (b_start + k * rate, b_start + (k + 1) * rate)
                placed = True
        if not placed:                               # tight gap: spread evenly
            for g, wi in enumerate(idx):
                s0 = a + D * g / gap
                e0 = a + D * (g + 1) / gap
                t[wi] = (s0, max(e0, s0 + 0.1))
    out = []
    for li, ln in enumerate(user_lines):
        idx = [i for i, (l, _) in enumerate(flat) if l == li]
        st, en = t[idx[0]][0], t[idx[-1]][1]
        out.append([st, en, " ".join(ln)])
    if span_start is not None and out:
        out[0][0] = max(out[0][0], span_start)       # never earlier than the singing start
    for i, row in enumerate(out):                    # keep order, no overlap
        if i:
            row[0] = max(row[0], out[i - 1][0] + 0.2)
        nxt = out[i + 1][0] if i + 1 < len(out) else dur
        row[1] = min(max(row[1], row[0] + 0.8), max(nxt - 0.03, row[0] + 0.3))
    return [tuple(r) for r in out]


NOTE = {"timing": ""}


def parse_lrc(text):
    """'[01:23.45] words' -> [(seconds, 'words')]  (empty text = instrumental / end marker)."""
    out = []
    for raw in (text or "").splitlines():
        stamps = re.findall(r"\[(\d+):(\d+(?:\.\d+)?)\]", raw)
        if not stamps:
            continue
        words = re.sub(r"\[[^\]]*\]", "", raw).strip()
        for m, sec in stamps:
            out.append((int(m) * 60 + float(sec), words))
    return sorted(out, key=lambda x: x[0])


def lrc_words(lrc):
    """Every lyric word of an LRC with an estimated time (only as long as it takes to sing)."""
    words = []
    for i, (t0, txt) in enumerate(lrc):
        ws = txt.split()
        if not ws:
            continue
        nxt = lrc[i + 1][0] if i + 1 < len(lrc) else t0 + len(ws) * WORD_SECONDS + 1
        sing = max(0.6, min(nxt - t0, len(ws) * WORD_SECONDS + 0.8))
        step = sing / len(ws)
        for k, w in enumerate(ws):
            words.append((t0 + k * step, t0 + (k + 1) * step, w))
    return words


def lrc_fit(ref, asr, start_at):
    """Fit  your_time = a * lrc_time + b  (b = shift, a = speed, e.g. a sped-up song)."""
    pairs = []
    if asr:
        sm = difflib.SequenceMatcher(None, [norm(w[2]) for w in ref],
                                     [norm(w[2]) for w in asr], autojunk=False)
        pairs = sorted((ref[i + x][0], asr[j + x][0])
                       for i, j, k in sm.get_matching_blocks() for x in range(k))
    if len(pairs) >= 6:
        slopes = [(pairs[j][1] - pairs[i][1]) / (pairs[j][0] - pairs[i][0])
                  for i in range(len(pairs)) for j in range(i + 1, len(pairs))
                  if pairs[j][0] - pairs[i][0] >= 3]
        a = sorted(slopes)[len(slopes) // 2] if slopes else 1.0
        if not 0.7 <= a <= 1.5 or abs(a - 1) < 0.015:
            a = 1.0
        offs = sorted(t1 - a * t0 for t0, t1 in pairs)
        q = len(offs) // 4
        mid = offs[q: len(offs) - q] or offs
        return a, mid[len(mid) // 2], "your audio" + (f" (speed x{a:.2f})" if a != 1.0 else "")
    if len(pairs) >= 3:
        offs = sorted(t1 - t0 for t0, t1 in pairs)
        return 1.0, offs[len(offs) // 2], "your audio"
    if start_at is not None and ref:
        return 1.0, start_at - ref[0][0], "the start time you gave"
    return 1.0, 0.0, "no shift"


def fetch_lrc(track, dur, lyrics_text=None):
    """Free synced lyrics from LRCLIB. Picks the version that matches YOUR lyrics best.
    Returns (lrc_text, label) or None."""
    import requests
    try:
        r = requests.get("https://lrclib.net/api/search", params={"q": track},
                         headers={"User-Agent": "ReelStudio/1.0"}, timeout=20)
        items = [x for x in r.json() if x.get("syncedLyrics")]
    except Exception as e:
        print("LRCLIB failed:", e)
        return None
    if not items:
        return None
    mine = [norm(w) for w in (lyrics_text or "").split() if norm(w)]

    def score(x):
        sim = 0.0
        if mine:
            theirs = [norm(w) for t in re.findall(r"\](.*)", x["syncedLyrics"])
                      for w in t.split() if norm(w)]
            sim = difflib.SequenceMatcher(None, mine, theirs, autojunk=False).ratio()
        gap = abs((x.get("duration") or dur) - dur) / max(dur, 1)
        return sim - 0.2 * min(gap, 1)
    best = max(items, key=score)
    return best["syncedLyrics"], f"{best.get('artistName', '')} - {best.get('trackName', '')}"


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


def has_stamps(text):
    return bool(re.search(r"\[\d+:\d{2}", text or "")) and bool(parse_lrc(text or ""))


def manual_lines(text, dur):
    """Lyrics with your own [mm:ss.s] times -> screens at exactly those times.
    A line with only a time ends the text before it (music-only part)."""
    lrc = parse_lrc(text)
    rows = []
    for i, (t0, txt) in enumerate(lrc):
        if not txt:
            continue
        nxt = lrc[i + 1][0] if i + 1 < len(lrc) else t0 + 8
        end = min(nxt - GAP, t0 + 8)
        chunks = split_lyrics(txt)
        total = sum(len(c) for c in chunks)
        t = t0
        for c in chunks:                              # long line -> short screens, same window
            part = (end - t0) * len(c) / total
            rows.append((t, t + part - 0.02 if len(chunks) > 1 else end, " ".join(c)))
            t += part
    return rows


def get_lyrics(song, dur, lyrics_text, beats=(), shift=0.0, start_at=None, track=None):
    if has_stamps(lyrics_text):                        # you gave exact times: use them as they are
        NOTE["timing"] = "your own times (exact)"
        rows = [list(r) for r in manual_lines(lyrics_text, dur)]
        if shift:
            for r in rows:
                r[0] = max(r[0] + shift, 0.05)
                r[1] = min(max(r[1] + shift, r[0] + 0.5), dur)
        return sanitize([tuple(r) for r in rows], dur)
    hint = lyrics_text or ""
    asr = asr_words(song, hint)
    if start_at is not None:                           # you told me when the singing starts
        asr = [w for w in asr if w[0] >= start_at - 0.2]
    NOTE["timing"] = "from the sound of your song"
    found = fetch_lrc(track, dur, lyrics_text) if track else None
    if found:                                          # exact line times from a lyrics database
        lrc = parse_lrc(found[0])
        ref = lrc_words(lrc)
        sc, off, how = lrc_fit(ref, asr, start_at)
        ref = [(sc * a + off, sc * b + off, w) for a, b, w in ref
               if -0.5 <= sc * a + off <= dur + 0.5]
        if ref:
            if lyrics_text and lyrics_text.strip():
                text = lyrics_text
            else:                                      # no lyrics given: use the database text
                keep = [x for x in lrc if x[1] and -0.5 <= sc * x[0] + off <= dur]
                text = "\n".join(x[1] for x in keep)
            lines = align(split_lyrics(text), ref, dur, None)
            NOTE["timing"] = f"exact synced lyrics ({found[1]}), shifted using {how}"
            asr = None
    if not found or asr is not None:
        if lyrics_text and lyrics_text.strip():
            lines = align(split_lyrics(lyrics_text), asr, dur, start_at)
        else:
            lines = auto_lines(asr)
    lines = [list(x) for x in lines]
    for row in lines:                                  # a screen never stays through music
        cap = min(6.0, max(1.6, len(row[2].split()) * 0.55 + 0.9))
        row[1] = min(row[1], row[0] + cap)
    if shift:                                          # your manual "earlier / later"
        for row in lines:
            row[0] = max(row[0] + shift, 0.05)
            row[1] = min(max(row[1] + shift, row[0] + 0.5), dur)
    elif beats:                                        # otherwise lock starts onto the beat
        for i, row in enumerate(lines):
            b = min(beats, key=lambda x: abs(x - row[0]))
            if abs(b - row[0]) <= SNAP:
                row[0] = b
                row[1] = max(row[1], row[0] + 0.6)
                if i and lines[i - 1][1] > row[0] - 0.03:
                    lines[i - 1][1] = max(row[0] - 0.03, lines[i - 1][0] + 0.3)
    return sanitize([tuple(x) for x in lines], dur)


# ---------------- Cuts ----------------
def analyze_song(song):
    """Beats, tempo and loudness over time (librosa). Empty values if librosa is missing."""
    info = {"beats": [], "tempo": 0.0, "e_t": [], "e_v": []}
    try:
        import librosa
        import numpy as np
    except ImportError:
        return info
    wav = WORK_DIR / "beat.wav"
    run(["ffmpeg", "-y", "-i", str(song), "-ac", "1", "-ar", "22050", str(wav)])
    y, sr = librosa.load(str(wav), sr=22050)
    tempo, frames = librosa.beat.beat_track(y=y, sr=sr)
    info["tempo"] = float(np.atleast_1d(tempo)[0])
    info["beats"] = [float(x) for x in librosa.frames_to_time(frames, sr=sr)]
    rms = librosa.feature.rms(y=y, frame_length=2048, hop_length=512)[0]
    k = int(sr / 512 * 1.2)                           # ~1.2 s smoothing
    rms = np.convolve(rms, np.ones(k) / k, mode="same")
    lo, hi = np.percentile(rms, 10), np.percentile(rms, 90)
    e = np.clip((rms - lo) / max(hi - lo, 1e-9), 0, 1)
    info["e_t"] = list(librosa.frames_to_time(range(len(e)), sr=sr, hop_length=512))
    info["e_v"] = [float(x) for x in e]
    return info


def speed_at(info, t):
    """Speed graph: soft parts slow (SPEED_MIN), loud parts fast (SPEED_MAX)."""
    if not info["e_t"]:
        return 1.0
    import numpy as np
    e = float(np.interp(t, info["e_t"], info["e_v"]))
    return SPEED_MIN + (SPEED_MAX - SPEED_MIN) * e


def plan_cuts(dur, lyrics, beats, target=TARGET_SEG):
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
            nxt = next((x for x in cand if x >= t + target), None) or t + target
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


def grade_for(st, bw):
    """CapCut-style numbers. Where you gave two values, the clip decides:
    bright clip -> highlights -13, darker clip -> +10; dark shadows -> +3 else -3;
    warm clip -> temp -10 (cooler), cool clip -> +10 (warmer)."""
    hl = HIGHLIGHTS[0] if st["p95"] > 0.72 else HIGHLIGHTS[1]
    sh = SHADOWS[1] if st["p5"] < 0.12 else SHADOWS[0]
    tp = TEMP[0] if st["br"] < 0.95 else TEMP[1]
    sat = 0 if bw else 1 + SATURATION / 100 + SAT_EXTRA
    eq = f"eq=brightness={BRIGHTNESS * 0.004 + BRIGHT_EXTRA:.3f}:saturation={sat:.2f}"
    if bw:
        eq += f":contrast={BW_CONTRAST}"
    black = FADE * 0.006
    shadow_pt = 0.2 + sh * 0.004 + BRILLIANCE * 0.0025
    high_pt = 0.8 + hl * 0.0035 - BRILLIANCE * 0.001
    curves = f"curves=all='0/{black:.3f} 0.2/{shadow_pt:.3f} 0.8/{high_pt:.3f} 1/1'"
    f = f"{eq},{curves}"
    if not bw:
        t = tp * 0.005
        f += (f",colorbalance=rs={t:.3f}:rm={t:.3f}:rh={t:.3f}:"
              f"bs={-t:.3f}:bm={-t:.3f}:bh={-t:.3f}")
    return f


def ramp_expr(s0, s1, d):
    """setpts expression: speed goes linearly from s0 to s1 over d output seconds."""
    k = (s1 - s0) / d
    t = "((PTS-STARTPTS)*TB)"
    if abs(k) < 1e-3:
        return f"(PTS-STARTPTS)/{s0:.4f}"
    return f"(sqrt({s0:.5f}*{s0:.5f}+2*({k:.6f})*{t})-{s0:.5f})/({k:.6f})/TB"


def render_segments(segs, clips, prog, info, bw):
    segdir = WORK_DIR / "segs"
    shutil.rmtree(segdir, ignore_errors=True)
    segdir.mkdir(parents=True)
    lengths = {c: duration(c) for c in clips}
    stats_file = WORK_DIR / "stats.json"
    cache = json.loads(stats_file.read_text()) if stats_file.exists() else {}
    for c in clips:
        if c.name not in cache:
            cache[c.name] = clip_stats(c)
    stats_file.write_text(json.dumps(cache))
    pool, last, files = [], None, []
    times = [sg["start"] for sg in segs] + [segs[-1]["start"] + segs[-1]["dur"]]
    speeds = [speed_at(info, t) for t in times]
    for i, sg in enumerate(segs):
        if not pool:
            pool = clips[:]
            random.shuffle(pool)
            if pool[0] == last and len(pool) > 1:
                pool[0], pool[1] = pool[1], pool[0]
        c = pool.pop(0)
        last = c
        d = sg["dur"]
        s0, s1 = speeds[i], speeds[i + 1]
        need = d * (s0 + s1) / 2                       # seconds of source we will use
        L = lengths[c]
        off = random.uniform(0, L - need - 0.1) if L > need + 0.3 else 0
        vf = [f"setpts={ramp_expr(s0, s1, d)}", "fps=30", grade_for(cache[c.name], bw)]
        if sg["fade_in"]:
            vf.append(f"fade=t=in:st=0:d={DIP}")
        if sg["fade_out"]:
            vf.append(f"fade=t=out:st={max(d - DIP, 0):.3f}:d={DIP}")
        out = segdir / f"s{i:04}.mp4"
        run(["ffmpeg", "-y", "-stream_loop", "-1", "-ss", f"{off:.3f}", "-i", str(c),
             "-t", f"{d:.3f}", "-an", "-vf", ",".join(vf),
             "-c:v", "libx264", "-crf", "14", "-preset", "veryfast",
             "-pix_fmt", "yuv420p", "-r", "30", str(out)])
        files.append(out)
        prog.update(30 + 40 * (i + 1) / len(segs),
                    f"✂️ Cutting clips to the music ({i + 1}/{len(segs)})")
    (WORK_DIR / "list.txt").write_text(
        "".join(f"file '{f.resolve().as_posix()}'\n" for f in files), encoding="utf-8")


# ---------------- Colour ----------------



# ---------------- Final render with live progress ----------------
def final_render(vf, af, song, dur, out, prog, vb=12000, hq=False, lo=70, hi=95):
    """hq=True -> very high quality, no size limit. Otherwise limited to vb kbit/s."""
    rate = ["-crf", "14", "-preset", "medium"] if hq else \
           ["-crf", "16", "-maxrate", f"{vb}k", "-bufsize", f"{2 * vb}k", "-preset", "slow"]
    cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt",
           "-i", str(song.resolve()), "-map", "0:v", "-map", "1:a",
           "-vf", vf, "-af", af, "-t", f"{dur:.2f}",
           "-c:v", "libx264", *rate, "-profile:v", "high", "-x264-params", "aq-mode=3",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
           "-movflags", "+faststart", "-progress", "pipe:1", "-nostats",
           str(out.resolve())]
    _run_progress(cmd, dur, prog, lo, hi)


def _run_progress(cmd, dur, prog, lo, hi):
    errf = open(WORK_DIR / "ffmpeg_err.txt", "w")
    p = subprocess.Popen(cmd, cwd=WORK_DIR, stdout=subprocess.PIPE, stderr=errf, text=True)
    for line in p.stdout:
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                sec = int(line.split("=")[1]) / 1_000_000
                prog.update(lo + (hi - lo) * min(sec / dur, 1), "🎨 Colour grading & final render")
            except ValueError:
                pass
    p.wait()
    errf.close()
    if p.returncode:
        raise RuntimeError((WORK_DIR / "ffmpeg_err.txt").read_text()[-400:])


def shrink_for_telegram(src, dur, out, vb, prog):
    """Second, smaller copy of the HQ video that fits Telegram's 50 MB bot limit."""
    cmd = ["ffmpeg", "-y", "-i", str(src.resolve()), "-c:v", "libx264", "-crf", "17",
           "-maxrate", f"{vb}k", "-bufsize", f"{2 * vb}k", "-preset", "slow",
           "-profile:v", "high", "-x264-params", "aq-mode=3", "-pix_fmt", "yuv420p",
           "-c:a", "copy", "-movflags", "+faststart", "-progress", "pipe:1", "-nostats",
           str(out.resolve())]
    _run_progress(cmd, dur, prog, 93, 96)


def family_of(path):
    """Font family name as FFmpeg/libass will see it."""
    try:
        r = subprocess.run(["fc-scan", "--format", "%{family[0]}", str(path)],
                           capture_output=True, text=True, timeout=20)
        if r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    try:
        from PIL import ImageFont
        return ImageFont.truetype(str(path), 20).getname()[0]
    except Exception:
        return Path(path).stem


def prepare_fonts():
    """Collect your .ttf/.otf files (from fonts/ or the repo root) for the lyrics."""
    dest = WORK_DIR / "fonts"
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    n = 0
    for folder in (FONTS_DIR, Path(".")):
        if folder.exists():
            for f in folder.iterdir():
                if f.is_file() and f.suffix.lower() in (".ttf", ".otf"):
                    shutil.copy(f, dest / f.name)
                    n += 1
    return dest if n else None


def make_video(song, bw=False, lyrics_text=None, prog=NOPROG, font_file=None, shift=0.0,
               size_px=FONT_SIZE_PX, shape="916", lyric_start=None, track=None, exact=False):
    W, H = SHAPES.get(shape, SHAPES["916"])
    for d in (OUT_DIR, WORK_DIR):
        d.mkdir(exist_ok=True)
    prog.update(2, "🚀 Starting up")
    dur = duration(song)

    prog.update(5, "🎞️ Preparing your clips")
    clips = normalized_clips(W, H)

    prog.update(12, "🎧 Listening to your song")
    info = analyze_song(song)
    target = TARGET_SEG
    if info["tempo"] > 40:                              # faster song -> quicker cuts
        target = min(3.6, max(1.6, 4 * 60 / info["tempo"]))

    prog.update(18, "✍️ Syncing the lyrics")
    lyrics = get_lyrics(song, dur, lyrics_text, () if exact else info["beats"], shift,
                        lyric_start, track)

    prog.update(28, "🧠 Planning the cuts")
    segs = plan_cuts(dur, lyrics, info["beats"], target)
    print(f"{len(segs)} cuts, {len(lyrics)} lyric screens, tempo {info['tempo']:.0f}")
    render_segments(segs, clips, prog, info, bw)

    vb = int(max(1200, min(16000, (SIZE_BUDGET_MB * 8e6 / dur - 192e3) / 1000)))
    capped = vb < 8000                                   # long song: Telegram size limit bites
    vf = "hqdn3d=0:0:3:3,vignette=angle=PI/12"           # calm compression noise, soft corners
    if not capped:
        vf += ",unsharp=3:3:0.3"                         # gentle sharpening
    if lyrics:
        bengali = bool(re.search(r"[\u0980-\u09FF]", " ".join(l[2] for l in lyrics)))
        fdir = prepare_fonts()
        font, font_path = FONT_EN, None
        if font_file and fdir and (fdir / font_file).exists():
            font_path = fdir / font_file
            font = family_of(font_path)
        if bengali:
            font, font_path = FONT_BN, None
        size = round(size_px * 288 / H, 1)

        def fit(text):                                   # long line -> smaller, never wraps
            if not font_path:
                return None
            try:
                from PIL import ImageFont
                w = ImageFont.truetype(str(font_path), int(size_px)).getlength(text)
            except Exception:
                return None
            return round(size * TEXT_MAX_W / w, 1) if w > TEXT_MAX_W else None

        write_srt(lyrics, WORK_DIR / "lyrics.srt", fit)
        style = (f"FontName={font},FontSize={size},Bold=0,"
                 f"PrimaryColour=&H00FFFFFF&,OutlineColour=&H00000000&,"
                 f"BackColour=&HFF000000&,BorderStyle=1,Outline=0,Shadow=0,"
                 f"Alignment=10,MarginL=40,MarginR=40,MarginV={LYRIC_MARGIN_V}")
        fd = f":fontsdir={fdir.resolve().as_posix()}" if fdir else ""
        vf += f",subtitles=lyrics.srt:original_size={W}x{H}{fd}:force_style='{style}'"
    vf += (f",fade=t=in:st=0:d={FADE_IN},"
           f"fade=t=out:st={max(dur - FADE_OUT, 0):.2f}:d={FADE_OUT}")
    af = (f"loudnorm=I=-14:TP=-1.5:LRA=11,afade=t=in:st=0:d={FADE_IN},"
          f"afade=t=out:st={max(dur - FADE_OUT, 0):.2f}:d={FADE_OUT}")
    stamp = f"{time.strftime('%Y%m%d_%H%M%S')}_{song.stem}" + ("_sq" if shape == "sq" else "")
    if capped:                                           # best quality first, then a 50 MB copy
        hq = OUT_DIR / f"{stamp}_HQ.mp4"
        final_render(vf, af, song, dur, hq, prog, hq=True, lo=70, hi=93)
        out = OUT_DIR / f"{stamp}.mp4"
        shrink_for_telegram(hq, dur, out, vb, prog)
    else:
        out = OUT_DIR / f"{stamp}.mp4"
        final_render(vf, af, song, dur, out, prog, vb)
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
    """rows of (text, data) or (text, data, style) ; style = primary | success | danger"""
    out = []
    for row in rows:
        r = []
        for b in row:
            btn = {"text": b[0], "callback_data": b[1]}
            if len(b) > 2 and b[2]:
                btn["style"] = b[2]
            r.append(btn)
        out.append(r)
    return json.dumps({"inline_keyboard": out})


WELCOME = (
    "✨ <b>Reel Studio</b> ✨\n"
    "<i>Turn any song into a cinematic reel</i>\n\n"
    "━━━━━━━━━━━━━━━\n"
    "🎧  <b>1 · Send a song</b>\n"
    "✍️  <b>2 · Send the lyrics</b>\n"
    "🎨  <b>3 · Pick the look and the shape (9:16 or 1:1)</b>\n"
    "🔤  <b>4 · Pick your lyrics style</b>\n"
    "🎬  <b>5 · Watch it come to life</b>\n"
    "━━━━━━━━━━━━━━━\n\n"
    "💜 <i>Send a song to begin.</i>")

state = {"step": None, "file_id": None, "name": "", "dur": 0, "lyrics": None,
         "style": "normal", "shape": "916", "start": None, "track": None, "timed_text": "", "exact": False, "fonts": [], "font_file": None, "size": SIZE_MED}
last = {}                                  # remembers the last job for "redo" buttons


def reset():
    state.update(step=None, file_id=None, name="", dur=0, lyrics=None,
                 style="normal", shape="916", start=None, track=None, timed_text="", exact=False, fonts=[], font_file=None, size=SIZE_MED)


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
       text="🎨 <b>Choose the look</b>\n<i>Step 4 of 7</i>\n\nHow should this reel feel?",
       reply_markup=kb([[("🌈 Normal · my colours", "style:normal", "primary")],
                        [("🖤 Black & White", "style:bw")]]))



def ensure_pillow():
    try:
        import PIL  # noqa: F401
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "pillow"], check=True)


def list_fonts():
    """Your uploaded .ttf/.otf fonts (fonts/ folder or repo root)."""
    seen, out = set(), []
    for folder in (FONTS_DIR, Path(".")):
        if folder.exists():
            for f in sorted(folder.iterdir()):
                if (f.is_file() and f.suffix.lower() in (".ttf", ".otf")
                        and f.name not in seen):
                    seen.add(f.name)
                    out.append(f)
    return out


def font_preview(fonts, sample):
    """One picture: every font written with your own first lyric, numbered."""
    ensure_pillow()
    from PIL import Image, ImageDraw, ImageFont
    cols, cw, ch = 2, 540, 170
    rows = -(-len(fonts) // cols)
    img = Image.new("RGB", (cw * cols, ch * rows), (22, 22, 26))
    d = ImageDraw.Draw(img)
    try:
        small = ImageFont.load_default(size=26)
    except TypeError:
        small = ImageFont.load_default()
    for i, f in enumerate(fonts):
        x0, y0 = (i % cols) * cw, (i // cols) * ch
        d.rectangle([x0 + 6, y0 + 6, x0 + cw - 6, y0 + ch - 6], outline=(70, 70, 78), width=2)
        size = 64
        while True:
            try:
                ft = ImageFont.truetype(str(f), size)
            except Exception:
                ft = small
                break
            if d.textlength(sample, font=ft) <= cw - 70 or size <= 22:
                break
            size -= 2
        d.text((x0 + cw / 2 + 12, y0 + ch / 2), sample, font=ft, fill=(255, 255, 255),
               anchor="mm")
        d.ellipse([x0 + 16, y0 + 16, x0 + 54, y0 + 54], fill=(255, 255, 255))
        d.text((x0 + 35, y0 + 35), str(i + 1), font=small, fill=(20, 20, 20), anchor="mm")
    out = WORK_DIR / "fonts_preview.png"
    WORK_DIR.mkdir(exist_ok=True)
    img.save(out)
    return out


DOTS = ["🟣", "🔵", "🟢", "🟡", "🟠", "🔴", "🟤", "⚪"]


def parse_time(text):
    """'0:12' or '12' or '1:05.5' -> seconds, else None."""
    t = text.strip().replace(",", ".")
    m = re.fullmatch(r"(\d+):(\d{1,2}(?:\.\d+)?)", t)
    if m:
        return int(m.group(1)) * 60 + float(m.group(2))
    try:
        v = float(t)
        return v if 0 <= v < 3600 else None
    except ValueError:
        return None


def ask_start():
    state["step"] = "start"
    tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
       text="⏱ <b>Lyrics timing</b>\n<i>Step 3 of 7</i>\n\n"
            + (f"🎼 I will look up exact timing for: <b>{esc(state['track'])}</b>\n\n"
               if state.get("track") else "") +
            "Best result: tap <b>Find exact timing</b> and give me the song name. "
            "Or send the time the first lyric is sung, like <code>0:12</code> or <code>12</code>.",
       reply_markup=kb([[("✅ Use exact timing, continue" if state.get("track")
                          else "🔎 Find exact timing", "start:find", "success")],
                        [("🧾 Preview & fix timing (100%)", "start:preview", "primary")],
                        [("🤖 Auto-detect", "start:auto")],
                        [("▶️ Singing starts right away", "start:0")]]))


def start_preview():
    """Ask the job for the timing as text; the bot then waits for the fixed list."""
    import requests
    prog = Progress(CHAT_ID, title="Checking the timing")
    prog.update(0, "☕ Waking up the editing room", force=True)
    repo, token = os.getenv("GH_REPO", ""), os.getenv("GH_TOKEN", "")
    wf = os.getenv("GH_WORKFLOW", "daily.yml")
    try:
        r = requests.post(
            f"https://api.github.com/repos/{repo}/actions/workflows/{wf}/dispatches",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            json={"ref": "main", "inputs": {
                "file_id": state["file_id"], "lyrics": state["lyrics"] or "",
                "style": "preview@916|||0|56|" + ("" if state.get("start") is None else str(state["start"]))
                         + "|" + (state.get("track") or ""),
                "mid": str(prog.mid or "")}},
            timeout=30)
        ok, err = r.status_code == 204, r.text[:200]
    except Exception as e:
        ok, err = False, str(e)
    if not ok:
        tg("sendMessage", chat_id=CHAT_ID, text=f"❌ I could not start the timing check.\n{err}")
        return
    state["step"] = "timed_wait"
    state["timed_text"] = ""


def ask_shape():
    state["step"] = "shape"
    tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
       text="📐 <b>Choose the shape</b>\n<i>Step 5 of 7</i>\n\nWhere will you post it?",
       reply_markup=kb([[("📱 9:16 · Reels & Shorts", "shape:916", "primary")],
                        [("⬛ 1:1 · Square", "shape:sq")]]))


def style_for_job():
    return state["style"] + ("@sq" if state.get("shape") == "sq" else "")


def ask_font(fonts):
    state["step"] = "font"
    state["fonts"] = [f.name for f in fonts]
    sample = "Made it out alive"
    if state["lyrics"]:
        chunks = split_lyrics(state["lyrics"])
        if chunks:
            sample = " ".join(chunks[0])
    path = font_preview(fonts, sample)
    rows, row = [], []
    for i in range(len(fonts)):
        row.append((f"{DOTS[i % len(DOTS)]} {i + 1}", f"font:{i}", "primary" if i % 2 == 0 else None))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    with open(path, "rb") as fh:
        tg("sendPhoto", files={"photo": fh}, chat_id=CHAT_ID, parse_mode="HTML",
           caption="🔤 <b>Pick your lyrics style</b>\n<i>Step 6 of 7</i>\n\nTap the number of the style you like.",
           reply_markup=kb(rows))


def ask_size(font_file=None):
    state["font_file"] = font_file
    state["step"] = "size"
    tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
       text="🔠 <b>Text size</b>\n<i>Step 7 of 7</i>\n\nHow big should the lyrics be?",
       reply_markup=kb([[("🔡 Small", f"size:{SIZE_SMALL}"),
                         ("✨ Medium", f"size:{SIZE_MED}", "primary"),
                         ("🔠 Large", f"size:{SIZE_LARGE}")]]))


def start_editing(file_id, lyrics, style, font_file=None, shift=0.0, size=SIZE_MED, start=None,
                  track=None, exact=False):
    """Light bot -> asks GitHub Actions to do the heavy editing."""
    import requests
    prog = Progress(CHAT_ID)
    prog.update(0, "☕ Waking up the editing room", force=True)
    repo, token = os.getenv("GH_REPO", ""), os.getenv("GH_TOKEN", "")
    wf = os.getenv("GH_WORKFLOW", "daily.yml")
    try:
        r = requests.post(
            f"https://api.github.com/repos/{repo}/actions/workflows/{wf}/dispatches",
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/vnd.github+json"},
            json={"ref": "main", "inputs": {
                "file_id": file_id, "lyrics": lyrics or "",
                "style": f"{style}|{font_file or ''}|{shift}|{size}|"
                         f"{'' if start is None else start}|{track or ''}|{'x' if exact else ''}",
                "mid": str(prog.mid or "")}},
            timeout=30)
        ok = r.status_code == 204
        err = r.text[:200]
    except Exception as e:
        ok, err = False, str(e)
    if not ok:
        tg("sendMessage", chat_id=CHAT_ID,
           text=f"❌ I could not start the editing job.\n{err}")
    last.update(file_id=file_id, lyrics=lyrics, style=style, font=font_file, shift=shift, size=size,
                start=start, track=track, exact=exact)
    reset()


def fmt_stamp(t):
    return f"[{int(t // 60):02d}:{t % 60:04.1f}]"


def make_preview(song, lines, dur):
    """Small black video: the song + the lyrics at the planned times + a running clock.
    Returns (path, "") or (None, reason)."""
    err = ""
    try:
        write_srt(lines, WORK_DIR / "lyrics_prev.srt", None)
        size = round(FONT_SIZE_PX * 288 / 1920, 1)
        sub = (f"subtitles=lyrics_prev.srt:original_size=360x640:force_style='FontName=DejaVu Serif,"
               f"FontSize={size},Bold=1,PrimaryColour=&H00FFFFFF&,BorderStyle=1,Outline=0,"
               "Shadow=0,Alignment=10,MarginL=20,MarginR=20'")
        clock = ("drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf:"
                 "text='%{pts\\:hms}':x=(w-text_w)/2:y=h-70:fontsize=28:fontcolor=white@0.8")
        OUT_DIR.mkdir(exist_ok=True)
        out = OUT_DIR / "timing_preview.mp4"
        for vf in (f"{clock},{sub}", sub, None):          # clock+lyrics, lyrics only, sound only
            cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i", f"color=c=black:s=360x640:r=15:d={dur:.2f}",
                   "-i", str(song.resolve())]
            if vf:
                cmd += ["-vf", vf]
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "32", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "96k", "-shortest", "-movflags", "+faststart",
                    str(out.resolve())]
            try:
                run(cmd, cwd=WORK_DIR)
                return out, ""
            except RuntimeError as e:
                err = str(e)[-160:].replace("\n", " ")
                print("preview try failed:", err)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"[:160]
        print("preview failed:", err)
    return None, err


def run_preview(file_id, lyrics, start, track, mid):
    """Fast job: work out the timing and send it as text you can fix and paste back."""
    prog = Progress(CHAT_ID, title="Checking the timing", mid=int(mid) if mid.isdigit() else None)
    try:
        prog.update(5, "⬇️ Downloading your song", force=True)
        song = download_file(file_id)
        WORK_DIR.mkdir(exist_ok=True)
        dur = duration(song)
        prog.update(20, "✍️ Syncing the lyrics", force=True)
        lines = get_lyrics(song, dur, lyrics, (), 0.0, start, track)
        out = []
        for i, (st, en, tx) in enumerate(lines):
            out.append(f"{fmt_stamp(st)} {tx}")
            nxt = lines[i + 1][0] if i + 1 < len(lines) else None
            if nxt is None or nxt - en > 0.6:         # music only after this screen
                out.append(fmt_stamp(en))
        prog.update(70, "🎞️ Making a quick preview", force=True)
        preview, perr = make_preview(song, lines, dur)
        prog.update(100, "Timing ready ✅", force=True)
        if preview:
            cap = ("▶️ <b>Watch and listen</b>\nDo the words match the singing? "
                   "The time at the bottom is the video time.")
            with open(preview, "rb") as fh:
                ok = tg("sendVideo", files={"video": fh}, chat_id=CHAT_ID, parse_mode="HTML",
                        caption=cap).get("ok")
            if not ok:
                with open(preview, "rb") as fh:
                    tg("sendDocument", files={"document": fh}, chat_id=CHAT_ID,
                       parse_mode="HTML", caption=cap)
        else:
            tg("sendMessage", chat_id=CHAT_ID,
               text=f"⚠️ I could not make the preview video ({perr}). The timing list below is still right.")
        tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
           text=f"🧾 <b>Timing preview</b>\n<i>Source: {esc(NOTE['timing'])}</i>\n\n"
                "1️⃣  Play the video above and listen\n"
                "2️⃣  Wrong time? Tap a box below to copy it, fix the numbers (mm:ss.s)\n"
                "3️⃣  Paste it back to me, then tap <b>Done</b>\n\n"
                "A line with only a time hides the text there (for music-only parts).")
        block, size, failed = [], 0, False
        for ln in out + [None]:
            if ln is None or size + len(ln) > 3300:
                if block:
                    ok = tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
                            text="<pre>" + esc("\n".join(block)) + "</pre>").get("ok")
                    failed = failed or not ok
                block, size = [], 0
            if ln is not None:
                block.append(ln)
                size += len(ln) + 1
        if failed:                                        # send the list as a file instead
            (WORK_DIR / "timing.txt").write_text("\n".join(out), encoding="utf-8")
            with open(WORK_DIR / "timing.txt", "rb") as fh:
                tg("sendDocument", files={"document": fh}, chat_id=CHAT_ID,
                   caption="📄 Timing list (open, copy, fix, paste back)")
        tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
           text="✅ <b>Timing perfect?</b> Tap below.\n"
                "❌ <b>Something is off?</b> Copy the list above, fix the times, paste it back.",
           reply_markup=kb([[("✅ Perfect, make my video", "timed:ok", "success")]]))
    except Exception as e:
        tg("sendMessage", chat_id=CHAT_ID, text=f"❌ Something went wrong:\n{e}")
        sys.exit(1)


def small_copy(path, dur, prog):
    """A second copy under 19 MB, so the YouTube bot (limit 20 MB) can download it."""
    if path.stat().st_size <= 19_000_000:
        return None
    try:
        prog.update(98, "📦 Making a small copy for YouTube", force=True)
        vb = int(max(1000, (19_000_000 * 8 / max(dur, 1) - 160_000) / 1000 * 0.93))
        out = path.with_name(path.stem + "_yt.mp4")
        run(["ffmpeg", "-y", "-i", str(path), "-c:v", "libx264", "-preset", "medium",
             "-b:v", f"{vb}k", "-maxrate", f"{int(vb * 1.15)}k", "-bufsize", f"{vb * 2}k",
             "-profile:v", "high", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
             "-movflags", "+faststart", str(out)])
        return out if out.stat().st_size <= 20_000_000 else None
    except Exception as e:
        print("small copy failed:", e)
        return None


def run_job():
    """Runs inside GitHub Actions."""
    file_id = os.environ["INPUT_FILE_ID"]
    lyrics = os.environ.get("INPUT_LYRICS", "").strip() or None
    parts = (os.environ.get("INPUT_STYLE", "normal") + "||||||").split("|")
    look, _, shp = parts[0].partition("@")
    if look == "preview":
        try:
            ls = float(parts[4])
        except ValueError:
            ls = None
        run_preview(file_id, lyrics, ls, parts[5].strip() or None, os.environ.get("INPUT_MID", ""))
        return
    bw = look == "bw"
    shape = "sq" if shp == "sq" else "916"
    font_file = parts[1] or None
    try:
        shift = float(parts[2])
    except ValueError:
        shift = 0.0
    try:
        size_px = int(float(parts[3]))
    except ValueError:
        size_px = SIZE_MED
    try:
        lyric_start = float(parts[4])
    except ValueError:
        lyric_start = None
    track = parts[5].strip() or None
    mid = os.environ.get("INPUT_MID", "")
    prog = Progress(CHAT_ID, mid=int(mid) if mid.isdigit() else None)
    try:
        prog.update(1, "⬇️ Downloading your song", force=True)
        song = download_file(file_id)
        out = make_video(song, bw, lyrics, prog, font_file, shift, size_px, shape, lyric_start, track,
                         parts[6] == "x")
        prog.update(97, "📤 Sending your video", force=True)
        send_video(out)
        small = small_copy(out, duration(out), prog)
        if small:
            with open(small, "rb") as fh:
                tg("sendVideo", files={"video": fh}, chat_id=CHAT_ID, parse_mode="HTML",
                   supports_streaming="true",
                   caption="📤 <b>For the YouTube bot</b> (under 20 MB). Forward this one to it.")
        prog.update(100, "Done! Enjoy your reel 🎉", force=True)
        run_id, repo = os.environ.get("GITHUB_RUN_ID"), os.environ.get("GITHUB_REPOSITORY")
        if run_id and repo and list(OUT_DIR.glob("*_HQ.mp4")):
            tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
               text="📦 <b>Full-quality file</b> (no size limit)\n"
                    f"https://github.com/{repo}/actions/runs/{run_id}\n"
                    "<i>Open it, scroll to Artifacts and download. Ready in about a minute.</i>")
        tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
           text=f"🕒 Lyrics timing: <i>{NOTE['timing']}</i>\n\n"
                "💬 <b>How does it look?</b>\n<i>Lyrics a little early or late? Nudge them, "
                "or get a fresh version with new cuts.</i>",
           reply_markup=kb([[("⏪ Lyrics earlier", "redo:-0.4"),
                             ("Lyrics later ⏩", "redo:0.4")],
                            [("⏪⏪ 2s earlier", "redo:-2"), ("2s later ⏩⏩", "redo:2")],
                            [("🔡 Text smaller", "redo:size:-6"),
                             ("Text bigger 🔠", "redo:size:6")],
                            [("🔁 New cuts", "redo:new", "success")]]))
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
        elif d == "start:preview" and state["step"] == "start":
            start_preview()
        elif d == "timed:ok" and state["step"] == "timed_wait":
            state["exact"] = True                       # use exactly what the preview showed
            ask_style()
        elif d == "timed:done" and state["step"] == "timed_wait":
            if not state.get("timed_text"):
                tg("sendMessage", chat_id=CHAT_ID, text="Paste the timing list first 🙂")
                return
            state["lyrics"] = state["timed_text"]
            ask_style()
        elif d.startswith("start:") and state["step"] == "start":
            if d == "start:find" and not state.get("track"):
                state["step"] = "track"
                tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
                   text="🎼 Send the <b>song name and artist</b>, like <code>Attention - Charlie Puth</code>")
                return
            if d != "start:find":
                state["start"] = None if d == "start:auto" else 0.0
            ask_style()
        elif d.startswith("style:") and state["step"] == "style":
            state["style"] = "bw" if d == "style:bw" else "normal"
            ask_shape()
        elif d.startswith("shape:") and state["step"] == "shape":
            state["shape"] = "sq" if d == "shape:sq" else "916"
            fonts = list_fonts()
            bengali = bool(re.search(r"[\u0980-\u09FF]", state["lyrics"] or ""))
            if len(fonts) >= 2 and not bengali:
                ask_font(fonts)
            else:
                ask_size(fonts[0].name if len(fonts) == 1 and not bengali else None)
        elif d.startswith("font:") and state["step"] == "font":
            i = int(d.split(":")[1])
            if 0 <= i < len(state["fonts"]):
                ask_size(state["fonts"][i])
        elif d.startswith("size:") and state["step"] == "size":
            state["step"] = "working"
            start_editing(state["file_id"], state["lyrics"], style_for_job(),
                          state["font_file"], 0.0, int(d.split(":")[1]), state["start"],
                          state["track"], state.get("exact", False))
        elif d.startswith("redo:"):
            if not last:
                tg("sendMessage", chat_id=CHAT_ID,
                   text="I do not remember that song any more. Please send it again 🎵")
                return
            shift, size = last["shift"], last.get("size", SIZE_MED)
            if d.startswith("redo:size:"):
                size = max(30, min(100, size + int(d.split(":")[2])))
            elif d != "redo:new":
                shift = round(shift + float(d.split(":")[1]), 2)
            start_editing(last["file_id"], last["lyrics"], last["style"], last["font"],
                          shift, size, last.get("start"), last.get("track"),
                          last.get("exact", False))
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
        tags = msg.get("audio") or {}
        if tags.get("title"):                           # the song's own tags: use for exact timing
            state["track"] = f"{tags.get('performer', '')} {tags['title']}".replace("|", " ").strip()
        length = f" ({info[2]}s)" if info[2] else ""
        tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
           text=f"🎧 <b>Song locked in!</b>{length}\n<i>Step 1 of 7</i>\n\n"
                "✍️ Now send me the <b>lyrics</b> as one message, one line per row.\n\n"
                "<i>No lyrics? Tap below and I will listen and write them myself.</i>",
           reply_markup=kb([[("✨ Auto-detect the lyrics", "skip")]]))
        return
    if text and state["step"] == "lyrics":
        state["lyrics"] = text
        if has_stamps(text):                            # exact times given: skip all guessing
            n = len([1 for _, t in parse_lrc(text) if t])
            tg("sendMessage", chat_id=CHAT_ID,
               text=f"⏱ Exact times found for {n} lines. I will use them as they are.")
            ask_style()
            return
        tg("sendMessage", chat_id=CHAT_ID,
           text=f"💜 Lyrics saved · {len(split_lyrics(text))} screens\n<i>Step 2 of 7</i>", parse_mode="HTML")
        ask_start()
        return
    if text and state["step"] == "timed_wait":
        if not has_stamps(text):
            tg("sendMessage", chat_id=CHAT_ID,
               text="I need the timing list with times like [00:12.4]. Paste the box I sent you 🙂")
            return
        state["timed_text"] = (state.get("timed_text", "") + "\n" + text).strip()
        n = len([1 for _, t in parse_lrc(state["timed_text"]) if t])
        tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
           text=f"✅ Got {n} lines with times.\nPaste more parts if I sent several boxes, then tap Done.",
           reply_markup=kb([[("✅ Done, continue", "timed:done", "success")]]))
        return
    if text and state["step"] == "track":
        state["track"] = text.replace("|", " ").strip()[:120]
        ask_start()
        return
    if text and state["step"] == "start":
        t = parse_time(text)
        if t is None:
            tg("sendMessage", chat_id=CHAT_ID, text="Please send a time like 0:12 or 12 🙂")
            return
        state["start"] = t
        tg("sendMessage", chat_id=CHAT_ID, text=f"⏱ Got it, singing starts at {t:g}s")
        ask_style()
        return
    tg("sendMessage", chat_id=CHAT_ID, text="🎵 Send me a song to begin.")


def bot_loop():
    if not TOKEN or not CHAT_ID:
        sys.exit("Set TG_TOKEN and TG_CHAT first.")
    start_keepalive()
    tg("setMyCommands", commands=json.dumps([
        {"command": "start", "description": "✨ Start Reel Studio"},
        {"command": "cancel", "description": "✖️ Cancel and start over"}]))
    tg("setMyShortDescription", short_description="Turn any song into a cinematic reel ✨")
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
        if os.getenv("YT_BOT_TOKEN"):            # the separate YouTube bot (own token, own chat)
            try:
                import glob, importlib
                names = sorted((f[:-3] for f in glob.glob("yt_bot*.py")
                                if re.match(r"yt_bot(\d*)\.py$", f)),
                               key=lambda n: int(n[6:] or 0))
                yt_bot = importlib.import_module(names[-1])     # newest yt_botN.py
                print("YouTube bot file:", names[-1])
                threading.Thread(target=yt_bot.main, daemon=True).start()
            except Exception as e:                # never let it break the reel bot
                print("YouTube bot not started:", e)
        bot_loop()
    elif "--job" in sys.argv:
        run_job()
    elif "--once" in sys.argv:
        args = [a for a in sys.argv[2:] if not a.startswith("--")]
        lyr = Path(args[1]).read_text(encoding="utf-8") if len(args) > 1 else None
        print(make_video(Path(args[0]), "--bw" in sys.argv, lyr))
    else:
        print(__doc__)
