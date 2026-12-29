// @vitest-environment node
import { gzipSync } from 'node:zlib';
import { describe, expect, it } from 'vitest';
import { budgetStatus, DECIMAL_LIMIT_BYTES, KIB_LIMIT_BYTES, inspectRouteImports, measureStartup, REQUIRED_MODULES, SETTINGS_MODULE } from './measure-startup-budget.mjs';

/** @returns {{input:Parameters<typeof measureStartup>[0], files:Record<string,Buffer>}} */
function fixture() {
  /** @type {Record<string,Buffer>} */
  const files = {
    'assets/main.js': Buffer.from('export const main = 1;\n'),
    'assets/shared.js': Buffer.from('export const shared = "ordinary";\n'),
    'assets/home-data.js': Buffer.from('export const homeData = 2;\n'),
    'assets/settings.js': Buffer.from('export const generalSettings = "not-home";\n'),
  };
  /** @type {Parameters<typeof measureStartup>[0]['manifest']} */
  const manifest = {
    'index.html': { file: 'assets/main.js', imports: ['shared'], dynamicImports: ['settings'] },
    shared: { file: 'assets/shared.js', imports: ['home-data'] },
    'home-data': { file: 'assets/home-data.js' },
    settings: { file: 'assets/settings.js', src: 'src/app/Settings.tsx', imports: ['shared'] },
  };
  /** @type {Parameters<typeof measureStartup>[0]['modulesByFile']} */
  const modulesByFile = {
    'assets/main.js': Object.fromEntries(REQUIRED_MODULES.map(module => [module, 10])),
    'assets/settings.js': { [SETTINGS_MODULE]: 12 },
  };
  return {
    files,
    input: {
      html: '<html><script type="module" src="/app/assets/main.js"></script></html>',
      manifest, modulesByFile,
      deferredRoutes: {
        'assets/settings.js': {
          facade: 'src/app/Settings.tsx', isDynamicEntry: true, dynamicImporters: ['src/app/router.tsx'],
          allImportsAreNonHomeLazy: true, presentInRouterGraph: true,
        },
      },
      readAsset: file => {
        const bytes = files[file];
        if (!bytes) throw new Error('Missing ordinary fixture asset');
        return bytes;
      },
    },
  };
}

describe('independent actual-output startup measurement contract', () => {
  it('deduplicates shared static dependencies across entry and modulepreload roots', () => {
    const { input, files } = fixture();
    input.html += '<link rel="modulepreload" href="/app/assets/shared.js">';
    const report = measureStartup(input);
    expect(report.assets.map(asset => asset.file)).toEqual(['assets/home-data.js', 'assets/main.js', 'assets/shared.js']);
    expect(report.roots).toEqual(['/app/assets/main.js', '/app/assets/shared.js']);
    expect(report.totalGzipBytes).toBe(['assets/home-data.js', 'assets/main.js', 'assets/shared.js'].reduce((sum, file) => {
      const bytes = files[file];
      if (!bytes) throw new Error('Missing expected ordinary asset');
      return sum + gzipSync(bytes, { level: 6 }).length;
    }, 0));
  });

  it('includes a modulepreload-only root and its transitive static imports', () => {
    const { input, files } = fixture();
    files['assets/preloaded.js'] = Buffer.from('export const firstPaint = true;\n');
    files['assets/preloaded-child.js'] = Buffer.from('export const requiredChild = true;\n');
    input.manifest.preloaded = { file: 'assets/preloaded.js', imports: ['preloaded-child'] };
    input.manifest['preloaded-child'] = { file: 'assets/preloaded-child.js' };
    input.html += '<link crossorigin rel="modulepreload" href="/app/assets/preloaded.js">';
    const names = measureStartup(input).assets.map(asset => asset.file);
    expect(names).toContain('assets/preloaded.js');
    expect(names).toContain('assets/preloaded-child.js');
    expect(names).toHaveLength(5);
  });

  it('excludes a non-home dynamic route without pretending its source disappeared', () => {
    const { input } = fixture();
    const report = measureStartup(input);
    expect(report.assets.some(asset => asset.file === 'assets/settings.js')).toBe(false);
    expect(report.moduleFiles[SETTINGS_MODULE]).toEqual(['assets/settings.js']);
    expect(report.settingsInStartup).toBe(false);
    for (const module of REQUIRED_MODULES) expect(report.moduleFiles[module]).toEqual(['assets/main.js']);
  });

  it('honestly counts GeneralSettings when the original build includes it in the initial closure', () => {
    const { input } = fixture();
    input.manifest['index.html'] = { file: 'assets/main.js', imports: ['shared', 'settings'] };
    const report = measureStartup(input);
    expect(report.settingsInStartup).toBe(true);
    expect(report.assets.some(asset => asset.file === 'assets/settings.js')).toBe(true);
  });

  it('charges an unproved dynamic edge instead of assuming that all dynamic imports are routes', () => {
    const { input } = fixture();
    input.deferredRoutes = {};
    const report = measureStartup(input);
    expect(report.assets.some(asset => asset.file === 'assets/settings.js')).toBe(true);
    expect(report.settingsInStartup).toBe(true);
    expect(report.deferredRouteFiles).toEqual([]);
  });

  it('charges a Home asynchronous child and its dependency despite a separate proved deferred route', () => {
    const { input, files } = fixture();
    files['assets/home-child.js'] = Buffer.from('export const immediateHomeChild = true;\n');
    files['assets/home-child-data.js'] = Buffer.from('export const immediateHomeData = true;\n');
    input.manifest['index.html'] = { file: 'assets/main.js', imports: ['shared'], dynamicImports: ['settings', 'home-child'] };
    input.manifest['home-child'] = { file: 'assets/home-child.js', src: 'src/app/HomeChild.tsx', imports: ['home-child-data'] };
    input.manifest['home-child-data'] = { file: 'assets/home-child-data.js' };
    input.deferredRoutes ??= {};
    input.deferredRoutes['assets/home-child.js'] = {
      facade: 'src/app/HomeChild.tsx', isDynamicEntry: true, dynamicImporters: ['src/app/Home.tsx'],
      allImportsAreNonHomeLazy: false, presentInRouterGraph: false,
    };
    const report = measureStartup(input);
    expect(report.assets.some(asset => asset.file === 'assets/home-child.js')).toBe(true);
    expect(report.assets.some(asset => asset.file === 'assets/home-child-data.js')).toBe(true);
    expect(report.deferredRouteFiles).toEqual(['assets/settings.js']);
  });

  it('recognizes only a direct non-home route lazy callback in the actual router expression', () => {
    const source = "const router = createBrowserRouter([{path:'/',children:[{index:true,element:Home},{path:'settings/general',lazy:async()=>{const value=await import('./Settings');return value;}}]}]);";
    expect(inspectRouteImports(source)).toEqual({
      literalImports: [{ specifier: './Settings', nonHomeLazy: true }],
      hasNonLiteralDynamicImport: false,
    });
  });

  it('retains a second ordinary non-route use of the same dynamic target as unproved', () => {
    const source = "const router = createBrowserRouter([{path:'/',children:[{path:'settings/general',lazy:()=>import('./Settings')}]}]);const homeChild=()=>import('./Settings');";
    expect(inspectRouteImports(source)).toEqual({
      literalImports: [
        { specifier: './Settings', nonHomeLazy: true },
        { specifier: './Settings', nonHomeLazy: false },
      ],
      hasNonLiteralDynamicImport: false,
    });
  });

  it('does not prove route exclusions when a router dynamic import is not literal', () => {
    const source = "const router=createBrowserRouter([{path:'/',children:[{path:'settings/general',lazy:()=>import(nextModule)}]}]);";
    expect(inspectRouteImports(source)).toEqual({ literalImports: [], hasNonLiteralDynamicImport: true });
  });

  it('traverses a normal shared dependency cycle exactly once', () => {
    const { input } = fixture();
    input.manifest['home-data'] = { file: 'assets/home-data.js', imports: ['shared'] };
    expect(measureStartup(input).assets).toHaveLength(3);
  });

  it('compresses each exact file separately at level six rather than concatenating assets', () => {
    const { input, files } = fixture();
    const report = measureStartup(input);
    for (const asset of report.assets) {
      const bytes = files[asset.file];
      if (!bytes) throw new Error('Missing expected bytes');
      expect(asset.rawBytes).toBe(bytes.length);
      expect(asset.gzipBytes).toBe(gzipSync(bytes, { level: 6 }).length);
      expect(asset.url).toBe('/app/' + asset.file);
    }
    const selected = report.assets.map(asset => files[asset.file]);
    if (selected.some(bytes => bytes === undefined)) throw new Error('Missing selected bytes');
    const concatenated = Buffer.concat(selected.filter(bytes => bytes !== undefined));
    expect(report.totalRawBytes).toBe(concatenated.length);
    expect(report.totalGzipBytes).not.toBe(gzipSync(concatenated, { level: 6 }).length);
    expect(report.gzipLevel).toBe(6);
  });

  it.each(['no HTML root', 'missing manifest root', 'missing static dependency'])('fails closed for %s', scenario => {
    const { input } = fixture();
    if (scenario === 'no HTML root') input.html = '<html><body>ordinary page</body></html>';
    else if (scenario === 'missing manifest root') delete input.manifest['index.html'];
    else input.manifest['index.html'] = { file: 'assets/main.js', imports: ['not-produced'] };
    expect(() => measureStartup(input)).toThrow();
  });

  it('will not move a necessary Home module into an uncounted dynamic chunk', () => {
    const { input } = fixture();
    const main = input.modulesByFile['assets/main.js'];
    const settings = input.modulesByFile['assets/settings.js'];
    if (!main || !settings) throw new Error('Missing source fixture evidence');
    delete main['src/app/Home.tsx'];
    settings['src/app/Home.tsx'] = 20;
    expect(() => measureStartup(input)).toThrow(/outside the initial closure/);
  });

  it.each(REQUIRED_MODULES)('requires actual positive rendered evidence for %s', module => {
    const { input } = fixture();
    const main = input.modulesByFile['assets/main.js'];
    if (!main) throw new Error('Missing source fixture evidence');
    input.modulesByFile['assets/main.js'] = Object.fromEntries(Object.entries(main).filter(([key]) => key !== module));
    expect(() => measureStartup(input)).toThrow(/no positive rendered-length evidence/);
  });

  it('does not guess a positive length when the compiler did not provide it', () => {
    const { input } = fixture();
    const main = input.modulesByFile['assets/main.js'];
    if (!main) throw new Error('Missing source fixture evidence');
    main['src/app/Home.tsx'] = null;
    expect(() => measureStartup(input)).toThrow(/no positive rendered-length evidence/);
  });

  it('requires the real GeneralSettings implementation rather than merely its re-export', () => {
    const { input } = fixture();
    input.modulesByFile['assets/settings.js'] = { 'src/app/Settings.tsx': 20 };
    expect(() => measureStartup(input)).toThrow(/GeneralSettings/);
  });

  it.each([
    [349999, true, true],
    [350000, true, true],
    [350001, false, true],
    [358400, false, true],
    [358401, false, false],
  ])('keeps the SI hard budget and KiB comparison distinct at %i bytes', (bytes, decimal, kib) => {
    expect(budgetStatus(Number(bytes))).toEqual({
      limitBytes: DECIMAL_LIMIT_BYTES,
      kiBLimitBytes: KIB_LIMIT_BYTES,
      withinDecimalBudget: decimal,
      withinKiBBudget: kib,
    });
    expect(DECIMAL_LIMIT_BYTES).toBe(350000);
    expect(KIB_LIMIT_BYTES).toBe(358400);
  });
});
