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
FONT_SIZE = 84                 # pixel (1080x1920 e)
OUTLINE = 5                    # moto outline = strong lyrics
SHADOW = 3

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


def build_concat(clips, target):
    lengths = {c: duration(c) for c in clips}
    order, total = [], 0.0
    last = None
    while total < target:
        batch = clips[:]
        random.shuffle(batch)
        if batch[0] == last and len(batch) > 1:      # same clip pashapashi na
            batch[0], batch[1] = batch[1], batch[0]
        for c in batch:
            order.append(c)
            total += lengths[c]
            last = c
            if total >= target:
                break
    lst = WORK_DIR / "list.txt"
    lst.write_text("".join(f"file '{o.resolve().as_posix()}'\n" for o in order),
                   encoding="utf-8")
    return lst


def srt_time(t):
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02}:{int(m):02}:{int(s):02},{int((s % 1) * 1000):03}"


def make_lyrics(song):
    """Use song.srt if it exists, else auto-transcribe with Whisper."""
    manual = song.with_suffix(".srt")
    target = WORK_DIR / "lyrics.srt"
    if manual.exists():
        shutil.copy(manual, target)
        return True
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print("faster-whisper nei, lyrics chara video hobe.")
        return False
    model = WhisperModel("small", compute_type="int8")
    segments, _ = model.transcribe(str(song), vad_filter=True)
    lines = []
    for i, s in enumerate(segments, 1):
        text = s.text.strip()
        if text:
            lines.append(f"{i}\n{srt_time(s.start)} --> {srt_time(s.end)}\n{text}\n")
    if not lines:
        return False
    target.write_text("\n".join(lines), encoding="utf-8")
    return True


def make_video(song=None):
    for d in (OUT_DIR, WORK_DIR):
        d.mkdir(exist_ok=True)
    song = song or pick_song()
    dur = duration(song)
    print("Gan:", song.name, f"({dur:.0f}s)")

    clips = normalized_clips()
    lst = build_concat(clips, dur)
    has_lyrics = make_lyrics(song)

    out = OUT_DIR / f"{time.strftime('%Y%m%d_%H%M')}_{song.stem}.mp4"
    vf = "null"
    if has_lyrics:
        style = (f"FontName={FONT_NAME},FontSize={FONT_SIZE},Bold=1,"
                 f"PrimaryColour=&H00FFFFFF&,OutlineColour=&H00000000&,"
                 f"BorderStyle=1,Outline={OUTLINE},Shadow={SHADOW},Alignment=5")
        vf = f"subtitles=lyrics.srt:original_size=1080x1920:force_style='{style}'"

    # ffmpeg runs inside WORK_DIR so the subtitle path stays simple (Windows safe)
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt",
         "-i", str(song.resolve()), "-map", "0:v", "-map", "1:a",
         "-vf", vf, "-t", f"{dur:.2f}",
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
