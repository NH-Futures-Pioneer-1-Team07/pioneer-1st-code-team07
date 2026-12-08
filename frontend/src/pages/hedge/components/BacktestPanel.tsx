import { useMemo } from "react";
import type { HedgePriceSource } from "../../../apis/hedge";
import type { HedgeBacktest, HedgeParams } from "../../../apis/types";
import { dotted, pnlClass } from "../../../data/format";
import { compactWon, count, equityRows, fixed, metricsByPeriod, pct, periodBands, periodLabel } from "../../../data/hedgeView";
import TimeChart from "./TimeChart";
import type { TimeSeries } from "./TimeChart";
import styles from "./HedgeSection.module.css";

type EquityRow = ReturnType<typeof equityRows>[number];

const STRATEGY_COLORS: Record<string, string> = { strategy: "#ffb819", no_hedge: "#9299a4", h_base_only: "#5795ff" };
const SOURCES: { id: HedgePriceSource; label: string; note: string }[] = [
  { id: "futures", label: "선물 가격", note: "월물·연결선물 가격, 없는 구간은 현물 대용" },
  { id: "spot", label: "현물 대용", note: "전 구간 현물 가격으로 선물 손익 근사" },
];

/** 세 전략(전략·무헤지·h_base 단독)의 일별 백테스트 자산 곡선과 기간별 지표. */
export default function BacktestPanel({
  data,
  error,
  params,
  priceSource,
  onPriceSource,
}: {
  data: HedgeBacktest | null;
  error: string | null;
  params: HedgeParams;
  priceSource: HedgePriceSource;
  onPriceSource: (source: HedgePriceSource) => void;
}) {
  const rows = useMemo(() => (data ? equityRows(data) : []), [data]);
  const series = useMemo<TimeSeries<EquityRow>[]>(
    () =>
      (data?.strategies ?? []).map((item, index) => ({
        key: item.id,
        name: item.label,
        color: STRATEGY_COLORS[item.id] ?? "#49c99b",
        value: (row) => (row as Record<string, unknown>)[item.id] as number | null | undefined,
        width: index === 0 ? 2.2 : 1.5,
      })),
    [data],
  );
  const labels = new Map((data?.strategies ?? []).map((item) => [item.id, item.label]));
  const version = data?.params.strategy_version;
  const showIntraday = version === "current" || version === "mixed";
  const cap = typeof data?.params.intraday_cap_ratio === "number" ? data.params.intraday_cap_ratio : params.intraday_cap_ratio;
  const proxyDays = rows.filter((row) => row.proxy).length;
  const rollDays = rows.filter((row) => row.roll).length;

  return (
    <div className={styles.section}>
      <section className={styles.block}>
        <header>
          <div>
            <h3>백테스트 조건</h3>
            <p>
              현물 {params.shares_held.toLocaleString("ko-KR")}주 보유 + 선물 매도. 거래일 T 선물 시가 체결, 만기{" "}
              {params.roll_days_before_expiry}거래일 전 롤오버, 편도 비용 {pct(params.cost_rate, 2)}.
            </p>
          </div>
          <div className={styles.toggle} role="group" aria-label="선물 가격 출처">
            {SOURCES.map((source) => (
              <button
                key={source.id}
                type="button"
                className={source.id === priceSource ? styles.on : ""}
                aria-pressed={source.id === priceSource}
                onClick={() => onPriceSource(source.id)}
              >
                {source.label}
              </button>
            ))}
          </div>
        </header>
        <p className={styles.note}>{SOURCES.find((source) => source.id === priceSource)?.note}</p>
        {showIntraday && (
          <p className={styles.note}>
            전략 h는 기본 헤지를 이월합니다. 현물 보유량의 {pct(cap, 0)}까지 장중 추가 매도하고 당일 청산합니다. 09:05 진입과 15:20 청산을 선물 시가와 종가로 근사해 왕복 비용을 반영합니다.
          </p>
        )}
        {data && version !== "current" && (
          <p className={styles.note}>{version === "mixed" ? "이전 방식과 현행 방식의 신호가 함께 포함된 결과입니다." : "이전 방식으로 계산된 결과입니다."}</p>
        )}
      </section>

      {data === null ? (
        <p className={error ? `${styles.state} ${styles.error}` : styles.state} aria-live="polite">
          {error ? `백테스트를 계산하지 못했습니다. ${error}` : "백테스트를 계산하는 중입니다… 몇 초 걸릴 수 있습니다."}
        </p>
      ) : (
        <>
          {error && <p className={styles.error}>최신 결과를 다시 계산하지 못했습니다. {error}</p>}
          <section className={styles.block}>
            <header>
              <div>
                <h3>자산 곡선</h3>
                <p>
                  초기 현물 평가액 + 누적 손익 − 누적 비용(원). 롤오버 {rollDays}일, 현물 대용 {proxyDays}일.
                </p>
              </div>
            </header>
            <TimeChart rows={rows} series={series} label="전략별 자산 곡선" format={compactWon} domain={["auto", "auto"]} bands={periodBands(rows, params)} height={300} />
          </section>

          <section className={styles.block}>
            <header>
              <div>
                <h3>기간별 성과</h3>
                <p>
                  {(["train", "validation", "full"] as const)
                    .filter((id) => data.periods[id])
                    .map((id) => `${periodLabel(id)} ${dotted(data.periods[id]![0])}~${dotted(data.periods[id]![1])}`)
                    .join(" · ")}
                </p>
              </div>
            </header>
            {data.metrics.length === 0 ? (
              <p className={styles.state}>계산된 지표가 없습니다.</p>
            ) : (
              <div className={`table-wrap ${styles.tableWrap}`}>
                <table className={`data-table ${styles.table}`}>
                  <caption className="sr-only">기간·전략별 백테스트 성과</caption>
                  <thead>
                    <tr>
                      <th>기간</th>
                      <th>전략</th>
                      <th>일수</th>
                      <th>총수익률</th>
                      <th>연율 변동성</th>
                      <th>최대 낙폭</th>
                      <th>최악의 날</th>
                      <th>{showIntraday ? "평균 이월 헤지비율" : "평균 헤지비율"}</th>
                      <th>거래일</th>
                      {showIntraday && <th>장중 추가일</th>}
                      <th>체결</th>
                      <th>롤오버</th>
                      <th>거래 계약</th>
                      <th>비용(원)</th>
                      <th>현물 손익</th>
                      <th>선물 손익</th>
                      {showIntraday && <th>장중 추가 손익</th>}
                      {showIntraday && <th>장중 추가 비용</th>}
                      <th>합계 손익</th>
                      <th>현물 대용일</th>
                    </tr>
                  </thead>
                  <tbody>
                    {metricsByPeriod(data).flatMap((group) =>
                      group.rows.map((row, index) => (
                        <tr key={`${group.period}-${row.strategy}`}>
                          <td>{index === 0 ? periodLabel(group.period) : ""}</td>
                          <td className={row.strategy === "strategy" ? styles.highlight : ""}>{labels.get(row.strategy) ?? row.strategy}</td>
                          <td>{count(row.days)}</td>
                          <td className={pnlClass(row.total_return)}>{pct(row.total_return, 2)}</td>
                          <td>{pct(row.ann_vol, 2)}</td>
                          <td>{pct(row.max_drawdown, 2)}</td>
                          <td title={row.worst_day_date ?? undefined}>
                            {pct(row.worst_day, 2)}
                            {row.worst_day_date ? ` (${dotted(row.worst_day_date).slice(2)})` : ""}
                          </td>
                          <td>{fixed(row.avg_hedge_ratio)}</td>
                          <td>{count(row.trade_days)}</td>
                          {showIntraday && <td>{count(row.intraday_trade_days)}</td>}
                          <td>{count(row.fills)}</td>
                          <td>{count(row.rolls)}</td>
                          <td>{count(row.contracts_traded)}</td>
                          <td>{count(row.total_cost === null ? null : Math.round(row.total_cost))}</td>
                          <td className={pnlClass(row.spot_pnl)}>{count(row.spot_pnl === null ? null : Math.round(row.spot_pnl))}</td>
                          <td className={pnlClass(row.fut_pnl)}>{count(row.fut_pnl === null ? null : Math.round(row.fut_pnl))}</td>
                          {showIntraday && <td className={pnlClass(row.intraday_pnl)}>{count(row.intraday_pnl == null ? null : Math.round(row.intraday_pnl))}</td>}
                          {showIntraday && <td>{count(row.intraday_cost == null ? null : Math.round(row.intraday_cost))}</td>}
                          <td className={pnlClass(row.total_pnl)}>{count(row.total_pnl === null ? null : Math.round(row.total_pnl))}</td>
                          <td>{count(row.proxy_days)}</td>
                        </tr>
                      )),
                    )}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <section className={styles.block}>
            <header>
              <div>
                <h3>신호 점검</h3>
                <p>현물 상승일은 전일 종가 대비로 집계합니다. 장중 추가 체결일은 추가 수량이 1계약 이상인 날입니다.</p>
              </div>
            </header>
            {data.signal_stats.length === 0 ? (
              <p className={styles.state}>계산된 신호 통계가 없습니다.</p>
            ) : (
              <div className={`table-wrap ${styles.autoWrap}`}>
                <table className={`data-table ${styles.table}`}>
                  <caption className="sr-only">기간별 신호 통계</caption>
                  <thead>
                    <tr>
                      <th>기간</th>
                      <th>거래일</th>
                      <th>신호 있는 날</th>
                      <th>{showIntraday ? "기본 헤지 목표 없음" : "N_target 없음"}</th>
                      <th>h_news 발동</th>
                      <th>발동 빈도</th>
                      <th>발동일 중 상승일</th>
                      <th>발동일 상승 비중</th>
                      <th>전체 상승일 비중</th>
                      {!showIntraday && <th>h_cb &gt; 0</th>}
                      <th title="뉴스 경보 신호 h_news가 밴드 적용 전 기본 목표 h_base보다 큰 거래일">h_news &gt; h_base</th>
                      {showIntraday && <th>장중 추가 체결일</th>}
                      {showIntraday && <th>장중 실제가 체결일</th>}
                    </tr>
                  </thead>
                  <tbody>
                    {data.signal_stats.map((row) => (
                      <tr key={row.period}>
                        <td>{periodLabel(row.period)}</td>
                        <td>{count(row.days)}</td>
                        <td>{count(row.signal_days)}</td>
                        <td>{count(row.n_target_null_days)}</td>
                        <td>{count(row.h_news_pos_days)}</td>
                        <td>{pct(row.h_news_pos_freq)}</td>
                        <td>{count(row.h_news_pos_up_days)}</td>
                        <td>{pct(row.h_news_pos_up_share)}</td>
                        <td>{pct(row.up_day_share)}</td>
                        {!showIntraday && <td>{count(row.h_cb_pos_days)}</td>}
                        <td>{count(row.h_news_gt_h_base_days)}</td>
                        {showIntraday && <td>{count(row.intraday_trade_days)}</td>}
                        {showIntraday && <td>{count(row.intraday_real_trade_days)}</td>}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </>
      )}
    </div>
  );
}
