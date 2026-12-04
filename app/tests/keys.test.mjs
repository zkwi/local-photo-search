// 界面里写死的文案键（脚本里的 t("…") 和页面上的 data-i18n*="…"）都要在英文文案里有，否则界面会直接显示键名。
// 两种语言都漏掉的键，各语言键名一致的检查查不出来，靠这一项。运行：在 app 目录下 npm test
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const read = (f) => readFileSync(new URL(`../src/${f}`, import.meta.url), "utf8");

function loadEn() {
  const ctx = vm.createContext({});
  vm.runInContext(read("locales/en.js"), ctx);
  return vm.runInContext("LOCALES.en", ctx);
}

test("界面用到的文案键都存在", () => {
  const en = loadEn();
  const used = new Set([
    ...["main.js", "time.js"].flatMap((f) => [...read(f).matchAll(/\bt\("([\w.]+)"/g)].map((m) => m[1])),
    ...[...read("index.html").matchAll(/data-i18n(?:-[\w-]+)?="([\w.]+)"/g)].map((m) => m[1]),
    // 动态拼接前缀对应的静态枚举键
    ...["all", "photo", "screenshot"].map((k) => `summary.${k}`),
    ...["small", "medium", "large"].map((k) => `size.${k}`),
    ...["keep", "identical", "near"].flatMap((r) => [`dups.role_${r}`, `dups.role_${r}_title`, `viewer.dup_${r}`]),
    ...["all", "identical", "near", "similar"].map((c) => `dups.cat_${c}`),
    ...["identical", "near", "similar"].map((c) => `dups.cat_${c}_title`),
  ]);
  assert.ok(used.size > 100, `只找到 ${used.size} 个键，正则可能失效了`);
  assert.deepEqual([...used].filter((k) => !(k in en)), []);
});

test("英文文案里没有未使用的死键", () => {
  const en = loadEn();
  const sources = ["main.js", "time.js", "i18n.js", "index.html"].map(read).join("\n");
  const referenced = new Set([
    ...[...sources.matchAll(/["']([\w]+\.[\w.]+)["']/g)].map((m) => m[1]),
    ...[...sources.matchAll(/data-i18n(?:-[\w-]+)?="([\w.]+)"/g)].map((m) => m[1]),
  ]);
  // 由后端错误码、后台状态或模板拼接引用的前缀（后端错误码另由 tests/test_i18n_codes.py 校验）
  const dynamicPrefixes = [
    "err.", "warn.", "stage.", "task.", "backend.",
    "summary.", "dups.role_", "dups.cat_", "viewer.dup_",
  ];
  const dead = Object.keys(en).filter((k) => (
    k !== "_name"
    && k !== "examples"
    && !referenced.has(k)
    && !dynamicPrefixes.some((p) => k.startsWith(p))
  ));
  assert.deepEqual(dead, []);
});
