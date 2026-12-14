# Local Photo Search — offline AI photo search for Windows

[![Latest release](https://img.shields.io/github/v/release/zkwi/local-photo-search)](https://github.com/zkwi/local-photo-search/releases/latest)
[![CI](https://github.com/zkwi/local-photo-search/actions/workflows/ci.yml/badge.svg)](https://github.com/zkwi/local-photo-search/actions/workflows/ci.yml)
![Platform: Windows 10/11](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D6)
![Model: EmbeddingGemma 2](https://img.shields.io/badge/model-EmbeddingGemma%202-4285F4)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

English | [简体中文 · 本地以文搜图、以图搜图与照片查重](README.zh-CN.md)

**Local Photo Search** is a free, open-source Windows app for finding photos by description or by example. Search your PC, external drives and NAS folders, or compare duplicate photos before deciding which to keep.

Type “sunset at the beach”, add a date like “May 2025”, or paste a picture to find similar shots. [Google’s EmbeddingGemma 2](https://huggingface.co/google/embeddinggemma-2) runs on your PC. After setup, search works offline. No account or photo uploads are required.

**[Download for Windows 10/11 (x64)](https://github.com/zkwi/local-photo-search/releases/latest)** · [Setup](#download-and-run) · [System requirements](#system-requirements) · [FAQ](#faq) · [Changelog](CHANGELOG.md)

![Local Photo Search showing matching photos for the query “mountain lake”](docs/screenshot-en.webp)

## Download and run

1. Download `LocalPhotoSearch-<version>-windows-x64.zip` from the [latest release](https://github.com/zkwi/local-photo-search/releases/latest).
2. Extract it to a normal folder, such as `D:\Apps` or your user folder (not `Program Files`, which is read-only).
3. Double-click **Local Photo Search.exe**. In mainland China, use **Start with China mirrors.cmd** for the first launch.
4. Drag a photo folder into the window or add it in **Library settings**. You can start searching as soon as the first batch is indexed.

The first launch sets everything up by itself: it downloads Python and PyTorch (about 3 GB) and then the EmbeddingGemma 2 model (about 1.5 GB), showing progress as it goes. This happens once and took about 6 minutes in our test; you can already add your photo folders while the model downloads.
Later launches show your photos in about 2 seconds and are ready to search in about 15.

Windows may show “Windows protected your PC” because the app isn't code-signed: click **More info → Run anyway**.

**Upgrading**: close the app, extract the new zip to the same place and let it replace the old files. Your index, settings and Python environment are kept; if the new version needs other Python packages, its first launch updates them automatically.

## Features

### Search photos by description and date

Describe a scene, an object or a color in English, Chinese or another supported language. Results are ranked by visual relevance. Use the photo and screenshot filters to narrow the list.

- **“beach May 2025”** finds beach photos taken that month.
- **“cat past 30 days”** looks for cats in photos from the past 30 days.
- **“May 2025”** on its own opens that month in date order.

### Reverse image search in your own folders

Drop a picture into the window, paste it with Ctrl+V or choose a file with the image button. For example, paste a compressed photo from a chat to look for the original on your PC. **Same photo** indicates a close visual match. To check for identical files, open **Duplicates**.

### Find duplicate photos and compare burst shots

Review exact copies, resized or edited photos and bursts in groups. Compare each file’s resolution, size and folder. **Identical** requires matching file contents. Screenshots qualify as duplicates only when the files match. Review the suggested keeper, then use **Show in folder** to manage files in Explorer. The app never deletes your photos.

![The Duplicates view groups matching photos and marks a suggested copy to keep](docs/duplicates-en.webp)

### Browse and organize your library

- **Supported formats** include JPEG, PNG, WebP, BMP, HEIC/HEIF and JPEG XL (`.jxl`). The app scans for changes at startup and shows photos as it indexes them.
- **Browse by date** with a click on a month or **Photos from this day**. Step through grouped shots in the preview or choose **Find similar** on any photo.
- **In the preview**, zoom with a click or Ctrl+scroll, start a slideshow, enter full screen, select a photo with `X` or copy it with Ctrl+C. Right-click for more actions.
- **Select multiple photos** with Ctrl/Shift+click or Ctrl+A. Copy their paths, show them in Explorer or export copies to a folder. Your originals stay in place.
- **English and Simplified Chinese** are available. The app follows your system language by default. Press `?` for keyboard shortcuts.

## Why EmbeddingGemma 2?

Text-to-image search needs a model that puts photos and sentences into the same vector space. Many tools use CLIP for this; Local Photo Search uses Google's EmbeddingGemma 2 because it:

- encodes **images and text with one multimodal model**, so a sentence can be compared directly with every photo;
- is **multilingual**, so queries in Chinese work as well as queries in English;
- is **small enough for a normal PC**: 744M parameters, about 1.5 GB to download, about 1.5 GB of GPU memory, and it also runs on the CPU;
- is released under the **Apache 2.0** license.

## System requirements

- **Windows 10 or 11**, 64-bit, with WebView2 (built into Windows 11 and kept up to date on Windows 10) and the [Microsoft Visual C++ Redistributable](https://aka.ms/vs/17/release/vc_redist.x64.exe) that PyTorch needs (most PCs already have it; if it's missing, the app tells you).
- **GPU (optional)**: an NVIDIA GTX 16 / RTX 20 series card or newer with 3 GB+ of memory and a recent driver (R580 or later) is recommended (measured: about 1.5 GB after loading, 2.4 GB peak while indexing). Older NVIDIA cards and other GPUs are skipped automatically and the app uses the CPU.
  First-time indexing took about 0.05 s per photo on an RTX 4080 SUPER and about 2 s per photo on a Core Ultra 7 265K CPU in our tests.
- **Disk**: about 8 GB in total if installed on drive C: (about 3.3 GB for the Python environment, 3 GB for uv's package cache, and 1.5 GB for the model), plus 30 MB per 1,000 photos for the index and thumbnails. Even if you put the app folder on another drive, the model and uv's package cache still use about 4.5 GB in your user profile on drive C:.
- **Internet** is needed for initial setup and for upgrades that require new packages. Local search runs offline.

## FAQ

**Can I search my photos offline without uploading them?** Yes. The app downloads its dependencies and model during setup. It runs searches locally and keeps the index and thumbnails on your PC.

**Can I search photos on a NAS or external drive?** Yes. Add a folder you can open in Windows File Explorer. If the drive is disconnected, you can still search indexed photos and view cached thumbnails. Reconnect it and use **Rescan now** before checking originals or reviewing duplicates.

**Do I need an NVIDIA GPU?** No. Without one, or with an NVIDIA card older than the GTX 16 series, it runs on the CPU; search stays fast and only the first indexing takes longer (see above).

**Which languages can I search in?** Any language EmbeddingGemma 2 understands; English and Chinese have been tested the most. The interface itself is in English and Simplified Chinese.

**What if the first launch stalls in mainland China?** Start the app with **Start with China mirrors.cmd**. It downloads Python from npmmirror and the model from hf-mirror.com. Python packages come from files.pythonhosted.org and download.pytorch.org (download-r2.pytorch.org). If those sites are blocked on your network, set a proxy using the `HTTPS_PROXY` environment variable.

**“Setting up the Python environment failed”.** It's usually the network. Fix it, then click **Restart background service** in the banner; packages that were already downloaded are not downloaded again.

**Can it find text or names in screenshots?** The model reads some of the text in screenshots, but exact names or numbers are hit-and-miss because there is no OCR.

**Why does a burst show up as one photo?** Photos that look nearly the same and were taken within 10 minutes of each other form a group. Lists show one photo per group; open it to step through the rest.

**Why are some photos missing?** In **Library settings**, look for **Not indexed** and expand **Show file paths**. Check that the originals open, then choose **Rescan now**. It retries files that failed even if their size and modification time haven't changed. Automatic startup scans skip unchanged files that failed previously.

**Does it delete duplicates for me?** No. The app never deletes, moves or changes your photos. In **Identical**, bulk selection includes only extra copies with matching file contents. **Near-duplicates** can differ in small details. Review each group before using **Show in folder** to manage the files yourself. Files deleted from network shares or removable drives may bypass the Recycle Bin.

**Which images can I search with?** Use JPEG, PNG, WebP, BMP, HEIC/HEIF, JPEG XL, GIF or TIFF files up to 50 MB. GIF and TIFF work as query images only. Your reference picture can come from outside the library and is kept in memory for the search.

**The interface is in the wrong language.** It follows your Windows display language. Change it in Library settings → Language.

## Privacy

- Photos stay in the folders you choose. The app stores thumbnails and the search index locally in its `index` folder by default. It never uploads your photos.
- Recent searches are kept only in the app's local data on this computer; remove them one by one in the search box dropdown, or clear all at once with **Clear** next to Recent searches on the home page.
- The app never checks for updates by itself. **Library settings → Check for updates** just opens the releases page in your browser.
- The `index` folder holds thumbnails (low-resolution copies of your photos) and `config.json` holds your folder paths, so don't share them.
- The background service only accepts requests from this computer, and the app window can only load local content. See [SECURITY.md](SECURITY.md) for details and how to report a vulnerability.

## Uninstall

Close the app and delete its folder. To also free the shared downloads, delete the model cache at `%USERPROFILE%\.cache\huggingface\hub\models--google--embeddinggemma-2` and the app data at `%LOCALAPPDATA%\io.github.zkwi.local-photo-search` and `%APPDATA%\io.github.zkwi.local-photo-search`; if you don't use uv for anything else, also delete its package cache (`%LOCALAPPDATA%\uv`) and the Python it installed (`%APPDATA%\uv`).

## Build from source

You need [uv](https://docs.astral.sh/uv/), Node.js 22 or later, Rust, and the system components Tauri needs (on Windows: Microsoft C++ Build Tools and WebView2) — see the [Tauri prerequisites](https://tauri.app/start/prerequisites/).

```powershell
git clone https://github.com/zkwi/local-photo-search.git
cd local-photo-search
cd app
npm ci
npx tauri build         # the first build takes a few minutes
.\src-tauri\target\release\local-photo-search.exe
```

Like the release package, the app sets up the Python environment with uv on its first launch (or run `uv sync` yourself). To build the same zip as a release, run `pwsh scripts/build_release.ps1` (PowerShell 7); GitHub Actions does this for every `v*` tag.

The app finds its project folder by walking up from its own location, so you can move the whole folder. If you copy the exe somewhere else, set the `PHOTO_SEARCH_ROOT` environment variable to the project folder.

## Configuration

`config.json` is created when you change folders in the app. You can also write it by hand, starting from `config.example.json`:

| Key | Default | Meaning |
| --- | --- | --- |
| `photo_dirs` | `[]` | Photo folders; relative paths are resolved against the app folder |
| `index_dir` | `"index"` | Where the index, thumbnails and log are stored |
| `model` | `"google/embeddinggemma-2"` | Usually left alone; changing it re-encodes every photo |

## Development

```powershell
uv sync                 # Python environment with the test tools
uv run pytest           # backend tests: no model needed, a few seconds
uv run ruff check       # lint
npm --prefix app test   # UI strings, syntax, dates, search and selection
```

- Debug without Tauri: run `uv run python -m backend.server` and open the address printed after `READY` in a browser.
- Index from the command line: `uv run python -m backend.indexer`.
- The UI files are built into the exe, so run `npx tauri build` again after changing `app/src/`.
- Point the `PHOTO_SEARCH_CONFIG` environment variable at another config file (for example one using a copy of the index) to test without touching the index you use.
- To add an interface language, see [CONTRIBUTING.md](CONTRIBUTING.md).

### How it works

- **Retrieval**: EmbeddingGemma 2 encodes every photo once into a 768-dimensional vector. A search encodes the query the same way and compares it with all photo vectors, which stay in GPU or system memory, so scoring the whole library is a single matrix multiplication.
- **Debiasing** (`backend/calibration.py`): text-heavy images such as screenshots and documents score high for any text query. Each photo's average score against about 100 generic captions is subtracted, and when screenshots are not clearly ahead of photos for a query they get a small extra penalty. On 2,000 phone photos this clearly reduced screenshots crowding visual queries while barely affecting screenshot-oriented ones (the numbers are in the code comments).
- **Burst grouping** (`backend/grouping.py`): similarity ≥ 0.93 and taken within 10 minutes, or similarity ≥ 0.98 (copies of the same image).
- **Duplicates** (`backend/duplicates.py`) compares SHA-256 hashes of same-size originals within each group. Near-duplicates require similarity ≥ 0.80 and at most 4 differing bits in a 64-bit thumbnail difference hash (dHash). The current source also rechecks the relevant originals before selecting extra copies. Reading original files can take longer on a NAS.
- **Search by image**: the picture is encoded like a library photo and compared with every photo vector (plain cosine similarity, no debiasing); it is kept in memory only for paging. Photos of the same scene from other days also score above 0.9, so “Same photo” uses the near-duplicate rule above (for screenshots: similarity ≥ 0.995 and at most 2 different bits).
- **Startup**: the index is read first so photos can be browsed after about 2 seconds; the model loads while new photos are scanned, and searches submitted before it is ready run automatically afterwards.
- **Indexing**: photos are prefetched and decoded continuously in the background and encoded 8 at a time on a GPU (2 at a time on a CPU); the list refreshes every 1,000 photos or 20 seconds, so new photos show up while the rest are still being processed.

### Project layout

| Path | Contents |
| --- | --- |
| `backend/server.py` | FastAPI backend: status, browsing, search, search by image, similar photos, duplicates, export, library settings, previews |
| `backend/indexer.py` | Folder scanning, thumbnails, encoding, dHash, SQLite index |
| `backend/calibration.py` | Debiasing and the screenshot penalty for text search |
| `backend/grouping.py` | Burst and duplicate grouping |
| `backend/duplicates.py` | The Duplicates view: identical files, near-duplicates, suggested photo to keep |
| `backend/common.py` | Configuration, model loading, index database |
| `app/src/` | Interface (plain HTML/CSS/JS); `locales/` holds the UI strings, `time.js` parses dates in queries |
| `app/src-tauri/` | Tauri shell: first-run setup with uv, starts and restarts the backend, single instance, window state |
| `scripts/` | Release packaging (`build_release.ps1`, also used by GitHub Actions), mainland China mirror launcher (`start-with-china-mirrors.cmd`), and photo sampling (`sample_photos.py`) |
| `tests/`, `app/tests/` | Backend and interface tests |

## Acknowledgements

- [EmbeddingGemma 2](https://huggingface.co/google/embeddinggemma-2) by Google DeepMind (Apache 2.0)
- [uv](https://github.com/astral-sh/uv), [sentence-transformers](https://www.sbert.net/), [Tauri](https://tauri.app/), [FastAPI](https://fastapi.tiangolo.com/), [pillow-heif](https://github.com/bigcat88/pillow_heif), [pillow-jxl-plugin](https://github.com/Isotr0py/pillow-jpegxl-plugin)
- Demo photos in the screenshots: [Unsplash](https://unsplash.com/) via [Lorem Picsum](https://picsum.photos/), under the Unsplash License

## License

[MIT](LICENSE). Third-party licenses for the release package are listed in `THIRD_PARTY_NOTICES.txt` inside the zip.
