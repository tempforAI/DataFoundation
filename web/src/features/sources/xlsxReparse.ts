import type { components } from '../../api/schema';
import { CSV_DELIMITERS, CSV_ENCODINGS } from './csvReparse';
import type { CsvDelimiter, CsvEncoding } from './csvReparse';

type ApiOptions = components['schemas']['Options'];

export type XlsxReparseOptions = Required<Pick<ApiOptions,
  'encoding' | 'delimiter' | 'skip_rows' | 'header' | 'format' | 'sheets'>> & {
  encoding: CsvEncoding;
  delimiter: CsvDelimiter;
  header: boolean;
  format: 'xlsx' | null;
  sheets: string[];
};
export type XlsxWorksheet = { name: string; hidden: boolean; selected: boolean };
export type XlsxReparse = {
  options: XlsxReparseOptions;
  inventory: XlsxWorksheet[];
  selected: string[];
};

const STORED_KEYS = ['encoding', 'delimiter', 'skip_rows', 'header', 'format_hint', 'sheets'] as const;
const MANIFEST_KEYS = ['name', 'hidden', 'selected', 'rows', 'cols', 'columns'] as const;
const sheetName = (value: unknown): value is string => typeof value === 'string'
  && Array.from(value).length > 0 && Array.from(value).length <= 31;
const count = (value: unknown): value is number => typeof value === 'number'
  && Number.isSafeInteger(value) && value >= 0;
const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

function sameNames(before: readonly string[], after: readonly string[]): boolean {
  return before.length === after.length && before.every((name, index) => name === after[index]);
}

function sameOptions(before: XlsxReparseOptions, after: XlsxReparseOptions): boolean {
  return before.encoding === after.encoding && before.delimiter === after.delimiter
    && before.skip_rows === after.skip_rows && before.header === after.header
    && before.format === after.format && sameNames(before.sheets, after.sheets);
}

function readOptions(stored: unknown): XlsxReparseOptions | null {
  if (!record(stored)) return null;
  const keys = Reflect.ownKeys(stored);
  if (keys.length !== STORED_KEYS.length
    || !STORED_KEYS.every((key) => Object.hasOwn(stored, key))) return null;
  const encoding = stored.encoding;
  const delimiter = stored.delimiter;
  if (encoding !== null && (typeof encoding !== 'string' || encoding === 'auto'
    || !CSV_ENCODINGS.some((option) => option === encoding))) return null;
  if (typeof delimiter !== 'string' || !CSV_DELIMITERS.some((option) => option === delimiter)
    || typeof stored.header !== 'boolean' || !count(stored.skip_rows) || stored.skip_rows > 100
    || (stored.format_hint !== null && stored.format_hint !== 'xlsx')
    || !Array.isArray(stored.sheets) || stored.sheets.length > 20
    || !stored.sheets.every(sheetName) || new Set(stored.sheets).size !== stored.sheets.length) return null;
  return {
    encoding: encoding === null ? 'auto' : encoding as CsvEncoding,
    delimiter: delimiter as CsvDelimiter,
    header: stored.header,
    skip_rows: stored.skip_rows,
    format: stored.format_hint,
    sheets: [...stored.sheets],
  };
}

/** The caller must already have a fresh, ready XLSX for the current version and source. */
export function readXlsxReparse(stored: unknown, manifest: unknown): XlsxReparse | null {
  const options = readOptions(stored);
  if (!options || !Array.isArray(manifest) || manifest.length === 0) return null;
  const inventory: XlsxWorksheet[] = [];
  const names = new Set<string>();
  for (const value of manifest) {
    if (!record(value) || !sheetName(value.name) || names.has(value.name)
      || typeof value.hidden !== 'boolean' || typeof value.selected !== 'boolean'
      || Reflect.ownKeys(value).some((key) => typeof key !== 'string'
        || !MANIFEST_KEYS.some((known) => known === key))) return null;
    if (value.selected) {
      if (value.hidden || !count(value.rows) || !count(value.cols)
        || !Array.isArray(value.columns) || value.cols !== value.columns.length
        || !value.columns.every((column: unknown) => record(column)
          && typeof column.name === 'string' && column.name.trim() !== '')) return null;
    } else if (['rows', 'cols', 'columns'].some((key) => Object.hasOwn(value, key))) return null;
    names.add(value.name);
    inventory.push({ name: value.name, hidden: value.hidden, selected: value.selected });
  }
  const visible = inventory.filter((sheet) => !sheet.hidden);
  if (visible.length === 0) return null;
  if (options.sheets.some((name) => !visible.some((sheet) => sheet.name === name))) return null;
  const expected = new Set(options.sheets.length > 0 ? options.sheets : visible.slice(0, 20).map((sheet) => sheet.name));
  if (inventory.some((sheet) => sheet.selected !== expected.has(sheet.name))) return null;
  return { options, inventory, selected: inventory.filter((sheet) => sheet.selected).map((sheet) => sheet.name) };
}

/** Change only sheets, in workbook order; reject unknown names and equivalent selections. */
export function buildXlsxReparse(
  before: XlsxReparse,
  desiredNames: readonly string[],
): XlsxReparseOptions | null {
  if (desiredNames.length < 1 || desiredNames.length > 20 || !desiredNames.every(sheetName)
    || new Set(desiredNames).size !== desiredNames.length) return null;
  if (desiredNames.some((name) => !before.inventory.some((sheet) => sheet.name === name && !sheet.hidden))) {
    return null;
  }
  const sheets = before.inventory.filter((sheet) => desiredNames.includes(sheet.name)).map((sheet) => sheet.name);
  if (sheets.length !== desiredNames.length || sameNames(sheets, before.selected)) return null;
  return { ...before.options, sheets };
}

/** No old or altered workbook, configuration, or unparsed sheet is a new preview. */
export function matchesXlsxReparse(
  previous: XlsxReparse,
  submitted: XlsxReparseOptions,
  freshStored: unknown,
  freshManifest: unknown,
): boolean {
  const requested = buildXlsxReparse(previous, submitted.sheets);
  const fresh = readXlsxReparse(freshStored, freshManifest);
  return Boolean(requested && fresh && sameOptions(requested, submitted)
    && sameOptions(submitted, fresh.options) && sameNames(submitted.sheets, fresh.selected)
    && fresh.inventory.length === previous.inventory.length
    && fresh.inventory.every((sheet, index) => sheet.name === previous.inventory[index]?.name
      && sheet.hidden === previous.inventory[index]?.hidden));
}
