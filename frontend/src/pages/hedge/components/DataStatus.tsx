import type { HedgeJobRun, HedgeOverview } from "../../../apis/types";
import { dotted } from "../../../data/format";
import { JOB_STEPS, freshnessItems, groupJobs, jobStatusLabel, kstDateTime, stepLabel } from "../../../data/hedgeView";
import styles from "./DataStatus.module.css";

const STATUS_CLASS: Record<string, string> = {
  ok: styles.ok,
  failed: styles.failed,
  running: styles.running,
  skipped: styles.skipped,
};

function StepBadge({ job }: { job: HedgeJobRun | undefined }) {
  if (!job) return <span className={styles.none}>—</span>;
  return (
    <span className={`badge ${STATUS_CLASS[job.status] ?? ""}`} title={job.message ?? undefined}>
      {jobStatusLabel(job.status)}
    </span>
  );
}

/** 원천 데이터 수집 시점, 다음 자동 실행, 거래일별 작업 결과. */
export default function DataStatus({
  overview,
  jobs,
  jobsError,
}: {
  overview: HedgeOverview | null;
  jobs: HedgeJobRun[] | null;
  jobsError: string | null;
}) {
  const groups = jobs ? groupJobs(jobs) : [];
  const extraSteps = [...new Set((jobs ?? []).map((job) => job.step))].filter(
    (step) => !(JOB_STEPS as readonly string[]).includes(step),
  );
  const steps = [...JOB_STEPS, ...extraSteps];
  return (
    <section className={`panel ${styles.panel}`} aria-labelledby="hedge-data-title">
      <div className="section-head">
        <div>
          <h2 id="hedge-data-title">데이터 상태</h2>
          <p>서버 스케줄러가 평일 07:00·18:00 KST에 수집하고 신호를 계산합니다.</p>
        </div>
        {overview && (
          <span className={`badge ${overview.scheduler.enabled ? styles.ok : styles.failed}`}>
            {overview.scheduler.enabled
              ? `다음 실행 ${kstDateTime(overview.scheduler.next_run)}${overview.scheduler.next_label ? ` · ${overview.scheduler.next_label}` : ""}`
              : "스케줄러 꺼짐"}
          </span>
        )}
      </div>

      {overview ? (
        <dl className={styles.fresh}>
          {freshnessItems(overview).map((item) => (
            <div key={item.id} className={item.missing ? styles.stale : ""}>
              <dt>{item.label}</dt>
              <dd>{item.missing ? "수집 없음" : item.value}</dd>
            </div>
          ))}
        </dl>
      ) : (
        <p className={styles.state}>수집 시점을 불러오는 중…</p>
      )}

      <div className={styles.jobsHead}>
        <h3>최근 작업 결과</h3>
        <small className="muted">셀에 마우스를 올리면 단계 메시지가 보입니다.</small>
      </div>
      {jobs === null ? (
        <p className={styles.state}>{jobsError ? `작업 이력을 불러오지 못했습니다. ${jobsError}` : "불러오는 중…"}</p>
      ) : groups.length === 0 ? (
        <p className={styles.state}>아직 실행된 작업이 없습니다.</p>
      ) : (
        <div className={`table-wrap ${styles.tableWrap}`}>
          <table className={`data-table ${styles.table}`}>
            <caption className="sr-only">거래일별 수집·신호 작업 결과</caption>
            <thead>
              <tr>
                <th>거래일</th>
                {steps.map((step) => (
                  <th key={step}>{stepLabel(step)}</th>
                ))}
                <th>메시지</th>
              </tr>
            </thead>
            <tbody>
              {groups.map((group) => (
                <tr key={group.tradeDate}>
                  <td>{dotted(group.tradeDate)}</td>
                  {steps.map((step) => (
                    <td key={step}>
                      <StepBadge job={group.steps.find((job) => job.step === step)} />
                    </td>
                  ))}
                  <td>
                    <div className={styles.messages}>
                    {group.steps
                      .filter((job) => job.message)
                      .map((job) => (
                        <span key={job.step} className={job.status === "failed" ? styles.failText : ""}>
                          {stepLabel(job.step)}: {job.message}
                        </span>
                      ))}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {jobs !== null && jobsError && <p className={styles.failText}>최신 작업 이력을 불러오지 못했습니다. {jobsError}</p>}
    </section>
  );
}
