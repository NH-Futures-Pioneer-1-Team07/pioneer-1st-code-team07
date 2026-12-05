import type { HedgeParams, HedgeSignalRow } from "../../../apis/types";
import { formatNumber } from "../../../data/format";
import { compactWon, fixed, periodBands } from "../../../data/hedgeView";
import TimeChart from "./TimeChart";
import type { TimeSeries } from "./TimeChart";
import styles from "./HedgeSection.module.css";

const ratioSeries: TimeSeries<HedgeSignalRow>[] = [
  { key: "h", name: "h (최종)", color: "#ffb819", value: (row) => row.h, width: 2.2 },
  { key: "h_mkt", name: "h_mkt", color: "#5795ff", value: (row) => row.h_mkt },
  { key: "h_alt", name: "h_alt", color: "#ff6675", value: (row) => row.h_alt, dashed: true },
];

const contractSeries: TimeSeries<HedgeSignalRow>[] = [
  { key: "N_target", name: "N_target (매도 계약)", color: "#49c99b", value: (row) => row.N_target, kind: "step", width: 2 },
];

const spotSeries: TimeSeries<HedgeSignalRow>[] = [
  { key: "spot", name: "삼성전자 종가", color: "#b78cff", value: (row) => row.spot_close, width: 1.8 },
];

/** 최종 헤지비율과 두 구성 요소, 목표 계약 수, 현물 종가의 추이. */
export default function TrendPanel({ rows, params }: { rows: HedgeSignalRow[]; params: HedgeParams }) {
  const bands = periodBands(rows, params);
  const maxContracts = Math.ceil(params.shares_held / params.contract_multiplier);
  return (
    <div className={styles.section}>
      <section className={styles.block}>
        <header>
          <div>
            <h3>헤지비율 h = max(h_mkt, h_alt)</h3>
            <p>노란 선이 두 경보 중 큰 값입니다. 기준 설정({params.train_start.slice(0, 7)}~{params.train_end.slice(0, 7)}, σ_target 계산)·적용 구간을 옅게 칠했습니다.</p>
          </div>
        </header>
        <TimeChart rows={rows} series={ratioSeries} label="h, h_mkt, h_alt 추이" format={(value) => fixed(value, 2)} domain={[0, 1]} bands={bands} />
      </section>
      <section className={styles.block}>
        <header>
          <div>
            <h3>목표 매도 계약 수 N_target</h3>
            <p>
              h × {formatNumber(params.shares_held)}주 ÷ {params.contract_multiplier}주를 반올림하고, 마지막으로 계약 수를 바꾼 날의 h와 차이가 밴드{" "}
              {params.rebalance_band.toFixed(2)} 미만이면 직전 계약 수를 유지합니다. 최대 {maxContracts}계약.
            </p>
          </div>
        </header>
        <TimeChart rows={rows} series={contractSeries} label="목표 매도 계약 수 추이" format={(value) => `${value}`} domain={[0, maxContracts]} bands={bands} height={200} />
      </section>
      <section className={styles.block}>
        <header>
          <div>
            <h3>삼성전자 현물 종가</h3>
            <p>FinanceDataReader 일봉. 해당 거래일 종가가 아직 없으면 비어 있습니다.</p>
          </div>
        </header>
        <TimeChart rows={rows} series={spotSeries} label="삼성전자 현물 종가 추이" format={compactWon} domain={["auto", "auto"]} bands={bands} height={220} />
      </section>
    </div>
  );
}
