"""
YouTube Studio bot (a SEPARATE Telegram bot, nothing to do with the reel bot).

Send it a finished video -> it watches the video with Gemini (free AI), checks real
YouTube search suggestions, writes title / description / keywords / hashtags,
shows them to you, and posts the video to your YouTube channel.

Env:
  YT_BOT_TOKEN       token of THIS bot (from BotFather)
  TG_CHAT            your own Telegram id (same as the reel bot)
  GEMINI_API_KEY     free key from aistudio.google.com/apikey
  YT_CLIENT_ID, YT_CLIENT_SECRET   Google OAuth client (TVs and Limited Input devices)
  YT_REFRESH_TOKEN   created by /connect (save it in the environment afterwards)
Optional: GEMINI_MODEL, YT_CATEGORY (22 = People & Blogs, 10 = Music), CHANNEL_NOTE
"""
import base64, json, os, re, sys, threading, time
from pathlib import Path

TOKEN = os.getenv("YT_BOT_TOKEN", "")
CHAT_ID = os.getenv("TG_CHAT", "")
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODELS = [m for m in [os.getenv("GEMINI_MODEL", ""), "gemini-3.8-flash",
                             "gemini-3.5-flash-lite", "gemini-flash-latest"] if m]
CHANNEL_NOTE = os.getenv("CHANNEL_NOTE",
    "a channel that posts aesthetic English song lyric edits: cinematic nature and drone "
    "footage cut to music, with the lyrics on screen, mostly YouTube Shorts")
YT_CLIENT_ID = os.getenv("YT_CLIENT_ID", "")
YT_CLIENT_SECRET = os.getenv("YT_CLIENT_SECRET", "")
TG_API_ID = os.getenv("TG_API_ID", "").strip()
TG_API_HASH = os.getenv("TG_API_HASH", "").strip()
tl = {"on": False, "handled": None, "error": ""}                       # big-file helper (Telethon)
YT_CATEGORY = os.getenv("YT_CATEGORY", "22")
YT_SCOPE = ("https://www.googleapis.com/auth/youtube.upload "
            "https://www.googleapis.com/auth/youtube.readonly")

URL_DEVICE = "https://oauth2.googleapis.com/device/code"
URL_TOKEN = "https://oauth2.googleapis.com/token"
URL_UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
URL_CHANNELS = "https://www.googleapis.com/youtube/v3/channels"
URL_GEMINI = "https://generativelanguage.googleapis.com"
URL_SUGGEST = "https://suggestqueries.google.com/complete/search"
YT_CHUNK = 8 * 1024 * 1024                                # multiple of 256 KB
WORK = Path("yt_work")

auth = {"refresh": os.getenv("YT_REFRESH_TOKEN", ""), "connecting": False}
st = {"step": None}                                       # state of the current video


# ---------------- Telegram helpers ----------------
def tg(method, files=None, **data):
    import requests
    try:
        return requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}",
                             data=data, files=files, timeout=600).json()
    except Exception as e:
        print("Telegram error:", e)
        return {}


def kb(rows):
    """rows of (text, data[, style]); data starting with http becomes a link button."""
    out = []
    for row in rows:
        r = []
        for b in row:
            btn = {"text": b[0]}
            if b[1].startswith("http"):
                btn["url"] = b[1]
            else:
                btn["callback_data"] = b[1]
            if len(b) > 2 and b[2]:
                btn["style"] = b[2]                       # primary | success | danger
            r.append(btn)
        out.append(r)
    return json.dumps({"inline_keyboard": out})


def esc(t):
    return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class Progress:
    def __init__(self, title):
        self.title, self.mid, self.last_t, self.last_pct = title, None, 0.0, -1

    def update(self, pct, label, force=False):
        pct = max(0, min(100, int(pct)))
        now = time.time()
        if not force and (pct == self.last_pct or now - self.last_t < 1.5):
            return
        self.last_t, self.last_pct = now, pct
        text = (f"🎬 <b>{self.title}</b>\n\n<code>{'▰' * (pct // 10)}{'▱' * (10 - pct // 10)}</code>"
                f"  <b>{pct}%</b>\n\n<i>{label}</i>")
        if self.mid is None:
            r = tg("sendMessage", chat_id=CHAT_ID, text=text, parse_mode="HTML")
            self.mid = (r.get("result") or {}).get("message_id")
        else:
            tg("editMessageText", chat_id=CHAT_ID, message_id=self.mid, text=text,
               parse_mode="HTML")


WELCOME = (
    "📺 <b>YouTube Studio</b> ✨\n"
    "<i>Send a video. I write everything and post it.</i>\n\n"
    "━━━━━━━━━━━━━━━\n"
    "🎬  <b>1 · Send your finished video</b>\n"
    "🧠  <b>2 · I watch it and write the title, description, keywords and hashtags</b>\n"
    "🌍  <b>3 · You pick Public, Unlisted or Private</b>\n"
    "🚀  <b>4 · It goes straight to your channel</b>\n"
    "━━━━━━━━━━━━━━━\n\n"
    "🔐 <i>First time? Send /connect to link your YouTube channel.</i>")


# ---------------- YouTube: login + upload ----------------
def access_token():
    import requests
    if not auth["refresh"]:
        raise RuntimeError("YouTube is not connected yet. Send /connect first.")
    r = requests.post(URL_TOKEN, data={
        "client_id": YT_CLIENT_ID, "client_secret": YT_CLIENT_SECRET,
        "refresh_token": auth["refresh"], "grant_type": "refresh_token"}, timeout=30).json()
    if "access_token" not in r:
        raise RuntimeError(f"Google refused the login: {r.get('error_description') or r}")
    return r["access_token"]


def clean(text, limit):
    return (text or "").replace("<", "‹").replace(">", "›").strip()[:limit]


def tag_cost(t):
    """How many characters YouTube counts for one tag (multi-word tags get quotes + comma)."""
    return len(t) + (2 if " " in t else 0) + 1


def parse_tags(items, limit=400):
    """Clean keywords so YouTube accepts them: only letters/numbers/spaces, no duplicates,
    at most ~400 characters in total (YouTube's hard limit is 500)."""
    if isinstance(items, str):
        items = re.split(r"[,\n]", items)
    out, seen, total = [], set(), 0
    for t in items or []:
        t = re.sub(r"[^\w\s'\-&]", "", str(t).lstrip("#"), flags=re.U)
        t = re.sub(r"\s+", " ", t).strip()[:60]
        if len(t) < 2 or t.lower() in seen:
            continue
        if total + tag_cost(t) > limit or len(out) >= 30:
            break
        seen.add(t.lower())
        out.append(t)
        total += tag_cost(t)
    return out


def channel_name(token):
    import requests
    try:
        r = requests.get(URL_CHANNELS, params={"part": "snippet", "mine": "true"},
                         headers={"Authorization": f"Bearer {token}"}, timeout=30).json()
        return r["items"][0]["snippet"]["title"]
    except Exception:
        return None


def yt_upload(path, title, description, tags, privacy, progress=lambda f: None):
    """Resumable upload in chunks. Returns the video id."""
    import requests
    token = access_token()
    size = Path(path).stat().st_size
    meta = {"snippet": {"title": clean(title, 100) or "Untitled",
                        "description": clean(description, 4900),
                        "tags": tags, "categoryId": YT_CATEGORY},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}}
    head = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "video/*", "X-Upload-Content-Length": str(size)}
    r = requests.post(f"{URL_UPLOAD}?uploadType=resumable&part=snippet,status",
                      headers=head, json=meta, timeout=60)
    if r.status_code != 200 or "Location" not in r.headers:
        raise RuntimeError(f"YouTube did not accept the upload ({r.status_code}): {r.text[:300]}")
    session = r.headers["Location"]
    pos, fails = 0, 0
    with open(path, "rb") as f:
        while pos < size:
            f.seek(pos)
            chunk = f.read(YT_CHUNK)
            end = pos + len(chunk) - 1
            try:
                r = requests.put(session, data=chunk, timeout=300, headers={
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {pos}-{end}/{size}"})
            except requests.RequestException:
                r = None
            if r is not None and r.status_code in (200, 201):
                progress(1.0)
                return r.json()["id"]
            if r is not None and r.status_code == 308:
                rng = r.headers.get("Range")
                pos = int(rng.split("-")[1]) + 1 if rng else pos + len(chunk)
                fails = 0
                progress(min(pos / size, 0.99))
                continue
            fails += 1
            if fails > 5 or (r is not None and r.status_code < 500 and r.status_code != 408):
                raise RuntimeError(f"Upload failed ({getattr(r, 'status_code', 'network')}): "
                                   f"{(r.text[:300] if r is not None else '')}")
            time.sleep(2 * fails)
            try:
                q = requests.put(session, data=b"", timeout=60, headers={
                    "Content-Length": "0", "Content-Range": f"bytes */{size}"})
                if q.status_code in (200, 201):
                    progress(1.0)
                    return q.json()["id"]
                if q.status_code == 308:
                    pos = int(q.headers["Range"].split("-")[1]) + 1 if q.headers.get("Range") else 0
            except requests.RequestException:
                pass
    raise RuntimeError("Upload ended without a video id.")


def connect():
    """Device-flow login: open google.com/device and type a code."""
    import requests
    if not (YT_CLIENT_ID and YT_CLIENT_SECRET):
        tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
           text="🔐 I need <b>YT_CLIENT_ID</b> and <b>YT_CLIENT_SECRET</b> in the Render "
                "environment first.")
        return
    if auth["connecting"]:
        tg("sendMessage", chat_id=CHAT_ID, text="⏳ Already waiting for you. Use the code above.")
        return
    r = requests.post(URL_DEVICE, data={"client_id": YT_CLIENT_ID, "scope": YT_SCOPE},
                      timeout=30).json()
    if "device_code" not in r:
        tg("sendMessage", chat_id=CHAT_ID, text=f"❌ Google said: {r}")
        return
    auth["connecting"] = True
    url = r.get("verification_url", "https://www.google.com/device")
    tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
       text="🔐 <b>Connect YouTube</b>\n\n1️⃣  Tap the button below\n"
            f"2️⃣  Type this code:  <code>{r['user_code']}</code>\n"
            "3️⃣  Pick your channel account and allow\n\n<i>I will tell you when it works.</i>",
       reply_markup=kb([[("🔓 Open google.com/device", url, "primary")]]))

    def poll():
        interval = float(r.get("interval", 5))
        deadline = time.time() + int(r.get("expires_in", 1800))
        try:
            while time.time() < deadline:
                time.sleep(interval)
                t = requests.post(URL_TOKEN, data={
                    "client_id": YT_CLIENT_ID, "client_secret": YT_CLIENT_SECRET,
                    "device_code": r["device_code"],
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code"},
                    timeout=30).json()
                if "refresh_token" in t:
                    auth["refresh"] = t["refresh_token"]
                    name = channel_name(t["access_token"])
                    tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
                       text="✅ <b>YouTube connected!</b>\n" +
                            (f"Channel: <b>{esc(name)}</b>\n" if name else "") +
                            "\n💾 <b>One last step</b> so it survives restarts: in Render add the "
                            "environment variable <code>YT_REFRESH_TOKEN</code> with this value, "
                            "then <b>delete this message</b>:\n\n"
                            f"<tg-spoiler><code>{t['refresh_token']}</code></tg-spoiler>")
                    return
                err = t.get("error")
                if err == "slow_down":
                    interval += 5
                elif err not in ("authorization_pending", None):
                    tg("sendMessage", chat_id=CHAT_ID, text=f"❌ Connection stopped: {err}")
                    return
            tg("sendMessage", chat_id=CHAT_ID, text="⌛ The code expired. Send /connect again.")
        finally:
            auth["connecting"] = False

    threading.Thread(target=poll, daemon=True).start()


# ---------------- Gemini (free AI) ----------------
def gem_headers():
    return {"x-goog-api-key": GEMINI_KEY}


def gem_upload(path, mime="video/mp4"):
    """Upload the video to Gemini's Files API and wait until it is ready."""
    import requests
    size = Path(path).stat().st_size
    h = dict(gem_headers(), **{"X-Goog-Upload-Protocol": "resumable",
                               "X-Goog-Upload-Command": "start",
                               "X-Goog-Upload-Header-Content-Length": str(size),
                               "X-Goog-Upload-Header-Content-Type": mime,
                               "Content-Type": "application/json"})
    r = requests.post(f"{URL_GEMINI}/upload/v1beta/files", headers=h,
                      json={"file": {"display_name": "reel"}}, timeout=60)
    url = r.headers.get("x-goog-upload-url")
    if not url:
        raise RuntimeError(f"Gemini would not take the video ({r.status_code}): {r.text[:200]}")
    r = requests.post(url, data=Path(path).read_bytes(), timeout=300, headers={
        "Content-Length": str(size), "X-Goog-Upload-Offset": "0",
        "X-Goog-Upload-Command": "upload, finalize"})
    f = r.json().get("file")
    if not f:
        raise RuntimeError(f"Gemini upload failed: {r.text[:200]}")
    for _ in range(60):                                   # video is processed first
        if f.get("state", "ACTIVE") == "ACTIVE":
            return f["uri"], f.get("mimeType", mime)
        if f.get("state") == "FAILED":
            raise RuntimeError("Gemini could not read this video.")
        time.sleep(3)
        f = requests.get(f"{URL_GEMINI}/v1beta/{f['name']}", headers=gem_headers(),
                         timeout=30).json()
    raise RuntimeError("Gemini took too long to process the video.")


def gem_generate(parts, temperature=0.9):
    """Free models in order. Waits and retries when Google is "busy" (503), skips a model
    that is too slow, and gives up politely after about 7 minutes. Returns parsed JSON."""
    import requests
    if not GEMINI_KEY:
        raise RuntimeError("GEMINI_API_KEY is missing in the Render environment.")
    base = {"temperature": temperature, "responseMimeType": "application/json"}
    variants = [dict(base, thinkingConfig={"thinkingLevel": "low"}), base]   # fast first
    deadline = time.time() + 420
    notes = []
    for rnd in range(2):
        if rnd:
            time.sleep(15)
        for model in GEMINI_MODELS:
            for wait in (0, 5, 12):
                if time.time() > deadline:
                    break
                if wait:
                    time.sleep(wait)
                busy = False
                for cfg in variants:
                    try:
                        r = requests.post(f"{URL_GEMINI}/v1beta/models/{model}:generateContent",
                                          headers=gem_headers(), timeout=150,
                                          json={"contents": [{"role": "user", "parts": parts}],
                                                "generationConfig": cfg})
                    except requests.Timeout:
                        notes.append(f"{model}: too slow")
                        busy = None                        # next model
                        break
                    except requests.RequestException as e:
                        notes.append(f"{model}: network error")
                        busy = None
                        break
                    if r.status_code == 200:
                        try:
                            cand = r.json()["candidates"][0]["content"]["parts"]
                            text = "".join(p.get("text", "") for p in cand if not p.get("thought"))
                            text = re.sub(r"^```(?:json)?|```$", "", text.strip(),
                                          flags=re.M).strip()
                            return json.loads(text)
                        except (KeyError, IndexError, ValueError) as e:
                            notes.append(f"{model}: unreadable answer")
                            busy = None
                            break
                    if r.status_code == 400 and cfg is not base:
                        continue                           # that model dislikes the speed option
                    notes.append(f"{model}: {r.status_code}")
                    if r.status_code == 429:
                        raise RuntimeError("Gemini free limit reached for now. "
                                           "Tap Try again in a minute or two.")
                    busy = r.status_code in (500, 502, 503, 504)
                    break
                if not busy:                               # not "busy" -> do not repeat this model
                    break
    short = ", ".join(dict.fromkeys(notes))[:300]
    raise RuntimeError("Gemini is busy or slow right now. Tap Try again in a minute or two.\n"
                       f"({short})")


def suggestions(phrase):
    """What people really type on YouTube (autocomplete)."""
    import requests
    try:
        r = requests.get(URL_SUGGEST, params={"client": "firefox", "ds": "yt", "q": phrase},
                         timeout=10)
        return [x for x in r.json()[1] if isinstance(x, str)][:8]
    except Exception:
        return []


PROMPT_DRAFT = """You are an expert YouTube SEO writer for {note}.
Watch and listen to this video. Notes from the owner (may be empty): "{hint}"
{variety}
Return ONLY JSON with these keys:
- "title": max 70 characters, front-load the strongest search phrase, natural and catchy, no clickbait lies, no ALL CAPS shouting, at most one emoji
- "description": 90-150 words in plain text. The first two lines must hook the viewer and contain the main keywords. Mention the mood and the visuals. Never copy more than one short lyric line (copyright). If the song name and artist are known from the notes, add a line "Song: <name> - <artist>". End with a friendly one-line invitation to subscribe. Do NOT put hashtags inside.
- "hashtags": 5 relevant hashtags with the # sign (no #Shorts, I add it myself)
- "keywords": 12 to 15 search phrases viewers might type (lowercase, no #)
- "search_phrases": 6 short phrases to look up in YouTube autocomplete
Be truthful about what the video really shows and sounds like. English only."""

PROMPT_REFINE = """You are an expert YouTube SEO writer. Here is a draft for a video and real YouTube search
suggestions (what people actually type).
DRAFT: {draft}
SUGGESTIONS: {sugg}
Improve the draft using the suggestions where they truly fit. Return ONLY JSON with the same keys
("title","description","hashtags","keywords"). Title max 70 chars. Keywords: the 15 best, lowercase, no #.
Hashtags: 5 with # (no #Shorts). Keep the description truthful and unchanged in length."""


def write_metadata(path, hint, state, prog, again=False):
    """Watch the video, look up suggestions, return dict(title, description, hashtags, keywords)."""
    if not state.get("gem"):
        prog.update(15, "🎧 Letting Gemini watch your video")
        state["gem"] = gem_upload(path)
    uri, mime = state["gem"]
    prog.update(45, "🧠 Writing the first draft")
    variety = "Take a fresh, different angle from any earlier attempt." if again else ""
    draft = gem_generate([{"fileData": {"mimeType": mime, "fileUri": uri}},
                          {"text": PROMPT_DRAFT.format(note=CHANNEL_NOTE, hint=hint or "",
                                                       variety=variety)}],
                         temperature=1.0 if again else 0.8)
    prog.update(65, "🔎 Checking what people search on YouTube")
    sugg = []
    for ph in (draft.get("search_phrases") or [])[:6]:
        sugg += suggestions(str(ph))
    final = draft
    if sugg:
        try:
            prog.update(80, "✍️ Polishing with real search data")
            final = gem_generate([{"text": PROMPT_REFINE.format(
                draft=json.dumps({k: draft.get(k) for k in
                                  ("title", "description", "hashtags", "keywords")}),
                sugg=json.dumps(sorted(set(sugg))[:40]))}], temperature=0.5)
        except Exception as e:
            print("refine skipped:", e)
            final = draft
    for k in ("title", "description"):
        final[k] = str(final.get(k) or draft.get(k) or "")
    final["hashtags"] = [("#" + str(h).strip().lstrip("#").replace(" ", ""))
                         for h in (final.get("hashtags") or draft.get("hashtags") or [])][:5]
    final["keywords"] = parse_tags(final.get("keywords") or draft.get("keywords"))
    return final


def build_description(meta, is_short):
    tags = list(meta["hashtags"])
    if is_short and not any(t.lower() == "#shorts" for t in tags):
        tags.append("#Shorts")
    return (meta["description"].strip() + "\n\n" + " ".join(tags)).strip()


# ---------------- chat flow ----------------
def preview_text(meta):
    kw = ", ".join(meta["keywords"][:15])
    desc = esc(meta["description"])
    if len(desc) > 1500:
        desc = desc[:1500] + "…"
    return ("📝 <b>Here is what I wrote</b>\n\n"
            f"🎬 <b>Title</b>\n{esc(meta['title'])}\n\n"
            f"📄 <b>Description</b>\n{desc}\n\n"
            f"🏷 {esc(' '.join(meta['hashtags']))}\n\n"
            f"🔑 <b>Keywords</b>\n<i>{esc(kw)}</i>\n\n"
            "🌍 <b>Who can watch?</b>")


def show_preview():
    st["step"] = "preview"
    tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML", text=preview_text(st["meta"]),
       reply_markup=kb([[("🌍 Post Public", "pub:public", "success")],
                        [("🔗 Unlisted", "pub:unlisted"), ("🔒 Private", "pub:private")],
                        [("🔄 Write again", "again", "primary"), ("✏️ Change title", "title")]]))


class TooBig(Exception):
    pass


def download_video(file_id):
    import requests
    info = tg("getFile", file_id=file_id)
    if not info.get("ok"):
        raise TooBig("This video is over 20 MB, and Telegram bots can only download up to 20 MB "
                     "the normal way.\n\nTo send bigger videos (up to 2 GB), add TG_API_ID and "
                     "TG_API_HASH in Render. I can guide you step by step.\n"
                     "For now: send a video under 20 MB.")
    WORK.mkdir(exist_ok=True)
    fp = info["result"]["file_path"]
    dest = WORK / f"video_{int(time.time())}{Path(fp).suffix or '.mp4'}"
    dest.write_bytes(requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{fp}",
                                  timeout=600).content)
    return dest


def run_writing(again=False):
    prog = Progress("Writing your post")
    try:
        prog.update(2, "⬇️ Getting your video", force=True)
        if not st.get("path") or not Path(st["path"]).exists():
            st["path"] = str(download_video(st["vid"]["file_id"]))
        st["meta"] = write_metadata(st["path"], st.get("hint"), st, prog, again)
        prog.update(100, "Ready! ✨", force=True)
        show_preview()
    except TooBig as e:
        st.clear()
        st["step"] = None
        tg("sendMessage", chat_id=CHAT_ID, text=f"📦 {e}")
    except Exception as e:
        st["step"] = "failed"
        tg("sendMessage", chat_id=CHAT_ID, text=f"❌ Something went wrong:\n{e}",
           reply_markup=kb([[("🔄 Try again", "retry", "primary")]]))


def run_post(privacy):
    prog = Progress("Posting to YouTube")
    try:
        vid, meta = st["vid"], st["meta"]
        is_short = vid["height"] > vid["width"] and 0 < vid["dur"] <= 180
        prog.update(5, "☁️ Sending it to YouTube", force=True)
        vid_id = yt_upload(st["path"], meta["title"], build_description(meta, is_short),
                           parse_tags(list(meta["keywords"]) + [h.lstrip("#") for h in meta["hashtags"]]),
                           privacy, lambda f: prog.update(5 + 93 * f, "☁️ Sending it to YouTube"))
        prog.update(100, "Done! 🎉", force=True)
        label = {"public": "🌍 Public", "unlisted": "🔗 Unlisted", "private": "🔒 Private"}[privacy]
        tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
           text=f"✅ <b>Posted to YouTube!</b>\n\n🎬 {esc(clean(meta['title'], 100))}\n{label}\n\n"
                f"https://youtu.be/{vid_id}",
           reply_markup=kb([[("▶️ Watch", f"https://youtu.be/{vid_id}", "primary"),
                             ("🛠 YouTube Studio",
                              f"https://studio.youtube.com/video/{vid_id}/edit")]]))
        Path(st["path"]).unlink(missing_ok=True)
        st.clear()
        st["step"] = None
    except Exception as e:
        st["step"] = "preview"
        tg("sendMessage", chat_id=CHAT_ID, text=f"❌ Upload failed:\n{e}")


def video_info(msg):
    v = msg.get("video")
    doc = msg.get("document")
    if not v and doc and doc.get("mime_type", "").startswith("video/"):
        v = doc
    if not v:
        return None
    return {"file_id": v["file_id"], "width": v.get("width", 0), "height": v.get("height", 0),
            "dur": v.get("duration", 0)}


def begin(vid, caption, path=None):
    """A video is ready (or will be downloaded): start writing the post."""
    st.clear()
    st.update(step="writing", vid=vid, hint=(caption or "").strip())
    if path:
        st["path"] = str(path)
    tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
       text="🎬 <b>Video received!</b>\n<i>Give me a moment to watch it…</i>")
    threading.Thread(target=run_writing, daemon=True).start()


def big_file_helper():
    """Telethon: lets this bot download videos up to 2 GB (the normal Bot API stops at 20 MB)."""
    if not (TG_API_ID and TG_API_HASH):
        tl["error"] = "TG_API_ID or TG_API_HASH is missing in Render"
        return

    def say(text):
        tg("sendMessage", chat_id=CHAT_ID, text=text)

    import asyncio, subprocess
    try:
        api_id = int(TG_API_ID)
    except ValueError:
        tl["error"] = "TG_API_ID must be only numbers (no spaces or letters)"
        say("⚠️ Big video helper is OFF: " + tl["error"])
        return
    try:
        try:
            import telethon  # noqa: F401
        except ImportError:
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "telethon"], check=True)
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "cryptg"], check=False)
        from telethon import TelegramClient, events
        from telethon.sessions import StringSession
    except Exception as e:
        tl["error"] = f"could not install telethon ({str(e)[:120]})"
        print("big file helper not available:", e)
        say("⚠️ Big video helper is OFF: " + tl["error"])
        return

    async def run():
        client = TelegramClient(StringSession(), api_id, TG_API_HASH)
        await client.start(bot_token=TOKEN)

        @client.on(events.NewMessage(incoming=True))
        async def on_msg(event):
            msg = event.message
            if str(event.sender_id) != str(CHAT_ID) or not msg.media:
                return
            doc = msg.video or msg.document
            mime = getattr(doc, "mime_type", "") or ""
            if not doc or not (msg.video or mime.startswith("video/")):
                return
            tl["handled"] = msg.id
            if st.get("step") in ("writing", "posting"):
                tg("sendMessage", chat_id=CHAT_ID, text="⏳ Working on it. Please wait a little.")
                return
            if not auth["refresh"]:
                tg("sendMessage", chat_id=CHAT_ID, text="🔐 YouTube is not connected yet.\n"
                                                        "Send /connect and I will guide you.")
                return
            w = h = dur = 0
            for a in getattr(doc, "attributes", []):
                if hasattr(a, "duration") and hasattr(a, "w"):
                    w, h, dur = a.w, a.h, int(a.duration)
            WORK.mkdir(exist_ok=True)
            tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML",
               text="⬇️ <b>Downloading your video…</b>\n<i>Big files take a little longer.</i>")
            path = await msg.download_media(file=str(WORK / f"video_{int(time.time())}.mp4"))
            begin({"file_id": None, "width": w, "height": h, "dur": dur},
                  msg.message or "", path)

        tl["on"] = True
        tl["error"] = ""
        print("big file helper is on (videos up to 2 GB)")
        say("✅ Big video helper is ON. You can send videos up to 2 GB.")
        await client.run_until_disconnected()

    try:
        asyncio.run(run())
    except Exception as e:
        tl["on"] = False
        tl["error"] = f"{type(e).__name__}: {str(e)[:150]}"
        print("big file helper stopped:", e)
        say("⚠️ Big video helper is OFF: " + tl["error"])


def handle(u):
    cb = u.get("callback_query")
    if cb:
        if str(cb["message"]["chat"]["id"]) != str(CHAT_ID):
            return
        tg("answerCallbackQuery", callback_query_id=cb["id"])
        d = cb["data"]
        if d == "retry" and st.get("step") == "failed":
            st["step"] = "writing"
            threading.Thread(target=run_writing, daemon=True).start()
            return
        if st.get("step") != "preview":
            return
        if d.startswith("pub:"):
            st["step"] = "posting"
            threading.Thread(target=run_post, args=(d.split(":")[1],), daemon=True).start()
        elif d == "again":
            st["step"] = "writing"
            threading.Thread(target=run_writing, args=(True,), daemon=True).start()
        elif d == "title":
            st["step"] = "title"
            tg("sendMessage", chat_id=CHAT_ID, text="✏️ Send me the new title.")
        return
    msg = u.get("message")
    if not msg or str(msg["chat"]["id"]) != str(CHAT_ID):
        return                                            # ignore strangers
    text = (msg.get("text") or "").strip()
    if text.startswith("/start") or text.startswith("/help"):
        tg("sendMessage", chat_id=CHAT_ID, text=WELCOME, parse_mode="HTML")
        return
    if text.startswith("/connect"):
        connect()
        return
    if text.startswith("/status"):
        tg("sendMessage", chat_id=CHAT_ID, parse_mode="HTML", text=(
            f"{'✅' if auth['refresh'] else '❌'} YouTube connected\n"
            f"{'✅' if GEMINI_KEY else '❌'} Gemini key\n"
            f"{'✅' if tl['on'] else '❌'} Big video helper (2 GB)"
            + (f"\n<i>{esc(tl['error'])}</i>" if tl.get("error") else "")))
        return
    if text.startswith("/cancel"):
        if st.get("step") not in ("writing", "posting"):
            st.clear()
            st["step"] = None
        tg("sendMessage", chat_id=CHAT_ID, text="Cancelled. Send me a video anytime 🎬")
        return
    if st.get("step") in ("writing", "posting"):
        tg("sendMessage", chat_id=CHAT_ID, text="⏳ Working on it. Please wait a little.")
        return
    vid = video_info(msg)
    if vid:
        if not auth["refresh"]:
            tg("sendMessage", chat_id=CHAT_ID, text="🔐 YouTube is not connected yet.\n"
                                                    "Send /connect and I will guide you.")
            return
        if tl["on"]:                                       # Telethon takes big videos
            mid = msg.get("message_id")

            def fallback():
                time.sleep(25)
                if tl["handled"] != mid and st.get("step") not in ("writing", "posting"):
                    begin(vid, msg.get("caption"))        # Telethon did not see it: normal way
            threading.Thread(target=fallback, daemon=True).start()
            return
        begin(vid, msg.get("caption"))
        return
    if text and st.get("step") == "title":
        st["meta"]["title"] = text.split("\n")[0].strip()[:100]
        show_preview()
        return
    tg("sendMessage", chat_id=CHAT_ID, text="🎬 Send me a finished video to begin.")


def main():
    if not TOKEN or not CHAT_ID:
        print("YT bot: set YT_BOT_TOKEN and TG_CHAT.")
        return
    tg("setMyCommands", commands=json.dumps([
        {"command": "start", "description": "✨ How it works"},
        {"command": "connect", "description": "🔐 Connect your YouTube channel"},
        {"command": "status", "description": "🩺 Check that everything is on"},
        {"command": "cancel", "description": "✖️ Cancel"}]))
    tg("setMyShortDescription", short_description="Send a video. I write the title, description "
                                                   "and keywords and post it to YouTube ✨")
    threading.Thread(target=big_file_helper, daemon=True).start()
    print("YouTube bot is running.")
    offset = None
    while True:
        r = tg("getUpdates", timeout=50, offset=offset)
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            try:
                handle(u)
            except Exception as e:
                print("yt handler error:", e)
        if not r:
            time.sleep(3)


if __name__ == "__main__":
    main()
