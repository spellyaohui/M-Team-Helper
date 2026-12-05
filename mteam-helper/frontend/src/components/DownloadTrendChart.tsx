import React, { lazy, Suspense } from 'react';
import { Spin } from 'antd';

const LazyLine = lazy(() =>
  import('@ant-design/plots').then((m) => ({ default: m.Line }))
);

export function DownloadTrendChart(props: React.ComponentProps<typeof LazyLine>) {
  return (
    <Suspense fallback={<Spin style={{ display: 'block', margin: '48px auto' }} />}>
      <LazyLine {...props} />
    </Suspense>
  );
}
