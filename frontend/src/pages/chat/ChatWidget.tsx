import { useEffect, useId, useRef, useState } from "react";
import Icon from "../../components/common/Icon";
import { useChat } from "./useChat";
import styles from "./ChatWidget.module.css";

export default function ChatWidget() {
  const { messages, pending, send, decide } = useChat();
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const panelId = useId();
  const titleId = useId();
  const launcher = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLElement>(null);
  const list = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (open) panel.current?.focus();
  }, [open]);

  // 접힌 동안에 받은 메시지는 채팅창을 열 때도 맨 아래까지 표시한다.
  useEffect(() => {
    if (open && list.current) list.current.scrollTop = list.current.scrollHeight;
  }, [open, messages, pending]);

  const close = () => {
    setOpen(false);
    window.requestAnimationFrame(() => launcher.current?.focus());
  };

  const submit = () => {
    const text = draft.trim();
    if (!text || pending) return;
    setDraft("");
    void send(text);
  };

  return (
    <div
      className={styles.widget}
      onKeyDown={(event) => {
        if (event.key !== "Escape" || event.nativeEvent.isComposing || !open) return;
        event.stopPropagation();
        close();
      }}
    >
      <button
        ref={launcher}
        type="button"
        className={`button primary ${styles.launcher}`}
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen(!open)}
      >
        <Icon name="chat" size={22} />
        AI 챗봇
      </button>
      <section
        id={panelId}
        ref={panel}
        className={styles.chat}
        aria-labelledby={titleId}
        tabIndex={-1}
        hidden={!open}
      >
        <header className={styles.header}>
          <div>
            <h2 id={titleId}>AI 챗봇</h2>
            <p>확인한 작업은 NH 모의계좌에 반영됩니다.</p>
          </div>
          <button type="button" className={styles.close} aria-label="채팅창 접기" onClick={close}>
            <Icon name="close" size={20} />
          </button>
        </header>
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
    </div>
  );
}
