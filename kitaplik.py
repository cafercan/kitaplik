#!/usr/bin/env python3
"""Kitaplık: yerel e-kitap klasörleri için etiketleme, filtreleme ve kalite puanı arayüzü.

Yalnızca Python standart kütüphanesi kullanır. PDF analizi için `pdfinfo` ve
`pdftotext` (poppler) varsa kullanılır; yoksa PDF'ler temel bilgilerle listelenir.
"""
import csv
import html
import io
import json
import mimetypes
import os
import platform
import posixpath
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import zipfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from collections import OrderedDict
from urllib.parse import parse_qs, quote, unquote, urlparse

__version__ = "0.2.1"

APP_DIR = Path(__file__).resolve().parent
# PyInstaller ile paketlendiğinde arayüz dosyaları geçici açma klasöründe durur
RES_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
STATIC = RES_DIR / "static"


def _conf_base():
    if platform.system() == "Windows":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "Application Support"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


CONF_DIR = _conf_base() / "kitaplik"
CONF_FILE = CONF_DIR / "config.json"
DB_FILE = CONF_DIR / "kitaplik.db"
PORT = int(os.environ.get("KITAPLIK_PORT", "8765"))
# Her açılışta üretilen anahtar: başka sitelerin localhost API'sini kullanmasını engeller
TOKEN = secrets.token_urlsafe(32)

BOOK_EXT = {"epub", "pdf", "mobi", "azw", "azw3", "djvu", "fb2", "doc", "docx", "rtf", "txt", "cbz", "cbr"}
MOJIBAKE = re.compile(r"[ÝÞÐýþð]|Ã[¼§¶±‡]|Ä[±Ÿ]|Å[Ÿž]|�")
HAS_POPPLER = bool(shutil.which("pdfinfo") and shutil.which("pdftotext"))
HAS_PDFTOPPM = bool(shutil.which("pdftoppm"))
# kullanıcının düzeltebileceği künye alanları (dosyaya değil veritabanına yazılır)
META_FIELDS = ("title", "author", "series", "series_index", "publisher", "language", "year")
READ_STATUS = ("", "todo", "reading", "done")


# ---------------------------------------------------------------- ayarlar

def load_conf():
    try:
        return json.loads(CONF_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_conf(conf):
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    CONF_FILE.write_text(json.dumps(conf, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- veritabanı

def db():
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_FILE, timeout=30)
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE IF NOT EXISTS files (
            root TEXT, path TEXT, size INTEGER, mtime REAL, ext TEXT,
            author TEXT, title TEXT, publisher TEXT, language TEXT, year TEXT,
            subjects TEXT, description TEXT, pages INTEGER, chars INTEGER,
            toc INTEGER, score INTEGER, notes TEXT, series TEXT, series_index REAL,
            PRIMARY KEY (root, path));
        CREATE TABLE IF NOT EXISTS tags (
            root TEXT, path TEXT, tag TEXT, PRIMARY KEY (root, path, tag));
        CREATE TABLE IF NOT EXISTS favorites (
            root TEXT, path TEXT, PRIMARY KEY (root, path));
        CREATE TABLE IF NOT EXISTS reading (
            root TEXT, path TEXT, status TEXT DEFAULT '', rating INTEGER DEFAULT 0, memo TEXT DEFAULT '',
            PRIMARY KEY (root, path));
        CREATE TABLE IF NOT EXISTS meta (
            root TEXT, path TEXT, field TEXT, value TEXT, PRIMARY KEY (root, path, field));
    """)
    cols = {r[1] for r in con.execute("PRAGMA table_info(files)")}
    if "series" not in cols:
        # 0.1 sürümünün önbelleği: seri bilgisi için EPUB'lar bir kez yeniden taransın
        try:
            con.execute("ALTER TABLE files ADD COLUMN series TEXT")
            con.execute("ALTER TABLE files ADD COLUMN series_index REAL")
            con.execute("UPDATE files SET mtime=-1 WHERE ext='epub'")
            con.commit()
        except sqlite3.OperationalError:  # başka bir iş parçacığı aynı anda eklemiş
            con.rollback()
    return con


# ---------------------------------------------------------------- analiz

def mojibake_ratio(text):
    return len(MOJIBAKE.findall(text)) / max(1, len(text)) * 1000 if text else 0


def name_meta(path):
    """'Yazar - Kitap Adı.ext' biçimindeki dosya adından yazar/başlık çıkarır."""
    stem = Path(path).stem
    if " - " in stem:
        author, title = stem.split(" - ", 1)
        return author.strip(), title.strip()
    return "", stem.strip()


def opf_field(opf, tag):
    m = re.search(rf"<dc:{tag}[^>]*>(.*?)</dc:{tag}>", opf, re.S | re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""


def attrs(tag):
    """Bir etiketin özniteliklerini sözlük olarak döndürür (ad alanı önekleri korunur)."""
    return {k.lower(): html.unescape(a if a is not None else b)
            for k, a, b in re.findall(r"""([\w:.-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""", tag)}


def epub_opf(z):
    container = z.read("META-INF/container.xml").decode("utf-8", "ignore")
    opf_path = unquote(re.search(r'full-path="([^"]+)"', container).group(1))
    return opf_path, z.read(opf_path).decode("utf-8", "ignore")


def zjoin(base, href):
    """EPUB içindeki göreli bağlantıyı zip içi tam yola çevirir (#parça atılır)."""
    href = unquote((href or "").split("#")[0])
    return posixpath.normpath(posixpath.join(posixpath.dirname(base), href)) if href else ""


def opf_series(opf):
    """Seri adı ve sırası: EPUB 2 (calibre:series) ya da EPUB 3 (belongs-to-collection)."""
    metas = [(attrs(m.group(1)), html.unescape(m.group(2) or "").strip())
             for m in re.finditer(r"<(?:\w+:)?meta\b([^>]*?)(?:/>|>([^<]*)</(?:\w+:)?meta>|>)", opf, re.I)]
    name = index = None
    for a, text in metas:
        if a.get("name") == "calibre:series":
            name = a.get("content", "").strip()
        elif a.get("name") == "calibre:series_index":
            index = a.get("content")
    if not name:
        for a, text in metas:
            if a.get("property") == "belongs-to-collection" and text:
                ref = "#" + a.get("id", "")
                kinds = [t for b, t in metas if b.get("refines") == ref and b.get("property") == "collection-type"]
                if kinds and kinds[0] != "series":
                    continue
                name = text
                index = next((t for b, t in metas if b.get("refines") == ref and b.get("property") == "group-position"), None)
                break
    try:
        index = float(index) if index not in (None, "") else None
    except ValueError:
        index = None
    return name or "", index if name else None


def epub_spine(full):
    """Okuma sırasındaki bölümler ve içindekilerden bulunan başlıkları."""
    z = zipfile.ZipFile(full)
    names = set(z.namelist())
    opf_path, opf = epub_opf(z)
    items, tocs = {}, []
    for m in re.finditer(r"<(?:\w+:)?item\b([^>]*)>", opf):
        a = attrs(m.group(1))
        if "id" in a and "href" in a:
            items[a["id"]] = a
            if a.get("media-type") == "application/x-dtbncx+xml" or "nav" in a.get("properties", "").split():
                tocs.append(zjoin(opf_path, a["href"]))
    spine = []
    for m in re.finditer(r"<(?:\w+:)?itemref\b([^>]*)>", opf):
        it = items.get(attrs(m.group(1)).get("idref"))
        p = it and zjoin(opf_path, it["href"])
        if p in names and p not in spine:
            spine.append(p)
    titles = {}
    clean = lambda t: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t))).strip()
    for toc in tocs:
        if toc not in names:
            continue
        doc = z.read(toc).decode("utf-8", "ignore")
        pairs = [(t, attrs(c).get("src")) for t, c in re.findall(r"<navLabel[^>]*>\s*<text[^>]*>(.*?)</text>.*?<content\b([^>]*)>", doc, re.S | re.I)]
        pairs += [(t, attrs(a).get("href")) for a, t in re.findall(r"<a\b([^>]*)>(.*?)</a>", doc, re.S | re.I)]
        for t, href in pairs:
            if href and clean(t):
                titles.setdefault(zjoin(toc, href), clean(t))
    if not spine:  # bozuk OPF: bölümleri dosya adına göre sırala
        spine = sorted(n for n in names if re.search(r"\.x?html?$", n, re.I))
    return [{"href": p, "title": titles.get(p, "")} for p in spine]


def analyze_epub(full):
    z = zipfile.ZipFile(full)
    names = z.namelist()
    info = {}
    try:
        _, opf = epub_opf(z)
        series, index = opf_series(opf)
        info = {
            "series": series, "series_index": index,
            "author": opf_field(opf, "creator"),
            "title": opf_field(opf, "title"),
            "publisher": opf_field(opf, "publisher"),
            "language": opf_field(opf, "language"),
            "year": opf_field(opf, "date")[:4],
            "subjects": ", ".join(html.unescape(s).strip() for s in re.findall(r"<dc:subject[^>]*>(.*?)</dc:subject>", opf, re.S | re.I)),
            "description": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", opf_field(opf, "description")))[:2000],
        }
    except (KeyError, AttributeError):
        pass
    pages = [n for n in names if re.search(r"\.x?html?$", n, re.I)]
    images = [n for n in names if re.search(r"\.(jpe?g|png|gif|webp)$", n, re.I)]
    text = " ".join(re.sub(r"<[^>]+>", " ", z.read(n).decode("utf-8", "ignore")) for n in pages)
    text = html.unescape(re.sub(r"\s+", " ", text))
    toc = sum(len(re.findall(r"<navPoint", z.read(n).decode("utf-8", "ignore"))) for n in names if n.endswith(".ncx"))

    score, notes = 70, []
    if len(text) < 3000 and len(images) > 10:
        score, notes = 30, ["taranmış sayfa resimleri"]
    elif len(text) < 30000:
        score -= 20
        notes.append("çok kısa metin")
    if toc > 3:
        score += 15
    else:
        notes.append("içindekiler yok")
    if any("cover" in n.lower() for n in images):
        score += 10
    if mojibake_ratio(text[:200000]) > 2:
        score -= 25
        notes.append("bozuk Türkçe karakter")
    info.update(chars=len(text), toc=toc, score=score, notes=notes)
    return info


def analyze_pdf(full):
    if not HAS_POPPLER:
        return {"score": 50, "notes": ["pdf analizi için poppler kurulu değil"]}
    meta = subprocess.run(["pdfinfo", full], capture_output=True, text=True, errors="ignore", timeout=30).stdout
    get = lambda k: (re.search(rf"^{k}:\s*(.*)$", meta, re.M) or [None, ""])[1].strip()
    pages = int(get("Pages") or 0)
    text = subprocess.run(["pdftotext", "-l", "15", full, "-"], capture_output=True, text=True, errors="ignore", timeout=60).stdout
    per_page = len(text.strip()) / max(1, min(15, pages or 1))
    notes = []
    if per_page < 100:
        score = 15
        notes.append("taranmış, metin katmanı yok")
    elif re.search(r"ABBYY|FineReader|scan|Digitized|ClearScan|Sender|Canon|Xerox", meta, re.I):
        score = 40
        notes.append("taranmış + OCR")
    else:
        score = 65
    if mojibake_ratio(text) > 2:
        score -= 20
        notes.append("bozuk Türkçe karakter")
    if 0 < pages < 20:
        score -= 10
        notes.append(f"{pages} sayfa")
    author, title = get("Author"), get("Title")
    # PDF meta verisi çoğu zaman "Microsoft Word - x.doc" gibi çöp içerir
    junk = re.compile(r"microsoft|\.docx?$|\.indd|untitled|^www|^user$|^admin", re.I)
    return {
        "author": "" if junk.search(author) else author,
        "title": "" if junk.search(title) else title,
        "pages": pages, "chars": len(text), "score": score, "notes": notes,
    }


def analyze(root, rel):
    full = os.path.join(root, rel)
    st = os.stat(full)
    ext = rel.rsplit(".", 1)[-1].lower()
    author, title = name_meta(rel)
    row = {"root": root, "path": rel, "size": st.st_size, "mtime": st.st_mtime, "ext": ext,
           "author": "", "title": "", "publisher": "", "language": "", "year": "", "subjects": "",
           "description": "", "pages": 0, "chars": 0, "toc": 0, "score": 40, "notes": [],
           "series": "", "series_index": None}
    try:
        if ext == "epub":
            row.update(analyze_epub(full))
        elif ext == "pdf":
            row.update(analyze_pdf(full))
        elif ext in ("mobi", "azw", "azw3", "fb2", "cbz", "cbr"):
            row["score"] = 60
        else:
            row["notes"] = ["eski/ham biçim"]
    except Exception as e:  # bozuk dosya taramayı durdurmasın
        row.update(score=0, notes=[f"açılamıyor ({type(e).__name__})"])
    # dosya adı (kullanıcının düzenlediği) gömülü meta veriden daha güvenilir
    row["author"] = author or row["author"]
    row["title"] = title or row["title"]
    row["score"] = max(0, min(100, row["score"]))
    row["notes"] = ", ".join(row["notes"])
    return row


# ---------------------------------------------------------------- tarama

def valid_name(name):
    """Ad UTF-8 olarak yazılabiliyor mu? Disk yanlış karakter kümesiyle bağlıysa (ör. utf8 seçeneği
    olmayan vfat) Python çözemediği baytları vekil karakterlere çevirir; SQLite ve JSON bunları kabul etmez."""
    try:
        name.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


class Scanner:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"running": False, "done": 0, "total": 0, "root": None, "skipped": 0, "error": ""}

    def start(self, root):
        with self.lock:
            if self.state["running"]:
                return
            self.state = {"running": True, "done": 0, "total": 0, "root": root, "skipped": 0, "error": ""}
        threading.Thread(target=self._run, args=(root,), daemon=True).start()

    def _run(self, root):
        try:
            con = db()
            known = {r["path"]: (r["size"], r["mtime"]) for r in con.execute("SELECT path, size, mtime FROM files WHERE root=?", (root,))}
            found, todo = set(), []
            for d, dirs, files in os.walk(root):
                dirs[:] = [x for x in dirs if not x.startswith(".")]
                for f in files:
                    if f.startswith(".") or f.rsplit(".", 1)[-1].lower() not in BOOK_EXT:
                        continue
                    # arayüz ve veritabanı her sistemde "/" ayırıcı kullanır
                    rel = os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/")
                    if not valid_name(rel):
                        self.state["skipped"] += 1
                        continue
                    found.add(rel)
                    st = os.stat(os.path.join(d, f))
                    if known.get(rel) != (st.st_size, st.st_mtime):
                        todo.append(rel)
            gone = set(known) - found
            con.executemany("DELETE FROM files WHERE root=? AND path=?", [(root, p) for p in gone])
            con.commit()
            self.state["total"] = len(todo)
            # paketlenmiş (PyInstaller) uygulamada alt süreç başlatmak güvenilir değil: iş parçacığı kullan
            executor = ThreadPoolExecutor if getattr(sys, "frozen", False) else ProcessPoolExecutor
            with executor(max_workers=os.cpu_count() or 4) as pool:
                for row in pool.map(analyze, [root] * len(todo), todo, chunksize=16):
                    con.execute(f"INSERT OR REPLACE INTO files ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
                    self.state["done"] += 1
                    if self.state["done"] % 100 == 0:
                        con.commit()
            con.commit()
            con.close()
        except Exception as e:  # sessizce durmasın: arayüz hatayı gösterir
            self.state["error"] = f"{type(e).__name__}: {e}".encode("utf-8", "replace").decode("utf-8")
        finally:
            self.state["running"] = False


scanner = Scanner()


# ---------------------------------------------------------------- yardımcılar

def open_path(path, reveal=False):
    system = platform.system()
    if system == "Darwin":
        cmd = ["open", "-R", path] if reveal else ["open", path]
    elif system == "Windows":
        cmd = ["explorer", "/select,", path] if reveal else None
        if not reveal:
            os.startfile(path)  # type: ignore[attr-defined]
            return
    else:
        cmd = ["xdg-open", os.path.dirname(path) if reveal else path]
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def inside(root, rel):
    """Yolun seçili kök klasörün içinde kaldığını doğrular."""
    full = os.path.realpath(os.path.join(root, rel))
    return full if full.startswith(os.path.realpath(root) + os.sep) else None


def epub_cover(full):
    z = zipfile.ZipFile(full)
    names = z.namelist()
    images = [n for n in names if re.search(r"\.(jpe?g|png|gif|webp|svg)$", n, re.I)]
    try:
        container = z.read("META-INF/container.xml").decode("utf-8", "ignore")
        opf_path = re.search(r'full-path="([^"]+)"', container).group(1)
        opf = z.read(opf_path).decode("utf-8", "ignore")
        cid = re.search(r'<meta[^>]*name="cover"[^>]*content="([^"]+)"', opf) or re.search(r'<meta[^>]*content="([^"]+)"[^>]*name="cover"', opf)
        href = None
        if cid:
            m = re.search(rf'<item[^>]*id="{re.escape(cid.group(1))}"[^>]*href="([^"]+)"', opf) or \
                re.search(rf'<item[^>]*href="([^"]+)"[^>]*id="{re.escape(cid.group(1))}"', opf)
            href = m and m.group(1)
        if not href:
            m = re.search(r'<item[^>]*properties="cover-image"[^>]*href="([^"]+)"', opf) or \
                re.search(r'<item[^>]*href="([^"]+)"[^>]*properties="cover-image"', opf)
            href = m and m.group(1)
        if href:
            cand = os.path.normpath(os.path.join(os.path.dirname(opf_path), href)).replace("\\", "/")
            if cand in names:
                return z.read(cand), cand
    except (KeyError, AttributeError):
        pass
    covers = [n for n in images if "cover" in n.lower()] or images
    if covers:
        best = max(covers, key=lambda n: z.getinfo(n).file_size) if not any("cover" in n.lower() for n in covers) else covers[0]
        return z.read(best), best
    return None, None


def library(con, root):
    """Kitap listesi: tarama sonuçları + düzeltilmiş künye, etiket, favori ve okuma durumu."""
    tags, edits, reading = {}, {}, {}
    for r in con.execute("SELECT path, tag FROM tags WHERE root=?", (root,)):
        tags.setdefault(r["path"], []).append(r["tag"])
    for r in con.execute("SELECT path, field, value FROM meta WHERE root=?", (root,)):
        edits.setdefault(r["path"], {})[r["field"]] = r["value"]
    for r in con.execute("SELECT * FROM reading WHERE root=?", (root,)):
        reading[r["path"]] = r
    favs = {r["path"] for r in con.execute("SELECT path FROM favorites WHERE root=?", (root,))}
    rows = []
    for r in con.execute("SELECT * FROM files WHERE root=?", (root,)):
        d = dict(r)
        del d["root"]
        d["series"] = d["series"] or ""
        orig = {}
        for k, v in edits.get(d["path"], {}).items():
            orig[k] = d[k]
            if k == "series_index":
                try:
                    v = float(v) if v else None
                except ValueError:
                    v = None
            d[k] = v
        d["edited"] = orig  # düzeltilen alanların dosyadaki asıl değerleri
        d["tags"] = sorted(tags.get(d["path"], []))
        d["fav"] = d["path"] in favs
        rd = reading.get(d["path"])
        d["status"], d["rating"], d["memo"] = (rd["status"], rd["rating"], rd["memo"]) if rd else ("", 0, "")
        rows.append(d)
    return rows


# ---------------------------------------------------------------- önizleme

# önizlemesi açık EPUB'lar: rastgele anahtar -> dosya yolu. Bölümler /epub/<anahtar>/... adresinden
# sunulur; böylece kitabın içindeki göreli bağlantılar (resim, CSS) oturum anahtarı olmadan çalışır.
PREVIEWS = OrderedDict()
READER_CSS = b"""<style>
html{background:#fbfaf7;color:#22211f}
body{max-width:44em;margin:0 auto!important;padding:1.5em 1.8em 3em!important;font-family:Georgia,serif;line-height:1.6}
img,svg{max-width:100%;height:auto}
@media (prefers-color-scheme:dark){html,body{background:#1f201f!important;color:#e8e6e1!important}
body *{color:inherit!important;background-color:transparent!important}a{color:#6cbfa5!important}}
</style>"""


def preview_key(full):
    for k, v in PREVIEWS.items():
        if v == full:
            PREVIEWS.move_to_end(k)
            return k
    k = secrets.token_urlsafe(16)
    PREVIEWS[k] = full
    while len(PREVIEWS) > 50:
        PREVIEWS.popitem(last=False)
    return k


def prep_chapter(data):
    """Bölümü HTML olarak gösterilebilir yapar: dış bağlantıları kapatır, okuma stilini ekler."""
    m = re.search(rb"""^\s*<\?xml[^>]*encoding=["']([\w-]+)""", data[:200])
    try:
        text = data.decode(m.group(1).decode() if m else "utf-8")
    except (LookupError, UnicodeDecodeError):
        text = data.decode("utf-8", "replace")
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
    # dış adreslere giden bağlantılar önizleme çerçevesini internete götürmesin
    text = re.sub(r"""(<a\b[^>]*?)\s(?:xlink:)?href\s*=\s*(["'])\s*(?:[a-z][\w+.-]*:)[^"']*\2""", r"\1", text, flags=re.I)
    out = text.encode("utf-8")
    i = out.lower().find(b"</head>")
    return out[:i] + READER_CSS + out[i:] if i >= 0 else READER_CSS + out


def pdf_page_png(full, page):
    with tempfile.TemporaryDirectory(prefix="kitaplik-") as d:
        subprocess.run(["pdftoppm", "-f", str(page), "-l", str(page), "-scale-to", "1600", "-png", "-singlefile",
                        full, os.path.join(d, "p")], capture_output=True, timeout=60)
        f = Path(d, "p.png")
        return f.read_bytes() if f.exists() else None


def pdf_page_text(full, page):
    return subprocess.run(["pdftotext", "-layout", "-f", str(page), "-l", str(page), full, "-"],
                          capture_output=True, text=True, errors="replace", timeout=60).stdout


def read_text(full, limit=300_000):
    data = open(full, "rb").read(limit)
    for enc in ("utf-8", "cp1254"):  # cp1254: eski Türkçe Windows metinleri
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


# ---------------------------------------------------------------- dışa aktarma

EXPORT_COLS = ["title", "author", "series", "series_index", "publisher", "language", "year", "ext", "size", "pages",
               "score", "notes", "tags", "fav", "status", "rating", "memo", "path"]


def downloads_dir():
    if shutil.which("xdg-user-dir"):
        try:
            d = subprocess.run(["xdg-user-dir", "DOWNLOAD"], capture_output=True, text=True, timeout=5).stdout.strip()
            if d and os.path.isdir(d) and os.path.realpath(d) != os.path.realpath(Path.home()):
                return Path(d)
        except (OSError, subprocess.SubprocessError):
            pass
    d = Path.home() / "Downloads"
    return d if d.is_dir() else Path.home()


def csv_safe(v):
    """Hesap tablosu programları =, +, -, @ ile başlayan metni formül sayar; başına ' koyarak engeller."""
    if isinstance(v, str) and (v[:1] in ("\t", "\r", "\n") or v.lstrip()[:1] in ("=", "+", "-", "@")):
        return "'" + v
    return v


def export_catalog(rows, fmt, folder=None):
    rows = [{k: r[k] for k in EXPORT_COLS} for r in rows]
    folder = Path(folder or downloads_dir())
    out = folder / f"kitaplik-{time.strftime('%Y%m%d-%H%M%S')}.{fmt}"
    if fmt == "json":
        out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    else:
        buf = io.StringIO()
        w = csv.DictWriter(buf, EXPORT_COLS)
        w.writeheader()
        for r in rows:
            row = {**r, "tags": "; ".join(r["tags"]), "fav": int(r["fav"])}
            w.writerow({k: csv_safe(v) for k, v in row.items()})
        out.write_text(buf.getvalue(), encoding="utf-8-sig")  # BOM: Excel Türkçe karakterleri doğru açsın
    return str(out)


last_export = {"path": None}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, body, ctype="application/json; charset=utf-8", code=200, headers=None):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def root(self):
        return load_conf().get("root")

    def host_ok(self):
        """Host başlığı denetimi: DNS rebinding ile başka bir sitenin bu sunucuya erişmesini engeller."""
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def allowed(self, q=None):
        """Host başlığı (DNS rebinding) ve oturum anahtarı (CSRF) denetimi."""
        if not self.host_ok():
            return False
        token = self.headers.get("X-Kitaplik-Token") or (q or {}).get("t")
        return secrets.compare_digest(token or "", TOKEN)

    def book(self, q):
        root = self.root()
        full = root and inside(root, q.get("path", ""))
        return full if full and os.path.isfile(full) else None

    def epub_resource(self, path):
        """Önizlenen EPUB'un içindeki bir dosya. İçerik güvenilmez: betik çalışmaz, dış kaynak yüklenmez."""
        m = re.match(r"^/epub/([\w-]+)/(.+)$", path)
        full = m and PREVIEWS.get(m.group(1))
        if not full or not self.host_ok():
            return self.send(b"", "text/plain", 404)
        inner = unquote(m.group(2))
        try:
            with zipfile.ZipFile(full) as z:
                data = z.read(inner)
        except (OSError, KeyError, zipfile.BadZipFile):
            return self.send(b"", "text/plain", 404)
        ctype = mimetypes.guess_type(inner)[0] or "application/octet-stream"
        if re.search(r"\.x?html?$", inner, re.I):
            data, ctype = prep_chapter(data), "text/html; charset=utf-8"
        host = "http://" + self.headers["Host"]
        csp = (f"sandbox; default-src 'none'; img-src 'self' {host} data:; style-src 'self' {host} 'unsafe-inline'; "
               f"font-src 'self' {host} data:; media-src 'self' {host}")
        return self.send(data, ctype, headers={"Content-Security-Policy": csp})

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path.startswith("/epub/"):
            return self.epub_resource(url.path)
        if url.path.startswith("/api/") and not self.allowed(q):
            return self.send({"error": "yetkisiz"}, code=403)
        if url.path in ("/", "/index.html"):
            if not self.allowed(q):
                return self.send(b"Yetkisiz", "text/plain; charset=utf-8", 403)
            return self.send((STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path == "/api/state":
            return self.send({"root": self.root(), "scan": scanner.state, "poppler": HAS_POPPLER, "version": __version__})
        if url.path == "/api/browse":
            path = q.get("path") or self.root() or str(Path.home())
            path = os.path.abspath(os.path.expanduser(path))
            try:
                dirs = sorted((d.name for d in os.scandir(path) if d.is_dir() and not d.name.startswith(".") and valid_name(d.name)), key=str.lower)
            except OSError as e:
                return self.send({"error": str(e)}, code=400)
            return self.send({"path": path, "parent": os.path.dirname(path), "dirs": dirs})
        if url.path == "/api/files":
            root = self.root()
            if not root:
                return self.send([])
            con = db()
            rows = library(con, root)
            con.close()
            return self.send(rows)
        if url.path == "/api/preview":
            full = self.book(q)
            if not full:
                return self.send({"error": "dosya yok"}, code=404)
            ext = full.rsplit(".", 1)[-1].lower()
            try:
                if ext == "epub":
                    return self.send({"kind": "epub", "key": preview_key(full), "spine": epub_spine(full)})
                if ext == "pdf":
                    pages = 0
                    if HAS_POPPLER:
                        meta = subprocess.run(["pdfinfo", full], capture_output=True, text=True, errors="ignore", timeout=30).stdout
                        pages = int((re.search(r"^Pages:\s*(\d+)", meta, re.M) or [0, 0])[1])
                    return self.send({"kind": "pdf", "pages": pages, "render": HAS_PDFTOPPM, "text": HAS_POPPLER})
                if ext == "txt":
                    return self.send({"kind": "text", "text": read_text(full)})
            except Exception as e:  # bozuk dosya
                return self.send({"error": f"açılamıyor ({type(e).__name__})"}, code=400)
            return self.send({"error": "bu biçim önizlenemiyor"}, code=400)
        if url.path in ("/api/pdfpage", "/api/pdftext"):
            full = self.book(q)
            page = int(q.get("p", "1")) if q.get("p", "1").isdigit() else 1
            if not full or not full.lower().endswith(".pdf"):
                return self.send(b"", "text/plain", 404)
            if url.path == "/api/pdftext":
                return self.send({"text": pdf_page_text(full, page) if HAS_POPPLER else ""})
            data = pdf_page_png(full, page) if HAS_PDFTOPPM else None
            return self.send(data, "image/png") if data else self.send(b"", "text/plain", 404)
        if url.path == "/api/cover":
            root = self.root()
            full = root and inside(root, q.get("path", ""))
            if not full or not full.lower().endswith(".epub"):
                return self.send(b"", "text/plain", 404)
            try:
                data, name = epub_cover(full)
            except Exception:
                data = None
            if not data:
                return self.send(b"", "text/plain", 404)
            ext = name.rsplit(".", 1)[-1].lower()
            # kapak kitabın içinden gelir, güvenilmez: SVG içindeki betikler hiçbir koşulda çalışmasın
            return self.send(data, {"jpg": "image/jpeg", "jpeg": "image/jpeg", "svg": "image/svg+xml"}.get(ext, f"image/{ext}"),
                             headers={"Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
                                      "Content-Disposition": f"inline; filename=cover.{ext}"})
        self.send({"error": "bulunamadı"}, code=404)

    def do_POST(self):
        url = urlparse(self.path)
        # JSON içerik türü zorunlu: tarayıcılar bunu CORS ön kontrolü olmadan gönderemez
        if not self.allowed() or not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.send({"error": "yetkisiz"}, code=403)
        data = self.body()
        root = self.root()
        if url.path == "/api/root":
            path = os.path.abspath(os.path.expanduser(data.get("path", "")))
            if not os.path.isdir(path):
                return self.send({"error": "klasör yok"}, code=400)
            conf = load_conf()
            conf["root"] = path
            save_conf(conf)
            scanner.start(path)
            return self.send({"ok": True})
        if url.path == "/api/scan":
            if root:
                scanner.start(root)
            return self.send({"ok": True})
        if url.path == "/api/open":
            full = root and inside(root, data.get("path", ""))
            if not full or not os.path.exists(full):
                return self.send({"error": "dosya yok"}, code=404)
            open_path(full, bool(data.get("reveal")))
            return self.send({"ok": True})
        if url.path == "/api/tags":
            con = db()
            paths = data.get("paths", [])
            for tag in data.get("add", []):
                tag = tag.strip()
                if tag:
                    con.executemany("INSERT OR IGNORE INTO tags VALUES (?,?,?)", [(root, p, tag) for p in paths])
            for tag in data.get("remove", []):
                con.executemany("DELETE FROM tags WHERE root=? AND path=? AND tag=?", [(root, p, tag) for p in paths])
            con.commit()
            con.close()
            return self.send({"ok": True})
        if url.path == "/api/tag-admin":
            # etiketi tüm kitaplarda yeniden adlandır (hedef varsa birleşir) ya da sil
            action, tag, to = data.get("action"), data.get("tag", ""), (data.get("to") or "").strip()
            con = db()
            if action == "rename" and to and to != tag:
                con.execute("INSERT OR IGNORE INTO tags SELECT root, path, ? FROM tags WHERE root=? AND tag=?", (to, root, tag))
                con.execute("DELETE FROM tags WHERE root=? AND tag=?", (root, tag))
            elif action == "delete":
                con.execute("DELETE FROM tags WHERE root=? AND tag=?", (root, tag))
            con.commit()
            con.close()
            return self.send({"ok": True})
        if url.path == "/api/status":
            # okuma durumu, puan ve not: yalnızca gönderilen alanlar değişir
            paths = data.get("paths", [])
            fields = {}
            if data.get("status") in READ_STATUS:
                fields["status"] = data["status"]
            if isinstance(data.get("rating"), int) and 0 <= data["rating"] <= 5:
                fields["rating"] = data["rating"]
            if isinstance(data.get("memo"), str):
                fields["memo"] = data["memo"][:5000]
            con = db()
            con.executemany("INSERT OR IGNORE INTO reading (root, path) VALUES (?,?)", [(root, p) for p in paths])
            for k, v in fields.items():
                con.executemany(f"UPDATE reading SET {k}=? WHERE root=? AND path=?", [(v, root, p) for p in paths])
            con.execute("DELETE FROM reading WHERE root=? AND status='' AND rating=0 AND memo=''", (root,))
            con.commit()
            con.close()
            return self.send({"ok": True})
        if url.path == "/api/meta":
            # künye düzeltmesi: "set" alanları kaydedilir, "clear" alanları dosyadaki değere döner
            path = data.get("path", "")
            con = db()
            for k, v in (data.get("set") or {}).items():
                if k in META_FIELDS:
                    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?,?,?)", (root, path, k, str(v).strip()))
            for k in data.get("clear") or []:
                con.execute("DELETE FROM meta WHERE root=? AND path=? AND field=?", (root, path, k))
            con.commit()
            con.close()
            return self.send({"ok": True})
        if url.path == "/api/export":
            fmt = "json" if data.get("format") == "json" else "csv"
            con = db()
            rows = library(con, root) if root else []
            con.close()
            if data.get("paths") is not None:
                order = {p: i for i, p in enumerate(data["paths"])}
                rows = sorted((r for r in rows if r["path"] in order), key=lambda r: order[r["path"]])
            try:
                last_export["path"] = export_catalog(rows, fmt)
            except OSError as e:
                return self.send({"error": str(e)}, code=400)
            return self.send({"ok": True, "file": last_export["path"], "count": len(rows)})
        if url.path == "/api/reveal-export":
            if last_export["path"] and os.path.exists(last_export["path"]):
                open_path(last_export["path"], reveal=True)
            return self.send({"ok": True})
        if url.path == "/api/fav":
            con = db()
            rows = [(root, p) for p in data.get("paths", [])]
            if data.get("on"):
                con.executemany("INSERT OR IGNORE INTO favorites VALUES (?,?)", rows)
            else:
                con.executemany("DELETE FROM favorites WHERE root=? AND path=?", rows)
            con.commit()
            con.close()
            return self.send({"ok": True})
        self.send({"error": "bulunamadı"}, code=404)


def gtk_window(url):
    """Linux: sistemde kurulu GTK + WebKit ile yerel pencere (ek kurulum gerekmez)."""
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("WebKit2", "4.1")
    from gi.repository import GLib, Gtk, WebKit2

    # dock'ta menüdeki kısayolla eşleşsin (StartupWMClass=kitaplik)
    GLib.set_prgname("kitaplik")
    GLib.set_application_name("Kitaplık")
    win = Gtk.Window(title="Kitaplık")
    icon = RES_DIR / "kitaplik.svg"
    if icon.exists():
        win.set_icon_from_file(str(icon))
    win.set_default_size(1400, 860)
    view = WebKit2.WebView()
    view.load_uri(url)
    win.add(view)
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    Gtk.main()


def pywebview_window(url):
    """macOS (ve pywebview kuruluysa diğer sistemler): yerel WebKit penceresi."""
    import webview
    webview.create_window("Kitaplık", url, width=1400, height=860)
    webview.start()


def show_window(url):
    attempts = [pywebview_window] if platform.system() == "Darwin" else [gtk_window, pywebview_window]
    for attempt in attempts:
        try:
            attempt(url)
            return
        except (ImportError, ValueError):
            continue
    print("Yerel pencere açılamadı (macOS'ta: pip3 install pywebview). Tarayıcıda açılıyor.")
    webbrowser.open(url)
    threading.Event().wait()


def log(msg):
    # konsolsuz paketlenmiş uygulamalarda (Windows --windowed) stdout yoktur;
    # KITAPLIK_LOG verilirse mesajlar o dosyaya da yazılır
    if sys.stdout:
        print(msg, flush=True)
    if os.environ.get("KITAPLIK_LOG"):
        with open(os.environ["KITAPLIK_LOG"], "a", encoding="utf-8") as f:
            f.write(msg + "\n")


def selftest():
    """Pencere açmadan uçtan uca dener: derleme sunucusunda paketin çalıştığını doğrular."""
    import urllib.request

    log("selftest: başlıyor")
    lib = tempfile.mkdtemp(prefix="kitaplik-test-")
    os.makedirs(os.path.join(lib, "Roman"))
    with zipfile.ZipFile(os.path.join(lib, "Roman", "Yazar Adı - Deneme Kitabı.epub"), "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>')
        z.writestr("c.opf", '<package><metadata><dc:title>Deneme</dc:title><dc:language>tr</dc:language>'
                   '<meta name="calibre:series" content="Deneme Serisi"/><meta name="calibre:series_index" content="2"/></metadata>'
                   '<manifest><item id="n" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
                   '<item id="c1" href="Metin/ch%201.xhtml" media-type="application/xhtml+xml"/></manifest>'
                   '<spine toc="n"><itemref idref="c1"/></spine></package>')
        z.writestr("toc.ncx", '<ncx><navMap><navPoint><navLabel><text>Birinci Bölüm</text></navLabel>'
                   '<content src="Metin/ch%201.xhtml"/></navPoint></navMap></ncx>')
        z.writestr("Metin/ch 1.xhtml", '<?xml version="1.0" encoding="utf-8"?><html><head></head><body>'
                   '<a href="https://example.com/">dış</a>' + "Merhaba dünya. " * 3000 + "</body></html>")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    headers = {"X-Kitaplik-Token": TOKEN, "Content-Type": "application/json"}

    # sistem vekil sunucusu ayarları (Windows kayıt defteri) yerel isteği yönlendirmesin
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(path, body=None):
        log(f"selftest: {path.split('?')[0]}")
        data = json.dumps(body).encode() if body is not None else None
        with opener.open(urllib.request.Request(base + path, data, headers), timeout=20) as r:
            return r.read()

    conf = load_conf()
    try:
        assert b"Kitapl" in call(f"/?t={TOKEN}"), "arayüz yüklenmedi"
        call("/api/root", {"path": lib})
        for _ in range(100):
            if not json.loads(call("/api/state"))["scan"]["running"]:
                break
            time.sleep(0.1)
        files = json.loads(call("/api/files"))
        assert len(files) == 1, f"beklenen 1 kitap, bulunan {len(files)}; tarama: {json.loads(call('/api/state'))['scan']}"
        f = files[0]
        assert f["path"] == "Roman/Yazar Adı - Deneme Kitabı.epub", f["path"]
        assert f["author"] == "Yazar Adı" and f["score"] >= 40, f
        assert f["series"] == "Deneme Serisi" and f["series_index"] == 2, f
        call("/api/fav", {"paths": [f["path"]], "on": True})
        assert json.loads(call("/api/files"))[0]["fav"], "favori kaydedilmedi"
        call("/api/status", {"paths": [f["path"]], "status": "reading", "rating": 4})
        call("/api/status", {"paths": [f["path"]], "memo": "not"})
        call("/api/meta", {"path": f["path"], "set": {"title": "Düzeltilmiş"}})
        g = json.loads(call("/api/files"))[0]
        assert (g["status"], g["rating"], g["memo"]) == ("reading", 4, "not"), g
        assert g["title"] == "Düzeltilmiş" and g["edited"] == {"title": "Deneme Kitabı"}, g
        call("/api/meta", {"path": f["path"], "clear": ["title"]})
        assert json.loads(call("/api/files"))[0]["title"] == "Deneme Kitabı", "künye geri alınmadı"
        rows = json.loads(call("/api/files"))
        out = export_catalog(rows, "csv", lib)
        assert "Deneme Serisi" in Path(out).read_text(encoding="utf-8-sig"), "dışa aktarma"
        out = export_catalog([{**rows[0], "title": "=1+1"}], "csv", lib)
        assert "'=1+1" in Path(out).read_text(encoding="utf-8-sig"), "CSV formülü etkisizleştirilmedi"
        prev = json.loads(call("/api/preview?path=" + quote(f["path"])))
        assert prev["spine"] == [{"href": "Metin/ch 1.xhtml", "title": "Birinci Bölüm"}], prev
        page = call(f"/epub/{prev['key']}/Metin/ch%201.xhtml").decode()
        assert "Merhaba" in page and "example.com" not in page, "bölüm sunulmadı"
        if platform.system() != "Linux":
            # paketlenmiş uygulamada pencere kütüphanesi bulunmalı; yüklemiyoruz çünkü
            # Windows'ta .NET köprüsünü başlatır ve masaüstü olmayan derleme sunucusunda bekler
            import importlib.util
            log("selftest: pencere kütüphanesi")
            assert importlib.util.find_spec("webview") is not None, "pywebview pakette yok"
    finally:
        save_conf(conf)  # kullanıcının seçili klasörünü geri koy
        con = db()
        for table in ("files", "tags", "favorites", "reading", "meta"):
            con.execute(f"DELETE FROM {table} WHERE root=?", (os.path.abspath(lib),))
        con.commit()
        con.close()
        shutil.rmtree(lib, ignore_errors=True)
    log(f"Kitaplık {__version__} selftest: OK")


def main():
    if "--version" in sys.argv:
        log(__version__)
        return
    if "--selftest" in sys.argv:
        try:
            selftest()
        except BaseException as e:  # hata penceresi açılmasın, çıkış koduyla bildir
            import traceback
            log(f"selftest HATA: {type(e).__name__}: {e}\n{traceback.format_exc()}")
            os._exit(1)
        os._exit(0)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        # sabit port doluysa rastgele bir port kullan
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = load_conf().get("root")
    if root and os.path.isdir(root):
        scanner.start(root)  # değişen dosyaları güncelle
    url = f"http://127.0.0.1:{server.server_address[1]}/?t={TOKEN}"
    try:
        if "--headless" in sys.argv:
            threading.Event().wait()
        elif "--browser" in sys.argv:
            webbrowser.open(url)
            threading.Event().wait()
        else:
            show_window(url)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    # paketlenmiş uygulamada çoklu işlemci taraması için gerekli
    import multiprocessing
    multiprocessing.freeze_support()
    main()
