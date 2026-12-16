// 挂载、ConfigProvider(中文语言包、主题)、路由(13 §2.2)。
// 语言包用 ES 模块版路径,避免 type=module 工程里拿到包了一层的对象而退回英文(13 §2.1)。
import { ConfigProvider } from 'antd';
import zhCN from 'antd/es/locale/zh_CN';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { RouterProvider } from 'react-router';

import { createAppRouter } from './app/router';

const container = document.getElementById('root');
if (container === null) throw new Error('缺少挂载点 #root');

createRoot(container).render(
  <StrictMode>
    <ConfigProvider locale={zhCN}>
      <RouterProvider router={createAppRouter()} />
    </ConfigProvider>
  </StrictMode>,
);
