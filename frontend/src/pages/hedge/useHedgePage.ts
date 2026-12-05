import { useMemo, useState } from "react";
import { usePolling } from "../../apis/polling";
import { fetchHedgeBacktest, fetchHedgeFomc, fetchHedgeJobs, fetchHedgeOverview, fetchHedgeSignals } from "../../apis/hedge";
import type { HedgePriceSource } from "../../apis/hedge";
import { filterRange } from "../../data/hedgeView";
import type { RangeId } from "../../data/hedgeView";

const STATUS_MS = 60_000;
// 신호·FOMC는 하루 한두 번 바뀌므로 드물게 다시 읽는다. 새 신호가 생기면 개요의 날짜가 바뀌어 바로 다시 읽는다.
const HISTORY_MS = 600_000;
// 백테스트는 계산이 무거워 탭을 열었을 때만 읽고, 열려 있는 동안 30분마다 다시 계산한다.
const BACKTEST_MS = 1_800_000;

export type HedgeTab = "trend" | "mkt" | "gdelt" | "cb" | "backtest";

/** 동적 헤지 화면의 조회 상태. `active`가 아니면 모든 조회를 멈춘다. */
export function useHedgePage(active: boolean) {
  const overview = usePolling(fetchHedgeOverview, STATUS_MS, [], active);
  const jobs = usePolling(() => fetchHedgeJobs(60), STATUS_MS, [], active);
  // 개요를 받은 뒤에 이력을 읽어야 수집 날짜가 정해져 같은 이력을 두 번 받지 않는다.
  const ready = active && overview.data !== null;
  const signalsDate = overview.data?.freshness.signals ?? null;
  const signals = usePolling(fetchHedgeSignals, HISTORY_MS, [signalsDate], ready);
  const fomc = usePolling(fetchHedgeFomc, HISTORY_MS, [overview.data?.freshness.fomc ?? null], ready);

  const [tab, setTab] = useState<HedgeTab>("trend");
  const [range, setRange] = useState<RangeId>("1Y");
  const [priceSource, setPriceSource] = useState<HedgePriceSource>("futures");
  const [backtestOpened, setBacktestOpened] = useState(false);
  const backtest = usePolling(
    () => fetchHedgeBacktest(priceSource),
    BACKTEST_MS,
    [priceSource, signalsDate],
    ready && backtestOpened,
  );

  const allRows = signals.data;
  const rows = useMemo(() => (allRows ? filterRange(allRows, range) : []), [allRows, range]);

  return {
    overview,
    jobs,
    signals,
    fomc,
    backtest,
    rows,
    tab,
    selectTab: (next: HedgeTab) => {
      setTab(next);
      if (next === "backtest") setBacktestOpened(true);
    },
    range,
    setRange,
    priceSource,
    setPriceSource,
  };
}

export type HedgeController = ReturnType<typeof useHedgePage>;
