// Independent build observer for the startup-JS part of 13-29.
// This does not replace the product build guard or claim browser timing.
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';
import ts from 'typescript';

export const DECIMAL_LIMIT_BYTES = 350000;
export const KIB_LIMIT_BYTES = 358400;
export const REQUIRED_MODULES = [
  'src/main.tsx', 'src/app/router.tsx', 'src/app/App.tsx', 'src/app/Home.tsx',
];
export const SETTINGS_MODULE = 'src/features/settings/GeneralSettings.tsx';

/** @typedef {{file:string, src?:string, imports?:string[], dynamicImports?:string[]}} ManifestEntry */
/** @typedef {Record<string, ManifestEntry>} Manifest */
/** @typedef {Record<string, Record<string, number|null>>} RenderedModules */
/** @typedef {{facade:string|null, isDynamicEntry:boolean, dynamicImporters:string[], allImportsAreNonHomeLazy:boolean, presentInRouterGraph:boolean}} RouteEvidence */
/** @typedef {Record<string, RouteEvidence>} DeferredRoutes */
/** @typedef {{url:string, file:string, rawBytes:number, gzipBytes:number}} Asset */

/** @param {number} totalBytes */
export function budgetStatus(totalBytes) {
  if (!Number.isSafeInteger(totalBytes) || totalBytes < 0) throw new Error('Invalid byte total');
  return {
    limitBytes: DECIMAL_LIMIT_BYTES,
    kiBLimitBytes: KIB_LIMIT_BYTES,
    withinDecimalBudget: totalBytes <= DECIMAL_LIMIT_BYTES,
    withinKiBBudget: totalBytes <= KIB_LIMIT_BYTES,
  };
}

/** @param {string} tag @param {string} name */
function attribute(tag, name) {
  return new RegExp('\\b' + name + '\\s*=\\s*(["\'])(.*?)\\1', 'i').exec(tag)?.[2];
}

/** Only the current Vite /app/ output format is measured. @param {string} url */
function assetFile(url) {
  const file = url.startsWith('/app/') ? url.slice(5) : url.startsWith('./') ? url.slice(2) : url;
  if (!/^assets\/[A-Za-z0-9._-]+\.js$/.test(file)) throw new Error('Unsupported JavaScript root');
  return file;
}

/** @param {string} html */
function htmlRoots(html) {
  /** @type {Set<string>} */
  const roots = new Set();
  for (const match of html.matchAll(/<(script|link)\b[^>]*>/gi)) {
    const tag = match[0], kind = match[1]?.toLowerCase();
    if (kind === 'script') {
      const type = attribute(tag, 'type')?.toLowerCase();
      if (type !== 'module') {
        if (type === undefined || type === 'text/javascript' || type === 'application/javascript') {
          throw new Error('Unsupported JavaScript script root');
        }
        continue;
      }
      const src = attribute(tag, 'src');
      if (!src) throw new Error('Inline module root cannot be measured');
      roots.add(assetFile(src));
    } else {
      const rel = attribute(tag, 'rel')?.toLowerCase().split(/\s+/) ?? [];
      if (rel.includes('modulepreload')) {
        const href = attribute(tag, 'href');
        if (!href) throw new Error('Modulepreload root has no file');
        roots.add(assetFile(href));
      } else if (rel.includes('preload') && attribute(tag, 'as')?.toLowerCase() === 'script') {
        throw new Error('Unsupported script preload root');
      }
    }
  }
  if (!roots.size) throw new Error('No initial JavaScript roots');
  return [...roots].sort();
}

/** @param {ts.PropertyName} name */
function propertyText(name) {
  return ts.isIdentifier(name) || ts.isStringLiteral(name) ? name.text : undefined;
}

/** @param {ts.ObjectLiteralExpression} object @param {string} name */
function property(object, name) {
  for (const item of object.properties) {
    if (ts.isPropertyAssignment(item) && propertyText(item.name) === name) return item;
  }
  return undefined;
}

/**
 * Literal imports qualify only under a direct non-index child route.lazy callback of
 * the actual createBrowserRouter([{path:'/', children:[...]}]) expression.
 * @param {string} source
 */
export function inspectRouteImports(source) {
  const parsed = ts.createSourceFile('router.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  /** @type {{specifier:string, nonHomeLazy:boolean}[]} */
  const literalImports = [];
  let hasNonLiteralDynamicImport = false;
  /** @param {ts.CallExpression} call */
  function isNonHomeLazy(call) {
    let ancestor = call.parent;
    while (ancestor && ancestor !== parsed) {
      if (ts.isPropertyAssignment(ancestor) && propertyText(ancestor.name) === 'lazy') {
        if (!ts.isArrowFunction(ancestor.initializer) && !ts.isFunctionExpression(ancestor.initializer)) return false;
        const route = ancestor.parent;
        if (!ts.isObjectLiteralExpression(route)) return false;
        const path = property(route, 'path'), index = property(route, 'index');
        if (!path || !ts.isStringLiteral(path.initializer) || index) return false;
        const routePath = path.initializer.text;
        if (!/^[a-z][a-z0-9-]*(?:\/|$)/.test(routePath) || routePath.includes('*')) return false;
        const children = route.parent;
        if (!ts.isArrayLiteralExpression(children)) return false;
        const childrenProperty = children.parent;
        if (!ts.isPropertyAssignment(childrenProperty) || propertyText(childrenProperty.name) !== 'children') return false;
        const root = childrenProperty.parent;
        if (!ts.isObjectLiteralExpression(root)) return false;
        const rootPath = property(root, 'path');
        if (!rootPath || !ts.isStringLiteral(rootPath.initializer) || rootPath.initializer.text !== '/') return false;
        const roots = root.parent;
        if (!ts.isArrayLiteralExpression(roots)) return false;
        const routerCall = roots.parent;
        return ts.isCallExpression(routerCall) && ts.isIdentifier(routerCall.expression) &&
          routerCall.expression.text === 'createBrowserRouter' && routerCall.arguments[0] === roots;
      }
      ancestor = ancestor.parent;
    }
    return false;
  }
  /** @param {ts.Node} node */
  function walk(node) {
    if (ts.isCallExpression(node) && node.expression.kind === ts.SyntaxKind.ImportKeyword) {
      const argument = node.arguments[0];
      if (node.arguments.length !== 1 || !argument || !ts.isStringLiteral(argument)) hasNonLiteralDynamicImport = true;
      else literalImports.push({ specifier: argument.text, nonHomeLazy: isNonHomeLazy(node) });
    }
    ts.forEachChild(node, walk);
  }
  walk(parsed);
  return { literalImports, hasNonLiteralDynamicImport };
}

/** @param {ManifestEntry} entry @param {RouteEvidence|undefined} proof */
function isProvenDeferredRoute(entry, proof) {
  return proof !== undefined && proof.isDynamicEntry && entry.src !== undefined &&
    proof.facade === entry.src && proof.presentInRouterGraph && proof.allImportsAreNonHomeLazy &&
    proof.dynamicImporters.length > 0 && proof.dynamicImporters.every(source => source === 'src/app/router.tsx');
}

/**
 * Independent manifest-based algorithm: static and unproved dynamic imports enter the
 * closure. Only actual, source-verified non-home route targets may be deferred.
 * @param {{html:string, manifest:Manifest, modulesByFile:RenderedModules, deferredRoutes?:DeferredRoutes, readAsset:(file:string)=>Uint8Array}} input
 */
export function measureStartup(input) {
  const roots = htmlRoots(input.html);
  /** @type {Map<string, ManifestEntry>} */
  const byFile = new Map();
  for (const entry of Object.values(input.manifest)) {
    if (!entry.file.endsWith('.js')) continue;
    if (byFile.has(entry.file)) throw new Error('Ambiguous manifest file');
    byFile.set(entry.file, entry);
  }
  /** @type {Set<string>} */
  const initial = new Set();
  /** @type {Set<string>} */
  const deferred = new Set();
  /** @param {string} file */
  function visit(file) {
    if (initial.has(file)) return;
    const entry = byFile.get(file);
    if (!entry) throw new Error('Initial JavaScript file is absent from manifest');
    assetFile(file);
    initial.add(file);
    for (const key of entry.imports ?? []) {
      const dependency = input.manifest[key];
      if (!dependency || !dependency.file.endsWith('.js')) throw new Error('Missing static JavaScript dependency');
      visit(dependency.file);
    }
    for (const key of entry.dynamicImports ?? []) {
      const dependency = input.manifest[key];
      if (!dependency || !dependency.file.endsWith('.js')) throw new Error('Missing dynamic JavaScript dependency');
      if (isProvenDeferredRoute(dependency, input.deferredRoutes?.[dependency.file])) deferred.add(dependency.file);
      else visit(dependency.file);
    }
  }
  roots.forEach(visit);
  /** @type {Record<string, string[]>} */
  const moduleFiles = {};
  for (const module of [...REQUIRED_MODULES, SETTINGS_MODULE]) {
    const files = Object.entries(input.modulesByFile)
      .filter(([file, modules]) => byFile.has(file) && typeof modules[module] === 'number' && Number.isFinite(modules[module]) && (modules[module] ?? 0) > 0)
      .map(([file]) => file).sort();
    if (!files.length) throw new Error('Required source has no positive rendered-length evidence: ' + module);
    if (module !== SETTINGS_MODULE && !files.some(file => initial.has(file))) {
      throw new Error('Required startup source is outside the initial closure: ' + module);
    }
    moduleFiles[module] = files;
  }
  /** @type {Asset[]} */
  const assets = [...initial].sort().map(file => {
    const bytes = Buffer.from(input.readAsset(file));
    if (!bytes.length) throw new Error('Empty initial JavaScript asset');
    return { url: '/app/' + file, file, rawBytes: bytes.length, gzipBytes: gzipSync(bytes, { level: 6 }).length };
  });
  const totalRawBytes = assets.reduce((sum, asset) => sum + asset.rawBytes, 0);
  const totalGzipBytes = assets.reduce((sum, asset) => sum + asset.gzipBytes, 0);
  return {
    base: '/app/', gzipLevel: 6, roots: roots.map(file => '/app/' + file),
    assets, totalRawBytes, totalGzipBytes, ...budgetStatus(totalGzipBytes),
    deferredRouteFiles: [...deferred].filter(file => !initial.has(file)).sort(),
    moduleFiles,
    settingsInStartup: (moduleFiles[SETTINGS_MODULE] ?? []).some(file => initial.has(file)),
  };
}

/** Exact ordinary project IDs only; transformed/ambiguous IDs do not prove deferral.
 * @param {string} webRoot @param {string|null} id */
function sourceId(webRoot, id) {
  if (id === null || id.includes('?') || id.includes('\0')) return null;
  const source = relative(webRoot, id).split(sep).join('/');
  return source.startsWith('src/') && !source.split('/').includes('..') ? source : null;
}

/**
 * The observer records build metadata without emitting or changing any artifact.
 * @param {string} webRoot
 * @param {RenderedModules} evidence
 * @param {DeferredRoutes} routes
 * @returns {import('vite').Plugin}
 */
export function startupObservationPlugin(webRoot, evidence, routes) {
  const known = new Set([...REQUIRED_MODULES, SETTINGS_MODULE]);
  return {
    name: 'df-independent-startup-observer',
    apply: 'build',
    async generateBundle(_options, bundle) {
      const routerId = join(webRoot, 'src/app/router.tsx');
      const inspected = inspectRouteImports(readFileSync(routerId, 'utf8'));
      const routerInfo = this.getModuleInfo(routerId);
      /** @type {Map<string,boolean>} */
      const resolved = new Map();
      let complete = !inspected.hasNonLiteralDynamicImport && inspected.literalImports.length > 0 &&
        inspected.literalImports.every(item => item.nonHomeLazy) && routerInfo !== null;
      for (const item of inspected.literalImports) {
        const resolution = await this.resolve(item.specifier, routerId);
        const target = resolution && !resolution.external ? sourceId(webRoot, resolution.id) : null;
        if (target === null) { complete = false; continue; }
        resolved.set(target, (resolved.get(target) ?? true) && item.nonHomeLazy);
      }
      const actualTargets = (routerInfo?.dynamicallyImportedIds ?? []).map(id => sourceId(webRoot, id));
      if (actualTargets.some(target => target === null || !resolved.has(target)) ||
          [...resolved.keys()].some(target => !actualTargets.includes(target))) complete = false;
      for (const output of Object.values(bundle)) {
        if (output.type !== 'chunk') continue;
        /** @type {Record<string, number|null>} */
        const modules = {};
        for (const [id, info] of Object.entries(output.modules)) {
          const source = sourceId(webRoot, id);
          if (source === null || !known.has(source)) continue;
          const length = typeof info.renderedLength === 'number' && Number.isFinite(info.renderedLength) && info.renderedLength >= 0 ? info.renderedLength : null;
          const previous = modules[source];
          modules[source] = typeof previous === 'number' && (length === null || previous > length) ? previous : length;
        }
        evidence[output.fileName] = modules;
        const facade = sourceId(webRoot, output.facadeModuleId);
        const info = output.facadeModuleId === null ? null : this.getModuleInfo(output.facadeModuleId);
        routes[output.fileName] = {
          facade, isDynamicEntry: output.isDynamicEntry,
          dynamicImporters: (info?.dynamicImporters ?? []).map(id => sourceId(webRoot, id) ?? '<unresolved-importer>'),
          allImportsAreNonHomeLazy: complete && facade !== null && resolved.get(facade) === true,
          presentInRouterGraph: complete && facade !== null && actualTargets.includes(facade),
        };
      }
    },
  };
}

/** @param {string} root @param {string} prefix @returns {string[]} */
function outputFiles(root, prefix = '') {
  return readdirSync(join(root, prefix), { withFileTypes: true }).flatMap(entry => {
    const file = prefix ? prefix + '/' + entry.name : entry.name;
    if (entry.isDirectory()) return outputFiles(root, file);
    if (!entry.isFile()) throw new Error('Non-file build artifact');
    return [file];
  }).sort();
}

/** @param {string} original @param {string} observed */
export function assertEquivalentBuildOutputs(original, observed) {
  const files = outputFiles(original);
  const diagnosticFiles = outputFiles(observed).filter(file => file !== '.vite/manifest.json');
  if (JSON.stringify(files) !== JSON.stringify(diagnosticFiles)) throw new Error('Diagnostic build changed the asset set');
  for (const file of files) {
    if (!readFileSync(join(original, file)).equals(readFileSync(join(observed, file)))) {
      throw new Error('Diagnostic build changed artifact bytes: ' + file);
    }
  }
  return { allArtifactCount: files.length, htmlJsCssCount: files.filter(file => /\.(?:html|js|css)$/.test(file)).length, exact: true };
}

/** Report only a fixed diagnostic category, never an exception body or host path.
 * @param {unknown} error */
function observationFailure(error) {
  const message = error instanceof Error ? error.message : '';
  if (message === 'Original standard build is missing') return 'original-output-missing';
  if (message === 'Diagnostic build changed the asset set') return 'artifact-set-differs';
  if (message.startsWith('Diagnostic build changed artifact bytes:')) return 'artifact-bytes-differ';
  if (message.startsWith('Required source has no positive rendered-length evidence:')) return 'required-render-evidence-missing';
  if (message.startsWith('Required startup source is outside the initial closure:')) return 'required-source-outside-closure';
  if (message === 'Missing static JavaScript dependency' || message === 'Missing dynamic JavaScript dependency') return 'missing-dependency';
  if (message === 'Initial JavaScript file is absent from manifest' || message === 'Ambiguous manifest file') return 'manifest-incomplete';
  if (message === 'Unsupported JavaScript root' || message === 'No initial JavaScript roots' || message === 'Unsupported script preload root' || message === 'Unsupported JavaScript script root' || message === 'Inline module root cannot be measured' || message === 'Modulepreload root has no file') return 'unmeasurable-html-roots';
  if (message === 'Non-file build artifact' || message === 'Empty initial JavaScript asset') return 'unexpected-artifact-shape';
  return 'stage-did-not-complete';
}

/** Invoked only in the separately approved GitHub job, after the original npm run build.
 * @param {(stage:string)=>void} mark */
async function main(mark) {
  const webRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
  const original = join(webRoot, 'dist');
  if (!existsSync(join(original, 'index.html'))) throw new Error('Original standard build is missing');
  const temporary = mkdtempSync(join(tmpdir(), 'df-startup-observation-'));
  try {
    /** @type {RenderedModules} */
    const modulesByFile = {};
    /** @type {DeferredRoutes} */
    const deferredRoutes = {};
    mark('complete-diagnostic-vite-build');
    const { build } = await import('vite');
    await build({
      root: webRoot,
      configFile: join(webRoot, 'vite.config.ts'),
      logLevel: 'silent',
      plugins: [startupObservationPlugin(webRoot, modulesByFile, deferredRoutes)],
      build: { outDir: temporary, emptyOutDir: false, manifest: true },
    });
    mark('compare-ordinary-output-bytes');
    const equivalentOutputs = assertEquivalentBuildOutputs(original, temporary);
    mark('measure-initial-closure');
    const report = measureStartup({
      html: readFileSync(join(original, 'index.html'), 'utf8'),
      manifest: /** @type {Manifest} */ (JSON.parse(readFileSync(join(temporary, '.vite/manifest.json'), 'utf8'))),
      modulesByFile, deferredRoutes,
      readAsset: file => readFileSync(join(original, file)),
    });
    console.log('DF_STARTUP_OBSERVATION ' + JSON.stringify({ stage: 'production-output-compared-with-diagnostic-output', observer: 'independent-manifest-level6', equivalentOutputs, ...report }));
    if (!report.withinDecimalBudget) process.exitCode = 1;
  } finally {
    rmSync(temporary, { recursive: true, force: true });
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  let stage = 'locate-original-output';
  try { await main(value => { stage = value; }); }
  catch (error) {
    console.error('DF_STARTUP_OBSERVATION_FAILED ' + JSON.stringify({ stage, reason: observationFailure(error), completed: false }));
    process.exitCode = 1;
  }
}
