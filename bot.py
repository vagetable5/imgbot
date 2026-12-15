# ছবির বট (আলাদা বট, আলাদা Render সার্ভিস)।
# ১) শুধু অ্যাডমিন বটকে ছবি পাঠালে বট সেটা প্রাইভেট স্টোরেজ চ্যানেলে রাখে এবং ওয়েবসাইটের জন্য ছবির লিংক ফেরত দেয়।
# ২) ওয়েবসাইট ওই লিংক (/img/<মেসেজ আইডি>) খুললে বট চ্যানেল থেকে ছবি এনে ক্যাশ করে দেয়।
# নিরাপত্তা: শুধু ছবি (photo) যায়, অন্য কিছু (ভিডিও/ফাইল) কখনো যায় না।
import os, re, time, asyncio, logging, html, json
import aiohttp
from aiohttp import web
from pyrogram import Client, filters
from pyrogram.handlers import MessageHandler
from pyrogram.errors import FloodWait

logging.basicConfig(level=logging.INFO)

E = os.environ
ADMIN = int(E["ADMIN_ID"])            # শুধু এই আইডির মানুষ ছবি আপলোড করতে পারবে
IMG_CH = int(E["IMG_CHANNEL"])        # স্টোরেজ প্রাইভেট চ্যানেলের আইডি, যেমন -1001234567890
BASE = (E.get("BASE_URL") or E.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
SITE = (E.get("SITE_URL") or "").rstrip("/")            # মূল সাইটের ঠিকানা (শেয়ার প্রিভিউয়ের জন্য)
SB_URL = (E.get("SUPABASE_URL") or "").rstrip("/")
SB_KEY = E.get("SUPABASE_ANON_KEY") or ""               # পাবলিক/পাবলিশেবল কী (গোপন কী নয়)
BACKUP = int(E["BACKUP_CHANNEL"]) if E.get("BACKUP_CHANNEL") else None  # ঐচ্ছিক: ছবির ব্যাকআপ চ্যানেল
WARM = int(E.get("WARM_COUNT", "60"))                     # চালুর পর সাম্প্রতিক কতটা থাম্বনেইল আগে থেকে ক্যাশ করবে (0 = বন্ধ)
WARM_TASK = None
LATEST = 0                                               # স্টোরেজ চ্যানেলের সর্বশেষ মেসেজ আইডি (0 = জানা নেই)
app = None

# ===== IMG PROXY START =====
IMG_DIR = "/tmp/imgc"
IMG_MAX = 250 * 1024 * 1024  # ডিস্ক ক্যাশের সীমা; ছাড়ালে সবচেয়ে পুরনোগুলো মোছে
IMG_SEM = asyncio.Semaphore(3)  # একসাথে ৩টার বেশি ডাউনলোড নয় (Telegram FloodWait ঠেকাতে)
IMG_LOCK = {}
IMG_BAD = {}  # ভুল আইডি ৫ মিনিট মনে রাখি, বারবার Telegram-কে জিজ্ঞেস না করতে


def img_trim():
    try:
        fs = []
        for f in os.listdir(IMG_DIR):
            p = os.path.join(IMG_DIR, f)
            fs.append((os.path.getmtime(p), os.path.getsize(p), p))
        tot = sum(s for _, s, _ in fs)
        for _, s, p in sorted(fs):
            if tot <= IMG_MAX:
                break
            os.remove(p)
            tot -= s
    except Exception as e:
        print("IMG TRIM:", repr(e), flush=True)


async def img_fetch(mid, small):
    """ক্যাশ ফাইলের পাথ ফেরত দেয়; ছবি না থাকলে None।"""
    os.makedirs(IMG_DIR, exist_ok=True)
    path = os.path.join(IMG_DIR, f"{mid}{'s' if small else 'm'}.jpg")
    if os.path.exists(path):
        os.utime(path)
        return path
    t = IMG_BAD.get(mid)
    if t and time.monotonic() - t < 300:
        return None
    key = (mid, small)
    lock = IMG_LOCK.setdefault(key, asyncio.Lock())
    try:
        async with lock:
            if os.path.exists(path):
                return path
            async with IMG_SEM:
                m = await app.get_messages(IMG_CH, mid)
                if not m or m.empty or not m.photo:
                    if len(IMG_BAD) > 5000:
                        IMG_BAD.clear()
                    IMG_BAD[mid] = time.monotonic()
                    return None
                fid = m.photo.file_id
                if small and getattr(m.photo, "thumbs", None):
                    c = [x for x in m.photo.thumbs if x.width >= 320] or list(m.photo.thumbs)
                    fid = min(c, key=lambda x: x.width).file_id
                bio = await app.download_media(fid, in_memory=True)
                tmp = path + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(bytes(bio.getbuffer()))
                os.replace(tmp, path)
            img_trim()
            return path
    finally:
        IMG_LOCK.pop(key, None)


def img_path(mid, small):
    return os.path.join(IMG_DIR, f"{mid}{'s' if small else 'm'}.jpg")


async def warm():
    """রিস্টার্টের পর ক্যাশ খালি থাকে। সাইটের সাম্প্রতিক পোস্টের থাম্বনেইলগুলো ধীরে ধীরে আগেই নামিয়ে রাখে,
    যাতে প্রথম ভিজিটরকে অপেক্ষা করতে না হয়। (বট চ্যানেলের পুরনো মেসেজ তালিকা পড়তে পারে না, তাই ডাটাবেস থেকে আইডি নেয়)"""
    await asyncio.sleep(5)
    if not (SB_URL and SB_KEY):
        print("WARM SKIP: SUPABASE_URL / SUPABASE_ANON_KEY নেই", flush=True)
        return
    try:
        h = {"apikey": SB_KEY}
        if SB_KEY.startswith("eyJ"):
            h["Authorization"] = "Bearer " + SB_KEY
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as sess:
            async with sess.get(f"{SB_URL}/rest/v1/posts?select=thumb&thumb=not.is.null&order=created_at.desc&limit={WARM}", headers=h) as resp:
                rows = await resp.json()
        ids = []
        for r in rows if isinstance(rows, list) else []:
            m = re.search(r"/img/(\d+)", r.get("thumb") or "")
            if m and int(m.group(1)) not in ids:
                ids.append(int(m.group(1)))
        for mid in ids:
            try:
                await img_fetch(mid, True)
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
            except Exception as e:
                print("WARM ERROR:", mid, repr(e), flush=True)
            await asyncio.sleep(0.4)
        print("WARM DONE:", len(ids), flush=True)
    except Exception as e:
        print("WARM ERROR:", repr(e), flush=True)


async def img_route(r):
    try:
        mid = int(r.match_info["mid"])
        if not 0 < mid < 10**9:
            raise ValueError
    except ValueError:
        return web.Response(status=404)
    small = r.query.get("s") == "1"
    if not os.path.exists(img_path(mid, small)):          # ক্যাশে নেই, Telegram-এ যেতে হবে
        if LATEST and mid > LATEST + 50:                  # চ্যানেলে এত বড় আইডিই নেই
            return web.Response(status=404)
    try:
        path = await img_fetch(mid, small)
    except FloodWait as e:
        return web.Response(status=503, headers={"Retry-After": str(e.value)})
    except Exception as e:
        print("IMG ERROR:", repr(e), flush=True)
        return web.Response(status=502)
    if not path:
        return web.Response(status=404)
    return web.FileResponse(path, headers={
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
        "Content-Type": "image/jpeg",
    })
# ===== IMG PROXY END =====


# ===== শেয়ার প্রিভিউ: /p/{id} — WhatsApp/Telegram/Facebook-এ টাইটেল ও ছবি দেখানোর জন্য =====
OGC = {}      # id -> (সময়, সারি)   ৩০ মিনিট মেমোরিতে থাকে, তাই ডাটাবেসে চাপ পড়ে না
OGS = None


def esc(x):
    return html.escape(str(x or ""), quote=True)


async def og_row(pid):
    global OGS
    c = OGC.get(pid)
    if c and time.monotonic() - c[0] < 1800:
        return c[1]
    row = None
    ok = False
    if SB_URL and SB_KEY:
        try:
            h = {"apikey": SB_KEY}
            if SB_KEY.startswith("eyJ"):
                h["Authorization"] = "Bearer " + SB_KEY
            if OGS is None or OGS.closed:
                OGS = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))
            async with OGS.get(f"{SB_URL}/rest/v1/posts?id=eq.{pid}&select=title,descr,thumb,adult", headers=h) as resp:
                d = await resp.json()
            row = d[0] if isinstance(d, list) and d else None
            ok = isinstance(d, list)
        except Exception as e:
            print("OG ERROR:", repr(e), flush=True)
    if len(OGC) > 2000:
        OGC.clear()
    # ব্যর্থ হলে মাত্র ৫ মিনিট মনে রাখে, যাতে দ্রুত আবার চেষ্টা হয়
    OGC[pid] = (time.monotonic() - (0 if ok else 1500), row)
    return row


async def og_route(r):
    try:
        pid = int(r.match_info["pid"])
        if not 0 < pid < 10**9:
            raise ValueError
    except ValueError:
        return web.Response(status=404)
    if not SITE:
        return web.Response(status=404, text="SITE_URL সেট করা নেই")
    row = await og_row(pid) or {}
    dest = f"{SITE}/post.html?v={pid}"
    title = row.get("title") or "Viral Video"
    desc = " ".join((row.get("descr") or "ভিডিও, ফটো ও গল্প — Viral Video").split())[:160]
    img = row.get("thumb") or ""
    if row.get("adult"):  # ১৮+ পোস্টের প্রিভিউতে আসল ছবি/টাইটেল দেখানো হয় না
        title, desc, img = "🔞 ১৮+ কনটেন্ট", "এই কনটেন্ট ১৮ বছর বা তার বেশি বয়সীদের জন্য।", ""
    if not img.startswith("http"):
        img = SITE + "/icon-512.png"
    page = f"""<!DOCTYPE html><html lang="bn"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} | Viral Video</title><meta name="robots" content="noindex">
<meta name="description" content="{esc(desc)}">
<meta property="og:type" content="website"><meta property="og:site_name" content="Viral Video">
<meta property="og:title" content="{esc(title)}"><meta property="og:description" content="{esc(desc)}"><meta property="og:image" content="{esc(img)}">
<meta name="twitter:card" content="summary_large_image">
<meta http-equiv="refresh" content="0;url={esc(dest)}">
</head><body style="background:#0a0a14;color:#eee;font-family:system-ui;text-align:center;padding:40px">
<p>খুলছে…</p><a style="color:#00e5ff" href="{esc(dest)}">এখানে চাপুন</a>
<script>location.replace({json.dumps(dest)})</script></body></html>"""
    return web.Response(text=page, content_type="text/html", charset="utf-8",
                        headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"})
# ===== শেয়ার প্রিভিউ শেষ =====


# ===== আপলোড (শুধু অ্যাডমিনের প্রাইভেট চ্যাট) =====
HELP = (
    "👋 আমাকে যেকোনো ছবি (Photo হিসেবে) পাঠান। আমি সেটা স্টোরেজ চ্যানেলে রেখে একটা লিংক দেব।\n"
    "সেই লিংক অ্যাডমিন প্যানেলে পোস্টের Thumbnail ঘরে বসান।\n\n"
    "⚠️ ছবি অবশ্যই Photo হিসেবে পাঠাবেন, File/Document হিসেবে নয়।"
)


def is_admin(m):
    return bool(m.from_user and m.from_user.id == ADMIN)


async def on_start(c, m):
    if is_admin(m):
        await m.reply_text(HELP)


async def on_photo(c, m):
    global LATEST
    if not is_admin(m):
        return
    try:
        sent = await app.send_photo(IMG_CH, m.photo.file_id)
    except Exception as e:
        print("UPLOAD ERROR:", repr(e), flush=True)
        await m.reply_text("❌ চ্যানেলে রাখা যায়নি। বট চ্যানেলের অ্যাডমিন (পোস্ট করার অনুমতিসহ) আছে কি না এবং IMG_CHANNEL আইডি ঠিক আছে কি না দেখুন।")
        return
    LATEST = max(LATEST, sent.id)
    try:  # নতুন ছবি সাথে সাথেই ক্যাশ, প্রথম ভিজিটরকে অপেক্ষা করতে হবে না
        await img_fetch(sent.id, True)
        await img_fetch(sent.id, False)
    except Exception as e:
        print("WARM ONE ERROR:", repr(e), flush=True)
    note = ""
    if BACKUP:
        try:
            await app.send_photo(BACKUP, m.photo.file_id)
        except Exception as e:
            print("BACKUP ERROR:", repr(e), flush=True)
            note = "\n\n⚠️ ব্যাকআপ চ্যানেলে কপি হয়নি (বট সেখানে অ্যাডমিন কি না দেখুন)।"
    url = f"{BASE}/img/{sent.id}" if BASE else f"/img/{sent.id}"
    await m.reply_text("✅ ছবি রাখা হয়েছে। এই লিংক বসান:\n\n" + url + note, quote=True)


async def on_doc(c, m):
    if is_admin(m):
        await m.reply_text("ছবিটা File হিসেবে এসেছে। অনুগ্রহ করে Photo হিসেবে (ছবি চিহ্নে) পাঠান।")


async def main():
    global app, LATEST, WARM_TASK
    app = Client(
        "imgbot",
        api_id=int(E["API_ID"]),
        api_hash=E["API_HASH"],
        bot_token=E["BOT_TOKEN"],
        in_memory=True,
    )
    app.add_handler(MessageHandler(on_start, filters.command("start") & filters.private), group=0)
    app.add_handler(MessageHandler(on_photo, filters.photo & filters.private), group=0)
    app.add_handler(MessageHandler(on_doc, filters.document & filters.private), group=0)
    await app.start()
    me = await app.get_me()
    print("IMG BOT CHALU:", me.username, flush=True)
    try:
        ch = await app.get_chat(IMG_CH)
        print("CHANNEL OK:", ch.title, flush=True)
    except Exception as e:
        print("CHANNEL ERROR:", repr(e), flush=True)
    w = web.Application()
    w.router.add_get("/", lambda r: web.Response(text="ok"))
    w.router.add_get("/img/{mid}", img_route)
    w.router.add_get("/p/{pid}", og_route)
    if WARM > 0:
        WARM_TASK = asyncio.create_task(warm())
    rn = web.AppRunner(w)
    await rn.setup()
    await web.TCPSite(rn, "0.0.0.0", int(E.get("PORT", 10000))).start()
    await asyncio.Event().wait()


asyncio.run(main())
