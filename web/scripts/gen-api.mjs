// 从后端导出的 OpenAPI 生成前端接口类型(13 §2.6 第 2 条)。
//   npm run gen:api            读 src/api/openapi.json,写 src/api/schema.d.ts
// 文件头写生成标记与输入文件的 SHA-256;arch-check 第 7 条据此判断是否被手改。
import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import openapiTS, { astToString } from 'openapi-typescript';

export const MARKER = '由 gen-api 生成,勿手改';
export const WEB_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
export const OPENAPI_PATH = 'src/api/openapi.json';
export const SCHEMA_PATH = 'src/api/schema.d.ts';

/** @param {string} text */
export function sha256(text) {
  return createHash('sha256').update(text, 'utf8').digest('hex');
}

/**
 * 由 OpenAPI 文本生成 schema.d.ts 的全文;同一输入逐字节相同。
 * @param {string} openapiText
 * @returns {Promise<string>}
 */
export async function generate(openapiText) {
  const ast = await openapiTS(JSON.parse(openapiText));
  const header = `// ${MARKER}。输入 ${OPENAPI_PATH} 的 SHA-256:${sha256(openapiText)}\n`;
  return header + astToString(ast);
}

async function main() {
  const openapiText = await readFile(join(WEB_ROOT, OPENAPI_PATH), 'utf8');
  await writeFile(join(WEB_ROOT, SCHEMA_PATH), await generate(openapiText), 'utf8');
  console.log(`gen-api:已生成 ${SCHEMA_PATH}`);
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  await main();
}
