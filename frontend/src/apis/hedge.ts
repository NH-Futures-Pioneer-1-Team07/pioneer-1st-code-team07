import { http } from "./client";
import type { HedgeBacktest, HedgeFomc, HedgeJobRun, HedgeOverview, HedgeSignalRow } from "./types";

export type HedgePriceSource = "futures" | "spot";

export const fetchHedgeOverview = () => http.get<HedgeOverview>("/api/hedge/overview").then((r) => r.data);

export const fetchHedgeSignals = () => http.get<{ rows: HedgeSignalRow[] }>("/api/hedge/signals").then((r) => r.data.rows);

export const fetchHedgeFomc = () => http.get<HedgeFomc>("/api/hedge/fomc").then((r) => r.data);

export const fetchHedgeJobs = (limit = 60) =>
  http.get<{ rows: HedgeJobRun[] }>("/api/hedge/jobs", { params: { limit } }).then((r) => r.data.rows);

// 백테스트는 전체 구간을 다시 계산해 몇 초 걸릴 수 있어 기본 제한 시간을 늘린다.
export const fetchHedgeBacktest = (priceSource: HedgePriceSource) =>
  http.get<HedgeBacktest>("/api/hedge/backtest", { params: { price_source: priceSource }, timeout: 60000 }).then((r) => r.data);
