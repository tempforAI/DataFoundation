import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { App } from './App';

describe('App', () => {
  it('渲染首页标题', () => {
    render(<App />);
    expect(screen.getByRole('heading', { name: '数据基座' })).toBeTruthy();
  });
});
