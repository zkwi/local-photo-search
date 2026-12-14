// 直接运行页面脚本里的轮询、换页和勾选流程。只替换 DOM 及耗时的网络操作。
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const main = readFileSync(new URL("../src/main.js", import.meta.url), "utf8");

function page() {
  const el = { addEventListener() {}, matches: () => false, content: {}, classList: { toggle() {}, remove() {} } };
  const note = { ...el, hidden: true };
  const ctx = vm.createContext({
    document: { ...el, querySelector: (s) => s === "#refresh-note" ? note : el,
      querySelectorAll: () => [], createElement: () => el },
    window: { ...el, scrollY: 0, scrollTo() {} },
    msg: () => [], t: (k) => k, AbortController, setTimeout: () => 0, clearTimeout() {},
  });
  const start = main.lastIndexOf("\n(async () => {"); // 不启动页面底部的初始化
  assert.ok(start > 0);
  vm.runInContext(main.slice(0, start), ctx);
  const app = vm.runInContext("app", ctx);
  const loads = [];
  Object.assign(ctx, {
    getJSON: async () => ({ phase: "ready", count: 3, scan_id: 1, browsable: true, searchable: true }),
    loadPage: () => loads.push(app.view.path),
    setStatus() {}, hideSuggest() {}, syncTimeButton() {}, refreshWelcome() {}, updateSelbar() {}, toast() {},
  });
  app.status = { phase: "ready", count: 0, scan_id: 0, browsable: true, searchable: false, task: { stage: "embed" } };
  ctx.goHome();
  return { ctx, app, loads, note };
}

test("首批入库不取消排队的图片上传，返回时能看到新照片", async () => {
  const { ctx, app, loads } = page();
  let finish, signal;
  ctx.postImage = (_, s) => new Promise((resolve) => { signal = s; finish = resolve; });
  app.pending = { mode: "image", source: {} };
  await ctx.pollStatus(0);
  assert.equal(signal.aborted, false);
  finish({ qid: 7 });
  await new Promise(setImmediate);
  assert.equal(app.view.mode, "image");
  ctx.back();
  assert.deepEqual(loads, ["/api/recent", "/api/image-search/7", "/api/recent"]);
});

test("空图库里已打开的纯日期页随首批照片刷新，保留日期", async () => {
  const { ctx, app, loads } = page();
  app.time = { start: 1, end: 2 };
  ctx.openView({ mode: "recent", path: "/api/recent" });
  await ctx.pollStatus(0);
  assert.equal(app.view.time, app.time);
  assert.equal(app.stack.length, 1);
  assert.deepEqual(loads, ["/api/recent", "/api/recent", "/api/recent"]);
});

test("同数量重扫只提示搜索结果刷新，不打断浏览", async () => {
  const { ctx, app, loads, note } = page();
  app.status = { ...app.status, count: 3, task: null };
  ctx.openView({ mode: "search", path: "/api/search?q=cat" });
  await ctx.pollStatus(0);
  assert.equal(note.hidden, false);
  assert.equal(note.textContent, "toolbar.refresh_updated");
  assert.equal(loads.length, 2);
});

test("移走保留原图后只取消该组勾选", async () => {
  const { ctx, app } = page();
  ctx.openView({ mode: "dups", cat: "all" });
  app.view.results = [1, 1, 3].map((g, i) => ({ id: i + 1, dup: { g } }));
  ctx.setSelected(2, true);
  ctx.sendJSON = async () => ({ valid: true, ids: [2] });
  await ctx.selectExtras(1);
  assert.deepEqual([...app.selected.keys()], [2, 1]);
  vm.runInContext("checkGoneOnReturn = true", ctx);
  ctx.startPolling = () => {};
  ctx.sendJSON = async () => ({ missing: [1] });
  await ctx.markDeleted();
  assert.equal(app.view.results[0].gone, true);
  assert.deepEqual([...app.selected.keys()], [2]);
});

test("核对未结束时手动清空选择，迟到的结果不会重新勾选", async () => {
  const { ctx, app } = page();
  ctx.openView({ mode: "dups", cat: "identical" });
  app.view.results = [{ id: 1, dup: { g: 1 } }, { id: 2, dup: { g: 1 } }];
  ctx.setSelected(1, true);
  ctx.sendJSON = async () => ({ valid: true, ids: [2] });
  const pending = ctx.selectExtras(1);
  ctx.clearSelection();
  await pending;
  assert.equal(app.selected.size, 0);
});

test("手动重扫使旧的自动勾选失效，保留用户手选的其他照片", async () => {
  const { ctx, app } = page();
  ctx.openView({ mode: "dups", cat: "identical", scanId: 0 });
  app.view.results = [1, 1, 3].map((g, i) => ({ id: i + 1, dup: { g } }));
  ctx.sendJSON = async () => ({ valid: true, ids: [2] });
  await ctx.selectExtras(1);
  ctx.toggleSelect(2);
  assert.deepEqual([...app.selected.keys()], [1, 2]);
  await ctx.pollStatus(0);
  assert.deepEqual([...app.selected.keys()], [2]);
});
