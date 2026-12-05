import { lazy, Suspense, useMemo, useState, type ReactNode } from 'react';
import { Card, Col, Empty, Row, Segmented, Spin, theme } from 'antd';
import { useTheme } from '../context/ThemeContext';
import { themeSeed } from '../theme';

const LazyLine = lazy(() => import('@ant-design/plots').then((m) => ({ default: m.Line })));
const LazyColumn = lazy(() => import('@ant-design/plots').then((m) => ({ default: m.Column })));
const LazyPie = lazy(() => import('@ant-design/plots').then((m) => ({ default: m.Pie })));

export interface ChartPoint {
  label: string;
  series: string;
  count: number;
  size_gb: number;
}

export interface ChartStats {
  daily: ChartPoint[];
  by_account: ChartPoint[];
  by_discount: ChartPoint[];
  by_source: ChartPoint[];
  account_traffic: ChartPoint[];
}

type Metric = 'count' | 'size_gb';

const OUTCOMES = ['下载中', '做种', '失败', '已删除', '其他'];

function ChartBox({ children }: { children: ReactNode }) {
  return (
    <Suspense fallback={<Spin style={{ display: 'block', margin: '72px auto' }} />}>
      <div style={{ height: 280 }}>{children}</div>
    </Suspense>
  );
}

function withValue(rows: ChartPoint[], metric: Metric) {
  return rows.map((row) => ({
    label: row.label,
    series: row.series,
    value: metric === 'count' ? row.count : row.size_gb,
  }));
}

function formatValue(metric: Metric, value: number) {
  return metric === 'count' ? `${value} 个` : `${value} GB`;
}

export function DashboardCharts({ stats }: { stats: ChartStats }) {
  const { token } = theme.useToken();
  const { isDarkMode } = useTheme();
  const [metric, setMetric] = useState<Metric>('count');
  const real = theme.getDesignToken({
    algorithm: isDarkMode ? theme.darkAlgorithm : theme.defaultAlgorithm,
    token: themeSeed,
  });
  const plotTheme = isDarkMode ? 'dark' : 'light';
  const outcomeScale = {
    color: {
      domain: OUTCOMES,
      range: [real.colorPrimary, real.colorSuccess, real.colorError, real.colorWarning, real.colorInfo],
    },
  };
  const axis = {
    x: { labelFill: real.colorTextSecondary, title: false },
    y: { labelFill: real.colorTextSecondary, title: false },
  };
  const legend = { color: { itemLabelFill: real.colorText } };
  const tooltip = {
    items: [{ channel: 'y', valueFormatter: (value: number) => formatValue(metric, value) }],
  };

  const daily = useMemo(() => {
    const rows = withValue(stats.daily || [], metric).map((row) => ({
      ...row,
      label: row.label.length >= 10 ? row.label.slice(5) : row.label,
    }));
    return rows;
  }, [stats.daily, metric]);
  const dailyDomain = useMemo(() => [...new Set(daily.map((row) => row.label))], [daily]);
  const byAccount = useMemo(() => withValue(stats.by_account || [], metric), [stats.by_account, metric]);
  const byDiscount = useMemo(
    () => withValue(stats.by_discount || [], metric).filter((row) => row.value > 0),
    [stats.by_discount, metric],
  );
  const bySource = useMemo(
    () => withValue(stats.by_source || [], metric).filter((row) => row.value > 0),
    [stats.by_source, metric],
  );
  const traffic = useMemo(
    () => (stats.account_traffic || []).map((row) => ({
      label: row.label,
      series: row.series,
      value: row.size_gb,
    })),
    [stats.account_traffic],
  );

  return (
    <>
      <Card
        className="modern-card"
        variant="borderless"
        style={{ marginBottom: 24, background: token.colorBgContainer }}
        title={<span style={{ color: token.colorTextHeading }}>近 14 天 · 按结果</span>}
        extra={
          <Segmented
            value={metric}
            onChange={(value) => setMetric(value as Metric)}
            options={[
              { label: '数量', value: 'count' },
              { label: '体积', value: 'size_gb' },
            ]}
          />
        }
      >
        <ChartBox>
          <LazyLine
            data={daily}
            xField="label"
            yField="value"
            colorField="series"
            smooth
            theme={plotTheme}
            scale={{ ...outcomeScale, x: { domain: dailyDomain } }}
            axis={axis}
            legend={legend}
            tooltip={tooltip}
          />
        </ChartBox>
      </Card>

      <Row gutter={[24, 24]} style={{ marginBottom: 24 }}>
        <Col xs={24} lg={12}>
          <Card
            className="modern-card"
            variant="borderless"
            style={{ background: token.colorBgContainer }}
            title={<span style={{ color: token.colorTextHeading }}>账号 · 结果</span>}
          >
            {byAccount.length === 0 ? <Empty description="还没有下载记录" /> : (
              <ChartBox>
                <LazyColumn
                  data={byAccount}
                  xField="label"
                  yField="value"
                  colorField="series"
                  group
                  theme={plotTheme}
                  scale={outcomeScale}
                  axis={axis}
                  legend={legend}
                  tooltip={tooltip}
                />
              </ChartBox>
            )}
          </Card>
        </Col>
        <Col xs={24} lg={6}>
          <Card
            className="modern-card"
            variant="borderless"
            style={{ background: token.colorBgContainer }}
            title={<span style={{ color: token.colorTextHeading }}>促销</span>}
          >
            {byDiscount.length === 0 ? <Empty description="还没有下载记录" /> : (
              <ChartBox>
                <LazyPie
                  data={byDiscount}
                  angleField="value"
                  colorField="label"
                  theme={plotTheme}
                  legend={legend}
                  tooltip={tooltip}
                />
              </ChartBox>
            )}
          </Card>
        </Col>
        <Col xs={24} lg={6}>
          <Card
            className="modern-card"
            variant="borderless"
            style={{ background: token.colorBgContainer }}
            title={<span style={{ color: token.colorTextHeading }}>来源</span>}
          >
            {bySource.length === 0 ? <Empty description="还没有下载记录" /> : (
              <ChartBox>
                <LazyColumn
                  data={bySource}
                  xField="label"
                  yField="value"
                  colorField="label"
                  theme={plotTheme}
                  axis={axis}
                  legend={false}
                  tooltip={tooltip}
                />
              </ChartBox>
            )}
          </Card>
        </Col>
      </Row>

      <Card
        className="modern-card"
        variant="borderless"
        style={{ marginBottom: 24, background: token.colorBgContainer }}
        title={<span style={{ color: token.colorTextHeading }}>站点上传 / 下载</span>}
      >
        {traffic.length === 0 ? <Empty description="还没有账号" /> : (
          <ChartBox>
            <LazyColumn
              data={traffic}
              xField="label"
              yField="value"
              colorField="series"
              group
              theme={plotTheme}
              scale={{
                color: {
                  domain: ['上传', '下载'],
                  range: [real.colorSuccess, real.colorPrimary],
                },
              }}
              axis={axis}
              legend={legend}
              tooltip={{
                items: [{ channel: 'y', valueFormatter: (value: number) => `${value} GB` }],
              }}
            />
          </ChartBox>
        )}
      </Card>
    </>
  );
}
