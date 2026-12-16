// ECharts 提示框会把 formatter 返回的字符串按 HTML 解析(13 §2.5 第 2 条):
// 凡是返回字符串的 formatter,拼进去的每段数据都先过 esc()。工程守卫要求 formatter 所在文件引入本函数。
import { format } from 'echarts/core';

export function esc(value: unknown): string {
  return format.encodeHTML(value === null || value === undefined ? '' : String(value));
}
