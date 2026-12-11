#!/usr/bin/env python3
"""
Deadlock Source Ledger: local app.

    python app.py        (or double-click start.bat on Windows)

Opens a page in your browser that lists every .dem in the `replays` folder.
Pick a replay, then a hero. Parsed results are cached in `.cache`, so reopening
a replay is instant. Everything stays on your machine (127.0.0.1 only).
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import threading
import traceback
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import deadlock_breakdown as db

ROOT = Path(__file__).resolve().parent
REPLAYS = ROOT / "replays"
CACHE = ROOT / ".cache"
OVERRIDES = ROOT / "overrides.json"
ICONS = ROOT / "icons"
FONTS = ROOT / "fonts"
# Tried in order; the first that answers is used. LEDGER_ASSETS_URL overrides the list.
ASSET_SOURCES = [
    ("https://assets.deadlock-api.com", "/v2/heroes", "/v2/items"),
    ("https://api.deadlock-api.com", "/v1/assets/heroes", "/v1/assets/items"),
]
if os.environ.get("LEDGER_ASSETS_URL"):
    ASSET_SOURCES = [(os.environ["LEDGER_ASSETS_URL"], "/v2/heroes", "/v2/items")]
IMAGE_EXT = {".png", ".webp", ".jpg", ".jpeg", ".svg", ".gif"}
FONT_EXT = {".ttf", ".otf", ".woff", ".woff2"}
CACHE_VERSION = 3
PORT = 8765

_parse_lock = threading.Lock()  # one parse at a time keeps memory use sane


def open_demo(path: Path):
    from boon import Demo

    demo = Demo(str(path), preload=False)
    demo.load("damage")
    return demo


def find_replays() -> list[Path]:
    REPLAYS.mkdir(exist_ok=True)
    seen: dict[str, Path] = {}
    for folder in (REPLAYS, ROOT):  # also pick up a .dem left next to the app
        for p in sorted(folder.glob("*.dem")):
            seen.setdefault(p.name, p)
    return list(seen.values())


def resolve(name: str) -> Path:
    if Path(name).name != name or not name.lower().endswith(".dem"):
        raise ValueError("bad file name")
    for p in find_replays():
        if p.name == name:
            return p
    raise FileNotFoundError(name)


def overrides() -> dict:
    return json.loads(OVERRIDES.read_text()) if OVERRIDES.exists() else {}


def cache_path(path: Path, non_hero: bool) -> Path:
    st = path.stat()
    ov = int(OVERRIDES.stat().st_mtime) if OVERRIDES.exists() else 0
    key = f"{path.stem}-{st.st_size}-{int(st.st_mtime)}-{int(non_hero)}-{ov}-v{CACHE_VERSION}.json"
    return CACHE / key


def get_report(name: str, non_hero: bool) -> dict:
    path = resolve(name)
    cp = cache_path(path, non_hero)
    if cp.exists():
        return json.loads(cp.read_text(encoding="utf-8"))
    with _parse_lock:
        if cp.exists():
            return json.loads(cp.read_text(encoding="utf-8"))
        demo = open_demo(path)
        report = db.build_report(demo, overrides(), include_non_hero=non_hero)
        report["file"] = name
        CACHE.mkdir(exist_ok=True)
        cp.write_text(json.dumps(report), encoding="utf-8")
        return report


def replay_list() -> list[dict]:
    out = []
    for p in find_replays():
        st = p.stat()
        out.append({
            "name": p.name,
            "mb": round(st.st_size / 1_048_576, 1),
            "analyzed": cache_path(p, False).exists(),
        })
    return out


def open_folder() -> None:
    REPLAYS.mkdir(exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(REPLAYS)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(REPLAYS)])
    else:
        subprocess.Popen(["xdg-open", str(REPLAYS)])


# --------------------------------------------------------------------------- #
# Icons: downloaded once from the community Deadlock Assets API into ./icons
# --------------------------------------------------------------------------- #
_icon_state = {"running": False, "error": None}


def _fetch(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "source-ledger"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _safe(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", key)


def icon_index() -> dict:
    f = ICONS / "index.json"
    try:
        index = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except Exception:
        index = {}
    index.setdefault("heroes", {})
    index.setdefault("items", {})
    # Icons you drop in by hand also count: icons/heroes/<hero id>.png, icons/items/<internal name>.png
    for kind in ("heroes", "items"):
        folder = ICONS / kind
        if folder.is_dir():
            for img in folder.iterdir():
                if img.suffix.lower() in IMAGE_EXT:
                    index[kind].setdefault(img.stem, f"{kind}/{img.name}")
    return index


def _short(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    if code:
        return f"HTTP {code}"
    return str(getattr(exc, "reason", exc))


def _rows(payload, *keys):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for k in keys + ("data", "results"):
            if isinstance(payload.get(k), list):
                return payload[k]
        return [v for v in payload.values() if isinstance(v, dict)]
    return []


def refresh_icons() -> None:
    if _icon_state["running"]:
        return

    def work():
        _icon_state.update(running=True, error=None)
        try:
            heroes = items = base = None
            errors = []
            for src_base, hero_path, item_path in ASSET_SOURCES:
                try:
                    heroes = _rows(json.loads(_fetch(src_base + hero_path)), "heroes")
                    items = _rows(json.loads(_fetch(src_base + item_path)), "items")
                    base = src_base
                    break
                except Exception as exc:
                    errors.append(f"{urlparse(src_base).netloc}: {_short(exc)}")
            if base is None:
                raise RuntimeError("; ".join(errors))
            jobs = []
            for h in heroes:
                img = h.get("images") or {}
                url = img.get("icon_image_small") or img.get("icon_hero_card")
                if h.get("id") is not None and url:
                    jobs.append(("heroes", str(h["id"]), urljoin(base + "/", url)))
            for it in items:
                url = it.get("image") or it.get("image_webp")
                if it.get("class_name") and url:
                    jobs.append(("items", it["class_name"], urljoin(base + "/", url)))
            for kind in ("heroes", "items"):
                (ICONS / kind).mkdir(parents=True, exist_ok=True)

            def one(job):
                kind, key, url = job
                ext = Path(urlparse(url).path).suffix or ".png"
                rel = f"{kind}/{_safe(key)}{ext}"
                dest = ICONS / rel
                try:
                    if not dest.exists():
                        dest.write_bytes(_fetch(url))
                    return kind, key, rel
                except Exception:
                    return kind, key, None

            index = {"heroes": {}, "items": {}}
            with ThreadPoolExecutor(8) as ex:
                for kind, key, rel in ex.map(one, jobs):
                    if rel:
                        index[kind][key] = rel
            if not index["heroes"] and not index["items"]:
                raise RuntimeError("the asset service returned no usable images")
            (ICONS / "index.json").write_text(json.dumps(index), encoding="utf-8")
        except Exception as exc:
            _icon_state["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            _icon_state["running"] = False

    threading.Thread(target=work, daemon=True).start()


_MIME = {".png": "image/png", ".webp": "image/webp", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".svg": "image/svg+xml",
         ".gif": "image/gif", ".ttf": "font/ttf", ".otf": "font/otf", ".woff": "font/woff", ".woff2": "font/woff2"}


def font_dirs() -> list[Path]:
    """fonts/ first, then the app folder, then any sibling folder whose name starts with 'font' (font, Font, my fonts...)."""
    dirs = [FONTS, ROOT]
    for d in sorted(ROOT.iterdir()):
        if d.is_dir() and d.name.lower().startswith("font") and d not in dirs:
            dirs.append(d)
    return dirs


def find_font(name: str):
    """Exact match first; otherwise any font file whose name starts with the same family
    (catches 'ValvePulp-Bold.ttf.ttf' or a different weight name)."""
    stem = Path(name).name.split("-")[0].split(".")[0].lower()
    for folder in font_dirs():
        exact = folder / Path(name).name
        if exact.is_file():
            return exact
    for folder in font_dirs():
        if folder.is_dir():
            for f in sorted(folder.iterdir()):
                if f.is_file() and f.suffix.lower() in FONT_EXT and f.name.lower().startswith(stem):
                    return f
    return None


_FMT = {".ttf": ("font/ttf", "truetype"), ".otf": ("font/otf", "opentype"), ".woff": ("font/woff", "woff"), ".woff2": ("font/woff2", "woff2")}
_font_css_cache: dict = {}


def font_css() -> str:
    """@font-face rules with the font bytes embedded in the page (data URI), plus the /fonts URL as a backup.
    Embedding means an ad blocker or privacy setting can't block the font as a separate request."""
    rules = []
    for family, fname, weight in (("ValveOccult", "ValveOccult-SemiBold.ttf", "100 900"), ("ValvePulp", "ValvePulp-Bold.ttf", "100 900")):
        f = find_font(fname)
        if not f:
            continue
        key = (str(f), f.stat().st_mtime)
        if key not in _font_css_cache:
            mime, fmt = _FMT.get(f.suffix.lower(), ("font/ttf", "truetype"))
            data = base64.b64encode(f.read_bytes()).decode("ascii")
            _font_css_cache[key] = (f"@font-face {{ font-family: \"{family}\"; font-weight: {weight}; font-display: swap; "
                                    f"src: url(data:{mime};base64,{data}) format(\"{fmt}\"), url(\"/fonts/{fname}\") format(\"{fmt}\"); }}")
        rules.append(_font_css_cache[key])
    return "\n".join(rules)


def font_status() -> dict:
    fams = {"ValveOccult-SemiBold.ttf": "titles", "ValvePulp-Bold.ttf": "body"}
    found = {}
    for fam in fams:
        f = find_font(fam)
        found[fam] = str(f) if f else None
    seen = []
    for folder in font_dirs():
        if folder.is_dir():
            seen += [f.name for f in folder.iterdir() if f.is_file() and f.suffix.lower() in FONT_EXT]
    return {"found": found, "expected_dir": str(FONTS), "font_files_seen": seen}


def static_file(base: Path, rel: str):
    target = (base / rel).resolve()
    if base.resolve() not in target.parents or not target.is_file():
        return None
    return target.read_bytes(), _MIME.get(target.suffix.lower(), "application/octet-stream")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):  # keep the console quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        try:
            if url.path == "/":
                page = (ROOT / "ui.html").read_text(encoding="utf-8").replace("/*__FONTFACE__*/", font_css())
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/api/replays":
                self._json({"folder": str(REPLAYS), "fonts_dir": str(FONTS), "replays": replay_list()})
            elif url.path == "/api/report":
                name = q.get("file", [""])[0]
                non_hero = q.get("nonhero", ["0"])[0] == "1"
                self._json(get_report(name, non_hero))
            elif url.path == "/api/icons":
                self._json({"state": dict(_icon_state), "index": icon_index()})
            elif url.path == "/api/fonts":
                self._json(font_status())
            elif url.path == "/api/icons-refresh":
                refresh_icons()
                self._json({"ok": True})
            elif url.path.startswith(("/icons/", "/fonts/")):
                rel = url.path.split("/", 2)[2]
                if url.path.startswith("/fonts/"):
                    f = find_font(rel)
                    found = (f.read_bytes(), _MIME.get(f.suffix.lower(), "font/ttf")) if f else None
                else:
                    found = static_file(ICONS, rel)
                if found:
                    self._send(200, found[0], found[1])
                else:
                    self._send(404, b"not found", "text/plain")
            elif url.path == "/api/open-folder":
                open_folder()
                self._json({"ok": True})
            else:
                self._send(404, b"not found", "text/plain")
        except ValueError:
            self._json({"error": "That isn't a valid replay file name."}, 400)
        except FileNotFoundError:
            self._json({"error": "That replay is no longer in the folder."}, 404)
        except Exception as exc:  # show the real problem in the page
            tail = "".join(traceback.format_exception_only(type(exc), exc)).strip()
            print(traceback.format_exc(), file=sys.stderr)
            self._json({"error": "Could not read this replay.", "detail": tail}, 500)


def serve() -> None:
    REPLAYS.mkdir(exist_ok=True)
    FONTS.mkdir(exist_ok=True)
    for fam in ("ValveOccult-SemiBold.ttf", "ValvePulp-Bold.ttf"):
        f = find_font(fam)
        print(f"Font {fam}: " + (f"found ({f})" if f else f"NOT FOUND. Copy it into {FONTS}"))
    if not (ICONS / "index.json").exists():
        refresh_icons()
    server = None
    for port in range(PORT, PORT + 10):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        raise SystemExit("Could not open a local port (8765-8774 all busy).")
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Source Ledger running at {url}")
    print(f"Put replays in: {REPLAYS}")
    print("Close this window to stop.")
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    serve()
