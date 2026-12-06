import { useState } from "react";
import { marketNameLabel, marketSessionLabel, streamLabel } from "./data/tradingView";
import type { MarketStatus } from "./data/tradingView";
import Icon from "./components/common/Icon";
import TradingPage from "./pages/trading/TradingPage";
import BacktestPage from "./pages/backtest/BacktestPage";
import ReportsPage from "./pages/reports/ReportsPage";
import HedgePage from "./pages/hedge/HedgePage";
import ChatPage from "./pages/chat/ChatPage";
import styles from "./App.module.css";

export default function App() {
  const [page, setPage] = useState<"trading" | "backtest" | "reports" | "hedge" | "chat">("trading");
  const [market, setMarket] = useState<MarketStatus>({ session: null, stream: "connecting", failure: null });

  return (
    <div className={styles.shell}>
      <a href="#main-content" className={styles.skip}>
        본문으로 이동
      </a>
      <div className={styles.workspace}>
        <header className={styles.topbar}>
          <div className={styles.topbarStart}>
            <a
              className={styles.brand}
              href="#"
              onClick={(event) => {
                event.preventDefault();
                setPage("trading");
              }}
              aria-label="MissingLinker 모의매매 홈"
            >
              <span className={styles.brandMark} aria-hidden="true">
                M<span>L</span>
              </span>
              <span>
                Missing<strong>Linker</strong>
              </span>
            </a>
          </div>
          <div className={styles.topbarRight}>
            <span className={styles.samplePill}>
              <i />
              NH 모의환경
            </span>
            <span className={`${styles.marketStatus} ${market.session === "regular" ? styles.statusOn : ""}`}>
              <i />
              {marketNameLabel(market.market)} {marketSessionLabel(market.session)}
            </span>
            <span className={`${styles.marketStatus} ${market.stream === "live" ? styles.statusOn : ""}`}>
              <i />
              {streamLabel(market.stream, market.failure)}
            </span>
            <span className={styles.marketLabel}>KST</span>
          </div>
        </header>
        <main id="main-content" className={styles.main} tabIndex={-1}>
          <div className={styles.demoNotice}>
            <span>
              {page === "trading"
                ? "NH 모의계좌 연동 · 운용 시작과 정리는 모의계좌에 실제로 주문을 전송합니다"
                : page === "backtest"
                  ? "NH 모의환경의 과거 시세로 계산합니다 · 실제 주문 없음"
                  : page === "reports"
                    ? "저장된 조합 탐색 결과로 쓴 검증 보고서입니다 · 모의 백테스트 비교이며 투자 판단의 근거가 아닙니다"
                    : page === "hedge"
                      ? "삼성전자 현물 1,000주 보유 기준 헤지 신호 · 주문은 전송하지 않습니다"
                      : "AI 챗봇은 NH 모의계좌를 사용합니다 · 확인한 작업은 모의계좌에 반영됩니다"}
            </span>
          </div>
          <div hidden={page !== "trading"}>
            <TradingPage onMarketStatus={setMarket} />
          </div>
          <div hidden={page !== "backtest"}>
            <BacktestPage />
          </div>
          <div hidden={page !== "reports"}>
            <ReportsPage active={page === "reports"} />
          </div>
          <div hidden={page !== "hedge"}>
            <HedgePage active={page === "hedge"} />
          </div>
          <div hidden={page !== "chat"}>
            <ChatPage active={page === "chat"} />
          </div>
        </main>
      </div>

      <aside className={styles.rail} aria-label="워크스페이스 메뉴바">
        <nav className={styles.navigation} aria-label="공통 메뉴">
          <button
            className={page === "trading" ? styles.activeNav : ""}
            aria-current={page === "trading" ? "page" : undefined}
            aria-label="모의매매"
            title="모의매매"
            onClick={() => setPage("trading")}
          >
            <Icon name="chart" size={22} />
          </button>
          <button
            className={page === "backtest" ? styles.activeNav : ""}
            aria-current={page === "backtest" ? "page" : undefined}
            aria-label="백테스트"
            title="백테스트"
            onClick={() => setPage("backtest")}
          >
            <Icon name="flask" size={22} />
          </button>
          <button
            className={page === "reports" ? styles.activeNav : ""}
            aria-current={page === "reports" ? "page" : undefined}
            aria-label="검증 리포트"
            title="검증 리포트"
            onClick={() => setPage("reports")}
          >
            <Icon name="document" size={22} />
          </button>
          <button
            className={page === "hedge" ? styles.activeNav : ""}
            aria-current={page === "hedge" ? "page" : undefined}
            aria-label="동적 헤지"
            title="동적 헤지"
            onClick={() => setPage("hedge")}
          >
            <Icon name="shield" size={22} />
          </button>
          <button
            className={page === "chat" ? styles.activeNav : ""}
            aria-current={page === "chat" ? "page" : undefined}
            aria-label="AI 챗봇"
            title="AI 챗봇"
            onClick={() => setPage("chat")}
          >
            <Icon name="chat" size={22} />
          </button>
        </nav>
        <div className={styles.railFooter}>
          <span
            className={styles.avatar}
            role="img"
            aria-label="NH선물 모의계좌"
            title="NH선물 모의계좌"
          >
            NH
          </span>
        </div>
      </aside>

      <nav className={styles.mobileNav} aria-label="모바일 공통 메뉴">
        <button
          className={page === "trading" ? styles.activeNav : ""}
          aria-current={page === "trading" ? "page" : undefined}
          onClick={() => setPage("trading")}
        >
          <Icon name="chart" size={22} />
          <span>모의매매</span>
        </button>
        <button
          className={page === "backtest" ? styles.activeNav : ""}
          aria-current={page === "backtest" ? "page" : undefined}
          onClick={() => setPage("backtest")}
        >
          <Icon name="flask" size={22} />
          <span>백테스트</span>
        </button>
        <button
          className={page === "reports" ? styles.activeNav : ""}
          aria-current={page === "reports" ? "page" : undefined}
          onClick={() => setPage("reports")}
        >
          <Icon name="document" size={22} />
          <span>검증 리포트</span>
        </button>
        <button
          className={page === "hedge" ? styles.activeNav : ""}
          aria-current={page === "hedge" ? "page" : undefined}
          onClick={() => setPage("hedge")}
        >
          <Icon name="shield" size={22} />
          <span>동적 헤지</span>
        </button>
        <button
          className={page === "chat" ? styles.activeNav : ""}
          aria-current={page === "chat" ? "page" : undefined}
          onClick={() => setPage("chat")}
        >
          <Icon name="chat" size={22} />
          <span>AI 챗봇</span>
        </button>
      </nav>
    </div>
  );
}
