import type { HedgeParams, HedgeSignalRow } from "../../../apis/types";
import { compactWon, fixed, pct, periodBands } from "../../../data/hedgeView";
import TimeChart from "./TimeChart";
import type { TimeSeries } from "./TimeChart";
import styles from "./HedgeSection.module.css";

const ratioSeries: TimeSeries<HedgeSignalRow>[] = [
  { key: "h", name: "h (장중 총 헤지비율)", color: "#ffb819", value: (row) => row.h, width: 2.2 },
  { key: "h_base", name: "h_base (기본 목표)", color: "#5795ff", value: (row) => row.h_base },
  { key: "h_news", name: "h_news (뉴스 경보)", color: "#ff6675", value: (row) => row.h_news, dashed: true },
  { key: "h_add", name: "h_add (장중 추가 비율)", color: "#49c99b", value: (row) => row.h_add },
];

const contractSeries: TimeSeries<HedgeSignalRow>[] = [
  { key: "n_base", name: "기본 이월 계약", color: "#49c99b", value: (row) => row.n_base, kind: "step", width: 2 },
  { key: "n_intraday", name: "장중 추가 계약", color: "#ffb819", value: (row) => row.n_intraday, kind: "bar" },
];

const spotSeries: TimeSeries<HedgeSignalRow>[] = [
  { key: "spot", name: "삼성전자 종가", color: "#b78cff", value: (row) => row.spot_close, width: 1.8 },
];

/** 전략 h의 헤지비율, 기본·추가 계약 수, 현물 종가 추이. */
export default function TrendPanel({ rows, params }: { rows: HedgeSignalRow[]; params: HedgeParams }) {
  const bands = periodBands(rows, params);
  const currentRows = rows.filter((row) => row.n_intraday != null);
  const currentBands = periodBands(currentRows, params);
  const maxContracts = Math.floor(params.shares_held / params.contract_multiplier);
  return (
    <div className={styles.section}>
      <section className={styles.block}>
        <header>
          <div>
            <h3>전략 h 장중 헤지비율</h3>
            <p>h는 기본 이월 계약과 장중 추가 계약을 합한 현물 대비 비율입니다. h_add는 장중 추가분만 표시합니다.</p>
          </div>
        </header>
        <TimeChart rows={currentRows} series={ratioSeries} label="장중 총·추가 헤지비율과 기본·뉴스 신호 추이" format={(value) => fixed(value, 2)} domain={[0, 1]} bands={currentBands} />
      </section>
      <section className={styles.block}>
        <header>
          <div>
            <h3>기본 이월 계약과 장중 추가 계약</h3>
            <p>
              기본 헤지에는 {pct(params.rebalance_band, 0)}p 밴드를 적용합니다. 장중 추가분은 현물 보유량의{" "}
              {pct(params.intraday_cap_ratio, 0)}까지 매도하고 당일 청산합니다.
            </p>
          </div>
        </header>
        <TimeChart rows={currentRows} series={contractSeries} label="기본 이월 및 장중 추가 매도 계약 수 추이" format={(value) => `${value}`} domain={[0, Math.max(1, maxContracts)]} bands={currentBands} height={200} />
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
