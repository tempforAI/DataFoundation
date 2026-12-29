import type { components } from '../../api/schema';

type ApiOptions = components['schemas']['Options'];

export const CSV_ENCODINGS = [
  'auto', 'utf-8', 'utf-8-sig', 'utf-16', 'utf-16-le', 'utf-16-be',
  'gb18030', 'big5', 'latin-1',
] as const;
export const CSV_DELIMITERS = ['auto', ',', ';', '\t', '|'] as const;

export type CsvEncoding = typeof CSV_ENCODINGS[number];
export type CsvDelimiter = typeof CSV_DELIMITERS[number];
export type CsvReparseOptions = Required<Pick<ApiOptions,
  'encoding' | 'delimiter' | 'skip_rows' | 'header' | 'format' | 'sheets'>> & {
  encoding: CsvEncoding;
  delimiter: CsvDelimiter;
  header: boolean;
  format: 'csv' | null;
  sheets: [];
};

const STORED_KEYS = ['encoding', 'delimiter', 'skip_rows', 'header', 'format_hint', 'sheets'] as const;

function isEncoding(value: unknown): value is CsvEncoding {
  return typeof value === 'string' && CSV_ENCODINGS.some((option) => option === value);
}

function isDelimiter(value: unknown): value is CsvDelimiter {
  return typeof value === 'string' && CSV_DELIMITERS.some((option) => option === value);
}

/** Decode only the complete stored UploadOptions shape, never detected top-level values. */
export function readCsvReparseOptions(stored: unknown): CsvReparseOptions | null {
  if (typeof stored !== 'object' || stored === null || Array.isArray(stored)) return null;
  const row = stored as Record<string, unknown>;
  const keys = Reflect.ownKeys(row);
  if (keys.length !== STORED_KEYS.length || !STORED_KEYS.every((key) => Object.hasOwn(row, key))) {
    return null;
  }
  // Stored automatic encoding is null, not the request-only string "auto".
  if (row.encoding !== null && (!isEncoding(row.encoding) || row.encoding === 'auto')) return null;
  if (!isDelimiter(row.delimiter) || typeof row.header !== 'boolean'
    || typeof row.skip_rows !== 'number' || !Number.isInteger(row.skip_rows)
    || row.skip_rows < 0 || row.skip_rows > 100
    || (row.format_hint !== null && row.format_hint !== 'csv')
    || !Array.isArray(row.sheets) || row.sheets.length !== 0) return null;
  return {
    encoding: row.encoding === null ? 'auto' : row.encoding,
    delimiter: row.delimiter,
    skip_rows: row.skip_rows,
    header: row.header,
    format: row.format_hint,
    sheets: [],
  };
}

/** Parse only explicitly edited decimal text, without filling in a missing stored value. */
export function parseCsvSkipRowsInput(text: string): number | null {
  if (text.length < 1 || text.length > 3 || /[^0-9]/.test(text)) return null;
  const value = Number(text);
  return value <= 100 ? value : null;
}

/** Replace editable values and retain every other validated stored option. */
export function buildCsvReparseOptions(
  stored: unknown,
  edits: { encoding: unknown; delimiter: unknown; header?: unknown; skip_rows?: unknown },
): CsvReparseOptions | null {
  const original = readCsvReparseOptions(stored);
  if (!original || !isEncoding(edits.encoding) || !isDelimiter(edits.delimiter)) return null;
  const header = Object.hasOwn(edits, 'header') ? edits.header : original.header;
  const skipRows = Object.hasOwn(edits, 'skip_rows') ? edits.skip_rows : original.skip_rows;
  if (typeof header !== 'boolean' || typeof skipRows !== 'number'
    || !Number.isFinite(skipRows) || !Number.isInteger(skipRows)
    || skipRows < 0 || skipRows > 100) return null;
  return { ...original, encoding: edits.encoding, delimiter: edits.delimiter, header, skip_rows: skipRows };
}

/** Compare all six validated wire fields, including retained options in a fresh response. */
export function csvReparseChanged(before: CsvReparseOptions, after: CsvReparseOptions): boolean {
  return before.encoding !== after.encoding || before.delimiter !== after.delimiter
    || before.skip_rows !== after.skip_rows || before.header !== after.header
    || before.format !== after.format || JSON.stringify(before.sheets) !== JSON.stringify(after.sheets);
}
