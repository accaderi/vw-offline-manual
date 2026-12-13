# Offline owner's manual for Volkswagen cars

Turns the Volkswagen **digital owner's manual** of your car into:

- a **PDF**: cover, contents with page numbers, one title page per chapter, bookmarks, printable
- an **offline HTML file**: opens in any browser without internet, also on a phone, with a side
  menu, full-text search, page-by-page navigation and a **warning-light lookup**

The cross-references between topics ("→ Dipped headlight") work in both files, also the ones
the Volkswagen page resolves only online. Both files are about 30 MB.

> **Unofficial tool.** Not affiliated with, endorsed by or connected to Volkswagen AG. The manual
> content belongs to Volkswagen. Use it only for your own vehicle and for personal use, and follow
> the terms of the Volkswagen website. The generated copy may be outdated or incomplete: in case of
> doubt, the official manual, the vehicle's display and your dealer take priority.

<p align="center"><a href="https://youtu.be/--HzcCBYnIQ"><img src="docs/video-play.jpg" alt="Watch the video on YouTube: download your Volkswagen manual as an offline PDF and web page" width="720"></a><br>
<a href="https://youtu.be/--HzcCBYnIQ"><b>▶ Watch the video on YouTube (3 min)</b></a></p>

<p align="center"><img src="docs/demo.gif" alt="Demo: paste a manual link, download, then browse the offline manual, the warning lights and the search" width="900"></p>

## Screenshots

| | |
|---|---|
| ![The app: paste a VIN or a manual link, download, open](docs/app.png) | ![A manual page in the offline HTML](docs/section.png) |
| **The app**: paste a VIN or a manual link, download, open | **Offline HTML**: menu, chapters, favourites, print a chapter |
| ![Warning lights: tap a symbol to see what it means](docs/warning-lights.png) | ![Full-text search with highlighted matches](docs/search.png) |
| **Warning lights**: tap a symbol to see what it means | **Search** the whole text, matches highlighted |

![On a phone: warning lights, a symbol's meaning, the menu](docs/phone.png)

![The PDF: cover, contents with page numbers, chapter page, content page](docs/pdf.png)

<sub>Screenshots show the public UK Passat manual (model link, no VIN). The manual content belongs to
Volkswagen.</sub>

## Download the app (easiest)

No installation needed. Download the zip for your system from the
[**Releases**](https://github.com/accaderi/vw-offline-manual/releases/latest) page, unpack it and
double-click **vw-offline-manual**:

| System | File | First start |
|---|---|---|
| Windows | `vw-offline-manual-windows.zip` | Windows may say *"Windows protected your PC"*: click **More info → Run anyway**. |
| macOS (Apple Silicon) | `vw-offline-manual-macos.zip` | macOS may say the developer cannot be verified: **right-click → Open**, or System Settings → Privacy & Security → **Open Anyway**. |
| Linux | `vw-offline-manual-linux.zip` | Make it executable if needed: `chmod +x vw-offline-manual`. |

These warnings appear because the app is not code-signed (signing costs money). The app is built
automatically from this repository's source code on GitHub.

The app uses **Google Chrome** or **Microsoft Edge** if one is installed (Windows always has Edge).
Only if neither is found does the first start download a browser engine (about 110 MB, once).
The app also tells you when a newer version of itself is available. To get an email for new versions, click
**Watch → Custom → Releases** at the top of this repository page.

## Install from source

Requires Python 3.10+.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium   # the app does this itself on first start
```

On Windows, use `.venv\Scripts\python` instead of `.venv/bin/python`.

## Use the app

Start the downloaded app, or from source:

```bash
.venv/bin/python app.py
```

Your browser opens a simple page:

1. Paste your **VIN** or the **link** of your model's manual page. The box tells you which one it
   recognised.
2. Click **Download manual** and wait 1-2 minutes. A progress bar shows each step. Images are
   compressed by default; tick **Original image quality** if you need them uncompressed
   (files about 4× larger). **Manual language** downloads the manual in another language
   (for example English for a Hungarian car); not every manual exists in every language.
3. Click **Open PDF** or **Open HTML**.

Manuals are saved in `Documents/VW manuals`. The page lists them, and each time the app starts it
asks Volkswagen whether a newer edition of each manual exists. An outdated one shows **New
edition available** with an **Update** button. **Check for update** asks again at any time.

To stop the app, click **Quit app** on the page, or press Ctrl+C in its window. If you just
close the tab, the app stops by itself after about 3 minutes (never during a download). The next
start opens a new tab.

The page is only reachable from your own computer.

## Use from the command line

You need **one** of these two:

### A) The VIN (vehicle identification number) of your car

The manual then matches your exact car and equipment. The VIN is in the registration document
(field E), at the bottom of the windscreen, and in the infotainment system.

```bash
.venv/bin/python vw_manual_to_pdf.py --vin WVWZZZ1KZ12345678 --headless
```

### B) No VIN? Use the link of the manual page

Open the manual for your **model** on the Volkswagen website, then copy the address from the
browser's address bar. It looks like one of these (the format differs by country):

```
https://www.volkswagen.hu/digital-manual?part-number=5H0012769AQ&brand-pattern=WVW&prev-schema-version=v1&schema-version=v1
https://www.volkswagen.co.uk/en/owners-and-services/my-car/manuals.html?part-number-app=3J0012742AE&brand-pattern-app=WVW
```

```bash
.venv/bin/python vw_manual_to_pdf.py --url "https://www.volkswagen.hu/digital-manual?part-number=5H0012769AQ&brand-pattern=WVW&prev-schema-version=v1&schema-version=v1" --headless
```

Always put the link in quotes. The country and language are taken from the link.

#### How to find the link

Every Volkswagen country site has an "owner's manuals" page with a **model selection** option.
The menu names differ by country. Two examples:

| Country | Path on the Volkswagen website |
|---|---|
| United Kingdom (volkswagen.co.uk) | Menu → Owners → About My Vehicle → Owner's Manuals → *Open via model selection* → **Select model** |
| Hungary (volkswagen.hu) | Menü → Szerviz és tartozékok → Felhasználói kézikönyv → *Megnyitás modellválasztóval* → **Modell kiválasztása** |

Choose your model and model year. When the manual opens, copy the address. It should contain
`part-number`.

**Easiest way:** search the web for *"volkswagen owner's manual model selection"* plus your
country, for example *"vw owner's manual model selection uk"*. The model selection page is usually
the first result.

> The model link gives the **general** manual for that model and year. With a VIN you get the
> manual for your exact car.

## Output

The files are saved in the current folder, named after the model, the word for "manual" in the
manual's language, and the VIN or part number:

```
ID7_kezikonyv_WVWZZZ1KZ12345678.pdf    ID7_kezikonyv_WVWZZZ1KZ12345678.html
Golf_kezikonyv_5H0012769AQ.pdf         Golf_kezikonyv_5H0012769AQ.html
```

A run takes about 1-2 minutes. The files are about 30 MB each: every image is embedded (photos
as compressed JPEG, each image only once), so they work offline, also on a phone. A small `.json` file next to them records the source and edition, so the
app can check for updates.

The HTML has a **Warning lights** page (link at the top of the menu and the contents): a grid of
the dashboard symbols, grouped by colour. Tap one to see what it means and where the manual
explains it. It is built from the manual's own symbol table, so it only appears when the manual
has one.

Tap the **☆ star** on any chapter or section page to add it to your **favourites**: they appear at
the top of the menu and of the contents page. Favourites are saved in your browser (per manual),
not in the file.

Each chapter and section page in the HTML has a **Print chapter** button next to "↑ Contents":
it prints only that chapter (title page and all its sections), for example *Emergencies* for
the glovebox.

Both files start with a notice page: the copy is unofficial, shows its edition and creation date,
and links to the official online manual, which may be newer.

## Options

| Option | What it does |
|---|---|
| `--vin VIN` | Download the manual for this vehicle |
| `--url LINK` | Download from a manual page link (when you have no VIN) |
| `--headless` | Run the browser invisibly (recommended) |
| `--out FILE.pdf` | Choose your own file name (the model name is still added in front) |
| `--no-model-prefix` | Do not add the model name to the file name |
| `--full-images` | Keep the original image quality (files about 4× larger) |
| `--country hu` | Market to use with `--vin`: `hu` (default), `de`, `at`, `ch`, `pl`, `cz`, `sk`, `ro`, `uk`, `ie`, `es`, `it`, `fr`, `nl` |
| `--manual-lang de` | Language of the manual, if different from the country site: `en`, `de`, `fr`, `ja`, … or a full code like `de_AT` |
| `--lang de` | Override the language of the country website (buttons, cookie banner) |
| `--debug` | Save diagnostic logs to `debug/` if something goes wrong |

Tested with the Hungarian and UK sites. The other countries are best-effort.

## Troubleshooting

- **"Could not load the table of contents" / "Could not get access to the topics"**: the
  Volkswagen website may have changed.
  Run again with `--debug` and open an issue.
- **No manual for this VIN**: not every vehicle has a digital manual. Try the model link (B).
- **Wrong language**: choose **Manual language** in the app, or add `--manual-lang` with your
  language code (for example `--manual-lang en`).
