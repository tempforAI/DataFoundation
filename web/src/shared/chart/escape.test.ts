import { describe, expect, it } from 'vitest';

import { esc } from './escape';

describe('esc', () => {
  it('把可执行的标记转成文本', () => {
    expect(esc('<img src=x onerror=alert(1)>')).toBe('&lt;img src=x onerror=alert(1)&gt;');
    expect(esc(`"'&`)).toBe('&quot;&#39;&amp;');
  });

  it('空值输出空串,数字照常', () => {
    expect(esc(null)).toBe('');
    expect(esc(undefined)).toBe('');
    expect(esc(12.5)).toBe('12.5');
  });
});
