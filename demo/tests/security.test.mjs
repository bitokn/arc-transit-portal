/**
 * Browser-side defense-in-depth checks for demo/: no third-party asset requests and strict CSP.
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DEMO = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(DEMO, "index.html"), "utf8");
const css = fs.readFileSync(path.join(DEMO, "styles.css"), "utf8");

test("S8: the page loads nothing from other sites", () => {
  const tags = html.match(/<(?:link|script|img|iframe|source)\b[^>]*>/g) ?? [];
  const external = tags.filter((tag) => /(?:href|src|srcset)="(?:https?:)?\/\//.test(tag));
  assert.deepEqual(external, []);
  assert.doesNotMatch(css, /url\(["']?(?:https?:)?\/\/|@import/);
});

test("S8: the browser itself stops the page from sending rides anywhere", () => {
  const policy = /http-equiv="Content-Security-Policy"\s+content="([^"]*)"/.exec(html)?.[1] ?? "";
  assert.match(policy, /default-src '(?:self|none)'/);
  assert.match(policy, /connect-src 'self'/);
  assert.doesNotMatch(policy, /script-src[^;]*'unsafe-/);
});

test("S8: self-hosted Inter and JetBrains Mono font files exist in demo/fonts", () => {
  for (const rel of [
    "fonts/inter-latin-wght-normal.woff2",
    "fonts/inter-latin-ext-wght-normal.woff2",
    "fonts/jetbrains-mono-latin-wght-normal.woff2",
    "fonts/jetbrains-mono-latin-ext-wght-normal.woff2",
  ]) {
    assert.ok(fs.existsSync(path.join(DEMO, rel)), `Missing font asset: ${rel}`);
  }
});
