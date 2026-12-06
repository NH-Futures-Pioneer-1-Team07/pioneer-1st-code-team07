from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.chat.actions import ActionError
from app.chat.service import ChatService, ChatUnavailable

router = APIRouter(prefix="/api/chat")


class MessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class DecisionRequest(BaseModel):
    approve: bool


def _service(request: Request) -> ChatService:
    return request.app.state.chat


@router.post("/messages")
def send(body: MessageRequest, request: Request) -> dict[str, Any]:
    """질문에 답한다. 실행할 일이 있으면 `actions`에 확인할 문구를 담는다."""
    try:
        return _service(request).send(body.text)
    except ChatUnavailable as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@router.post("/actions/{action_id}")
def decide(action_id: str, body: DecisionRequest, request: Request) -> dict[str, str]:
    """확인(`approve=true`)하면 실행하고, 아니면 버린다."""
    try:
        return _service(request).decide(action_id, body.approve)
    except ActionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("/events")
def events(request: Request, after: int | None = None) -> dict[str, Any]:
    """`after` 뒤에 생긴 알림. `after` 없이 부르면 현재 위치만 돌려준다."""
    return _service(request).events(after)
