import type { HedgeParams, HedgeSignalRow } from "../../../apis/types";
import { dotted } from "../../../data/format";
import { count, fixed, gdeltStatusLabel, gdeltSummary, periodBands } from "../../../data/hedgeView";
import TimeChart from "./TimeChart";
import type { TimeSeries } from "./TimeChart";
import styles from "./HedgeSection.module.css";

const TABLE_ROWS = 60;

const pctSeries: TimeSeries<HedgeSignalRow>[] = [
  { key: "p_T", name: "p_T (톤 악화 백분위)", color: "#ff6675", value: (row) => row.p_T },
  { key: "p_V", name: "p_V (기사 비중 백분위)", color: "#5795ff", value: (row) => row.p_V, dashed: true },
  { key: "h_gdelt", name: "h_gdelt", color: "#ffb819", value: (row) => row.h_gdelt, width: 2.2 },
];

const volumeSeries: TimeSeries<HedgeSignalRow>[] = [
  { key: "cnt", name: "삼성전자 기사 수", color: "#5795ff", value: (row) => row.gdelt?.cnt, kind: "bar" },
  { key: "lvr", name: "lvr = log((cnt+1)/nrm)", color: "#49c99b", value: (row) => row.gdelt?.lvr, right: true },
];

const toneSeries: TimeSeries<HedgeSignalRow>[] = [
  { key: "tone", name: "평균 톤", color: "#b78cff", value: (row) => row.gdelt?.tone },
];

/** GDELT GKG 뉴스 지표 h_gdelt의 원천 집계와 백분위. */
export default function GdeltPanel({ rows, latest, params }: { rows: HedgeSignalRow[]; latest: HedgeSignalRow | null; params: HedgeParams }) {
  const bands = periodBands(rows, params);
  const summary = gdeltSummary(rows);
  const gate = params.gdelt_tone_threshold;
  const recent = rows.slice(-TABLE_ROWS).reverse();
  return (
    <div className={styles.section}>
      <section className={styles.block}>
        <header>
          <div>
            <h3>h_gdelt 계산</h3>
            <p>
              BigQuery GKG에서 직전 거래일 07:00 KST부터 당일 07:00 KST 직전까지 웹 기사를 집계하고, 직전 {params.pct_window}거래일
              대비 백분위를 구합니다.
            </p>
          </div>
        </header>
        <div className={styles.formula}>
          <code>lvr = log((cnt + 1) / nrm), p_T = pct_{params.pct_window}(−tone), p_V = pct_{params.pct_window}(lvr)</code>
          <code>
            h_gdelt = (max(0, p_T − {gate}) / {(1 - gate).toFixed(2)}) × p_V
            {latest ? ` = (max(0, ${fixed(latest.p_T)} − ${gate}) / ${(1 - gate).toFixed(2)}) × ${fixed(latest.p_V)} = ${fixed(latest.h_gdelt)}` : ""}
          </code>
        </div>
        <div className={styles.stats}>
          <div className={styles.stat}>
            <span>선택 기간 거래일</span>
            <strong>{summary.days}일</strong>
          </div>
          <div className={styles.stat}>
            <span>h_gdelt 발동 (&gt; 0)</span>
            <strong className={styles.highlight}>{summary.active}일</strong>
          </div>
          <div className={styles.stat}>
            <span>미수집 (h_gdelt = 0)</span>
            <strong className={summary.missing > 0 ? styles.warn : ""}>{summary.missing}일</strong>
          </div>
          <div className={styles.stat}>
            <span>삼성전자 기사 0건</span>
            <strong>{summary.zero}일</strong>
          </div>
        </div>
      </section>
      <section className={styles.block}>
        <header>
          <div>
            <h3>톤·기사량 백분위와 h_gdelt</h3>
            <p>p_T가 {gate}를 넘을 때만 h_gdelt가 생기고, p_V를 곱해 기사량이 많을수록 커집니다.</p>
          </div>
        </header>
        <TimeChart
          rows={rows}
          series={pctSeries}
          label="p_T, p_V, h_gdelt 추이"
          format={(value) => fixed(value, 2)}
          domain={[0, 1]}
          bands={bands}
          lines={[{ y: gate, label: `p_T 게이트 ${gate}`, color: "#ff6675" }]}
        />
      </section>
      <section className={styles.block}>
        <header>
          <div>
            <h3>기사 수와 전체 대비 비중</h3>
            <p>막대는 구간 내 삼성전자 기사 수(cnt), 선은 전체 웹 기사 대비 로그 비중(lvr, 오른쪽 축)입니다.</p>
          </div>
        </header>
        <TimeChart
          rows={rows}
          series={volumeSeries}
          label="GDELT 삼성전자 기사 수와 lvr 추이"
          format={(value) => count(value)}
          rightFormat={(value) => value.toFixed(1)}
          domain={[0, "auto"]}
          rightDomain={["auto", "auto"]}
          bands={bands}
          height={220}
        />
      </section>
      <section className={styles.block}>
        <header>
          <div>
            <h3>평균 톤</h3>
            <p>유효 톤이 있는 매칭 기사의 V2Tone 평균입니다. 낮을수록 부정적이며 p_T는 −tone의 백분위입니다.</p>
          </div>
        </header>
        <TimeChart rows={rows} series={toneSeries} label="GDELT 평균 톤 추이" format={(value) => value.toFixed(1)} domain={["auto", "auto"]} bands={bands} lines={[{ y: 0, label: "0" }]} height={200} />
      </section>
      <section className={styles.block}>
        <header>
          <div>
            <h3>최근 거래일 집계</h3>
            <p>선택 기간의 최근 {Math.min(TABLE_ROWS, rows.length)}거래일입니다.</p>
          </div>
        </header>
        {recent.length === 0 ? (
          <p className={styles.state}>이 기간에 집계가 없습니다.</p>
        ) : (
          <div className={`table-wrap ${styles.tableWrap}`}>
            <table className={`data-table ${styles.table}`}>
              <caption className="sr-only">거래일별 GDELT 집계</caption>
              <thead>
                <tr>
                  <th>거래일</th>
                  <th>상태</th>
                  <th>시간봉</th>
                  <th>기사 수</th>
                  <th>전체 기사</th>
                  <th>톤</th>
                  <th>lvr</th>
                  <th>p_T</th>
                  <th>p_V</th>
                  <th>h_gdelt</th>
                </tr>
              </thead>
              <tbody>
                {recent.map((row) => (
                  <tr key={row.date}>
                    <td>{dotted(row.date)}</td>
                    <td className={(row.gdelt?.status ?? "missing") === "missing" ? styles.warn : ""}>{gdeltStatusLabel(row.gdelt?.status)}</td>
                    <td>{row.gdelt?.hours_present ?? "—"}</td>
                    <td>{count(row.gdelt?.cnt)}</td>
                    <td>{count(row.gdelt?.nrm)}</td>
                    <td>{fixed(row.gdelt?.tone, 2)}</td>
                    <td>{fixed(row.gdelt?.lvr, 2)}</td>
                    <td>{fixed(row.p_T)}</td>
                    <td>{fixed(row.p_V)}</td>
                    <td className={(row.h_gdelt ?? 0) > 0 ? styles.highlight : ""}>{fixed(row.h_gdelt)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
