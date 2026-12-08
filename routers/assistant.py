import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from Agents import data_assistant_agent

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/assistant", tags=["assistant"])


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class AssistantChatRequest(BaseModel):
    profile_id: str | None = None
    module: str | None = None
    screen: str
    screen_id: str | None = None
    fields: list[dict] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list, max_length=500)
    rows_total: int = Field(0, description="Rows the screen has, when more than the rows sent")
    selected: list[int] = Field(default_factory=list, description="Row numbers (1 = first) the person selected")
    locked: list[int] = Field(default_factory=list, description="Row numbers already saved in APM, which cannot be edited")
    domain: str | None = None
    geography: str | None = None
    dimensions: list[dict] = Field(default_factory=list)
    messages: list[ChatTurn] = Field(..., min_length=1)


class AssistantEdit(BaseModel):
    row: int
    set: dict[str, Any]
    before: dict[str, Any] = Field(default_factory=dict)


class AssistantAction(BaseModel):
    type: Literal["edit_rows", "add_rows", "delete_rows", "replace_rows", "start_over"]
    title: str
    reason: str = ""
    edits: list[AssistantEdit] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_numbers: list[int] = Field(default_factory=list)
    count: int = 0


class AssistantChatResponse(BaseModel):
    reply: str
    actions: list[AssistantAction] = Field(default_factory=list)


@router.post("/chat", response_model=AssistantChatResponse)
async def chat(request: AssistantChatRequest):
    try:
        return await data_assistant_agent.chat(
            profile_id=request.profile_id, module=request.module, screen=request.screen, screen_id=request.screen_id,
            fields=request.fields, rows=request.rows, rows_total=request.rows_total, selected=request.selected,
            locked=request.locked, domain=request.domain, geography=request.geography, dimensions=request.dimensions,
            messages=[m.model_dump() for m in request.messages],
        )
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("assistant: chat failed for %s", request.screen)
        raise HTTPException(status_code=502, detail=f"The assistant could not answer: {e}")