// 路由表(13 §2.1:react-router 7 `createBrowserRouter`,basename "/app";13 §4.2)。
import { createBrowserRouter } from 'react-router';

import { App } from './App';

export function createAppRouter(): ReturnType<typeof createBrowserRouter> {
  return createBrowserRouter([{ path: '/', element: <App /> }], { basename: '/app' });
}
