// 前端工程守卫(13 §2.5 的 7 条规则;13-02)。`npm run lint` 里执行,任一命中即失败。
//   node scripts/arch-check.mjs              检查 web/src
//   node scripts/arch-check.mjs --self-test  在临时目录逐条植入违规,断言全部被抓,干净样本零命中
// 规则 1–6 先去掉注释再匹配(说明文字里提到被禁的写法不算违规),字符串与模板字面量保留。
import { mkdtempSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, posix, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

import { generate, MARKER, OPENAPI_PATH, SCHEMA_PATH, sha256, WEB_ROOT } from './gen-api.mjs';

const SOURCE = /\.(ts|tsx|js|jsx|mjs)$/;
const CLIENT = 'src/api/client.ts';
const DRAFT_STORE = 'src/shared/draftStore.ts';
const ESCAPE = 'src/shared/chart/escape.ts';
/** @type {[string, RegExp][]} */
const UNSAFE_HTML = [
  ['dangerouslySetInnerHTML', /dangerouslySetInnerHTML/],
  ['innerHTML =', /\.innerHTML\s*\+?=(?!=)/],
  ['outerHTML =', /\.outerHTML\s*\+?=(?!=)/],
  ['insertAdjacentHTML', /insertAdjacentHTML/],
  ['document.write', /document\.write(ln)?\s*\(/],
];
// 主程序仓库的包名与路径(02 §2 铁律 1;与 scripts/separation-allow.json 的主程序标识清单同步)。
const ZENS_REFERENCES = [/\bzens[-_](frontend|agent)\b/i, /\bzens\/backend\b/i];
const IMPORT_SPEC = /(?:\bfrom\s+|\bimport\s*\(\s*|\bimport\s+|\brequire\s*\(\s*)(['"])([^'"]+)\1/g;

/** 去掉 // 与 /* *\/ 注释,保留字符串、模板字面量与换行(行号不变)。 @param {string} text */
export function stripComments(text) {
  let out = '';
  let i = 0;
  let quote = '';
  while (i < text.length) {
    const ch = text[i];
    const next = text[i + 1];
    if (quote) {
      out += ch;
      if (ch === '\\') {
        out += next ?? '';
        i += 2;
        continue;
      }
      if (ch === quote) quote = '';
      i += 1;
    } else if (ch === '/' && next === '/') {
      while (i < text.length && text[i] !== '\n') i += 1;
    } else if (ch === '/' && next === '*') {
      const end = text.indexOf('*/', i + 2);
      const stop = end === -1 ? text.length : end + 2;
      out += text.slice(i, stop).replace(/[^\n]/g, '');
      i = stop;
    } else {
      if (ch === '"' || ch === "'" || ch === '`') quote = ch;
      out += ch;
      i += 1;
    }
  }
  return out;
}

/** @param {string} dir @returns {string[]} */
function walk(dir) {
  if (!existsSync(dir)) return [];
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = join(dir, entry.name);
    return entry.isDirectory() ? walk(full) : [full];
  });
}

/** @param {string} text @param {number} index */
const lineOf = (text, index) => text.slice(0, index).split('\n').length;

/**
 * @param {string} rel 相对 web/ 的路径
 * @param {string} raw 文件原文
 * @returns {{rule: number, path: string, line: number, message: string}[]}
 */
export function checkFile(rel, raw) {
  const text = stripComments(raw);
  /** @type {{rule: number, path: string, line: number, message: string}[]} */
  const found = [];
  /** @param {number} rule @param {number} index @param {string} message */
  const add = (rule, index, message) => found.push({ rule, path: rel, line: lineOf(text, index), message });
  for (const [label, pattern] of UNSAFE_HTML) {
    const m = pattern.exec(text);
    if (m) add(1, m.index, `不得使用 ${label}(数据只以文本渲染)`);
  }
  const formatter = /\bformatter\b/.exec(text);
  const importsEsc = /import\s*\{[^}]*\besc\b[^}]*\}\s*from\s*['"][^'"]*shared\/chart\/escape(\.ts)?['"]/.test(text);
  if (formatter && rel !== ESCAPE && !importsEsc) add(2, formatter.index, 'formatter 所在文件必须引入 shared/chart/escape 的 esc');
  const fetchCall = /(?<![.\w])fetch\s*\(|\bwindow\.fetch\s*\(|\bglobalThis\.fetch\s*\(/.exec(text);
  if (fetchCall && rel !== CLIENT) add(3, fetchCall.index, 'fetch( 只允许出现在 src/api/client.ts');
  const local = /\blocalStorage\b/.exec(text);
  if (local) add(4, local.index, '禁用 localStorage');
  const session = /\bsessionStorage\b/.exec(text);
  if (session && rel !== DRAFT_STORE) add(4, session.index, 'sessionStorage 只允许出现在 src/shared/draftStore.ts');
  for (const pattern of ZENS_REFERENCES) {
    const m = pattern.exec(text);
    if (m) add(5, m.index, '引用了主程序仓库的包名或路径');
  }
  for (const m of text.matchAll(IMPORT_SPEC)) {
    const spec = m[2] ?? '';
    if (!spec.startsWith('.')) continue;
    const target = posix.normalize(posix.join(posix.dirname(rel), spec));
    if (target.startsWith('..')) add(5, m.index ?? 0, '相对导入越出 web/');
  }
  const iframe = /<iframe\b/i.exec(text);
  if (iframe) add(6, iframe.index, '不得内嵌 <iframe');
  for (const m of text.matchAll(/\bwindow\.open\s*\(/g)) {
    const rest = text.slice((m.index ?? 0) + m[0].length);
    if (!/^\s*(['"`])\/(?!\/)/.test(rest)) add(6, m.index ?? 0, 'window.open( 只能打开本站路径');
  }
  return found;
}

/** 规则 7:schema.d.ts 必须是由当前 openapi.json 生成的原样结果。 @param {string} root */
export async function checkGenerated(root) {
  const schemaFile = join(root, SCHEMA_PATH);
  const openapiFile = join(root, OPENAPI_PATH);
  /** @param {string} message */
  const fail = (message) => [{ rule: 7, path: SCHEMA_PATH, line: 1, message }];
  if (!existsSync(schemaFile) || !existsSync(openapiFile)) return fail('缺 schema.d.ts 或 openapi.json');
  const schema = readFileSync(schemaFile, 'utf8');
  const openapiText = readFileSync(openapiFile, 'utf8');
  if (!schema.startsWith(`// ${MARKER}`)) return fail('缺生成标记:只能由 npm run gen:api 生成');
  if (!schema.split('\n', 1)[0]?.endsWith(sha256(openapiText))) return fail('记录的输入摘要与 openapi.json 不符');
  if (schema !== (await generate(openapiText))) return fail('内容与重新生成的结果不一致(被手改过)');
  return [];
}

/** @param {string} root */
export async function checkTree(root) {
  const files = walk(join(root, 'src')).filter((f) => SOURCE.test(f));
  /** @type {{rule: number, path: string, line: number, message: string}[]} */
  const found = [];
  for (const file of files) {
    const rel = relative(root, file).split(sep).join('/');
    if (rel === SCHEMA_PATH) continue;
    found.push(...checkFile(rel, readFileSync(file, 'utf8')));
  }
  found.push(...(await checkGenerated(root)));
  return found;
}

/** @param {string} root @param {string} rel @param {string} text */
function put(root, rel, text) {
  mkdirSync(dirname(join(root, rel)), { recursive: true });
  writeFileSync(join(root, rel), text, 'utf8');
}

async function selfTest() {
  const openapi = '{"openapi":"3.1.0","info":{"title":"t","version":"1"},"paths":{}}\n';
  const clean = {
    'src/api/client.ts': "export const get = () => fetch('/api/v1/me');\n",
    'src/shared/draftStore.ts': "export const k = () => sessionStorage.getItem('x');\n",
    'src/shared/chart/escape.ts': 'export const esc = (v: unknown) => String(v);\n',
    'src/features/chart.ts':
      "import { esc } from '../shared/chart/escape';\nexport const o = { formatter: (p: unknown) => esc(p) };\n",
    'src/app/back.tsx':
      "// 说明里提到 localStorage 与 dangerouslySetInnerHTML 不算违规\nexport const go = () => window.open('/app/', '_self');\n",
    [OPENAPI_PATH]: openapi,
    [SCHEMA_PATH]: await generate(openapi),
  };
  /** @type {[number, string, string][]} */
  const plants = [
    [1, 'src/a.tsx', 'export const A = () => <div dangerouslySetInnerHTML={{ __html: x }} />;\n'],
    [1, 'src/b.ts', 'el.innerHTML = s;\n'],
    [1, 'src/c.ts', "document.write('x');\n"],
    [2, 'src/d.ts', 'export const o = { tooltip: { formatter: (p: unknown) => String(p) } };\n'],
    [3, 'src/features/e.ts', "export const r = () => fetch('/api/v1/x');\n"],
    [4, 'src/f.ts', "localStorage.setItem('k', 'v');\n"],
    [4, 'src/g.ts', "sessionStorage.setItem('k', 'v');\n"],
    [5, 'src/h.ts', "import x from 'zens-frontend/lib';\n"],
    [5, 'src/i.ts', "import x from '../../frontend/src/x';\n"],
    [6, 'src/j.tsx', 'export const J = () => <iframe src="/x" />;\n'],
    [6, 'src/k.ts', "window.open('https://example.invalid/');\n"],
  ];
  const failed = [];
  const base = mkdtempSync(join(tmpdir(), 'df-arch-selftest-'));
  try {
    const cleanRoot = join(base, 'clean');
    for (const [rel, text] of Object.entries(clean)) put(cleanRoot, rel, text);
    const cleanHits = await checkTree(cleanRoot);
    if (cleanHits.length) failed.push('干净样本有命中:' + cleanHits.map((h) => `${h.rule} ${h.path}`).join(', '));
    for (const [index, [rule, rel, text]] of plants.entries()) {
      const root = join(base, `case${index}`);
      for (const [r, t] of Object.entries(clean)) put(root, r, t);
      put(root, rel, text);
      if (!(await checkTree(root)).some((h) => h.rule === rule)) failed.push(`规则 ${rule}:${rel}`);
    }
    const edited = join(base, 'edited');
    for (const [r, t] of Object.entries(clean)) put(edited, r, t);
    put(edited, SCHEMA_PATH, clean[SCHEMA_PATH] + 'export type Extra = 1;\n');
    if (!(await checkTree(edited)).some((h) => h.rule === 7)) failed.push('规则 7:手改 schema.d.ts');
    const stale = join(base, 'stale');
    for (const [r, t] of Object.entries(clean)) put(stale, r, t);
    put(stale, OPENAPI_PATH, openapi.replace('"1"', '"2"'));
    if (!(await checkTree(stale)).some((h) => h.rule === 7)) failed.push('规则 7:openapi.json 变了未重新生成');
  } finally {
    rmSync(base, { recursive: true, force: true });
  }
  if (failed.length) {
    console.error('arch-check 自测失败:' + failed.join('、'));
    return 1;
  }
  console.log(`arch-check 自测通过(7 条规则,${plants.length + 2} 个植入,干净样本零命中)`);
  return 0;
}

async function main() {
  if (process.argv.includes('--self-test')) return selfTest();
  const found = await checkTree(WEB_ROOT);
  for (const f of found) console.error(`规则 ${f.rule} ${f.path}:${f.line} ${f.message}`);
  if (found.length) {
    console.error(`arch-check:${found.length} 项违规(13 §2.5)`);
    return 1;
  }
  console.log('arch-check:7 条规则通过');
  return 0;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  process.exitCode = await main();
}
