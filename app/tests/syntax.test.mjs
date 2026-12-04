// 校验前端所有普通脚本（app/src/*.js 与 app/src/locales/*.js）的 JS 语法，防止 main.js 等未在 Node 中执行的脚本带入语法错误。
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const SRC_DIR = new URL("../src/", import.meta.url);
const LOCALES_DIR = new URL("../src/locales/", import.meta.url);

function listJs(dir, prefix = "") {
  return readdirSync(dir)
    .filter((f) => f.endsWith(".js"))
    .sort()
    .map((f) => `${prefix}${f}`);
}

test("前端所有脚本语法正确", () => {
  const files = [...listJs(SRC_DIR), ...listJs(LOCALES_DIR, "locales/")];
  assert.ok(files.includes("main.js"), "缺少 main.js");
  assert.ok(files.includes("i18n.js"), "缺少 i18n.js");
  assert.ok(files.includes("time.js"), "缺少 time.js");
  assert.ok(files.filter((f) => f.startsWith("locales/")).length >= 2, "语言文件数量不足");
  for (const f of files) {
    const code = readFileSync(new URL(f, SRC_DIR), "utf8");
    assert.doesNotThrow(() => new vm.Script(code, { filename: `app/src/${f}` }), `${f} 语法错误`);
  }
});
