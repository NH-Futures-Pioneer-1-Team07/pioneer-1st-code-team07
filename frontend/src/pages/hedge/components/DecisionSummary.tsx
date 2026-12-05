import type { HedgeOverview } from "../../../apis/types";
import { dotted } from "../../../data/format";
import {
  bindingLabel,
  contractChange,
  fixed,
  flagLabel,
  formulaLines,
  isWarnFlag,
  kstDateTime,
  pct,
  rawContracts,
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
  const lines = formulaLines(latest);
  const raw = rawContracts(latest.h, params);
  const bandHold = latest.flags.includes("band_hold");
  const components = [
    { key: "h_mkt", label: "h_mkt", note: "가격 변동성 타게팅", value: latest.h_mkt, bind: latest.binding === "h_mkt" || latest.binding === "tie" },
    { key: "h_alt", label: "h_alt", note: "Noisy-OR(뉴스, FOMC)", value: latest.h_alt, bind: latest.binding === "h_alt" || latest.binding === "tie" },
    { key: "h_gdelt", label: "h_gdelt", note: "글로벌 뉴스 경보", value: latest.h_gdelt, bind: false },
    { key: "h_cb", label: "h_cb", note: "FOMC 성명서 경보", value: latest.h_cb, bind: false },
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

      <div className={styles.hero}>
        <article className={`${styles.tile} ${styles.main}`}>
          <span>최종 헤지비율 h</span>
          <strong>{fixed(latest.h)}</strong>
          <small>{pct(latest.h)} · 결정 요인 {bindingLabel(latest.binding)}</small>
        </article>
        <article className={`${styles.tile} ${styles.main}`}>
          <span>목표 매도 계약 수 N_target</span>
          <strong>{latest.N_target === null ? "—" : `${latest.N_target}계약`}</strong>
          <small>
            {change === null
              ? "직전 신호와 비교할 수 없습니다"
              : `직전 ${dotted(previous!.date)} ${previous!.N_target}계약 대비 ${signedInt(change)}`}
          </small>
        </article>
        <div className={styles.components}>
          {components.map((item) => (
            <article key={item.key} className={`${styles.tile} ${item.bind ? styles.bind : ""}`}>
              <span>
                {item.label}
                {item.bind && <em>결정</em>}
              </span>
              <strong>{fixed(item.value)}</strong>
              <small>{item.note}</small>
            </article>
          ))}
        </div>
      </div>

      <div className={styles.formula} aria-label="결합 수식">
        <code>{lines.alt}</code>
        <code>{lines.final}</code>
        <code>
          N_target = round(h × {params.shares_held.toLocaleString("ko-KR")}주 ÷ {params.contract_multiplier}주)
          {raw === null ? "" : ` = ${raw}계약`}
          {bandHold && latest.N_target !== null ? ` → 밴드 유지로 ${latest.N_target}계약` : ""}
        </code>
      </div>

      {bandHold && (
        <p className={styles.note}>
          마지막으로 계약 수를 바꾼 날의 h와 차이가 리밸런싱 밴드 {params.rebalance_band.toFixed(2)} 미만이라 직전 목표 계약 수를
          유지합니다.
        </p>
      )}
      {latest.cb_doc_date && (
        <p className={styles.note}>
          h_cb는 {dotted(latest.cb_doc_date)} FOMC 성명서 기준이며 반영 후 {latest.cb_age ?? "—"}거래일이 지났습니다 (반감기{" "}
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
