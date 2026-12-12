#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Video Downloader - runs on your own machine. Free, no accounts, no ads.

    python3 server.py          -> open http://127.0.0.1:8765
    python3 server.py --lan    -> also reachable from your phone on the same Wi-Fi

First run installs yt-dlp by itself (and a bundled ffmpeg if none is found).
"""

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR") or os.path.join(BASE_DIR, "downloads")
JOBS = {}
LOCK = threading.Lock()
TOKEN = ""
KEY_MODE = False
FFMPEG_PATH = None
IS_WINDOWS = os.name == "nt"


# ---------------------------------------------------------------- setup

def pip_install(pkg):
    for extra in (["--user"], []):
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--quiet"] + extra + [pkg]
        try:
            subprocess.check_call(cmd)
            return True
        except subprocess.CalledProcessError:
            continue
    return False


def ensure_ytdlp():
    try:
        subprocess.check_output([sys.executable, "-m", "yt_dlp", "--version"],
                                stderr=subprocess.STDOUT, timeout=120)
        return True
    except Exception:
        pass
    print("First run: installing yt-dlp ...")
    if pip_install("yt-dlp"):
        return True
    print("\nCould not install yt-dlp automatically.")
    print("Run this in a terminal:  %s -m pip install -U yt-dlp" % sys.executable)
    return False


def find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    print("ffmpeg not found. Installing a bundled copy (one time) ...")
    if pip_install("imageio-ffmpeg"):
        try:
            import imageio_ffmpeg
            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pass
    return None


def ytdlp():
    return [sys.executable, "-m", "yt_dlp"]


def env():
    return dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")


# ---------------------------------------------------------------- jobs

def clean_err(text):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    for l in reversed(lines):
        if l.startswith("ERROR:"):
            return l[6:].strip()
    return lines[-1] if lines else "unknown error"


def friendly(err):
    e = err.lower()
    if "sign in to confirm" in e or "not a bot" in e:
        return "يوتيوب طلب تحقق أمني. افتح «خيارات متقدمة» واختر متصفحك في الكوكيز."
    if "logged-in" in e or "login required" in e or "authentication" in e or "cookies" in e:
        return "هذا الموقع يطلب تسجيل دخول. افتح «خيارات متقدمة» واختر متصفحك في الكوكيز."
    if "private video" in e or "unavailable" in e or "not available" in e:
        return "الفيديو غير متاح أو خاص."
    if "unsupported url" in e:
        return "هذا الرابط غير مدعوم."
    if "http error 403" in e:
        return "الموقع رفض الطلب (403). جرّب الكوكيز من المتصفح."
    if "http error 404" in e:
        return "الرابط غير موجود (404)."
    if "cookie" in e and ("copy" in e or "decrypt" in e or "dpapi" in e or "locked" in e):
        return "ما قدر يقرأ كوكيز المتصفح. سكّر المتصفح كامل وجرّب مرة ثانية."
    if "ffmpeg" in e and ("not found" in e or "not installed" in e):
        return "ffmpeg مش موجود، فما قدر يدمج الجودة العالية. أعد تشغيل البرنامج وهو بينزّله لحاله."
    if "timed out" in e or "timeout" in e:
        return "انتهت مهلة الاتصال. جرّب مرة ثانية."
    return "تعذّر التحميل."


def format_args(quality):
    if quality == "audio":
        return ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "0"]
    if quality == "best":
        fmt = "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
    else:
        fmt = ("bv*[height<=%s][ext=mp4]+ba[ext=m4a]/bv*[height<=%s]+ba/b[height<=%s]/b"
               % (quality, quality, quality))
    return ["-f", fmt, "--merge-output-format", "mp4"]


def ffmpeg_bin():
    return FFMPEG_PATH or shutil.which("ffmpeg")


def probe_streams(path):
    """Return {video, audio, acodec} using ffmpeg's own report. None if no ffmpeg."""
    ff = ffmpeg_bin()
    if not ff:
        return None
    try:
        out = subprocess.run([ff, "-hide_banner", "-i", path],
                             capture_output=True, text=True, errors="replace",
                             timeout=120)
    except Exception:
        return None
    txt = (out.stderr or "") + (out.stdout or "")
    m = re.search(r"Audio:\s*([A-Za-z0-9_]+)", txt)
    return {"video": "Video:" in txt, "audio": "Audio:" in txt,
            "acodec": (m.group(1).lower() if m else "")}


def clean_filename(path, job_id=""):
    """Plain ASCII name: latin letters, digits, dash, underscore. Keeps .mp4."""
    base = os.path.basename(path)
    ext = os.path.splitext(base)[1].lower() or ".mp4"
    m = re.search(r"\[([A-Za-z0-9_-]{5,})\]", base)
    vid = m.group(1)[:11] if m else job_id[:11]
    head = base.split("[")[0] if m else os.path.splitext(base)[0]
    slug = re.sub(r"[^A-Za-z0-9]+", "-", head).strip("-")[:40].strip("-")
    if len(slug) < 3:
        slug = "video"
    new_base = slug + ("-" + vid if vid else "") + ext
    new_path = os.path.join(os.path.dirname(path), new_base)
    if os.path.abspath(new_path) != os.path.abspath(path):
        try:
            if os.path.exists(new_path):
                os.remove(new_path)
            os.replace(path, new_path)
            return new_path
        except OSError:
            return path
    return path


def make_poster(path):
    """Grab one frame as a JPEG so the preview is never a black box."""
    ff = ffmpeg_bin()
    if not ff:
        return ""
    out = os.path.splitext(path)[0] + ".poster.jpg"
    for ss in ("1", "0"):
        try:
            r = subprocess.run([ff, "-y", "-hide_banner", "-loglevel", "error", "-ss", ss,
                                "-i", path, "-frames:v", "1", "-vf", "scale=720:-2",
                                "-q:v", "4", out],
                               capture_output=True, text=True, errors="replace", timeout=120)
        except Exception:
            return ""
        if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 1024:
            return out
    return ""


def finalize(path):
    """Remux to a faststart mp4 with an AAC track. Returns (path, no_audio)."""
    info = probe_streams(path)
    if not info or not info["video"]:
        return path, False
    no_audio = not info["audio"]
    ff = ffmpeg_bin()
    if not ff:
        return path, no_audio
    base = os.path.splitext(path)[0]
    tmp = base + ".tmp.mp4"
    final = base + ".mp4"
    args = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", path,
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]
    if info["audio"] and info["acodec"] not in ("aac",):
        args += ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    else:
        args += ["-c", "copy"]
    args += ["-movflags", "+faststart", tmp]
    try:
        r = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=1800)
    except Exception:
        return path, no_audio
    if r.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 1024:
        try:
            os.remove(path)
        except OSError:
            pass
        try:
            os.replace(tmp, final)
            return final, no_audio
        except OSError:
            return tmp, no_audio
    if os.path.exists(tmp):
        try:
            os.remove(tmp)
        except OSError:
            pass
    return path, no_audio


def run_job(job_id, url, quality, cookies):
    job = JOBS[job_id]
    cmd = ytdlp() + [
        "--no-playlist", "--newline", "--progress", "--no-simulate", "--no-warnings",
        "--socket-timeout", "30", "--retries", "5", "--fragment-retries", "10",
        "--concurrent-fragments", "4", "--trim-filenames", "120",
        "--progress-template",
        "DL|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
        "--print", "after_move:FILE:%(filepath)s",
        "-o", os.path.join(DOWNLOAD_DIR, "%(title).120B [%(id)s].%(ext)s"),
    ]
    if IS_WINDOWS:
        cmd.append("--windows-filenames")
    if FFMPEG_PATH:
        cmd += ["--ffmpeg-location", FFMPEG_PATH]
    if cookies:
        cmd += ["--cookies-from-browser", cookies]
    cmd += format_args(quality)
    cmd.append(url)

    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", env=env())
    except Exception as exc:
        job.update(state="error", message=str(exc))
        return

    tail = []
    for line in proc.stdout:
        line = line.rstrip("\n")
        tail.append(line)
        if len(tail) > 40:
            tail.pop(0)
        if line.startswith("DL|"):
            parts = line.split("|")
            try:
                pct = parts[1].replace("%", "").strip()
                if re.match(r"^[0-9.]+$", pct):
                    job["percent"] = float(pct)
                job["speed"] = parts[2].strip()
                job["eta"] = parts[3].strip()
            except Exception:
                pass
            job["state"] = "downloading"
        elif line.startswith("FILE:"):
            job["file"] = line[5:].strip()
            job["state"] = "saving"
        elif line.startswith("[Merger]") or line.startswith("[ExtractAudio]"):
            job.update(state="merging", percent=100)
    proc.wait()

    if proc.returncode == 0 and job.get("file") and os.path.exists(job["file"]):
        job["state"] = "fixing"
        if not job["file"].lower().endswith(".mp3"):
            fixed, no_audio = finalize(job["file"])
            job["file"] = fixed
            job["noaudio"] = no_audio
            fixed = clean_filename(fixed, job_id)
            job["file"] = fixed
            job["poster"] = make_poster(fixed)
        job["size"] = os.path.getsize(job["file"])
        job["name"] = os.path.basename(job["file"])
        job.update(state="done", percent=100)
        return
    err = clean_err("\n".join(tail))
    job.update(state="error", message=friendly(err), raw=err)


def probe(url, cookies):
    cmd = ytdlp() + ["-J", "--no-playlist", "--no-warnings", "--socket-timeout", "20"]
    if cookies:
        cmd += ["--cookies-from-browser", cookies]
    cmd.append(url)
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=90, env=env())
    if out.returncode != 0:
        err = clean_err(out.stderr or out.stdout)
        return {"ok": False, "error": friendly(err), "raw": err}
    d = json.loads(out.stdout)
    heights = sorted({f.get("height") for f in (d.get("formats") or []) if f.get("height")}, reverse=True)
    return {"ok": True, "title": d.get("title") or "",
            "uploader": d.get("uploader") or d.get("channel") or "",
            "duration": d.get("duration") or 0,
            "thumbnail": d.get("thumbnail") or "",
            "heights": heights[:8]}


# ---------------------------------------------------------------- http

def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


GATE = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>تحميل الفيديوهات من جميع المنصات</title>
<style>body{margin:0;background:#f4f1ec;font-family:-apple-system,"Segoe UI",Tahoma,Arial,sans-serif;
color:#171614;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:24px}
.card{background:#fff;border-radius:24px;padding:28px 24px;max-width:420px;width:100%;
box-shadow:0 12px 32px rgba(23,22,20,.08)}h1{font-size:22px;margin:0 0 8px}
p{color:#6f6a63;font-size:15px;line-height:1.6;margin:0 0 16px}
input{width:100%;padding:13px;border:1px solid #e6e0d8;border-radius:12px;font-size:16px;
direction:ltr;text-align:left;font-family:inherit}button{margin-top:12px;width:100%;padding:13px;
border:0;border-radius:12px;background:#0f7b6c;color:#fff;font-size:16px;font-weight:600;font-family:inherit;cursor:pointer}
</style></head><body><div class="card"><h1>تحميل الفيديوهات من جميع المنصات</h1>
<p>الموقع محمي بكلمة سر. اكتبها لتدخل.</p>
<form onsubmit="location.href='/?t='+encodeURIComponent(document.getElementById('k').value);return false">
<input id="k" autocomplete="off" placeholder="كلمة السر"><button>دخول</button></form></div></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "VideoDownloader/1.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _authed(self, qs):
        return qs.get("t", [""])[0] == TOKEN

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            if KEY_MODE and not self._authed(qs):
                self._send(200, GATE, "text/html; charset=utf-8")
                return
            page = PAGE.replace("__TOKEN__", TOKEN)
            self._send(200, page, "text/html; charset=utf-8")
            return
        if u.path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if u.path == "/api/job":
            jid = qs.get("id", [""])[0]
            job = JOBS.get(jid)
            if not job:
                self._json({"ok": False, "error": "not found"}, 404)
                return
            self._json({"ok": True, "job": {k: v for k, v in job.items() if k != "file"}})
            return
        if u.path == "/api/poster":
            if KEY_MODE and not self._authed(qs):
                self._json({"ok": False, "error": "bad token"}, 403)
                return
            job = JOBS.get(qs.get("id", [""])[0])
            poster = (job or {}).get("poster") or ""
            if not poster or not os.path.exists(poster):
                self._json({"ok": False, "error": "no poster"}, 404)
                return
            with open(poster, "rb") as fh:
                self._send(200, fh.read(), "image/jpeg")
            return
        if u.path in ("/api/file", "/api/media"):
            if KEY_MODE and not self._authed(qs):
                self._json({"ok": False, "error": "bad token"}, 403)
                return
            jid = qs.get("id", [""])[0]
            job = JOBS.get(jid)
            if not job or job.get("state") != "done" or not job.get("file"):
                self._json({"ok": False, "error": "not ready"}, 404)
                return
            path = job["file"]
            if not os.path.exists(path):
                self._json({"ok": False, "error": "file gone"}, 404)
                return
            self._stream(path, inline=(u.path == "/api/media"))
            return
        self._json({"ok": False, "error": "not found"}, 404)

    def _stream(self, path, inline=False):
        size = os.path.getsize(path)
        low = path.lower()
        ctype = ("audio/mpeg" if low.endswith(".mp3") else
                 "video/webm" if low.endswith(".webm") else
                 "video/x-matroska" if low.endswith(".mkv") else "video/mp4")
        start, end, status = 0, size - 1, 200
        rng = (self.headers.get("Range") or "").strip()
        if rng.startswith("bytes="):
            spec = rng[6:].split(",")[0].strip()
            try:
                if spec.startswith("-"):
                    start = max(0, size - int(spec[1:]))
                else:
                    parts = spec.split("-")
                    start = int(parts[0])
                    if len(parts) > 1 and parts[1].strip():
                        end = min(size - 1, int(parts[1]))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
            except ValueError:
                start, end, status = 0, size - 1, 200
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        if not inline:
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''%s" % quote(os.path.basename(path)))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                chunk = fh.read(min(256 * 1024, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def do_POST(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        data = self._body()
        if not self._authed(qs):
            self._json({"ok": False, "error": "bad token"}, 403)
            return
        url = (data.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            self._json({"ok": False, "error": "الرابط غير صالح."})
            return
        cookies = (data.get("cookies") or "").strip()
        if u.path == "/api/info":
            try:
                self._json(probe(url, cookies))
            except subprocess.TimeoutExpired:
                self._json({"ok": False, "error": "انتهت المهلة. جرّب مرة ثانية."})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)})
            return
        if u.path == "/api/download":
            jid = uuid.uuid4().hex[:12]
            JOBS[jid] = {"id": jid, "state": "queued", "percent": 0, "speed": "",
                         "eta": "", "url": url, "message": "", "name": "", "size": 0}
            threading.Thread(target=run_job, daemon=True,
                             args=(jid, url, str(data.get("quality") or "best"), cookies)).start()
            self._json({"ok": True, "id": jid})
            return
        self._json({"ok": False, "error": "not found"}, 404)


def main():
    global TOKEN, FFMPEG_PATH, KEY_MODE
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Local video downloader")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8765))
    ap.add_argument("--lan", action="store_true", help="also listen on your local network (for your phone)")
    ap.add_argument("--host", default=None, help="listen address (default 127.0.0.1, 0.0.0.0 with --lan)")
    ap.add_argument("--key", default=os.environ.get("SITE_KEY", ""),
                    help="require this key to use the site (also read from SITE_KEY)")
    args = ap.parse_args()

    if not ensure_ytdlp():
        sys.exit(1)
    FFMPEG_PATH = find_ffmpeg()
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    TOKEN = args.key or secrets.token_urlsafe(9)
    KEY_MODE = bool(args.key)

    host = args.host or ("0.0.0.0" if args.lan else "127.0.0.1")
    srv = None
    for port in range(args.port, args.port + 20):
        try:
            srv = ThreadingHTTPServer((host, port), Handler)
            args.port = port
            break
        except OSError:
            continue
    if srv is None:
        print("ما في منفذ فاضي. سكّر أي نسخة تانية شغالة وجرّب من جديد.")
        sys.exit(1)
    local = "http://127.0.0.1:%d/?t=%s" % (args.port, TOKEN)
    print("")
    print("  منزّل الفيديو شغّال.")
    print("  على هذا الجهاز:  %s" % local)
    if args.lan:
        print("  من الموبايل (نفس الواي فاي):  http://%s:%d/?t=%s" % (lan_ip(), args.port, TOKEN))
    if args.host == "0.0.0.0" and not args.lan:
        print("  الموقع جاهز على المنفذ %d، المفتاح: %s" % (args.port, TOKEN))
    if not FFMPEG_PATH:
        print("  تنبيه: ما في ffmpeg، فالجودة العالية المدمجة (1080p+) ما رح تشتغل.")
    print("  التحميلات بتتخزن في:  %s" % DOWNLOAD_DIR)
    print("  لإيقاف البرنامج: Ctrl+C")
    print("")
    if not args.lan and host == "127.0.0.1":
        try:
            webbrowser.open(local)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nتم الإيقاف.")



# ---------------------------------------------------------------- page

PAGE = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>تحميل الفيديوهات من جميع المنصات</title>
<style>
  :root{--bg:#f4f1ec;--card:#fff;--ink:#171614;--muted:#6f6a63;--line:#e6e0d8;
        --teal:#0f7b6c;--teal-dark:#0b5f54;--sand:#f7f3ec;--red:#a5301f}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);padding:24px 16px 48px;
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Noto Naskh Arabic",Tahoma,Arial,sans-serif;
    -webkit-font-smoothing:antialiased}
  .card{max-width:620px;margin:0 auto;background:var(--card);border-radius:24px;padding:28px 24px 22px;
    box-shadow:0 1px 2px rgba(23,22,20,.06),0 12px 32px rgba(23,22,20,.08)}
  h1{font-size:23px;line-height:1.35;margin:0 0 8px;letter-spacing:-.2px}
  .sub{margin:0 0 20px;color:var(--muted);font-size:15px;line-height:1.6}
  .lbl{display:block;font-size:13px;color:var(--muted);margin:0 0 6px}
  input[type=url]{width:100%;padding:14px;border:1px solid var(--line);border-radius:12px;
    font-size:16px;font-family:inherit;background:#fff;color:var(--ink);direction:ltr;text-align:left}
  input[type=url]:focus{outline:none;border-color:var(--teal);box-shadow:0 0 0 3px rgba(15,123,108,.12)}
  .row{display:flex;gap:10px;margin-top:12px;flex-wrap:wrap}
  button{font-family:inherit;font-size:15px;border-radius:12px;padding:13px 18px;border:1px solid transparent;
    cursor:pointer;transition:.15s}
  button.primary{background:var(--teal);color:#fff;font-weight:600;flex:1;min-width:150px}
  button.primary:hover{background:var(--teal-dark)}
  button.secondary{background:#fff;border-color:var(--line);color:var(--ink)}
  button.secondary:hover{border-color:#cfc6ba}
  button:disabled{opacity:.5;cursor:default}
  .qual{display:flex;flex-wrap:wrap;gap:8px;margin-top:18px}
  .chip{background:var(--sand);border:1px solid var(--line);color:var(--ink);padding:9px 14px;
    font-size:14px;border-radius:999px}
  .chip.on{background:var(--teal);border-color:var(--teal);color:#fff;font-weight:600}
  .chip.off{opacity:.35}
  details.adv{margin-top:18px;border-top:1px solid var(--line);padding-top:14px}
  details.adv summary{cursor:pointer;font-size:14px;color:var(--muted);list-style:none}
  details.adv summary::-webkit-details-marker{display:none}
  details.adv summary:before{content:"+ ";color:var(--teal);font-weight:700}
  details.adv[open] summary:before{content:"- "}
  .advbody{margin-top:12px;font-size:14px;color:var(--muted);line-height:1.7}
  select{font-family:inherit;font-size:15px;padding:10px 12px;border:1px solid var(--line);
    border-radius:10px;background:#fff;color:var(--ink);width:100%}
  .meta{display:none;gap:12px;margin-top:18px;padding:12px;border:1px solid var(--line);
    border-radius:14px;background:var(--sand);align-items:flex-start}
  .meta.show{display:flex}
  .meta img{width:96px;height:56px;object-fit:cover;border-radius:8px;background:#ddd;flex:0 0 auto}
  .meta .t{font-size:14px;font-weight:600;line-height:1.5;word-break:break-word}
  .meta .u{font-size:12px;color:var(--muted);margin-top:3px}
  .prog{display:none;margin-top:18px}
  .prog.show{display:block}
  .bar{height:8px;background:#ece7df;border-radius:99px;overflow:hidden}
  .bar > i{display:block;height:100%;width:0;background:var(--teal);transition:width .3s}
  .pinfo{display:flex;justify-content:space-between;font-size:13px;color:var(--muted);margin-top:8px}
  .note{margin-top:16px;font-size:14px;line-height:1.7;padding:12px 14px;border-radius:12px;display:none}
  .note.show{display:block}
  .note.err{background:#fdf1ee;color:var(--red);border:1px solid #f3d7d0}
  .note.ok{background:#eef7f4;color:var(--teal-dark);border:1px solid #cfe8e1}
  .note small{display:block;color:var(--muted);margin-top:6px;font-size:12px;direction:ltr;text-align:left;word-break:break-all}
  a.save{display:none;margin-top:12px;text-align:center;background:var(--teal);color:#fff;
    text-decoration:none;font-weight:600;padding:14px;border-radius:12px}
  a.save.show{display:block}
  .prev{display:none;margin-top:14px;border:1px solid var(--line);border-radius:14px;overflow:hidden;background:#000}
  .prev.show{display:block}
  .prev video{display:block;width:100%;max-height:420px;background:#000}
  button.wide{display:none;width:100%;margin-top:10px;background:#fff;border:1px solid var(--line);color:var(--ink);font-weight:600}
  button.wide.show{display:block}
  button.wide:hover{border-color:#cfc6ba}
  .hint{display:none;font-size:12.5px;color:var(--muted);line-height:1.75;margin-top:8px}
  a.openfull{display:none;margin-top:8px;font-size:13px;color:var(--teal);text-decoration:none}
  a.openfull.show{display:inline-block;padding:6px 0}
  .hint.show{display:block}
  .foot{margin:22px 0 0;padding-top:14px;border-top:1px solid var(--line);font-size:12.5px;
    color:var(--muted);line-height:1.7}
</style>
</head>
<body>
<div class="card">
  <h1>تحميل الفيديوهات من جميع المنصات</h1>
  <p class="sub">الصق رابط فيديو من أي منصة، اختار الجودة، ونزّله بأعلى دقة متوفرة.</p>

  <label class="lbl" for="url">رابط الفيديو</label>
  <input id="url" type="url" inputmode="url" autocomplete="off" spellcheck="false"
         placeholder="https://www.youtube.com/watch?v=...">

  <div class="row">
    <button class="primary" id="go">تحميل</button>
    <button class="secondary" id="paste">لصق وتحميل</button>
  </div>

  <div class="qual" id="qual"></div>

  <details class="adv">
    <summary>خيارات متقدمة</summary>
    <div class="advbody">
      <label class="lbl" for="cookies">كوكيز المتصفح (إذا طلب الموقع تسجيل دخول)</label>
      <select id="cookies">
        <option value="">بدون</option>
        <option value="chrome">Chrome</option>
        <option value="edge">Edge</option>
        <option value="firefox">Firefox</option>
        <option value="safari">Safari</option>
        <option value="brave">Brave</option>
        <option value="opera">Opera</option>
        <option value="chromium">Chromium</option>
      </select>
      <div style="margin-top:8px">على ويندوز، سكّر المتصفح قبل التحميل إذا اخترت الكوكيز.</div>
    </div>
  </details>

  <div class="meta" id="meta">
    <img id="thumb" alt="">
    <div><div class="t" id="title"></div><div class="u" id="upl"></div></div>
  </div>

  <div class="prog" id="prog">
    <div class="bar"><i id="fill"></i></div>
    <div class="pinfo"><span id="pct">0%</span><span id="spd"></span></div>
  </div>

  <div class="note" id="note"></div>
  <div class="prev" id="prev"><video id="vid" controls playsinline preload="metadata"></video></div>
  <a class="openfull" id="openfull" target="_blank" rel="noopener">افتح الفيديو بصفحة كاملة</a>
  <a class="save" id="save" download>حفظ الفيديو على الجهاز</a>
  <button class="wide" id="share" type="button">حفظ بالمعرض أو مشاركة</button>
  <div class="hint" id="hint"></div>

  <p class="foot">كل شي يشتغل على جهازك.</p>
</div>

<script>
(function () {
  var TOKEN = new URLSearchParams(location.search).get("t") || "";
  var $ = function (id) { return document.getElementById(id); };
  var input = $("url"), goBtn = $("go"), pasteBtn = $("paste");
  var chosen = "best", infoTimer = null, pollTimer = null, lastThumb = "";

  var LABELS = [["best", "أفضل جودة"], ["2160", "4K"], ["1440", "1440p"],
                ["1080", "1080p"], ["720", "720p"], ["480", "480p"], ["audio", "صوت MP3"]];

  function renderChips(heights) {
    var box = $("qual"); box.innerHTML = "";
    LABELS.forEach(function (pair) {
      var v = pair[0], b = document.createElement("button");
      b.className = "chip" + (v === chosen ? " on" : "");
      b.textContent = pair[1];
      b.type = "button";
      if (heights && heights.length && /^[0-9]+$/.test(v)) {
        var h = parseInt(v, 10);
        if (h > heights[0]) b.className += " off";
      }
      b.onclick = function () { chosen = v; renderChips(heights); };
      box.appendChild(b);
    });
  }
  renderChips(null);

  function note(kind, text, extra) {
    var n = $("note");
    n.className = "note show " + kind;
    n.innerHTML = "";
    n.appendChild(document.createTextNode(text));
    if (extra) { var s = document.createElement("small"); s.textContent = extra; n.appendChild(s); }
  }
  function clearNote() { $("note").className = "note"; }

  function api(path, body) {
    return fetch(path + "?t=" + encodeURIComponent(TOKEN), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    }).then(function (r) { return r.json(); });
  }

  function fetchInfo() {
    var url = input.value.trim();
    if (!/^https?:\/\/\S+$/i.test(url)) return;
    $("meta").className = "meta";
    api("/api/info", { url: url, cookies: $("cookies").value }).then(function (d) {
      if (!d.ok) return;
      $("title").textContent = d.title || "";
      var bits = [];
      if (d.uploader) bits.push(d.uploader);
      if (d.duration) bits.push(Math.round(d.duration / 60) + " دقيقة");
      if (d.heights && d.heights.length) bits.push("حتى " + d.heights[0] + "p");
      $("upl").textContent = bits.join(" · ");
      if (d.thumbnail) { lastThumb = d.thumbnail; $("thumb").src = d.thumbnail; $("thumb").style.display = ""; }
      else { $("thumb").style.display = "none"; }
      $("meta").className = "meta show";
      renderChips(d.heights || null);
    }).catch(function () {});
  }

  input.addEventListener("input", function () {
    clearTimeout(infoTimer);
    infoTimer = setTimeout(fetchInfo, 700);
  });

  function start(url) {
    if (!/^https?:\/\/\S+$/i.test(url)) { note("err", "الصق رابط فيديو أول."); input.focus(); return; }
    clearNote(); $("save").className = "save"; $("meta").className = "meta";
    $("prev").className = "prev"; $("vid").removeAttribute("src"); $("vid").load();
    $("share").className = "wide"; $("hint").className = "hint"; $("openfull").className = "openfull";
    goBtn.disabled = true; pasteBtn.disabled = true;
    $("prog").className = "prog show"; $("fill").style.width = "0%";
    $("pct").textContent = "0%"; $("spd").textContent = "جاري التحضير...";

    api("/api/download", { url: url, quality: chosen, cookies: $("cookies").value })
      .then(function (d) {
        if (!d.ok) { throw new Error(d.error || "خطأ"); }
        poll(d.id);
      })
      .catch(function (e) {
        $("prog").className = "prog";
        note("err", e.message || "تعذّر بدء التحميل.");
        goBtn.disabled = false; pasteBtn.disabled = false;
      });
  }

  function poll(id) {
    clearInterval(pollTimer);
    pollTimer = setInterval(function () {
      fetch("/api/job?id=" + id).then(function (r) { return r.json(); }).then(function (d) {
        if (!d.ok) return;
        var j = d.job;
        $("fill").style.width = (j.percent || 0) + "%";
        $("pct").textContent = Math.round(j.percent || 0) + "%";
        if (j.state === "downloading") {
          $("spd").textContent = "";
          if (j.speed) { var sp = document.createElement("span"); sp.dir = "ltr"; sp.textContent = j.speed; $("spd").appendChild(sp); }
          if (j.eta && j.eta !== "NA") {
            $("spd").appendChild(document.createTextNode(" · باقي "));
            var et = document.createElement("span"); et.dir = "ltr"; et.textContent = j.eta; $("spd").appendChild(et);
          }
        } else if (j.state === "merging") {
          $("spd").textContent = "عمّ دمجه بأعلى جودة...";
        } else if (j.state === "saving") {
          $("spd").textContent = "جاري الحفظ...";
        } else if (j.state === "fixing") {
          $("spd").textContent = "عمّ بجهز الملف للجوال...";
        } else if (j.state === "done") {
          clearInterval(pollTimer);
          goBtn.disabled = false; pasteBtn.disabled = false;
          $("fill").style.width = "100%"; $("pct").textContent = "100%";
          $("spd").textContent = j.size ? (j.size / 1048576).toFixed(1) + " MB" : "";
          var tok = "&t=" + encodeURIComponent(TOKEN);
          var a = $("save");
          a.href = "/api/file?id=" + id + tok;
          a.setAttribute("download", j.name || "video.mp4");
          a.textContent = "";
          a.appendChild(document.createTextNode("حفظ على الجهاز "));
          if (j.size) { var sz = document.createElement("span"); sz.dir = "ltr"; sz.textContent = "(" + (j.size / 1048576).toFixed(1) + " MB)"; a.appendChild(sz); }
          a.className = "save show";

          var isAudio = (j.name || "").toLowerCase().endsWith(".mp3");
          if (!isAudio) {
            var vid = $("vid");
            vid.setAttribute("playsinline", "");
            vid.setAttribute("webkit-playsinline", "true");
            vid.poster = "/api/poster?id=" + id + tok;
            vid.src = "/api/media?id=" + id + tok;
            $("prev").className = "prev show";
            var of = $("openfull");
            of.href = "/api/media?id=" + id + tok;
            of.className = "openfull show";
          }

          var h = $("hint");
          h.className = "hint show";
          var canShareFiles = !!(navigator.share && navigator.canShare && window.File);
          if (canShareFiles && !(j.size && j.size > SHARE_MAX)) {
            var sh = $("share");
            sh.className = "wide show";
            sh.textContent = SHARE_LABEL;
            sh.onclick = function () { onShareClick(); };
            prepareShare(id, j.name || "video.mp4", tok);
            h.textContent = isIOS()
              ? "زر المشاركة بيفتح قائمة آيفون، واختار منها «حفظ الفيديو» وبينزل بالمعرض. وإذا ما نزل، اضغط مطوّل على الفيديو فوق واختار «حفظ بالفيديو». و«حفظ على الجهاز» بينزل الملف على تطبيق Files ← التنزيلات دايماً."
              : "زر المشاركة بيفتح قائمة النظام، وبتقدر تختار Google Photos أو حفظ في الجهاز.";
          } else if (canShareFiles) {
            h.textContent = "الملف كبير على المشاركة (أكثر من 60 ميغا). اضغط مطوّل على الفيديو فوق واختار «حفظ بالفيديو»، أو استعمل «حفظ على الجهاز».";
          } else {
            h.textContent = "هالمتصفح ما بيدعم المشاركة. استعمل «حفظ على الجهاز»، أو اضغط مطوّل على الفيديو واختار «حفظ بالفيديو».";
          }
          if (j.noaudio) {
            note("err", "الفيديو نزل بدون صوت: المصدر نفسه بلا مسار صوتي.", "جرّب جودة تانية أو رابط تاني.");
          } else {
            note("ok", "خلص التحميل: " + (j.name || ""), "المعاينة فوق، وتحت خيارات الحفظ.");
          }
        } else if (j.state === "error") {
          clearInterval(pollTimer);
          goBtn.disabled = false; pasteBtn.disabled = false;
          $("prog").className = "prog";
          note("err", j.message || "تعذّر التحميل.", j.raw || "");
        }
      }).catch(function () {});
    }, 700);
  }

  var SHARE_MAX = 60 * 1048576;
  var SHARE_LABEL = "حفظ بالمعرض أو مشاركة";
  var shareFileObj = null, shareJobId = null, sharePending = false;
  var shareProgress = 0, shareTotal = 0;

  function isIOS() {
    return /iPad|iPhone|iPod/.test(navigator.userAgent) ||
           (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  }

  function setShareIdle() {
    var sh = $("share");
    sh.disabled = false;
    sh.textContent = SHARE_LABEL;
  }

  // Fetch the finished file in the background, so a later tap can call
  // navigator.share() immediately, inside the user gesture.
  function shareMime(name) {
    var n = (name || "").toLowerCase();
    if (n.endsWith(".mp4")) { return "video/mp4"; }
    if (n.endsWith(".m4v")) { return "video/x-m4v"; }
    if (n.endsWith(".mov")) { return "video/quicktime"; }
    if (n.endsWith(".mp3")) { return "audio/mpeg"; }
    return "";
  }

  function hideShare(reason) {
    shareFileObj = null; shareJobId = null; sharePending = false;
    $("share").className = "wide";
    if (reason) {
      var h = $("hint");
      h.className = "hint show";
      h.textContent = reason;
    }
  }

  function prepareShare(id, name, tok) {
    shareFileObj = null; shareJobId = id; sharePending = false;
    shareProgress = 0; shareTotal = 0;
    var mime = shareMime(name);
    if (!mime) { hideShare("صيغة الملف ما بتنفتح بالمعرض على الجوال. اضغط «حفظ على الجهاز»، أو اضغط مطوّل على الفيديو واختار «حفظ بالفيديو»."); return; }
    fetch("/api/file?id=" + id + tok)
      .then(function (r) {
        var total = parseInt(r.headers.get("Content-Length") || "0", 10);
        shareTotal = total;
        var ctype = r.headers.get("Content-Type") || "video/mp4";
        if (!r.body || !r.body.getReader) {
          return r.blob().then(function (b) { return new Blob([b], { type: ctype }); });
        }
        var reader = r.body.getReader(), chunks = [], got = 0;
        function pump() {
          return reader.read().then(function (res) {
            if (res.done) { return new Blob(chunks, { type: ctype }); }
            chunks.push(res.value);
            got += res.value.length;
            if (total > 0) {
              shareProgress = Math.min(99, Math.round(got * 100 / total));
              if (sharePending) { $("share").textContent = "لحظة... " + shareProgress + "%"; }
            }
            return pump();
          });
        }
        return pump();
      })
      .then(function (blob) {
        if (shareJobId !== id) { return; }
        var f = null;
        try { f = new File([blob], name, { type: mime }); } catch (e) { f = null; }
        if (!f || !navigator.canShare || !navigator.canShare({ files: [f] })) {
          hideShare("هالمتصفح ما بيسمح بمشاركة الفيديو من الصفحة. اضغط مطوّل على الفيديو فوق واختار «حفظ بالفيديو».");
          return;
        }
        shareFileObj = f;
        shareProgress = 100;
        if (sharePending) {
          sharePending = false;
          setShareIdle();
          $("share").textContent = "خلص التجهيز، اضغط للمشاركة";
          note("ok", "الملف صار جاهز، اضغط الزر مرة تانية وبتفتح قائمة المشاركة.", "");
        }
      })
      .catch(function () {
        if (sharePending) {
          sharePending = false; setShareIdle();
          note("err", "تعذّر تجهيز الملف للمشاركة. استعمل «حفظ على الجهاز».");
        }
      });
  }

  function openShareSheet(f) {
    setShareIdle();
    navigator.share({ files: [f], title: f.name }).then(function () {
      note("ok", "إذا القائمة ما عرضت «حفظ الفيديو»، اضغط مطوّل على الفيديو فوق واختار «حفظ بالفيديو».", "");
    }).catch(function (e) {
      if (e && e.name === "AbortError") { return; }   // user closed the sheet
      note("err", "المشاركة ما بتشتغل على هالمتصفح. اضغط مطوّل على الفيديو فوق واختار «حفظ بالفيديو»، أو استعمل «حفظ على الجهاز».");
    });
  }

  function onShareClick() {
    if (shareFileObj) { openShareSheet(shareFileObj); return; }   // synchronous, gesture intact
    if (shareJobId) {
      sharePending = true;
      var sh = $("share");
      sh.disabled = true;
      sh.textContent = "لحظة... " + shareProgress + "%";
      setTimeout(function () {
        if (sharePending) {
          sharePending = false;
          setShareIdle();
          note("err", "الملف لسا ما جهز. جرّب الزر مرة تانية بعد ثانية، أو اضغط مطوّل على الفيديو واختار «حفظ بالفيديو».");
        }
      }, 25000);
      return;
    }
    note("err", "الملف كبير على المشاركة. اضغط مطوّل على الفيديو واختار «حفظ بالفيديو»، أو استعمل «حفظ على الجهاز».");
  }

  goBtn.onclick = function () { start(input.value.trim()); };
  pasteBtn.onclick = function () {
    if (navigator.clipboard && navigator.clipboard.readText) {
      navigator.clipboard.readText().then(function (txt) {
        txt = (txt || "").trim();
        if (!/^https?:\/\//i.test(txt)) { note("err", "الحافظة ما فيها رابط."); return; }
        input.value = txt;
        start(txt);
      }).catch(function () {
        note("err", "المتصفح منع القراءة من الحافظة. الصق الرابط يدوياً والصق زر تحميل.");
        input.focus();
      });
    } else {
      note("err", "المتصفح ما بيدعم اللصق التلقائي. الصق الرابط يدوياً.");
      input.focus();
    }
  };
  input.addEventListener("keydown", function (e) { if (e.key === "Enter") start(input.value.trim()); });
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
