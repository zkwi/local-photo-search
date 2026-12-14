# Changelog

Notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

### Fixed

- The first batch of indexed photos no longer cancels a queued image search or leaves a date filter showing an empty library. Older search results offer a refresh after a scan.
- Interrupted indexing resumes when an offline folder returns. Replaced files lose their old search results and thumbnails even if encoding fails.
- Duplicate suggestions skip unavailable originals. Selecting extra copies rechecks the chosen groups and stops if the originals have changed or the scan failed. This can take longer on a NAS. Groups labeled **Identical** now count and select only exact copies in **All** as well.

### 中文说明

- 首批照片入库不再打断排队的以图搜图，空白日期页会自动更新，已有搜索结果在重扫后会提示刷新。
- 建库中断后遇到离线目录，恢复连接再扫描即可续建。替换照片后，即使编码失败也不会留下旧搜索结果和缩略图。
- 重复照片不再建议保留无法读取的原图。勾选前会复核相关组，原图变化或扫描失败时停止勾选，NAS 上可能需要更多时间。“全部”页中标为“完全相同”的组也只统计和勾选内容一致的副本。

## [0.6.0] - 2026-12-14

### Added

- **Review skipped files** in Library settings. Expand the list to see which files couldn't be read, then use **Rescan now** to retry them after repair. Unchanged failures stay skipped during automatic startup scans.

### Changed

- **Identical copies** now require matching SHA-256 hashes of the original files. Opening Duplicates after a scan reads same-size candidates within each group, which may take longer on a NAS. Unavailable originals don't qualify.
- **Select all extra copies** and the space estimate in Identical now exclude near-duplicates in mixed groups. After a rescan, refresh the list before selecting copies.

### Fixed

- Temporary permission or I/O errors on a subfolder or file no longer discard its existing index. Replacing a photo with an unreadable file clears its old search result.
- Text search, image search and Find similar keep a consistent order across pages when scores tie.
- Searches submitted during startup retain their date filters and wait for the first batch of photos when building a new library.

### 中文说明

- 图库设置可展开查看未入库的文件路径。修复原图后点“立即重新扫描”即可重试。
- “完全相同”会核对候选原文件的 SHA-256。批量勾选和空间估算只计内容一致的副本。重扫后需刷新列表再选，NAS 上首次核对可能较慢。
- 修复子目录暂时无权限时丢失索引、原图损坏后仍显示旧结果、同分搜索翻页重复或漏图，以及启动期间搜索丢失时间筛选的问题。

## [0.5.0] - 2026-12-05

### Added

- **JPEG XL (`.jxl`) support** (#1): index, preview, and search by image with `.jxl` files via `pillow-jxl-plugin`.
- **Select in preview**: select or deselect the current photo directly in the preview bar or with `X` (disabled when stepping onto a non-cover burst member so the wrong photo is never toggled).
- **Keyboard & accessibility support**: full keyboard navigation (`↑`/`↓`/`Home`/`End`) in the date menu, combobox/ARIA states on search suggestions, backdrop click to close Settings and Help dialogs (`?` also toggles Help), restored focus and keyboard positioning for context menus, visible focus rings on selected tiles, and WCAG AA contrast for dark-mode action and error colors.
- **Subtle progress & status feedback**: a lightweight top progress bar when switching views or scanning duplicates (respecting reduced motion), a burst position badge in clean preview mode, a pulsing status dot reserved for active work (steady for warnings and errors), hover/focus-pausing toasts that avoid covering the error banner, `GB` size formatting, and localized last-scan time in Settings.
- **Broader Chinese date expressions**: query parsing now also recognizes `YYYY/MM/DD`, `YYYY.M.D`, “最近两个星期”, and “上周”.
- **CI, pre-release & test coverage**: added a parallel Rust `cargo check`/`clippy`/`test` job, least-privilege permissions, and PR concurrency cancellation to CI; split the Release workflow into read-only `build` and tag-gated `publish` jobs with automatic `--prerelease` support and SemVer ↔ PEP 440 version verification; added JS syntax checks, dynamic locale discovery, dead-key detection, and expanded backend and Rust tests.

### Changed

- **Faster indexing, grouping & startup**: burst grouping and near-duplicate detection now use blocked upper-triangular scans and text debiasing folds into a single vector dot product (faster with lower peak memory/VRAM); debiasing background text vectors are cached in SQLite for faster CPU startups; snapshot loading avoids redundant rebuilds and parses timestamps faster; SQLite runs in WAL mode with incremental group updates.
- **More responsive indexing & folder changes**: changing photo folders immediately cancels an in-progress indexing pass and rescans cleanly; indexing uses streaming prefetch with CPU-friendly batch sizes (2 on CPU, 8 on GPU) so searches stay responsive while indexing.
- **Smoother large libraries & faster previews**: eliminated O(N²) grid lookups with cached tile references, bounded keyboard navigation, and `IntersectionObserver` infinite scroll; `/photo` serves normal-orientation JPEG originals directly when already within preview bounds, scales large images down before EXIF transpose, and uses `no-cache` with `ETag`/`304` on `/thumb` and `/photo` so edited files refresh immediately.
- **Preview & layout polish**: clicking the dark margin outside a photo closes the preview while clicking inside zooms around that point; preview navigation and close buttons use dark translucent backing and always-visible captions use a stronger gradient over bright photos; clicking a month heading pushes onto the navigation stack so Back (`Alt+←`) returns to where you were; the toolbar, status text, and date menu adapt cleanly to half-screen and narrow windows.
- **Governance, scripts & docs**: pinned `ruff` and `httpx` in `pyproject.toml` `[dependency-groups] dev` and `uv.lock`; hardened `build_release.ps1` (custom `CARGO_HOME`/`RUSTUP_HOME` remapping and scanning, `uv.exe` and stage smoke checks), `sample_photos.py` (`.webp`/`.bmp`, filename collision handling, safer manifest default), and `start-with-china-mirrors.cmd` (`setlocal` and missing-exe prompt); updated bilingual `README`, `CONTRIBUTING`, `SECURITY`, and GitHub issue/PR templates.

### Fixed

- **Windows invalid/pre-1970 timestamps & malformed image resilience** (#2): prevented `OSError: [Errno 22]` crashes during startup snapshot loading and original/thumbnail file responses when photos have missing/epoch-0, pre-1970, or out-of-range EXIF/`mtime` timestamps; skipped placeholder EXIF years and invalid/out-of-range dates in the date menu and month headings; handled `TypeError` and `RuntimeError` from malformed or corrupt images (including `.jxl`) when serving previews and photo info.
- **Preview zoom, refresh & view state**: fixed small-image zoom floor, short-image centering, scrollbar drag interference, and high-res reload edge cases; stopped background auto-refresh from replacing the grid behind an open preview; fixed multi-select `Enter`, stale search/image-search responses, and empty date-filtered views (now showing a clear empty state with “Clear date filter” instead of the welcome card, and resetting date filters on Home).
- **Invalid calendar dates**: rejected impossible dates such as `2025-02-30` or `4月31日` instead of silently rolling them into the next month, and constrained parsed years to 1990–2100.
- **Folder scanning & image resilience**: isolated unreadable subfolders so one permission error no longer marks the entire root folder offline or drops its index; skipped OS and NAS system folders (`$RECYCLE.BIN`, `System Volume Information`, `@eaDir`, `#recycle`, `__MACOSX`, `.Trash*`, `.Spotlight-V100`, `.fseventsd`); preserved or light-composited transparent PNG/WebP images instead of turning alpha black; added fallbacks for multi-tag/zeroed EXIF dates, extreme `mtime` values, decompression bombs, NaN/Inf scores, and offline original metadata.
- **Desktop shell & file safety**: fixed Tauri pipe reading for non-UTF-8/GBK output with line-length caps to prevent deadlocks, serialized async backend restarts with generation checks to avoid race conditions and stale PID kills, and verified the venv Python executable exists; switched `config.json` saves to atomic writes, added `backend.log` rotation, and prevented repeated exports of conflicting filenames from creating endless `_2`/`_3` duplicates.

## [0.4.0] - 2026-10-08

### Added

- **Photos from this day**: in the preview (next to the date, or press `D`) and in the right-click menu. It shows everything taken that day; Back returns to where you were.
- Month headings on the home page are clickable: click one to see only that month, and searches then stay within it.
- “Select all extra copies” in the Identical category of the Duplicates view (removing an identical copy loses nothing; near-duplicates and bursts still need a look group by group).
- Settings: **Open** next to each photo folder and the index folder (where the log file is), plus **Check for updates** and **Report a problem**, which open the project's GitHub pages in your browser. The app itself still never goes online after setup.

### Changed

- Dates in the preview no longer break in the middle of the time, and the end of the list counts photos instead of tiles (bursts are folded into one tile).
- The README screenshots show the current interface, plus one of the Duplicates view.
- A UI test now checks that every interface string the app uses exists (a key missing in every language slipped past the per-language comparison).

## [0.3.0] - 2026-10-08

### Added

- Right-click menu on photos and in the preview: open, find similar, select, copy image, copy path, show in folder, open with the default app. The browser's own menu (Back, Refresh, Save as…) no longer appears; text boxes keep their cut/copy/paste menu.
- Drag a photo folder into the window to add it to your library.
- `Ctrl+C` copies the photo you are on (with several selected: their paths), and `Ctrl`+scroll or a touchpad pinch zooms in the preview.

### Changed

- Search by image and Find similar label results that look like the same photo as “Same photo”, using each thumbnail's dHash as well as the similarity: photos of the same scene from other days score above 90% too, so the similarity alone could not tell them apart.
- Screenshots are no longer suggested as near-duplicates. Screenshots of the same app screen taken days apart (with different balances or messages) look almost the same, so only identical screenshot files are flagged; the rest are listed under bursts and similar, without a suggestion.
- The first indexing shows photos as they are processed — at least every 20 seconds instead of every 1,000 photos — and the home page shows the progress instead of “No photos yet”. Indexing writes and reports every 8 photos, so on a PC without a GPU the progress moves and searches get the model within seconds instead of minutes.
- After closing the preview, the list stays on the photo you viewed last.
- Notifications appear above the selection bar instead of covering it, and long file names in the Duplicates view keep their distinguishing end visible.
- Dragging a picture straight from a web page explains to copy and paste it instead of doing nothing.

## [0.2.0] - 2026-10-08

### Added

- Search by image: drop a picture into the window, paste one with Ctrl+V, or pick a file with the image button in the search box. The same photo comes first, and matches of 90% or more show their similarity without hovering.
- Duplicates view (the Duplicates button, or Settings → Review duplicates): identical files, near-duplicates (resized or compressed copies, edited versions, bursts with no visible difference) and burst shots, group by group, with a suggested photo to keep, each file's resolution, size and folder, and how much space the others take. It is read-only: select what you don't need and delete it yourself with “Show in folder”. When you come back to the app, photos you deleted are marked as deleted and the folders are rescanned.
- “Show in folder” for several selected photos at once (one File Explorer window per folder, with the photos selected).
- A find-similar button on each thumbnail, shown on hover, and the `S` key in the preview.

### Changed

- The index stores a small difference hash (dHash) of each thumbnail to recognize near-duplicates. Indexes made by 0.1.0 compute it on the first launch, from the thumbnails only (about a second per thousand photos).
- The toolbar wraps better in narrow windows, and the search box, image button and Search button share one outline.

## [0.1.0] - 2026-10-08

The first public release.

### Added

- Search local photos with a sentence using EmbeddingGemma 2; everything runs offline after the one-time model download.
- Dates in the query (“beach May 2025”, “去年5月 海边”) become a date filter; the date menu also filters by year.
- Month-by-month browsing, burst and duplicate grouping, find similar photos, slideshow and full screen preview.
- Multi-select to copy paths or export copies to a folder.
- Several photo folders, including NAS drives that may be offline; HEIC support; new photos are indexed at startup.
- Interface in English and Simplified Chinese, following the system language.
- Download-and-run Windows package: the first launch installs Python and PyTorch with the bundled uv and shows progress; an interrupted setup resumes on the next launch.
- Progress while the model downloads on first launch, and photo folders can already be added during the download.
- `Start with China mirrors.cmd` for a faster first launch in mainland China.
- Upgrade in place: extract a new version over the old folder; if its Python dependencies changed, the first launch updates them.
- Privacy and security: the background service only accepts requests addressed to this computer, the app window has a strict Content Security Policy, and no usage statistics are sent to Hugging Face.

[Unreleased]: https://github.com/zkwi/local-photo-search/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/zkwi/local-photo-search/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/zkwi/local-photo-search/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/zkwi/local-photo-search/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/zkwi/local-photo-search/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/zkwi/local-photo-search/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/zkwi/local-photo-search/releases/tag/v0.1.0
