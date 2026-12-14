// 照片搜索界面。在 Tauri 窗口里通过 invoke 取得后端地址；用浏览器直接打开时走同源后端（调试用）。
"use strict";

const tauri = window.__TAURI__;
const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);
const PAGE = 120;
const EXAMPLES = msg("examples"); // 示例搜索词，随界面语言

const app = {
  api: "",
  thumbs: null, // Tauri 里缩略图目录，用 asset 协议直接读；浏览器调试时为空，走后端 /thumb
  backendDown: false,
  status: null, // 最近一次 /api/status
  kind: "all", // 全部 / 照片 / 截图
  time: null, // 时间筛选 {start, end, label}（秒级时间戳，左闭右开）
  view: null, // 当前列表 {mode, label, path, kind, results, hasMore, total, tookMs, loading}
  stack: [], // 可返回的上一层列表
  pending: null, // 模型就绪前提交的搜索，就绪后自动执行
  current: -1, // 预览中的序号（在当前列表里）
  shown: null, // 预览中正在显示的照片；看连拍组里的其他张时与 current 不同
  selected: new Map(), // 多选：列表序号 → 照片；换列表时清空
  lastPick: null, // Shift 连选的起点
};
const HISTORY_KEY = "recentQueries";
const PREFS_KEY = "prefs";

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/* 界面偏好（筛选范围等）只存在本机；读写失败时用默认值 */
function loadPrefs() {
  try {
    return JSON.parse(localStorage.getItem(PREFS_KEY)) || {};
  } catch {
    return {};
  }
}

function savePrefs(patch) {
  try {
    localStorage.setItem(PREFS_KEY, JSON.stringify({ ...loadPrefs(), ...patch }));
  } catch {
    // 存不了就不记
  }
}

/* ---------- 后端通信 ---------- */

async function resolveApi() {
  if (!tauri) {
    app.api = new URLSearchParams(location.search).get("api") || location.origin;
    return;
  }
  for (;;) {
    const info = await tauri.core.invoke("backend_url"); // 后端启动失败或已退出时会抛出错误
    if (info) {
      app.api = info.url;
      app.thumbs = info.thumbs;
      return;
    }
    const progress = await tauri.core.invoke("setup_progress"); // 首次运行：外壳正在用 uv 准备 Python 环境
    if (progress) showSetup(progress);
    await sleep(progress ? 1000 : 300);
  }
}

/* 首次运行时在列表区域显示准备进度：要下载 Python、PyTorch 等约 3 GB，只此一次 */
let setupStarted = 0;

function showSetup(progress) {
  setupStarted ||= Date.now();
  let card = $("#grid .setup");
  if (!card) {
    card = Object.assign(document.createElement("div"), { className: "welcome setup" });
    card.append(
      Object.assign(document.createElement("h2"), { textContent: t("setup.title") }),
      Object.assign(document.createElement("p"), { textContent: t("setup.text") }),
      Object.assign(document.createElement("p"), { className: "setup-line" }),
    );
    $("#grid").replaceChildren(card);
    tileEls = [];
    rendered = 0;
    lastGroup = null;
    $("#summary").replaceChildren();
  }
  const secs = Math.round((Date.now() - setupStarted) / 1000);
  const elapsed = `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}`;
  const detail = progress.downloading.length
    ? t("setup.downloading", { items: progress.downloading.join(t("common.list_sep")) }) : progress.line;
  card.querySelector(".setup-line").textContent = detail ? `${detail} · ${elapsed}` : elapsed;
  setStatus("starting", t("setup.status"));
}

function thumbUrl(id) {
  if (!app.thumbs) return `${app.api}/thumb/${id}`;
  const sep = app.thumbs.includes("\\") ? "\\" : "/"; // Windows 路径用反斜杠，其他系统用斜杠
  return tauri.core.convertFileSrc(`${app.thumbs}${sep}${id}.jpg`);
}

async function getJSON(path, params = {}, signal) {
  const url = new URL(app.api + path);
  for (const [k, v] of Object.entries(params)) url.searchParams.set(k, v);
  let res;
  try {
    res = await fetch(url, signal ? { signal } : undefined);
  } catch (e) {
    if (e?.name === "AbortError") throw e;
    backendDown({ code: "unreachable" });
    throw new Error(t("backend.unreachable"));
  }
  return readJSON(res);
}

async function readJSON(res) {
  const data = await res.json().catch(() => ({}));
  if (res.ok) return data;
  const err = new Error(errorText(data.detail) || res.statusText);
  err.code = data.detail?.code; // 个别错误要区别处理，例如以图搜图过期了就重新上传
  throw err;
}

/* 后端报的错误是 {code, ...参数}，按当前语言显示；FastAPI 参数校验失败时是列表 */
function errorText(detail) {
  if (Array.isArray(detail)) return t("err.invalid_request");
  if (detail && typeof detail === "object") return t(`err.${detail.code}`, detail);
  return detail || "";
}

function warningText(w) {
  return w ? t(`warn.${w.code}`, { ...w, dirs: (w.dirs || []).join(t("common.list_sep")) }) : "";
}

function setStatus(state, text, title = "") {
  const el = $("#status");
  el.dataset.state = state;
  el.title = title && title !== text ? `${text}\n${title}` : (title || text);
  $("#status-text").textContent = text;
}

let polling = false;
let pollUntil = 0; // 刚发起扫描时后台任务可能还没登记，至少再观察这么久
let pollTimer = null;
let pollEpoch = 0;

function stopPolling() {
  pollEpoch++;
  clearTimeout(pollTimer);
  pollTimer = null;
  polling = false;
  pollUntil = 0;
}

function startPolling(minMs = 0) {
  pollUntil = Math.max(pollUntil, Date.now() + minMs);
  if (!polling) {
    polling = true;
    pollStatus(++pollEpoch);
  }
}

async function pollStatus(epoch) {
  pollTimer = null;
  let s;
  try {
    s = await getJSON("/api/status");
  } catch {
    if (epoch === pollEpoch) polling = false; // 后台服务不在了：横幅里可以重启，重启后会重新开始轮询
    return;
  }
  if (epoch !== pollEpoch) return;
  const prev = app.status;
  app.status = s;
  if (s.phase === "error") {
    const reason = errorText(s.error);
    setStatus("error", t("status.startup_failed"), reason); // 完整原因放横幅里，顶栏只放简短状态
    showBanner(reason);
  } else if (s.phase !== "ready") {
    const downloading = s.stage === "downloading_model" && s.download; // 首次下载模型时显示已下载多少
    setStatus("starting", `${downloading ? t("stage.downloading_model_progress", { size: formatBytes(s.download) })
      : t(`stage.${s.stage}`)}…`);
  } else if (s.task) {
    setStatus("busy", t(`task.${s.task.stage}`, s.task));
  } else {
    const warning = [warningText(s.warning), s.skipped && t("settings.skipped_hint", { n: s.skipped })].filter(Boolean).join("\n");
    const ready = t(s.screenshots ? "status.ready" : "status.ready_no_shots", // 没有截图时不写“0 张截图”
      { photos: t("count.photos", { n: s.count }), shots: t("count.screenshots", { n: s.screenshots }) });
    setStatus(warning ? "warn" : "ready", ready + (warning ? t("status.has_warning") : ""), warning);
  }
  const prevView = app.view;
  if (s.browsable && !prev?.browsable) goHome();
  if (s.searchable && app.pending) {
    const spec = app.pending;
    app.pending = null;
    if (spec.mode === "image" && !spec.path) runImageSearch(spec); // 以图搜图要先上传图片
    else openView(spec);
  }
  const grew = prev && s.count !== prev.count;
  // 很快的重扫可能完全落在两次轮询之间，且替换文件后总数可以不变。
  const finished = prev && !s.task && (prev.task || s.scan_id !== prev.scan_id);
  if (app.view?.mode === "dups" && (s.task || s.scan_id !== app.view.scanId || s.warning?.code === "scan_failed")) {
    clearSuggestedCopies();
  }
  if (grew || finished) {
    for (const v of app.stack) v.stale = true;
    // 这一轮刚打开的搜索已使用新索引。图片上传期间仍停在首页，换页会中断请求。
    if (prevView && app.view === prevView) {
      const n = prevView.results.length;
      const home = !app.stack.length && (n < PAGE || (finished && window.scrollY < 200));
      const auto = prevView.mode === "recent" && (!n || home);
      if (auto && !viewer.open && !app.selected.size && !imageCtrl) reloadView();
      else {
        prevView.stale = true;
        showRefreshNote(s.count > prev.count);
      }
    }
  }
  if (finished && settings.open) renderLibrary();
  refreshWelcome();
  const busy = s.phase !== "ready" || s.task || Date.now() < pollUntil;
  if (s.phase !== "error" && busy) pollTimer = setTimeout(() => pollStatus(epoch), 800);
  else polling = false;
}

/* ---------- 列表：首页、搜索、找相似 ---------- */

/* 底部横幅：说明后台服务的问题，Tauri 里可一键重启 */
function showBanner(text) {
  $("#banner-text").textContent = text;
  $("#banner-action").hidden = !tauri;
  if (!$("#banner").matches(":popover-open")) $("#banner").showPopover();
  if (toastEl.matches(":popover-open")) positionToast();
}

/* 外壳报来的错误是 {code, detail}（见 src-tauri/src/lib.rs），按当前语言显示 */
function backendErrorText(e) {
  if (e && typeof e === "object" && e.code) return t(`backend.${e.code}`, { detail: e.detail ?? "" });
  return String(e?.message ?? e);
}

/* 后台服务退出（崩溃），或一开始就没能启动（例如还没运行 uv sync） */
function backendDown(err) {
  if (app.backendDown) return;
  app.backendDown = true;
  stopPolling();
  const reason = backendErrorText(err);
  const started = Boolean(app.status); // 连上过：已加载的缩略图还能看
  // 顶栏只放简短状态，完整原因在横幅里
  setStatus("error", t(started ? "status.backend_stopped" : "status.startup_failed"), reason);
  if (!tauri) showBanner(t("banner.down_browser", { reason }));
  else showBanner(t(started ? "banner.down_started" : "banner.down_never", { reason }));
}

async function restartBackend() {
  stopPolling();
  setupStarted = 0;
  $("#banner-action").disabled = true;
  $("#banner-text").textContent = t("banner.restarting");
  try {
    await tauri.core.invoke("restart_backend");
    await resolveApi();
  } catch (e) {
    $("#banner-text").textContent = t("banner.restart_failed", { reason: backendErrorText(e) });
    $("#banner-action").disabled = false;
    return;
  }
  app.backendDown = false;
  app.status = null; // 重新就绪后回到首页
  $("#banner").hidePopover();
  if (toastEl.matches(":popover-open")) positionToast();
  $("#banner-action").disabled = false;
  startPolling();
}

let pageSeq = 0;
let pageCtrl = null;

function setLoadingBar(on) {
  $(".bar").classList.toggle("loading", on);
}

function cancelPageLoad() {
  pageSeq++;
  if (pageCtrl) {
    pageCtrl.abort();
    pageCtrl = null;
  }
  if (app.view) app.view.loading = false;
  setLoadingBar(false);
}

function openView(spec, push = true) {
  cancelImageSearch();
  cancelPageLoad();
  $("#refresh-note").hidden = true;
  clearSelection();
  if (push && app.view) {
    app.view.scrollY = window.scrollY;
    app.stack.push(app.view);
    if (app.stack.length > 30) app.stack.shift();
  }
  app.view = { ...spec, kind: app.kind, time: app.time, results: [], hasMore: true, total: null, tookMs: null, loading: false };
  loadPage(true);
}

function goHome() {
  app.stack = [];
  openView({ mode: "recent", label: t("summary.all"), path: "/api/recent" }, false);
}

function reloadView() {
  const v = app.view;
  if (v) openView({ mode: v.mode, query: v.query, label: v.label, path: v.path, source: v.source, image: v.image, cat: v.cat }, false);
}

function showRefreshNote(more = false) {
  const note = $("#refresh-note");
  note.textContent = t(more ? "toolbar.refresh_note" : "toolbar.refresh_updated");
  note.hidden = false;
}

function back() {
  if (!app.stack.length || viewer.open || settings.open || help.open) return;
  hideMenu();
  hideSuggest();
  if (timeMenu.matches(":popover-open")) timeMenu.hidePopover();
  cancelImageSearch();
  cancelPageLoad();
  clearSelection();
  app.view = app.stack.pop();
  app.view.loading = false;
  app.kind = app.view.kind;
  app.time = app.view.time;
  syncKindButtons();
  syncTimeButton();
  app.pending = null;
  $("#q").value = app.view.query || ""; // 搜索框跟着回到那一层的关键词
  $("#refresh-note").hidden = true;
  if (app.view.stale) {
    if (app.view.mode === "recent" && !app.view.results.length) return reloadView();
    showRefreshNote();
  }
  render(true);
  $("#grid").classList.remove("stale");
  window.scrollTo(0, app.view.scrollY || 0);
  maybeLoadMore();
}

function requestView(spec) {
  cancelImageSearch();
  if (app.status?.searchable) {
    openView(spec);
  } else {
    app.pending = spec; // 模型还没就绪：先记下，就绪后自动执行
    updateToolbar();
  }
}

function exitSearchIfEmpty() {
  hideSuggest();
  if (app.pending?.mode === "search") {
    app.pending = null;
    if (app.view?.mode !== "search") {
      updateToolbar();
      return;
    }
  }
  if (app.view?.mode === "search") {
    openView({ mode: "recent", label: t("summary.all"), path: "/api/recent" });
  }
}

function submitQuery(raw) {
  const text = raw.trim();
  if (!text) return exitSearchIfEmpty();
  hideSuggest();
  remember(text);
  // 搜索词里的时间说法拆出来当作时间筛选，剩下的才是画面描述
  let q = text;
  const parsed = parseTime(text);
  if (parsed) {
    app.time = parsed.range;
    syncTimeButton();
    q = parsed.rest;
    $("#q").value = q;
  }
  if (!q) {
    app.pending = null;
    // 还在读索引时先保留日期，首次可浏览时 goHome 会按此筛选。
    if (!app.status?.browsable) return updateToolbar();
    openView({ mode: "recent", label: t("summary.all"), path: "/api/recent" }); // 只说了时间：浏览这段时间的照片
    return;
  }
  requestView({ mode: "search", query: q, label: t("summary.query", { q }), path: `/api/search?q=${encodeURIComponent(q)}` });
}

function findSimilar(r) {
  if (viewer.open) viewer.close();
  requestView({ mode: "similar", label: t("summary.similar_to", { name: r.name }), path: `/api/similar/${r.id}` });
}

/* 看这张照片当天的全部照片：按拍摄日期（本机时区的这一天，和搜索词里写日期一样）筛选；返回键回到原来的列表 */
function showDay(r) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(r?.taken_at || "");
  if (!m) return;
  const range = dayRange(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  if (!range) return;
  if (viewer.open) viewer.close();
  app.time = range;
  syncTimeButton();
  app.pending = null;
  $("#q").value = "";
  openView({ mode: "recent", label: t("summary.all"), path: "/api/recent" });
}

/* 点击月份标题只看该月照片：与 showDay 一致入栈，支持 Alt+← 返回原位置 */
function showMonth(y, m) {
  const range = monthRange(y, m);
  if (!range) return;
  if (app.time && app.time.start === range.start && app.time.end === range.end) return;
  app.time = range;
  syncTimeButton();
  app.pending = null;
  $("#q").value = "";
  openView({ mode: "recent", label: t("summary.all"), path: "/api/recent" });
}

/* 在系统浏览器里打开项目网页（检查更新、报告问题）：只在用户点击时访问网络 */
function openWeb(url) {
  if (tauri) opener("open_url", { url });
  else window.open(url, "_blank", "noopener");
}

const dupSpec = (cat = "all") => ({ mode: "dups", label: t("summary.dups"), path: "/api/duplicates", cat });

function openDups() {
  if (app.view?.mode === "dups" && !app.pending) return;
  requestView(dupSpec());
}

/* ---------- 以图搜图：选图、拖进窗口、粘贴 ---------- */

const IMAGE_EXT = /\.(jpe?g|png|webp|bmp|gif|heic|heif|tiff?|jxl)$/i;
const baseName = (path) => path.split(/[\\/]/).pop();

/* source 是 {path, name}（对话框里选的、拖进窗口的文件）或 {blob, name}（粘贴的、浏览器里选的） */
function searchByImage(source) {
  for (const d of [viewer, settings, help]) if (d.open) d.close();
  const label = source.name ? t("summary.similar_to", { name: source.name }) : t("summary.similar_to_pasted");
  const spec = { mode: "image", label, source };
  if (app.status?.searchable) {
    runImageSearch(spec);
  } else {
    app.pending = spec; // 模型还没就绪：就绪后自动上传并搜索
    updateToolbar();
  }
}

let imageSeq = 0; // 连着拖入几张图时只认最后一张，先发的上传晚回来也不覆盖
let imageCtrl = null;
let imageToastShown = false;

function cancelImageSearch() {
  imageSeq++;
  if (imageCtrl) {
    imageCtrl.abort();
    imageCtrl = null;
  }
  if (imageToastShown) {
    imageToastShown = false;
    hideToast();
  }
}

async function runImageSearch(spec) {
  const seq = ++imageSeq;
  if (imageCtrl) imageCtrl.abort();
  const ctrl = new AbortController();
  imageCtrl = ctrl;
  const timer = setTimeout(() => { // 一般 0.1 秒左右就好，慢的时候才提示
    if (seq !== imageSeq) return;
    toast(t("image.reading"), { sticky: true });
    imageToastShown = true;
  }, 400);
  try {
    spec.image = await postImage(spec.source, ctrl.signal);
  } catch (e) {
    clearTimeout(timer);
    if (seq !== imageSeq || e?.name === "AbortError") return;
    imageCtrl = null;
    imageToastShown = false;
    toast(t("image.failed", { error: e.message }));
    updateToolbar();
    return;
  }
  clearTimeout(timer);
  if (seq !== imageSeq) return;
  imageCtrl = null;
  if (imageToastShown) {
    imageToastShown = false;
    hideToast();
  }
  $("#q").value = "";
  openView({ ...spec, path: `/api/image-search/${spec.image.qid}` });
}

async function postImage(source, signal) {
  let res;
  try {
    res = await fetch(`${app.api}/api/image-query`, {
      method: "POST",
      ...(source.path
        ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: source.path }) }
        : { headers: { "Content-Type": "application/octet-stream" }, body: source.blob }),
      ...(signal ? { signal } : {}),
    });
  } catch (e) {
    if (e?.name === "AbortError") throw e;
    throw new Error(t("err.unreachable"));
  }
  return readJSON(res);
}

async function pickImage() {
  if (!tauri?.dialog) return $("#img-file").click();
  const path = await tauri.dialog.open({
    title: t("image.choose"),
    filters: [{ name: t("image.filter"), extensions: ["jpg", "jpeg", "png", "webp", "bmp", "gif", "heic", "heif", "tif", "tiff", "jxl"] }],
  });
  if (path) searchByImage({ path, name: baseName(path) });
}

const drop = $("#drop");

/* 拖着东西经过窗口时的提示：image 是图片（松手就搜），other 是别的（Tauri 里可能是文件夹，松手后再判断），
   bad 是用不了的，paste 是没有文件路径的（从浏览器拖网页上的图片），只能改用复制粘贴 */
function showDrop(state) {
  drop.classList.toggle("bad", state === "bad" || state === "paste");
  $("#drop-text").textContent = t({ image: "image.drop", other: "image.drop_other", bad: "image.drop_bad", paste: "image.drop_paste" }[state]);
  if (!drop.matches(":popover-open")) drop.showPopover();
}

function hideDrop() {
  if (drop.matches(":popover-open")) drop.hidePopover();
}

function normDir(p) {
  const trimmed = p.replace(/[\\/]+$/, "");
  return trimmed.includes("\\") || /^[a-zA-Z]:/.test(trimmed) ? trimmed.toLowerCase() : trimmed;
}

/* 拖进来的不是图片：其中的文件夹问一下要不要加进图库（是不是文件夹要后台判断，界面里看不到） */
async function addDroppedFolders(paths) {
  let found;
  let current;
  try {
    [{ folders: found }, { dirs: current }] = await Promise.all([
      sendJSON("POST", "/api/folders", { paths }),
      getJSON("/api/library"),
    ]);
  } catch (e) {
    toast(t("toast.action_failed", { error: e.message }));
    return;
  }
  if (!found.length) return toast(t("image.not_image_or_folder"));
  const existing = new Set(current.map((d) => normDir(d.path)));
  const seen = new Set();
  const added = found.filter((f) => {
    const key = normDir(f);
    if (existing.has(key) || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  if (!added.length) return toast(t("settings.folder_already_added"));
  const ok = await tauri.dialog.ask(t("settings.add_dropped", { n: added.length, paths: added.join("\n") }), {
    title: t("settings.add_folder_title"), kind: "info", okLabel: t("settings.add_folder_ok"), cancelLabel: t("common.cancel"),
  });
  if (!ok) return;
  try {
    const latest = (await getJSON("/api/library")).dirs.map((d) => d.path); // 每次都重新取，免得用旧列表覆盖掉别的改动
    const latestSet = new Set(latest.map(normDir));
    const toAdd = added.filter((f) => !latestSet.has(normDir(f)));
    if (toAdd.length) setDirs([...latest, ...toAdd]);
  } catch (e) {
    toast(t("toast.action_failed", { error: e.message }));
  }
}

function setupImageDrop() {
  if (tauri) {
    // Tauri 窗口里文件拖放由外壳接管（网页收不到 drop 事件），这里拿到的是文件路径
    tauri.webview.getCurrentWebview().onDragDropEvent(({ payload: p }) => {
      if (p.type === "enter") {
        showDrop(!p.paths.length ? "paste" : p.paths.some((x) => IMAGE_EXT.test(x)) ? "image" : "other");
      } else if (p.type === "leave") {
        hideDrop();
      } else if (p.type === "drop") {
        hideDrop();
        const path = p.paths.find((x) => IMAGE_EXT.test(x));
        if (path) searchByImage({ path, name: baseName(path) });
        else if (p.paths.length) addDroppedFolders(p.paths);
        else toast(t("image.drop_paste"));
      }
    }).catch(() => {});
    return;
  }
  // 浏览器调试：用网页的拖放事件。进出子元素时 dragenter/dragleave 成对触发，计数判断是否真的离开了窗口
  let depth = 0;
  const hasFiles = (e) => e.dataTransfer?.types.includes("Files");
  document.addEventListener("dragenter", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    const items = [...e.dataTransfer.items];
    if (depth++ === 0) showDrop(items.some((it) => it.kind === "file" && (!it.type || it.type.startsWith("image/"))) ? "image" : "bad");
  });
  document.addEventListener("dragover", (e) => {
    if (hasFiles(e)) e.preventDefault();
  });
  document.addEventListener("dragleave", (e) => {
    if (hasFiles(e) && --depth <= 0) {
      depth = 0;
      hideDrop();
    }
  });
  document.addEventListener("drop", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    depth = 0;
    hideDrop();
    const file = [...e.dataTransfer.files].find((f) => f.type.startsWith("image/") || IMAGE_EXT.test(f.name));
    if (file) searchByImage({ blob: file, name: file.name });
    else toast(t("image.not_image"));
  });
}

/* 最近搜索：只存在本机（WebView 的 localStorage），读写失败时当作没有记录 */
function loadHistory() {
  try {
    return JSON.parse(localStorage.getItem(HISTORY_KEY)) || [];
  } catch {
    return [];
  }
}

function saveHistory(list) {
  try {
    localStorage.setItem(HISTORY_KEY, JSON.stringify(list));
  } catch {
    // 存不了就不记，不影响搜索
  }
  renderChips();
}

function remember(q) {
  saveHistory([q, ...loadHistory().filter((x) => x !== q)].slice(0, 8));
}

function chip(text) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "chip";
  b.textContent = text;
  b.addEventListener("click", () => {
    $("#q").value = text;
    submitQuery(text);
  });
  return b;
}

function renderChips() {
  const history = loadHistory();
  $("#history-row").hidden = !history.length;
  $("#history-chips").replaceChildren(...history.map(chip));
  $("#chips").replaceChildren(...EXAMPLES.filter((q) => !history.includes(q)).map(chip));
}

/* ---------- 时间筛选（解析规则在 time.js） ---------- */

const timeMenu = $("#time-menu");

function syncTimeButton() {
  $("#time-btn").textContent = app.time ? app.time.label : t("time.any");
  $("#time-btn").classList.toggle("active", Boolean(app.time));
  $("#time-clear").hidden = !app.time;
}

function setTime(range) {
  app.time = range;
  syncTimeButton();
  if (timeMenu.matches(":popover-open")) timeMenu.hidePopover();
  reloadView();
}

function menuItem(text, onPick, { current = false, count = null } = {}) {
  const b = Object.assign(document.createElement("button"), { type: "button", className: "item", textContent: text });
  b.setAttribute("role", "menuitem");
  b.classList.toggle("current", current);
  if (count != null) {
    b.append(Object.assign(document.createElement("span"), { className: "count", textContent: t("time.year_count", { n: count }) }));
  }
  b.addEventListener("click", onPick);
  return b;
}

function renderTimeMenu() {
  const label = app.time?.label;
  const recent = (days, key) => menuItem(t(key), () => setTime(lastDays(days, t(key))), { current: label === t(key) });
  const nodes = [
    menuItem(t("time.any"), () => setTime(null), { current: !app.time }),
    recent(30, "time.last_30_days"),
    recent(365, "time.last_12_months"),
  ];
  const yearItems = [];
  for (const [year, count] of app.status?.years || []) {
    const range = yearRange(year);
    if (!range) continue;
    const text = t("time.year", { y: year });
    yearItems.push(menuItem(text, () => setTime(range), { current: label === text, count }));
  }
  if (yearItems.length) {
    nodes.push(Object.assign(document.createElement("div"), { className: "sep" }));
    nodes.push(Object.assign(document.createElement("div"), { className: "label", textContent: t("time.by_year") }));
    nodes.push(...yearItems);
  }
  nodes.push(Object.assign(document.createElement("div"), { className: "label", textContent: t("time.hint") }));
  timeMenu.replaceChildren(...nodes);
}

/* ---------- 搜索框下拉建议 ---------- */

const qInput = $("#q");
const pop = $("#suggest-pop");
let popRows = []; // 可选的行 {el, text}
let popIndex = -1;
let popInteracting = false;
let suggestBlurTimer = null;

function hideSuggest() {
  popInteracting = false;
  clearTimeout(suggestBlurTimer);
  if (pop.matches(":popover-open")) pop.hidePopover();
  popIndex = -1;
  qInput.setAttribute("aria-expanded", "false");
  qInput.removeAttribute("aria-activedescendant");
}

function pickSuggest(text) {
  qInput.value = text;
  submitQuery(text);
}

function suggestRow(text, removable) {
  const b = Object.assign(document.createElement("button"), { type: "button", className: "item", tabIndex: -1 });
  b.id = `suggest-opt-${popRows.length}`;
  b.setAttribute("role", "option");
  b.setAttribute("aria-selected", "false");
  b.append(Object.assign(document.createElement("span"), { textContent: text }));
  // 用 pointerdown 而不是 click：在输入框失去焦点、下拉关闭之前就处理
  b.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    pickSuggest(text);
  });
  if (removable) {
    const x = Object.assign(document.createElement("span"), { className: "remove", textContent: "×", title: t("suggest.remove") });
    x.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      saveHistory(loadHistory().filter((h) => h !== text));
      renderSuggest();
    });
    b.append(x);
  }
  popRows.push({ el: b, text });
  return b;
}

/* 不支持 CSS Anchor Positioning 的浏览器兜底定位弹出菜单，防止窄窗裁切 */
const SUPPORTS_ANCHOR = typeof CSS !== "undefined" && Boolean(CSS.supports?.("position-anchor", "--a"));

function positionPopover(menu, anchor, alignRight = false) {
  if (SUPPORTS_ANCHOR) return;
  const r = anchor.getBoundingClientRect();
  const w = menu.offsetWidth || 210;
  const h = menu.offsetHeight || 200;
  let left = alignRight ? r.right - w : r.left;
  if (left < 4) left = r.left;
  left = Math.max(4, Math.min(left, innerWidth - w - 4));
  let top = r.bottom + 6;
  if (top + h > innerHeight - 4 && r.top - 6 - h >= 4) top = r.top - 6 - h;
  menu.style.left = `${left}px`;
  menu.style.top = `${Math.max(4, top)}px`;
  menu.style.right = "auto";
  menu.style.marginTop = "0";
}

function renderSuggest() {
  const q = qInput.value.trim();
  const qLow = q.toLowerCase();
  const history = loadHistory().filter((h) => !qLow || h.toLowerCase().includes(qLow)).slice(0, 8);
  const histSet = new Set(history.map((h) => h.toLowerCase()));
  const examples = EXAMPLES.filter((e) => !histSet.has(e.toLowerCase()) && (!qLow || e.toLowerCase().includes(qLow))).slice(0, 5);
  const parsed = q ? parseTime(q) : null;
  popRows = [];
  popIndex = -1;
  const nodes = [];
  if (parsed) {
    const { label } = parsed.range;
    nodes.push(Object.assign(document.createElement("div"), {
      className: "hint-row",
      textContent: parsed.rest ? t("suggest.time_search", { label, rest: parsed.rest }) : t("suggest.time_browse", { label }),
    }));
  }
  if (history.length) {
    nodes.push(Object.assign(document.createElement("div"), { className: "label", textContent: t("suggest.recent_head") }));
    nodes.push(...history.map((h) => suggestRow(h, true)));
  }
  if (examples.length) {
    nodes.push(Object.assign(document.createElement("div"), { className: "label", textContent: t("suggest.try_head") }));
    nodes.push(...examples.map((e) => suggestRow(e, false)));
  }
  if (!nodes.length) return hideSuggest();
  pop.replaceChildren(...nodes);
  if (!pop.matches(":popover-open")) pop.showPopover();
  qInput.setAttribute("aria-expanded", "true");
  qInput.removeAttribute("aria-activedescendant");
  if (!SUPPORTS_ANCHOR) {
    pop.style.width = `${$("#search-form").getBoundingClientRect().width}px`;
    positionPopover(pop, $("#search-form"), false);
  }
}

function moveSuggest(delta) {
  if (!popRows.length) return;
  popIndex = (popIndex + delta + popRows.length) % popRows.length;
  popRows.forEach((r, i) => {
    const active = i === popIndex;
    r.el.classList.toggle("active", active);
    r.el.setAttribute("aria-selected", String(active));
  });
  qInput.setAttribute("aria-activedescendant", popRows[popIndex].el.id);
  popRows[popIndex].el.scrollIntoView({ block: "nearest" });
}

async function loadPage(reset = false) {
  const v = app.view;
  if (!v || v.loading || (!reset && !v.hasMore)) return;
  const seq = ++pageSeq;
  if (pageCtrl) pageCtrl.abort();
  const ctrl = new AbortController();
  pageCtrl = ctrl;
  v.loading = true;
  if (reset) {
    $("#grid").classList.add("stale"); // 旧结果先变淡，新结果到了再替换，避免闪白
    setLoadingBar(true);
  }
  updateToolbar();
  setSentinel();
  try {
    const params = { offset: v.results.length, limit: PAGE, kind: v.kind };
    if (v.time) Object.assign(params, { start: v.time.start, end: v.time.end });
    if (v.mode === "dups") params.cat = v.cat;
    let data;
    try {
      data = await getJSON(v.path, params, ctrl.signal);
    } catch (e) {
      // 以图搜图的查询编号过期了（后台服务重启过，或之后又搜了很多张图）：重新上传同一张图再查
      if (e.code !== "query_expired" || !v.source) throw e;
      v.image = await postImage(v.source, ctrl.signal);
      v.path = `/api/image-search/${v.image.qid}`;
      data = await getJSON(v.path, params, ctrl.signal);
    }
    if (seq !== pageSeq || app.view !== v) return;
    v.results.push(...data.results);
    v.hasMore = data.has_more;
    v.total = data.total ?? v.total;
    v.photos = data.photos ?? v.photos;
    v.tookMs = data.took_ms ?? v.tookMs;
    if (v.mode === "dups") {
      v.scanId ??= data.scan_id; // 锁定第一页的扫描序号，不能用后续页覆盖
      Object.assign(v, { groups: data.groups, extra: data.extra, counts: data.counts });
    }
  } catch (e) {
    if (seq !== pageSeq || app.view !== v || e?.name === "AbortError") return;
    v.hasMore = false;
    v.error = e.message;
    if (v.results.length) toast(t("toast.load_failed", { error: e.message }));
  } finally {
    if (seq === pageSeq) {
      v.loading = false;
      pageCtrl = null;
      if (reset) setLoadingBar(false);
    }
  }
  if (seq !== pageSeq || app.view !== v) return;
  render(reset);
  if (reset) {
    $("#grid").classList.remove("stale");
    window.scrollTo(0, 0);
  }
  maybeLoadMore();
}

function maybeLoadMore() {
  const v = app.view;
  if (v && v.hasMore && !v.loading && $("#sentinel").getBoundingClientRect().top < innerHeight + 1200) loadPage();
}

/* ---------- 渲染 ---------- */

let rendered = 0;
let lastGroup = null;
let tileEls = [];

function monthOf(taken) {
  const m = typeof taken === "string" ? /^(\d{4})-(\d{2})/.exec(taken) : null;
  const month = m ? Number(m[2]) : 0;
  return m && month >= 1 && month <= 12 ? fmtMonth(Number(m[1]), month) : t("grid.unknown_date");
}

const percent = (score) => `${Math.round(score * 100)}%`;

function onThumbError() {
  this.classList.add("broken");
  this.parentElement?.classList.add("thumb-broken");
}

function makeTile(r, i) {
  const mode = app.view?.mode;
  const tile = document.createElement("button");
  tile.type = "button";
  tile.className = "tile";
  tile.dataset.index = i;
  tile.title = r.name;
  const img = document.createElement("img");
  img.loading = "lazy";
  img.decoding = "async";
  img.draggable = false;
  img.alt = r.name;
  img.addEventListener("error", onThumbError, { once: true });
  img.src = thumbUrl(r.id);
  const meta = document.createElement("span");
  meta.className = "meta";
  const date = (r.taken_at || "").slice(0, 10);
  if (mode === "dups") {
    // 比较重复照片时要看清晰度和在哪个文件夹（完全相同的两张文件名往往也一样），一直显示。
    // 放不下时先省略文件夹名，文件名从开头省略：结尾的时间、序号才是区分同组照片的部分
    tile.title = r.path;
    meta.classList.add("always");
    const size = [r.width ? `${r.width}×${r.height}` : "", r.bytes ? formatBytes(r.bytes) : ""].filter(Boolean).join(" · ");
    const folder = r.path.split(/[\\/]/).slice(-2, -1)[0];
    const where = Object.assign(document.createElement("span"), { className: "where" });
    if (folder) where.append(Object.assign(document.createElement("span"), { className: "dir", textContent: `${folder}${r.path.includes("\\") ? "\\" : "/"}` }));
    const file = Object.assign(document.createElement("span"), { className: "file" });
    file.append(Object.assign(document.createElement("bdi"), { textContent: r.name }));
    where.append(file);
    meta.append(Object.assign(document.createElement("span"), { textContent: size }), where);
  } else if ((mode === "similar" || mode === "image") && typeof r.score === "number") {
    // 看起来是同一张（dHash 也吻合）时一直显示；其余的相似度悬停时才显示——同一场景隔天拍的照片相似度也有 0.9 以上
    meta.textContent = r.same ? `${t("grid.same_photo")} · ${percent(r.score)}` : [date, percent(r.score)].filter(Boolean).join(" · ");
    meta.classList.toggle("always", Boolean(r.same));
  } else {
    meta.textContent = date;
  }
  const check = Object.assign(document.createElement("span"), { className: "check", title: t("grid.select") });
  tile.append(img, meta, check);
  const selected = app.selected.has(i);
  tile.classList.toggle("selected", selected);
  tile.setAttribute("aria-pressed", String(selected));
  if (mode === "dups") {
    const role = r.dup?.role;
    if (role === "keep" || role === "identical" || role === "near") {
      tile.append(Object.assign(document.createElement("span"), {
        className: `role ${role}`, textContent: t(`dups.role_${role}`), title: t(`dups.role_${role}_title`),
      }));
    }
    if (r.gone) markGone(tile);
    return tile;
  }
  if (r.count > 1) {
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.title = t("grid.burst_title", { n: r.count });
    badge.append(STACK_SVG.cloneNode(true), String(r.count));
    tile.append(badge);
  }
  const similar = Object.assign(document.createElement("span"), { className: "similar-btn", title: t("grid.find_similar") });
  similar.append(SIMILAR_SVG.cloneNode(true));
  tile.append(similar);
  return tile;
}

function makeSvgIcon(markup) {
  const tpl = document.createElement("template");
  tpl.innerHTML = markup;
  return tpl.content.firstElementChild;
}

const STACK_SVG = makeSvgIcon(
  '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">'
  + '<rect x="2" y="5" width="9" height="9" rx="1.5"/><path d="M5 2.5h7a1.5 1.5 0 0 1 1.5 1.5v7"/></svg>',
);
const SIMILAR_SVG = makeSvgIcon(
  '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true">'
  + '<circle cx="7" cy="7" r="4.5"/><path d="m10.5 10.5 3.5 3.5"/></svg>',
);

/* 重复照片页每组的标题：类别 · 张数 · 日期 · 可腾出的空间，有多余副本时可一键选中 */
function dupHead(r) {
  const h = r.dup.head;
  const box = Object.assign(document.createElement("div"), { className: "group dup-head" });
  const parts = [t("count.photos", { n: h.n })];
  const day = h.taken ? new Date(h.taken.replace(" ", "T")) : null;
  if (day && !Number.isNaN(day.getTime())) parts.push(fmtDay(day));
  if (h.extra) parts.push(t("dups.can_free", { size: formatBytes(h.extra) }));
  box.append(
    Object.assign(document.createElement("span"), { textContent: t(`dups.cat_${h.cat}`), title: t(`dups.cat_${h.cat}_title`) }),
    Object.assign(document.createElement("span"), { className: "dup-meta", textContent: parts.join(" · ") }),
  );
  if (h.extra) {
    const btn = Object.assign(document.createElement("button"), { type: "button", className: "link", textContent: t("dups.select_extras") });
    btn.dataset.group = r.dup.g;
    box.append(btn);
  }
  return box;
}

let selectionSeq = 0; // 读 NAS 原图可能很慢，期间手动更改的选择优先

function clearSuggestedCopies() {
  selectionSeq++;
  for (const [i, r] of app.selected) {
    if (r.suggested) setSelected(i, false);
  }
  updateSelbar();
}

async function selectExtras(g = null) {
  const v = app.view;
  const seq = selectionSeq;
  const groups = g === null ? v.results.filter((r) => r.dup.head).map((r) => r.dup.g) : [g];
  const verified = new Set();
  let valid = true;
  try {
    for (let start = 0; start < groups.length; start += ID_CHUNK) {
      const d = await sendJSON("POST", `/api/duplicates/verify?scan_id=${v.scanId}&cat=${v.cat}`,
        { ids: groups.slice(start, start + ID_CHUNK) });
      if (app.view !== v || selectionSeq !== seq) return;
      if (!d.valid) {
        valid = false;
        break;
      }
      for (const id of d.ids) verified.add(id);
    }
  } catch (e) {
    if (app.view === v) toast(t("toast.load_failed", { error: e.message }));
    return;
  }
  if (!valid) {
    clearSuggestedCopies();
    showRefreshNote();
    toast(t("dups.refresh_first"));
    return;
  }
  // 删除过成员的组先等重扫，原来建议保留的那一份可能已不存在。
  const changed = new Set(v.results.filter((r) => r.gone).map((r) => r.dup.g));
  v.results.forEach((r, i) => {
    if (g !== null && r.dup.g !== g) return;
    setSelected(i, verified.has(r.id) && !changed.has(r.dup.g), true);
  });
  app.lastPick = null;
  updateSelbar();
}

function render(reset) {
  const v = app.view;
  const grid = $("#grid");
  if (reset) {
    grid.replaceChildren();
    rendered = 0;
    lastGroup = null;
    tileEls = [];
  }
  const frag = document.createDocumentFragment();
  for (; rendered < v.results.length; rendered++) {
    const r = v.results[rendered];
    if (v.mode === "recent") {
      const group = monthOf(r.taken_at);
      if (group !== lastGroup) {
        const h = document.createElement("h3");
        h.className = "group";
        const m = typeof r.taken_at === "string" ? /^(\d{4})-(\d{2})/.exec(r.taken_at) : null;
        if (m && monthRange(Number(m[1]), Number(m[2]))) { // 点月份只看这个月（之后搜索也只在这个月里找）
          const b = Object.assign(document.createElement("button"), {
            type: "button", className: "month-link", textContent: group, title: t("grid.month_title", { month: group }),
          });
          b.dataset.month = `${m[1]}-${m[2]}`;
          h.append(b);
        } else {
          h.textContent = group;
        }
        frag.append(h);
        lastGroup = group;
      }
    } else if (v.mode === "dups" && r.dup?.head) {
      frag.append(dupHead(r));
    }
    const tile = makeTile(r, rendered);
    tileEls[rendered] = tile;
    frag.append(tile);
  }
  grid.append(frag);
  grid.querySelector(".message, .welcome")?.remove();
  if (!v.results.length && v.mode === "recent" && v.total === 0 && v.kind === "all" && !v.time) {
    grid.append(welcomeCard());
  } else if (!v.results.length && v.mode === "dups" && !v.error) {
    const box = Object.assign(document.createElement("div"), { className: "welcome" });
    box.append(Object.assign(document.createElement("h2"), { textContent: t("grid.no_dups") }),
      Object.assign(document.createElement("p"), { textContent: t("grid.no_dups_hint") }));
    if (v.time) {
      const clear = Object.assign(document.createElement("button"), { type: "button", className: "btn", textContent: t("toolbar.time_clear") });
      clear.addEventListener("click", () => setTime(null));
      box.append(clear);
    }
    grid.append(box);
  } else if (!v.results.length) {
    if (!v.error && v.time) {
      const box = Object.assign(document.createElement("div"), { className: "message" });
      box.append(Object.assign(document.createElement("p"), { textContent: t("grid.no_results_time", { label: v.time.label }) }));
      const clear = Object.assign(document.createElement("button"), { type: "button", className: "btn", textContent: t("toolbar.time_clear") });
      clear.addEventListener("click", () => setTime(null));
      box.append(clear);
      grid.append(box);
    } else {
      const p = document.createElement("p");
      p.className = "message";
      p.textContent = v.error ? t("grid.error", { error: v.error }) : t("grid.no_results");
      grid.append(p);
    }
  }
  updateToolbar();
  setSentinel();
  if (viewer.open) updateViewerNav();
}

/* 图库还是空的：引导添加照片文件夹；正在建索引时改为显示进度（第一批照片 20 秒左右就会出现） */
function welcomeCard() {
  const box = document.createElement("div");
  box.className = "welcome";
  // 只看编码阶段：启动时的“扫描”任务会一直挂到模型加载完，没有文件夹的新用户也会碰到
  const task = app.status?.task;
  if (task?.stage === "embed") {
    box.dataset.state = "indexing";
    box.append(Object.assign(document.createElement("h2"), { textContent: t("welcome.indexing_title") }),
      Object.assign(document.createElement("p"), { textContent: t("welcome.indexing_text") }),
      Object.assign(document.createElement("p"), { className: "setup-line",
        textContent: t("welcome.indexing_progress", { done: task.done, total: task.total }) }));
    return box;
  }
  if (app.status?.skipped) {
    box.dataset.state = `skipped-${app.status.skipped}`;
    const btn = Object.assign(document.createElement("button"), { type: "button", className: "btn primary", textContent: t("settings.title") });
    btn.addEventListener("click", openSettings);
    box.append(Object.assign(document.createElement("p"), { textContent: t("settings.skipped_hint", { n: app.status.skipped }) }), btn);
    return box;
  }
  box.dataset.state = "empty";
  const h = Object.assign(document.createElement("h2"), { textContent: t("welcome.title") });
  const p = Object.assign(document.createElement("p"), { textContent: t("welcome.text") });
  const btn = Object.assign(document.createElement("button"), { type: "button", className: "btn primary", textContent: t("welcome.add") });
  btn.addEventListener("click", async () => {
    openSettings();
    addDir();
  });
  box.append(h, p, btn);
  if (tauri) box.append(Object.assign(document.createElement("p"), { className: "hint drag-hint", textContent: t("welcome.drag_hint") }));
  return box;
}

/* 后台进度变了：首页的空图库卡片跟着换（开始建索引时不再提示“添加文件夹”），进度文字原地更新 */
function refreshWelcome() {
  const card = $("#grid > .welcome:not(.setup)");
  if (!card || app.view?.mode !== "recent" || app.view.results.length || app.view.time || app.view.kind !== "all") return;
  const fresh = welcomeCard();
  if (card.dataset.state !== fresh.dataset.state) card.replaceWith(fresh);
  else if (fresh.dataset.state === "indexing") card.querySelector(".setup-line").textContent = fresh.querySelector(".setup-line").textContent;
}

function setSentinel() {
  const v = app.view;
  let text = "";
  if (v?.loading) text = v.results.length ? t("grid.loading") : "";
  else if (v && !v.hasMore && v.results.length && v.mode === "recent") text = t("grid.all_shown", { n: v.photos ?? v.results.length }); // 照片数，不是折叠后的格子数
  $("#sentinel").textContent = text;
}

/* 列表上方的说明；以图搜图时前面放查询图片的小图 */
function setSummary(label, detail, thumb) {
  const nodes = [];
  if (thumb) nodes.push(Object.assign(document.createElement("img"), { className: "q-thumb", src: thumb, alt: "" }));
  nodes.push(Object.assign(document.createElement("b"), { textContent: label }), detail ? ` · ${detail}` : "");
  $("#summary").replaceChildren(...nodes);
}

function updateToolbar() {
  const v = app.view;
  $("#back").hidden = !app.stack.length;
  $("#suggest").hidden = !(v && v.mode === "recent") || Boolean(app.pending) || app.status?.count === 0;
  const dups = v?.mode === "dups" && !app.pending;
  $("#dup-bar").hidden = !dups;
  $("#dups-btn").setAttribute("aria-pressed", String(dups || app.pending?.mode === "dups"));
  $("#dups-btn").hidden = app.status?.count === 0; // 图库还是空的
  if (dups) syncDupBar(v);
  if (app.pending) return setSummary(app.pending.label, t("summary.pending"));
  if (!v) return $("#summary").replaceChildren(t("summary.reading"));
  if (v.mode === "recent") {
    setSummary(t(`summary.${v.kind}`), v.photos != null ? t("summary.count", { n: v.photos }) : "");
  } else if (v.error && !v.results.length) {
    setSummary(v.label, t("summary.search_failed"), v.image?.preview);
  } else if (v.mode === "search") {
    setSummary(v.label, v.loading && !v.results.length ? t("summary.searching") : t("summary.by_relevance", { ms: v.tookMs ?? "-" }));
  } else if (v.mode === "dups") {
    const parts = v.groups == null ? [t("summary.dups_loading")] : [t("dups.groups", { n: v.groups }), t("count.photos", { n: v.total })];
    if (v.extra) parts.push(t("dups.can_free", { size: formatBytes(v.extra) }));
    setSummary(v.label, parts.join(" · "));
  } else {
    setSummary(v.label, v.loading && !v.results.length ? t("summary.searching") : t("summary.by_similarity"), v.image?.preview);
  }
}

/* 重复照片页的类别按钮：当前类别高亮，数字是各类的组数（随照片/截图、时间筛选变化） */
function syncDupBar(v) {
  for (const b of $$("#dup-cat button")) {
    b.setAttribute("aria-pressed", String(b.dataset.cat === v.cat));
    const n = v.counts?.[b.dataset.cat];
    b.querySelector(".n").textContent = n == null ? "" : n.toLocaleString(LANG);
  }
  // 一键选中只给“完全相同”：删掉一份不丢任何东西。几乎相同、连拍还是要逐组看
  $("#dup-select-all").hidden = !(v.cat === "identical" && v.counts?.identical > 0);
}

/* 选中全部完全相同的多余副本：先把剩下几页都取回来，再选 */
let selectingIdentical = false;

async function selectAllIdentical() {
  if (selectingIdentical) return;
  const v = app.view;
  if (!v || v.mode !== "dups" || v.cat !== "identical") return;
  const btn = $("#dup-select-all");
  const seq = selectionSeq;
  selectingIdentical = true;
  btn.disabled = true;
  try {
    while (app.view === v && seq === selectionSeq && (v.hasMore || v.loading)) {
      if (v.loading) await sleep(50); // loadPage 遇到正在加载会直接返回，不能空转等
      else await loadPage();
    }
    if (app.view !== v || seq !== selectionSeq || v.error) return;
    await selectExtras();
  } finally {
    selectingIdentical = false;
    btn.disabled = false;
  }
}

function syncKindButtons() {
  for (const b of $$("#kind button")) b.setAttribute("aria-pressed", String(b.dataset.kind === app.kind));
}

/* ---------- 大图预览 ---------- */

const viewer = $("#viewer");
const stage = $("#stage");
const vImg = $("#v-img");
let zoom = null; // 放大状态 {fx, fy, fitW}：点击位置占图片宽高的比例，以及未放大时的显示宽度
let drag = null;
let fullSrc = null; // 当前预览图对应的原分辨率预览 URL（加载完成后记录，供退出放大时替换模糊缩略图）
let imgLoadedFull = false;
let infoCtrl = null;
let groupCtrl = null;
let groupMembers = [];
let preloadTimer = null;

const previewUrl = (r) => `${app.api}/photo/${r.id}`;
const photoAt = (i) => app.view?.results[i];

function schedulePreload(r) {
  clearTimeout(preloadTimer);
  preloadTimer = setTimeout(() => {
    if (!viewer.open || app.shown !== r) return;
    // 停在同一张片刻后再预载前后两张，快速连按方向键时不堵连接队列
    for (const j of [app.current + 1, app.current - 1]) {
      const neighbor = photoAt(j);
      if (neighbor && !neighbor.gone) new Image().src = previewUrl(neighbor);
    }
  }, 200);
}

function formatTime(taken) {
  if (!taken) return t("viewer.unknown");
  const d = new Date(taken.replace(" ", "T"));
  return Number.isNaN(d.getTime()) ? taken : fmtDateTime(d);
}

function formatBytes(n) {
  if (n >= 1073741824) return `${(n / 1073741824).toFixed(2)} GB`;
  if (n >= 1048576) return `${(n / 1048576).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(n / 1024))} KB`;
}

function ensureViewerFocus() {
  if (!viewer.open || ctxMenu.matches(":popover-open")) return;
  const active = document.activeElement;
  const lost = !active || !viewer.contains(active)
    || (active !== viewer && (active.disabled || active.closest("[hidden]")
      || active.getClientRects().length === 0 || getComputedStyle(active).visibility === "hidden"));
  if (lost) viewer.focus({ preventScroll: true });
}

function openViewer(i) {
  const r = photoAt(i);
  if (!r) return;
  app.current = i;
  showPhoto(r);
  renderStrip(r);
  if (!viewer.open) {
    viewer.showModal();
    viewer.focus({ preventScroll: true });
    if (toastEl.matches(":popover-open")) positionToast();
  }
  ensureViewerFocus();
  if (i >= app.view.results.length - 5) loadPage(); // 翻到已加载列表的末尾附近，先取下一页
}

/* 在预览里显示一张照片：列表中的当前项，或它所在连拍组里的另一张 */
function showPhoto(r) {
  clearTimeout(preloadTimer);
  app.shown = r;
  fullSrc = null;
  imgLoadedFull = false;
  setZoom(null);
  $("#v-note").hidden = true;
  vImg.src = thumbUrl(r.id); // 先放缩略图，预览图到了再替换
  vImg.alt = r.name;
  const full = new Image();
  full.onload = () => {
    if (app.shown !== r) return;
    fullSrc = full.src;
    if (!zoom) {
      vImg.src = full.src;
      imgLoadedFull = true;
    }
    schedulePreload(r);
  };
  full.onerror = () => {
    if (app.shown === r) showNote(t("viewer.original_missing"));
  };
  full.src = previewUrl(r);
  fillInfo(r);
}

function renderStrip(r) {
  if (groupCtrl) {
    groupCtrl.abort();
    groupCtrl = null;
  }
  groupMembers = [];
  const show = r.count > 1 && app.view.mode !== "dups"; // 重复照片页里整组已经平铺在列表中
  $("#v-group").hidden = !show;
  $("#v-strip").replaceChildren();
  syncBurstBadge(r);
  ensureViewerFocus();
  if (!show) return;
  $("#v-group-label").textContent = t("viewer.burst_label", { n: r.count });
  const i = app.current;
  const ctrl = new AbortController();
  groupCtrl = ctrl;
  getJSON(`/api/group/${r.id}`, {}, ctrl.signal)
    .then((d) => {
      if (app.current !== i) return;
      groupMembers = d.results;
      $("#v-strip").replaceChildren(...d.results.map((m) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "strip-item";
        b.title = m.name;
        b.dataset.id = m.id;
        const img = document.createElement("img");
        img.alt = m.name;
        img.addEventListener("error", onThumbError, { once: true });
        img.src = thumbUrl(m.id);
        b.append(img);
        b.addEventListener("click", () => {
          showPhoto(m);
          markStrip();
        });
        return b;
      }));
      markStrip();
      ensureViewerFocus();
    })
    .catch(() => {});
}

function syncBurstBadge(r = photoAt(app.current)) {
  const badge = $("#v-burst");
  const show = Boolean(r && r.count > 1 && app.view?.mode !== "dups");
  badge.hidden = !show;
  if (!show) return;
  const total = groupMembers.length || r.count;
  const idx = groupMembers.findIndex((m) => m.id === app.shown?.id);
  const pos = idx >= 0 ? idx + 1 : 1;
  const label = t("viewer.burst_label", { n: total });
  badge.title = label;
  badge.setAttribute("aria-label", `${label} (${pos} / ${total})`);
  badge.replaceChildren(STACK_SVG.cloneNode(true), `${pos} / ${total}`);
}

function markStrip() {
  for (const b of $$("#v-strip .strip-item")) b.classList.toggle("active", Number(b.dataset.id) === app.shown?.id);
  syncBurstBadge();
}

function updateViewerNav() {
  const v = app.view;
  const i = app.current;
  if (!v || i < 0) return;
  const total = v.total ?? `${v.results.length}${v.hasMore ? "+" : ""}`;
  $("#v-counter").textContent = `${i + 1} / ${total}`;
  $("#v-prev").disabled = i <= 0;
  $("#v-next").disabled = i >= v.results.length - 1;
  ensureViewerFocus();
}

function syncViewerSelect() {
  const btn = $("#v-select");
  const r = photoAt(app.current);
  // 查看连拍组内非封面成员时，列表项仍是封面图，隐藏勾选按钮以免误选封面图
  if (!r || r.gone || app.shown?.id !== r.id) {
    btn.hidden = true;
    ensureViewerFocus();
    return;
  }
  btn.hidden = false;
  const on = app.selected.has(app.current);
  btn.classList.toggle("on", on);
  btn.setAttribute("aria-pressed", String(on));
  btn.title = on ? t("viewer.deselect_title") : t("viewer.select_title");
  btn.setAttribute("aria-label", on ? t("viewer.deselect") : t("viewer.select"));
  ensureViewerFocus();
}

function toggleViewerSelect() {
  const r = photoAt(app.current);
  if (!r || r.gone || app.shown?.id !== r.id) return;
  toggleSelect(app.current);
  syncViewerSelect();
}

function fillInfo(r) {
  const v = app.view;
  updateViewerNav();
  syncViewerSelect();
  $("#v-name").textContent = r.name;
  $("#v-time").textContent = formatTime(r.taken_at);
  $("#v-day").hidden = !r.taken_at;
  const pixels = r.width * r.height;
  $("#v-size").textContent = pixels
    ? t("viewer.dimensions_value", { w: r.width, h: r.height, mp: (pixels / 1e6).toFixed(1), wan: Math.round(pixels / 1e4) })
    : t("viewer.unknown");
  $("#v-bytes").textContent = r.bytes ? formatBytes(r.bytes) : "…";
  $("#v-camera").textContent = "…";
  // 文本搜索的排序分扣过基线，数值本身对用户没有意义，只在找相似、以图搜图时显示相似度
  const hasScore = (v.mode === "similar" || v.mode === "image") && typeof r.score === "number";
  $("#v-score-label").hidden = $("#v-score").hidden = !hasScore;
  if (hasScore) $("#v-score").textContent = r.same ? `${percent(r.score)} · ${t("grid.same_photo")}` : percent(r.score);
  // 重复照片页里逐张比较时，说明这张是建议保留的、完全相同的，还是几乎相同的
  const role = v.mode === "dups" && r.dup?.role !== "similar" ? r.dup?.role : null;
  $("#v-role-label").hidden = $("#v-role").hidden = !role;
  if (role) $("#v-role").textContent = t(`viewer.dup_${role}`);
  $("#v-path").textContent = r.path;
  if (infoCtrl) infoCtrl.abort();
  const ctrl = new AbortController();
  infoCtrl = ctrl;
  getJSON(`/api/info/${r.id}`, {}, ctrl.signal)
    .then((d) => {
      if (app.shown !== r) return;
      $("#v-bytes").textContent = d.bytes ? formatBytes(d.bytes) : t("viewer.unknown");
      $("#v-camera").textContent = d.camera || t("viewer.unknown");
    })
    .catch((e) => {
      if (e?.name === "AbortError" || app.shown !== r) return;
      $("#v-bytes").textContent = r.bytes ? formatBytes(r.bytes) : t("viewer.unknown");
      $("#v-camera").textContent = t("viewer.unknown");
    });
}

function showNote(text) {
  $("#v-note").textContent = text;
  $("#v-note").hidden = false;
}

function step(delta) {
  if (zoom) return;
  const i = app.current + delta;
  if (!photoAt(i)) return;
  openViewer(i);
  if (slideTimer) setPlaying(true); // 手动翻页后重新计时，免得马上又跳下一张
}

/* 缩略图大小：小 / 中 / 大，记在本机 */
const GRID_SIZES = [{ key: "size.small", min: 130 }, { key: "size.medium", min: 180 }, { key: "size.large", min: 260 }];

function setGridSize(i) {
  app.gridSize = Math.max(0, Math.min(GRID_SIZES.length - 1, i));
  document.documentElement.style.setProperty("--tile-min", `${GRID_SIZES[app.gridSize].min}px`);
  $("#size-btn").title = t("toolbar.size_title", { size: t(GRID_SIZES[app.gridSize].key) });
  savePrefs({ gridSize: app.gridSize });
  maybeLoadMore();
}

/* 计算 object-fit: contain 下图片的实际绘制区域以及坐标 (x, y) 是否落在画面内 */
function imagePoint(box, nw, nh, x, y) {
  if (!nw || !nh || !box.width || !box.height) return null;
  const scale = Math.min(box.width / nw, box.height / nh);
  const w = nw * scale;
  const h = nh * scale;
  const left = box.left + (box.width - w) / 2;
  const top = box.top + (box.height - h) / 2;
  const inside = x >= left && x <= left + w && y >= top && y <= top + h;
  return {
    inside,
    fitW: w,
    fx: Math.min(1, Math.max(0, (x - left) / w)),
    fy: Math.min(1, Math.max(0, (y - top) / h)),
  };
}

function setZoom(z) {
  zoom = z;
  drag = null;
  stage.classList.remove("dragging");
  stage.classList.toggle("zoomed", Boolean(z));
  vImg.style.cursor = "";
  if (!z) {
    vImg.style.width = "";
    vImg.style.height = "";
    if (!imgLoadedFull && fullSrc && app.shown) {
      vImg.src = fullSrc;
      imgLoadedFull = true;
    }
    ensureViewerFocus();
    return;
  }
  const r = app.shown;
  if (!r || !vImg.naturalWidth || !vImg.naturalHeight) return setZoom(null);
  ensureViewerFocus();
  const center = () => {
    if (zoom !== z || app.shown !== r) return;
    const nw = vImg.naturalWidth;
    const nh = vImg.naturalHeight;
    if (!nw || !nh) return;
    // 放大到原图像素；若原图本身小于未放大显示尺寸（或原图到达前仍是缩略图），至少放大到未放大尺寸的 1.5 倍，免得反缩小
    const scale = Math.max(1, z.fitW ? (z.fitW * 1.5) / nw : 1);
    const w = Math.round(nw * scale);
    const h = Math.round(nh * scale);
    vImg.style.width = `${w}px`;
    vImg.style.height = `${h}px`;
    stage.scrollLeft = Math.max(0, z.fx * w - stage.clientWidth / 2);
    stage.scrollTop = Math.max(0, z.fy * h - stage.clientHeight / 2);
  };
  center();
  // 放大时换成原始分辨率（最长边不超过 8192）
  const big = new Image();
  big.onload = () => {
    if (app.shown !== r) return;
    if (zoom !== z) {
      if (!imgLoadedFull) {
        fullSrc = big.src;
        vImg.src = big.src;
        imgLoadedFull = true;
      }
      return;
    }
    vImg.src = big.src;
    imgLoadedFull = true;
    vImg.decode().then(center).catch(center);
  };
  big.onerror = () => {
    if (zoom === z && app.shown === r) {
      setZoom(null);
      showNote(t("viewer.original_missing"));
    }
  };
  big.src = `${previewUrl(r)}?max_side=8192`;
}

/* 以 (x, y) 处为中心放大到原图像素 */
function zoomAt(x, y) {
  const hit = imagePoint(vImg.getBoundingClientRect(), vImg.naturalWidth, vImg.naturalHeight, x, y);
  if (hit) setZoom({ fx: hit.fx, fy: hit.fy, fitW: hit.fitW });
}

function onScrollbar(el, e) {
  const rect = el.getBoundingClientRect();
  if (!rect.width || !rect.height) return false;
  return e.clientX >= rect.left + el.clientLeft + el.clientWidth || e.clientY >= rect.top + el.clientTop + el.clientHeight;
}

vImg.addEventListener("pointermove", (e) => {
  if (zoom) return;
  const hit = imagePoint(vImg.getBoundingClientRect(), vImg.naturalWidth, vImg.naturalHeight, e.clientX, e.clientY);
  vImg.style.cursor = hit?.inside ? "zoom-in" : "default";
});
vImg.addEventListener("click", (e) => {
  if (zoom || drag?.moved) return;
  e.stopPropagation();
  const hit = imagePoint(vImg.getBoundingClientRect(), vImg.naturalWidth, vImg.naturalHeight, e.clientX, e.clientY);
  if (!hit) return;
  if (!hit.inside) viewer.close(); // 点图片实际绘制区外的黑边关闭预览
  else setZoom({ fx: hit.fx, fy: hit.fy, fitW: hit.fitW });
});

stage.addEventListener("pointerdown", (e) => {
  if (!zoom || e.button !== 0 || onScrollbar(stage, e)) return;
  drag = { x: e.clientX, y: e.clientY, left: stage.scrollLeft, top: stage.scrollTop, moved: false };
  stage.setPointerCapture(e.pointerId);
  stage.classList.add("dragging");
});
stage.addEventListener("pointermove", (e) => {
  if (!drag) return;
  const dx = e.clientX - drag.x;
  const dy = e.clientY - drag.y;
  if (Math.abs(dx) + Math.abs(dy) > 3) drag.moved = true;
  stage.scrollLeft = drag.left - dx;
  stage.scrollTop = drag.top - dy;
});
stage.addEventListener("pointerup", (e) => {
  if (stage.hasPointerCapture?.(e.pointerId)) stage.releasePointerCapture(e.pointerId);
  stage.classList.remove("dragging");
  const ended = drag;
  setTimeout(() => {
    if (drag === ended) drag = null; // 让紧随其后的 click 还能判断是否拖动过，不误清下一次拖拽
  });
});
stage.addEventListener("pointercancel", () => {
  stage.classList.remove("dragging");
  drag = null;
});
stage.addEventListener("click", (e) => {
  if (drag?.moved) return;
  if (zoom) {
    if ((e.target === stage || e.target === vImg) && !onScrollbar(stage, e)) setZoom(null);
    return;
  }
  if (e.target === stage) viewer.close(); // 点图片外的空白处关闭
});

/* 幻灯片：每 3 秒下一张，到已加载列表末尾时先取下一页，真正到底就停 */
let slideTimer = null;

function setPlaying(on) {
  clearInterval(slideTimer);
  slideTimer = on ? setInterval(nextSlide, 3000) : null;
  $("#v-play").textContent = on ? "❚❚" : "▶";
  $("#v-play").title = t(on ? "viewer.pause_title" : "viewer.play_title");
  $("#v-play").classList.toggle("on", on);
}

function nextSlide() {
  if (zoom) return;
  if (photoAt(app.current + 1)) openViewer(app.current + 1);
  else if (!app.view.hasMore) setPlaying(false);
  else loadPage();
}

/* 全屏：Tauri 里让整个窗口全屏；浏览器调试时用网页全屏 */
let fullscreen = false;

async function setFullscreen(on) {
  if (on === fullscreen) return;
  try {
    if (tauri) await tauri.window.getCurrentWindow().setFullscreen(on);
    else if (on) await document.documentElement.requestFullscreen();
    else if (document.fullscreenElement) await document.exitFullscreen();
    fullscreen = on;
  } catch (e) {
    toast(t("viewer.fullscreen_failed", { error: e }));
  }
  $("#v-full").classList.toggle("on", fullscreen);
  $("#v-full").title = t(fullscreen ? "viewer.exit_full_title" : "viewer.full_title");
}

function toggleInfo() {
  const bare = !viewer.classList.contains("bare");
  viewer.classList.toggle("bare", bare);
  $("#v-info").classList.toggle("on", !bare);
  savePrefs({ bareViewer: bare });
  ensureViewerFocus();
}

viewer.addEventListener("keydown", (e) => {
  if (e.target.closest("button") && e.key === " ") return; // 焦点在按钮上时空格是点按钮
  const key = e.key.toLowerCase();
  const noMod = !e.ctrlKey && !e.metaKey && !e.altKey;
  if (e.key === "ArrowLeft" && noMod) step(-1);
  else if (e.key === "ArrowRight" && noMod) step(1);
  else if (e.key === " " && noMod) {
    e.preventDefault();
    setPlaying(!slideTimer);
  } else if (key === "f" && noMod) setFullscreen(!fullscreen);
  else if (key === "i" && noMod) toggleInfo();
  else if (key === "x" && noMod) toggleViewerSelect();
  else if (key === "s" && noMod) findSimilar(app.shown);
  else if (key === "d" && noMod) showDay(app.shown);
  else if ((e.ctrlKey || e.metaKey) && !e.altKey && key === "c" && !getSelection().toString()) { // 选中了路径文字时照常复制文字
    e.preventDefault();
    copyImage();
  }
});
viewer.addEventListener("cancel", (e) => {
  // Esc 依次：退出放大 → 退出全屏 → 关闭预览
  if (zoom) {
    e.preventDefault();
    setZoom(null);
  } else if (fullscreen) {
    e.preventDefault();
    setFullscreen(false);
  }
});
viewer.addEventListener("close", () => {
  clearTimeout(preloadTimer);
  if (infoCtrl) {
    infoCtrl.abort();
    infoCtrl = null;
  }
  if (groupCtrl) {
    groupCtrl.abort();
    groupCtrl = null;
  }
  groupMembers = [];
  $("#v-burst").hidden = true;
  setZoom(null);
  setPlaying(false);
  setFullscreen(false);
  if (toastEl.matches(":popover-open")) positionToast();
  // 回到列表时停在最后看的那张：在预览里往后翻了很多张，不用再回头找
  const tile = tileAt(app.current);
  if (tile) {
    tile.scrollIntoView({ block: "nearest" });
    tile.focus({ preventScroll: true });
  }
});
$("#v-select").addEventListener("click", toggleViewerSelect);
$("#v-play").addEventListener("click", () => setPlaying(!slideTimer));
$("#v-full").addEventListener("click", () => setFullscreen(!fullscreen));
$("#v-info").addEventListener("click", toggleInfo);
$("#v-burst").addEventListener("click", toggleInfo);

/* ---------- 操作 ---------- */

const toastEl = $("#toast");
let toastTimer = null;
let toastDeadline = 0;
let toastRemaining = 0;
let toastSticky = false;
let toastPaused = false;

function positionToast() {
  // 多选栏或底部错误横幅出现时把提示抬到它们上方，免得遮挡按钮（按实际高度算，兼容窄窗折行）
  const blockers = [];
  const selbar = $("#selbar");
  if (!selbar.hidden && !viewer.open) blockers.push(selbar);
  const banner = $("#banner");
  if (banner.matches(":popover-open")) blockers.push(banner);
  if (!blockers.length) {
    toastEl.style.bottom = "";
    return;
  }
  const top = Math.min(...blockers.map((b) => b.getBoundingClientRect().top));
  toastEl.style.bottom = `${Math.max(24, Math.round(innerHeight - top + 10))}px`;
}

function scheduleToast(ms) {
  clearTimeout(toastTimer);
  toastTimer = null;
  if (toastSticky || ms <= 0) return;
  toastDeadline = Date.now() + ms;
  toastTimer = setTimeout(() => {
    toastTimer = null;
    toastRemaining = 0;
    if (toastEl.matches(":popover-open")) toastEl.hidePopover();
  }, ms);
}

function pauseToast() {
  if (toastSticky || toastPaused || !toastTimer) return;
  toastPaused = true;
  toastRemaining = Math.max(800, toastDeadline - Date.now());
  clearTimeout(toastTimer);
  toastTimer = null;
}

function resumeToast() {
  if (toastSticky || !toastPaused) return;
  if (!toastEl.matches(":popover-open")) {
    toastPaused = false;
    return;
  }
  if (toastEl.matches(":hover") || toastEl.contains(document.activeElement)) return;
  toastPaused = false;
  scheduleToast(toastRemaining);
}

/* 底部提示：可带一个操作按钮；sticky 时不自动消失（等下一条提示替换），悬停或聚焦按钮时暂停自动隐藏 */
function toast(text, { action, onAction, sticky } = {}) {
  imageToastShown = false;
  toastEl.replaceChildren(text);
  if (action) {
    const b = Object.assign(document.createElement("button"), { type: "button", className: "toast-action", textContent: action });
    b.addEventListener("click", () => {
      hideToast();
      onAction();
    });
    toastEl.append(b);
  }
  if (toastEl.matches(":popover-open")) toastEl.hidePopover();
  positionToast();
  toastEl.showPopover(); // 放在顶层，预览打开时也能看到
  clearTimeout(toastTimer);
  toastTimer = null;
  toastSticky = Boolean(sticky);
  toastPaused = false;
  const ms = action ? 6000 : 2600;
  toastRemaining = toastSticky ? 0 : ms;
  if (!toastSticky) {
    if (toastEl.matches(":hover")) toastPaused = true;
    else scheduleToast(ms);
  }
}

function hideToast() {
  clearTimeout(toastTimer);
  toastTimer = null;
  toastSticky = false;
  toastPaused = false;
  toastRemaining = 0;
  if (toastEl.matches(":popover-open")) toastEl.hidePopover();
}

toastEl.addEventListener("pointerenter", pauseToast);
toastEl.addEventListener("pointerleave", resumeToast);
toastEl.addEventListener("focusin", pauseToast);
toastEl.addEventListener("focusout", (e) => {
  if (e.relatedTarget && toastEl.contains(e.relatedTarget)) return;
  queueMicrotask(resumeToast);
});
toastEl.addEventListener("toggle", (e) => {
  if (e.newState === "closed" && !toastEl.matches(":popover-open")) {
    clearTimeout(toastTimer);
    toastTimer = null;
    toastPaused = false;
    toastRemaining = 0;
  }
});

async function copyImage(r = app.shown) {
  try {
    // 把 Promise 交给 ClipboardItem，下载期间不会丢掉“用户点击”的授权
    const blob = fetch(`${previewUrl(r)}?fmt=png`).then((res) => {
      if (!res.ok) throw new Error(t("err.original_unavailable"));
      return res.blob();
    });
    await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
    toast(t("toast.image_copied"));
  } catch (e) {
    toast(t("toast.copy_failed", { error: e.message || e }));
  }
}

async function copyPath(r = app.shown) {
  try {
    await navigator.clipboard.writeText(r.path);
    toast(t("toast.path_copied"));
  } catch (e) {
    toast(t("toast.copy_failed", { error: e.message || e }));
  }
}

async function opener(command, args) {
  if (app.view?.mode === "dups") checkGoneOnReturn = true; // 用户可能会去资源管理器里删掉照片
  try {
    await tauri.core.invoke(`plugin:opener|${command}`, args);
  } catch (e) {
    toast(t("toast.action_failed", { error: e }));
  }
}

/* 整理重复照片时，用户在资源管理器里删完照片回到窗口：标出列表里已删除的，再重新扫描让索引跟上 */
let checkGoneOnReturn = false;
const ID_CHUNK = 2500; // 后端 IdList 上限 5000，分片提交避免超限 422

async function markDeleted() {
  const v = app.view;
  if (!checkGoneOnReturn || v?.mode !== "dups") return;
  checkGoneOnReturn = false;
  const ids = v.results.filter((r) => !r.gone).map((r) => r.id);
  if (!ids.length) return;
  const missing = [];
  try {
    for (let offset = 0; offset < ids.length; offset += ID_CHUNK) {
      const d = await sendJSON("POST", "/api/missing", { ids: ids.slice(offset, offset + ID_CHUNK) });
      if (app.view !== v) return;
      missing.push(...d.missing);
    }
  } catch {
    return;
  }
  if (app.view !== v || !missing.length) return;
  const gone = new Set(missing);
  const changed = new Set(v.results.filter((r) => gone.has(r.id)).map((r) => r.dup.g));
  v.results.forEach((r, i) => {
    if (changed.has(r.dup.g)) setSelected(i, false);
    if (!gone.has(r.id)) return;
    r.gone = true;
    const tile = tileAt(i);
    if (tile) markGone(tile);
  });
  updateSelbar();
  toast(t("dups.removed", { n: gone.size }));
  sendJSON("POST", "/api/rescan").then(() => startPolling(3000)).catch(() => {});
}

function markGone(tile) {
  tile.classList.add("gone");
  tile.querySelector(".role")?.remove();
  tile.append(Object.assign(document.createElement("span"), { className: "role gone", textContent: t("dups.deleted") }));
}

/* ---------- 右键菜单 ---------- */

const ctxMenu = $("#ctx-menu");
let ctxReturnFocus = null;

/* 在 (x, y) 弹出菜单；items 里的 null 是分隔线，returnFocus 用于关闭后还原焦点 */
function showMenu(x, y, items, returnFocus = null) {
  ctxReturnFocus = returnFocus;
  ctxMenu.replaceChildren(...items.map((it) => {
    if (!it) return Object.assign(document.createElement("div"), { className: "sep" });
    const b = Object.assign(document.createElement("button"), { type: "button", className: "item", textContent: it.label });
    b.setAttribute("role", "menuitem");
    b.addEventListener("click", () => {
      const target = ctxReturnFocus;
      ctxReturnFocus = null;
      ctxMenu.hidePopover();
      if (target?.isConnected) target.focus({ preventScroll: true });
      it.run();
    });
    return b;
  }));
  ctxMenu.style.left = ctxMenu.style.top = "0px";
  if (!ctxMenu.matches(":popover-open")) ctxMenu.showPopover();
  // 靠近窗口右边、下边时往回挪，整个菜单留在窗口里
  ctxMenu.style.left = `${Math.max(4, Math.min(x, innerWidth - ctxMenu.offsetWidth - 4))}px`;
  ctxMenu.style.top = `${Math.max(4, Math.min(y, innerHeight - ctxMenu.offsetHeight - 4))}px`;
  ctxMenu.querySelector("button")?.focus();
}

function hideMenu() {
  if (ctxMenu.matches(":popover-open")) ctxMenu.hidePopover();
}

ctxMenu.addEventListener("toggle", (e) => {
  if (e.newState !== "closed") return;
  const target = ctxReturnFocus;
  ctxReturnFocus = null;
  if (!target?.isConnected) return;
  const active = document.activeElement;
  if (!active || active === document.body || active === viewer || ctxMenu.contains(active)) {
    target.focus({ preventScroll: true });
  }
});

/* 一张照片的菜单：i 是列表里的序号（在预览里右键时没有） */
function photoMenu(r, i) {
  if (r.gone) return [{ label: t("viewer.copy_path"), run: () => copyPath(r) }]; // 原图已经删掉了
  const items = [];
  if (i != null) items.push({ label: t("ctx.open"), run: () => openViewer(i) });
  items.push({ label: t("viewer.find_similar"), run: () => findSimilar(r) });
  if (r.taken_at) items.push({ label: t("viewer.show_day"), run: () => showDay(r) });
  if (i != null) items.push({ label: t(app.selected.has(i) ? "ctx.deselect" : "ctx.select"), run: () => toggleSelect(i) });
  items.push(null, { label: t("viewer.copy_image"), run: () => copyImage(r) }, { label: t("viewer.copy_path"), run: () => copyPath(r) });
  if (tauri) {
    items.push({ label: t("viewer.reveal"), run: () => opener("reveal_item_in_dir", { paths: [r.path] }) },
      { label: t("viewer.open"), run: () => opener("open_path", { path: r.path }) });
  }
  return items;
}

/* ---------- 多选与导出 ---------- */

function tileAt(i) {
  return tileEls[i] || null;
}

function updateSelbar() {
  const n = app.selected.size;
  $("#selbar").hidden = n === 0;
  $("#grid").classList.toggle("selecting", n > 0);
  document.body.classList.toggle("selecting", n > 0);
  $("#sel-count").textContent = t("sel.count", { n });
  if (viewer.open) syncViewerSelect();
  if (toastEl.matches(":popover-open")) positionToast();
}

function setSelected(i, on, suggested = false) {
  const r = photoAt(i);
  if (!r || (on && r.gone)) return; // 已经删掉的不能再选
  if (r.dup) r.suggested = on && suggested;
  if (on) app.selected.set(i, r);
  else app.selected.delete(i);
  const tile = tileAt(i);
  if (tile) {
    tile.classList.toggle("selected", on);
    tile.setAttribute("aria-pressed", String(on));
  }
}

function toggleSelect(i) {
  selectionSeq++;
  setSelected(i, !app.selected.has(i));
  app.lastPick = i;
  updateSelbar();
}

function selectRange(a, b) {
  selectionSeq++;
  for (let i = Math.min(a, b); i <= Math.max(a, b); i++) setSelected(i, true);
  app.lastPick = b;
  updateSelbar();
}

function selectAllLoaded() {
  selectionSeq++;
  app.view?.results.forEach((_, i) => setSelected(i, true));
  updateSelbar();
}

function clearSelection() {
  selectionSeq++;
  for (const i of app.selected.keys()) {
    const tile = tileAt(i);
    if (tile) {
      tile.classList.remove("selected");
      tile.setAttribute("aria-pressed", "false");
    }
  }
  app.selected.clear();
  app.lastPick = null;
  updateSelbar();
}

async function copySelectedPaths() {
  const paths = [...app.selected.values()].map((r) => r.path);
  try {
    await navigator.clipboard.writeText(paths.join("\r\n"));
    toast(t("sel.paths_copied", { n: paths.length }));
  } catch (e) {
    toast(t("toast.copy_failed", { error: e.message || e }));
  }
}

/* 在资源管理器里选中这些照片（每个文件夹开一个窗口），删不删由用户自己决定；本程序从不删除照片 */
async function revealSelected() {
  const paths = [...app.selected.values()].map((r) => r.path);
  const folders = new Set(paths.map((p) => p.slice(0, Math.max(p.lastIndexOf("\\"), p.lastIndexOf("/"))).toLowerCase()));
  if (folders.size > 3) {
    const ok = await tauri.dialog.ask(t("sel.reveal_many", { n: folders.size }), {
      title: t("sel.reveal"), kind: "info", okLabel: t("sel.reveal"), cancelLabel: t("common.cancel"),
    });
    if (!ok) return;
  }
  opener("reveal_item_in_dir", { paths });
}

let exporting = false;
const EXPORT_CHUNK = 2500; // 后端 ExportRequest.ids 上限 5000，分片提交避免超限 422

async function exportSelected() {
  if (exporting) return;
  const v = app.view;
  const items = [...app.selected.values()];
  if (!v || !items.length) return;
  const selIds = items.map((r) => r.id);
  const selSet = new Set(selIds);
  const btn = $("#sel-export");
  exporting = true;
  btn.disabled = true;
  try {
    const dest = tauri?.dialog
      ? await tauri.dialog.open({ directory: true, title: t("export.choose") })
      : prompt(t("export.prompt"));
    if (!dest) return;
    // 重复照片页里每张都是单独列出来挑的，不再问要不要整组导出
    const groups = v.mode === "dups" ? 0 : items.filter((r) => r.count > 1).length;
    let includeGroups = false;
    if (groups) {
      const question = t("export.groups_question", { n: groups });
      includeGroups = tauri?.dialog
        ? await tauri.dialog.ask(question, {
          title: t("export.dialog_title"), kind: "info", okLabel: t("export.whole_groups"), cancelLabel: t("export.shown_only"),
        })
        : confirm(`${question}\n${t("export.confirm_hint")}`);
    }
    toast(t("export.running"), { sticky: true });
    let copied = 0;
    let skipped = 0;
    const failed = [];
    let outDest = dest;
    for (let offset = 0; offset < selIds.length; offset += EXPORT_CHUNK) {
      const d = await sendJSON("POST", "/api/export", {
        ids: selIds.slice(offset, offset + EXPORT_CHUNK),
        dest,
        include_groups: includeGroups,
      });
      copied += d.copied || 0;
      skipped += d.skipped || 0;
      if (Array.isArray(d.failed)) failed.push(...d.failed);
      if (d.dest) outDest = d.dest;
    }
    const parts = [t("export.done", { n: copied })];
    if (skipped) parts.push(t("export.skipped", { n: skipped }));
    if (failed.length) parts.push(t("export.failed_count", { n: failed.length }));
    const open = { action: t("export.open_folder"), onAction: () => opener("open_path", { path: outDest }) };
    toast(parts.join(t("export.sep")), tauri ? open : {});
    if (app.view === v && app.selected.size === selSet.size && [...app.selected.values()].every((r) => selSet.has(r.id))) {
      clearSelection();
    }
  } catch (e) {
    toast(t("export.failed", { error: e.message }));
  } finally {
    exporting = false;
    btn.disabled = false;
  }
}

/* 方向键在照片间移动焦点：左右 O(1) 取邻项，上下只扫描前后有限窗口，月份标题打断行列也不受影响 */
function moveFocus(tile, key) {
  const i = Number(tile.dataset.index);
  if (key === "ArrowRight" || key === "ArrowLeft") {
    const best = tileEls[i + (key === "ArrowRight" ? 1 : -1)];
    if (best) {
      best.focus();
      best.scrollIntoView({ block: "nearest" });
    }
    return;
  }
  const box = tile.getBoundingClientRect();
  const cx = box.left + box.width / 2;
  const dir = key === "ArrowDown" ? 1 : -1;
  const limit = dir > 0 ? Math.min(tileEls.length - 1, i + 60) : Math.max(0, i - 60);
  let best = null;
  let bestScore = Infinity;
  let bestDistY = Infinity;
  for (let j = i + dir; dir > 0 ? j <= limit : j >= limit; j += dir) {
    const other = tileEls[j];
    if (!other) continue;
    const b = other.getBoundingClientRect();
    const dy = b.top - box.top;
    if (dir > 0 ? dy <= 2 : dy >= -2) continue;
    const distY = Math.abs(dy);
    if (best && distY > bestDistY + 2) break; // 已经越过目标行，后面的只会更远
    const score = distY * 10 + Math.abs(b.left + b.width / 2 - cx);
    if (score < bestScore) {
      bestScore = score;
      bestDistY = distY;
      best = other;
    }
  }
  if (best) {
    best.focus();
    best.scrollIntoView({ block: "nearest" });
  }
}

/* ---------- 图库设置 ---------- */

const settings = $("#settings");
const help = $("#help");
let library = null;

function closeOnBackdrop(dialog) {
  let downOutside = false;
  const isOutside = (e) => {
    if (e.target !== dialog) return false;
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  dialog.addEventListener("pointerdown", (e) => {
    downOutside = isOutside(e);
  });
  dialog.addEventListener("click", (e) => {
    if (downOutside && isOutside(e)) dialog.close();
    downOutside = false;
  });
}

async function sendJSON(method, path, body) {
  let res;
  try {
    res = await fetch(app.api + path, {
      method,
      headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new Error(t("err.unreachable"));
  }
  return readJSON(res);
}

function openSettings() {
  if (!settings.open) settings.showModal();
  renderLibrary();
  tauri?.app.getVersion().then((version) => {
    $("#about").textContent = t("settings.about_version", { app: t("app.title"), version });
  });
}

/* 设置里的语言选择：存进偏好后刷新页面，所有文字按新语言重新生成 */
function setupLanguageSelect() {
  const select = $("#lang-select");
  const saved = loadPrefs().lang;
  const options = [["", t("settings.lang_auto")], ...Object.entries(LOCALES).map(([code, table]) => [code, table._name])];
  select.replaceChildren(...options.map(([value, text]) => Object.assign(document.createElement("option"), { value, textContent: text })));
  select.value = saved && LOCALES[saved] ? saved : "";
  select.addEventListener("change", () => {
    savePrefs({ lang: select.value || null });
    location.reload();
  });
}

/* “打开”：在资源管理器里打开这个文件夹 */
function openFolderLink(path) {
  const b = Object.assign(document.createElement("button"), {
    type: "button", className: "link", textContent: t("settings.open"), title: t("settings.open_title"),
  });
  b.addEventListener("click", () => opener("open_path", { path }));
  return b;
}

function statRow(label, value) {
  const dt = document.createElement("dt");
  dt.textContent = label;
  const dd = document.createElement("dd");
  dd.textContent = value;
  return [dt, dd];
}

async function renderLibrary() {
  if (!app.api) {
    // 首次运行还在准备环境，或后台服务没能启动：还没有图库信息可读
    $("#dir-list").replaceChildren(Object.assign(document.createElement("li"), { className: "hint", textContent: t("settings.wait_backend") }));
    $("#lib-stats").replaceChildren();
    $("#add-dir").disabled = $("#rescan").disabled = true;
    return;
  }
  try {
    library = await getJSON("/api/library");
  } catch (e) {
    $("#dir-list").replaceChildren(Object.assign(document.createElement("li"), { textContent: t("settings.load_failed", { error: e.message }) }));
    return;
  }
  $("#dir-list").replaceChildren(...library.dirs.map((d) => {
    const li = document.createElement("li");
    const path = Object.assign(document.createElement("span"), { className: "dir-path", textContent: d.path });
    const meta = Object.assign(document.createElement("span"), {
      className: d.online ? "dir-meta" : "dir-meta bad",
      textContent: t(d.online ? "settings.folder_photos" : "settings.folder_offline", { n: d.photos }),
    });
    const remove = Object.assign(document.createElement("button"), { type: "button", className: "link danger", textContent: t("settings.remove") });
    remove.addEventListener("click", () => removeDir(d.path));
    li.append(path, meta);
    if (tauri && d.online) li.append(openFolderLink(d.path));
    li.append(remove);
    return li;
  }));
  if (!library.dirs.length) {
    $("#dir-list").append(Object.assign(document.createElement("li"), { className: "hint", textContent: t("settings.no_folders") }));
  }
  const ready = app.status?.phase === "ready";
  const photos = t("count.photos", { n: library.count });
  const shots = t("count.screenshots", { n: library.screenshots });
  const skipped = library.skipped_paths || [];
  const skippedRow = skipped.length ? statRow(t("settings.stat_skipped"), t("settings.skipped_hint", { n: skipped.length })) : [];
  if (skipped.length) {
    const details = document.createElement("details");
    details.append(
      Object.assign(document.createElement("summary"), { textContent: t("settings.skipped_paths") }),
      Object.assign(document.createElement("div"), { className: "skipped-paths", textContent: skipped.join("\n") }),
    );
    skippedRow[1].append(details);
  }
  const groups = statRow(t("settings.stat_groups"), library.groups ? t("settings.stat_groups_value", { n: library.groups }) : t("settings.none"));
  if (library.groups) {
    const review = Object.assign(document.createElement("button"), { type: "button", className: "link", textContent: t("settings.review") });
    review.addEventListener("click", () => {
      settings.close();
      openDups();
    });
    groups[1].append(" · ", review);
  }
  // 索引文件夹里有缩略图和 backend.log，排查问题时要找它
  const index = statRow(t("settings.stat_index"), t("settings.stat_index_value", { dir: library.index_dir, size: formatBytes(library.index_bytes) }));
  if (tauri) index[1].append(" · ", openFolderLink(library.index_dir));
  $("#lib-stats").replaceChildren(
    ...statRow(t("settings.stat_photos"), library.screenshots ? t("settings.stat_photos_value", { photos, shots }) : photos),
    ...skippedRow,
    ...groups,
    ...index,
    ...statRow(t("settings.stat_model"), `${library.model}${library.device ? ` · ${library.device}` : ""}`),
    ...statRow(t("settings.stat_last_scan"), library.last_scan ? formatTime(library.last_scan) : t("settings.never_scanned")),
  );
  $("#rescan").disabled = library.busy || !ready;
  $("#add-dir").disabled = !app.status || app.status.phase === "error"; // 模型还在下载时也能先加文件夹
  $("#rescan-note").textContent = t(library.busy ? "settings.rescan_busy" : ready ? "settings.rescan_hint" : "settings.rescan_wait");
}

async function setDirs(dirs) {
  try {
    const d = await sendJSON("PUT", "/api/library", { photo_dirs: dirs });
    const done = { after_load: "settings.saved_after_load", queued: "settings.saved_queued" }[d.rescan];
    toast(t(done || "settings.saved_started"));
    startPolling(3000);
  } catch (e) {
    toast(t("settings.save_failed", { error: e.message }));
  }
  renderLibrary();
}

async function addDir() {
  // Tauri 里用系统的选择文件夹对话框；浏览器调试时退回输入路径
  const path = tauri?.dialog
    ? await tauri.dialog.open({ directory: true, title: t("settings.choose_folder") })
    : prompt(t("settings.folder_prompt"));
  if (!path) return;
  const current = (library || (await getJSON("/api/library"))).dirs.map((d) => d.path);
  setDirs([...current, path]);
}

async function removeDir(path) {
  const question = t("settings.remove_confirm", { path });
  const ok = tauri?.dialog
    ? await tauri.dialog.ask(question, {
      title: t("settings.remove_title"), kind: "warning", okLabel: t("settings.remove"), cancelLabel: t("common.cancel"),
    })
    : confirm(question);
  if (ok) setDirs(library.dirs.map((d) => d.path).filter((p) => p !== path));
}

async function startRescan() {
  try {
    const d = await sendJSON("POST", "/api/rescan?retry_failed=true");
    toast(t(d.rescan === "queued" ? "settings.rescan_queued" : "settings.rescan_started"));
    startPolling(3000);
  } catch (e) {
    toast(t("settings.rescan_failed", { error: e.message }));
  }
  renderLibrary();
}

/* ---------- 事件绑定与启动 ---------- */

$("#open-settings").addEventListener("click", openSettings);
$("#status").addEventListener("click", openSettings);
$("#settings-close").addEventListener("click", () => settings.close());
closeOnBackdrop(settings);
closeOnBackdrop(help);
$("#add-dir").addEventListener("click", addDir);
$("#rescan").addEventListener("click", startRescan);

$("#search-form").addEventListener("submit", (e) => {
  e.preventDefault();
  submitQuery($("#q").value);
});
$("#home").addEventListener("click", () => {
  $("#q").value = "";
  app.pending = null;
  app.time = null; // 只在用户主动回首页时清空，启动时保留已输入的日期
  syncTimeButton();
  goHome();
});
$("#back").addEventListener("click", back);
$("#grid").addEventListener("click", (e) => {
  if ($("#grid").classList.contains("stale")) return;
  const extras = e.target.closest(".dup-head .link");
  if (extras) return selectExtras(Number(extras.dataset.group));
  const month = e.target.closest(".month-link");
  if (month) {
    const [y, m] = month.dataset.month.split("-").map(Number);
    return showMonth(y, m);
  }
  const tile = e.target.closest(".tile");
  if (!tile) return;
  const i = Number(tile.dataset.index);
  const r = photoAt(i);
  if (!r || r.gone) return;
  if (e.target.closest(".similar-btn") && !app.selected.size) findSimilar(r);
  else if (e.shiftKey && app.lastPick != null) selectRange(app.lastPick, i);
  else if (e.target.closest(".check") || e.ctrlKey || e.metaKey || app.selected.size) toggleSelect(i);
  else openViewer(i);
});
$("#grid").addEventListener("keydown", (e) => {
  const tile = e.target.closest(".tile");
  if (!tile) return;
  if (e.key.startsWith("Arrow")) {
    e.preventDefault();
    moveFocus(tile, e.key);
  } else if (e.key === " ") {
    e.preventDefault(); // 空格是选择，不是点开
    toggleSelect(Number(tile.dataset.index));
  } else if (e.key === "Enter" && !e.ctrlKey && !e.metaKey && !e.altKey) {
    e.preventDefault(); // 多选态按 Enter 也照常打开预览，不落回 click 变成切换选中
    if ($("#grid").classList.contains("stale")) return;
    const i = Number(tile.dataset.index);
    if (!photoAt(i)?.gone) openViewer(i);
  }
});
$("#grid").addEventListener("keyup", (e) => {
  if (e.key === " ") e.preventDefault();
});
$("#sel-all").addEventListener("click", selectAllLoaded);
$("#sel-copy").addEventListener("click", copySelectedPaths);
$("#sel-reveal").addEventListener("click", revealSelected);
$("#sel-export").addEventListener("click", exportSelected);
$("#img-btn").addEventListener("click", pickImage);
$("#img-file").addEventListener("change", (e) => {
  const file = e.target.files[0];
  e.target.value = ""; // 再选同一个文件也要触发
  if (file) searchByImage({ blob: file, name: file.name });
});
// Ctrl+V 粘贴图片：截图工具、浏览器里“复制图片”都可以。输入框里粘贴文字照常
document.addEventListener("paste", (e) => {
  const file = [...(e.clipboardData?.files || [])].find((f) => f.type.startsWith("image/") || IMAGE_EXT.test(f.name));
  if (!file || (e.target instanceof HTMLInputElement && e.clipboardData.types.includes("text/plain"))) return;
  e.preventDefault();
  searchByImage({ blob: file, name: file.name === "image.png" ? "" : file.name }); // 截图粘贴进来都叫 image.png
});
$("#dups-btn").addEventListener("click", openDups);
// 右键：照片和预览大图弹自己的菜单；其余地方也不弹浏览器自带的“后退 / 刷新 / 另存为”，输入框里保留剪切、复制、粘贴
document.addEventListener("contextmenu", (e) => {
  if (e.target.closest("input, textarea, select")) return;
  e.preventDefault();
  const tile = e.target.closest("#grid .tile");
  const byKey = !e.clientX && !e.clientY; // 用菜单键或 Shift+F10 打开时没有鼠标位置
  if (tile && !$("#grid").classList.contains("stale")) {
    const i = Number(tile.dataset.index);
    const box = tile.getBoundingClientRect();
    showMenu(byKey ? box.left + 16 : e.clientX, byKey ? box.top + 16 : e.clientY, photoMenu(photoAt(i), i), tile);
  } else if (viewer.open && app.shown && (e.target === vImg || (byKey && e.target.closest("#viewer")))) {
    const box = stage.getBoundingClientRect();
    const ret = viewer.contains(document.activeElement) ? document.activeElement : viewer;
    showMenu(
      byKey ? Math.round(box.left + box.width / 2) : e.clientX,
      byKey ? Math.round(box.top + box.height / 2) : e.clientY,
      photoMenu(app.shown),
      ret,
    );
  }
});
ctxMenu.addEventListener("keydown", (e) => {
  const items = [...ctxMenu.querySelectorAll("button")];
  if (!items.length) return;
  const k = items.indexOf(document.activeElement);
  const next = {
    ArrowDown: items[k < 0 ? 0 : (k + 1) % items.length],
    ArrowUp: items[k < 0 ? items.length - 1 : (k - 1 + items.length) % items.length],
    Home: items[0],
    End: items.at(-1),
  }[e.key];
  if (next) {
    e.preventDefault();
    next.focus();
  } else if (e.key === "Tab") {
    e.preventDefault();
    hideMenu();
  }
});
window.addEventListener("scroll", hideMenu, { passive: true });
window.addEventListener("resize", hideMenu);
$("#dup-select-all").addEventListener("click", selectAllIdentical);
for (const btn of $$("#dup-cat button")) {
  btn.addEventListener("click", () => {
    if (app.view?.mode === "dups" && btn.dataset.cat !== app.view.cat) openView(dupSpec(btn.dataset.cat), false);
  });
}
$("#sel-clear").addEventListener("click", clearSelection);
$("#open-help").addEventListener("click", () => {
  settings.close();
  help.showModal();
});
$("#help-close").addEventListener("click", () => help.close());
for (const btn of $$("#kind button")) {
  btn.addEventListener("click", () => {
    if (btn.dataset.kind === app.kind) return;
    app.kind = btn.dataset.kind;
    savePrefs({ kind: app.kind });
    syncKindButtons();
    reloadView();
  });
}
$("#clear-history").addEventListener("click", () => saveHistory([]));
$("#refresh-note").addEventListener("click", reloadView);
timeMenu.addEventListener("beforetoggle", (e) => {
  if (e.newState === "open") renderTimeMenu();
});
timeMenu.addEventListener("toggle", (e) => {
  const open = e.newState === "open";
  $("#time-btn").setAttribute("aria-expanded", String(open));
  if (open) {
    positionPopover(timeMenu, $("#time-btn"), true);
    (timeMenu.querySelector(".item.current") || timeMenu.querySelector("button"))?.focus();
  }
});
timeMenu.addEventListener("keydown", (e) => {
  const items = [...timeMenu.querySelectorAll("button")];
  if (!items.length) return;
  const k = items.indexOf(document.activeElement);
  const next = {
    ArrowDown: items[k < 0 ? 0 : (k + 1) % items.length],
    ArrowUp: items[k < 0 ? items.length - 1 : (k - 1 + items.length) % items.length],
    Home: items[0],
    End: items.at(-1),
  }[e.key];
  if (next) {
    e.preventDefault();
    next.focus();
  } else if (e.key === "Tab") {
    e.preventDefault();
    timeMenu.hidePopover();
    $("#time-btn").focus();
  }
});
$("#time-btn").addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown" && !timeMenu.matches(":popover-open")) {
    e.preventDefault();
    timeMenu.showPopover();
  }
});
$("#time-clear").addEventListener("click", () => setTime(null));

// 搜索框：点击或输入时显示建议（不在启动自动聚焦时弹出），方向键选择，Esc 只关下拉；点击/拖动建议列表滚动条不误关
function onSuggestTrack(e) {
  return e.target === pop || onScrollbar(pop, e);
}

function endPopInteract() {
  if (!popInteracting) return;
  popInteracting = false;
  if (pop.matches(":popover-open")) qInput.focus({ preventScroll: true });
}

pop.addEventListener("pointerdown", (e) => {
  if (!pop.matches(":popover-open")) return;
  if (onSuggestTrack(e)) {
    popInteracting = true;
    clearTimeout(suggestBlurTimer);
  } else {
    e.preventDefault();
  }
});
pop.addEventListener("mousedown", (e) => {
  if (!pop.matches(":popover-open")) return;
  if (onSuggestTrack(e)) {
    popInteracting = true;
    clearTimeout(suggestBlurTimer);
  } else {
    e.preventDefault();
  }
});
window.addEventListener("pointerup", endPopInteract);
window.addEventListener("mouseup", endPopInteract);
window.addEventListener("pointercancel", (e) => {
  if (e.pointerType !== "mouse") popInteracting = false;
});
document.addEventListener("pointerdown", (e) => {
  if (pop.matches(":popover-open") && !pop.contains(e.target) && e.target !== qInput) {
    popInteracting = false;
    hideSuggest();
  }
}, true);
document.addEventListener("focusin", (e) => {
  if (pop.matches(":popover-open") && !pop.contains(e.target) && e.target !== qInput) {
    popInteracting = false;
    hideSuggest();
  }
});

qInput.addEventListener("click", renderSuggest);
qInput.addEventListener("input", renderSuggest);
qInput.addEventListener("focus", () => {
  popInteracting = false;
});
qInput.addEventListener("search", () => {
  if (!qInput.value.trim()) exitSearchIfEmpty();
});
qInput.addEventListener("blur", () => {
  clearTimeout(suggestBlurTimer);
  suggestBlurTimer = setTimeout(() => {
    if (!popInteracting && document.activeElement !== qInput) hideSuggest();
  }, 120);
});
qInput.addEventListener("keydown", (e) => {
  if (e.isComposing) return; // 中文输入法选词时不抢按键
  const open = pop.matches(":popover-open");
  if (e.key === "ArrowDown") {
    e.preventDefault();
    if (!open) renderSuggest();
    moveSuggest(1);
  } else if (e.key === "ArrowUp" && open) {
    e.preventDefault();
    moveSuggest(-1);
  } else if (e.key === "Enter" && open && popIndex >= 0) {
    e.preventDefault();
    pickSuggest(popRows[popIndex].text);
  } else if (e.key === "Escape" && open) {
    e.preventDefault(); // 不清空输入框，只关闭下拉
    hideSuggest();
  }
});
$("#banner-action").addEventListener("click", restartBackend);
tauri?.event.listen("backend-exited", (e) => backendDown(e.payload));

$("#v-prev").addEventListener("click", () => step(-1));
$("#v-next").addEventListener("click", () => step(1));
$("#v-close").addEventListener("click", () => viewer.close());
$("#v-similar").addEventListener("click", () => findSimilar(app.shown));
$("#v-day").addEventListener("click", () => showDay(app.shown));
$("#check-updates").addEventListener("click", () => openWeb("https://github.com/zkwi/local-photo-search/releases/latest"));
$("#report-issue").addEventListener("click", () => openWeb("https://github.com/zkwi/local-photo-search/issues"));
$("#v-copy").addEventListener("click", () => copyImage());
$("#v-copy-path").addEventListener("click", () => copyPath());
$("#v-open").addEventListener("click", () => opener("open_path", { path: app.shown.path }));
$("#v-reveal").addEventListener("click", () => opener("reveal_item_in_dir", { paths: [app.shown.path] }));

document.addEventListener("keydown", (e) => {
  if (e.key === "?" && !e.ctrlKey && !e.metaKey && !e.altKey && help.open) {
    e.preventDefault();
    help.close();
    return;
  }
  if (viewer.open || settings.open || help.open || ctxMenu.matches(":popover-open") || timeMenu.matches(":popover-open")) return;
  const typing = e.target instanceof HTMLInputElement;
  if ((e.key === "/" && !typing) || ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k")) {
    e.preventDefault();
    $("#q").focus();
    $("#q").select();
  } else if (e.altKey && e.key === "ArrowLeft") {
    e.preventDefault();
    back();
  } else if (typing) {
    // 输入框里的按键（包括 Ctrl+A、?）保持原样
  } else if ((e.ctrlKey || e.metaKey) && ["=", "+", "-"].includes(e.key)) {
    e.preventDefault();
    setGridSize(app.gridSize + (e.key === "-" ? -1 : 1));
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "a") {
    e.preventDefault();
    selectAllLoaded();
  } else if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "c" && !getSelection().toString()) {
    // 多选时复制路径（剪贴板一次只能放一张图），否则复制当前这张照片
    const tile = e.target.closest?.(".tile");
    if (app.selected.size) {
      e.preventDefault();
      copySelectedPaths();
    } else if (tile) {
      const r = photoAt(Number(tile.dataset.index));
      if (r && !r.gone) {
        e.preventDefault();
        copyImage(r);
      }
    }
  } else if (e.key === "Escape" && app.selected.size) {
    clearSelection();
  } else if (e.key === "?" && !e.ctrlKey && !e.metaKey && !e.altKey) {
    e.preventDefault();
    help.showModal();
  }
});
document.addEventListener("mouseup", (e) => {
  if (e.button === 3) back(); // 鼠标侧键“后退”
});
window.addEventListener("focus", markDeleted);
if (typeof IntersectionObserver === "function") {
  new IntersectionObserver((entries) => {
    if (entries.some((e) => e.isIntersecting) && app.view?.hasMore && !app.view.loading) loadPage();
  }, { rootMargin: "1200px 0px" }).observe($("#sentinel"));
} else {
  window.addEventListener("scroll", maybeLoadMore, { passive: true });
  window.addEventListener("resize", maybeLoadMore);
}
$("#size-btn").addEventListener("click", () => setGridSize((app.gridSize + 1) % GRID_SIZES.length));
window.addEventListener("wheel", (e) => {
  if (!e.ctrlKey) return;
  e.preventDefault(); // 不缩放整个页面
  if (viewer.open) {
    // 预览里 Ctrl+滚轮（触控板双指缩放也是这样）：往前放大到原图像素，往后缩回
    if (e.deltaY < 0 && !zoom && e.target === vImg) zoomAt(e.clientX, e.clientY);
    else if (e.deltaY > 0 && zoom) setZoom(null);
    return;
  }
  setGridSize(app.gridSize + (e.deltaY < 0 ? 1 : -1)); // 列表里调缩略图大小
}, { passive: false });

(async () => {
  applyI18n();
  document.title = t("app.title");
  tauri?.window.getCurrentWindow().setTitle(t("app.title")).catch(() => {});
  setupLanguageSelect();
  document.body.classList.toggle("in-tauri", Boolean(tauri));
  const prefs = loadPrefs();
  app.kind = ["all", "photo", "screenshot"].includes(prefs.kind) ? prefs.kind : "all";
  syncKindButtons();
  setGridSize(Number.isInteger(prefs.gridSize) ? prefs.gridSize : 1);
  viewer.classList.toggle("bare", Boolean(prefs.bareViewer));
  $("#v-info").classList.toggle("on", !prefs.bareViewer);
  renderChips();
  updateToolbar();
  setupImageDrop();
  $("#q").focus();
  try {
    await resolveApi();
  } catch (e) {
    backendDown(e);
    return;
  }
  startPolling();
})();
