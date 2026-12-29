// 13 §9.3: measure the real shell + Home JavaScript, not every lazy route.
// No manifest or module paths are published. The default production build is gated.
import { readFileSync } from 'node:fs';
import { isAbsolute, posix, relative, resolve } from 'node:path';
import { gzipSync } from 'node:zlib';

export const STARTUP_LIMIT_BYTES = 350000;
export const STARTUP_KIB_LIMIT_BYTES = 358400;
export const REQUIRED_STARTUP_MODULES = Object.freeze([
  'src/main.tsx',
  'src/app/router.tsx',
  'src/app/App.tsx',
  'src/app/Home.tsx',
]);
const BASE = '/app/';
const HEAVY_LIBRARIES = ['echarts', 'codemirror', 'react-grid-layout', 'dagre'];

/**
 * @typedef {{fileName: string, code: string, imports: string[], dynamicImports: string[], modules: string[]}} StartupChunk
 * @typedef {{fileName: string, url: string, rawBytes: number, gzipBytes: number}} StartupAsset
 * @typedef {{
 *   base: string, gzipLevel: number, limitBytes: number, kiBLimitBytes: number,
 *   assets: StartupAsset[], totalRawBytes: number, totalGzipBytes: number,
 *   withinDecimalBudget: boolean, withinKiBBudget: boolean,
 *   requiredModules: string[], moduleFiles: Record<string, string[]>,
 *   settingsModule: string, settingsFiles: string[], settingsInStartup: boolean,
 *   excludedRouteFiles: string[], conservativeDynamicFiles: string[],
 *   heavyModules: {renderedInBuild: string[], renderedInStartup: string[]}
 * }} StartupReport
 */

/** @param {string} message @returns {never} */
function fail(message) {
  throw new Error('startup-budget: ' + message);
}

/** @param {string} text @returns {Record<string, string>} */
function attributes(text) {
  /** @type {Record<string, string>} */
  const result = {};
  const pattern = /(?:^|\s)([a-zA-Z_:][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>\x60]+))/g;
  for (const match of text.matchAll(pattern)) {
    const name = (match[1] ?? '').toLowerCase();
    if (Object.hasOwn(result, name)) fail('ambiguous generated HTML attribute');
    result[name] = match[2] ?? match[3] ?? match[4] ?? '';
  }
  return result;
}

/** @param {string} value @returns {string} */
function assetName(value) {
  const url = new URL(value, 'https://startup.invalid' + BASE);
  if (url.origin !== 'https://startup.invalid' || url.search || url.hash) fail('unaccounted startup URL');
  if (!url.pathname.startsWith(BASE)) fail('startup URL is outside the application base');
  const file = url.pathname.slice(BASE.length);
  if (!file || !/\.m?js$/.test(file) || posix.normalize(file) !== file || file.startsWith('/')) {
    fail('unaccounted startup JavaScript');
  }
  return file;
}

/** @param {string} html @returns {string[]} */
function startupRoots(html) {
  if (/<base\b/i.test(html)) fail('generated HTML changes the application base');
  /** @type {Set<string>} */
  const roots = new Set();
  let moduleScripts = 0;
  for (const match of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi)) {
    const attr = attributes(match[1] ?? '');
    const type = (attr.type ?? '').toLowerCase();
    if (type === 'module') {
      if (!attr.src || (match[2] ?? '').trim()) fail('inline or missing startup module is not measurable');
      roots.add(assetName(attr.src));
      moduleScripts += 1;
    } else if (attr.src || type === '' || type === 'text/javascript' || type === 'application/javascript') {
      fail('non-module startup script is not measurable');
    }
  }
  for (const match of html.matchAll(/<link\b([^>]*)>/gi)) {
    const attr = attributes(match[1] ?? '');
    if ((attr.rel ?? '').toLowerCase().split(/\s+/).includes('modulepreload')) {
      if (!attr.href) fail('modulepreload URL is missing');
      roots.add(assetName(attr.href));
    }
  }
  if (moduleScripts === 0) fail('generated module entry is missing');
  return [...roots].sort();
}

/** @param {string[]} modules @returns {string[]} */
function heavyLibraries(modules) {
  return HEAVY_LIBRARIES.filter((library) => modules.some((id) =>
    id.startsWith('node_modules/' + library + '/') ||
    library === 'codemirror' && id.startsWith('node_modules/@codemirror/') ||
    library === 'dagre' && id.startsWith('node_modules/@dagrejs/dagre/')));
}

/**
 * Pure graph/byte measurement. readAsset reads only the already emitted named JS.
 * Required source modules must be positively present in the actual rendered graph.
 * @param {{html: string, chunks: StartupChunk[], readAsset: (fileName: string) => Uint8Array, provenDeferredFiles?: string[]}} input
 * @returns {StartupReport}
 */
export function measureStartupBudget({ html, chunks, readAsset, provenDeferredFiles = [] }) {
  /** @type {Map<string, StartupChunk>} */
  const byName = new Map();
  for (const chunk of chunks) {
    if (byName.has(chunk.fileName)) fail('duplicate emitted JavaScript name');
    if (assetName(BASE + chunk.fileName) !== chunk.fileName) fail('noncanonical emitted JavaScript name');
    byName.set(chunk.fileName, chunk);
  }
  const roots = startupRoots(html);
  const deferred = new Set(provenDeferredFiles);
  /** @type {Set<string>} */
  const excluded = new Set();
  /** @type {Set<string>} */
  const conservative = new Set();
  /** @type {Set<string>} */
  const visited = new Set();
  /** @param {string} fileName */
  function visit(fileName) {
    if (visited.has(fileName)) return;
    const chunk = byName.get(fileName);
    if (!chunk) fail('startup dependency is missing from the emitted bundle');
    visited.add(fileName);
    /** @param {string} specifier */
    const dependencyName = (specifier) => specifier.startsWith('.')
      ? posix.normalize(posix.join(posix.dirname(fileName), specifier))
      : specifier;
    for (const specifier of chunk.imports) visit(dependencyName(specifier));
    for (const specifier of chunk.dynamicImports) {
      const dependency = dependencyName(specifier);
      if (deferred.has(dependency)) excluded.add(dependency);
      else {
        conservative.add(dependency);
        visit(dependency);
      }
    }
  }
  for (const root of roots) visit(root);
  const names = [...visited].sort();
  const initialModules = names.flatMap((name) => byName.get(name)?.modules ?? []);
  for (const required of REQUIRED_STARTUP_MODULES) {
    if (!initialModules.includes(required)) fail('required shell or Home module is not in the rendered startup graph');
  }
  /** @type {Record<string, string[]>} */
  const moduleFiles = {};
  for (const required of REQUIRED_STARTUP_MODULES) {
    moduleFiles[required] = names.filter((name) => byName.get(name)?.modules.includes(required)).map((name) => BASE + name);
  }
  const settingsModule = 'src/features/settings/GeneralSettings.tsx';
  const settingsFiles = chunks.filter((chunk) => chunk.modules.includes(settingsModule)).map((chunk) => BASE + chunk.fileName).sort();
  if (settingsFiles.length === 0) fail('actual GeneralSettings module is not in the rendered build');
  const assets = names.map((name) => {
    const chunk = byName.get(name);
    if (!chunk) fail('startup chunk disappeared');
    const bytes = Buffer.from(readAsset(name));
    if (!bytes.equals(Buffer.from(chunk.code, 'utf8'))) fail('emitted JavaScript differs from the actual output chunk');
    return { fileName: name, url: BASE + name, rawBytes: bytes.length, gzipBytes: gzipSync(bytes, { level: 6 }).length };
  });
  const totalRawBytes = assets.reduce((sum, asset) => sum + asset.rawBytes, 0);
  const totalGzipBytes = assets.reduce((sum, asset) => sum + asset.gzipBytes, 0);
  return {
    base: BASE,
    gzipLevel: 6,
    limitBytes: STARTUP_LIMIT_BYTES,
    kiBLimitBytes: STARTUP_KIB_LIMIT_BYTES,
    assets,
    totalRawBytes,
    totalGzipBytes,
    withinDecimalBudget: totalGzipBytes <= STARTUP_LIMIT_BYTES,
    withinKiBBudget: totalGzipBytes <= STARTUP_KIB_LIMIT_BYTES,
    requiredModules: [...REQUIRED_STARTUP_MODULES],
    moduleFiles,
    settingsModule,
    settingsFiles,
    settingsInStartup: initialModules.includes(settingsModule),
    excludedRouteFiles: [...excluded].filter((name) => !visited.has(name)).sort().map((name) => BASE + name),
    conservativeDynamicFiles: [...conservative].sort().map((name) => BASE + name),
    heavyModules: {
      renderedInBuild: heavyLibraries(chunks.flatMap((chunk) => chunk.modules)),
      renderedInStartup: heavyLibraries(initialModules),
    },
  };
}

/** @param {StartupReport} report */
export function assertStartupBudget(report) {
  if (!Number.isSafeInteger(report.totalGzipBytes) || report.totalGzipBytes < 0) fail('invalid gzip measurement');
  if (report.totalGzipBytes > STARTUP_LIMIT_BYTES) fail('shell + Home JavaScript exceeds 350000 gzip bytes');
}

/** Keep only project-relative source and dependency IDs, never host paths.
 * @param {string} root @param {string} id @returns {string | null}
 */
function moduleName(root, id) {
  const clean = id.split('?', 1)[0] ?? '';
  if (!clean || clean.startsWith('\0')) return null;
  const normalized = clean.replaceAll('\\', '/');
  const dependency = normalized.lastIndexOf('/node_modules/');
  if (dependency !== -1) return normalized.slice(dependency + 1);
  const path = isAbsolute(clean) ? relative(root, clean).replaceAll('\\', '/') : normalized;
  return path.startsWith('src/') ? path : null;
}

/**
 * Only the current router's literal non-home lazy callbacks can be deferred.
 * Any unrecognised import syntax prevents exclusions, never reduces measurement.
 * @param {string} source @returns {Set<string>}
 */
function literalRouteTargets(source) {
  const rootMarker = "return createBrowserRouter([{ path: '/', element: <App />, children: [";
  const begin = source.indexOf(rootMarker);
  const end = source.indexOf("\n  ] }], { basename: '/app' });", begin);
  const calls = [...source.matchAll(/\bimport\s*\(/g)];
  const literals = [...source.matchAll(/\bimport\('([^']+)'\)/g)];
  /** @type {Set<string>} */
  const targets = new Set();
  if (begin < 0 || end < 0 || source.indexOf(rootMarker, begin + rootMarker.length) !== -1 || calls.length !== literals.length) return targets;
  /** @type {Map<number, string>} */
  const lazyPositions = new Map();
  const route = /^ {4}\{ path: '([^']+)', lazy: async \(\) => \{ const \{ [\w$]+ \} = await import\('([^']+)'\)/gm;
  for (const match of source.matchAll(route)) {
    if ((match.index ?? -1) < begin || (match.index ?? end) >= end) continue;
    const path = match[1] ?? '';
    const specifier = match[2] ?? '';
    if (!/^[a-z][a-z0-9-]*(?:\/|$)/.test(path) || path.includes('*') || !specifier.startsWith('.')) continue;
    lazyPositions.set((match.index ?? 0) + match[0].lastIndexOf('import('), specifier);
  }
  if (lazyPositions.size !== calls.length) return targets;
  for (const literal of literals) {
    const specifier = literal[1] ?? '';
    const sameTarget = literals.filter((item) => item[1] === specifier);
    if (sameTarget.every((item) => lazyPositions.get(item.index ?? -1) === specifier)) {
      targets.add(posix.normalize(posix.join('src/app', specifier)));
    }
  }
  return targets;
}

/** Default vite build must measure and enforce; importing this module never runs a build.
 * @returns {import('vite').Plugin}
 */
export function startupBudgetPlugin() {
  let root = '';
  /** @type {import('vite').Plugin} */
  const plugin = {
    name: 'datafoundation-startup-budget',
    apply: 'build',
    enforce: 'post',
    configResolved(config) {
      root = config.root;
      if (config.base !== BASE) fail('unexpected application base');
    },
    writeBundle: {
      order: 'post',
      handler(options, bundle) {
        if (!options.dir) fail('production output directory is missing');
        const directory = resolve(root, options.dir);
        const index = bundle['index.html'];
        if (!index || index.type !== 'asset') fail('generated index.html is missing');
        const html = typeof index.source === 'string' ? index.source : Buffer.from(index.source).toString('utf8');
        if (readFileSync(resolve(directory, 'index.html'), 'utf8') !== html) fail('emitted HTML differs from the actual output asset');
        const routeTargets = literalRouteTargets(readFileSync(resolve(root, 'src/app/router.tsx'), 'utf8'));
        const routerInfo = this.getModuleInfo(resolve(root, 'src/app/router.tsx'));
        /** @type {string[]} */
        const provenDeferredFiles = [];
        /** @type {StartupChunk[]} */
        const chunks = [];
        for (const output of Object.values(bundle)) {
          if (output.type !== 'chunk') continue;
          const modules = Object.entries(output.modules).flatMap(([id, detail]) => {
            const name = moduleName(root, id);
            return name !== null && detail.renderedLength > 0 ? [name] : [];
          });
          chunks.push({ fileName: output.fileName, code: output.code, imports: output.imports, dynamicImports: output.dynamicImports, modules });
          if (output.isDynamicEntry && output.facadeModuleId) {
            const target = moduleName(root, output.facadeModuleId)?.replace(/\.(?:tsx?|jsx?)$/, '');
            const info = this.getModuleInfo(output.facadeModuleId);
            if (target && routeTargets.has(target) && routerInfo?.dynamicallyImportedIds.includes(output.facadeModuleId) &&
                info && info.dynamicImporters.length > 0 &&
                info.dynamicImporters.every((id) => moduleName(root, id) === 'src/app/router.tsx')) {
              provenDeferredFiles.push(output.fileName);
            }
          }
        }
        const report = measureStartupBudget({
          html,
          chunks,
          provenDeferredFiles,
          readAsset: (fileName) => readFileSync(resolve(directory, fileName)),
        });
        console.log('DF_STARTUP_BUDGET ' + JSON.stringify(report));
        assertStartupBudget(report);
      },
    },
  };
  return plugin;
}
