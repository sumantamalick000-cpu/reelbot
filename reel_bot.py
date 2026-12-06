"""
Daily reel maker.
- Random song from SONGS_DIR (each song used once before repeating)
- Clips from CLIPS_DIR shuffled, HARD CUTS only (no transitions)
- Bold lyrics in the centre (from song.srt if present, else auto via Whisper)
- Sends the result to Telegram (optional)

Setup:
  pip install faster-whisper requests
  install FFmpeg and make sure `ffmpeg` works in the terminal

Run once:   python make_video.py
Telegram:   python make_video.py --bot     (send /video to your bot)
GitHub:     --fetch  (pull new songs sent to the bot), --render (make videos)
"""
import json, os, random, subprocess, sys, shutil, time
from pathlib import Path

# ---------------- SETTINGS ----------------
CLIPS_DIR = Path("clips")
SONGS_DIR = Path("songs")      # nijer / permission newa / copyright-free gan
OUT_DIR = Path("output")
WORK_DIR = Path("work")

FONT_NAME = os.getenv("FONT_NAME", "Georgia")   # Bangla gan hole: "Noto Serif Bengali"
FONT_SIZE_PX = 56              # pixel (1080x1920 reel e)
FONT_SIZE = round(FONT_SIZE_PX * 288 / 1920, 1)   # libass scale (auto)
OUTLINE = 1.2                  # mota outline
SHADOW = 0.8
FONTS_DIR = Path("fonts")     # nijer .ttf font ekhane rakho (optional)
LYRIC_MARGIN_V = 0            # lyrics majhkhane. + dile upore uthbe, - dile niche namabe
LYRIC_FADE_MS = 180           # lyrics er soft fade in/out
MAX_WORDS_PER_LINE = 6        # auto lyrics er line chhoto rakhe
MAX_CHARS_PER_LINE = 34

# ---- Cuts ----
MIN_SEG = 1.2                 # sobcheye chhoto clip (second)
TARGET_SEG = 2.2              # lyrics na thakle / lomba line e prai ei por por cut
MAX_SEG = 4.0                 # er beshi hole beat e ekta cut dey
DIP = 0.14                    # lyric cut e black fade (second)
FADE_IN = 1.0                 # video r suru te fade in
FADE_OUT = 1.5                # video r sheshe fade out

# ---- Clip colour (CapCut style numbers) ----
BRIGHTNESS = -10
BRILLIANCE = 10
SATURATION = 8
FADE = 8
# duto value thakle bot roj ekta random bachbe
HIGHLIGHTS = (-13, 10)
SHADOWS = (-3, 3)
TEMP = (-10, 10)

TELEGRAM_TOKEN = os.getenv("TG_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TG_CHAT", "")
# ------------------------------------------

AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm"}


def run(cmd, cwd=None):
    subprocess.run(cmd, check=True, cwd=cwd,
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True).stdout
    return float(out.strip())


def pick_song():
    songs = sorted(p for p in SONGS_DIR.iterdir() if p.suffix.lower() in AUDIO_EXT)
    if not songs:
        sys.exit("songs folder e kono gan nei.")
    used_file = WORK_DIR / "used.json"
    used = json.loads(used_file.read_text()) if used_file.exists() else []
    fresh = [s for s in songs if s.name not in used]
    if not fresh:
        used, fresh = [], songs
    song = random.choice(fresh)
    used.append(song.name)
    used_file.write_text(json.dumps(used))
    return song


def normalized_clips():
    """Every clip -> 1080x1920, 30fps, no audio. Done once and cached."""
    cache = WORK_DIR / "norm"
    cache.mkdir(parents=True, exist_ok=True)
    result = []
    # clips folder + repo root (jodi clips bhul kore root e upload hoye thake)
    found = list(CLIPS_DIR.iterdir()) if CLIPS_DIR.exists() else []
    found += [p for p in Path(".").iterdir() if p.is_file()]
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
        result.append(out)
    if not result:
        sys.exit("clips folder e kono clip nei.")
    return result


# ---------------- Lyrics ----------------
def srt_time(t):
    t = max(t, 0)
    h, rem = divmod(t, 3600)
    m, sec = divmod(rem, 60)
    return f"{int(h):02}:{int(m):02}:{int(sec):02},{int(round((sec % 1) * 1000)) % 1000:03}"


def parse_srt(path):
    """-> list of (start, end, text)"""
    import re
    out = []
    txt = Path(path).read_text(encoding="utf-8-sig")
    for block in re.split(r"\n\s*\n", txt.strip()):
        m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)", block)
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        st = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        en = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        text = "\n".join(block.splitlines()[block.splitlines().index(
            next(l for l in block.splitlines() if "-->" in l)) + 1:]).strip()
        if text:
            out.append((st, en, text))
    return out


def write_srt(lines, path):
    """Each lyric line fades in/out softly."""
    parts = []
    for i, (st, en, text) in enumerate(lines, 1):
        parts.append(f"{i}\n{srt_time(st)} --> {srt_time(en)}\n"
                     f"{{\\fad({LYRIC_FADE_MS},{LYRIC_FADE_MS})}}{text}\n")
    Path(path).write_text("\n".join(parts), encoding="utf-8")


def whisper_lines(song):
    """Auto lyrics: short reel-style lines with word-level timing."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print("faster-whisper nei, lyrics chara video hobe.")
        return []
    model = WhisperModel("small", compute_type="int8")
    segments, _ = model.transcribe(str(song), vad_filter=True, word_timestamps=True)
    words = []
    for seg in segments:
        for w in (seg.words or []):
            if w.word.strip():
                words.append((w.start, w.end, w.word.strip()))
    lines, cur = [], []
    for w in words:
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
        en = min(max(en, st + 0.8), nxt - 0.03)           # next line er age sesh
        out.append((st, en, " ".join(x[2] for x in ln)))
    return out


def get_lyrics(song):
    """song.srt thakle sheta, nahole Whisper. Returns list of (start, end, text)."""
    manual = song.with_suffix(".srt")
    lines = parse_srt(manual) if manual.exists() else whisper_lines(song)
    if lines:
        write_srt(lines, WORK_DIR / "lyrics.srt")
    return lines


# ---------------- Cut points (lyric line end / beat) ----------------
def detect_beats(song, dur):
    try:
        import librosa
    except ImportError:
        print("librosa nei, beat chara even cut hobe.")
        return []
    wav = WORK_DIR / "beat.wav"
    run(["ffmpeg", "-y", "-i", str(song), "-ac", "1", "-ar", "22050", str(wav)])
    y, sr = librosa.load(str(wav), sr=22050)
    _, frames = librosa.beat.beat_track(y=y, sr=sr)
    return [float(t) for t in librosa.frames_to_time(frames, sr=sr)]


def plan_cuts(dur, lyrics, beats):
    """Returns segments [{start, dur, fade_in, fade_out}].
    Lyric line change = cut + short black dip. Long lines are split on beats (hard cut)."""
    cuts = [(0.0, False)]
    for st, _, _ in lyrics:
        if st > cuts[-1][0] + MIN_SEG and st < dur - MIN_SEG:
            cuts.append((st, True))                         # lyric cut -> black dip
    # fill long gaps (or whole song when no lyrics) with beat / even cuts
    filled = []
    bounds = cuts + [(dur, False)]
    for (a, fa), (b, _) in zip(bounds, bounds[1:]):
        filled.append((a, fa))
        t = a
        while b - t > MAX_SEG:
            cand = [x for x in beats if t + MIN_SEG <= x <= b - MIN_SEG]
            nxt = next((x for x in cand if x >= t + TARGET_SEG), None)
            if nxt is None:
                nxt = t + TARGET_SEG                         # beat nai -> even cut
            if b - nxt < MIN_SEG:
                break
            filled.append((nxt, False))
            t = nxt
    segs = []
    for i, (st, fi) in enumerate(filled):
        en = filled[i + 1][0] if i + 1 < len(filled) else dur
        nxt_fade = filled[i + 1][1] if i + 1 < len(filled) else False
        segs.append({"start": st, "dur": en - st, "fade_in": fi, "fade_out": nxt_fade})
    return segs


def render_segments(segs, clips):
    """One clip per segment, shuffled, no same clip twice in a row."""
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
    lst = WORK_DIR / "list.txt"
    lst.write_text("".join(f"file '{f.resolve().as_posix()}'\n" for f in files),
                   encoding="utf-8")


# ---------------- Colour ----------------
def color_filter():
    """Approximation of CapCut-style adjustments with FFmpeg."""
    hl = random.choice(HIGHLIGHTS)
    sh = random.choice(SHADOWS)
    tp = random.choice(TEMP)
    print(f"Colour: highlights {hl}, shadow {sh}, temp {tp}")
    eq = f"eq=brightness={BRIGHTNESS * 0.004:.3f}:saturation={1 + SATURATION / 100:.2f}"
    black = FADE * 0.005                                # fade = matte lifted blacks
    shadow_pt = 0.2 + sh * 0.004 + BRILLIANCE * 0.0025  # brilliance lifts darks
    high_pt = 0.8 + hl * 0.0035
    curves = f"curves=all='0/{black:.3f} 0.2/{shadow_pt:.3f} 0.8/{high_pt:.3f} 1/1'"
    t = tp * 0.005                                      # + warm, - cool
    cb = (f"colorbalance=rs={t:.3f}:rm={t:.3f}:rh={t:.3f}:"
          f"bs={-t:.3f}:bm={-t:.3f}:bh={-t:.3f}")
    return f"{eq},{curves},{cb}"


def make_video(song=None):
    for d in (OUT_DIR, WORK_DIR):
        d.mkdir(exist_ok=True)
    song = song or pick_song()
    dur = duration(song)
    print("Gan:", song.name, f"({dur:.0f}s)")

    clips = normalized_clips()
    lyrics = get_lyrics(song)
    beats = detect_beats(song, dur)
    segs = plan_cuts(dur, lyrics, beats)
    print(f"{len(segs)} ta cut, {len(lyrics)} ta lyric line")
    render_segments(segs, clips)

    out = OUT_DIR / f"{time.strftime('%Y%m%d_%H%M')}_{song.stem}.mp4"
    vf = color_filter()
    if lyrics:
        style = (f"FontName={FONT_NAME},FontSize={FONT_SIZE},Bold=1,"
                 f"PrimaryColour=&H00FFFFFF&,OutlineColour=&H00000000&,"
                 f"BorderStyle=1,Outline={OUTLINE},Shadow={SHADOW},"
                 f"Alignment=10,MarginL=60,MarginR=60,MarginV={LYRIC_MARGIN_V}")
        fd = f":fontsdir={FONTS_DIR.resolve().as_posix()}" if FONTS_DIR.exists() else ""
        vf += f",subtitles=lyrics.srt:original_size=1080x1920{fd}:force_style='{style}'"
    # video first / last fade
    vf += (f",fade=t=in:st=0:d={FADE_IN},"
           f"fade=t=out:st={max(dur - FADE_OUT, 0):.2f}:d={FADE_OUT}")
    af = (f"loudnorm=I=-14:TP=-1.5:LRA=11,afade=t=in:st=0:d={FADE_IN},"
          f"afade=t=out:st={max(dur - FADE_OUT, 0):.2f}:d={FADE_OUT}")

    # ffmpeg runs inside WORK_DIR so the subtitle path stays simple (Windows safe)
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt",
         "-i", str(song.resolve()), "-map", "0:v", "-map", "1:a",
         "-vf", vf, "-af", af, "-t", f"{dur:.2f}",
         "-c:v", "libx264", "-crf", "23", "-preset", "veryfast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
         "-movflags", "+faststart", str(out.resolve())], cwd=WORK_DIR)
    print("Ready:", out)
    return out


# ---------------- Telegram ----------------
def tg(method, **kw):
    import requests
    return requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}", **kw, timeout=600)


def send(path, chat_id):
    size_mb = path.stat().st_size / 1e6
    if size_mb > 50:
        tg("sendMessage", data={"chat_id": chat_id,
                                "text": f"Video {size_mb:.0f}MB, Telegram limit 50MB. File: {path}"})
        return
    with open(path, "rb") as f:
        tg("sendVideo", data={"chat_id": chat_id, "supports_streaming": True},
           files={"video": f})


def bot_loop():
    offset = None
    print("Bot chalu. Telegram e /video pathao.")
    while True:
        r = tg("getUpdates", data={"timeout": 50, "offset": offset}).json()
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            msg = u.get("message", {})
            if msg.get("text", "").startswith("/video"):
                chat = msg["chat"]["id"]
                tg("sendMessage", data={"chat_id": chat, "text": "Baniye dichhi..."})
                try:
                    send(make_video(), chat)
                except Exception as e:
                    tg("sendMessage", data={"chat_id": chat, "text": f"Error: {e}"})


# ---------------- GitHub Actions mode: song comes from Telegram ----------------
INCOMING = Path("incoming")
AUDIO_MIME_PREFIX = "audio/"


def fetch_new_songs():
    """Download audio files you sent to the bot (only from YOUR chat id)."""
    INCOMING.mkdir(exist_ok=True)
    r = tg("getUpdates", data={"timeout": 0}).json()
    updates = r.get("result", [])
    found = 0
    for u in updates:
        msg = u.get("message", {})
        if str(msg.get("chat", {}).get("id")) != str(TELEGRAM_CHAT_ID):
            continue                                  # ignore strangers
        f = msg.get("audio") or msg.get("voice")
        doc = msg.get("document")
        if not f and doc and doc.get("mime_type", "").startswith(AUDIO_MIME_PREFIX):
            f = doc
        if not f:
            continue
        info = tg("getFile", data={"file_id": f["file_id"]}).json()
        if not info.get("ok"):                        # e.g. file over 20MB
            tg("sendMessage", data={"chat_id": TELEGRAM_CHAT_ID,
                                    "text": "Gan ta download kora gelo na (20MB er niche pathao)."})
            continue
        import requests
        fp = info["result"]["file_path"]
        data = requests.get(
            f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{fp}", timeout=300).content
        ext = Path(fp).suffix or ".mp3"
        (INCOMING / f"song_{u['update_id']}{ext}").write_bytes(data)
        found += 1
    if updates:                                       # confirm, so they are not read again
        tg("getUpdates", data={"offset": updates[-1]["update_id"] + 1, "timeout": 0})
    out = os.getenv("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as fh:
            fh.write(f"found={'true' if found else 'false'}\n")
    print("New songs:", found)


def render_incoming():
    for song in sorted(INCOMING.glob("song_*")):
        tg("sendMessage", data={"chat_id": TELEGRAM_CHAT_ID, "text": "Video baniye dichhi..."})
        send(make_video(song), TELEGRAM_CHAT_ID)
        song.unlink()


if __name__ == "__main__":
    if "--fetch" in sys.argv:
        fetch_new_songs()
    elif "--render" in sys.argv:
        render_incoming()
    elif "--bot" in sys.argv:
        bot_loop()
    else:
        video = make_video()
        if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
            send(video, TELEGRAM_CHAT_ID)
