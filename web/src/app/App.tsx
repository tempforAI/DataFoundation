// 外壳(13 §2.2 app/):布局、导航、路由表由后续页面包按 13 §4 补齐;骨架期只有首页占位。
import { Layout, Typography } from 'antd';
import type { ReactElement } from 'react';

export function App(): ReactElement {
  return (
    <Layout style={{ minHeight: '100vh' }}>
      <Layout.Content style={{ padding: 24 }}>
        <Typography.Title level={1}>数据基座</Typography.Title>
      </Layout.Content>
    </Layout>
  );
}
