import Tabs from "../../components/common/Tabs";
import { RANGES } from "../../data/hedgeView";
import BacktestPanel from "./components/BacktestPanel";
import DataStatus from "./components/DataStatus";
import DecisionSummary from "./components/DecisionSummary";
import FomcPanel from "./components/FomcPanel";
import GdeltPanel from "./components/GdeltPanel";
import MarketVolPanel from "./components/MarketVolPanel";
import TrendPanel from "./components/TrendPanel";
import { useHedgePage } from "./useHedgePage";
import type { HedgeTab } from "./useHedgePage";
import styles from "./HedgePage.module.css";

const TABS: { id: HedgeTab; label: string }[] = [
  { id: "trend", label: "헤지비율 추이" },
  { id: "mkt", label: "h_mkt 변동성" },
  { id: "gdelt", label: "h_gdelt 뉴스" },
  { id: "cb", label: "h_cb FOMC" },
  { id: "backtest", label: "백테스트" },
];

export default function HedgePage({ active }: { active: boolean }) {
  const ctl = useHedgePage(active);
  const overview = ctl.overview.data;
  const params = overview?.params;
  const latest = overview?.latest ?? null;
  const signalsReady = ctl.signals.data !== null;

  const rangeToggle = ctl.tab !== "backtest" && (
    <div className={styles.toggle} role="group" aria-label="표시 기간">
      {RANGES.map((item) => (
        <button key={item.id} type="button" className={item.id === ctl.range ? styles.on : ""} aria-pressed={item.id === ctl.range} onClick={() => ctl.setRange(item.id)}>
          {item.label}
        </button>
      ))}
    </div>
  );

  let body;
  if (!params) {
    body = <p className={styles.state}>{ctl.overview.error ? `설정을 불러오지 못했습니다. ${ctl.overview.error}` : "불러오는 중…"}</p>;
  } else if (ctl.tab === "backtest") {
    body = (
      <BacktestPanel
        data={ctl.backtest.data}
        error={ctl.backtest.error}
        params={params}
        priceSource={ctl.priceSource}
        onPriceSource={ctl.setPriceSource}
      />
    );
  } else if (!signalsReady) {
    body = <p className={styles.state}>{ctl.signals.error ? `신호 이력을 불러오지 못했습니다. ${ctl.signals.error}` : "신호 이력을 불러오는 중…"}</p>;
  } else if (ctl.tab === "trend") {
    body = <TrendPanel rows={ctl.rows} params={params} />;
  } else if (ctl.tab === "mkt") {
    body = <MarketVolPanel rows={ctl.rows} latest={latest} params={params} />;
  } else if (ctl.tab === "gdelt") {
    body = <GdeltPanel rows={ctl.rows} latest={latest} params={params} />;
  } else {
    body = <FomcPanel rows={ctl.rows} latest={latest} params={params} fomc={ctl.fomc.data} error={ctl.fomc.error} />;
  }

  return (
    <div className={styles.page}>
      <div className={styles.pageHeading}>
        <h1>동적 헤지</h1>
        <p className="muted">삼성전자 현물 보유 + 주식선물 매도 · h = max(h_mkt, h_alt), h_alt = h_gdelt + (1 − h_gdelt) × h_cb</p>
      </div>
      <DecisionSummary overview={overview} error={ctl.overview.error} />
      <DataStatus overview={overview} jobs={ctl.jobs.data} jobsError={ctl.jobs.error} />
      <section className={`panel ${styles.detail}`} aria-label="지표 상세">
        <Tabs idPrefix="hedge" label="지표 상세" tabs={TABS} value={ctl.tab} onChange={ctl.selectTab} trailing={rangeToggle || undefined} />
        <div role="tabpanel" id={`hedge-${ctl.tab}-panel`} aria-labelledby={`hedge-${ctl.tab}-tab`}>
          {ctl.signals.error && signalsReady && ctl.tab !== "backtest" && (
            <p className={styles.error}>최신 신호 이력을 불러오지 못했습니다. {ctl.signals.error}</p>
          )}
          {body}
        </div>
      </section>
    </div>
  );
}
