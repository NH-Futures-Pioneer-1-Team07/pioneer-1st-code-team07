import { http } from "./client";
import type { ChatEvent, ChatReply } from "./types";

// 답변 생성과 주문 처리는 오래 걸릴 수 있어 기본 제한 시간을 늘린다.
const timeout = 90000;

export const sendChatMessage = (text: string) =>
  http.post<ChatReply>("/api/chat/messages", { text }, { timeout }).then((r) => r.data);

export const decideChatAction = (id: string, approve: boolean) =>
  http
    .post<{ text: string }>(`/api/chat/actions/${encodeURIComponent(id)}`, { approve }, { timeout })
    .then((r) => r.data);

/** `after`가 없으면 서버는 현재 커서만 돌려준다. */
export const fetchChatEvents = (after: number | null) =>
  http
    .get<{ cursor: number; events: ChatEvent[] }>("/api/chat/events", {
      params: after === null ? undefined : { after },
    })
    .then((r) => r.data);
