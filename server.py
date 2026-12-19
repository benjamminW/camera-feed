#!/usr/bin/env python3
"""Camera feed: fetches the feeds in sources.json and serves a page to this Mac and phones on its Wi-Fi.

With --build FOLDER [ADDRESS] it writes the page and its stories to a folder for a web host instead,
carrying over the older stories already published at ADDRESS."""
import html, ipaddress, json, os, re, shutil, socket, subprocess, sys, threading, time, webbrowser
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "stories.json")
PORT = 8765
EVERY = 15 * 60          # seconds between refreshes
KEEP_DAYS, KEEP_MAX = 120, 3000
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/140 Safari/537.36"

TOPICS = {
    "Rumors": r"rumou?r|leak(s|ed)?\b|rumored",
    "Reviews": r"review|hands.on|tested|field test|\bvs\.?\b|versus|compar(ed|ison)|sample gallery|best .*(camera|lens)",
    "Lenses": r"\blens(es)?\b|\d+(-\d+)?\s?mm\b|\bf/?\d\.\d|\bprimes?\b|telephoto|anamorphic",
    "Cameras": r"\bcameras?\b|mirrorless|dslr|medium format|firmware|sensor|rangefinder",
    "Filmmaking": r"\bcine(ma)?\b|filmmak|\bvideo\b|\bred (v-raptor|komodo)|\barri\b|blackmagic|davinci|gimbal|\blog\b|\bluts?\b",
    "Drones": r"\bdrones?\b|\bmavic\b|\bdji (mini|air|avata|neo|inspire)",
    "Film": r"\b(35mm|120|instant|analog(ue)?|color|b&w) film\b|film (camera|photography|stock)|kodak|ilford|polaroid|instax|darkroom",
    "Deals": r"\bdeals?\b|\bsave \$?\d|discount|% off|\$\d+ off|\bsale\b|lowest price|price drop",
}
BRANDS = {
    "Sony": r"\bsony\b|\bfx\d+\b|\ba7\b", "Canon": r"\bcanon\b|\beos\b", "Nikon": r"\bnikon\b|nikkor",
    "Fujifilm": r"\bfuji(film)?\b|\bgfx\b|instax", "Panasonic": r"panasonic|lumix",
    "OM System": r"\bom.?system\b|olympus|\bom-\d", "Leica": r"\bleica\b", "Hasselblad": r"hasselblad",
    "Ricoh Pentax": r"\bricoh\b|pentax", "Sigma": r"\bsigma\b", "Tamron": r"\btamron\b",
    "Viltrox": r"viltrox", "DJI": r"\bdji\b", "Insta360": r"insta360", "GoPro": r"gopro",
    "Blackmagic": r"blackmagic|davinci", "RED": r"\bRED\b(?= (V-|Komodo|Digital|camera))", "ARRI": r"\barri\b",
}
TOPICS = {k: re.compile(v, re.I) for k, v in TOPICS.items()}
BRANDS = {k: re.compile(v, 0 if k == "RED" else re.I) for k, v in BRANDS.items()}

lock = threading.Lock()
busy = threading.Lock()
state = {"stories": {}, "status": {}, "updated": 0}


def get(url, limit):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read(limit)


def web_url(u, base=""):
    u = urljoin(base, html.unescape((u or "").strip()))
    return u if urlsplit(u).scheme in ("http", "https") else ""


def plain(s):
    s = re.sub(r"(?is)<(script|style|figure|figcaption)\b.*?</\1>", " ", s or "")
    s = html.unescape(html.unescape(re.sub(r"<[^>]+>", " ", s)))
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s)).strip()


def teaser(s, n=170):
    s = re.sub(r"^(Image credit|Watch video|Photo credit)\s*·\s*(u/\S+ on Reddit|\S+)\s*", "", plain(s))
    s = re.split(r"The post .{0,200} (appeared first|first appeared)|\[Read More\]|Continue reading", s)[0].strip(" .[]…")
    if not s:
        return ""
    return s + "." if len(s) <= n else s[:n].rsplit(" ", 1)[0].rstrip(" ,.;:-") + "…"


def when(s):
    s = (s or "").strip()
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return 0
    return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())


def tag(el):
    return el.tag.rsplit("}", 1)[-1].lower() if isinstance(el.tag, str) else ""


def parse(raw, src):
    if b"<!ENTITY" in raw:
        raise ValueError("feed declares entities")
    out, now = [], int(time.time())
    for it in ET.fromstring(raw.strip()).iter():
        if tag(it) not in ("item", "entry"):
            continue
        f, img, link = {}, "", ""
        for c in it.iter():
            t, text = tag(c), "".join(c.itertext()) if len(c) == 0 else ""
            ns_media = "search.yahoo.com/mrss" in str(c.tag)
            if t == "link" and not link:
                if c.get("rel", "alternate") == "alternate":
                    link = c.get("href") or text
            elif t in ("thumbnail", "content", "enclosure") and c.get("url"):
                kind = (c.get("type") or c.get("medium") or "image").lower()
                if not img and "image" in kind:
                    img = c.get("url")
            elif not (ns_media and t == "title"):
                f.setdefault(t, text)
        title, link = plain(f.get("title")), web_url(link)
        if not title or not link:
            continue
        body = f.get("encoded") or f.get("content") or f.get("description") or f.get("summary") or ""
        if not img:
            for m in re.finditer(r"<img[^>]+?\bsrc=[\"']([^\"']+)", body):
                if not re.search(r"feedburner|pixel|gravatar|emoji|1x1|\.gif|amazon-adsystem|doubleclick", m[1]):
                    img = m[1]
                    break
        video = "youtube.com/feeds" in src["url"]
        # A video's description is mostly sponsor links, so leave it out.
        text = "" if video else teaser(f.get("description") or f.get("summary") or body)
        hay = title + " " + " ".join(plain(c.text) for c in it if tag(c) == "category")[:300]
        topics = [k for k, r in TOPICS.items() if r.search(title)]
        if src.get("topic") and src["topic"] not in topics:
            topics.insert(0, src["topic"])
        brands = [k for k, r in BRANDS.items() if r.search(hay)]
        if src.get("brand") and src["brand"] not in brands:
            brands.insert(0, src["brand"])
        ts = when(f.get("pubdate") or f.get("published") or f.get("date") or f.get("updated")) or now
        out.append({"id": link, "title": title, "text": text, "img": web_url(img, link), "source": src["name"],
                    "time": min(ts, now), "seen": now, "topics": topics, "brands": brands, "video": video})
    return out


def sources():
    with open(os.path.join(HERE, "sources.json"), encoding="utf-8") as f:
        return json.load(f)


def fetch(src):
    try:
        got = parse(get(src["url"], 12_000_000), src)
        return src["name"], got, "" if got else "No stories in feed"
    except Exception as e:
        return src["name"], [], str(e)[:120] or type(e).__name__


def find_photo(s):
    """Some feeds carry no picture, so use the one the article offers for link previews."""
    try:
        page = get(s["id"], 400_000).decode("utf-8", "replace")
        for m in re.finditer(r"<meta\b[^>]*>", page):
            if re.search(r"(property|name)=[\"'](og:image|twitter:image)[\"']", m[0]):
                c = re.search(r"content=[\"']([^\"']+)", m[0])
                if c:
                    return s["id"], web_url(c[1], s["id"])
    except Exception:
        pass
    return s["id"], ""


def save():
    with lock:
        data = json.dumps(state)
    with open(CACHE + ".tmp", "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(CACHE + ".tmp", CACHE)


def refresh():
    if not busy.acquire(blocking=False):
        return
    try:
        srcs = sources()
        with ThreadPoolExecutor(12) as pool:
            for name, got, err in pool.map(fetch, srcs):
                with lock:
                    state["status"][name] = err
                    for s in got:
                        old = state["stories"].get(s["id"])
                        if old:
                            s["seen"], s["img"] = old["seen"], s["img"] or old["img"]
                            s["looked"] = old.get("looked", False)
                        state["stories"][s["id"]] = s
            names, cut = {s["name"] for s in srcs}, time.time() - KEEP_DAYS * 86400
            with lock:
                keep = sorted((s for s in state["stories"].values() if s["source"] in names and s["time"] > cut),
                              key=lambda s: -s["time"])[:KEEP_MAX]
                state["stories"] = {s["id"]: s for s in keep}
                state["status"] = {n: e for n, e in state["status"].items() if n in names}
                state["updated"] = int(time.time())
                bare = [s for s in keep if not s["img"] and not s.get("looked")][:80]
            save()
            for sid, img in pool.map(find_photo, bare):
                with lock:
                    if sid in state["stories"]:
                        state["stories"][sid].update(img=img, looked=True)
        save()
    except Exception as e:
        print("Refresh failed:", e, file=sys.stderr)
    finally:
        busy.release()


def feed_json(**extra):
    with lock:
        return json.dumps({"updated": state["updated"], "busy": busy.locked(), "status": state["status"], **extra,
                           "stories": sorted(state["stories"].values(), key=lambda s: -s["time"])}).encode()


def build(folder, address=""):
    if address:
        try:
            old = json.loads(get(address.rstrip("/") + "/feed.json", 50_000_000))
            state["stories"] = {s["id"]: s for s in old["stories"]}
        except Exception as e:
            print("Starting without older stories:", e)
    refresh()
    for name, err in state["status"].items():
        if err:
            print(f"{name}: {err}")
    if not state["updated"] or all(state["status"].values()):
        sys.exit("No source could be read, so nothing was built.")
    os.makedirs(folder, exist_ok=True)
    for f in ("index.html", "icon.png"):
        shutil.copy(os.path.join(HERE, f), folder)
    with open(os.path.join(folder, "feed.json"), "wb") as f:
        f.write(feed_json(hosted=True))
    print(len(state["stories"]), "stories")


def run(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def phone_links():
    """The Mac's network name keeps working when its number changes, so it comes first."""
    try:
        with open(os.path.join(HERE, "online.txt"), encoding="utf-8") as f:
            return [f.read().strip()]  # published, so one address works everywhere
    except OSError:
        pass
    name = run("scutil", "--get", "LocalHostName")
    ip = run("ipconfig", "getifaddr", "en0") or run("ipconfig", "getifaddr", "en1")
    if not ip:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.0.2.1", 9))  # picks a network route, sends nothing
                ip = s.getsockname()[0]
        except OSError:
            return []
    return [f"http://{h}:{PORT}" for h in (name and name + ".local", ip) if h]


def loop():
    while True:
        refresh()
        time.sleep(EVERY)


class Server(ThreadingHTTPServer):
    def verify_request(self, request, client):
        return ipaddress.ip_address(client[0]).is_private  # local network only, never the internet


class Handler(BaseHTTPRequestHandler):
    timeout = 30

    def send(self, body, kind, code=200):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                self.send(f.read(), "text/html; charset=utf-8")
        elif path == "/icon.png":
            with open(os.path.join(HERE, "icon.png"), "rb") as f:
                self.send(f.read(), "image/png")
        elif path == "/api/phone":
            self.send(json.dumps(phone_links()).encode(), "application/json")
        elif path == "/feed.json":
            self.send(feed_json(), "application/json")
        else:
            self.send(b"Not found", "text/plain", 404)

    def do_POST(self):
        if self.path != "/api/refresh":
            return self.send(b"Not found", "text/plain", 404)
        if time.time() - state["updated"] > 30:
            threading.Thread(target=refresh, daemon=True).start()
            time.sleep(0.1)
        self.send(b"{}", "application/json")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    if "--build" in sys.argv:
        build(*sys.argv[sys.argv.index("--build") + 1:])
        sys.exit()
    url = f"http://localhost:{PORT}"
    show = "--no-open" not in sys.argv
    try:
        with open(CACHE, encoding="utf-8") as f:
            state.update(json.load(f))
    except (OSError, ValueError):
        pass
    try:
        server = Server(("", PORT), Handler)
    except OSError:
        print(f"Camera feed is already running at {url}")
        if show:
            webbrowser.open(url)
        sys.exit()
    threading.Thread(target=loop, daemon=True).start()
    phone = phone_links()
    print(f"Camera feed is running at {url}")
    if phone:
        print("On your phone, on the same Wi-Fi: " + "  or  ".join(phone))
    print("Keep this window open while you read. Close it to stop.", flush=True)
    if show:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
