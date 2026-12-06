import type { HedgeFomc, HedgeParams, HedgeSignalRow } from "../../../apis/types";
import { dotted } from "../../../data/format";
import { cbDecay, count, fixed, kstDateTime, pct, periodBands } from "../../../data/hedgeView";
import TimeChart from "./TimeChart";
import type { TimeSeries } from "./TimeChart";
import styles from "./HedgeSection.module.css";

const cbSeries: TimeSeries<HedgeSignalRow>[] = [{ key: "h_cb", name: "h_cb", color: "#ff6675", value: (row) => row.h_cb, width: 1.8 }];

/** Fed FOMC 성명서 지표 h_cb의 채점 결과와 감쇠. */
export default function FomcPanel({
  rows,
  latest,
  params,
  fomc,
  error,
}: {
  rows: HedgeSignalRow[];
  latest: HedgeSignalRow | null;
  params: HedgeParams;
  fomc: HedgeFomc | null;
  error: string | null;
}) {
  const bands = periodBands(rows, params);
  const cap = fomc?.cap ?? params.cb_cap;
  const halfLife = fomc?.half_life_days ?? params.cb_half_life_days;
  const current = latest?.cb_doc_date ? fomc?.rows.find((row) => row.doc_date === latest.cb_doc_date) : undefined;
  const decay = cbDecay(latest?.cb_age ?? null, halfLife);
  return (
    <div className={styles.section}>
      <section className={styles.block}>
        <header>
          <div>
            <h3>FOMC 참고 지표 h_cb</h3>
            <p>성명서의 불안도 변화를 참고용으로 표시합니다. 전략 h의 장중 추가 헤지는 GDELT만 사용합니다.</p>
            <p>
              FOMC 성명서 영문 본문(표결 문단 제외)에서 LM 사전({fomc?.version ?? params.lm_version}) Negative∪Uncertainty 단어 비율의
              증가분을 씁니다. 발표 후 처음 오는 KRX 거래일 08:00 KST에 age 0으로 반영합니다.
            </p>
          </div>
        </header>
        <div className={styles.formula}>
          <code>LM_rate = LM 단어 출현 수 / 전체 단어 수, delta_LM = max(0, LM_rate(이번) − LM_rate(직전))</code>
          <code>
            h_cb = clip(delta_LM / {cap}, 0, 1) × 0.5^(age / {halfLife})
            {current && latest
              ? ` = ${fixed(current.h_cb_peak)} × 0.5^(${latest.cb_age ?? "—"} / ${halfLife}) = ${fixed(latest.h_cb)}`
              : ""}
          </code>
        </div>
        {latest && (
          <div className={styles.stats}>
            <div className={styles.stat}>
              <span>반영 중인 성명서</span>
              <strong>{latest.cb_doc_date ? dotted(latest.cb_doc_date) : "—"}</strong>
              <small>{current?.effective_date ? `${dotted(current.effective_date)} 반영` : "반영일 정보 없음"}</small>
            </div>
            <div className={styles.stat}>
              <span>경과 거래일 age</span>
              <strong>{latest.cb_age ?? "—"}</strong>
              <small>감쇠 계수 {fixed(decay)}</small>
            </div>
            <div className={styles.stat}>
              <span>h_cb 최대치 (age 0)</span>
              <strong>{fixed(current?.h_cb_peak)}</strong>
              <small>delta_LM {pct(current?.delta_lm, 2)}</small>
            </div>
            <div className={styles.stat}>
              <span>오늘 h_cb</span>
              <strong className={styles.highlight}>{fixed(latest.h_cb)}</strong>
              <small>{latest.flags.includes("cb_score_missing") ? "채점 없음 → h_cb = 0" : `반감기 ${halfLife}거래일`}</small>
            </div>
          </div>
        )}
      </section>
      <section className={styles.block}>
        <header>
          <div>
            <h3>h_cb 추이</h3>
            <p>LM 비율이 직전 성명서보다 오른 회의에서만 튀어 오르고 반감기 {halfLife}거래일로 줄어듭니다.</p>
          </div>
        </header>
        <TimeChart rows={rows} series={cbSeries} label="h_cb 추이" format={(value) => fixed(value, 2)} domain={[0, 1]} bands={bands} height={220} />
      </section>
      <section className={styles.block}>
        <header>
          <div>
            <h3>FOMC 성명서 채점</h3>
            <p>최신 성명서부터 보입니다. h_cb 최대치 = clip(delta_LM / {cap}, 0, 1).</p>
          </div>
        </header>
        {error && <p className={styles.error}>성명서 목록을 불러오지 못했습니다. {error}</p>}
        {fomc === null ? (
          !error && <p className={styles.state}>불러오는 중…</p>
        ) : fomc.rows.length === 0 ? (
          <p className={styles.state}>수집된 성명서가 없습니다.</p>
        ) : (
          <div className={`table-wrap ${styles.tableWrap}`}>
            <table className={`data-table ${styles.table}`}>
              <caption className="sr-only">FOMC 성명서별 LM 채점</caption>
              <thead>
                <tr>
                  <th>성명서 날짜</th>
                  <th>발표 (KST)</th>
                  <th>반영일</th>
                  <th>단어 수</th>
                  <th>LM 단어 수</th>
                  <th>LM 비율</th>
                  <th>증가분 delta</th>
                  <th>h_cb 최대치</th>
                  <th>원문</th>
                </tr>
              </thead>
              <tbody>
                {fomc.rows.map((row) => (
                  <tr key={row.doc_date} className={row.doc_date === latest?.cb_doc_date ? styles.highlight : ""}>
                    <td>{dotted(row.doc_date)}</td>
                    <td>{kstDateTime(row.release_utc)}</td>
                    <td>{row.effective_date ? dotted(row.effective_date) : "—"}</td>
                    <td>{count(row.word_count)}</td>
                    <td>{count(row.lm_count)}</td>
                    <td>{pct(row.lm_rate, 2)}</td>
                    <td>{pct(row.delta_lm, 2)}</td>
                    <td>{fixed(row.h_cb_peak)}</td>
                    <td>
                      {row.url ? (
                        <a href={row.url} target="_blank" rel="noreferrer">
                          보기
                        </a>
                      ) : (
                        "—"
                      )}
                    </td>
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
