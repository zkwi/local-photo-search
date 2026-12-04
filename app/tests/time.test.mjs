// 界面文案与搜索词里时间说法的解析。运行：在 app 目录下 npm test（只用 Node 自带的测试工具，不需要安装依赖）
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const read = (f) => readFileSync(new URL(`../src/${f}`, import.meta.url), "utf8");
// 动态扫描所有语言文件（优先加载 en.js 作为兜底），新增语言无需改测试即可自动校验
const LOCALE_FILES = readdirSync(new URL("../src/locales/", import.meta.url))
  .filter((f) => f.endsWith(".js"))
  .sort((a, b) => (a === "en.js" ? -1 : b === "en.js" ? 1 : a.localeCompare(b)))
  .map((f) => `locales/${f}`);

// 页面里的普通脚本（不是模块）：按 index.html 的顺序放进独立上下文执行，再取出要测的函数；navigator 决定界面语言
function load(lang) {
  const ctx = vm.createContext({ navigator: { languages: [lang] } });
  for (const f of [...LOCALE_FILES, "i18n.js", "time.js"]) vm.runInContext(read(f), ctx, { filename: f });
  return vm.runInContext("({ parseTime, lastDays, dayRange, monthRange, yearRange, t, LANG, LOCALES })", ctx);
}

const zh = load("zh-CN");
const en = load("en-US");
const NOW = new Date(2026, 9, 8, 15, 30); // 固定“现在”为 2026-10-08 下午
const ts = (y, m, d = 1) => new Date(y, m, d).getTime() / 1000;
const range = (start, end, label) => ({ start, end, label });
// 结果对象来自另一个上下文，转成本上下文的普通对象再比较
const plain = (x) => JSON.parse(JSON.stringify(x));
const parse = (api, text, now = NOW) => plain(api.parseTime(text, now));
const END = ts(2026, 9, 9); // “最近 N 天”截到今天结束

test("按系统语言选择界面语言", () => {
  assert.equal(zh.LANG, "zh-CN");
  assert.equal(en.LANG, "en");
  assert.equal(load("zh-TW").LANG, "zh-CN"); // 只有语种对得上也用它
  assert.equal(load("fr-FR").LANG, "en"); // 没有的语言退回英文
});

test("各语言文案的键名和参数与英文一致", () => {
  const placeholders = (v) => [...new Set(JSON.stringify(v).match(/\{\w+\}/g) || [])].sort();
  const { LOCALES } = zh;
  for (const [lang, table] of Object.entries(LOCALES)) {
    assert.deepEqual(Object.keys(table).sort(), Object.keys(LOCALES.en).sort(), lang);
    for (const key of Object.keys(LOCALES.en)) {
      if (key === "viewer.dimensions_value") continue; // 中文写“万像素”，英文写 MP，参数本来就不同
      assert.deepEqual(placeholders(table[key]), placeholders(LOCALES.en[key]), `${lang} ${key}`);
    }
  }
});

test("所有语言文件都已在 index.html 引入", () => {
  assert.ok(LOCALE_FILES.length >= 2);
  const html = read("index.html");
  const scripts = [...html.matchAll(/<script\s+src="(locales\/[^"]+\.js)"/g)].map((m) => m[1]);
  assert.deepEqual([...scripts].sort(), [...LOCALE_FILES].sort());
  const i18nPos = html.indexOf('<script src="i18n.js">');
  assert.ok(i18nPos > 0);
  for (const f of LOCALE_FILES) {
    assert.ok(html.indexOf(`<script src="${f}">`) < i18nPos, `${f} 必须在 i18n.js 之前加载`);
  }
});

test("翻译：复数、千分位、缺词", () => {
  assert.equal(en.t("sel.paths_copied", { n: 1 }), "Copied 1 file path");
  assert.equal(en.t("sel.paths_copied", { n: 1234 }), "Copied 1,234 file paths");
  assert.equal(zh.t("sel.paths_copied", { n: 1234 }), "已复制 1,234 个文件路径");
  assert.equal(en.t("time.year", { y: 2025 }), "2025"); // 年份不加千分位
  assert.equal(en.t("no.such.key"), "no.such.key");
});

test("中文：年、月、日", () => {
  assert.deepEqual(parse(zh, "2023年5月20日 海边"), { range: range(ts(2023, 4, 20), ts(2023, 4, 21), "2023年5月20日"), rest: "海边" });
  assert.deepEqual(parse(zh, "2023年5月的猫"), { range: range(ts(2023, 4), ts(2023, 5), "2023年5月"), rest: "猫" });
  assert.deepEqual(parse(zh, "2024年 雪"), { range: range(ts(2024, 0), ts(2025, 0), "2024年"), rest: "雪" });
  assert.deepEqual(parse(zh, "2025 夏天"), { range: range(ts(2025, 0), ts(2026, 0), "2025年"), rest: "夏天" });
  assert.equal(parse(zh, "在2023年拍的海边照片").rest, "海边照片");
});

test("中文：今年、去年、上个月、只说几月", () => {
  assert.deepEqual(parse(zh, "去年5月20日 海边"), { range: range(ts(2025, 4, 20), ts(2025, 4, 21), "2025年5月20日"), rest: "海边" });
  assert.deepEqual(parse(zh, "今年3月1日 猫"), { range: range(ts(2026, 2, 1), ts(2026, 2, 2), "2026年3月1日"), rest: "猫" });
  assert.deepEqual(parse(zh, "前年12月31号 烟花"), { range: range(ts(2024, 11, 31), ts(2025, 0, 1), "2024年12月31日"), rest: "烟花" });
  assert.deepEqual(parse(zh, "去年5月 海边"), { range: range(ts(2025, 4), ts(2025, 5), "2025年5月"), rest: "海边" });
  assert.deepEqual(parse(zh, "前年拍的烟花"), { range: range(ts(2024, 0), ts(2025, 0), "2024年"), rest: "烟花" });
  assert.equal(parse(zh, "这个月").range.label, "2026年10月");
  assert.equal(parse(zh, "這個月").range.label, "2026年10月"); // 繁体
  assert.equal(parse(zh, "上个月 猫").range.label, "2026年9月");
  assert.equal(parse(zh, "上个月", new Date(2026, 0, 15)).range.label, "2025年12月");
  // 只说几月时取最近的那个：现在是 10 月，5 月是今年的，12 月是去年的
  assert.equal(parse(zh, "5月 海边").range.label, "2026年5月");
  assert.equal(parse(zh, "12月").range.label, "2025年12月");
  assert.equal(parse(zh, "5月20日").range.label, "2026年5月20日");
});

test("今天、昨天、前天在月初也能跨月", () => {
  assert.deepEqual(parse(zh, "今天").range, range(ts(2026, 9, 8), ts(2026, 9, 9), "今天"));
  const march1 = new Date(2026, 2, 1, 9);
  assert.deepEqual(parse(zh, "昨天", march1).range, range(ts(2026, 1, 28), ts(2026, 2, 1), "昨天"));
  assert.deepEqual(parse(zh, "前天", march1).range, range(ts(2026, 1, 27), ts(2026, 1, 28), "前天"));
  assert.deepEqual(parse(en, "yesterday", march1).range, range(ts(2026, 1, 28), ts(2026, 2, 1), "Yesterday"));
  assert.deepEqual(parse(en, "the day before yesterday", march1).range,
    range(ts(2026, 1, 27), ts(2026, 1, 28), "Day before yesterday"));
});

test("中文：最近 N 天、周、个月、年与上周", () => {
  assert.deepEqual(parse(zh, "最近一个月 猫"), { range: range(END - 30 * 86400, END, "最近一个月"), rest: "猫" });
  assert.deepEqual(parse(zh, "近 3 天").range, range(END - 3 * 86400, END, "近3天"));
  assert.equal(parse(zh, "最近半年").range.start, END - 182.5 * 86400);
  assert.equal(parse(zh, "最近两週").range.start, END - 14 * 86400);
  assert.deepEqual(parse(zh, "最近两个星期 猫"), { range: range(END - 14 * 86400, END, "最近两个星期"), rest: "猫" });
  assert.equal(parse(zh, "最近兩個星期").range.start, END - 14 * 86400);
  assert.deepEqual(parse(zh, "近 2 个星期").range, range(END - 14 * 86400, END, "近2个星期"));
  assert.deepEqual(plain(zh.lastDays(7, "最近一周", NOW)), range(END - 7 * 86400, END, "最近一周"));
  // NOW = 2026-10-08（周四），上周为周一 2026-09-28 00:00 至本周一 2026-10-05 00:00
  assert.deepEqual(parse(zh, "上周 爬山"), { range: range(ts(2026, 8, 28), ts(2026, 9, 5), "上周"), rest: "爬山" });
  assert.deepEqual(parse(zh, "上周 海边"), { range: range(ts(2026, 8, 28), ts(2026, 9, 5), "上周"), rest: "海边" });
  assert.equal(parse(en, "上周").range.label, "Last week");
  assert.deepEqual(parse(zh, "上个星期", new Date(2026, 9, 5, 10)).range, range(ts(2026, 8, 28), ts(2026, 9, 5), "上周")); // 周一
  assert.deepEqual(parse(zh, "上週", new Date(2026, 9, 11, 20)).range, range(ts(2026, 8, 28), ts(2026, 9, 5), "上周")); // 周日
  assert.deepEqual(parse(zh, "上周", new Date(2026, 0, 1, 9)).range, range(ts(2025, 11, 22), ts(2025, 11, 29), "上周")); // 跨年
  for (const text of ["上周末 海边", "上周五 聚餐", "上星期天 公园", "上周刊 封面"]) {
    assert.equal(zh.parseTime(text, NOW), null, text);
  }
});

test("中文：斜杠与点分日期", () => {
  assert.deepEqual(parse(zh, "2025/05/20 海边"), { range: range(ts(2025, 4, 20), ts(2025, 4, 21), "2025年5月20日"), rest: "海边" });
  assert.deepEqual(parse(zh, "2025.5.20 猫"), { range: range(ts(2025, 4, 20), ts(2025, 4, 21), "2025年5月20日"), rest: "猫" });
  assert.deepEqual(parse(zh, "在2025/05/20拍的日落"), { range: range(ts(2025, 4, 20), ts(2025, 4, 21), "2025年5月20日"), rest: "日落" });
  assert.equal(parse(en, "2025.5.20").range.label, "May 20, 2025");
  assert.equal(zh.parseTime("2025.5.20.1", NOW), null); // 版本号不误判
  assert.equal(zh.parseTime("2025-05/20", NOW), null); // 混用分隔符不匹配
});

test("英文：年、月、日与 ISO 日期", () => {
  assert.deepEqual(parse(en, "beach May 2023"), { range: range(ts(2023, 4), ts(2023, 5), "May 2023"), rest: "beach" });
  assert.deepEqual(parse(en, "sunset on May 20, 2023"),
    { range: range(ts(2023, 4, 20), ts(2023, 4, 21), "May 20, 2023"), rest: "sunset" });
  assert.equal(parse(en, "20th of May 2023").range.label, "May 20, 2023");
  assert.equal(parse(en, "2023-05-20").range.label, "May 20, 2023");
  assert.equal(parse(en, "2023-05").range.label, "May 2023");
  assert.deepEqual(parse(en, "photos from 2023"), { range: range(ts(2023, 0), ts(2024, 0), "2023"), rest: "photos" });
});

test("英文：相对时间", () => {
  assert.deepEqual(parse(en, "cat last year"), { range: range(ts(2025, 0), ts(2026, 0), "2025"), rest: "cat" });
  assert.equal(parse(en, "last year's trip").rest, "trip");
  assert.equal(parse(en, "dog this month").range.label, "October 2026");
  assert.equal(parse(en, "last month").range.label, "September 2026");
  assert.equal(parse(en, "last month", new Date(2026, 0, 15)).range.label, "December 2025");
  assert.equal(parse(en, "May last year").range.label, "May 2025");
  assert.equal(parse(en, "last May").range.label, "May 2026");
  assert.equal(parse(en, "last October").range.label, "October 2025"); // 本月的“last”指去年
  assert.deepEqual(parse(en, "beach in May"), { range: range(ts(2026, 4), ts(2026, 5), "May 2026"), rest: "beach" });
  assert.equal(parse(en, "December").range.label, "December 2025");
  assert.equal(parse(en, "May 20").range.label, "May 20, 2026");
  assert.deepEqual(parse(en, "cat past 30 days"), { range: range(END - 30 * 86400, END, "Past 30 days"), rest: "cat" });
  assert.equal(parse(en, "last 3 months").range.start, END - 90 * 86400);
  assert.equal(parse(en, "last three weeks").range.label, "Last three weeks");
  assert.equal(parse(en, "last week").range.start, END - 7 * 86400);
});

test("标签跟随界面语言，解析与界面语言无关", () => {
  assert.equal(parse(zh, "beach May 2023").range.label, "2023年5月");
  assert.equal(parse(en, "海边 2023年5月").range.label, "May 2023");
  assert.equal(parse(en, "最近一個月").range.label, "最近一個月");
});

test("不是时间的说法不拆", () => {
  for (const text of ["海边", "附近天桥", "最近天气", "2000元的东西", "最近0天", "may contain cats",
    "march of the penguins", "Austin skyline", "the past", "todays special"]) {
    assert.equal(en.parseTime(text, NOW), null, text);
  }
});

test("无效日历日不静默进位也不退化为月或年", () => {
  for (const text of [
    "2025-02-30", "2025-02-29", "2100-02-29", "2025/02/30", "2025.02.30",
    "2025年2月30日", "去年2月30日", "今年4月31日", "4月31日", "4月 31日", "2月30日",
    "Feb 30, 2025", "April 31, 2025", "31 April 2025", "April 31", "in April 31",
  ]) {
    assert.equal(zh.parseTime(text, NOW), null, text);
  }
  assert.equal(zh.dayRange(2025, 1, 30), null);
  assert.equal(zh.dayRange(2025, 3, 31), null);
  // 闰年 2 月 29 日合法
  assert.equal(parse(zh, "2024-02-29").range.label, "2024年2月29日");
  assert.equal(parse(zh, "2000-02-29").range.label, "2000年2月29日");
  assert.equal(plain(zh.dayRange(2024, 1, 29)).label, "2024年2月29日");
});

test("年份边界约束（1990..2100）", () => {
  assert.equal(parse(zh, "1990-01-01").range.label, "1990年1月1日");
  assert.equal(parse(zh, "2100-12-31").range.label, "2100年12月31日");
  assert.equal(plain(zh.monthRange(1990, 1)).label, "1990年1月");
  assert.equal(plain(zh.monthRange(2100, 12)).label, "2100年12月");
  for (const text of [
    "1989-12-31", "2101-01-01", "1989/05/20", "2101.05.20",
    "1989年5月20日", "2101年5月20日", "1989年5月", "2101年5月",
    "1989-05", "2101-05", "1989年", "2101年", "May 20, 1989", "May 20, 2101",
  ]) {
    assert.equal(zh.parseTime(text, NOW), null, text);
  }
  assert.equal(zh.dayRange(1989, 11, 31), null);
  assert.equal(zh.dayRange(2101, 0, 1), null);
  assert.equal(zh.monthRange(1989, 12), null);
  assert.equal(zh.monthRange(2101, 1), null);
  assert.equal(zh.yearRange(1989), null);
  assert.equal(zh.yearRange(2101), null);
});
