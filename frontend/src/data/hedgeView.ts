import type {
  HedgeBacktest,
  HedgeBacktestMetric,
  HedgeJobRun,
  HedgeOverview,
  HedgeParams,
  HedgeSignalRow,
} from "../apis/types.ts";
import { dash, formatNumber } from "./format.ts";

/** 신호 `flags` 코드의 한글 이름. 모르는 코드는 원래 코드로 보인다. */
const FLAG_LABELS: Record<string, string> = {
  gdelt_gkg: "GKG 사용",
  gdelt_missing: "GDELT 미수집(h_gdelt=0)",
  gdelt_zero: "삼성전자 기사 0건",
  gdelt_na: "백분위 이력 부족",
  cb_score_missing: "FOMC 채점 없음",
  spot_missing: "현물 종가 결측(신호 없음)",
  mkt_warmup: "변동성 예열 중",
  band_hold: "밴드 유지",
};

/** 주의가 필요한 플래그. 화면에서 경고 색으로 표시한다. */
const WARN_FLAGS = new Set(["gdelt_missing", "gdelt_na", "cb_score_missing", "spot_missing", "mkt_warmup"]);

export const flagLabel = (flag: string) => FLAG_LABELS[flag] ?? flag;
export const isWarnFlag = (flag: string) => WARN_FLAGS.has(flag);

export function bindingLabel(binding: HedgeSignalRow["binding"]): string {
  if (binding === "h_mkt") return "h_mkt (가격 변동성)";
  if (binding === "h_alt") return "h_alt (뉴스·FOMC 대체지표)";
  if (binding === "tie") return "h_mkt = h_alt (동률)";
  return dash;
}

/** 0~1 비율을 소수 자릿수로 보인다. 값이 없으면 `—`. */
export const fixed = (value: number | null | undefined, digits = 3) =>
  value === null || value === undefined || !Number.isFinite(value) ? dash : value.toFixed(digits);

/** 0~1 비율을 백분율로 보인다. 값이 없으면 `—`. */
export const pct = (value: number | null | undefined, digits = 1) =>
  value === null || value === undefined || !Number.isFinite(value) ? dash : `${(value * 100).toFixed(digits)}%`;

/** 정수·금액을 천 단위로 끊는다. 값이 없으면 `—`. */
export const count = (value: number | null | undefined) =>
  value === null || value === undefined || !Number.isFinite(value) ? dash : formatNumber(value);

/** 부호를 붙인 정수. 0은 `±0`. */
export const signedInt = (value: number) => (value > 0 ? `+${value}` : value < 0 ? `${value}` : "±0");

/** ISO 시각을 KST `YYYY.MM.DD HH:mm`로 바꾼다. 날짜만 있으면 날짜만 바꾼다. */
export function kstDateTime(iso: string | null | undefined): string {
  if (!iso) return dash;
  if (/^\d{4}-\d{2}-\d{2}$/.test(iso)) return iso.replaceAll("-", ".");
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return iso;
  const kst = new Date(time + 9 * 3600 * 1000).toISOString();
  return `${kst.slice(0, 10).replaceAll("-", ".")} ${kst.slice(11, 16)}`;
}

/** 직전 신호 대비 목표 매도 계약 수 변화. 어느 쪽이든 없으면 null. */
export function contractChange(latest: HedgeSignalRow | null, previous: HedgeSignalRow | null): number | null {
  if (latest?.N_target == null || previous?.N_target == null) return null;
  return latest.N_target - previous.N_target;
}

/** 결합 수식에 실제 값을 넣은 문장. 값이 없으면 `—`로 채운다. */
export function formulaLines(row: HedgeSignalRow): { alt: string; final: string } {
  const gd = row.h_gdelt;
  const rest = gd === null ? null : 1 - gd;
  return {
    alt: `h_alt = h_gdelt + (1 − h_gdelt) × h_cb = ${fixed(gd)} + ${fixed(rest)} × ${fixed(row.h_cb)} = ${fixed(row.h_alt)}`,
    final: `h = max(h_mkt, h_alt) = max(${fixed(row.h_mkt)}, ${fixed(row.h_alt)}) = ${fixed(row.h)}`,
  };
}

/** 헤지비율 h를 그대로 계약 수로 바꿨을 때의 값. 밴드 유지 판단을 설명할 때 쓴다. */
export function rawContracts(h: number | null, params: Pick<HedgeParams, "shares_held" | "contract_multiplier">): number | null {
  if (h === null || params.contract_multiplier <= 0) return null;
  return Math.round((h * params.shares_held) / params.contract_multiplier);
}

export type RangeId = "3M" | "6M" | "1Y" | "all";
export const RANGES: { id: RangeId; label: string }[] = [
  { id: "3M", label: "3개월" },
  { id: "6M", label: "6개월" },
  { id: "1Y", label: "1년" },
  { id: "all", label: "전체" },
];
const RANGE_MONTHS: Record<Exclude<RangeId, "all">, number> = { "3M": 3, "6M": 6, "1Y": 12 };

/** 마지막 날짜에서 기간만큼 거슬러 간 시작일. 전체면 null. */
export function rangeStart(lastDate: string, range: RangeId): string | null {
  if (range === "all") return null;
  const [y, m, d] = lastDate.split("-").map(Number);
  const start = new Date(Date.UTC(y, m - 1 - RANGE_MONTHS[range], d));
  return start.toISOString().slice(0, 10);
}

/** 날짜 오름차순 행에서 선택한 기간에 드는 행만 남긴다. */
export function filterRange<T extends { date: string }>(rows: T[], range: RangeId): T[] {
  if (rows.length === 0) return rows;
  const start = rangeStart(rows[rows.length - 1].date, range);
  return start === null ? rows : rows.filter((row) => row.date >= start);
}

export interface PeriodBand {
  id: "train" | "validation";
  label: string;
  x1: string;
  x2: string;
}

/** 차트에 칠할 기준 설정·적용 구간. 화면에 보이는 행의 첫날·마지막 날로 잘라 차트 축에 있는 날짜만 쓴다. */
export function periodBands(rows: { date: string }[], params: Pick<HedgeParams, "train_start" | "train_end">): PeriodBand[] {
  const bands: PeriodBand[] = [];
  const train = rows.filter((row) => row.date >= params.train_start && row.date <= params.train_end);
  const validation = rows.filter((row) => row.date > params.train_end);
  if (train.length > 0) bands.push({ id: "train", label: "기준 설정", x1: train[0].date, x2: train[train.length - 1].date });
  if (validation.length > 0)
    bands.push({ id: "validation", label: "적용", x1: validation[0].date, x2: validation[validation.length - 1].date });
  return bands;
}

/** 기간 안 GDELT 집계 상태별 일수와 h_gdelt 발동 일수. */
export function gdeltSummary(rows: HedgeSignalRow[]) {
  let missing = 0;
  let zero = 0;
  let active = 0;
  for (const row of rows) {
    // 집계 행이 없는 날도 미수집으로 센다.
    const status = row.gdelt?.status ?? "missing";
    if (status === "missing") missing += 1;
    else if (status === "zero") zero += 1;
    if ((row.h_gdelt ?? 0) > 0) active += 1;
  }
  return { days: rows.length, missing, zero, active };
}

export const gdeltStatusLabel = (status: string | null | undefined) =>
  status === "ok" ? "정상" : status === "zero" ? "기사 0건" : status === "missing" ? "미수집" : status ?? "미수집";

/** FOMC 반감기 감쇠 계수 0.5^(age/반감기). */
export const cbDecay = (age: number | null, halfLife: number) =>
  age === null || halfLife <= 0 ? null : 0.5 ** (age / halfLife);

export const JOB_STEPS = ["spot", "futures", "fomc", "gdelt", "signals"] as const;
const STEP_LABELS: Record<string, string> = {
  spot: "현물",
  futures: "선물",
  fomc: "FOMC",
  gdelt: "GDELT",
  signals: "신호",
};
export const stepLabel = (step: string) => STEP_LABELS[step] ?? step;

const JOB_STATUS_LABELS: Record<string, string> = { ok: "완료", failed: "실패", running: "실행 중", skipped: "건너뜀" };
export const jobStatusLabel = (status: string) => JOB_STATUS_LABELS[status] ?? status;

/** 작업 이력을 거래일별로 묶는다. 거래일은 받은 순서(내림차순), 단계는 수집 순서로 정렬한다. */
export function groupJobs(rows: HedgeJobRun[]): { tradeDate: string; steps: HedgeJobRun[] }[] {
  const groups: { tradeDate: string; steps: HedgeJobRun[] }[] = [];
  for (const row of rows) {
    let group = groups.find((item) => item.tradeDate === row.trade_date);
    if (!group) {
      group = { tradeDate: row.trade_date, steps: [] };
      groups.push(group);
    }
    group.steps.push(row);
  }
  const order = (step: string) => {
    const index = (JOB_STEPS as readonly string[]).indexOf(step);
    return index === -1 ? JOB_STEPS.length : index;
  };
  for (const group of groups) group.steps.sort((a, b) => order(a.step) - order(b.step));
  return groups;
}

/** 원천별 마지막 수집 시점. GDELT는 UTC 시각이라 KST로 바꿔 보인다. */
export function freshnessItems(overview: HedgeOverview) {
  const { freshness } = overview;
  return [
    { id: "spot", label: "현물 종가", value: kstDateTime(freshness.spot), missing: freshness.spot === null },
    { id: "futures", label: "선물 일봉", value: kstDateTime(freshness.futures), missing: freshness.futures === null },
    { id: "fomc", label: "FOMC 성명서", value: kstDateTime(freshness.fomc), missing: freshness.fomc === null },
    { id: "gdelt", label: "GDELT 시간봉", value: kstDateTime(freshness.gdelt), missing: freshness.gdelt === null },
    { id: "signals", label: "헤지 신호", value: kstDateTime(freshness.signals), missing: freshness.signals === null },
  ];
}

const PERIOD_LABELS: Record<string, string> = { train: "기준 설정 구간", validation: "적용 구간", full: "전체" };
export const periodLabel = (period: string) => PERIOD_LABELS[period] ?? period;
export const PERIOD_ORDER = ["train", "validation", "full"];

/** 자산 곡선 차트 행. 전략 id를 키로 펼친다. */
export function equityRows(backtest: HedgeBacktest) {
  return backtest.daily.map((day) => ({ date: day.date, ...day.equity, roll: day.roll, proxy: day.proxy }));
}

/** 기간별 지표를 기간 순서·전략 순서대로 묶는다. */
export function metricsByPeriod(backtest: HedgeBacktest): { period: string; rows: HedgeBacktestMetric[] }[] {
  const strategyOrder = backtest.strategies.map((item) => item.id);
  const periods = [...new Set(backtest.metrics.map((row) => row.period))].sort(
    (a, b) => rank(PERIOD_ORDER, a) - rank(PERIOD_ORDER, b),
  );
  return periods.map((period) => ({
    period,
    rows: backtest.metrics
      .filter((row) => row.period === period)
      .sort((a, b) => rank(strategyOrder, a.strategy) - rank(strategyOrder, b.strategy)),
  }));
}

const rank = (order: string[], value: string) => {
  const index = order.indexOf(value);
  return index === -1 ? order.length : index;
};

/** 원 단위 금액을 축 눈금용 `만`·`억` 단위로 줄인다. */
export function compactWon(value: number): string {
  const abs = Math.abs(value);
  if (abs >= 1e8) return `${(value / 1e8).toFixed(abs >= 1e9 ? 0 : 1)}억`;
  if (abs >= 1e4) return `${formatNumber(Math.round(value / 1e4))}만`;
  return formatNumber(Math.round(value));
}
