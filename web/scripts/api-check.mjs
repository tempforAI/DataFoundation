// 前端接口类型是否最新(13 §2.6 第 4 条,13-03)。
//   npm run api:check              重新导出 OpenAPI + 重新生成类型,与 src/api/ 里已有的逐字节比较
//   npm run api:update             重新导出并写回 src/api/openapi.json 与 schema.d.ts(接口变了时用)
//   node scripts/api-check.mjs --self-test
// 13 §2.6 写的是「重新生成 + git diff --exit-code src/api/」;这里改成生成到临时目录再逐字节比较,
// 效果相同(有差异即失败),且不改工作区、提交前的新文件也能比【假设,见 docs/progress/P1-02.md】。
import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { generate, OPENAPI_PATH, SCHEMA_PATH, WEB_ROOT } from './gen-api.mjs';

const SERVER = join(WEB_ROOT, '..', 'server');

function python() {
  if (process.env.DF_PYTHON) return process.env.DF_PYTHON;
  const venv = join(SERVER, '.venv', 'bin', 'python');
  return existsSync(venv) ? venv : 'python3';
}

function exportOpenapi() {
  const dir = mkdtempSync(join(tmpdir(), 'df-api-check-'));
  try {
    const out = join(dir, 'openapi.json');
    const run = spawnSync(python(), ['-m', 'datafoundation.api.export_openapi', '--out', out], {
      cwd: SERVER,
      encoding: 'utf8',
    });
    if (run.status !== 0) throw new Error(`导出 OpenAPI 失败:${run.stderr.trim()}`);
    return readFileSync(out, 'utf8');
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

/**
 * @param {{ fresh: string, committedOpenapi: string | null, committedSchema: string | null }} input
 * @returns {Promise<string[]>}
 */
export async function compare({ fresh, committedOpenapi, committedSchema }) {
  const problems = [];
  if (committedOpenapi !== fresh) {
    problems.push(`${OPENAPI_PATH} 与后端当前导出不一致:后端接口变了,请运行 npm run api:update`);
  }
  const expected = await generate(fresh);
  if (committedSchema !== expected) {
    problems.push(`${SCHEMA_PATH} 与重新生成的结果不一致:不要手改,运行 npm run api:update`);
  }
  return problems;
}

async function selfTest() {
  const base = '{"openapi":"3.1.0","info":{"title":"t","version":"1"},"paths":{}}\n';
  const changed = '{"openapi":"3.1.0","info":{"title":"t","version":"1"},"paths":{"/api/v1/x":{"get":{"responses":{"200":{"description":"ok"}}}}}}\n';
  const schema = await generate(base);
  /** @type {[string, {fresh: string, committedOpenapi: string | null, committedSchema: string | null}, number][]} */
  const cases = [
    ['一致时通过', { fresh: base, committedOpenapi: base, committedSchema: schema }, 0],
    ['后端接口变了而未重新生成时失败', { fresh: changed, committedOpenapi: base, committedSchema: schema }, 2],
    ['schema.d.ts 手改后失败', { fresh: base, committedOpenapi: base, committedSchema: schema + '// 手改\n' }, 1],
    ['缺生成文件时失败', { fresh: base, committedOpenapi: null, committedSchema: null }, 2],
  ];
  const failed = [];
  for (const [name, input, expected] of cases) {
    const got = (await compare(input)).length;
    if (got !== expected) failed.push(`${name}(得到 ${got} 项)`);
  }
  if (failed.length) {
    console.error('api-check 自测失败:' + failed.join('、'));
    return 1;
  }
  console.log(`api-check 自测通过(${cases.length} 项)`);
  return 0;
}

async function main() {
  if (process.argv.includes('--self-test')) return selfTest();
  if (process.argv.includes('--write')) {
    const fresh = exportOpenapi();
    writeFileSync(join(WEB_ROOT, OPENAPI_PATH), fresh, 'utf8');
    writeFileSync(join(WEB_ROOT, SCHEMA_PATH), await generate(fresh), 'utf8');
    console.log(`api:update:已写 ${OPENAPI_PATH} 与 ${SCHEMA_PATH}`);
    return 0;
  }
  /** @param {string} rel */
  const read = (rel) => (existsSync(join(WEB_ROOT, rel)) ? readFileSync(join(WEB_ROOT, rel), 'utf8') : null);
  const problems = await compare({
    fresh: exportOpenapi(),
    committedOpenapi: read(OPENAPI_PATH),
    committedSchema: read(SCHEMA_PATH),
  });
  if (problems.length) {
    for (const p of problems) console.error(`api:check 失败:${p}`);
    return 1;
  }
  console.log('api:check 通过:前端接口类型与后端一致');
  return 0;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  process.exitCode = await main();
}
