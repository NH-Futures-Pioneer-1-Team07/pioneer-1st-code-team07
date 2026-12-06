import { Bar, CartesianGrid, ComposedChart, Legend, Line, ReferenceArea, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { PeriodBand } from "../../../data/hedgeView";
import { axisProps, tooltipStyle } from "../../reports/components/chartTheme";
import styles from "./TimeChart.module.css";

export interface TimeSeries<T> {
  key: string;
  name: string;
  color: string;
  value: (row: T) => number | null | undefined;
  kind?: "line" | "step" | "bar";
  width?: number;
  dashed?: boolean;
  /** 오른쪽 축에 그린다. */
  right?: boolean;
}

const BAND_FILL: Record<PeriodBand["id"], string> = { train: "#5795ff", validation: "#49c99b" };
const shortDay = (day: string) => day.slice(2).replaceAll("-", ".");

/** 날짜 축 공통 차트. 기준 설정·적용 구간을 옅게 칠하고 기준선을 그린다. */
export default function TimeChart<T extends { date: string }>({
  rows,
  series,
  label,
  format,
  rightFormat,
  domain,
  rightDomain,
  bands = [],
  lines = [],
  height = 260,
}: {
  rows: T[];
  series: TimeSeries<T>[];
  label: string;
  format: (value: number) => string;
  rightFormat?: (value: number) => string;
  domain?: [number | "auto", number | "auto"];
  rightDomain?: [number | "auto", number | "auto"];
  bands?: PeriodBand[];
  lines?: { y: number; label: string; color?: string; right?: boolean }[];
  height?: number;
}) {
  if (rows.length === 0) return <p className={styles.empty}>이 기간에 표시할 신호가 없습니다.</p>;
  const hasRight = series.some((item) => item.right);
  const show = (value: unknown, name: unknown) => {
    const item = series.find((entry) => entry.name === name);
    if (typeof value !== "number") return "—";
    return item?.right && rightFormat ? rightFormat(value) : format(value);
  };
  return (
    <div role="img" aria-label={label} className={styles.chart}>
      <ResponsiveContainer width="100%" height={height}>
        <ComposedChart data={rows} margin={{ top: 8, right: hasRight ? 0 : 16, bottom: 0, left: 0 }}>
          <CartesianGrid stroke="#20242c" vertical={false} />
          <XAxis dataKey="date" tickFormatter={shortDay} minTickGap={32} {...axisProps} />
          <YAxis yAxisId="left" width={56} tickFormatter={format} domain={domain} {...axisProps} />
          {hasRight && (
            <YAxis yAxisId="right" orientation="right" width={48} tickFormatter={rightFormat ?? format} domain={rightDomain} {...axisProps} />
          )}
          {bands.map((band) => (
            <ReferenceArea
              key={band.id}
              yAxisId="left"
              x1={band.x1}
              x2={band.x2}
              fill={BAND_FILL[band.id]}
              fillOpacity={0.05}
              stroke="none"
              label={{ value: band.label, position: "insideTopLeft", fill: "#9299a4", fontSize: 11 }}
            />
          ))}
          {lines.map((line) => (
            <ReferenceLine
              key={`${line.label}-${line.y}`}
              yAxisId={line.right ? "right" : "left"}
              y={line.y}
              stroke={line.color ?? "#ffffff50"}
              strokeDasharray="4 4"
              label={{ value: line.label, position: "insideBottomRight", fill: line.color ?? "#9299a4", fontSize: 11 }}
            />
          ))}
          <Tooltip {...tooltipStyle} labelFormatter={(day) => String(day).replaceAll("-", ".")} formatter={show} />
          <Legend wrapperStyle={{ fontSize: 12 }} />
          {series.map((item) =>
            item.kind === "bar" ? (
              <Bar
                key={item.key}
                yAxisId={item.right ? "right" : "left"}
                dataKey={item.value}
                name={item.name}
                fill={item.color}
                fillOpacity={0.55}
                isAnimationActive={false}
              />
            ) : (
              <Line
                key={item.key}
                yAxisId={item.right ? "right" : "left"}
                type={item.kind === "step" ? "stepAfter" : "linear"}
                dataKey={item.value}
                name={item.name}
                stroke={item.color}
                strokeWidth={item.width ?? 1.5}
                strokeDasharray={item.dashed ? "5 4" : undefined}
                dot={false}
                connectNulls={false}
                isAnimationActive={false}
              />
            ),
          )}
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  );
}
