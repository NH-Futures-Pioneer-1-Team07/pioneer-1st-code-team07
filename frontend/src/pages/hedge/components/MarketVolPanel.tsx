import type { HedgeParams, HedgeSignalRow } from "../../../apis/types";
import { dotted, formatNumber } from "../../../data/format";
import { fixed, pct, periodBands } from "../../../data/hedgeView";
import TimeChart from "./TimeChart";
import type { TimeSeries } from "./TimeChart";
import styles from "./HedgeSection.module.css";

const sigmaSeries: TimeSeries<HedgeSignalRow>[] = [
  { key: "sigma_prev", name: "σ (EWMA 연율화)", color: "#5795ff", value: (row) => row.sigma_prev, width: 1.8 },
  { key: "sigma_target", name: "σ_target", color: "#ffb819", value: (row) => row.sigma_target, dashed: true },
];

const hSeries: TimeSeries<HedgeSignalRow>[] = [{ key: "h_base", name: "h_base", color: "#5795ff", value: (row) => row.h_base, width: 1.8 }];

/** 가격 변동성 타게팅 h_base의 입력과 결과. */
export default function MarketVolPanel({ rows, latest, params }: { rows: HedgeSignalRow[]; latest: HedgeSignalRow | null; params: HedgeParams }) {
  const bands = periodBands(rows, params);
  const ratio = latest?.sigma_prev && latest.sigma_target !== null ? latest.sigma_target / latest.sigma_prev : null;
  return (
    <div className={styles.section}>
      <section className={styles.block}>
        <header>
          <div>
            <h3>h_base 계산</h3>
            <p>직전 거래일까지의 종가로 RiskMetrics EWMA 변동성을 구합니다. 기본 이월 계약에는 {pct(params.rebalance_band, 0)}p 밴드를 적용합니다.</p>
          </div>
        </header>
        <div className={styles.formula}>
          <code>r[t] = log(close[t] / close[t-1])</code>
          <code>
            v[t-1] = {params.ewma_lambda} × v[t-2] + {(1 - params.ewma_lambda).toFixed(2)} × r[t-1]², σ = √(252 × v[t-1])
          </code>
          <code>σ_target = √252 × stdev({params.train_start.slice(0, 4)}~{params.train_end.slice(0, 4)} 일수익률), 기준 설정 구간으로 고정</code>
          <code>
            h_base = clip(1 − σ_target / σ, 0, 1)
            {latest ? ` = clip(1 − ${fixed(latest.sigma_target)} / ${fixed(latest.sigma_prev)}, 0, 1) = ${fixed(latest.h_base)}` : ""}
          </code>
        </div>
        {latest && (
          <div className={styles.stats}>
            <div className={styles.stat}>
              <span>σ (직전 거래일 EWMA)</span>
              <strong>{pct(latest.sigma_prev)}</strong>
              <small>λ = {params.ewma_lambda}</small>
            </div>
            <div className={styles.stat}>
              <span>σ_target (목표변동성)</span>
              <strong>{pct(latest.sigma_target)}</strong>
              <small>σ_target / σ = {fixed(ratio)}</small>
            </div>
            <div className={styles.stat}>
              <span>h_base</span>
              <strong className={styles.highlight}>{fixed(latest.h_base)}</strong>
              <small>{latest.flags.includes("mkt_warmup") ? "변동성 예열 중이라 h_base 없음" : "σ가 목표보다 클수록 커집니다"}</small>
            </div>
            <div className={styles.stat}>
              <span>사용한 종가</span>
              <strong>{latest.spot_close_prev === null ? "—" : `${formatNumber(latest.spot_close_prev)}원`}</strong>
              <small>{dotted(latest.date)} 결정의 직전 거래일 종가</small>
            </div>
          </div>
        )}
      </section>
      <section className={styles.block}>
        <header>
          <div>
            <h3>변동성 σ vs 목표변동성 σ_target</h3>
            <p>σ가 σ_target 아래면 h_base = 0, 위로 벌어질수록 헤지비율이 커집니다.</p>
          </div>
        </header>
        <TimeChart rows={rows} series={sigmaSeries} label="EWMA 변동성과 목표변동성 추이" format={(value) => pct(value)} domain={[0, "auto"]} bands={bands} />
      </section>
      <section className={styles.block}>
        <header>
          <div>
            <h3>h_base 추이</h3>
          </div>
        </header>
        <TimeChart rows={rows} series={hSeries} label="h_base 추이" format={(value) => fixed(value, 2)} domain={[0, 1]} bands={bands} height={200} />
      </section>
    </div>
  );
}
