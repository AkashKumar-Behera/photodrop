import os, re, json, time, threading, zipfile, tempfile
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

DATA = os.environ.get("DATA", "/data")
TTL = float(os.environ.get("TTL_HOURS", "24")) * 3600
MAXB = 200 * 1024 * 1024
NAME = re.compile(r"^\d+\.[a-z0-9]{1,5}$")
TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/heic": "heic",
         "image/heif": "heif", "image/gif": "gif", "video/mp4": "mp4", "application/pdf": "pdf"}
lock = threading.Lock()
REV = 0
cv = threading.Condition()
ver = 0

def bump():
    global ver
    with cv:
        ver += 1
        cv.notify_all()

def files():
    out = []
    for n in os.listdir(DATA):
        if NAME.match(n):
            out.append((int(n.split(".")[0]), n))
    out.sort()
    return [{"name": n, "size": os.path.getsize(os.path.join(DATA, n)), "v": "%d.%d" % (os.path.getmtime(os.path.join(DATA, n)), REV)} for _, n in out]

def rotate(name, deg):
    from PIL import Image, ImageOps
    fp = os.path.join(DATA, name)
    tmp = fp + ".tmp"
    with Image.open(fp) as im:
        fmt = im.format
        icc = im.info.get("icc_profile")
        im = ImageOps.exif_transpose(im).rotate(-deg, expand=True)
        kw = {"quality": 95} if fmt == "JPEG" else {}
        if icc: kw["icc_profile"] = icc
        if fmt == "JPEG" and im.mode not in ("RGB", "L"): im = im.convert("RGB")
        im.save(tmp, fmt, **kw)
    os.replace(tmp, fp)

def reaper():
    while True:
        time.sleep(600)
        changed = False
        for n in os.listdir(DATA):
            p = os.path.join(DATA, n)
            if NAME.match(n) and time.time() - os.path.getmtime(p) > TTL:
                os.remove(p); changed = True
        if changed: bump()

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass

    def send(self, code, body=b"", ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/":
            return self.send(200, PAGE.encode(), "text/html; charset=utf-8")
        if p == "/api/list":
            return self.send(200, json.dumps(files()).encode())
        if p == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            seen = -1
            try:
                while True:
                    with cv:
                        if ver == seen: cv.wait(20)
                        cur = ver
                    self.wfile.write(b"data: x\n\n" if cur != seen else b": k\n\n")
                    self.wfile.flush(); seen = cur
            except Exception:
                return
        if p == "/api/zip":
            tmp = tempfile.NamedTemporaryFile(delete=False)
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
                for f in files(): z.write(os.path.join(DATA, f["name"]), f["name"])
            tmp.close()
            try:
                with open(tmp.name, "rb") as fh: body = fh.read()
            finally:
                os.remove(tmp.name)
            return self.send(200, body, "application/zip", {"Content-Disposition": "attachment; filename=photos.zip"})
        if p.startswith("/f/") and NAME.match(p[3:]):
            fp = os.path.join(DATA, p[3:])
            if os.path.exists(fp):
                ext = p.rsplit(".", 1)[1]
                ct = {v: k for k, v in TYPES.items()}.get(ext, "application/octet-stream")
                with open(fp, "rb") as fh: body = fh.read()
                extra = {"Content-Disposition": "attachment; filename=" + p[3:]} if "dl=1" in self.path else None
                return self.send(200, body, ct, extra)
        self.send(404, b"{}")

    def do_POST(self):
        p = self.path.split("?")[0]
        if p == "/api/upload":
            n = int(self.headers.get("Content-Length", "0"))
            if n <= 0 or n > MAXB:
                return self.send(413, b'{"error":"size"}')
            ct = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            ext = re.sub(r"[^a-z0-9]", "", (self.headers.get("X-Ext") or "").lower())[:5] or TYPES.get(ct, "bin")
            with lock:
                nums = [int(f["name"].split(".")[0]) for f in files()]
                name = f"{max(nums, default=0) + 1}.{ext}"
                left = n
                with open(os.path.join(DATA, name), "wb") as out:
                    while left > 0:
                        b = self.rfile.read(min(65536, left))
                        if not b: break
                        out.write(b); left -= len(b)
            bump()
            return self.send(200, json.dumps({"name": name}).encode())
        if p.startswith("/api/rotate/") and NAME.match(p[12:]):
            name = p[12:]
            if name.rsplit(".", 1)[1] not in ("jpg", "jpeg", "png", "webp"):
                return self.send(415, b'{"error":"type"}')
            try:
                deg = -90 if "deg=-90" in self.path else 90
                with lock: rotate(name, deg)
            except Exception:
                return self.send(500, b'{"error":"rotate"}')
            bump()
            return self.send(200, b"{}")
        if p == "/api/reorder":
            global REV
            try:
                order = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))["order"]
                assert all(isinstance(x, str) and NAME.match(x) for x in order)
            except Exception:
                return self.send(400, b'{"error":"bad"}')
            with lock:
                have = [f["name"] for f in files()]
                if sorted(order) != sorted(have):
                    return self.send(409, b'{"error":"changed"}')
                for i, nm in enumerate(order):
                    os.rename(os.path.join(DATA, nm), os.path.join(DATA, ".r%d.%s" % (i, nm.rsplit(".", 1)[1])))
                for i, nm in enumerate(order):
                    ext = nm.rsplit(".", 1)[1]
                    os.rename(os.path.join(DATA, ".r%d.%s" % (i, ext)), os.path.join(DATA, "%d.%s" % (i + 1, ext)))
                REV += 1
            bump()
            return self.send(200, b"{}")
        if p == "/api/clear":
            with lock:
                for f in files(): os.remove(os.path.join(DATA, f["name"]))
            bump()
            return self.send(200, b"{}")
        self.send(404, b"{}")

    def do_DELETE(self):
        n = self.path.rsplit("/", 1)[-1]
        if self.path.startswith("/api/f/") and NAME.match(n):
            with lock:
                fp = os.path.join(DATA, n)
                if os.path.exists(fp): os.remove(fp)
            bump()
            return self.send(200, b"{}")
        self.send(404, b"{}")

PAGE = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html"), encoding="utf-8").read()

if __name__ == "__main__":
    os.makedirs(DATA, exist_ok=True)
    threading.Thread(target=reaper, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8081), H).serve_forever()
