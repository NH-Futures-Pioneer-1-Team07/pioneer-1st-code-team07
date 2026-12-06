import { useCallback, useEffect, useRef, useState } from "react";
import { decideChatAction, fetchChatEvents, sendChatMessage } from "../../apis/chat";
import { errorMessage } from "../../apis/client";

type NewMessage =
  | { kind: "user" | "assistant" | "error"; text: string }
  | { kind: "event"; text: string; time: string }
  | { kind: "action"; text: string; actionId: string; approved: boolean | null };

export type ChatMessage = NewMessage & { id: number };

const greeting: ChatMessage = {
  id: 0,
  kind: "assistant",
  text: [
    "안녕하세요. NH 모의계좌를 도와드리는 AI 챗봇입니다.",
    "이런 요청을 할 수 있어요.",
    "· 시세 조회",
    "· 계좌 조회",
    "· 주문",
    "· 실행 중인 전략 확인",
    "· 전략 시작·종료",
    "· 보유 종목 전체 청산",
  ].join("\n"),
};

export function useChatPage() {
  const [messages, setMessages] = useState<ChatMessage[]>([greeting]);
  const [pending, setPending] = useState(0);
  const nextId = useRef(1);

  const append = useCallback((added: NewMessage[]) => {
    const withIds = added.map((message) => ({ ...message, id: nextId.current++ }));
    setMessages((current) => [...current, ...withIds]);
  }, []);

  const send = async (text: string) => {
    append([{ kind: "user", text }]);
    setPending((count) => count + 1);
    try {
      const reply = await sendChatMessage(text);
      append([
        ...(reply.text ? [{ kind: "assistant" as const, text: reply.text }] : []),
        ...reply.actions.map((action) => ({
          kind: "action" as const,
          text: action.summary,
          actionId: action.id,
          approved: null,
        })),
      ]);
    } catch (failure) {
      append([{ kind: "error", text: errorMessage(failure) }]);
    } finally {
      setPending((count) => count - 1);
    }
  };

  const decide = async (actionId: string, approve: boolean) => {
    setMessages((current) =>
      current.map((message) =>
        message.kind === "action" && message.actionId === actionId ? { ...message, approved: approve } : message,
      ),
    );
    setPending((count) => count + 1);
    try {
      const reply = await decideChatAction(actionId, approve);
      append([{ kind: "assistant", text: reply.text }]);
    } catch (failure) {
      append([{ kind: "error", text: errorMessage(failure) }]);
    } finally {
      setPending((count) => count - 1);
    }
  };

  // 알림 폴링. 첫 호출은 현재 커서만 받고, 이후 커서 뒤의 알림을 이어 붙인다.
  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    let cursor: number | null = null;
    const poll = async () => {
      try {
        const result = await fetchChatEvents(cursor);
        if (cancelled) return;
        cursor = result.cursor;
        if (result.events.length > 0) {
          append(result.events.map((event) => ({ kind: "event", text: event.text, time: event.time })));
        }
      } catch {
        // 알림 조회 실패는 알리지 않고 다음 주기에 다시 시도한다.
      }
      if (!cancelled) timer = window.setTimeout(poll, 3000);
    };
    void poll();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [append]);

  return { messages, pending: pending > 0, send, decide };
}
