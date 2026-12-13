#!/usr/bin/env python3
"""
Volkswagen digital owner's manual -> one PDF + one offline HTML file.

Usage:
    pip install -r requirements.txt
    playwright install chromium
    python vw_manual_to_pdf.py --vin WVWZZZ1KZ12345678 --headless
        -> ID7_kezikonyv_WVWZZZ1KZ12345678.pdf + .html

How it works:
  1. Opens the digital manual page of the Volkswagen country website.
  2. Accepts the "digital manual" disclaimer (by running the tool you accept it) and keeps
     only the required cookies.
  3. Captures the page's own topictree response (rootNode -> children) and the model name,
     edition and vehicle picture (cover).
  4. Fetches all topics and images with the page's own token, then builds:
       - offline HTML: paged viewer, sidebar, search, warning lights, favourites
       - PDF: cover, contents with page numbers, chapter title pages, footer, bookmarks.
     Page numbers need pymupdf (two render passes); without it the contents has no numbers.

If something fails, --debug saves logs to the debug/ folder.
"""
import argparse
import asyncio
import base64
import datetime
import html
import json
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse

from playwright.async_api import async_playwright

try:
    import pymupdf  # page numbers in the contents (optional)
except ImportError:
    pymupdf = None

ID_RE = re.compile(r"[0-9a-f]{32}_\d+_[a-z]{2}_[A-Z]{2}")
SKIP_TITLES = ("videó tutorial", "video tutorial", "video-tutorial", "video tutoriál")

# Country -> (host, site language). Tested: hu and uk; the others are best-effort.
# Override with --country-host, --lang.
COUNTRIES = {
    "hu": ("https://www.volkswagen.hu", "hu"),
    "de": ("https://www.volkswagen.de", "de"),
    "at": ("https://www.volkswagen.at", "de"),
    "ch": ("https://www.volkswagen.ch", "de"),
    "pl": ("https://www.volkswagen.pl", "pl"),
    "cz": ("https://www.volkswagen.cz", "cs"),
    "sk": ("https://www.volkswagen.sk", "sk"),
    "ro": ("https://www.volkswagen.ro", "ro"),
    "uk": ("https://www.volkswagen.co.uk", "en"),
    "ie": ("https://www.volkswagen.ie", "en"),
    "es": ("https://www.volkswagen.es", "es"),
    "it": ("https://www.volkswagen.it", "it"),
    "fr": ("https://www.volkswagen.fr", "fr"),
    "nl": ("https://www.volkswagen.nl", "nl"),
}

# Per site language: (save cookies, accept disclaimer, contents button, "Contents" title, document title)
LANGS = {
    "hu": (r"Választási lehetőségek mentése", r"^Elfogadás$", r"^Tartalom$",
           "Tartalom", "VW digitális kézikönyv"),
    "de": (r"Auswahl speichern|Nur (notwendige|erforderliche)", r"^(Akzeptieren|Zustimmen|Einverstanden|Bestätigen)$",
           r"^(Inhalt|Inhaltsverzeichnis)$", "Inhalt", "VW Digitale Bedienungsanleitung"),
    # cookies: required only ("Reject all optional" = UK); the disclaimer pattern must NEVER match "Accept all"
    "en": (r"^Reject all optional$|^Reject optional|^(Only )?(necessary|essential)( cookies)?( only)?$|"
           r"Save (my )?(choices|selection)",
           r"^(Accept|I accept|Agree)$", r"^(Contents|Content|Table of contents)$",
           "Contents", "VW digital manual"),
    "pl": (r"Zapisz wybór|Tylko (niezbędne|wymagane)", r"^(Akceptuję|Akceptuj|Zgadzam się)$",
           r"^(Spis treści|Treść)$", "Spis treści", "VW cyfrowa instrukcja obsługi"),
    "cs": (r"Uložit|Pouze nezbytné", r"^(Přijmout|Souhlasím)$", r"^Obsah$",
           "Obsah", "VW digitální návod k obsluze"),
    "sk": (r"Uložiť|Iba nevyhnutné", r"^(Prijať|Súhlasím)$", r"^Obsah$",
           "Obsah", "VW digitálny návod na obsluhu"),
    "ro": (r"Salvează|Doar (necesare|esențiale)", r"^(Accept|Accepta|Acceptă)$", r"^Cuprins$",
           "Cuprins", "VW manual digital"),
    "es": (r"Guardar|Solo (las )?necesarias", r"^(Aceptar|Acepto)$", r"^(Contenido|Índice)$",
           "Contenido", "VW manual digital"),
    "it": (r"Salva|Solo necessari", r"^(Accetta|Accetto)$", r"^(Contenuti|Indice|Sommario)$",
           "Indice", "VW manuale digitale"),
    "fr": (r"Enregistrer|Uniquement nécessaires", r"^(Accepter|J.accepte)$",
           r"^(Contenu|Sommaire|Table des matières)$", "Sommaire", "VW manuel numérique"),
    "nl": (r"Opslaan|Alleen noodzakelijke", r"^(Accepteren|Akkoord)$", r"^(Inhoud|Inhoudsopgave)$",
           "Inhoud", "VW digitale handleiding"),
}

# Search box placeholder (other labels come from the page / LANGS)
# The word "manual" in file names, per language (no accents, so it works everywhere)
# Manual language (independent of the country site's language): short code -> VW locale.
# VW decides from the "language=hu_HU" parameter and the "x-fan-lang" header; not every
# model has every language (then no content arrives, see ManualError).
MANUAL_LANGS = {
    "hu": ("hu_HU", "Magyar"), "de": ("de_DE", "Deutsch"), "en": ("en_GB", "English"),
    "fr": ("fr_FR", "Français"), "it": ("it_IT", "Italiano"), "es": ("es_ES", "Español"),
    "pt": ("pt_PT", "Português"), "nl": ("nl_NL", "Nederlands"), "pl": ("pl_PL", "Polski"),
    "cs": ("cs_CZ", "Čeština"), "sk": ("sk_SK", "Slovenčina"), "ro": ("ro_RO", "Română"),
    "sl": ("sl_SI", "Slovenščina"), "hr": ("hr_HR", "Hrvatski"), "sv": ("sv_SE", "Svenska"),
    "da": ("da_DK", "Dansk"), "fi": ("fi_FI", "Suomi"), "nb": ("nb_NO", "Norsk"),
    "el": ("el_GR", "Ελληνικά"), "bg": ("bg_BG", "Български"), "tr": ("tr_TR", "Türkçe"),
    "et": ("et_EE", "Eesti"), "lv": ("lv_LV", "Latviešu"), "lt": ("lt_LT", "Lietuvių"),
    "sr": ("sr_RS", "Srpski"), "ru": ("ru_RU", "Русский"), "uk": ("uk_UA", "Українська"),
    "ja": ("ja_JP", "日本語"), "zh": ("zh_CN", "中文"), "ko": ("ko_KR", "한국어"),
}


def manual_locale(code):
    """'de' or 'de_DE' -> 'de_DE'; unknown -> None."""
    if not code:
        return None
    if re.fullmatch(r"[a-z]{2}_[A-Z]{2}", code):
        return code
    return MANUAL_LANGS.get(code.lower(), (None,))[0]


FILE_WORD = {"hu": "kezikonyv", "de": "Bedienungsanleitung", "en": "owners_manual",
             "pl": "instrukcja_obslugi", "cs": "navod_k_obsluze", "sk": "navod_na_obsluhu",
             "ro": "manual_de_utilizare", "es": "manual_de_instrucciones", "it": "libretto_uso",
             "fr": "notice_utilisation", "nl": "instructieboekje", "pt": "manual_de_instrucoes",
             "sl": "navodila_za_uporabo", "hr": "upute_za_uporabu", "sv": "instruktionsbok",
             "da": "instruktionsbog", "fi": "kayttoohjekirja", "nb": "instruksjonsbok"}

# "Unofficial" label (cover, footer) and the notice page text, per language.
UNOFFICIAL = {"hu": "Nem hivatalos offline másolat", "en": "Unofficial offline copy",
              "de": "Inoffizielle Offline-Kopie"}
NOTICE = {
    "hu": ("Fontos tudnivalók", [
        "Ez a Volkswagen digitális kezelési útmutatójának <b>nem hivatalos offline másolata</b>, "
        "amely {date} napon készült egy ingyenes eszközzel. A Volkswagen AG nem készítette, nem "
        "ellenőrizte és nem hagyta jóvá; az eszköz nem áll kapcsolatban a Volkswagennel.",
        "Kiadás: <b>{edition}</b>. A Volkswagen rendszeresen frissíti a digitális kézikönyvet; ez a "
        "másolat <b>nem frissül automatikusan</b>. Az aktuális változat: {link}",
        "Ha bármi eltér a jármű kijelzőjén, a hivatalos kézikönyvben vagy a Volkswagen-partnernél "
        "kapott információtól, azok az irányadók. Mindig tartsa be a biztonsági figyelmeztetéseket.",
        "A tartalom a Volkswagen AG tulajdona. A másolat kizárólag saját, személyes használatra "
        "szolgál; a felhasználás saját felelősségre történik.",
    ]),
    "en": ("Important notice", [
        "This is an <b>unofficial offline copy</b> of the Volkswagen digital owner's manual, created "
        "on {date} with a free tool. It was not created, reviewed or endorsed by Volkswagen AG, and "
        "the tool is not affiliated with Volkswagen.",
        "Edition: <b>{edition}</b>. Volkswagen updates the digital manual regularly; this copy is "
        "<b>not updated automatically</b>. Current version: {link}",
        "If anything here differs from the vehicle's display, the official manual or your Volkswagen "
        "partner, those take priority. Always follow the safety warnings.",
        "The content belongs to Volkswagen AG. This copy is for your own personal use only; you use "
        "it at your own risk.",
    ]),
    "de": ("Wichtiger Hinweis", [
        "Dies ist eine <b>inoffizielle Offline-Kopie</b> der digitalen Betriebsanleitung von "
        "Volkswagen, erstellt am {date} mit einem kostenlosen Werkzeug. Sie wurde von der Volkswagen "
        "AG weder erstellt noch geprüft oder genehmigt; das Werkzeug steht in keiner Verbindung zu "
        "Volkswagen.",
        "Ausgabe: <b>{edition}</b>. Volkswagen aktualisiert die digitale Anleitung regelmäßig; diese "
        "Kopie wird <b>nicht automatisch aktualisiert</b>. Aktuelle Version: {link}",
        "Bei Abweichungen gelten die Anzeigen im Fahrzeug, die offizielle Anleitung und Ihr "
        "Volkswagen Partner. Beachten Sie immer die Sicherheitshinweise.",
        "Die Inhalte gehören der Volkswagen AG. Diese Kopie ist nur für den persönlichen Gebrauch "
        "bestimmt; die Nutzung erfolgt auf eigene Verantwortung.",
    ]),
}

# Cover label when the identifier is a part number (model link) instead of a VIN
PART_LABEL = {"hu": "Cikkszám", "de": "Teilenummer", "en": "Part no.", "pl": "Numer części",
              "cs": "Číslo dílu", "sk": "Číslo dielu", "ro": "Cod piesă", "es": "Referencia",
              "it": "Codice", "fr": "Référence", "nl": "Onderdeelnummer"}

HITS_LABEL = {"hu": "találat a szövegben", "en": "matches in the text", "de": "Treffer im Text"}

SEARCH_LABEL = {"hu": "Keresés a tartalomban…", "de": "Inhalt durchsuchen…", "pl": "Szukaj…",
                "cs": "Hledat…", "sk": "Hľadať…", "ro": "Caută…", "es": "Buscar…",
                "it": "Cerca…", "fr": "Rechercher…", "nl": "Zoeken…"}


LOADING_LABEL = {"hu": "Betöltés…", "en": "Loading…", "de": "Wird geladen…"}

# HTML labels: warning lights page ({src} = source topic), colours, print, favourites
LIGHTS = {
    "hu": {"title": "Visszajelző lámpák", "intro": "Koppints egy szimbólumra a jelentéséért. A lista a kézikönyv „{src}” részéből készült.",
           "more": "Bővebben a kézikönyvben", "close": "Bezárás", "open": "Megnyitás a kézikönyvben", "print": "Fejezet nyomtatása",
           "fav": "Kedvencekhez", "favOn": "Kedvenc", "favAdd": "Hozzáadás a kedvencekhez (ebben a böngészőben marad meg)",
           "favRemove": "Eltávolítás a kedvencek közül", "favs": "Kedvencek",
           "red": "Piros", "yellow": "Sárga", "green": "Zöld", "blue": "Kék", "grey": "Szürke", "white": "Fehér", "other": "Egyéb"},
    "en": {"title": "Warning lights", "intro": "Tap a symbol to see what it means. The list comes from the manual's section “{src}”.",
           "more": "More in the manual", "close": "Close", "open": "Open in the manual", "print": "Print chapter",
           "fav": "Add to favourites", "favOn": "Favourite", "favAdd": "Add to favourites (saved in this browser)",
           "favRemove": "Remove from favourites", "favs": "Favourites",
           "red": "Red", "yellow": "Yellow", "green": "Green", "blue": "Blue", "grey": "Grey", "white": "White", "other": "Other"},
    "de": {"title": "Kontrollleuchten", "intro": "Tippen Sie auf ein Symbol, um seine Bedeutung zu sehen. Die Liste stammt aus dem Abschnitt „{src}“ der Anleitung.",
           "more": "Mehr in der Anleitung", "close": "Schließen", "open": "In der Anleitung öffnen", "print": "Kapitel drucken",
           "fav": "Zu Favoriten", "favOn": "Favorit", "favAdd": "Zu Favoriten hinzufügen (in diesem Browser gespeichert)",
           "favRemove": "Aus Favoriten entfernen", "favs": "Favoriten",
           "red": "Rot", "yellow": "Gelb", "green": "Grün", "blue": "Blau", "grey": "Grau", "white": "Weiß", "other": "Sonstige"},
}

IMG_MAX_W = 1200    # px; ~170 dpi at A4 text width, plenty on screen
JPEG_Q = 80


def shrink_image(raw, ctype):
    """
    Shrink an image for embedding. VW serves photos as PNG too; as JPEG they are about
    5x smaller. Transparent images (icons) and line drawings stay PNG when JPEG is not
    much smaller (JPEG would smear the lines).
    Returns (bytes, content-type).
    """
    if not pymupdf or ctype not in ("image/png", "image/jpeg"):
        return raw, ctype
    try:
        pm = pymupdf.Pixmap(raw)
        if pm.alpha:
            alpha = bytes(pm.samples_mv[pm.n - 1::pm.n])
            if alpha.translate(None, b"\xff"):          # real transparency
                if pm.width <= IMG_MAX_W:
                    return raw, ctype
                pm = pymupdf.Pixmap(pm, IMG_MAX_W, round(pm.height * IMG_MAX_W / pm.width), None)
                png = pm.tobytes("png")
                return (png, "image/png") if len(png) < len(raw) else (raw, ctype)
            pm = pymupdf.Pixmap(pm, 0)                    # alpha channel not needed
        if pm.colorspace and pm.colorspace.n not in (1, 3):
            pm = pymupdf.Pixmap(pymupdf.csRGB, pm)
        if pm.width > IMG_MAX_W:
            pm = pymupdf.Pixmap(pm, IMG_MAX_W, round(pm.height * IMG_MAX_W / pm.width), None)
        jpg = pm.tobytes("jpg", jpg_quality=JPEG_Q)
        png = pm.tobytes("png")
        best = min((raw, ctype), (png, "image/png"), key=lambda x: len(x[0]))
        # JPEG only when much smaller (photo); line drawings stay PNG
        return (jpg, "image/jpeg") if len(jpg) < 0.6 * len(best[0]) else best
    except Exception:
        return raw, ctype


# Groups of adjacent links ("→ X, → X"): VW adds one link per equipment variant.
# Same target -> keep one; same text but different target -> add where each one leads.
_XREF = r'<a class="xref" href="#[^"]+"[^>]*>(?:(?!</a>).)*</a>'
_LINK_GROUP = re.compile(_XREF + r'(?:\s*(?:[,;/]|és|und|and)?\s*' + _XREF + r')+', re.S)
_LINK_ONE = re.compile(r'<a class="xref" href="#([^"]+)"[^>]*>((?:(?!</a>).)*)</a>', re.S)


def tidy_link_groups(s, where):
    """where(target_id) -> (topic title, section title), used to tell same-text links apart."""
    def group(m):
        txt = lambda l: norm(html.unescape(re.sub(r"<[^>]+>", "", l.group(2))))
        links, seen = [], set()
        for l in _LINK_ONE.finditer(m.group(0)):
            # same target, or same text into the same topic -> one link is enough
            k = (txt(l), where(l.group(1)))
            if l.group(1) not in seen and k not in seen:
                seen.update((l.group(1), k))
                links.append(l)
        if len(links) == 1:
            return links[0].group(0)
        out = []
        for l in links:
            same = [x for x in links if txt(x) == txt(l)]
            if len(same) > 1:
                labels = [where(x.group(1)) for x in same]
                k = 0 if len({lb[0] for lb in labels}) == len(labels) else 1
                ctx = where(l.group(1))[k]
                if ctx:
                    out.append(l.group(0)[:-4] + f'<small class="ctx"> · {html.escape(ctx)}</small></a>')
                    continue
            out.append(l.group(0))
        return ", ".join(out)
    return _LINK_GROUP.sub(group, s)


def flatten_tree(data):
    """
    The topictree JSON: {"topicTreeId":..., "rootNode":{"nodeId","title",
    "targetTopicId"(may be null),"children":[...]}}
    Returns [(topic_id or None, title, depth)] in depth-first order.
    The root (depth 0) is left out; main chapters have depth 1.
    """
    out = []

    def rec(node, depth):
        if depth > 0:
            out.append((node.get("targetTopicId"), (node.get("title") or "").strip(), depth))
        for c in node.get("children") or []:
            rec(c, depth + 1)

    rec(data["rootNode"], 0)
    return out


async def click_if(page, pattern, timeout=4000):
    try:
        await page.get_by_role("button", name=re.compile(pattern, re.I)).first.click(timeout=timeout)
        return True
    except Exception:
        return False


def norm(s):
    """For comparisons: lower case, no accents, single spaces."""
    s = unicodedata.normalize("NFD", html.unescape(re.sub(r"<[^>]+>", "", s)))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.lower().split())


# --------------------------------------------------------------------------------------
# Layout
# --------------------------------------------------------------------------------------

LAYOUT_CSS = r"""
:root{
  --ink:#1b1e24; --muted:#5b6472; --navy:#001e50; --accent:#0040c5; --line:#dde2ea;
  --soft:#f3f5f9; --hover:#e3e9f3; --paper:#ffffff;
  --font:"Inter","Segoe UI","Noto Sans","Helvetica Neue",Arial,sans-serif;
  --dy-topic-font-family:var(--font); --dy-topic-font-family-bold:var(--font);
  --dy-topic-font-family-head:var(--font);
  color-scheme:light;
}
*{box-sizing:border-box}
html{scroll-padding-top:20px;-webkit-text-size-adjust:100%}
body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.6 var(--font)}

/* ---- frame: sidebar + content ---- */
.layout{display:grid;grid-template-columns:330px minmax(0,1fr)}
.sidebar{position:sticky;top:0;height:100vh;overflow:auto;background:var(--soft);
  border-right:1px solid var(--line);padding:22px 14px 40px}
.brand{display:block;padding:6px 8px 10px;border-radius:10px;text-decoration:none;color:inherit}
.brand:hover{background:var(--hover)}
.side-toc{display:block;margin:0 8px 8px;font-size:13.5px;font-weight:600;color:var(--accent);text-decoration:none}
.side-toc:hover{text-decoration:underline}
.brand .k{font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
.brand .m{font-size:20px;font-weight:700;color:var(--navy);line-height:1.25}
.brand .v{font-size:12.5px;color:var(--muted);font-variant-numeric:tabular-nums}
.search{position:sticky;top:-22px;background:var(--soft);padding:8px 0 12px;z-index:1}
.search input{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:10px;
  font:inherit;font-size:14px;background:#fff;color:var(--ink);outline:none}
.search input:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(0,64,197,.15)}
.nav{font-size:14px}
.nav .ch{margin:1px 0}
.nav .row{display:flex;align-items:stretch;border-radius:8px}
.nav .row:hover{background:var(--hover)}
.nav .row a{flex:1;display:flex;gap:8px;align-items:baseline;padding:6px 8px;border-radius:8px;
  font-weight:600;color:var(--navy);text-decoration:none}
.nav .row .n{color:var(--accent);font-variant-numeric:tabular-nums;min-width:1.6em}
.nav .row a.active .n{color:inherit}
.nav .tg{flex:none;width:34px;border:0;background:none;cursor:pointer;border-radius:8px;color:var(--muted)}
.nav .tg::before{content:"";display:inline-block;width:7px;height:7px;border:solid currentColor;
  border-width:0 2px 2px 0;transform:rotate(-45deg);transition:transform .15s}
.nav .ch.open>.row .tg::before{transform:rotate(45deg)}
.nav .tg:hover{background:var(--line);color:var(--navy)}
.nav .ch>ul{display:none}.nav .ch.open>ul{display:block}
.nav ul{list-style:none;margin:2px 0 8px;padding:0 0 0 30px}
.nav li a{display:block;padding:3px 8px;border-radius:6px;color:var(--ink);text-decoration:none;line-height:1.4}
.nav li.l3 a{padding-left:20px;color:var(--muted);font-size:13.5px}
.nav li.grp>a{font-weight:600}
.nav li a:hover{background:var(--hover)}
.nav a.active{background:var(--navy);color:#fff!important}.nav a.active:hover{background:#0a3a8c}
.nav .hide{display:none}
.menu-btn{display:none}
.totop{position:fixed;right:22px;bottom:22px;width:44px;height:44px;border-radius:50%;border:0;
  background:var(--navy);color:#fff;font-size:20px;cursor:pointer;opacity:0;pointer-events:none;
  transition:opacity .2s;box-shadow:0 4px 14px rgba(0,30,80,.25)}
.totop.show{opacity:1;pointer-events:auto}
main{width:100%;max-width:880px;margin:0 auto;padding:40px 48px 160px}

/* ---- cover ---- */
.cover{display:flex;flex-direction:column;min-height:80vh;padding:24px 0 8px}
.cover .kicker{font-size:13px;letter-spacing:.14em;text-transform:uppercase;color:var(--accent);font-weight:600}
.cover .model{font-size:54px;line-height:1.05;font-weight:800;color:var(--navy);margin:14px 0 6px;letter-spacing:-.02em}
.cover .sub{font-size:20px;color:var(--muted)}
.cover .car{flex:1;display:flex;align-items:center;justify-content:center;padding:28px 0}
.cover .car img{max-width:100%;max-height:340px}
.cover .meta{display:grid;grid-template-columns:repeat(3,auto);gap:4px 36px;justify-content:start;
  border-top:3px solid var(--navy);padding-top:16px}
.cover .meta div{font-size:11px;letter-spacing:.1em;text-transform:uppercase;color:var(--muted)}
.cover .meta b{display:block;font-size:16px;letter-spacing:0;text-transform:none;color:var(--ink);
  font-variant-numeric:tabular-nums}

/* ---- while loading only the cover shows (JS at the end switches on paging) ---- */
html.js body:not(.paged) main>.page:not(:first-child),html.js body:not(.paged) .pager{display:none}
.loading{display:none}
html.js body:not(.paged) .loading{display:block;position:fixed;left:50%;bottom:28px;transform:translateX(-50%);
  z-index:50;background:var(--navy);color:#fff;padding:10px 20px;border-radius:99px;font-weight:600;
  font-size:14px;box-shadow:0 4px 14px rgba(0,30,80,.25);animation:pulse 1.4s ease-in-out infinite}
@keyframes pulse{50%{opacity:.6}}
/* ---- warning lights (HTML only; JS builds it from the instrument-cluster symbol table) ---- */
[hidden]{display:none!important}
i.lamp{display:inline-block;width:.85em;height:.85em;border-radius:50%;background:#f2b100;
  box-shadow:0 0 0 3px rgba(242,177,0,.25);margin-right:.55em;vertical-align:-.05em}
.side-lights{display:block;margin:-6px 0 12px;padding:4px 0;font-weight:600;color:var(--navy);text-decoration:none;font-size:14px}
.side-lights:hover{color:var(--accent)}
.toc-lights{display:flex!important;align-items:center;gap:6px;margin:0 0 26px;padding:16px 18px!important;
  border:1px solid var(--line);border-radius:14px;background:var(--soft);text-decoration:none;color:var(--navy);font-weight:700;font-size:1.05em}
.toc-lights span{flex:1}.toc-lights:hover{border-color:var(--accent)}
.lights .lead{color:var(--muted);margin:0 0 24px}
.lgroup{margin:0 0 28px}
.lg-title{display:flex;align-items:center;gap:8px;font-weight:700;color:var(--navy);margin:0 0 10px}
.lg-title i{width:12px;height:12px;border-radius:50%;background:var(--c)}
.lg-title small{color:var(--muted);font-weight:500}
.lgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(128px,1fr));gap:10px}
.ltile{display:flex;flex-direction:column;align-items:stretch;padding:0;border:1px solid var(--line);
  border-radius:12px;background:#fff;cursor:pointer;font:inherit;color:var(--ink);text-align:center;overflow:hidden}
.ltile:hover,.ltile:focus-visible{border-color:var(--accent);box-shadow:0 4px 14px rgba(0,30,80,.12);outline:none}
.lic{background:#0b0d12;display:flex;align-items:center;justify-content:center;gap:6px;height:72px;
  border-bottom:3px solid var(--c)}
.lic img{width:auto!important;height:40px!important;max-width:100%;object-fit:contain;margin:0!important}
.ltile>span{margin:8px 8px 10px;font-size:12.5px;hyphens:auto;overflow-wrap:anywhere;line-height:1.3;display:-webkit-box;-webkit-line-clamp:3;
  -webkit-box-orient:vertical;overflow:hidden}
.nolink{font-style:inherit}
a.xref small.ctx{font-style:normal;color:var(--muted);font-size:.9em}
.c-red{--c:#e4002c}.c-yellow{--c:#f2b100}.c-green{--c:#1f9d55}.c-blue{--c:#2f6fe0}
.c-grey{--c:#8a93a3}.c-white{--c:#c9cfd8}.c-other{--c:#c9cfd8}
.ldlg{position:fixed;inset:0;z-index:60;background:rgba(0,20,50,.45);display:flex;align-items:center;
  justify-content:center;padding:16px}
.ldlg .box{background:#fff;border-radius:16px;max-width:660px;width:100%;max-height:86vh;overflow:auto;
  box-shadow:0 18px 50px rgba(0,20,50,.35)}
.ldlg .head{display:flex;gap:14px;align-items:center;padding:14px 16px;background:#0b0d12;
  border-bottom:4px solid var(--c);position:sticky;top:0}
.ldlg .head .lic{height:auto;border:0;background:none}
.ldlg .head img{height:56px!important}
.ldlg .x{margin-left:auto;border:0;background:rgba(255,255,255,.12);color:#fff;width:38px;height:38px;
  border-radius:50%;font-size:20px;cursor:pointer;flex:none}
.ldlg .body{padding:16px 20px 20px}
.ldlg .body dd{margin:0}
.ldlg .body img{height:1.5em!important;width:auto!important;vertical-align:-.35em;margin:0 .15em 0 0!important}
.ldlg .ht{color:#fff;font-weight:700;font-size:1.05em;line-height:1.3}
.ldlg .body p{margin:.35em 0 .6em}
.ldlg .more{border-top:1px solid var(--line);margin-top:12px;padding-top:12px}
.ldlg .more b{display:block;font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin-bottom:4px}
.ldlg .more a{display:block;padding:5px 0;color:var(--accent);text-decoration:none}
.ldlg .more a:hover{text-decoration:underline}
/* ---- paging on screen: one "page" at a time (chapter title page / section) ---- */
body.paged main>.page{display:none}
body.paged main>.page.current{display:block;animation:fadein .18s ease-out}
@keyframes fadein{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.pager{display:none}
body.paged .pager{display:grid;grid-template-columns:1fr auto 1fr;gap:12px;margin-top:56px;
  border-top:1px solid var(--line);padding-top:22px}
.pager a{display:block;min-width:0;overflow-wrap:anywhere;padding:14px 16px;border:1px solid var(--line);border-radius:12px;
  text-decoration:none;color:var(--navy);font-weight:600;line-height:1.3;min-height:66px;
  display:flex;flex-direction:column;justify-content:center}
.pager a:hover{border-color:var(--accent);background:var(--soft)}
.pager a small{display:block;font-size:12px;font-weight:500;letter-spacing:.06em;text-transform:uppercase;
  color:var(--muted);margin-bottom:4px}
.pager .next{text-align:right;align-items:flex-end}
.pager a.home{display:flex;align-items:center;justify-content:center;min-height:66px;padding:0 18px;
  font-weight:600;color:var(--navy);white-space:nowrap}
.pager a.off{visibility:hidden}

/* ---- notice page ---- */
.notice{max-width:40em;margin:2em 0;padding:2em 2.2em;border:1px solid var(--line);border-left:6px solid #e05206;
  border-radius:14px;background:#fffaf6}
.notice-title{font-size:1.6em;font-weight:800;color:var(--navy);margin-bottom:.7em}
.notice p{margin:0 0 .9em}
.notice a.xref{overflow-wrap:anywhere}
.side-notice{display:block;margin:18px 8px 0;font-size:13px;color:var(--muted);text-decoration:none}
.side-notice:hover{color:var(--accent)}

/* ---- full-text search ---- */
.results{font-size:13.5px;margin:0 0 12px}
.results .count{color:var(--muted);padding:2px 8px 6px;font-size:12.5px}
.results a{display:block;padding:7px 8px;border-radius:8px;color:var(--ink);text-decoration:none}
.results a:hover{background:var(--hover)}
.results a b{display:block;color:var(--navy);font-weight:600;line-height:1.3}
.results a span{display:block;color:var(--muted);font-size:12.5px;line-height:1.4;margin-top:2px}
.results mark{background:#ffe27a;color:inherit;border-radius:2px}
::highlight(hit){background:#ffe27a;color:inherit}

/* ---- contents ---- */
.toc .toc-title{font-size:28px;font-weight:800;color:var(--navy);margin:0 0 18px;
  border-bottom:3px solid var(--navy);padding-bottom:8px}
.toc a{display:flex;align-items:baseline;gap:8px;color:var(--ink);text-decoration:none}
.toc .l1{font-weight:700;color:var(--navy);margin-top:10px;font-size:11.5pt}
.toc .l2{padding-left:30px;font-size:10pt;color:#333}
.toc .num{min-width:22px;color:var(--accent);font-variant-numeric:tabular-nums}
.toc .dots{flex:1;border-bottom:1px dotted #aab2bf;transform:translateY(-4px)}
.toc .pg{width:30px;text-align:right;font-variant-numeric:tabular-nums}

/* ---- chapters and topics (in em, so the PDF keeps the same proportions) ---- */
.entry{margin-top:2.5em}
.chapter{margin-top:4.5em}
/* chapter title page: light (pale card on screen, white in the PDF and on paper), navy text */
.chapter-hero{background:var(--soft);color:var(--navy);border:1px solid var(--line);border-radius:18px;
  padding:2.6em 2.6em 2.2em;margin:0 0 1.8em;display:flex;flex-direction:column}
.chapter-num{font-size:4.4em;font-weight:200;line-height:1;color:var(--accent);font-variant-numeric:tabular-nums}
.chapter-hero h1.entry-title{color:var(--navy);font-size:2.4em;margin:.25em 0 0}
.chapter-toc{list-style:none;margin:2em 0 0;padding:1.4em 0 0;border-top:1px solid var(--line);
  columns:2;column-gap:2.2em}
.chapter-toc li{break-inside:avoid}
.chapter-toc a{display:flex;justify-content:space-between;gap:.8em;padding:.32em 0;color:var(--ink);
  text-decoration:none;line-height:1.35}
.chapter-toc a:hover{color:var(--accent)}
.chapter-toc .pg{color:var(--accent);font-variant-numeric:tabular-nums}
h1.entry-title{font-size:2em;line-height:1.15;margin:0;color:var(--navy);font-weight:800;letter-spacing:-.01em}
h2.entry-title{font-size:1.45em;line-height:1.25;margin:0 0 .6em;color:var(--navy);font-weight:750;
  border-bottom:3px solid var(--navy);padding-bottom:.35em}
h3.entry-title{font-size:1.125em;line-height:1.3;margin:0 0 .55em;color:var(--navy);font-weight:700}
.crumb{display:flex;justify-content:space-between;gap:1em;font-size:.75em;letter-spacing:.1em;
  text-transform:uppercase;color:var(--accent);font-weight:600;margin-bottom:.3em}
a.up{text-transform:none;letter-spacing:0;font-weight:500;color:var(--muted);text-decoration:none;white-space:nowrap}
a.up:hover{color:var(--accent)}
.chapter-hero{position:relative}
.tools{display:inline-flex;align-items:center;gap:1.2em}
.chapter-hero .tools{position:absolute;top:1.4em;right:1.6em}
.chapter-hero a.up{font-size:.8em}
.print-ch{font:inherit;text-transform:none;letter-spacing:0;font-weight:500;color:var(--muted);background:none;
  border:0;padding:0;cursor:pointer;white-space:nowrap;display:inline-flex;align-items:center;gap:.4em}
.print-ch svg{width:1.15em;height:1.15em}
.print-ch:hover{color:var(--accent)}
/* favourites: star button in .tools, list in the sidebar and on the contents page */
.fav-btn{font:inherit;text-transform:none;letter-spacing:0;font-weight:500;color:var(--muted);background:none;
  border:0;padding:0;cursor:pointer;white-space:nowrap;display:inline-flex;align-items:center;gap:.4em}
.fav-btn svg{width:1.2em;height:1.2em}
.fav-btn:hover{color:var(--accent)}
.fav-btn.on{color:#c98a00}.fav-btn.on svg{fill:#f2b100}
.chapter-hero .fav-btn{font-size:.8em}
i.star{display:inline-block;width:.95em;height:.95em;margin-right:.5em;vertical-align:-.1em;background:#f2b100;
  clip-path:polygon(50% 0,61% 35%,98% 35%,68% 57%,79% 91%,50% 70%,21% 91%,32% 57%,2% 35%,39% 35%)}
.favs{margin:0 0 14px;padding:10px 12px;border:1px solid var(--line);border-radius:12px;background:#fff}
.fav-title{font-weight:700;color:var(--navy);font-size:13.5px;margin-bottom:4px}
.favs ul,.toc-favs ul{list-style:none;margin:0;padding:0}
.favs a{display:block;padding:4px 0;color:var(--ink);text-decoration:none;font-size:13.5px;line-height:1.35}
.favs a:hover{color:var(--accent)}
.favs a small,.toc-favs a small{display:block;font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
.toc-favs{margin:-14px 0 26px;padding:14px 18px;border:1px solid var(--line);border-radius:14px}
.toc-favs .fav-title{font-size:1.05em;margin-bottom:6px}
.toc-favs ul{columns:2;column-gap:2em}
.toc-favs li{break-inside:avoid}
.toc-favs a{display:block!important;padding:5px 0!important;color:var(--ink);text-decoration:none}
.toc-favs a:hover{color:var(--accent)}
.chapter-hero .print-ch{font-size:.8em}
.entry.d2{margin-top:3.2em}
.entry.d3{margin-top:1.9em}
h1,h2,h3,.chapter-hero,.crumb{break-after:avoid;page-break-after:avoid}

/* ---- VW content tweaks ---- */
.topic-content{font-size:inherit!important;line-height:inherit!important;color:inherit!important;
  overflow-wrap:anywhere}
/* Nothing may be wider than the page, or Chromium shrinks the whole PDF. */
.topic-content table{max-width:100%}
.topic-content table td,.topic-content table th{white-space:normal!important}
.topic-content img{max-width:100%}
.topic-content::after{content:"";display:block;clear:both}
.topic-content [data-type=block]{float:none!important}
.topic-content p,.topic-content div[data-role=list-intro]{font-size:inherit;line-height:inherit;margin:0 0 .55em}
.topic-content p[data-type=titel][data-role=bridgehead]{font-size:1.08em;line-height:1.35;color:var(--navy);
  font-weight:700;margin:1.3em 0 .45em;padding-top:0;break-after:avoid}
.topic-content p[data-class=vw-abstract]{font-size:1.06em;color:#3a4150;border-left:3px solid var(--accent);
  padding:2px 0 2px 14px;margin:.4em 0 1em}
.topic-content figure{margin:18px 0;break-inside:avoid}
/* keep image aspect ratio: when the height is capped, object-fit keeps the proportions */
.topic-content figure img,.topic-content img[data-type=bild]{height:auto!important;max-height:120mm;
  object-fit:contain}
.topic-content figure figcaption{font-size:.86em;line-height:1.4;color:var(--muted);margin:6px 0 0}
.topic-content div[data-class=safety-iso_7010]{border-radius:10px;margin:18px 0;break-inside:avoid}
.topic-content div[data-class=safety-iso_7010] div[data-role=signalword-panel]{border-radius:10px 10px 0 0}
.topic-content div[data-class=safety-iso_7010] div[data-role=signalword-panel] p,
.topic-content div[data-class=safety-iso_7010] div[data-role=message-panel] p{line-height:1.45}
.topic-content div[data-role~=info-container]{background:var(--soft);border-radius:10px;padding:10px 12px;
  margin:14px 0;break-inside:avoid}
.topic-content div[data-type~=table] table{font-size:.93em;margin:12px 0}
.topic-content table td,.topic-content table th{padding:6px 8px;vertical-align:top}
.topic-content tr{break-inside:avoid}
.topic-content li{margin:.15em 0}
a.xref{color:var(--accent);text-decoration:none;border-bottom:1px solid rgba(0,64,197,.35)}
a.xref:hover{border-bottom-color:currentColor}

.chapter-toc .pg,.toc .pg,.toc .dots{display:none}
.toc a{padding:3px 0}.toc a:hover span{color:var(--accent)}
.entry-title.h2{font-size:1.45em;line-height:1.25;margin:0 0 .6em;color:var(--navy);font-weight:750;
  border-bottom:3px solid var(--navy);padding-bottom:.35em}

/* ---- narrow screens (screen only: the A4 print width is also < 900px!) ---- */
@media screen and (max-width:900px){
  .fav-btn span,.print-ch span{display:none}   /* icons only on phones (label in the title attribute) */
  .toc-favs ul{columns:1}
  .ldlg{align-items:flex-end;padding:0}.ldlg .box{border-radius:16px 16px 0 0;max-height:82vh}
  .lgrid{grid-template-columns:repeat(auto-fill,minmax(104px,1fr))}
  /* pager on phones: prev/next side by side, contents button full width below */
  body.paged .pager{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
  .pager a{min-width:0;overflow-wrap:anywhere;padding:12px}
  .pager a.home{grid-column:1/-1;grid-row:2;min-height:48px}
  .chapter-toc{columns:1}
  .chapter-hero{padding:1.8em 1.4em}
  .layout{display:block}
  .sidebar{position:fixed;inset:0 auto 0 0;width:min(86vw,340px);z-index:20;transform:translateX(-100%);
    transition:transform .2s;box-shadow:0 0 40px rgba(0,0,0,.2)}
  .sidebar.open{transform:none}
  /* with the menu open the button moves outside it, to the right, as a "✕" (so it does not cover the menu) */
  body.menu-open .menu-btn{left:auto;right:12px;font-size:0;padding:9px 13px}
  body.menu-open .menu-btn::after{content:"✕";font-size:16px}
  html{scroll-padding-top:72px}
  body::before{content:"";position:fixed;inset:0 0 auto 0;height:56px;z-index:19;
    background:rgba(255,255,255,.94);border-bottom:1px solid var(--line);backdrop-filter:blur(6px)}
  .menu-btn{display:block;position:fixed;left:12px;top:9px;z-index:21;border:0;border-radius:10px;
    background:var(--navy);color:#fff;font:600 14px var(--font);padding:9px 14px;cursor:pointer}
  main{padding:64px 16px 120px}
  .cover .model{font-size:38px}
  .cover .meta{grid-template-columns:1fr 1fr}
  .topic-content div[data-class=vw-layout-narrow]{width:100%!important}
}

/* ---- print / PDF ---- */
@media print{
  /* print background colours even with the browser's default setting */
  *{-webkit-print-color-adjust:exact;print-color-adjust:exact}
  .chapter-hero,.cover{break-inside:avoid}
  .chapter-hero{background:#fff;border:0;border-radius:0;padding-left:0;padding-right:0}
  /* same look as on screen with a smaller base size; everything scales in em */
  body{font-size:10.5pt;line-height:1.6}
  .sidebar,.menu-btn,.totop,.loading,#lights,.ldlg,.toc-lights,.print-ch,.fav-btn,.toc-favs{display:none!important}
  /* "Print chapter": only that chapter's pages; the PDF page numbers do not apply here */
  body.print-chapter main>.page:not(.print-me){display:none!important}
  body.print-chapter main>.page.print-first{break-before:auto!important}
  body.print-chapter .pg,body.print-chapter .dots{display:none!important}
  .layout{display:block}
  main{max-width:none;padding:0;margin:0}
  .cover{min-height:0;height:262mm;border:0;margin:0;padding:6mm 0 0}
  .cover .model{font-size:40pt}
  .cover .car img{max-height:95mm}
  /* every "page" (cover, contents, chapter title page, section) starts on a new PDF page */
  main>.page{display:block!important;animation:none!important;break-before:page}
  main>.page:first-child,main>.page.nobreak{break-before:auto}
  .pager{display:none!important}
  .chapter{margin-top:0}
  .chapter-hero{height:262mm;margin:0}
  .chapter-toc{margin-top:auto}
  .chapter-toc .pg,.toc .pg,.toc .dots{display:inline;display:revert}
  .entry.d2{margin-top:0}
  .topic-content figure img,.topic-content img[data-type=bild]{max-height:105mm}
}
"""

LAYOUT_JS = r"""
(function(){
  const strip = s => s.normalize('NFD').replace(/[̀-ͯ]/g,'').toLowerCase();
  const nav = document.querySelector('.nav');
  const input = document.querySelector('.search input');
  // chapters open/close: only the arrow closes; the chapter link always navigates and opens
  const setOpen = (ch, on) => {
    ch.classList.toggle('open', on);
    const b = ch.querySelector(':scope > .row .tg'); if (b) b.setAttribute('aria-expanded', on);
  };
  nav.addEventListener('click', e => {
    const tg = e.target.closest('.tg');
    if (tg) { const ch = tg.closest('.ch'); setOpen(ch, !ch.classList.contains('open')); return; }
    const a = e.target.closest('.row a'); if (a) setOpen(a.closest('.ch'), true);
  });
  input.addEventListener('input', () => {
    const q = strip(input.value.trim());
    nav.querySelectorAll('.ch').forEach(d => {
      let any = false;
      d.querySelectorAll('li').forEach(li => {
        const hit = !q || strip(li.textContent).includes(q);
        li.classList.toggle('hide', !hit); any = any || hit;
      });
      const own = !q || strip(d.querySelector('.row').textContent).includes(q);
      d.classList.toggle('hide', !(any || own));
      setOpen(d, q ? any : d.contains(nav.querySelector('a.active')));
    });
  });
  // full-text search: hits with snippets above the menu, highlighted on the page
  const resBox = document.querySelector('.results');
  let index = null, lastQ = '', timer = null, scrollToHit = null;
  // text with a space per block (paragraphs and cells must not run together in snippets)
  const BLOCK = /^(P|LI|TD|TH|DT|DD|DIV|H[1-6]|FIGCAPTION|TR|SECTION|ARTICLE)$/;
  const textOf = root => {
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT); let out = '', last = null;
    while (w.nextNode()) {
      let b = w.currentNode.parentElement; while (b && b !== root && !BLOCK.test(b.tagName)) b = b.parentElement;
      if (last && b !== last) out += ' ';
      out += w.currentNode.data; last = b;
    }
    return out;
  };
  const buildIndex = () => index = [...document.querySelectorAll('main .entry[id]')].map(a => {
    const raw = textOf(a).replace(/\s+/g, ' ').trim();
    return {id: a.id, raw, norm: strip(raw),
            title: ((a.querySelector('.entry-title') || {}).textContent || '').trim()};
  });
  const fullSearch = () => {
    const q = strip(input.value.trim());
    lastQ = q.length >= 3 ? q : '';
    resBox.replaceChildren();
    if (!lastQ) { resBox.hidden = true; clearHits(); return; }
    if (!index) buildIndex();
    const hits = [];
    for (const it of index) { const i = it.norm.indexOf(q); if (i >= 0) hits.push([it, i]); }
    const c = document.createElement('div'); c.className = 'count';
    c.textContent = hits.length + ' ' + resBox.dataset.hits; resBox.append(c);
    for (const [it, i] of hits.slice(0, 80)) {
      const a = document.createElement('a'); a.href = '#' + it.id; a.className = 'hit';
      const b = document.createElement('b'); b.textContent = it.title;
      const s = document.createElement('span');
      const st = Math.max(0, i - 40), en = Math.min(it.raw.length, i + q.length + 70);
      const m = document.createElement('mark'); m.textContent = it.raw.slice(i, i + q.length);
      s.append((st > 0 ? '…' : '') + it.raw.slice(st, i), m,
               it.raw.slice(i + q.length, en) + (en < it.raw.length ? '…' : ''));
      a.append(b, s); resBox.append(a);
    }
    resBox.hidden = false;
    if (shown) markHits(shown);
  };
  input.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(fullSearch, 220); });
  const hl = window.CSS && CSS.highlights && window.Highlight;
  function clearHits() { if (hl) CSS.highlights.delete('hit'); }
  function markHits(root, target) {
    clearHits();
    if (!lastQ || !hl) return null;
    const ranges = [], w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    while (w.nextNode()) {
      const n = w.currentNode, t = strip(n.data);
      for (let i = t.indexOf(lastQ); i >= 0; i = t.indexOf(lastQ, i + lastQ.length)) {
        try { const r = new Range(); r.setStart(n, i); r.setEnd(n, i + lastQ.length); ranges.push(r); } catch (e) {}
      }
    }
    if (ranges.length) CSS.highlights.set('hit', new Highlight(...ranges));
    return ranges.find(r => !target || target.contains(r.startContainer)) || null;
  }
  // highlight the current topic while scrolling
  const links = new Map([...nav.querySelectorAll('a[href^="#t"]')].map(a => [a.getAttribute('href').slice(1), a]));
  let current = null;
  const setActive = id => {
    const a = links.get(id); if (!a || a === current) return;
    if (current) current.classList.remove('active');
    current = a; a.classList.add('active');
    const d = a.closest('.ch'); if (d && !d.classList.contains('open') && !input.value) setOpen(d, true);
    a.scrollIntoView({block:'nearest'});
  };
  const obs = new IntersectionObserver(es => {
    const vis = es.filter(e => e.isIntersecting).sort((a,b) => a.boundingClientRect.top - b.boundingClientRect.top);
    if (vis.length) setActive(vis[0].target.id);
  }, {rootMargin:'0px 0px -70% 0px'});
  document.querySelectorAll('.entry[id]').forEach(e => obs.observe(e));
  // phone menu
  const sb = document.querySelector('.sidebar');
  const menuOpen = on => { sb.classList.toggle('open', on); document.body.classList.toggle('menu-open', on); };
  document.querySelector('.menu-btn').addEventListener('click', () => menuOpen(!sb.classList.contains('open')));
  sb.addEventListener('click', e => { if (e.target.closest('a')) menuOpen(false); });   // menu, favourites, warning lights
  // ---- warning lights: grid from the instrument-cluster symbol table (data-type="symbol-verzeichnis") ----
  const LL = (() => { try { return JSON.parse(document.getElementById('lights-l10n').textContent); } catch (e) { return null; } })();
  const lists = LL ? [...document.querySelectorAll('main [data-type="symbol-verzeichnis"]')] : [];
  const titleOf = a => ((a.querySelector('.entry-title') || {}).textContent || '').trim();
  const keyOf = t => strip(t.replace(/[→ ]/g, ' ').replace(/\s+/g, ' ').trim()).replace(/[.:,!]+$/, '');
  if (lists.length) {
    // the table's "→ Topic" links have no target: find it by title (topic, then subheading)
    const byTitle = new Map();
    document.querySelectorAll('main article.entry[id]').forEach(a => { const k = keyOf(titleOf(a)); if (k && !byTitle.has(k)) byTitle.set(k, a.id); });
    document.querySelectorAll('main [data-role="bridgehead"][id]').forEach(h => { const k = keyOf(h.textContent); if (k && !byTitle.has(k)) byTitle.set(k, h.id); });
    lists.forEach(l => l.querySelectorAll('a[data-role="static"]:not([href])').forEach(a => {
      const id = byTitle.get(keyOf(a.textContent)); if (id) a.href = '#' + id; }));
    // rows: an empty <dt> continues the previous symbol
    const items = [], seen = new Map();
    lists.forEach(l => l.querySelectorAll('dl > [data-dl-wrapper]').forEach(w => {
      const dt = w.querySelector(':scope > dt'), dd = w.querySelector(':scope > dd');
      if (!dd || /vw-dl-head/.test((dt && dt.dataset.class) || '')) return;
      const img = dt && dt.querySelector('img[data-i]');
      if (!img) { if (items.length) items[items.length - 1].dds.push(dd); return; }
      const col = (((dt.dataset.class || '') + ' ' + (img.dataset.class || '')).match(/vw-color-(\w+)/) || [])[1];
      const color = ['red', 'yellow', 'green', 'blue', 'grey', 'white'].includes(col) ? col : 'other';
      const key = [...dt.querySelectorAll('img[data-i]')].map(i => i.dataset.i).join('+') + color;
      if (seen.has(key)) { seen.get(key).dds.push(dd); return; }
      const it = {dt, color, dds: [dd]}; seen.set(key, it); items.push(it);
    }));
    // other places the symbol appears in the manual (e.g. troubleshooting)
    const uses = new Map();
    document.querySelectorAll('main article.entry img[data-i]').forEach(i => {
      if (i.closest('[data-type="symbol-verzeichnis"]')) return;
      const a = i.closest('article.entry'); if (!uses.has(i.dataset.i)) uses.set(i.dataset.i, new Set());
      uses.get(i.dataset.i).add(a);
    });
    const placeOf = a => {
      const head = a.closest('main > .page').querySelector('.entry-title');
      const t = titleOf(a), h = head ? head.textContent.trim() : '';
      return h && h !== t ? h + ' › ' + t : t;
    };
    const icon = dt => {   // copy of the symbol(s) without ids (no duplicate ids)
      const d = document.createElement('div'); d.className = 'lic';
      dt.querySelectorAll('img[data-i]').forEach(i => { const n = document.createElement('img'); n.alt = ''; n.dataset.i = i.dataset.i; d.append(n); });
      return d;
    };
    const caption = it => {
      // first a paragraph without images (skips the "STOP Do not drive on!" line), otherwise
      // any paragraph, without its links and symbols
      for (const strict of [true, false]) for (const dd of it.dds) for (const p of dd.querySelectorAll('p')) {
        if (strict && p.querySelector('img')) continue;
        const c = p.cloneNode(true); c.querySelectorAll('a, img').forEach(x => x.remove());
        const t = c.textContent.replace(/\s+/g, ' ').replace(/\s+([,;.])/g, '$1').replace(/[\s,;]+$/, '').trim();
        if (t.length > 2) return t;
      }
      return '';
    };
    const src = lists[0].closest('article.entry');
    const sec = document.createElement('section'); sec.className = 'page'; sec.id = 'lights';
    const box = document.createElement('div'); box.className = 'lights'; sec.append(box);
    box.innerHTML = '<div class="crumb"><span></span><a class="up" href="#toc"></a></div>'
      + '<div class="entry-title h2" role="heading" aria-level="2"></div><p class="lead"></p>';
    box.querySelector('.crumb span').textContent = (src.closest('main > .page').querySelector('.crumb span') || {}).textContent || '';
    box.querySelector('.up').textContent = LL.up;
    box.querySelector('.entry-title').textContent = LL.title;
    const lead = box.querySelector('.lead'), [pre, post] = LL.intro.split('{src}');
    const sl = document.createElement('a'); sl.href = '#' + src.id; sl.className = 'xref'; sl.textContent = titleOf(src);
    lead.append(pre, sl, post || '');
    for (const color of ['red', 'yellow', 'green', 'blue', 'white', 'grey', 'other']) {
      const its = items.filter(x => x.color === color); if (!its.length) continue;
      const g = document.createElement('div'); g.className = 'lgroup c-' + color;
      g.innerHTML = '<div class="lg-title"><i></i><span></span> <small></small></div><div class="lgrid"></div>';
      g.querySelector('.lg-title span').textContent = LL[color]; g.querySelector('small').textContent = '(' + its.length + ')';
      its.forEach(it => {
        const b = document.createElement('button'); b.type = 'button'; b.className = 'ltile c-' + color;
        const cap = document.createElement('span'); cap.textContent = caption(it); b.title = cap.textContent;
        b.append(icon(it.dt), cap); b.addEventListener('click', () => openLamp(it, b));
        g.querySelector('.lgrid').append(b);
      });
      box.append(g);
    }
    document.getElementById('toc').after(sec);
    document.querySelectorAll('.side-lights, .toc-lights').forEach(a => a.hidden = false);
    // details: popup (bottom sheet on phones)
    let dlg = null, opener = null;
    const closeLamp = () => { if (dlg) { dlg.remove(); dlg = null; if (opener) opener.focus(); } };
    function openLamp(it, from) {
      closeLamp(); opener = from;
      dlg = document.createElement('div'); dlg.className = 'ldlg c-' + it.color;
      dlg.innerHTML = '<div class="box" role="dialog" aria-modal="true"><div class="head"><button class="x" type="button">×</button></div><div class="body"></div></div>';
      const ht = document.createElement('div'); ht.className = 'ht'; ht.textContent = caption(it);
      dlg.querySelector('.head').prepend(icon(it.dt), ht);
      dlg.querySelector('.x').setAttribute('aria-label', LL.close);
      const body = dlg.querySelector('.body');
      it.dds.forEach(dd => { const c = dd.cloneNode(true); c.querySelectorAll('[id]').forEach(x => x.removeAttribute('id')); c.removeAttribute('id'); body.append(c); });
      const ids = new Set([...it.dt.querySelectorAll('img[data-i]')].map(i => i.dataset.i));
      const arts = new Set(); ids.forEach(i => (uses.get(i) || []).forEach(a => arts.add(a)));
      // topics already linked in the text above are not repeated in the list
      body.querySelectorAll('a[href^="#"]').forEach(l => {
        const t = byHash(l.getAttribute('href')); const a = t && t.closest('article.entry');
        if (a) { arts.delete(a); a.querySelectorAll('article.entry').forEach(x => arts.delete(x)); }
      });
      const more = document.createElement('div'); more.className = 'more';
      const mb = document.createElement('b'); mb.textContent = LL.more; more.append(mb);
      const own = document.createElement('a'); own.href = '#' + it.dds[0].closest('[data-dl-wrapper]').id; own.textContent = '→ ' + LL.open;
      if (own.hash.length > 1) more.append(own);
      [...arts].slice(0, 12).forEach(a => { const l = document.createElement('a'); l.href = '#' + a.id; l.textContent = '→ ' + placeOf(a); more.append(l); });
      body.append(more);
      dlg.addEventListener('click', e => { if (e.target === dlg || e.target.closest('.x')) closeLamp(); else if (e.target.closest('a[href^="#"]')) setTimeout(closeLamp); });
      document.body.append(dlg); fill(dlg); dlg.querySelector('.x').focus();
    }
    addEventListener('keydown', e => { if (e.key === 'Escape') closeLamp(); });
    addEventListener('popstate', closeLamp);
  }
  // paging: one page at a time (cover, contents, chapter title page, section)
  const pages = [...document.querySelectorAll('main > .page:not(#lights)')];
  const pager = document.querySelector('.pager');
  const prevA = pager.querySelector('.prev'), nextA = pager.querySelector('.next');
  const label = p => {
    const t = p.querySelector('.entry-title, .toc-title, .notice-title, .model');
    const n = p.querySelector('.chapter-num');
    const c = p.querySelector('.crumb > span');
    return {title: (n ? n.textContent + ' · ' : '') + (t ? t.textContent : ''), sub: c ? c.textContent : ''};
  };
  const idOf = p => p.id || (p.querySelector('[id]') || {}).id;
  const setPager = (a, p, arrow) => {
    if (!p) { a.classList.add('off'); return; }
    const l = label(p);
    a.classList.remove('off'); a.href = '#' + idOf(p);
    a.innerHTML = '<small></small><span></span>';
    const prev = arrow === 'prev';
    if (l.sub) {   // chapter label above, arrow next to it
      a.firstChild.textContent = prev ? '← ' + l.sub : l.sub + ' →';
      a.lastChild.textContent = l.title;
    } else {       // no label: the arrow goes next to the title
      a.firstChild.remove();
      a.lastChild.textContent = prev ? '← ' + l.title : l.title + ' →';
    }
  };
  // images: <img data-i="N"> -> src from the list at the end of the file; the current page
  // first, then the rest gradually (so printing has them all)
  let IMGS = [];
  try { IMGS = JSON.parse(document.getElementById('imgs').textContent); } catch (e) {}
  const fill = root => root.querySelectorAll('img[data-i]:not([src])').forEach(i => {
    const d = IMGS[+i.dataset.i]; if (d) i.src = d; });
  window.__fillImages = () => fill(document);
  addEventListener('beforeprint', window.__fillImages);
  // "Print chapter": the chapter title page + its sections (up to the next chapter)
  const isChapter = p => !!p.querySelector('article.entry.chapter');
  const chapterOf = p => {
    let s = pages.indexOf(p); if (s < 0) return null;
    while (s >= 0 && !isChapter(pages[s])) s--; if (s < 0) return null;
    let e = s + 1; while (e < pages.length && !isChapter(pages[e])) e++;
    return pages.slice(s, e);
  };
  const printBtn = document.createElement('button'); printBtn.type = 'button'; printBtn.className = 'print-ch';
  printBtn.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true">'
    + '<path d="M6 9V3h12v6M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2M6 14h12v7H6z"/></svg><span></span>';
  printBtn.lastChild.textContent = (LL && LL.print) || 'Print';
  const placePrint = p => {
    const t = chapterOf(p) && p.querySelector('.tools');
    if (t) t.prepend(printBtn); else printBtn.remove();
    const ft = p.querySelector('.tools');
    if (ft) ft.prepend(favBtn); else favBtn.remove();
    updateFavBtn();
  };
  // ---- favourites: per page, in this browser (localStorage), per manual and language ----
  const FKEY = 'vwfav:' + document.documentElement.lang + ':' + ((document.querySelector('.brand .v') || {}).textContent || '');
  let favs = [];
  try { favs = JSON.parse(localStorage.getItem(FKEY) || '[]'); } catch (e) {}
  const saveFavs = () => { try { localStorage.setItem(FKEY, JSON.stringify(favs)); } catch (e) {} };
  const favBtn = document.createElement('button'); favBtn.type = 'button'; favBtn.className = 'fav-btn';
  favBtn.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true">'
    + '<path d="M12 2.8l2.9 5.9 6.5.9-4.7 4.6 1.1 6.5L12 17.6l-5.8 3.1 1.1-6.5-4.7-4.6 6.5-.9z"/></svg><span></span>';
  // the page (section) id; a new edition may shift tN -> found again by title
  const findFav = f => {
    const p = (byHash('#' + f.id) || {}).closest && byHash('#' + f.id).closest('main > .page');
    if (p && label(p).title === f.title) return p;
    return pages.find(x => label(x).title === f.title) || null;
  };
  function updateFavBtn() {
    if (!shown || !LL) return;
    const on = favs.some(f => findFav(f) === shown);
    favBtn.classList.toggle('on', on); favBtn.setAttribute('aria-pressed', on);
    favBtn.lastChild.textContent = on ? LL.favOn : LL.fav;
    favBtn.title = on ? LL.favRemove : LL.favAdd;
  }
  function renderFavs() {
    document.querySelectorAll('.favs, .toc-favs').forEach(box => {
      const ul = box.querySelector('ul'); ul.replaceChildren();
      favs.forEach(f => {
        const p = findFav(f); if (!p) return;
        const a = document.createElement('a'); a.href = '#' + idOf(p); a.textContent = f.title;
        if (f.sub) { const sm = document.createElement('small'); sm.textContent = f.sub; a.prepend(sm); }
        const li = document.createElement('li'); li.append(a); ul.append(li);
      });
      box.hidden = !ul.children.length;
    });
    updateFavBtn();
  }
  favBtn.addEventListener('click', () => {
    const i = favs.findIndex(f => findFav(f) === shown);
    if (i >= 0) favs.splice(i, 1);
    else { const l = label(shown); favs.push({id: idOf(shown), title: l.title, sub: l.sub}); }
    saveFavs(); renderFavs();
  });
  addEventListener('storage', e => { if (e.key === FKEY) { try { favs = JSON.parse(e.newValue || '[]'); } catch (x) {} renderFavs(); } });
  printBtn.addEventListener('click', () => {
    const set = chapterOf(shown); if (!set) return;
    set.forEach(x => { x.classList.add('print-me'); fill(x); });
    set[0].classList.add('print-first');
    document.body.classList.add('print-chapter');
    // the saved PDF is named after the chapter: "ID.4 – 07 Safety"
    const h = set[0].querySelector('.chapter-num'), t = set[0].querySelector('.chapter-hero .entry-title');
    const model = (document.querySelector('.brand .m') || {}).textContent || '';
    savedTitle = document.title;
    document.title = (model.split(',')[0].trim() + ' – ' + (h ? h.textContent + ' ' : '') + (t ? t.textContent : '')).trim();
    window.print();
  });
  // Printing from a browser: A4 and the PDF margins (on Letter paper the chapter title page split).
  // Only in a real browser: the script's own PDF (Playwright, navigator.webdriver) stays unchanged.
  const pageStyle = document.createElement('style');
  pageStyle.textContent = '@page{size:A4;margin:14mm 14mm 16mm}';
  addEventListener('beforeprint', () => { if (!navigator.webdriver) document.head.append(pageStyle); });
  addEventListener('afterprint', () => pageStyle.remove());
  let savedTitle = null;
  addEventListener('afterprint', () => {
    if (savedTitle !== null) { document.title = savedTitle; savedTitle = null; }
    document.body.classList.remove('print-chapter');
    document.querySelectorAll('.print-me').forEach(x => x.classList.remove('print-me', 'print-first'));
  });
  let shown = null;
  const show = (target) => {
    const p = (target && target.closest('main > .page')) || pages[0];
    if (p !== shown) {
      fill(p);
      document.querySelectorAll('main > .page').forEach(x => x.classList.toggle('current', x === p));
      shown = p;
      const i = pages.indexOf(p);   // -1: the warning lights page (no prev/next)
      setPager(prevA, i < 0 ? null : pages[i - 1], 'prev'); setPager(nextA, i < 0 ? null : pages[i + 1], 'next');
      placePrint(p);
    }
    const first = p.querySelector('[id]');
    if (!target || target === p || target === first) scrollTo(0, 0);
    else target.scrollIntoView();
    if (target) setActive(target.id);
    const hit = markHits(p, target);   // highlight the search term on the page
    if (hit && scrollToHit) hit.startContainer.parentElement.scrollIntoView({block: 'center'});
    scrollToHit = null;
  };
  const byHash = h => { try { return h.length > 1 ? document.getElementById(decodeURIComponent(h.slice(1))) : null; } catch (e) { return null; } };
  document.body.classList.add('paged');
  document.addEventListener('click', e => {
    const a = e.target.closest('a[href^="#"]'); if (!a) return;
    const t = byHash(a.getAttribute('href')); if (!t) return;
    e.preventDefault();
    if (a.closest('.results')) { scrollToHit = true; menuOpen(false); }
    if (location.hash !== a.getAttribute('href')) history.pushState(null, '', a.getAttribute('href'));
    show(t);
  });
  addEventListener('popstate', () => show(byHash(location.hash)));
  addEventListener('keydown', e => {
    if (e.target.closest('input, textarea') || e.altKey || e.ctrlKey || e.metaKey) return;
    if (e.key === 'ArrowRight' && !nextA.classList.contains('off')) nextA.click();
    if (e.key === 'ArrowLeft' && !prevA.classList.contains('off')) prevA.click();
  });
  show(byHash(location.hash));
  if (LL) renderFavs();
  // the other images in the background, in small batches (the page stays responsive)
  const rest = [...document.querySelectorAll('img[data-i]')];
  const idle = window.requestIdleCallback || (f => setTimeout(f, 30));
  const step = () => { rest.splice(0, 40).forEach(i => { if (!i.src) { const d = IMGS[+i.dataset.i]; if (d) i.src = d; } });
                       if (rest.length) idle(step); };
  idle(step);

  // back to top
  const top = document.querySelector('.totop');
  addEventListener('scroll', () => top.classList.toggle('show', scrollY > 800), {passive:true});
  top.addEventListener('click', () => scrollTo({top:0, behavior:'smooth'}));
})();
"""


def build_html(entries, bodies, vw_css, *, lang, vin, id_label="VIN", source_url=None,
               root_title, toc_heading, doc_title,
               meta, pages=None, images=None, link_targets=None, nobreak=()):
    """
    entries: [(topic_id|None, title, depth)], bodies: topic_id -> inner HTML (images already embedded)
    pages: anchor -> page number (for the second PDF pass), or None
    """
    pages = pages or {}
    e = html.escape
    model = meta.get("model") or ""
    edition = meta.get("edition") or ""
    today = datetime.date.today().isoformat()

    # Cross-references: the text of a dynamic VW link is usually a topic title.
    title_count = {}
    for n, (_, title, _) in enumerate(entries, 1):
        title_count.setdefault(norm(title), []).append(f"t{n}")
    title_anchor = {k: v[0] for k, v in title_count.items() if len(v) == 1}

    # Link targets: 1) the link names the element (".../<topic>%23ID_..."), 2) VW's server
    # resolved it (tag query: "nid..._|_nid... AND ..."), 3) the link text is a topic title.
    link_targets = link_targets or {}
    topic_anchor = {}
    for n, (tid, _, _) in enumerate(entries, 1):
        if tid:
            topic_anchor.setdefault(tid, f"t{n}")
    # element id -> (topic title, section title): to tell same-text links apart
    id_place, sec_title = {}, ""
    for tid, title, depth in entries:
        if depth <= 2:
            sec_title = title
        if tid and bodies.get(tid):
            for i in re.findall(r'\sid="([^"]+)"', bodies[tid]):
                id_place.setdefault(i, (title, sec_title))
    ids = set(id_place)
    place_of_anchor = {f"t{n}": (title, "") for n, (_, title, _) in enumerate(entries, 1)}
    where = lambda i: id_place.get(i) or place_of_anchor.get(i) or ("", "")

    def link_target(u, text):
        u = html.unescape(u)
        if "%23" in u or "#" in u:
            frag = unquote(re.split(r"%23|#", u, maxsplit=1)[1])
            if frag in ids:
                return frag
            m = re.search(r"resolveLink/[^/]+/([^/%#]+)", u)
            if m and m.group(1) in topic_anchor:
                return topic_anchor[m.group(1)]
        hit = link_targets.get(u)
        if hit:
            tid, anchor = hit
            if anchor and anchor in ids:
                return anchor
            if tid in topic_anchor:
                return topic_anchor[tid]
        return title_anchor.get(norm(re.sub(r"<[^>]+>", "", text)))

    def fix_links(inner):
        def rep(m):
            attrs, text = m.group(1), m.group(2)
            a = link_target(re.search(r'dy-link="([^"]*)"', attrs).group(1), text)
            if a:
                return f'<a class="xref" href="#{a}" {attrs}>{text}</a>'
            # VW does not know the target either (dead online too): plain text
            return f'<span class="nolink">{text}</span>'
        out = re.sub(r'<a ((?:(?!href=)[^>])*dy-link="[^"]*"[^>]*)>(.*?)</a>', rep, inner, flags=re.S)
        return tidy_link_groups(out, where)

    # chapter anchor -> its sections (depth 2) for the list on the chapter title page
    chapter_sections, cur = {}, None
    for n, (_, title, depth) in enumerate(entries, 1):
        if depth == 1:
            cur = f"t{n}"
            chapter_sections[cur] = []
        elif depth == 2 and cur:
            chapter_sections[cur].append((f"t{n}", title))

    toc, navparts, sections = [], [], []
    # back to the contents; on screen the print and favourite buttons also go into .tools
    up = f'<span class="tools"><a class="up" href="#toc">↑ {e(toc_heading)}</a></span>'
    cur = []  # content of the current "page" (chapter title page / section)

    def flush():
        if cur:
            m = re.search(r'\sid="([^"]+)"', cur[0])
            cls = "page nobreak" if m and m.group(1) in nobreak else "page"
            sections.append(f'<section class="{cls}">' + "".join(cur) + "</section>")
            cur.clear()

    chapter_no = 0
    chapter_title = ""
    for n, (tid, title, depth) in enumerate(entries, 1):
        anchor = f"t{n}"
        t = e(title)
        grp = "" if tid else " grp"
        if depth == 1:
            chapter_no += 1
            chapter_title = title
            num = f"{chapter_no:02d}"
            # chapter row: the link always navigates; only the arrow opens/closes
            navparts.append([t, f'<a href="#{anchor}"><span class="n">{num}</span><span>{t}</span></a>'])
        elif navparts:
            navparts[-1].append(f'<li class="l{depth}{grp}"><a href="#{anchor}">{t}</a></li>')
        if depth <= 2:
            pg = pages.get(anchor, "")
            toc.append(f'<a class="l{depth}" href="#{anchor}"><span class="num">'
                       f'{f"{chapter_no:02d}" if depth == 1 else ""}</span><span>{t}</span>'
                       f'<span class="dots"></span><span class="pg">{pg}</span></a>')

        body = ""
        if tid:
            raw = bodies.get(tid, "")
            m = re.search(r"<body[^>]*>(.*)</body>", raw, re.S | re.I)
            inner = m.group(1) if m else raw
            body = fix_links(inner) if inner else "<p><i>–</i></p>"
        if depth == 1:
            # Chapter title page: its own "page", with a local contents list at the bottom.
            subs = chapter_sections.get(anchor, [])
            body_id = f"{anchor}-body"
            if not subs and body:
                # Chapter without sections (e.g. 01-04): the text's subheadings, or the text itself.
                subs = [(i, html.unescape(re.sub(r"<[^>]+>", "", txt)).strip()) for i, txt in
                        re.findall(r'<p data-type="titel" data-role="bridgehead" id="([^"]+)">(.*?)</p>',
                                   body, re.S)]
                subs = [(i, s) for i, s in subs if s] or [(body_id, title)]
            sub_html = ""
            if subs:
                sub_html = '<ol class="chapter-toc">' + "".join(
                    f'<li><a href="#{a}"><span>{e(st)}</span><span class="pg">{pages.get(a, "")}</span></a></li>'
                    for a, st in subs) + "</ol>"
            flush()
            cur.append(
                f'<article class="entry d1 chapter{grp}" id="{anchor}">'
                f'<header class="chapter-hero">{up}<span class="chapter-num">{chapter_no:02d}</span>'
                f'<h1 class="entry-title">{t}</h1>{sub_html}</header></article>')
            if body:
                flush()
                # not <h2>: PDF bookmarks must come from topic-tree nodes only
                cur.append(f'<article class="entry d2" id="{body_id}"><div class="crumb"><span>{t}</span>{up}</div>'
                           f'<div class="entry-title h2" role="heading" aria-level="2">{t}</div>'
                           f'{body}</article>')
        else:
            h = min(depth, 6)
            if depth == 2:
                flush()
            crumb = (f'<div class="crumb"><span>{e(chapter_title)}</span>{up}</div>'
                     if depth == 2 else "")
            cur.append(f'<article class="entry d{depth}{grp}" id="{anchor}">{crumb}'
                       f'<h{h} class="entry-title">{t}</h{h}>{body}</article>')
    flush()
    nav_html = "".join(
        f'<div class="ch"><div class="row">{head}'
        + (f'<button class="tg" type="button" aria-expanded="false" aria-label="{tt}"></button>'
           f'</div><ul>{"".join(items)}</ul></div>' if items else '</div></div>')
        for tt, head, *items in navparts)

    pic = meta.get("picture")
    pic_html = f'<img alt="" src="{pic}">' if pic else ""
    # "Kiadás 2023.03." -> label "Kiadás", value "2023.03."
    ed_label, _, ed_value = edition.partition(" ")
    ed_html = f"<div>{e(ed_label)}<b>{e(ed_value)}</b></div>" if ed_value else ""
    unofficial = UNOFFICIAL.get(lang, UNOFFICIAL["en"])
    cover = (
        '<section class="cover">'
        f'<div class="kicker">{e(unofficial)}</div>'
        f'<div class="model">{e(model or root_title or "")}</div>'
        f'<div class="sub">{e(root_title or "")}</div>'
        f'<div class="car">{pic_html}</div>'
        f'<div class="meta"><div>{e(id_label)}<b>{e(vin)}</b></div>{ed_html}'
        f'<div>PDF<b>{today}</b></div></div></section>'
    )
    # Notice page after the cover (unofficial, edition, updates, liability)
    n_title, n_paras = NOTICE.get(lang, NOTICE["en"])
    link = (f'<a class="xref" href="{e(source_url)}">{e(source_url)}</a>' if source_url else "–")
    notice = (
        f'<section class="page" id="notice"><div class="notice"><div class="notice-title">'
        f'{e(n_title)}</div>' + "".join(
            f"<p>{p.format(date=today, edition=e((ed_value or edition or '–').rstrip('.')), link=link)}</p>"
            for p in n_paras)
        + "</div></section>"
    )
    search_label = SEARCH_LABEL.get(lang, "Search…")
    lights = dict(LIGHTS.get(lang, LIGHTS["en"]), up=f"↑ {toc_heading}")
    return (
        f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{e(model or doc_title)} – {e(vin)}</title>"
        f"<style>{vw_css}</style><style>{LAYOUT_CSS}</style>"
        # paged view from the start: the whole long page must not show while loading
        "<script>document.documentElement.classList.add('js')</script></head><body>"
        f'<div class="loading" role="status">{e(LOADING_LABEL.get(lang, LOADING_LABEL["en"]))}</div>'
        '<button class="menu-btn" type="button">☰ ' + e(toc_heading) + '</button>'
        '<div class="layout"><aside class="sidebar">'
        f'<a class="brand" href="#cover"><div class="k">{e(unofficial)}</div>'
        f'<div class="m">{e(model or root_title or "")}</div><div class="v">{e(vin)}'
        f'{" · " + e(edition) if edition else ""}</div></a>'
        f'<a class="side-toc" href="#toc">☰ {e(toc_heading)}</a>'
        f'<a class="side-lights" href="#lights" hidden><i class="lamp"></i>{e(lights["title"])}</a>'
        f'<div class="search"><input type="search" placeholder="{e(search_label)}" '
        f'aria-label="{e(search_label)}"></div>'
        f'<div class="results" hidden data-hits="{e(HITS_LABEL.get(lang, HITS_LABEL["en"]))}"></div>'
        f'<div class="favs" hidden><div class="fav-title"><i class="star"></i>{e(lights["favs"])}</div><ul></ul></div>'
        f'<nav class="nav">{nav_html}</nav>'
        f'<a class="side-notice" href="#notice">ⓘ {e(n_title)}</a></aside>'
        f'<main><section class="page" id="cover">{cover}</section>{notice}'
        f'<section class="page" id="toc"><div class="toc"><div class="toc-title">{e(toc_heading)}</div>'
        f'<a class="toc-lights" href="#lights" hidden><i class="lamp"></i><span>{e(lights["title"])}</span><b>→</b></a>'
        f'<div class="toc-favs" hidden><div class="fav-title"><i class="star"></i>{e(lights["favs"])}</div><ul></ul></div>'
        f'{"".join(toc)}</div></section>{"".join(sections)}'
        f'<nav class="pager"><a class="prev" href="#"></a><a class="home" href="#toc">☰ {e(toc_heading)}</a>'
        '<a class="next" href="#"></a></nav></main></div>'
        '<button class="totop" type="button" aria-label="Top">↑</button>'
        # images once, at the end of the file (JSON parses fast); base64 has no '<'
        '<script type="application/json" id="lights-l10n">' + json.dumps(lights).replace("<", "\\u003c") + '</script>'
        '<script type="application/json" id="imgs">' + json.dumps(images or []) + '</script>'
        f"<script>{LAYOUT_JS}</script></body></html>"
    )


def blank_pages(pdf_path):
    """
    Empty pages (only the footer on them), 0-based. Chromium leaves one when a section ends
    exactly at the bottom of a page and the next forced page break starts one more page.
    """
    if not pymupdf:
        return []
    out = []
    with pymupdf.open(pdf_path) as d:
        for i, pg in enumerate(d):
            limit = pg.rect.height - 40   # above the footer band
            text = [b for b in pg.get_text("blocks") if b[3] < limit and b[4].strip()]
            dark = [x for x in pg.get_drawings() if x.get("fill") not in (None, (1.0, 1.0, 1.0))]
            if not text and not pg.get_images() and not dark:
                out.append(i)
    return out


def page_numbers(pdf_path, entries):
    """Anchor -> page number, from the PDF bookmarks (= the topic headings)."""
    if not pymupdf:
        return {}
    with pymupdf.open(pdf_path) as d:
        marks = [(norm(t), p) for _, t, p in d.get_toc()]
        # Target pages of internal links (e.g. chapter title page -> subheadings): name -> page
        link_pages = {}
        for pg in d:
            for L in pg.get_links():
                if L.get("nameddest") and L.get("page", -1) >= 0:
                    link_pages.setdefault(L["nameddest"], L["page"] + 1)
    if len(marks) == len(entries):
        # Every heading is a topic: they can be matched by position.
        return {**link_pages, **{f"t{n}": p for n, (_, p) in enumerate(marks, 1)}}
    pages, j = dict(link_pages), 0
    for n, (_, title, _) in enumerate(entries, 1):
        key = norm(title)
        for k in range(j, min(j + 8, len(marks))):
            # Chromium sometimes doubles the title in a bookmark ("TitleTitle").
            if marks[k][0].startswith(key):
                pages[f"t{n}"] = marks[k][1]
                j = k + 1
                break
    return pages


def clean_bookmarks(pdf_path, entries, pages):
    """Chromium bookmarks sometimes have doubled titles; replace them with the topic tree's titles."""
    if not pymupdf or any(f"t{n}" not in pages for n in range(1, len(entries) + 1)):
        return
    with pymupdf.open(pdf_path) as d:
        toc = [[depth, title, pages[f"t{n}"]] for n, (_, title, depth) in enumerate(entries, 1)]
        d.set_toc(toc)
        d.saveIncr()


# Browsers to try, in order: Playwright's own Chromium (if downloaded), then an installed Google
# Chrome or Microsoft Edge. With Chrome/Edge already on the computer nothing needs downloading.
BROWSER_CHANNELS = (None, "chrome", "msedge")


async def launch_browser(pw, headless=True):
    """Start the first available browser. Returns (browser, name)."""
    errors = []
    for ch in BROWSER_CHANNELS:
        try:
            b = await pw.chromium.launch(headless=headless, **({"channel": ch} if ch else {}))
            return b, ch or "chromium"
        except Exception as e:
            errors.append(f"{ch or 'chromium'}: {str(e).splitlines()[0][:120]}")
    raise ManualError("No usable browser found. Install Google Chrome or Microsoft Edge, or run "
                      "'python -m playwright install chromium'. (" + "; ".join(errors) + ")")


class ManualError(Exception):
    """An error meant for the user (e.g. no manual for this VIN)."""


VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")


def resolve_source(vin=None, url=None, country=None, country_host=None, lang=None):
    """VIN / link -> (vin, url, host, lang, country, ident, ident_label, query)."""
    query, url_host = {}, None
    if url:
        pu = urlparse(url.strip())
        query = {k: v[0] for k, v in parse_qs(pu.query).items()}
        if not vin and (query.get("vin") or query.get("vin-app")):
            vin = query.get("vin") or query.get("vin-app")
        if pu.scheme and pu.netloc:
            url_host = f"{pu.scheme}://{pu.netloc}"
    if vin:
        vin = vin.strip().upper()
    if not country:
        country = next((c for c, (h, _) in COUNTRIES.items() if h == url_host), None)
    host, lng = COUNTRIES.get(country or "hu")
    if url_host and not country:
        host, lng = url_host, "en"   # unknown market: try English labels
    host = country_host or host
    lng = lang or lng
    # hu: digital-manual?part-number=..., uk: manuals.html?part-number-app=...
    part = query.get("part-number") or query.get("partNumber") or query.get("part-number-app") or ""
    ident = vin or part.upper() or "manual"
    ident_label = "VIN" if vin else PART_LABEL.get(lng, "Part no.")
    return vin, url, host, lng, country, ident, ident_label, query


def _say(progress, stage, msg, done=None, total=None):
    print(msg)
    if progress:
        try:
            progress(stage, msg, done, total)
        except Exception:
            pass


async def generate(vin=None, url=None, *, out=None, out_dir=".", country=None, country_host=None,
                   lang=None, headless=True, debug=False, model_prefix=True, progress=None,
                   manual_lang=None,
                   full_images=False):
    """
    Download the manual and build the PDF + HTML.
    progress(stage, message, done, total): stage = open | tree | token | topics | links | images | pdf | done
    Returns a dict (pdf, html, model, edition, ...); raises ManualError for user-facing errors.
    """
    if not vin and not url:
        raise ManualError("Enter a VIN or the link of a manual page.")
    vin, url, host, lang, country, ident, ident_label, query = resolve_source(
        vin, url, country, country_host, lang)
    if vin and not VIN_RE.match(vin):
        raise ManualError(f"Invalid VIN: {vin} (17 characters, no I, O or Q).")
    user_out = bool(out)
    out = str(Path(out_dir) / (out or f"{ident}.pdf"))
    pat_cookies, pat_accept, pat_toc, _, _ = LANGS[lang]   # the site (country) language: buttons, pop-ups
    # the manual (and output) language: the site's by default, another one with --manual-lang
    loc = manual_locale(manual_lang)
    if manual_lang and not loc:
        raise ManualError(f"Unknown manual language: {manual_lang} (e.g. de, en, fr or de_DE).")
    out_lang = loc[:2] if loc else lang
    _, _, _, toc_heading, doc_title = LANGS.get(out_lang, LANGS["en"])

    debug_dir = Path(out_dir) / "debug"
    if debug:
        debug_dir.mkdir(parents=True, exist_ok=True)

    tree_bodies = []
    stylesheet = {"css": ""}
    token = {"value": None}
    topic_base = {"url": None}
    meta = {"model": None, "edition": None, "picture_url": None, "picture": None,
            "edition_check": None, "available": None}
    urls_seen = []

    async with async_playwright() as pw:
        browser, browser_name = await launch_browser(pw, headless=headless)
        print(f"Browser: {browser_name}")
        try:
            ctx = await browser.new_context(viewport={"width": 1280, "height": 900})
            page = await ctx.new_page()

            manual_title = {}

            def relang(u, h=None):
                """Rewrite the language of the manual requests (the site itself stays in the country language)."""
                u = re.sub(r"language=[a-z]{2}_[A-Z]{2}", f"language={loc}", u)
                u = re.sub(r"(topictree/[^/?]+_)[a-z]{2}_[A-Z]{2}", rf"\g<1>{loc}", u)
                # the model/edition request carries the manual title ("Kezelési útmutató"); the
                # target-language title comes from the first editions answer (e.g. "Betriebsanleitung")
                if manual_title.get("t") and "ownersManualTerms=" in u:
                    u = re.sub(r"ownersManualTerms=[^&]+", "ownersManualTerms=" + quote_plus(manual_title["t"]), u)
                if h is not None and "x-fan-lang" in h:
                    h = {**h, "x-fan-lang": loc[:2]}
                return u, h

            if loc:
                async def lang_route(route):
                    u, h = relang(route.request.url, dict(route.request.headers))
                    if ("/editions/" in u and re.search(r"ownersManualTerms=[^&]", u)
                            and not manual_title.get("t")):
                        # the page sends it before the first answer arrives: fetch the target-language title ourselves
                        try:
                            r0 = await route.fetch(url=re.sub(r"ownersManualTerms=[^&]*", "ownersManualTerms=", u),
                                                   headers=h)
                            manual_title["t"] = ((await r0.json()).get("results") or [{}])[0].get("title")
                        except Exception:
                            pass
                        u, h = relang(route.request.url, dict(route.request.headers))
                    await route.continue_(url=u, headers=h)
                await ctx.route(re.compile(r".*/bff-digitalmanual/.*"), lang_route)

            async def on_response(resp):
                u = resp.url
                urls_seen.append((resp.status, u))
                try:
                    if resp.status != 200:
                        return
                    if "topictree" in u:
                        tree_bodies.append(await resp.text())
                    elif u.endswith("/V4/stylesheet"):
                        stylesheet["css"] = await resp.text()
                    elif "/digitalmanual/availabilityCheck" in u:
                        meta["available"] = (await resp.json()).get("contentAvailable")
                    elif "/digitalmanual/editions/" in u:
                        j = await resp.json()
                        if j.get("results") and not manual_title.get("t"):
                            manual_title["t"] = j["results"][0].get("title")
                        if j.get("modelName"):
                            meta["model"] = j["modelName"]
                            meta["edition"] = j.get("editionVersion")
                            # for update checks: the same request can be repeated later
                            h = {k: v for k, v in resp.request.headers.items() if k in ("x-fan-lang", "x-fan-market")}
                            if loc:
                                u, h = relang(u, h)
                            meta["edition_check"] = {"url": u, "headers": h}
                    elif "/vehicle/picture/" in u:
                        meta["picture_url"] = (await resp.json()).get("pictureUrl")
                    elif "/digitalmanual/models?" in u:
                        # model list: tma (model code) -> preview picture (cover without a VIN)
                        meta["models"] = (await resp.json()).get("models") or []
                except Exception:
                    pass

            def on_request(req):
                t = req.headers.get("x-consumer-token")
                if t:
                    token["value"] = t
                    m = re.match(r"(.*/V4/)", req.url)
                    if m:
                        topic_base["url"] = m.group(1)

            page.on("response", lambda r: asyncio.ensure_future(on_response(r)))
            page.on("request", on_request)

            if url:
                page_url = url.strip().replace("{vin}", vin or "")
            else:
                page_url = f"{host}/digital-manual?vin={vin}&prev-schema-version=v1&schema-version=v1"
            _say(progress, "open", f"Opening page ({country or host}/{lang}): {page_url}")
            await page.goto(page_url, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)

            await click_if(page, pat_cookies)     # required cookies only
            await page.wait_for_timeout(1000)
            await click_if(page, pat_accept)      # disclaimer
            await page.wait_for_timeout(2500)
            await click_if(page, pat_toc)         # contents
            await page.wait_for_timeout(2000)

            for _ in range(30):
                if tree_bodies or meta["available"] is False:
                    break
                await page.wait_for_timeout(1000)

            if not tree_bodies and meta["available"] is not False:
                _say(progress, "open", "No topic tree yet, reloading...")
                await page.reload(wait_until="domcontentloaded")
                await page.wait_for_timeout(4000)
                await click_if(page, pat_accept)
                await click_if(page, pat_toc)
                for _ in range(30):
                    if tree_bodies:
                        break
                    await page.wait_for_timeout(1000)

            if debug:
                (debug_dir / "urls.txt").write_text(
                    "\n".join(f"{s} {u}" for s, u in urls_seen), encoding="utf-8")
                for i, b in enumerate(tree_bodies):
                    (debug_dir / f"tree_{i}.json").write_text(b, encoding="utf-8")

            if meta["available"] is False:
                raise ManualError("The Volkswagen website has no digital manual for this "
                                  "vehicle / link.")
            if not tree_bodies and loc:
                raise ManualError(f"The manual for this vehicle is probably not available in this language "
                                  f"({loc}). Try another language, or the country's own language.")
            if not tree_bodies:
                raise ManualError("Could not load the table of contents. The Volkswagen website "
                                  "may have changed (try --debug).")

            # The responses are the same tree; use the first one that parses.
            entries = None
            root_title = None
            for body in tree_bodies:
                try:
                    tree = json.loads(body)
                    entries = flatten_tree(tree)
                    root_title = (tree["rootNode"].get("title") or "").strip() or None
                    break
                except Exception as e:
                    print("Topic tree parse error:", e)
            if not entries:
                raise ManualError("The table of contents could not be read.")

            # Skip the video tutorial page
            entries = [e for e in entries if not any(s in e[1].lower() for s in SKIP_TITLES)]
            topic_ids = list(dict.fromkeys(e[0] for e in entries if e[0]))
            _say(progress, "tree", f"{len(entries)} nodes, {len(topic_ids)} topics to download.",
                 0, len(topic_ids))

            # Token: from the page's own topic request. If not seen yet, open a topic.
            if not token["value"]:
                _say(progress, "token", "Requesting access (opening a topic)...")
                first_title = next((e[1] for e in entries if e[0]), None)
                await click_if(page, pat_toc)
                await page.wait_for_timeout(1500)
                # Newer layout: the contents is always visible, but the root node
                # (e.g. "Kezelési útmutató") must be expanded before topics can be clicked.
                if root_title:
                    try:
                        await page.get_by_text(root_title, exact=True).first.click(timeout=3000)
                    except Exception:
                        pass
                    await page.wait_for_timeout(1500)
                first_group = next((e[1] for e in entries if not e[0] and e[2] == 1), None)
                if first_group:
                    try:
                        await page.get_by_text(first_group, exact=True).first.click(timeout=3000)
                    except Exception:
                        pass
                await page.wait_for_timeout(1000)
                try:
                    await page.get_by_text(first_title, exact=True).first.click(timeout=4000)
                except Exception:
                    pass
                for _ in range(15):
                    if token["value"]:
                        break
                    await page.wait_for_timeout(1000)
            if not token["value"] or not topic_base["url"]:
                raise ManualError("Could not get access to the topics. The Volkswagen website "
                                  "may have changed (try --debug).")

            base, tok = topic_base["url"], token["value"]

            # Download topics in batches, for progress reporting
            results = {}
            for i in range(0, len(topic_ids), 40):
                batch = topic_ids[i:i + 40]
                results.update(await page.evaluate(
                    """async ({ids, base, tok}) => {
                      const out = {}; let i = 0;
                      async function worker() {
                        while (i < ids.length) {
                          const id = ids[i++];
                          try {
                            const r = await fetch(base + 'topic/' + id,
                              {headers: {'x-consumer-token': tok}});
                            out[id] = r.ok ? ((await r.json()).bodyHtml || '') : '';
                          } catch (e) { out[id] = ''; }
                        }
                      }
                      await Promise.all(Array.from({length: 6}, worker));
                      return out;
                    }""",
                    {"ids": batch, "base": base, "tok": tok},
                ))
                if progress:
                    progress("topics", "Downloading topics...", len(results), len(topic_ids))
            missing = [i for i in topic_ids if not results.get(i)]
            _say(progress, "topics", f"Topics: {len(topic_ids) - len(missing)} downloaded, "
                 f"{len(missing)} missing", len(results), len(topic_ids))

            # Tag-query links ("nid..._|_nid... AND ...") can only be resolved by VW's server:
            # resolveLink -> [{topicId, topicLinkAnchor}]. An empty answer: dead online too.
            dy = dict.fromkeys(html.unescape(u) for b in results.values()
                               for u in re.findall(r'dy-link="([^"]*)"', b))
            nid_links = [u for u in dy if "%23" not in u and "#" not in u and "/nid" in u]
            link_targets = {}
            for i in range(0, len(nid_links), 100):
                batch = nid_links[i:i + 100]
                link_targets.update(await page.evaluate(
                    """async ({ls, tok}) => {
                      const out = {}; let i = 0;
                      async function worker() {
                        while (i < ls.length) {
                          const u = ls[i++];
                          try {
                            const r = await fetch(u, {headers: {'x-consumer-token': tok}});
                            const j = r.ok ? await r.json() : [];
                            if (j && j.length) out[u] = [j[0].topicId, j[0].topicLinkAnchor || null];
                          } catch (e) {}
                        }
                      }
                      await Promise.all(Array.from({length: 6}, worker));
                      return out;
                    }""",
                    {"ls": batch, "tok": tok},
                ))
                if progress:
                    progress("links", "Resolving links...", min(i + 100, len(nid_links)), len(nid_links))
            _say(progress, "links", f"Links: {len(link_targets)}/{len(nid_links)} resolved",
                 len(nid_links), len(nid_links))

            # Embed images. Downloaded from Python (ctx.request): a fetch from the page
            # is blocked by CORS.
            async def fetch_data_uri(u):
                r = await ctx.request.get(u, headers={"x-consumer-token": tok})
                if not r.ok:
                    return None
                ctype = (r.headers.get("content-type") or "image/png").split(";")[0]
                data = await r.body()
                if not full_images:   # default: smaller files (JPEG photos, max. 1200 px)
                    data, ctype = await asyncio.to_thread(shrink_image, data, ctype)
                return f"data:{ctype};base64,{base64.b64encode(data).decode('ascii')}"

            img_re = re.compile(r'(<img[^>]+src=")([^"]+)(")')
            srcs = list(dict.fromkeys(m.group(2) for b in results.values() for m in img_re.finditer(b)))
            srcs = [s for s in srcs if not s.startswith("data:")]
            mapping, images = {}, []
            if srcs:
                _say(progress, "images", f"Embedding {len(srcs)} images...", 0, len(srcs))
                queue = list(srcs)
                done = {"n": 0}

                async def img_worker():
                    while queue:
                        s = queue.pop()
                        try:
                            # src is HTML-escaped (&amp;): unescape it for the request
                            d = await fetch_data_uri(urljoin(base, html.unescape(s)))
                            if d:
                                mapping[s] = d
                        except Exception:
                            pass
                        done["n"] += 1
                        if progress and done["n"] % 20 == 0:
                            progress("images", "Downloading images...", done["n"], len(srcs))

                await asyncio.gather(*(img_worker() for _ in range(8)))
                _say(progress, "images", f"  embedded: {len(mapping)}/{len(srcs)}",
                     len(srcs), len(srcs))
                # Each image goes into the file once (the same image appears in many topics):
                # <img data-i="N">, images in a list at the end of the file; JS fills them in.
                uniq = {}
                for s_ in mapping.values():
                    uniq.setdefault(s_, len(uniq))
                images[:] = list(uniq)

                def to_ref(m):
                    d = mapping.get(m.group(2))
                    if not d:
                        return m.group(0)
                    return m.group(1)[:-len('src="')] + f'data-i="{uniq[d]}' + m.group(3)
                for k, b in results.items():
                    results[k] = img_re.sub(to_ref, b)
            if not meta["picture_url"] and not vin and len(ident) >= 3:
                # without a VIN: the part number starts with the model code (e.g. 5H0 = Golf)
                m = next((m for m in meta.get("models") or [] if m.get("tma") == ident[:3]), None)
                if m:
                    meta["picture_url"] = m.get("previewImageUrl")
            if meta["picture_url"]:
                try:
                    meta["picture"] = await fetch_data_uri(meta["picture_url"])
                except Exception:
                    pass

            def render(pages=None, nobreak=()):
                return build_html(entries, results, stylesheet["css"], lang=out_lang, vin=ident,
                                  id_label=ident_label, source_url=page_url,
                                  root_title=root_title, toc_heading=toc_heading,
                                  doc_title=doc_title, meta=meta, pages=pages, images=images,
                                  link_targets=link_targets, nobreak=nobreak)

            # File name: "ID.7, ID.7 GTX" -> "ID7_kezikonyv_WVWZZZ1KZ12345678.pdf"
            slug = ""
            if meta["model"] and model_prefix:
                slug = re.sub(r"[^0-9A-Za-z]+", "", re.split(r"[,、，]", meta["model"])[0])
            outp = Path(out)
            if not user_out:
                name = "_".join(x for x in (slug, FILE_WORD.get(out_lang, "manual"), ident) if x)
                out = str(outp.with_name(f"{name}.pdf"))
            elif slug and not outp.name.lower().startswith(slug.lower()):
                out = str(outp.with_name(f"{slug}_{outp.name}"))
            Path(out).parent.mkdir(parents=True, exist_ok=True)

            html_path = Path(out).with_suffix(".html")
            html_path.write_text(render(), encoding="utf-8")

            footer = (
                '<div style="width:100%;font:8px Arial,sans-serif;color:#6b7280;padding:0 12mm;'
                'display:flex;justify-content:space-between">'
                f'<span>{html.escape(meta["model"] or doc_title)} · {html.escape(ident)} · '
                f'{html.escape(UNOFFICIAL.get(out_lang, UNOFFICIAL["en"]))}</span>'
                '<span><span class="pageNumber"></span> / <span class="totalPages"></span></span></div>'
            )
            pdf_page = await ctx.new_page()
            pdf_page.set_default_timeout(0)

            async def make_pdf():
                # Open the saved file: set_content crashes on large HTML (>100 MB with full images).
                await pdf_page.goto(html_path.resolve().as_uri(), wait_until="load", timeout=0)
                # load every image (on screen only the current page's images load)
                await pdf_page.evaluate("""() => { window.__fillImages && window.__fillImages();
                    return Promise.all([...document.images].map(i => i.decode().catch(() => {}))); }""")
                opts = dict(path=out, format="A4", print_background=True,
                            display_header_footer=True, header_template="<div></div>",
                            footer_template=footer,
                            margin={"top": "14mm", "bottom": "16mm", "left": "14mm", "right": "14mm"})
                try:
                    await pdf_page.pdf(outline=True, tagged=True, **opts)   # Playwright >= 1.42
                except TypeError:
                    await pdf_page.pdf(**opts)

            _say(progress, "pdf", "Building the PDF (large document, may take a minute)...", 0, 2)
            await make_pdf()
            pages = page_numbers(out, entries)
            if pages:
                _say(progress, "pdf", "Adding page numbers to the contents, rendering again...", 1, 2)
                nobreak = set()
                for _ in range(3):
                    # A section after an empty page needs no forced page break (the page before is
                    # full), so the empty page disappears; later page numbers move back by one.
                    blanks = blank_pages(out)
                    for b in sorted(blanks, reverse=True):   # from the back: earlier numbers do not move
                        nobreak |= {a for a, p in pages.items() if p == b + 2}
                        pages = {a: p - (p > b + 1) for a, p in pages.items()}
                    html_path.write_text(render(pages, nobreak), encoding="utf-8")
                    await make_pdf()
                    new = page_numbers(out, entries) or pages
                    if new == pages and not blank_pages(out):
                        break
                    pages = new
                clean_bookmarks(out, entries, pages)
            elif not pymupdf:
                print("(pymupdf is not installed: the contents has no page numbers)")
        finally:
            await browser.close()

    info = {
        "pdf": str(Path(out).resolve()), "html": str(html_path.resolve()),
        "model": meta["model"], "edition": meta["edition"], "ident": ident,
        "ident_label": ident_label, "lang": out_lang, "country": country,
        "source": {"vin": vin, "url": url if not vin else None, "country": country,
                   **({"full_images": True} if full_images else {}),
                   **({"manual_lang": manual_lang} if manual_lang else {})},
        "official_url": page_url, "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "topics": len(topic_ids), "missing": len(missing), "edition_check": meta["edition_check"],
    }
    # Sidecar data file for the app (library list, update checks)
    Path(out).with_suffix(".json").write_text(json.dumps(info, ensure_ascii=False, indent=1),
                                              encoding="utf-8")
    _say(progress, "done", f"Done: {out}  (HTML: {html_path})")
    if missing:
        print("Could not download (topic IDs):", ", ".join(missing[:20]))
    return info


def ssl_context():
    """HTTPS context with certifi's certificates when available. A packaged (PyInstaller) app has
    its own OpenSSL that may not find the system certificates, so HTTPS would fail without this."""
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def check_edition(info, timeout=20):
    """Ask VW for the current edition using the saved request (no browser). None on failure."""
    import urllib.request
    chk = (info or {}).get("edition_check") or {}
    if not chk.get("url"):
        return None
    req = urllib.request.Request(chk["url"], headers={**chk.get("headers", {}),
                                                      "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as r:
            return json.loads(r.read()).get("editionVersion")
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser(description="Volkswagen digital owner's manual -> PDF + offline HTML")
    ap.add_argument("--vin", help="vehicle identification number (17 characters)")
    ap.add_argument("--url", help="link of a manual page instead of a VIN, e.g. from the model selection: "
                                  "https://www.volkswagen.hu/digital-manual?part-number=...&brand-pattern=WVW "
                                  "(country and language come from the link; {vin} is replaced by the VIN)")
    ap.add_argument("--out", help="output PDF; default: model + manual word + VIN/part number, "
                                  "e.g. ID7_kezikonyv_WVWZZZ1KZ12345678.pdf")
    ap.add_argument("--country", choices=sorted(COUNTRIES),
                    help="market (host + language); default: from --url, otherwise hu")
    ap.add_argument("--country-host", help="override the host of --country")
    ap.add_argument("--lang", choices=sorted(LANGS), help="override the language of the --country website (buttons, cookie banner)")
    ap.add_argument("--manual-lang", help="language of the manual, if different from the country website: "
                    + ", ".join(sorted(MANUAL_LANGS)) + " (or e.g. de_AT)")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--full-images", action="store_true",
                    help="original image quality (files about 4x larger); default: compressed images")
    ap.add_argument("--no-model-prefix", action="store_true",
                    help="do not put the model name (e.g. ID7_) at the start of the file name")
    args = ap.parse_args()
    if not args.vin and not args.url:
        ap.error("give --vin (vehicle identification number) or --url (link of a manual page)")
    try:
        asyncio.run(generate(args.vin, args.url, out=args.out, country=args.country,
                             country_host=args.country_host, lang=args.lang, manual_lang=args.manual_lang,
                             headless=args.headless, debug=args.debug,
                             model_prefix=not args.no_model_prefix, full_images=args.full_images))
    except ManualError as e:
        print("ERROR:", e)
        sys.exit(1)


if __name__ == "__main__":
    main()
