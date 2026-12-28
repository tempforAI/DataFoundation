import type { components } from '../../api/schema';

type FileVersionResult = components['schemas']['FileVersionResponse'];
type Choice = components['schemas']['SheetChoice'];

export type LandingPlan = { sheets: Choice[]; error: string | null };

/** A selectable sheet was actually parsed and carries its returned column array. */
export function parsedSheet(sheet: Record<string, unknown>): boolean {
  return sheet.selected === true && Array.isArray(sheet.columns) && sheet.columns.every(
    (col: unknown) => typeof col === 'object' && col !== null && !Array.isArray(col) &&
      'name' in col && typeof col.name === 'string' && col.name.trim() !== '',
  );
}

/** A preview contains every selected, currently returned sheet, or no submission at all. */
export function landingPlan(file: FileVersionResult, choices: Record<string, string>): LandingPlan {
  const entries = Object.entries(choices);
  if (!Array.isArray(file.sheets)) return { sheets: [], error: '未返回完整工作表信息，请刷新后重新核对。' };
  if (entries.length === 0) return { sheets: [], error: null };
  if (entries.length > 20) return { sheets: [], error: '一次只能选择 1–20 张工作表，请重新核对全部选择。' };
  const names = new Set<string>();
  const sheets: Choice[] = [];
  for (const [name, tableName] of entries) {
    const current = file.sheets.filter((sheet) => sheet.name === name);
    const returned = current[0];
    if (current.length !== 1 || !returned || !parsedSheet(returned)) {
      return { sheets: [], error: '所选工作表已不在当前版本中，请重新核对全部选择。' };
    }
    if (!/^[a-z][a-z0-9_]{0,62}$/.test(tableName) || tableName.startsWith('df_')) {
      return { sheets: [], error: '请为每张所选工作表填写合法逻辑表名：以小写字母开头，仅含小写字母、数字或下划线，最多 63 字符，不能以 df_ 开头。' };
    }
    if (names.has(tableName)) return { sheets: [], error: '逻辑表名不能重复，请重新核对全部选择。' };
    names.add(tableName);
    sheets.push({ name, table_name: tableName });
  }
  if (file.format === 'csv' && (sheets.length !== 1 || sheets[0]?.name !== 'CSV')) {
    return { sheets: [], error: 'CSV 仅支持当前返回的 CSV 工作表，请重新核对全部选择。' };
  }
  if (file.format !== 'csv' && file.format !== 'xlsx') {
    return { sheets: [], error: '当前文件格式不支持落地。' };
  }
  // Only after validating every selected mapping, emit it in the returned workbook order.
  const ordered = file.sheets.flatMap(sheet => {
    const choice = sheets.find(row => row.name === sheet.name);
    return choice ? [choice] : [];
  });
  if (ordered.length !== entries.length) return { sheets: [], error: '所选工作表已不在当前版本中，请重新核对全部选择。' };
  return { sheets: ordered, error: null };
}
