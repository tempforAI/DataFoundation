// 冒烟:页面能打开,且加载过程只访问本站(13-01:不访问任何外部域名)。
import { expect, test } from '@playwright/test';

test('首页可打开且不访问外部域名', async ({ page }) => {
  const foreign: string[] = [];
  page.on('request', (request) => {
    const url = new URL(request.url());
    if (url.hostname !== '127.0.0.1') foreign.push(url.hostname);
  });
  await page.goto('./');
  await expect(page.getByRole('heading', { name: '数据基座' })).toBeVisible();
  expect(foreign).toEqual([]);
});
