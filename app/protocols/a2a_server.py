"""Official A2A SDK 1.3.1 server: Agent Card (/.well-known/agent-card.json & agent.json) + /a2a."""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from collections.abc import Iterable

from a2a.auth.user import UnauthenticatedUser, User
from a2a.server.agent_execution import AgentExecutor
from a2a.server.agent_execution import RequestContext as A2ARequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    Part,
    Task,
    TaskState,
    TaskStatus,
)
from fastapi import FastAPI
from google.protobuf import json_format
from google.protobuf.struct_pb2 import Value
from starlette.requests import Request

from app.domain.catalog import HOTEL_NAME
from app.domain.contracts import ConciergeService, HotelError, RequestContext
from app.domain.telemetry import redact_phones
from app.protocols.context import (
    DEFAULT_TRUSTED_PROXIES,
    SlidingWindowRateLimiter,
    extract_client_ip,
)


class CallerScopedUser(User):
    """Per-caller principal isolating A2A task lists/history across independent clients."""

    def __init__(self, principal: str) -> None:
        self._principal = principal

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._principal


class IsolatedA2ACallContextBuilder(DefaultServerCallContextBuilder):
    """Captures real client IP (respecting trusted proxies) and isolates callers per credential."""

    def __init__(self, trusted_proxies: Iterable[str] = DEFAULT_TRUSTED_PROXIES) -> None:
        super().__init__()
        self._trusted_proxies = tuple(trusted_proxies)

    def build_user(self, request: Request) -> User:
        caller_secret = (
            request.headers.get("authorization")
            or request.headers.get("x-a2a-caller-token")
            or request.headers.get("x-session-id")
        )
        if caller_secret and caller_secret.strip():
            digest = hashlib.sha256(caller_secret.strip().encode("utf-8")).hexdigest()[:24]
            return CallerScopedUser(f"caller-{digest}")
        # Anonymous callers use UnauthenticatedUser so multi-turn taskId continuation works while ListTasks stays empty.
        return UnauthenticatedUser()

    def build(self, request: Request) -> ServerCallContext:
        ctx = super().build(request)
        ctx.state["client_ip"] = extract_client_ip(request, self._trusted_proxies)
        return ctx


def build_agent_card(public_base_url: str) -> AgentCard:
    base = public_base_url.rstrip("/")
    return AgentCard(
        name=f"{HOTEL_NAME}礼宾 Agent",
        description="云栖精品设计酒店官方礼宾与直连预订 Agent，支持信息咨询、查房报价、替代方案协商、锁房预订与订单管理。",
        version="0.2.0",
        provider=AgentProvider(
            organization=HOTEL_NAME,
            url=base,
        ),
        documentation_url=f"{base}/llms.txt",
        supported_interfaces=[
            AgentInterface(
                url=f"{base}/a2a",
                protocol_binding="JSONRPC",
                protocol_version="1.0",
            )
        ],
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=False,
        ),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/plain", "application/json"],
        skills=[
            AgentSkill(
                id="get_hotel_info",
                name="酒店信息与设施政策咨询",
                description="查询位置交通、地铁距离、停车场充电桩、健身房、洗衣房、大堂吧与入住取消政策。",
                tags=["hotel", "info", "policy", "transit"],
                examples=["这家酒店离地铁多远？能免费停车吗？有健身房吗？"],
            ),
            AgentSkill(
                id="check_availability_and_quote",
                name="实时查房与报价",
                description="按日期、房型、楼层、是否临街、禁烟和入住人数查询真实房态、生成 10 分钟报价单，无完全匹配时自动给出替代方案。",
                tags=["hotel", "availability", "quote"],
                examples=["帮我查下周五和周六两晚，4层以上安静禁烟大床房，要2间"],
            ),
            AgentSkill(
                id="create_reservation",
                name="锁房下单",
                description="在获得用户明确确认和入住人姓名、手机号后锁定房间 15 分钟并返回模拟支付链接。",
                tags=["hotel", "booking", "reservation"],
                examples=["确认预订刚才的方案，入住人张三，手机号 13800138000"],
            ),
            AgentSkill(
                id="manage_reservation",
                name="订单查询与取消",
                description="凭订单号与预留手机号查询订单状态，或在符合取消政策时自助取消并释放房态。",
                tags=["hotel", "order", "cancel"],
                examples=["帮我取消订单 HT20261126-K7Q2，手机号 13800138000"],
            ),
            AgentSkill(
                id="ask_concierge",
                name="礼宾协商与特殊需求",
                description="处理提前入住、免费婴儿床、预留车位等非结构化咨询，并记录到订单特殊需求。",
                tags=["hotel", "concierge", "special-requests"],
                examples=["我们大概上午 11 点到，能提前入住吗？另外需要一张婴儿床"],
            ),
        ],
    )


def _extract_input_text(context: A2ARequestContext) -> str:
    text = context.get_user_input().strip()
    if text:
        return text
    msg = context.message
    if msg is not None:
        chunks: list[str] = []
        for part in msg.parts:
            if part.HasField("data"):
                raw = json_format.MessageToDict(part.data)
                chunks.append(json.dumps(raw, ensure_ascii=False))
        return "\n".join(chunks).strip()
    return ""


def _sanitize_history_message(msg: Message | None) -> list[Message]:
    if msg is None:
        return []
    safe_parts: list[Part] = []
    for part in msg.parts:
        if part.text:
            safe_parts.append(Part(text=str(redact_phones(part.text))))
        elif part.HasField("data"):
            redacted = redact_phones(json_format.MessageToDict(part.data))
            val = Value()
            json_format.ParseDict(redacted, val)
            safe_parts.append(Part(data=val))
    return [
        Message(
            message_id=msg.message_id,
            context_id=msg.context_id,
            task_id=msg.task_id,
            role=msg.role,
            parts=safe_parts,
        )
    ]


class ConciergeAgentExecutor(AgentExecutor):
    def __init__(
        self,
        concierge: ConciergeService,
        concierge_limiter: SlidingWindowRateLimiter,
    ) -> None:
        self.concierge = concierge
        self.concierge_limiter = concierge_limiter

    async def execute(self, context: A2ARequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id or str(uuid.uuid4())
        context_id = context.context_id or f"a2a-{secrets.token_urlsafe(12)}"
        is_continuation = context.current_task is not None
        if not is_continuation:
            initial_task = Task(
                id=task_id,
                context_id=context_id,
                status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                history=_sanitize_history_message(context.message),
            )
            await event_queue.enqueue_event(initial_task)
        updater = TaskUpdater(event_queue=event_queue, task_id=task_id, context_id=context_id)

        user_text = _extract_input_text(context)
        if not user_text:
            await updater.requires_input(
                message=updater.new_agent_message([Part(text="请告诉我您想咨询或预订的酒店信息。")]),
            )
            return

        await updater.start_work()

        call_state = context.call_context.state if context.call_context else {}
        client_ip = str(call_state.get("client_ip") or "127.0.0.1")
        caller_headers = call_state.get("headers") or {}
        agent_name = str(caller_headers.get("x-agent-name") or "A2A-Client")

        # Scope concierge history to caller principal + context_id to prevent cross-caller history sharing
        caller = context.call_context.user if context.call_context else None
        principal = caller.user_name if caller and caller.is_authenticated else ""
        # An unauthenticated client may choose a contextId; bind its history to the
        # server-generated, unguessable task ID instead. Authenticated callers can
        # deliberately share a context between their own tasks.
        scope = f"{principal}:{context_id}" if principal else f"anonymous:{task_id}"
        scoped_sid = f"a2a-{hashlib.sha256(scope.encode()).hexdigest()[:24]}"
        req_ctx = RequestContext(
            protocol="A2A",
            agent_name=agent_name,
            session_id=scoped_sid,
            ip=client_ip,
            request_id=task_id[:12],
        )

        try:
            self.concierge_limiter.check(req_ctx.ip)
            resp = await self.concierge.ask(user_text, scoped_sid, req_ctx)
        except HotelError as exc:
            err_msg = str(redact_phones(f"{exc.message}（错误码：{exc.code.value}）。{exc.hint}"))
            await updater.failed(
                message=updater.new_agent_message([Part(text=err_msg)]),
            )
            return
        except Exception as exc:  # pragma: no cover - defensive fallback
            await updater.failed(
                message=updater.new_agent_message([Part(text=str(redact_phones(f"礼宾服务处理异常：{exc}")))]),
            )
            return

        for idx, artifact in enumerate(resp.artifacts):
            data_value = Value()
            json_format.ParseDict(redact_phones(artifact), data_value)
            await updater.add_artifact(
                parts=[Part(data=data_value)],
                artifact_id=f"artifact-{idx + 1}",
                name=str(artifact.get("type", f"result-{idx + 1}")),
            )

        agent_message = updater.new_agent_message([Part(text=str(redact_phones(resp.reply)))])
        if resp.state == "input_required":
            await updater.requires_input(message=agent_message)
        else:
            await updater.complete(message=agent_message)

    async def cancel(self, context: A2ARequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id or str(uuid.uuid4())
        context_id = context.context_id or "a2a-cancelled"
        updater = TaskUpdater(event_queue=event_queue, task_id=task_id, context_id=context_id)
        await updater.cancel(
            message=updater.new_agent_message([Part(text="任务已取消。")]),
        )


class RedactingIsolatedTaskStore(InMemoryTaskStore):
    """Redacts phone numbers from all persisted A2A messages (including SDK-appended turns) & blocks anonymous listing."""

    async def save(self, task: Task, context: ServerCallContext) -> None:
        # The SDK returns its live TaskManager object, not the store's copy.
        # Sanitize it as well so a continuation response cannot echo SDK-appended input.
        for msg in task.history:
            msg.CopyFrom(_sanitize_history_message(msg)[0])
        if task.status.HasField("message"):
            task.status.message.CopyFrom(_sanitize_history_message(task.status.message)[0])
        task.ClearField("metadata")
        for art in task.artifacts:
            art.ClearField("metadata")
            for part in art.parts:
                if part.text:
                    part.text = str(redact_phones(part.text))
                elif part.HasField("data"):
                    redacted = redact_phones(json_format.MessageToDict(part.data))
                    val = Value()
                    json_format.ParseDict(redacted, val)
                    part.data.CopyFrom(val)
        await super().save(task, context)

    async def list(self, params: ListTasksRequest, context: ServerCallContext) -> ListTasksResponse:
        if not context.user.is_authenticated:
            return ListTasksResponse()
        return await super().list(params, context)


def mount_a2a_routes(
    app: FastAPI,
    public_base_url: str,
    concierge: ConciergeService,
    concierge_limiter: SlidingWindowRateLimiter,
    trusted_proxies: Iterable[str] = DEFAULT_TRUSTED_PROXIES,
) -> AgentCard:
    agent_card = build_agent_card(public_base_url)
    executor = ConciergeAgentExecutor(concierge, concierge_limiter)
    handler = DefaultRequestHandler(
        agent_executor=executor,
        task_store=RedactingIsolatedTaskStore(),
        agent_card=agent_card,
    )
    card_routes = create_agent_card_routes(
        agent_card=agent_card,
        card_url="/.well-known/agent-card.json",
    ) + create_agent_card_routes(
        agent_card=agent_card,
        card_url="/.well-known/agent.json",
    )
    rpc_routes = create_jsonrpc_routes(
        request_handler=handler,
        rpc_url="/a2a",
        context_builder=IsolatedA2ACallContextBuilder(trusted_proxies),
        enable_v0_3_compat=True,
    )
    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=card_routes,
        jsonrpc_routes=rpc_routes,
    )
    return agent_card
