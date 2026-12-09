import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { TradingController } from "../useTradingPage";
import Icon from "../../../components/common/Icon";
import { SERIES_COLORS, axisProps, tooltipStyle } from "../../reports/components/chartTheme";
import styles from "./JudgmentPanel.module.css";

/** 운용 중인 전략이 설명하는 현재 판단. 전략이 구역을 정해 내려주고 화면은 그대로 그린다. */
export default function JudgmentPanel({ ctl }: { ctl: TradingController }) {
  const { running, status, detail } = ctl;
  // 차트 선과 이름이 같은 항목에는 그 선의 설명을 툴팁으로 붙인다.
  const descriptions = new Map((detail.data?.chart_lines ?? []).map((line) => [line.label, line.description]));
  const sections = running ? (status.data?.judgment?.sections ?? []) : [];
  const chart = running ? status.data?.judgment?.chart : undefined;
  const chartRows = chart?.x.map((date, index) => ({
    date,
    ...Object.fromEntries(chart.series.map((item) => [item.name, item.values[index]])),
  }));
  const percent = (value: number) => `${(value * 100).toFixed(0)}%`;
  return (
    <section className={`panel ${styles.judgment}`} aria-labelledby="judgment-title">
      <div className="section-head">
        <h2 id="judgment-title">현재 판단</h2>
        <span className={styles.hint}>
          {sections.length > 0 ? "봉이 마감되거나 가격이 바뀔 때 갱신됩니다" : "운용 중인 전략의 판단이 여기에 표시됩니다"}
        </span>
      </div>
      {sections.length > 0 && (
        <div className={`${styles.sections} ${sections.length === 4 ? styles.four : ""}`}>
          {sections.map((section) => (
            <article key={section.title} className={styles.section}>
              <header>
                <span>{section.title}</span>
                <strong className={styles[section.tone]}>{section.headline}</strong>
              </header>
              <dl>
                {section.rows.map(([name, value]) => (
                  <div key={name}>
                    <dt>
                      {name}
                      {descriptions.has(name) && (
                        <span className={styles.info} tabIndex={0} role="img" aria-label={`${name} 설명`}>
                          <Icon name="info" size={12} />
                          <span role="tooltip" className={styles.tip}>
                            {descriptions.get(name)}
                          </span>
                        </span>
                      )}
                    </dt>
                    <dd>{value}</dd>
                  </div>
                ))}
              </dl>
            </article>
          ))}
        </div>
      )}
      {chart && chartRows && (
        <div className={styles.chart} role="img" aria-label={chart.title}>
          <span className={styles.chartTitle}>{chart.title}</span>
          <ResponsiveContainer width="100%" height={220}>
            <LineChart data={chartRows} margin={{ top: 8, right: 16, bottom: 0, left: 0 }}>
              <CartesianGrid stroke="#20242c" vertical={false} />
              <XAxis dataKey="date" tickFormatter={(day: string) => day.slice(5).replace("-", ".")} minTickGap={32} {...axisProps} />
              <YAxis width={44} tickFormatter={percent} domain={[0, 1]} {...axisProps} />
              <Tooltip
                {...tooltipStyle}
                labelFormatter={(day) => String(day).replaceAll("-", ".")}
                formatter={(value) => (typeof value === "number" ? `${(value * 100).toFixed(1)}%` : "—")}
              />
              <Legend wrapperStyle={{ fontSize: 12 }} />
              {chart.series.map((item, index) => (
                <Line
                  key={item.name}
                  type="stepAfter"
                  dataKey={item.name}
                  stroke={SERIES_COLORS[index]}
                  strokeWidth={index === 0 ? 2.5 : 1.5}
                  strokeDasharray={index === 0 ? undefined : "5 4"}
                  dot={false}
                  isAnimationActive={false}
                />
              ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}
    </section>
  );
}
