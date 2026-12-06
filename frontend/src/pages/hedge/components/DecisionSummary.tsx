import type { HedgeOverview } from "../../../apis/types";
import { dotted } from "../../../data/format";
import {
  contractChange,
  fixed,
  flagLabel,
  isWarnFlag,
  kstDateTime,
  pct,
  signedInt,
} from "../../../data/hedgeView";
import styles from "./DecisionSummary.module.css";

/** 가장 최근 거래일의 헤지 결정과 구성 요소. */
export default function DecisionSummary({ overview, error }: { overview: HedgeOverview | null; error: string | null }) {
  if (overview === null) {
    return (
      <section className={`panel ${styles.panel}`} aria-live="polite">
        <p className={styles.state}>{error ? `헤지 신호를 불러오지 못했습니다. ${error}` : "불러오는 중…"}</p>
      </section>
    );
  }
  const { latest, previous, params, contract } = overview;
  if (latest === null) {
    return (
      <section className={`panel ${styles.panel}`}>
        <div className="section-head">
          <div>
            <h2>오늘의 결정</h2>
            <p>기준 시각 {kstDateTime(overview.as_of)}</p>
          </div>
        </div>
        <p className={styles.state}>아직 계산된 헤지 신호가 없습니다. 데이터 상태에서 수집 작업 결과를 확인하세요.</p>
      </section>
    );
  }
  const change = contractChange(latest, previous);
  const hasIntradaySignal = latest.n_intraday != null;
  const bandHold = latest.flags.includes("band_hold");
  const intradayNote = `보유량의 ${pct(params.intraday_cap_ratio, 0)} 상한 · 당일 청산`;
  const components = [
    { key: "h", label: "장중 총 헤지비율", note: "기본 계약 + 장중 추가 계약", value: latest.h },
    { key: "h_mkt", label: "h_mkt", note: "기본 EWMA 목표비율", value: latest.h_mkt },
    { key: "h_gdelt", label: "h_gdelt", note: "전일 대비 톤 급락", value: latest.h_gdelt },
    { key: "h_cb", label: "h_cb", note: "FOMC 참고 전용", value: latest.h_cb },
  ];

  return (
    <section className={`panel ${styles.panel}`} aria-labelledby="hedge-decision-title">
      <div className="section-head">
        <div>
          <h2 id="hedge-decision-title">오늘의 결정</h2>
          <p>
            {dotted(latest.date)} 08:00 KST 결정 · 기준 시각 {kstDateTime(overview.as_of)}
          </p>
        </div>
        <div className={styles.badges}>
          {contract && (
            <span className="badge">
              보유 근월물 {contract.label} · 만기 {dotted(contract.expiry)}
            </span>
          )}
          <span className="badge">현물 {params.shares_held.toLocaleString("ko-KR")}주 · 계약당 {params.contract_multiplier}주</span>
        </div>
      </div>
      {error && <p className={styles.error}>최신 값을 불러오지 못했습니다. {error}</p>}

      {hasIntradaySignal ? (
        <div className={styles.hero}>
          <article className={`${styles.tile} ${styles.main}`}>
            <span>기본 이월 헤지</span>
            <strong>{latest.n_base == null ? "—" : `${latest.n_base}계약`}</strong>
            <small>{change === null ? "h_mkt로 산출" : `직전 ${dotted(previous!.date)} 대비 ${signedInt(change)}계약`}</small>
          </article>
          <article className={`${styles.tile} ${styles.main}`}>
            <span>장중 추가 헤지</span>
            <strong>{latest.n_intraday}계약</strong>
            <small>{intradayNote}</small>
          </article>
          <div className={styles.components}>
            {components.map((item) => (
              <article key={item.key} className={styles.tile}>
                <span>{item.label}</span>
                <strong>{item.key === "h" ? pct(item.value) : fixed(item.value)}</strong>
                <small>{item.note}</small>
              </article>
            ))}
          </div>
        </div>
      ) : (
        <p className={styles.note}>이전 방식의 매도 목표 {latest.N_target ?? "—"}계약 · 기본·장중 추가 계약 수는 현행 신호에 표시됩니다.</p>
      )}

      {hasIntradaySignal && bandHold && (
        <p className={styles.note}>
          마지막으로 적용한 h_mkt와의 차이가 밴드 {pct(params.rebalance_band, 0)}p 미만이라 기본 이월 계약 수를 유지합니다.
        </p>
      )}
      {latest.cb_doc_date && (
        <p className={styles.note}>
          참고용 h_cb는 {dotted(latest.cb_doc_date)} FOMC 성명서 기준이며 계산에 반영한 지 {latest.cb_age ?? "—"}거래일이 지났습니다 (반감기{" "}
          {params.cb_half_life_days}거래일).
        </p>
      )}

      <div className={styles.flags} aria-label="신호 상태">
        {latest.flags.length === 0 ? (
          <span className="badge">특이사항 없음</span>
        ) : (
          latest.flags.map((flag) => (
            <span key={flag} className={`badge ${isWarnFlag(flag) ? styles.warn : ""}`} title={flag}>
              {flagLabel(flag)}
            </span>
          ))
        )}
      </div>
    </section>
  );
}
