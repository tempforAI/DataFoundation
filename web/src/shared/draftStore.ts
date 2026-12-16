// 未保存草稿的临时存放(13 §3.4 第 2 条;工程守卫第 4 条:sessionStorage 只允许出现在本文件)。
// 只存 SQL 控制台标签文本与语义编辑器的 YAML 文本;同一标签页内有效,取回即删。
// 表单、凭证输入、查询结果一律不写浏览器存储(《15》§4.4)。

export type DraftEditor = 'sql' | 'semantic';

export function draftKey(tenantId: string, userId: string, editor: DraftEditor): string {
  return `df.draft.${tenantId}.${userId}.${editor}`;
}

export function saveDraft(tenantId: string, userId: string, editor: DraftEditor, text: string): void {
  sessionStorage.setItem(draftKey(tenantId, userId, editor), text);
}

/** 取回并立即删除(恢复后不留痕)。 */
export function takeDraft(tenantId: string, userId: string, editor: DraftEditor): string | null {
  const key = draftKey(tenantId, userId, editor);
  const text = sessionStorage.getItem(key);
  sessionStorage.removeItem(key);
  return text;
}
