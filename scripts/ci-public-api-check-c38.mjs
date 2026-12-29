// 13-03: exercise the original api:check CLI in one job-owned source copy.
// The product checkout, original exporter, generator and dependency locks remain unchanged.
// This script is only for the separately reviewed public GitHub Actions C38 workflow.
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { lstatSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const BASE = '1b8591ac403dd4b97771215b6a03632422ad7ccc';
const HISTORICAL = '53fd306898df1ef90a08454d6e6159df720c2df4';
const BRANCH = 'refs/heads/codex/public-api-check-c38-1b8591a';
const ORIGINAL_COUNT = 1404;
const COPIED_COUNT = 333;
const OPENAPI = 'web/src/api/openapi.json';
const SCHEMA = 'web/src/api/schema.d.ts';
const ADDITIONS = [
  '.github/workflows/public-api-check-c38.yml',
  'scripts/ci-public-api-check-c38.mjs',
];
const WEB_SOURCE = [
  'web/package.json',
  'web/package-lock.json',
  'web/scripts/api-check.mjs',
  'web/scripts/gen-api.mjs',
  OPENAPI,
  SCHEMA,
];
const PINS = {
  'web/package.json': '8c5f0f840f91eac285d5eb8f7c3662f410354b74',
  'web/package-lock.json': '0f653ffe0b91994b6090f4a6482cf3ad01eeb583',
  'web/scripts/api-check.mjs': '041c1e8ca85e4d1c6260f2f7ac9b1a237d9e5662',
  'web/scripts/gen-api.mjs': 'c35f7714b248b871d97ef09ef69158089fd773fe',
  'server/datafoundation/api/export_openapi.py': '2d60004fa189d5e749dce21fccce71f63fd2c2c3',
  'server/requirements-dev.lock': '8f9d43149dc7c471e772897b6435081ac193b255',
  'server/requirements.lock': '8715f1d6a98e44898f924381a493d9bb86cc045a',
  'server/pyproject.toml': '4dc522adcba641a2ecc3ae7f7867258094affb7e',
  [OPENAPI]: '91329ac89842da9f8a62ad61c68d9f757afafa7b',
  [SCHEMA]: '0bf9be2f72c761899b26d5c49836de98472d9d89',
};
const OLD_PINS = {
  [OPENAPI]: '79c802b5e00facd77b4d7f43267e9af8f202f441',
  [SCHEMA]: '583fd42747241181700f011757bd69c85ec22a62',
};
const CASE_NAMES = [
  'current_bindings',
  'historical_bindings',
  'schema_comment_only',
  'restored_current_bindings',
];
const PREAMBLE = '> datafoundation-web@0.1.0 api:check\n> node scripts/api-check.mjs';
const SUCCESS = 'api:check 通过:前端接口类型与后端一致';
const OPENAPI_DIAGNOSTIC =
  'api:check 失败:src/api/openapi.json 与后端当前导出不一致:后端接口变了,请运行 npm run api:update';
const SCHEMA_DIAGNOSTIC =
  'api:check 失败:src/api/schema.d.ts 与重新生成的结果不一致:不要手改,运行 npm run api:update';
const COMMENT = Buffer.from('// C38: controlled local generated-file drift.\n', 'utf8');
const ROOT = realpathSync(resolve(dirname(fileURLToPath(import.meta.url)), '..'));

class CheckFailure extends Error {
  constructor(reason) {
    super(reason);
    this.reason = reason;
  }
}

function requireThat(condition, reason) {
  if (!condition) throw new CheckFailure(reason);
}

function git(args) {
  const run = spawnSync('git', ['--no-optional-locks', ...args], {
    cwd: ROOT,
    encoding: 'buffer',
    maxBuffer: 4 * 1024 * 1024,
    timeout: 30_000,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  requireThat(!run.error && run.signal === null && run.status === 0, 'git_read_failed');
  requireThat(run.stderr.length === 0, 'git_read_stderr');
  return run.stdout;
}

function digest(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

function gitBlob(bytes) {
  return createHash('sha1')
    .update(Buffer.from('blob ' + bytes.length + '\0'))
    .update(bytes)
    .digest('hex');
}

function regularBytes(root, relative) {
  const path = join(root, relative);
  requireThat(realpathSync(path) === path, 'source_path_is_not_direct');
  requireThat(lstatSync(path).isFile(), 'source_is_not_regular');
  return readFileSync(path);
}

function entries() {
  return git(['ls-tree', '-rz', '--full-tree', 'HEAD'])
    .toString('utf8')
    .split('\0')
    .filter(Boolean)
    .map((line) => {
      const match = /^(100644|100755) blob ([0-9a-f]{40})\t(.+)$/.exec(line);
      requireThat(match !== null, 'unexpected_tracked_entry');
      return { mode: match[1], sha: match[2], path: match[3] };
    });
}

function verifyOriginal(all) {
  requireThat(all.length === ORIGINAL_COUNT, 'wrong_original_file_count');
  git(['diff', '--quiet', '--no-ext-diff', 'HEAD', '--']);
  requireThat(
    git(['status', '--porcelain', '--untracked-files=all']).length === 0,
    'original_checkout_is_not_clean',
  );
  for (const path of [OPENAPI, SCHEMA]) {
    requireThat(
      gitBlob(regularBytes(ROOT, path)) === PINS[path],
      'original_generated_artifact_changed',
    );
  }
}

function verifyCopied(project, copied, expected) {
  requireThat(copied.length === COPIED_COUNT, 'wrong_copied_file_count');
  for (const entry of copied) {
    const bytes = regularBytes(project, entry.path);
    const wanted = expected[entry.path];
    requireThat(
      wanted ? bytes.equals(wanted) : gitBlob(bytes) === entry.sha,
      'copied_source_bytes_changed',
    );
  }
}

function artifactHashes(project) {
  return Object.fromEntries(
    [OPENAPI, SCHEMA].map((path) => {
      const bytes = regularBytes(project, path);
      return [path, { git_blob: gitBlob(bytes), sha256: digest(bytes), bytes: bytes.length }];
    }),
  );
}

function verifyHistoricalPair(current, historical) {
  const fresh = JSON.parse(current[OPENAPI].toString('utf8'));
  const old = JSON.parse(historical[OPENAPI].toString('utf8'));
  requireThat(
    Object.keys(fresh.paths).length === 79 && Object.keys(old.paths).length === 79,
    'unexpected_openapi_path_count',
  );
  const land = fresh.components.schemas.LandBody;
  requireThat(
    JSON.stringify(land.properties.expected_preview_job_id) ===
      JSON.stringify({
        anyOf: [{ format: 'uuid', type: 'string' }, { type: 'null' }],
        title: 'Expected Preview Job Id',
      }) &&
      !land.required.includes('expected_preview_job_id') &&
      !Object.hasOwn(old.components.schemas.LandBody.properties, 'expected_preview_job_id'),
    'unexpected_historical_property',
  );
  delete land.properties.expected_preview_job_id;
  requireThat(JSON.stringify(fresh) === JSON.stringify(old), 'historical_api_diff_not_unique');

  const currentTypes = current[SCHEMA].toString('utf8');
  const oldTypes = historical[SCHEMA].toString('utf8');
  const addition =
    '            /** Expected Preview Job Id */\n' +
    '            expected_preview_job_id?: string | null;\n';
  requireThat(currentTypes.split(addition).length === 2, 'historical_type_diff_not_unique');
  const withoutAddition = currentTypes.replace(addition, '');
  const currentEnd = withoutAddition.indexOf('\n');
  const oldEnd = oldTypes.indexOf('\n');
  requireThat(
    withoutAddition.slice(currentEnd + 1) === oldTypes.slice(oldEnd + 1),
    'historical_type_body_differs',
  );
  const prefix = '// 由 gen-api 生成,勿手改。输入 src/api/openapi.json 的 SHA-256:';
  requireThat(
    withoutAddition.slice(0, currentEnd) === prefix + digest(current[OPENAPI]) &&
      oldTypes.slice(0, oldEnd) === prefix + digest(historical[OPENAPI]),
    'historical_input_marker_differs',
  );
}

const report = {
  version: 1,
  expected_case_names: CASE_NAMES,
  command: 'npm run api:check',
  original_tracked_files: ORIGINAL_COUNT,
  copied_source_files: COPIED_COUNT,
  cases: [],
  passed: 0,
  source_copy_restored: false,
  original_checkout_unchanged: false,
  failure: null,
};
let stage = 'environment';
let own;
let project;
let copied;
let all;
let current;
let copyVerified = false;
let ownedVerified = false;

try {
  requireThat(
    process.argv.length === 2 &&
      process.platform === 'linux' &&
      process.version === 'v24.22.3' &&
      process.env.GITHUB_ACTIONS === 'true' &&
      process.env.GITHUB_REPOSITORY === 'tempforAI/DataFoundation' &&
      process.env.GITHUB_REF === BRANCH &&
      process.env.GITHUB_EVENT_NAME === 'push',
    'wrong_github_environment',
  );
  const id = process.env.GITHUB_RUN_ID;
  const attempt = process.env.GITHUB_RUN_ATTEMPT;
  requireThat(/^[1-9][0-9]*$/.test(id ?? '') && /^[1-9][0-9]*$/.test(attempt ?? ''), 'bad_run_identity');
  requireThat(
    isAbsolute(process.env.RUNNER_TEMP ?? '') &&
      realpathSync(process.env.GITHUB_WORKSPACE) === ROOT,
    'wrong_workspace',
  );
  const temp = realpathSync(process.env.RUNNER_TEMP);
  own = join(temp, 'df-c38-' + id + '-' + attempt);
  project = join(own, 'project');
  requireThat(
    own !== ROOT &&
      !own.startsWith(ROOT + '/') &&
      realpathSync(own) === own &&
      lstatSync(own).isDirectory() &&
      realpathSync(project) === project &&
      lstatSync(project).isDirectory(),
    'bad_owned_directory',
  );
  const tmp = join(own, 'tmp');
  requireThat(realpathSync(tmp) === tmp && lstatSync(tmp).isDirectory(), 'bad_owned_tmp');
  const python = join(own, 'venv', 'bin', 'python');
  requireThat(lstatSync(join(own, 'venv')).isDirectory(), 'missing_owned_python');
  const home = join(own, 'home');
  const cache = join(own, 'npm-cache');
  requireThat(
    realpathSync(home) === home &&
      lstatSync(home).isDirectory() &&
      realpathSync(cache) === cache &&
      lstatSync(cache).isDirectory() &&
      realpathSync(join(own, 'venv')) === join(own, 'venv'),
    'bad_owned_runtime_directories',
  );
  ownedVerified = true;

  stage = 'original_source';
  requireThat(
    git(['rev-parse', '--show-toplevel']).toString('utf8').trim() === ROOT &&
      git(['rev-parse', 'HEAD^']).toString('utf8').trim() === BASE,
    'wrong_sole_parent',
  );
  const added = git(['diff', '--name-status', BASE, 'HEAD'])
    .toString('utf8')
    .trim()
    .split('\n');
  requireThat(
    JSON.stringify(added) === JSON.stringify(ADDITIONS.map((path) => 'A\t' + path)),
    'wrong_source_diff',
  );
  all = entries();
  verifyOriginal(all);
  for (const [path, expected] of Object.entries(PINS)) {
    requireThat(gitBlob(regularBytes(ROOT, path)) === expected, 'pinned_input_changed');
  }
  copied = all.filter(
    (entry) => entry.path.startsWith('server/datafoundation/') || WEB_SOURCE.includes(entry.path),
  );
  requireThat(
    copied.filter((entry) => entry.path.startsWith('server/datafoundation/')).length === 327 &&
      copied.every((entry) => entry.mode === '100644'),
    'wrong_copied_source_set',
  );
  current = Object.fromEntries([OPENAPI, SCHEMA].map((path) => [path, regularBytes(ROOT, path)]));
  verifyCopied(project, copied, current);
  copyVerified = true;

  stage = 'historical_inputs';
  const historical = Object.fromEntries(
    [OPENAPI, SCHEMA].map((path) => {
      const bytes = git(['show', HISTORICAL + ':' + path]);
      requireThat(gitBlob(bytes) === OLD_PINS[path], 'historical_blob_changed');
      return [path, bytes];
    }),
  );
  verifyHistoricalPair(current, historical);
  const env = {
    PATH: process.env.PATH,
    HOME: home,
    TMPDIR: tmp,
    LANG: 'C.UTF-8',
    LC_ALL: 'C.UTF-8',
    TZ: 'UTC',
    CI: 'true',
    NO_COLOR: '1',
    npm_config_cache: cache,
    npm_config_update_notifier: 'false',
    npm_config_audit: 'false',
    npm_config_fund: 'false',
    PYTHONPATH: join(project, 'server'),
    PYTHONDONTWRITEBYTECODE: '1',
    PYTHONNOUSERSITE: '1',
    DF_PYTHON: python,
  };
  const states = [
    { name: CASE_NAMES[0], inputs: current, status: 0, diagnostics: [] },
    {
      name: CASE_NAMES[1],
      inputs: historical,
      status: 1,
      diagnostics: [OPENAPI_DIAGNOSTIC, SCHEMA_DIAGNOSTIC],
    },
    {
      name: CASE_NAMES[2],
      inputs: { [OPENAPI]: current[OPENAPI], [SCHEMA]: Buffer.concat([current[SCHEMA], COMMENT]) },
      status: 1,
      diagnostics: [SCHEMA_DIAGNOSTIC],
    },
    { name: CASE_NAMES[3], inputs: current, status: 0, diagnostics: [] },
  ];

  for (const state of states) {
    stage = state.name;
    for (const path of [OPENAPI, SCHEMA]) {
      regularBytes(project, path);
      writeFileSync(join(project, path), state.inputs[path]);
    }
    verifyCopied(project, copied, state.inputs);
    verifyOriginal(all);
    const before = artifactHashes(project);
    const run = spawnSync('npm', ['run', 'api:check'], {
      cwd: join(project, 'web'),
      env,
      encoding: 'utf8',
      timeout: 120_000,
      maxBuffer: 4 * 1024 * 1024,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    const stdout = (run.stdout ?? '').replace(/\r\n/g, '\n').trim();
    const stderr = (run.stderr ?? '').replace(/\r\n/g, '\n').trim();
    const expectedStdout = PREAMBLE + (state.status === 0 ? '\n\n' + SUCCESS : '');
    const expectedStderr = state.diagnostics.join('\n');
    const after = artifactHashes(project);
    const observed = {
      name: state.name,
      status: run.status,
      expected_status: state.status,
      exited_normally: !run.error && run.signal === null,
      stdout_matches: stdout === expectedStdout,
      stderr_matches: stderr === expectedStderr,
      diagnostics: stderr === expectedStderr ? state.diagnostics : [],
      before,
      after,
    };
    report.cases.push(observed);
    console.log('C38_CASE ' + JSON.stringify(observed));
    requireThat(observed.exited_normally && run.status === state.status, 'unexpected_cli_exit');
    requireThat(observed.stdout_matches && observed.stderr_matches, 'unexpected_cli_output');
    requireThat(JSON.stringify(before) === JSON.stringify(after), 'cli_modified_input');
    verifyCopied(project, copied, state.inputs);
    verifyOriginal(all);
    report.passed += 1;
  }
} catch (error) {
  report.failure = {
    stage,
    reason: error instanceof CheckFailure ? error.reason : 'unexpected_exception',
  };
} finally {
  if (copyVerified) {
    try {
      stage = 'restore_source_copy';
      for (const path of [OPENAPI, SCHEMA]) {
        regularBytes(project, path);
        writeFileSync(join(project, path), current[path]);
      }
      verifyCopied(project, copied, current);
      report.source_copy_restored = true;
    } catch {
      report.failure ??= { stage: 'restore_source_copy', reason: 'restore_verification_failed' };
    }
  }
  if (all) {
    try {
      verifyOriginal(all);
      report.original_checkout_unchanged = true;
    } catch {
      report.failure ??= { stage: 'verify_original_checkout', reason: 'original_verification_failed' };
    }
  }
}

const passed =
  report.failure === null &&
  report.passed === 4 &&
  JSON.stringify(report.cases.map((item) => item.name)) === JSON.stringify(CASE_NAMES) &&
  report.source_copy_restored &&
  report.original_checkout_unchanged;
if (!passed && report.failure === null) {
  report.failure = { stage: 'final_report', reason: 'incomplete_four_state_evidence' };
}
if (ownedVerified) {
  try {
    writeFileSync(join(own, 'report.json'), JSON.stringify(report, null, 2) + '\n', { flag: 'wx' });
  } catch {
    report.failure ??= { stage: 'final_report', reason: 'report_write_failed' };
  }
}
console.log('C38_SUMMARY ' + JSON.stringify(report));
process.exitCode = passed && report.failure === null ? 0 : 1;
