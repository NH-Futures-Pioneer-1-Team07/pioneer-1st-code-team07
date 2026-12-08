import assert from "node:assert/strict";
import test from "node:test";
import type { HedgeBacktest, HedgeJobRun, HedgeSignalRow, HedgeStrategyId } from "../apis/types.ts";
import {
  compactWon,
  contractChange,
  filterRange,
  fixed,
  flagLabel,
  gdeltSummary,
  groupJobs,
  kstDateTime,
  metricsByPeriod,
  pct,
  periodBands,
  rangeStart,
} from "./hedgeView.ts";

const row = (date: string, extra: Partial<HedgeSignalRow> = {}): HedgeSignalRow => ({
  date,
  spot_close: 54000,
  spot_close_prev: 53500,
  sigma_prev: 0.4,
  sigma_target: 0.27,
  h_base: 0.325,
  p_T: 0.9,
  p_V: 0.6,
  h_news: 0.36,
  h_cb: 0.5,
  cb_doc_date: "2026-10-28",
  cb_age: 5,
  h_add: 0.03,
  h: 0.36,
  N_target: 33,
  n_base: 33,
  n_intraday: 3,
  flags: [],
  binding: "h_news",
  gdelt: { cnt: 10, nrm: 1000, tone: -1, lvr: -4.5, hours_present: 24, status: "ok" },
  ...extra,
});

test("플래그는 한글 이름으로, 모르는 코드는 그대로 보인다", () => {
  assert.equal(flagLabel("gdelt_missing"), "GDELT 미수집(h_news=0)");
  assert.equal(flagLabel("band_hold"), "기본 헤지 밴드 유지");
  assert.equal(flagLabel("new_flag"), "new_flag");
});

test("비율·시각 서식은 결측을 —로 보이고 UTC 시각을 KST로 바꾼다", () => {
  assert.equal(fixed(0.63), "0.630");
  assert.equal(fixed(null), "—");
  assert.equal(pct(0.1234), "12.3%");
  assert.equal(pct(Number.NaN), "—");
  assert.equal(kstDateTime("2026-12-04T21:00:00Z"), "2026.12.05 06:00");
  assert.equal(kstDateTime("2026-12-07T07:00:00+09:00"), "2026.12.07 07:00");
  assert.equal(kstDateTime("2026-12-04"), "2026.12.04");
  assert.equal(kstDateTime(null), "—");
});

test("기본 이월 계약 수를 비교하며 장중 추가분과 이전 방식의 수량을 제외한다", () => {
  assert.equal(contractChange(row("2026-12-04"), row("2026-12-03", { n_base: 25, n_intraday: 15 })), 8);
  assert.equal(contractChange(row("2026-12-04", { n_base: null }), row("2026-12-03")), null);
  assert.equal(contractChange(row("2026-12-04"), row("2026-12-03", { n_base: null, n_intraday: null, N_target: 60 })), null);
  assert.equal(contractChange(row("2026-12-04"), null), null);
});

test("기간 선택은 마지막 날짜에서 거슬러 시작일을 잡는다", () => {
  assert.equal(rangeStart("2026-12-04", "3M"), "2026-09-04");
  assert.equal(rangeStart("2026-12-04", "1Y"), "2025-12-04");
  assert.equal(rangeStart("2026-12-04", "all"), null);
  const rows = [row("2025-11-01"), row("2026-08-31"), row("2026-09-04"), row("2026-12-04")];
  assert.deepEqual(filterRange(rows, "3M").map((item) => item.date), ["2026-09-04", "2026-12-04"]);
  assert.equal(filterRange(rows, "all").length, 4);
  assert.deepEqual(filterRange([], "3M"), []);
});

test("기준 설정·적용 구간은 보이는 행의 날짜로 자른다", () => {
  const params = { train_start: "2023-01-01", train_end: "2024-12-31" };
  const rows = [row("2022-12-29"), row("2023-01-02"), row("2024-12-30"), row("2025-01-02"), row("2026-12-04")];
  assert.deepEqual(periodBands(rows, params), [
    { id: "train", label: "기준 설정", x1: "2023-01-02", x2: "2024-12-30" },
    { id: "validation", label: "적용", x1: "2025-01-02", x2: "2026-12-04" },
  ]);
  assert.deepEqual(periodBands([row("2026-01-02")], params).map((band) => band.id), ["validation"]);
});

test("GDELT 상태별 일수와 발동 일수를 센다", () => {
  const rows = [
    row("2026-12-01"),
    row("2026-12-02", { gdelt: null, h_news: 0 }),
    row("2026-12-03", { gdelt: { cnt: 0, nrm: 1000, tone: null, lvr: -6.9, hours_present: 24, status: "zero" }, h_news: 0 }),
    row("2026-12-04", { gdelt: { cnt: null, nrm: null, tone: null, lvr: null, hours_present: 20, status: "missing" }, h_news: null }),
  ];
  assert.deepEqual(gdeltSummary(rows), { days: 4, missing: 2, zero: 1, active: 1 });
});

test("작업 이력은 거래일별로 묶고 단계를 수집 순서로 정렬한다", () => {
  const job = (trade_date: string, step: string): HedgeJobRun => ({
    trade_date,
    step,
    status: "ok",
    started_at: null,
    finished_at: null,
    message: null,
  });
  const groups = groupJobs([job("2026-12-04", "signals"), job("2026-12-04", "spot"), job("2026-12-03", "gdelt"), job("2026-12-04", "extra")]);
  assert.deepEqual(
    groups.map((group) => [group.tradeDate, group.steps.map((item) => item.step)]),
    [
      ["2026-12-04", ["spot", "signals", "extra"]],
      ["2026-12-03", ["gdelt"]],
    ],
  );
});

test("백테스트 지표는 기준 설정·적용·전체, 전략 목록 순서로 묶는다", () => {
  const metric = (period: string, strategy: HedgeStrategyId) => ({ period, strategy }) as HedgeBacktest["metrics"][number];
  const backtest = {
    strategies: [
      { id: "strategy", label: "전략 h" },
      { id: "no_hedge", label: "무헤지" },
      { id: "h_base_only", label: "h_base 단독" },
    ],
    metrics: [
      metric("full", "no_hedge"),
      metric("train", "h_base_only"),
      metric("train", "no_hedge"),
      metric("train", "strategy"),
      metric("validation", "strategy"),
    ],
  } as HedgeBacktest;
  assert.deepEqual(
    metricsByPeriod(backtest).map((group) => [group.period, group.rows.map((item) => item.strategy)]),
    [
      ["train", ["strategy", "no_hedge", "h_base_only"]],
      ["validation", ["strategy"]],
      ["full", ["no_hedge"]],
    ],
  );
});

test("원 금액을 축 눈금용 단위로 줄인다", () => {
  assert.equal(compactWon(54_000_000), "5,400만");
  assert.equal(compactWon(150_000_000), "1.5억");
  assert.equal(compactWon(900), "900");
});
