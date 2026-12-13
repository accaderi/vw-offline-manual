#!/usr/bin/env python3
"""
Offline manual - a simple app around vw_manual_to_pdf.py.

Start:  python app.py            (opens in your browser)
        python app.py --out-dir ./manuals --no-browser --port 8765

A local web server (127.0.0.1 only) with one page: enter a VIN or link, follow the progress,
open the finished files, and see earlier manuals with update checks.
"""
import argparse
import html
import asyncio
import json
import os
import platform
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
import urllib.request
from urllib.parse import urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import vw_manual_to_pdf as core

try:   # written by the release build (.github/workflows/build.yml); missing when run from source
    from _version import __version__ as APP_VERSION
except ImportError:
    APP_VERSION = "dev"
REPO = "accaderi/vw-offline-manual"

VIN_RE = core.VIN_RE
TOKEN = secrets.token_urlsafe(24)   # every request must carry this (so other websites cannot drive the app)

# Share of each stage in the overall progress (%)
STAGES = [("setup", 0, 3), ("open", 3, 8), ("tree", 8, 9), ("token", 9, 11), ("topics", 11, 42), ("links", 42, 45),
          ("images", 45, 75), ("pdf", 75, 99), ("done", 100, 100)]

state_lock = threading.Lock()
last_seen = time.monotonic()   # last sign of life from the page (if the tab was closed, the server stops)
IDLE_EXIT = 180                # seconds; a background tab still polls at least once a minute
job = {"running": False, "stage": None, "message": "", "done": None, "total": None, "percent": 0, "error": None,
       "result": None, "input": None}


def default_out_dir():
    docs = Path.home() / "Documents"
    return (docs if docs.is_dir() else Path.home()) / "VW manuals"


def set_job(**kw):
    with state_lock:
        job.update(kw)


def on_progress(stage, msg, done=None, total=None):
    lo, hi = next(((a, b) for s, a, b in STAGES if s == stage), (job["percent"], job["percent"]))
    pct = lo + (hi - lo) * (done / total) if done is not None and total else lo
    set_job(stage=stage, message=msg, done=done, total=total,
            percent=max(job["percent"], round(pct, 1)))


def browser_ready():
    """Is any usable browser there: Playwright's own Chromium, or an installed Chrome or Edge?
    Only if none is found does the app download the browser engine."""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            for ch in core.BROWSER_CHANNELS:
                try:
                    p.chromium.launch(headless=True, **({"channel": ch} if ch else {})).close()
                    return True
                except Exception:
                    pass
    except Exception:
        pass
    return False


def _vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v.split("-")[0])[:3])


_release_cache = {}


def latest_release():
    """Newest release on GitHub if it is newer than this app, else None. Only the public
    "latest release" API is asked; nothing is sent. Skipped when running from source."""
    if APP_VERSION == "dev" or APP_VERSION.startswith("0.0.0"):
        return None
    if "r" not in _release_cache:
        try:
            req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                         headers={"Accept": "application/vnd.github+json",
                                                  "User-Agent": "vw-offline-manual"})
            j = json.loads(urllib.request.urlopen(req, timeout=8, context=core.ssl_context()).read())
            tag = (j.get("tag_name") or "").lstrip("v")
            _release_cache["r"] = ({"version": tag, "url": j.get("html_url")}
                                   if tag and _vtuple(tag) > _vtuple(APP_VERSION) else None)
        except Exception:
            return None   # offline etc.: try again next time
    return _release_cache["r"]


def playwright_cli():
    """Command for Playwright's bundled driver. Works as a script and in a frozen (PyInstaller) app,
    where "python -m playwright" is not available."""
    from playwright._impl._driver import compute_driver_executable, get_driver_env
    exe = compute_driver_executable()
    return (list(exe) if isinstance(exe, (tuple, list)) else [exe]), get_driver_env()


def install_browser():
    set_job(stage="setup", message="Downloading the browser engine (first run only, ~100 MB)...")
    cmd, env = playwright_cli()
    # the headless shell is enough (smaller than full Chromium); fall back to full Chromium
    for extra in (["--only-shell"], []):
        r = subprocess.run(cmd + ["install", *extra, "chromium"], env=env, capture_output=True, text=True)
        if r.returncode == 0:
            return
    raise core.ManualError("Could not download the browser engine: " + (r.stderr or r.stdout)[-400:])


def run_job(source, out_dir):
    try:
        if not browser_ready():
            install_browser()
        info = asyncio.run(core.generate(
            source.get("vin"), source.get("url"), out_dir=str(out_dir),
            country=source.get("country"), headless=True, progress=on_progress,
            full_images=bool(source.get("full_images")), manual_lang=source.get("manual_lang")))
        set_job(running=False, stage="done", percent=100, result=info, message="")
    except core.ManualError as e:
        set_job(running=False, error=str(e))
    except Exception as e:
        traceback.print_exc()
        set_job(running=False, error=f"Unexpected error: {e}")


def list_manuals(out_dir):
    items = []
    for j in sorted(Path(out_dir).glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            info = json.loads(j.read_text(encoding="utf-8"))
        except Exception:
            continue
        pdf, htm = j.with_suffix(".pdf"), j.with_suffix(".html")
        if not pdf.exists() and not htm.exists():
            continue
        items.append({
            "name": j.stem, "model": info.get("model"), "edition": info.get("edition"),
            "ident": info.get("ident"), "ident_label": info.get("ident_label"),
            "created": info.get("created"), "source": info.get("source"), "lang": info.get("lang"),
            "pdf": pdf.exists(), "html": htm.exists(),
            "size_mb": round(sum(p.stat().st_size for p in (pdf, htm) if p.exists()) / 1e6),
        })
    return items


def system_env():
    """Environment for launching system programs. A packaged (PyInstaller) app points
    LD_LIBRARY_PATH at its own libraries; programs such as xdg-open then fail silently, so restore
    the original value (PyInstaller keeps it in LD_LIBRARY_PATH_ORIG)."""
    env = os.environ.copy()
    if getattr(sys, "frozen", False):
        for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
            orig = env.pop(var + "_ORIG", None)
            if orig is not None:
                env[var] = orig
            else:
                env.pop(var, None)
    return env


def open_path(p):
    p = str(p)
    if platform.system() == "Windows":
        os.startfile(p)  # noqa: S606 (opening a local file)
    elif platform.system() == "Darwin":
        subprocess.Popen(["open", p], env=system_env())
    else:
        subprocess.Popen(["xdg-open", p], env=system_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def parse_input(text, country):
    """Input box -> source (VIN or link), or an error key if invalid."""
    t = (text or "").strip()
    if re.match(r"^https?://", t, re.I):
        host = urlparse(t).hostname or ""
        if not re.search(r"(^|\.)(volkswagen|vw)\.", host):
            return None, "not_vw"
        return {"url": t}, None
    v = re.sub(r"\s+", "", t).upper()
    if VIN_RE.match(v):
        return {"vin": v, "country": country or "hu"}, None
    return None, "invalid"


class Handler(BaseHTTPRequestHandler):
    out_dir = default_out_dir()

    def log_message(self, *a):   # quiet console
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "json" in ctype else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass   # the page was reloaded or closed while we answered: nothing to do

    def _authorized(self):
        return secrets.compare_digest(self.headers.get("X-App-Token", ""), TOKEN)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def _manual_file(self, name, kind):
        # only files inside the output folder (no ../ or other paths)
        if not re.fullmatch(r"[\w.\-]+", name or ""):
            return None
        base = Path(self.out_dir)
        p = base if kind == "folder" else base / f"{name}.{kind}"
        return p if p.exists() else None

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/?"):
            opts = "".join(f'<option value="{k}">{html.escape(name)}</option>'
                           for k, (_, name) in sorted(core.MANUAL_LANGS.items(), key=lambda x: x[1][1]))
            page = APP_HTML.replace("__LANG_OPTIONS__", opts).replace("__TOKEN__", TOKEN).replace(
                "__OUTDIR__", html.escape(str(self.out_dir)))
            return self._send(200, page.encode(), "text/html")
        if self.path == "/api/version":
            if not self._authorized():
                return self._send(403, {"error": "forbidden"})
            return self._send(200, {"current": APP_VERSION, "latest": latest_release()})
        if self.path == "/api/state":
            if not self._authorized():
                return self._send(403, {"error": "forbidden"})
            global last_seen
            last_seen = time.monotonic()
            with state_lock:
                j = dict(job)
            return self._send(200, {"job": j, "manuals": list_manuals(self.out_dir),
                                    "out_dir": str(self.out_dir)})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._authorized():
            return self._send(403, {"error": "forbidden"})
        b = self._body()
        if self.path == "/api/start":
            with state_lock:
                if job["running"]:
                    return self._send(409, {"error": "busy"})
            src = b.get("source")
            if not src:
                src, err = parse_input(b.get("input"), b.get("country"))
                if err:
                    return self._send(400, {"error": err})
                if b.get("full_images"):
                    src["full_images"] = True
                if b.get("manual_lang") in core.MANUAL_LANGS:
                    src["manual_lang"] = b["manual_lang"]
            Path(self.out_dir).mkdir(parents=True, exist_ok=True)
            set_job(running=True, stage="setup", message="", done=None, total=None, percent=0, error=None, result=None,
                    input=src.get("vin") or src.get("url"))
            threading.Thread(target=run_job, args=(src, self.out_dir), daemon=True).start()
            return self._send(200, {"ok": True})
        if self.path == "/api/quit":
            with state_lock:
                if job["running"]:
                    return self._send(409, {"error": "busy"})
            self._send(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if self.path == "/api/open":
            p = self._manual_file(b.get("name"), b.get("kind"))
            if not p:
                return self._send(404, {"error": "not found"})
            open_path(p)
            return self._send(200, {"ok": True})
        if self.path == "/api/check":
            p = self._manual_file(b.get("name"), "json")
            if not p:
                return self._send(404, {"error": "not found"})
            info = json.loads(p.read_text(encoding="utf-8"))
            cur = core.check_edition(info)
            return self._send(200, {"saved": info.get("edition"), "current": cur,
                                    "newer": bool(cur and cur != info.get("edition"))})
        self._send(404, {"error": "not found"})


APP_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Offline Manual</title>
<style>
:root{--ink:#1b1e24;--muted:#5b6472;--navy:#001e50;--accent:#0040c5;--line:#dde2ea;--soft:#f3f5f9;
  --card:#fff;--bg:#eef1f6;--ok:#13804a;--err:#c42b1c;--warn:#e05206;
  --font:"Inter","Segoe UI","Noto Sans","Helvetica Neue",Arial,sans-serif;color-scheme:light}
@media (prefers-color-scheme:dark){:root{--ink:#e7eaf0;--muted:#9aa3b2;--navy:#9fbaff;--accent:#7ea2ff;
  --line:#2b3242;--soft:#1b2130;--card:#151a24;--bg:#0d1118;--ok:#4cc38a;--err:#ff7a6b;color-scheme:dark}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 var(--font)}
.wrap{max-width:760px;margin:0 auto;padding:36px 16px 80px}
header{margin-bottom:22px;position:relative}
header .k,header h1{margin-right:200px}   /* room for the EN/HU and Quit buttons; the subtitle uses the full width */
.hdr{position:absolute;right:0;top:0;display:flex;gap:8px;align-items:center}
.langsw{display:flex;border:1px solid var(--line);border-radius:10px;overflow:hidden}
.langsw button{background:var(--card);color:var(--muted);border:0;border-radius:0;padding:7px 10px;font-size:12.5px}
.langsw button.on{background:var(--navy);color:#fff}
@media (max-width:560px){header{padding-top:46px} header .k,header h1{margin-right:0}}
.lib .item.new{background:var(--soft);margin:0 -12px;padding:14px 12px;border-radius:12px;border-top-color:transparent}
.appupd{border-color:var(--accent);background:var(--soft)} .appupd a{margin-left:6px;color:var(--accent);font-weight:600}
.stopped h2{margin:0 0 6px;color:var(--navy)} .stopped p{margin:4px 0;color:var(--muted)}
header .k{font-size:12px;letter-spacing:.12em;text-transform:uppercase;color:var(--accent);font-weight:600}
header h1{margin:4px 0 2px;font-size:30px;line-height:1.15;color:var(--navy);letter-spacing:-.01em}
header p{margin:0;color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:22px;margin-bottom:16px;
  box-shadow:0 1px 2px rgba(0,0,0,.04)}
.row{display:flex;gap:10px;flex-wrap:wrap}
.field{flex:1 1 320px;position:relative}
input,select{width:100%;font:inherit;font-size:16px;padding:12px 14px;border:1px solid var(--line);
  border-radius:12px;background:var(--card);color:var(--ink);outline:none}
input:focus,select:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(0,64,197,.15)}
select{flex:0 0 190px;width:auto}
#inp{padding-right:44px}
.clear{position:absolute;right:6px;top:50%;transform:translateY(-50%);width:34px;height:34px;padding:0;
  border-radius:50%;background:transparent;color:var(--muted);font-size:20px;line-height:1}
.clear:hover{background:var(--soft);color:var(--ink)}
.status{margin:8px 2px 0;font-size:13.5px;font-weight:600;min-height:1.4em}
.status.ok{color:var(--ok)} .status.warn{color:var(--warn)} .status.bad{color:var(--err)}
button{font:inherit;font-weight:600;border:0;border-radius:12px;padding:12px 20px;cursor:pointer;
  background:var(--navy);color:#fff}
@media (prefers-color-scheme:dark){button{background:#2f5bd3}}
button:disabled{opacity:.5;cursor:default}
button.ghost{background:var(--soft);color:var(--ink);border:1px solid var(--line);padding:8px 12px;font-size:13.5px}
button.ghost:hover{border-color:var(--accent)}
.go{margin-top:12px;width:100%;font-size:16px;padding:14px}
.opts{display:flex;flex-wrap:wrap;gap:4px 22px;align-items:center}
.opt select{flex:none;width:auto;font-size:13.5px;padding:5px 8px;border-radius:8px}
.opt{display:flex;align-items:center;gap:8px;margin:10px 2px 0;font-size:13.5px;color:var(--muted);cursor:pointer;width:fit-content}
.opt input{width:16px;height:16px;margin:0;padding:0;accent-color:var(--navy)}
.hint{margin:12px 2px 0;color:var(--muted);font-size:13.5px}
details.help{margin-top:6px;font-size:13.5px;color:var(--muted)}
details.help summary{cursor:pointer;color:var(--accent);display:inline}
details.help ol{margin:8px 0;padding-left:20px} details.help li{margin:4px 0}
details.help b{color:var(--ink)}
.bar{height:10px;border-radius:99px;background:var(--soft);overflow:hidden;margin:14px 0 8px}
.bar i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--accent),#3a7bff);
  border-radius:99px;transition:width .4s}
.steps{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.steps span{font-size:12.5px;padding:4px 10px;border-radius:99px;background:var(--soft);color:var(--muted)}
.steps span.on{background:var(--navy);color:#fff} .steps span.done{color:var(--ok)}
.msg{font-size:13.5px;color:var(--muted);min-height:1.5em}
.result h2,.lib h2{margin:0 0 4px;font-size:18px;color:var(--navy)}
.err{border-color:var(--err);color:var(--err)}
.lib .item{display:flex;gap:14px;align-items:center;justify-content:space-between;flex-wrap:wrap;
  padding:14px 0;border-top:1px solid var(--line)}
.lib .item:first-of-type{border-top:0}
.lib .t b{display:block;color:var(--ink)} .lib .t small{color:var(--muted)}
.acts{display:flex;gap:6px;flex-wrap:wrap;margin-top:12px}.lib .acts{margin-top:0}
.upd{font-size:13px;margin-top:4px} .upd.new{color:var(--warn);font-weight:600} .upd.ok{color:var(--ok)}
footer{color:var(--muted);font-size:12.5px;margin-top:26px;line-height:1.5}
footer code{font-size:12px}
[hidden]{display:none!important}
</style></head><body><div class="wrap">
<header><div class="hdr"><div class="langsw" role="group" aria-label="Language"><button type="button" data-lang="en">EN</button><button type="button" data-lang="hu">HU</button></div>
<button class="ghost quit" id="quit" type="button" data-t="quit" data-tt="quitTip"></button></div>
<div class="k" data-t="kicker"></div><h1 data-t="title"></h1><p data-t="sub"></p></header>

<section class="card">
  <div class="row">
    <div class="field"><input id="inp" autocomplete="off" spellcheck="false" data-tp="placeholder">
      <button class="clear" id="clear" type="button" hidden data-tt="clearTip">×</button></div>
    <select id="country" hidden data-tt="countryTip">
      <option value="hu">Magyarország</option><option value="de">Deutschland</option>
      <option value="at">Österreich</option><option value="ch">Schweiz</option>
      <option value="uk">United Kingdom</option><option value="ie">Ireland</option>
      <option value="pl">Polska</option><option value="cz">Česko</option><option value="sk">Slovensko</option>
      <option value="ro">România</option><option value="es">España</option><option value="it">Italia</option>
      <option value="fr">France</option><option value="nl">Nederland</option></select>
  </div>
  <div class="status" id="status"></div>
  <button class="go" id="go" disabled data-t="start" data-tt="startTip"></button>
  <div class="opts">
    <label class="opt" data-tt="langTip"><span data-t="mlang"></span>
      <select id="mlang"><option value="" data-t="mlangDefault"></option>__LANG_OPTIONS__</select></label>
    <label class="opt" data-tt="fullTip"><input type="checkbox" id="full"> <span data-t="full"></span></label>
  </div>
  <p class="hint" data-t="hint"></p>
  <details class="help"><summary data-t="howTo"></summary><div data-th="helpBody"></div></details>
</section>

<section class="card" id="prog" hidden>
  <div class="msg" id="pmsg"></div>
  <div class="bar"><i id="pbar"></i></div>
  <div class="steps" id="steps"></div>
</section>

<section class="card result" id="res" hidden></section>

<section class="card appupd" id="appupd" hidden><b data-t="appNew"></b> <span id="appnewv"></span>
  <a id="appnewlink" target="_blank" rel="noopener" data-t="appGet"></a></section>

<section class="card stopped" id="stopped" hidden><h2 data-t="stopped"></h2><p data-t="stoppedBody"></p></section>

<section class="card lib" id="lib" hidden><h2 data-t="library"></h2><div id="items"></div></section>

<footer><span data-t="disclaimer"></span><br><span data-t="saved"></span> <code>__OUTDIR__</code>
<br><span data-t="version"></span> <span id="ver"></span></footer>
</div>
<script>
const TOKEN = "__TOKEN__";
const T = {
 en: {kicker:"Unofficial tool", title:"Offline owner's manual", sub:"Your Volkswagen digital manual as a printable PDF and an offline web page.",
  placeholder:"VIN (17 characters) or link of the manual page", start:"Download manual",
  startTip:"Downloads the manual from the Volkswagen website and builds the PDF and offline HTML (4–5 min)",
  countryTip:"Volkswagen country website (sets the language)",
  hint:"No VIN? Paste the link of your model's manual page instead.", howTo:"How do I find the link?",
  helpBody:"<ol><li>Open your country's Volkswagen website and find <b>Owner's Manuals</b> (often under Owners / Service).</li><li>Choose <b>Open via model selection</b> → <b>Select model</b>, then pick the model and year.</li><li>When the manual opens, copy the address from the address bar. It contains <b>part-number</b>, for example <b>…/digital-manual?part-number=…</b> or <b>…/manuals.html?part-number-app=…</b>.</li></ol>Examples: UK: Menu → Owners → About My Vehicle → Owner's Manuals. Hungary: Menü → Szerviz és tartozékok → Felhasználói kézikönyv → Megnyitás modellválasztóval.<br>Easiest: search the web for <b>volkswagen owner's manual model selection</b> + your country.",
  vin:"✓ VIN recognised", link:"✓ Manual link recognised", invalid:"Not a valid VIN (17 characters) or link",
  link_unsure:"This Volkswagen link may not be a manual page. You can still try it.",
  not_vw:"This is not a Volkswagen link. Copy the link of the manual page from the Volkswagen website.",
  clearTip:"Clear",
  full:"Original image quality (about 4× larger files)",
  mlang:"Manual language:", mlangDefault:"Same as the website",
  langTip:"The language of the manual. By default it is the language of the Volkswagen country website (or link). Not every manual exists in every language.",
  fullTip:"By default photos are compressed: they stay sharp, and the files are about 30 MB instead of 130 MB. Tick this only if you need the original images.",
  busy:"A download is already running.",
  st:{setup:"Prepare",open:"Open site",tree:"Contents",token:"Access",topics:"Topics",links:"Links",images:"Images",pdf:"PDF",done:"Done"},
  sm:{setup:"Preparing (the first run downloads the browser engine, ~150 MB)…",open:"Opening the Volkswagen manual page…",
      tree:"Reading the table of contents…",token:"Requesting access to the topics…",topics:"Downloading topics",links:"Resolving links between topics",
      images:"Downloading images",pdf:"Building the PDF (this is the longest step)",done:"Done"},
  done:"Ready", openPdf:"Open PDF", openHtml:"Open HTML", folder:"Show folder",
  pdfTip:"Printable PDF with contents and bookmarks", htmlTip:"Opens in your browser, works without internet",
  failed:"Download failed", library:"Your manuals", check:"Check for update", checking:"Checking…",
  upToDate:"Up to date", newer:"New edition available:", update:"Update", unknown:"Could not check right now",
  updateTip:"Download the current edition again (replaces these files)",
  checkTip:"Asks Volkswagen which edition is current (takes a second)",
  created:"created", inList:"Open it below in Your manuals.",
  quit:"Quit app", quitTip:"Stops the app. Your manuals stay in the folder.",
  stopped:"The app is not running", stoppedBody:"You can close this tab. Your manuals are in the folder shown below. To use the app again, start app.py; it opens a new tab.",
  disclaimer:"Not affiliated with Volkswagen AG. The manual content belongs to Volkswagen. For personal use with your own vehicle only.",
  saved:"Files are saved to:", version:"App version", appNew:"A new version of this app is available:", appGet:"Download it →"},
 hu: {kicker:"Nem hivatalos eszköz", title:"Offline kezelési útmutató", sub:"A Volkswagen digitális kézikönyve nyomtatható PDF-ként és internet nélkül is működő weboldalként.",
  placeholder:"Alvázszám (VIN, 17 karakter) vagy a kézikönyv oldal linkje", start:"Kézikönyv letöltése",
  startTip:"Letölti a kézikönyvet a Volkswagen oldaláról, és elkészíti a PDF-et és az offline HTML-t (4–5 perc)",
  countryTip:"Melyik ország Volkswagen oldala (ez adja a nyelvet)",
  hint:"Nincs alvázszám? Másold be helyette a modelled kézikönyv oldalának linkjét.", howTo:"Hogyan találom meg a linket?",
  helpBody:"<ol><li>Nyisd meg a Volkswagen oldalát, és keresd a <b>Felhasználói kézikönyv</b> részt (Menü → Szerviz és tartozékok).</li><li>Válaszd a <b>Megnyitás modellválasztóval</b> → <b>Modell kiválasztása</b> lehetőséget, majd a modellt és az évjáratot.</li><li>Amikor megnyílik a kézikönyv, másold ki a címet a címsorból. Benne van, hogy <b>part-number</b>, pl. <b>…/digital-manual?part-number=…</b> vagy <b>…/manuals.html?part-number-app=…</b>.</li></ol>Más országokban hasonló, pl. UK: Menu → Owners → About My Vehicle → Owner's Manuals.<br>Legegyszerűbb: keress rá a weben: <b>volkswagen owner's manual model selection</b> + ország.",
  vin:"✓ Alvázszám felismerve", link:"✓ Kézikönyv link felismerve", invalid:"Nem érvényes alvázszám (17 karakter) vagy link",
  link_unsure:"Ez a Volkswagen link lehet, hogy nem kézikönyv oldal. Azért megpróbálhatod.",
  not_vw:"Ez nem Volkswagen link. Másold ki a kézikönyv oldal linkjét a Volkswagen weboldaláról.",
  clearTip:"Törlés",
  full:"Eredeti képminőség (kb. 4× nagyobb fájlok)",
  mlang:"A kézikönyv nyelve:", mlangDefault:"A weboldal nyelve",
  langTip:"A kézikönyv nyelve. Alapból a Volkswagen országoldal (vagy a link) nyelve. Nem minden kézikönyv létezik minden nyelven.",
  fullTip:"Alapból a fotók tömörítve kerülnek bele: élesek maradnak, a fájlok kb. 30 MB-osak 130 MB helyett. Csak akkor jelöld be, ha az eredeti képekre van szükséged.",
  busy:"Már fut egy letöltés.",
  st:{setup:"Előkészítés",open:"Oldal",tree:"Tartalom",token:"Hozzáférés",topics:"Témák",links:"Linkek",images:"Képek",pdf:"PDF",done:"Kész"},
  sm:{setup:"Előkészítés (első alkalommal a böngésző-motor letöltése, ~150 MB)…",open:"A Volkswagen kézikönyv oldal megnyitása…",
      tree:"A tartalomjegyzék beolvasása…",token:"Hozzáférés kérése a témákhoz…",topics:"Témák letöltése",links:"A témák közötti linkek feloldása",
      images:"Képek letöltése",pdf:"A PDF elkészítése (ez a leghosszabb lépés)",done:"Kész"},
  done:"Elkészült", openPdf:"PDF megnyitása", openHtml:"HTML megnyitása", folder:"Mappa",
  pdfTip:"Nyomtatható PDF tartalomjegyzékkel és könyvjelzőkkel", htmlTip:"A böngészőben nyílik meg, internet nélkül is működik",
  failed:"A letöltés nem sikerült", library:"Kézikönyveid", check:"Frissítés keresése", checking:"Ellenőrzés…",
  upToDate:"Naprakész", newer:"Új kiadás érhető el:", update:"Frissítés", unknown:"Most nem sikerült ellenőrizni",
  updateTip:"Az aktuális kiadás újbóli letöltése (lecseréli ezeket a fájlokat)",
  checkTip:"Megkérdezi a Volkswagentől, melyik az aktuális kiadás (egy másodperc)",
  created:"készült", inList:"Lent, a Kézikönyveid között nyithatod meg.",
  quit:"Kilépés", quitTip:"Leállítja az alkalmazást. A kézikönyvek a mappában maradnak.",
  stopped:"Az alkalmazás nem fut", stoppedBody:"Ezt a fület bezárhatod. A kézikönyvek a lent látható mappában vannak. Újbóli használathoz indítsd el az app.py-t, az új fület nyit.",
  disclaimer:"Nem áll kapcsolatban a Volkswagen AG-vel. A kézikönyv tartalma a Volkswagen tulajdona. Csak saját járműhöz, személyes használatra.",
  saved:"A fájlok helye:", version:"Alkalmazás verzió", appNew:"Elérhető az alkalmazás új verziója:", appGet:"Letöltés →"}
};
// English by default; the EN/HU switch is remembered in this browser
let LANG = "en";
try { if (T[localStorage.getItem("appLang")]) LANG = localStorage.getItem("appLang"); } catch (e) {}
const L = T[LANG];
document.documentElement.lang = LANG;
document.querySelectorAll(".langsw button").forEach(b => {
  b.classList.toggle("on", b.dataset.lang === LANG);
  b.addEventListener("click", () => { try { localStorage.setItem("appLang", b.dataset.lang); } catch (e) {} location.reload(); });
});
document.querySelectorAll("[data-t]").forEach(e => e.textContent = L[e.dataset.t]);
document.querySelectorAll("[data-th]").forEach(e => e.innerHTML = L[e.dataset.th]);
document.querySelectorAll("[data-tp]").forEach(e => e.placeholder = L[e.dataset.tp]);
document.querySelectorAll("[data-tt]").forEach(e => e.title = L[e.dataset.tt]);
if (L === T.hu) document.title = "Offline kézikönyv";

const $ = s => document.querySelector(s);
const api = async (path, body) => {
  let r;
  try {
    r = await fetch(path, {method: body ? "POST" : "GET", headers: {"X-App-Token": TOKEN, "Content-Type": "application/json"},
                           body: body ? JSON.stringify(body) : undefined});
  } catch (e) { return [0, {}]; }   // the server is not running
  return [r.status, await r.json().catch(() => ({}))];
};
const VIN = /^[A-HJ-NPR-Z0-9]{17}$/;
function detect() {
  const v = $("#inp").value.trim(), st = $("#status");
  let kind = null;
  if (/^https?:\/\//i.test(v)) {
    let host = ""; try { host = new URL(v).hostname; } catch (e) {}
    if (!/(^|\.)(volkswagen|vw)\./i.test(host)) kind = "not_vw";
    else kind = /digital-manual|manuals?\b|part-number|vin(-app)?=/i.test(v) ? "link" : "link_unsure";
  } else if (v) kind = VIN.test(v.replace(/\s+/g, "").toUpperCase()) ? "vin" : (v.length >= 17 ? "invalid" : null);
  st.textContent = kind ? L[kind] : "";
  st.className = "status " + ({vin: "ok", link: "ok", link_unsure: "warn"}[kind] || "bad");
  $("#clear").hidden = !v;
  $("#country").hidden = kind !== "vin";
  $("#go").disabled = running || !["vin", "link", "link_unsure"].includes(kind);
}
$("#clear").addEventListener("click", () => { $("#inp").value = ""; detect(); $("#inp").focus(); });
$("#inp").addEventListener("input", detect);
$("#inp").addEventListener("keydown", e => { if (e.key === "Enter" && !$("#go").disabled) start(); });
$("#go").addEventListener("click", () => start());

let running = false, timer = null;
async function start(source) {
  const body = source ? {source} : {input: $("#inp").value, country: $("#country").value, full_images: $("#full").checked, manual_lang: $("#mlang").value};
  const [code, r] = await api("/api/start", body);
  if (code !== 200) { showError(L[r.error] || r.error); return; }
  $("#res").hidden = true; poll();
}
function stepsHtml(stage) {
  const order = ["setup","open","tree","token","topics","links","images","pdf"];
  const i = order.indexOf(stage);
  return order.map((s, k) => `<span class="${k < i || stage === "done" ? "done" : k === i ? "on" : ""}">${k < i || stage === "done" ? "✓ " : ""}${L.st[s]}</span>`).join("");
}
function esc(s) { const d = document.createElement("div"); d.textContent = s ?? ""; return d.innerHTML.replace(/"/g, "&quot;"); }
function showError(msg) {
  const r = $("#res"); r.hidden = false; r.classList.add("err");
  r.innerHTML = `<h2>${esc(L.failed)}</h2><div>${esc(msg)}</div>`;
}
function acts(name, pdf, html, extra = "") {
  return `<div class="acts">${pdf ? `<button class="ghost" data-open="pdf" data-name="${esc(name)}" title="${esc(L.pdfTip)}">${esc(L.openPdf)}</button>` : ""}`
    + `${html ? `<button class="ghost" data-open="html" data-name="${esc(name)}" title="${esc(L.htmlTip)}">${esc(L.openHtml)}</button>` : ""}`
    + `<button class="ghost" data-open="folder" data-name="${esc(name)}">${esc(L.folder)}</button>${extra}</div>`;
}
document.addEventListener("click", async e => {
  const o = e.target.closest("[data-open]");
  if (o) { api("/api/open", {name: o.dataset.name, kind: o.dataset.open}); return; }
  const c = e.target.closest("[data-check]");
  if (c) checkOne(c.dataset.check);
});
// Edition checks: by hand (button) or automatically, once per app start for every manual,
// one after the other. Results survive the list refresh.
const checks = {}, sources = {};
let autoChecked = false;
function paintUpd(name) {
  const item = [...document.querySelectorAll("#items .item")].find(x => x.dataset.name === name);
  if (!item) return;
  const out = item.querySelector(".upd"), st = checks[name], btn = item.querySelector("[data-check]");
  out.className = "upd"; out.replaceChildren(); btn.disabled = !!(st && st.kind === "checking");
  if (!st) return;
  if (st.kind === "checking") out.textContent = L.checking;
  else if (st.kind === "unknown") out.textContent = L.unknown;
  else if (st.kind === "ok") { out.className = "upd ok"; out.textContent = `✓ ${L.upToDate} (${st.current})`; }
  else {
    out.className = "upd new"; out.append(`${L.newer} ${st.current} `);
    const b = document.createElement("button"); b.className = "ghost"; b.textContent = L.update; b.title = L.updateTip;
    b.onclick = () => start(sources[name] || {}); out.append(b);
  }
}
async function checkOne(name) {
  checks[name] = {kind: "checking"}; paintUpd(name);
  const [code, r] = await api("/api/check", {name});
  checks[name] = code === 200 && r.current ? {kind: r.newer ? "new" : "ok", current: r.current} : {kind: "unknown"};
  paintUpd(name);
}
async function autoCheck(items) {
  if (autoChecked || !items.length) return;
  autoChecked = true;
  for (const m of items) if (!checks[m.name]) await checkOne(m.name);
}
function renderLib(items) {
  $("#lib").hidden = !items.length;
  items.forEach(m => sources[m.name] = m.source || {});
  $("#items").innerHTML = items.map(m => `<div class="item${m.name === fresh ? " new" : ""}" data-name="${esc(m.name)}"><div class="t"><b>${esc(m.model || m.name)}</b>
    <small>${esc(m.ident_label || "")} ${esc(m.ident || "")} · ${esc(m.edition || "")} · ${esc((m.lang || "").toUpperCase())} · ${esc(L.created)} ${esc((m.created || "").slice(0, 10))} · ${m.size_mb} MB</small>
    <div class="upd"></div></div>${acts(m.name, m.pdf, m.html,
      `<button class="ghost" data-check="${esc(m.name)}" title="${esc(L.checkTip)}">${esc(L.check)}</button>`)}</div>`).join("");
  items.forEach(m => paintUpd(m.name));
  autoCheck(items);
}
let lastLib = "", fails = 0, fresh = null;
function stopped() {
  clearTimeout(timer);
  document.querySelectorAll(".wrap > section").forEach(x => x.hidden = x.id !== "stopped");
  $("#quit").hidden = true;
}
$("#quit").addEventListener("click", async () => {
  const [code, r] = await api("/api/quit", {});
  if (code === 409) { showError(L.busy); return; }
  stopped();
});
async function poll() {
  clearTimeout(timer);
  const [code, s] = await api("/api/state");
  if (code !== 200) {
    // 0: not running; 403: the app was restarted (new token, this tab is stale)
    if (code === 0 || code === 403) { if (++fails >= 2) return stopped(); }
    timer = setTimeout(poll, 2000); return;
  }
  fails = 0;
  const j = s.job; running = j.running;
  const lib = JSON.stringify(s.manuals); if (lib !== lastLib) { lastLib = lib; renderLib(s.manuals); }
  $("#prog").hidden = !j.running;
  if (j.running) {
    const n = j.total ? (j.stage === "pdf" ? ` (${j.done + 1}/${j.total})` : ` (${j.done}/${j.total})`) : "";
    $("#pmsg").textContent = (L.sm[j.stage] || "…") + n + ` · ${Math.round(j.percent)}%`;
    $("#pbar").style.width = j.percent + "%";
    $("#steps").innerHTML = stepsHtml(j.stage);
  }
  if (!j.running && j.error) showError(j.error);
  if (!j.running && j.result) {
    const r = j.result, name = r.pdf.split(/[\\/]/).pop().replace(/\.pdf$/, "");
    const box = $("#res"); box.hidden = false; box.classList.remove("err");
    box.innerHTML = `<h2>✓ ${esc(L.done)}: ${esc(r.model || name)}</h2><div class="msg">${esc(r.ident_label)} ${esc(r.ident)} · ${esc(r.edition || "")} · ${esc(L.inList)}</div>`;
    if (fresh !== name) { fresh = name; delete checks[name]; renderLib(s.manuals); }   // just downloaded: up to date
  }
  detect();
  timer = setTimeout(poll, j.running ? 700 : 4000);
}
poll();
api("/api/version").then(([code, v]) => {   // own version; banner if GitHub has a newer release
  if (code !== 200) return;
  $("#ver").textContent = v.current;
  if (v.latest) { $("#appnewv").textContent = v.latest.version; $("#appnewlink").href = v.latest.url; $("#appupd").hidden = false; }
});
</script></body></html>
"""


def main():
    ap = argparse.ArgumentParser(description="Offline manual app (local web page)")
    ap.add_argument("--out-dir", default=str(default_out_dir()), help="folder for the manuals")
    ap.add_argument("--port", type=int, default=0, help="local port (0 = any free port)")
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser")
    args = ap.parse_args()
    Handler.out_dir = Path(args.out_dir).expanduser().resolve()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print(f"Offline manual: {url}\nManuals folder: {Handler.out_dir}\n"
          f"Stop: the Quit button on the page, Ctrl+C, or close the tab (stops after about {IDLE_EXIT // 60} minutes)")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    def watchdog():
        # stop when the page is gone (tab closed) and no download is running
        while True:
            time.sleep(10)
            with state_lock:
                busy = job["running"]
            if not busy and time.monotonic() - last_seen > IDLE_EXIT:
                print("The page was closed, stopping the app.")
                srv.shutdown()
                return
    threading.Thread(target=watchdog, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    print("Stopped.")


if __name__ == "__main__":
    main()
