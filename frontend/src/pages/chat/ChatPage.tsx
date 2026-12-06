import { useEffect, useRef, useState } from "react";
import Icon from "../../components/common/Icon";
import { useChatPage } from "./useChatPage";
import styles from "./ChatPage.module.css";

export default function ChatPage({ active }: { active: boolean }) {
  const { messages, pending, send, decide } = useChatPage();
  const [draft, setDraft] = useState("");
  const list = useRef<HTMLDivElement>(null);

  // 숨겨진 동안에는 스크롤할 수 없어 탭이 다시 보일 때도 맨 아래로 옮긴다.
  useEffect(() => {
    if (active && list.current) list.current.scrollTop = list.current.scrollHeight;
  }, [active, messages, pending]);

  const submit = () => {
    const text = draft.trim();
    if (!text || pending) return;
    setDraft("");
    void send(text);
  };

  return (
    <section className={`panel ${styles.chat}`} aria-label="AI 챗봇">
      <div ref={list} className={styles.messages} role="log">
        {messages.map((message) => (
          <div key={message.id} className={`${styles.bubble} ${styles[message.kind]}`}>
            {message.kind === "event" && <small className={styles.eventHead}>🔔 알림 · {message.time}</small>}
            {message.text}
            {message.kind === "action" && (
              <div className={styles.actions}>
                <button
                  type="button"
                  className="button primary"
                  disabled={message.approved !== null}
                  onClick={() => void decide(message.actionId, true)}
                >
                  확인
                </button>
                <button
                  type="button"
                  className="button secondary"
                  disabled={message.approved !== null}
                  onClick={() => void decide(message.actionId, false)}
                >
                  취소
                </button>
                {message.approved !== null && <span className="badge">{message.approved ? "확인됨" : "취소됨"}</span>}
              </div>
            )}
          </div>
        ))}
        {pending && (
          <div className={`${styles.bubble} ${styles.assistant} ${styles.pending}`}>
            <Icon name="spinner" spin />
            답변을 기다리는 중…
          </div>
        )}
      </div>
      <form
        className={styles.composer}
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <textarea
          rows={2}
          value={draft}
          aria-label="메시지 입력"
          placeholder="메시지를 입력하세요 (Shift+Enter 줄바꿈)"
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing) return;
            event.preventDefault();
            submit();
          }}
        />
        <button type="submit" className="button primary" disabled={pending || !draft.trim()}>
          전송
        </button>
      </form>
    </section>
  );
}
