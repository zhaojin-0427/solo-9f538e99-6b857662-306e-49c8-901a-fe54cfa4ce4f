"""In-memory session store and guidance state transitions."""

from __future__ import annotations

import re
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any

from .models import (
    ConfirmRequest,
    ContingencyOut,
    GuidanceRequest,
    GuidanceResponse,
    OutageRequest,
    PlanResponse,
    SegmentOut,
    StepOut,
    StepTokenRequest,
)
from .planner import (
    Edge,
    Graph,
    NoGuaranteedRoute,
    PlannedRoute,
    build_graph,
    plan_guaranteed_route,
    shortest_path,
)


class SessionError(Exception):
    """An invalid session action or missing session."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


def new_step_uid() -> str:
    """Mint an opaque identifier for one occurrence of the current step."""

    return f"step-{uuid.uuid4().hex}"


@dataclass
class StepOccurrence:
    """One time at which a given step was presented as 'the step in front'."""

    step_uid: str
    step_number: int
    edge_uid: str | None
    segment_id: str | None
    reason: str
    repeated_passage: bool = False


@dataclass
class GuidanceSession:
    session_id: str
    request: GuidanceRequest
    graph: Graph
    destination: str
    budget_minutes: int
    current_point: str
    edge_uids: list[str]
    plan: PlannedRoute
    elapsed_minutes: int = 0
    completed_count: int = 0
    route_kind: str = "nominal"
    ridden_elevators: set[str] = field(default_factory=set)
    reported_outage_elevator_id: str | None = None
    status: str = "in_progress"
    history: list[dict[str, Any]] = field(default_factory=list)
    # Identifier of the live current-step occurrence. Stable across GETs and
    # rejected calls; rotated after every successful confirm/outage.
    current_step_uid: str = ""
    current_step_repeated: bool = False
    step_occurrences: list[StepOccurrence] = field(default_factory=list)
    issued_step_uids: set[str] = field(default_factory=set)


SESSIONS: dict[str, GuidanceSession] = {}
STORE_LOCK = threading.RLock()


def edge_to_output(edge: Edge) -> SegmentOut:
    if edge.elevator_id is not None:
        instruction = (
            f"前往 {edge.source} 的 {edge.elevator_id} 号梯口并准备搭乘；"
            f"乘梯到 {edge.target}，乘梯用时 {edge.minutes} 分钟。"
            "若准备搭乘时发现该梯停运，请调用 outage 报告；"
            "若电梯可用并已走完该路段，请调用 confirm 确认。"
        )
        kind = "elevator"
    else:
        instruction = (
            f"沿无障碍通道从 {edge.source} 行至 {edge.target}，"
            f"预计 {edge.minutes} 分钟；走完后调用 confirm 确认。"
        )
        kind = "walking"

    return SegmentOut(
        edge_uid=edge.uid,
        segment_id=edge.segment_id,
        from_point=edge.source,
        to_point=edge.target,
        minutes=edge.minutes,
        kind=kind,
        direction=edge.submitted_direction,  # type: ignore[arg-type]
        traversal=edge.traversal,  # type: ignore[arg-type]
        elevator_id=edge.elevator_id,
        instruction=instruction,
    )


def points_for_edges(start_point: str, edges: list[Edge]) -> list[str]:
    if not edges:
        return [start_point]
    points = [edges[0].source]
    for edge in edges:
        points.append(edge.target)
    return points


def get_session(session_id: str) -> GuidanceSession:
    with STORE_LOCK:
        session = SESSIONS.get(session_id)
    if session is None:
        raise SessionError(404, "SESSION_NOT_FOUND", "引路会话不存在或已因服务重启清空。")
    return session


def current_edge(session: GuidanceSession) -> Edge | None:
    if not session.edge_uids:
        return None
    return session.graph.by_uid[session.edge_uids[0]]


def can_report_outage(session: GuidanceSession, edge: Edge | None) -> bool:
    return (
        session.status == "in_progress"
        and edge is not None
        and edge.elevator_id is not None
        and session.reported_outage_elevator_id is None
        and edge.elevator_id not in session.ridden_elevators
    )


# ---------------------------------------------------------------------------
# Per-occurrence step identifiers (anti-replay / optimistic concurrency)
# ---------------------------------------------------------------------------

# Declared request fields that may carry the current-step identifier.
_TOKEN_FIELDS: tuple[str, ...] = (
    "step_uid",
    "step_token",
    "step_id",
    "step_uuid",
    "current_step_uid",
    "idempotency_key",
    "request_token",
    "token",
    "action_token",
    "confirm_token",
    "outage_token",
    "step_key",
    "step_nonce",
    "nonce",
    "uid",
    "id",
)

_FLAT_TOKEN_KEY_RE = re.compile(
    r"^(?:(?:current|guidance|this|the)[_]?)?"
    r"(?:step|passage)"
    r"(?:[_]?(?:uid|id|token|key|nonce))?$"
    r"|^(?:step[_]?)?(?:uid|token|nonce)$"
    r"|^(?:action|confirm|outage)[_]?token$"
)


def _flat_key(key: Any) -> str:
    return re.sub(r"[_\-\s]+", "_", str(key)).strip("_").lower().replace("_", "")


def _token_value(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (str, int)):
        text = str(value).strip()
        return text or None
    return None


def extract_step_token(
    payload: StepTokenRequest | ConfirmRequest | OutageRequest | None,
    header_token: str | None = None,
) -> str | None:
    """Find the current-step identifier under any supported request alias."""

    if payload is not None:
        for field_name in _TOKEN_FIELDS:
            value = _token_value(getattr(payload, field_name, None))
            if value is not None:
                return value

        extra = getattr(payload, "model_extra", None)
        if isinstance(extra, dict):
            for key, value in extra.items():
                flat = _flat_key(key)
                if flat in {"step", "currentstep", "currentstepuid"} and isinstance(
                    value, dict
                ):
                    nested = extract_step_token_from_mapping(value)
                    if nested is not None:
                        return nested
                if _FLAT_TOKEN_KEY_RE.match(flat):
                    token = _token_value(value)
                    if token is not None:
                        return token
                if flat in {"step", "currentstep"}:
                    token = _token_value(value)
                    if token is not None:
                        return token

    return _token_value(header_token)


def extract_step_token_from_mapping(data: dict[str, Any]) -> str | None:
    for key, value in data.items():
        flat = _flat_key(key)
        if flat in {"step", "currentstep"} and isinstance(value, dict):
            nested = extract_step_token_from_mapping(value)
            if nested is not None:
                return nested
        if _FLAT_TOKEN_KEY_RE.match(flat):
            token = _token_value(value)
            if token is not None:
                return token
    return None


def mint_step_occurrence(
    session: GuidanceSession, *, reason: str
) -> StepOccurrence:
    """Create and store the live identifier for the new current step occurrence."""

    edge = current_edge(session)
    repeated = False
    if edge is not None:
        for record in session.step_occurrences:
            if record.edge_uid == edge.uid or record.segment_id == edge.segment_id:
                repeated = True
                break

    token = new_step_uid()
    occurrence = StepOccurrence(
        step_uid=token,
        step_number=session.completed_count + 1,
        edge_uid=edge.uid if edge is not None else None,
        segment_id=edge.segment_id if edge is not None else None,
        reason=reason,
        repeated_passage=repeated,
    )
    session.step_occurrences.append(occurrence)
    session.issued_step_uids.add(token)
    session.current_step_uid = token
    session.current_step_repeated = repeated
    return occurrence


def _refresh_extra(
    session: GuidanceSession,
    edge: Edge | None,
    *,
    reason: str,
) -> dict[str, Any]:
    extra: dict[str, Any] = {
        "session_id": session.session_id,
        "refresh": True,
        "refresh_required": True,
        "prompt": "refresh",
        "step_uid_error": reason,
        "current_step_uid": session.current_step_uid,
        "step_uid": session.current_step_uid,
        "step_token": session.current_step_uid,
        "step_id": session.current_step_uid,
        "token": session.current_step_uid,
        "current_step_number": session.completed_count + 1,
        "step_number": session.completed_count + 1,
        "current_point": session.current_point,
        "remaining_minutes": session.budget_minutes - session.elapsed_minutes,
    }
    if edge is not None:
        extra["current_edge_uid"] = edge.uid
        extra["current_segment_id"] = edge.segment_id
    try:
        extra["step"] = build_step(session).model_dump(mode="json", by_alias=True)
    except Exception:  # pragma: no cover - defensive, never block the error
        pass
    return extra


def raise_stale_step(
    session: GuidanceSession,
    edge: Edge | None,
    *,
    reason: str,
    supplied: str | None = None,
) -> None:
    specific_codes = {
        "expired": "STEP_UID_EXPIRED",
        "invalid": "INVALID_STEP_UID",
        "ambiguous": "AMBIGUOUS_STEP_UID",
        "required": "STEP_UID_REQUIRED",
    }
    if reason == "expired":
        message = (
            "眼前这一步已经处理或因停运换线而变化：该步骤标识已失效。"
            "请重新查询 GET /api/sessions/{session_id} 刷新，并用返回的新 "
            "step_uid 提交；当前位置、剩余分钟和历史均未改动。"
        )
    elif reason == "invalid":
        message = (
            "提交的 step_uid 不属于本会话或无法识别。请重新查询 "
            "GET /api/sessions/{session_id} 刷新，并使用 step.step_uid 的当前值；"
            "当前位置、剩余分钟和历史均未改动。"
        )
    else:  # required / ambiguous
        message = (
            "眼前这一步对应的通道此前已经作为当前步出现过（绕行后可能再次经过"
            "同一条通道），旧的 edge_uid/segment_id 或空请求无法唯一确定本次操作，"
            "直接提交可能在访客尚未走完时重复推进并扣时。请重新查询 "
            "GET /api/sessions/{session_id} 刷新，并携带当前 step.step_uid 后重试；"
            "当前位置、剩余分钟和历史均未改动。"
        )
    extra = _refresh_extra(session, edge, reason=reason)
    # Unified conflict code following STALE_EDGE_UID/STALE_SEGMENT_ID naming,
    # plus the finer-grained code for clients that want to branch on the cause.
    extra["error_code"] = specific_codes.get(reason, "STALE_STEP_UID")
    extra["reason_code"] = specific_codes.get(reason, "STALE_STEP_UID")
    extra["specific_code"] = specific_codes.get(reason, "STALE_STEP_UID")
    if supplied is not None:
        extra["supplied_step_uid"] = supplied
    raise SessionError(409, "STALE_STEP_UID", message, extra=extra)


def _legacy_id_is_ambiguous(
    session: GuidanceSession,
    edge: Edge,
    payload: ConfirmRequest | OutageRequest | None,
) -> list[str]:
    """Return supplied legacy identifiers matching current *and* earlier steps."""

    ambiguous: list[str] = []
    if payload is None:
        return ambiguous

    edge_uid = getattr(payload, "edge_uid", None)
    if edge_uid and edge_uid == edge.uid:
        if any(rec.edge_uid == edge_uid for rec in session.step_occurrences[:-1]):
            ambiguous.append("edge_uid")

    segment_id = getattr(payload, "segment_id", None)
    if segment_id and segment_id == edge.segment_id:
        if any(
            rec.segment_id == segment_id for rec in session.step_occurrences[:-1]
        ):
            ambiguous.append("segment_id")

    return ambiguous


def authorize_step_action(
    session: GuidanceSession,
    payload: ConfirmRequest | OutageRequest | None,
    *,
    header_token: str | None = None,
) -> str | None:
    """Validate the per-occurrence identifier under the session lock.

    Returns the validated token when one was supplied, otherwise ``None`` for a
    legacy call.  Raises :class:`SessionError` (without mutating state) when the
    token is stale/invalid or when a legacy call is ambiguous and must refresh.
    """

    edge = current_edge(session)

    candidate = extract_step_token(payload, header_token)

    # Tolerate clients that paste the step identifier into the legacy fields.
    if candidate is None and payload is not None:
        for legacy_value in (
            _token_value(getattr(payload, "edge_uid", None)),
            _token_value(getattr(payload, "segment_id", None)),
        ):
            if legacy_value and legacy_value in session.issued_step_uids:
                candidate = legacy_value
                break

    if candidate is not None:
        if candidate == session.current_step_uid:
            return candidate
        reason = "expired" if candidate in session.issued_step_uids else "invalid"
        raise_stale_step(session, edge, reason=reason, supplied=candidate)

    # No token supplied.  Legacy calls stay valid except in the ambiguous
    # repeated-passage situations described by the compatibility rules.
    if edge is not None:
        ambiguous_fields = _legacy_id_is_ambiguous(session, edge, payload)
        if ambiguous_fields:
            raise_stale_step(session, edge, reason="ambiguous")
        if session.current_step_repeated:
            raise_stale_step(session, edge, reason="required")

    return None


def build_step(session: GuidanceSession) -> StepOut:
    edge = current_edge(session)
    remaining = session.budget_minutes - session.elapsed_minutes

    can_confirm = session.status == "in_progress" and edge is not None
    can_outage = can_report_outage(session, edge)
    actions: list[str] = []
    if can_confirm:
        actions.append("confirm_completion")
    if can_outage:
        actions.append("report_elevator_outage")

    repeated = session.current_step_repeated and edge is not None
    uid_required = repeated
    legacy_confirm_allowed = not uid_required
    refresh_hint = (
        "注意：眼前这一段此前已经作为当前步出现过（绕行后再次经过同一通道），"
        f"为避免旧请求重复推进，确认或停运上报时请回传本步的 step_uid"
        f"（{session.current_step_uid}）；直接空确认或只填旧编号会被要求刷新。"
        if uid_required
        else ""
    )

    if session.status == "arrived":
        instruction = (
            f"已到达接驳点 {session.destination}，累计用时 "
            f"{session.elapsed_minutes} 分钟，剩余 {max(remaining, 0)} 分钟。引路结束。"
        )
        status = "arrived"
    elif session.status == "failed":
        instruction = (
            "引路未能继续保证准时到达；请按现场工作人员指引处理。"
            f"当前位置 {session.current_point}，剩余 {remaining} 分钟。"
        )
        status = "failed"
    elif edge is None:
        instruction = f"当前位置 {session.current_point} 已没有后续路段。"
        status = session.status
    elif edge.elevator_id is not None:
        if edge.elevator_id in session.ridden_elevators:
            instruction = (
                f"当前位置 {session.current_point}。下一段是 {edge.elevator_id} 号梯的"
                f"同梯分段/再次搭乘，前往 {edge.target}，乘梯 {edge.minutes} 分钟。"
                "该梯此前已成功乘坐，按规则不能再报告停运；请完成后确认。"
                f"当前剩余 {remaining} 分钟。"
            )
        else:
            instruction = (
                f"当前位置 {session.current_point}。下一段：在 {edge.source} 的 "
                f"{edge.elevator_id} 号梯准备搭乘，到 {edge.target}，"
                f"{edge.minutes} 分钟。当前剩余 {remaining} 分钟。"
                "走到梯口后若发现停运，请先调用 outage，乘梯时间不会扣除；"
                "若已正常走完，请调用 confirm。"
            )
        status = session.status
    else:
        instruction = (
            f"当前位置 {session.current_point}。下一段：从 {edge.source} 到 "
            f"{edge.target}，步行/通行 {edge.minutes} 分钟。"
            f"当前剩余 {remaining} 分钟；走完后调用 confirm。"
        )
        status = session.status

    if refresh_hint:
        instruction = f"{instruction} {refresh_hint}"

    segment_output = edge_to_output(edge) if edge else None
    if segment_output is not None and session.current_step_uid:
        segment_output = segment_output.model_copy(
            update={
                "step_uid": session.current_step_uid,
                "step_token": session.current_step_uid,
            }
        )

    return StepOut(
        step_uid=session.current_step_uid,
        step_token=session.current_step_uid,
        step_id=session.current_step_uid,
        current_step_uid=session.current_step_uid,
        id=session.current_step_uid,
        token=session.current_step_uid,
        step_number=session.completed_count + 1,
        status=status,
        current_point=session.current_point,
        next_segment=segment_output,
        remaining_minutes=remaining,
        elapsed_minutes=session.elapsed_minutes,
        can_confirm_completion=can_confirm,
        can_report_outage=can_outage,
        step_uid_required=uid_required,
        refresh_required=uid_required,
        repeated_passage=repeated,
        can_confirm_completion_without_step_uid=legacy_confirm_allowed,
        allowed_actions=actions,
        instruction=instruction,
    )


def guidance_response(
    session: GuidanceSession,
    message: str,
) -> GuidanceResponse:
    edges = [session.graph.by_uid[uid] for uid in session.edge_uids]
    return GuidanceResponse(
        session_id=session.session_id,
        status=session.status,  # type: ignore[arg-type]
        message=message,
        current_point=session.current_point,
        remaining_minutes=session.budget_minutes - session.elapsed_minutes,
        elapsed_minutes=session.elapsed_minutes,
        reported_outage_elevator_id=session.reported_outage_elevator_id,
        active_route_kind=session.route_kind,
        route_points=points_for_edges(session.current_point, edges),
        route_segments=[edge_to_output(edge) for edge in edges],
        step=build_step(session),
        history=session.history,
    )


def contingency_to_output(contingency: Any) -> ContingencyOut:
    return ContingencyOut(
        elevator_id=contingency.elevator_id,
        at_point=contingency.at_point,
        edge_uid=contingency.edge_uid,
        elapsed_before_boarding_minutes=contingency.elapsed_before,
        remaining_at_boarding_minutes=contingency.remaining_at_boarding,
        fallback_minutes=contingency.fallback_minutes,
        fallback_slack_minutes=(
            contingency.remaining_at_boarding - contingency.fallback_minutes
        ),
        fallback_points=points_for_edges(
            contingency.at_point, contingency.fallback_edges
        ),
        fallback_edge_uids=[edge.uid for edge in contingency.fallback_edges],
    )


def create_guidance(request: GuidanceRequest) -> PlanResponse:
    """Plan and, only when guaranteed, create an in-memory guidance session."""

    graph = build_graph(request)

    try:
        planned = plan_guaranteed_route(
            graph,
            request.start_point,
            request.destination_point,
            request.available_minutes,
        )
    except NoGuaranteedRoute as error:
        fastest_points: list[str] = []
        if error.fastest_edges:
            fastest_points = points_for_edges(
                request.start_point, error.fastest_edges
            )
        return PlanResponse(
            guaranteed=False,
            session_id=None,
            status="not_started",
            message=error.message,
            start_point=request.start_point,
            destination_point=request.destination_point,
            available_minutes=request.available_minutes,
            fastest_minutes=error.fastest_minutes,
            fastest_path_points=fastest_points,
            reason_code=error.reason_code,
        )

    session_id = uuid.uuid4().hex
    session = GuidanceSession(
        session_id=session_id,
        request=request,
        graph=graph,
        destination=request.destination_point,
        budget_minutes=request.available_minutes,
        current_point=request.start_point,
        edge_uids=[edge.uid for edge in planned.edges],
        plan=planned,
        status="arrived" if request.start_point == request.destination_point else "in_progress",
        history=[
            {
                "type": "plan_created",
                "nominal_minutes": planned.total_minutes,
                "available_minutes": request.available_minutes,
                "contingency_elevators": [
                    item.elevator_id for item in planned.contingencies
                ],
            }
        ],
    )
    if session.status == "arrived":
        session.history.append({"type": "arrived", "at_point": session.current_point})

    # The first presented step gets its stable occurrence identifier.
    mint_step_occurrence(session, reason="plan_created")

    with STORE_LOCK:
        SESSIONS[session_id] = session

    step = build_step(session)
    contingency_ids = {item.elevator_id for item in planned.contingencies}
    unaffected_elevator_ids = [
        elevator_id
        for elevator_id in graph.elevator_ids
        if elevator_id not in contingency_ids
    ]
    message = (
        f"已找到保证方案：无停运时用时 {planned.total_minutes} 分钟，"
        f"可用 {request.available_minutes} 分钟。每个首次搭乘的电梯口均已验证绕行方案。"
        "请按 step 指引逐步确认。"
    )
    if session.status == "arrived":
        message = "起点与接驳点相同，无需引路；当前已在接驳点。"

    return PlanResponse(
        guaranteed=True,
        session_id=session_id,
        status=session.status,
        message=message,
        start_point=request.start_point,
        destination_point=request.destination_point,
        available_minutes=request.available_minutes,
        nominal_minutes=planned.total_minutes,
        nominal_slack_minutes=request.available_minutes - planned.total_minutes,
        path_points=points_for_edges(request.start_point, planned.edges),
        segments=[edge_to_output(edge) for edge in planned.edges],
        contingencies=[
            contingency_to_output(item) for item in planned.contingencies
        ],
        unaffected_elevator_ids=unaffected_elevator_ids,
        step=step,
    )


def read_guidance(session_id: str) -> GuidanceResponse:
    with STORE_LOCK:
        session = get_session(session_id)
        return guidance_response(session, "当前引路状态。")


def _presented_step_token(
    session: GuidanceSession,
    payload: ConfirmRequest | OutageRequest | None,
    header_step_token: str | None,
) -> str | None:
    """Explicit token, including a token pasted into a legacy id field.

    When a legacy field (edge_uid/segment_id) actually carries an issued step
    identifier, it is consumed as the token and cleared so that the later
    legacy consistency check does not compare the token against the edge id.
    """

    candidate = extract_step_token(payload, header_step_token)
    if candidate is not None or payload is None:
        return candidate
    edge_uid = _token_value(getattr(payload, "edge_uid", None))
    if edge_uid and edge_uid in session.issued_step_uids:
        try:
            payload.edge_uid = None  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - models are mutable by default
            pass
        return edge_uid
    segment_id = _token_value(getattr(payload, "segment_id", None))
    if segment_id and segment_id in session.issued_step_uids:
        try:
            payload.segment_id = None  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover
            pass
        return segment_id
    return None


def _legacy_mismatch_extra(
    session: GuidanceSession, edge: Edge
) -> dict[str, Any]:
    return _refresh_extra(session, edge, reason="stale_legacy_identifier")


def confirm_completion(
    session_id: str,
    payload: ConfirmRequest | None = None,
    header_step_token: str | None = None,
) -> GuidanceResponse:
    payload = payload or ConfirmRequest()

    with STORE_LOCK:
        session = get_session(session_id)

        presented_token = _presented_step_token(session, payload, header_step_token)
        token_validated = False
        if presented_token is not None:
            # Validate an explicitly presented identifier before branching on
            # session status: concurrent duplicates then always observe the
            # rotated identifier and at most one request can take effect.
            if presented_token != session.current_step_uid:
                raise_stale_step(
                    session,
                    current_edge(session),
                    reason=(
                        "expired"
                        if presented_token in session.issued_step_uids
                        else "invalid"
                    ),
                    supplied=presented_token,
                )
            token_validated = True

        if session.status == "arrived":
            raise SessionError(
                409,
                "SESSION_ALREADY_ARRIVED",
                "会话已到达接驳点，不能再确认路段。",
            )
        if session.status == "failed":
            raise SessionError(
                409,
                "SESSION_FAILED",
                "会话已失去准时保证，不能继续确认引路。",
            )

        edge = current_edge(session)
        if edge is None:
            session.status = "failed"
            raise SessionError(
                409,
                "NO_NEXT_SEGMENT",
                "当前没有可确认的下一路段，但尚未记录到达接驳点。",
            )

        if not token_validated:
            # Empty/legacy calls are rejected here only when the current step
            # is ambiguous (a repeated passage); otherwise old behavior holds.
            authorize_step_action(session, payload)

        if payload.edge_uid and payload.edge_uid != edge.uid:
            extra = _legacy_mismatch_extra(session, edge)
            extra["current_edge_uid"] = edge.uid
            raise SessionError(
                409,
                "STALE_EDGE_UID",
                f"提交的 edge_uid={payload.edge_uid} 不是当前路段 {edge.uid}；"
                "请刷新会话并以当前 step.step_uid 为准提交。",
                extra=extra,
            )
        if payload.segment_id and payload.segment_id != edge.segment_id:
            extra = _legacy_mismatch_extra(session, edge)
            extra["current_segment_id"] = edge.segment_id
            raise SessionError(
                409,
                "STALE_SEGMENT_ID",
                f"提交的 segment_id={payload.segment_id} 不是当前路段 "
                f"{edge.segment_id}；请刷新会话并以当前 step.step_uid 为准提交。",
                extra=extra,
            )

        session.elapsed_minutes += edge.minutes
        session.current_point = edge.target
        session.completed_count += 1
        if edge.elevator_id is not None:
            session.ridden_elevators.add(edge.elevator_id)

        session.edge_uids.pop(0)

        # Rotate the step identifier: the previous token can never apply twice.
        mint_step_occurrence(session, reason="confirm_completed")

        event: dict[str, Any] = {
            "type": "segment_completed",
            "edge_uid": edge.uid,
            "segment_id": edge.segment_id,
            "from_point": edge.source,
            "to_point": edge.target,
            "minutes_deducted": edge.minutes,
            "elapsed_minutes": session.elapsed_minutes,
            "remaining_minutes": session.budget_minutes - session.elapsed_minutes,
        }
        if edge.elevator_id is not None:
            event["elevator_id"] = edge.elevator_id
            event["elevator_now_known_working"] = True
        session.history.append(event)

        if not session.edge_uids:
            if session.current_point == session.destination:
                session.status = "arrived"
                session.history.append(
                    {
                        "type": "arrived",
                        "at_point": session.current_point,
                        "elapsed_minutes": session.elapsed_minutes,
                        "remaining_minutes": session.budget_minutes
                        - session.elapsed_minutes,
                    }
                )
                message = "已确认最后一段完成，到达出口接驳点。"
            else:
                session.status = "failed"
                message = "路线数据异常：路段已走完但未到达接驳点。"
        else:
            remaining = session.budget_minutes - session.elapsed_minutes
            if remaining < 0:
                session.status = "failed"
                message = "用时已超过可用分钟数，无法保证赶上接驳车。"
            else:
                message = "已确认走完当前路段，并已更新当前位置和剩余分钟数。"

        return guidance_response(session, message)


def report_outage(
    session_id: str,
    payload: OutageRequest | None = None,
    header_step_token: str | None = None,
) -> GuidanceResponse:
    payload = payload or OutageRequest()

    with STORE_LOCK:
        session = get_session(session_id)

        presented_token = _presented_step_token(session, payload, header_step_token)
        token_validated = False
        if presented_token is not None:
            if presented_token != session.current_step_uid:
                raise_stale_step(
                    session,
                    current_edge(session),
                    reason=(
                        "expired"
                        if presented_token in session.issued_step_uids
                        else "invalid"
                    ),
                    supplied=presented_token,
                )
            token_validated = True

        if session.status != "in_progress":
            raise SessionError(
                409,
                "SESSION_NOT_IN_PROGRESS",
                f"会话状态为 {session.status}，不能报告停运。",
            )

        edge = current_edge(session)
        if edge is None:
            raise SessionError(409, "NO_NEXT_SEGMENT", "当前没有准备搭乘的电梯路段。")

        if not token_validated:
            authorize_step_action(session, payload)

        if payload.edge_uid and payload.edge_uid != edge.uid:
            extra = _legacy_mismatch_extra(session, edge)
            extra["current_edge_uid"] = edge.uid
            raise SessionError(
                409,
                "STALE_EDGE_UID",
                f"提交的 edge_uid={payload.edge_uid} 不是当前路段 {edge.uid}；"
                "请刷新会话并以当前 step.step_uid 为准提交。",
                extra=extra,
            )
        if payload.segment_id and payload.segment_id != edge.segment_id:
            extra = _legacy_mismatch_extra(session, edge)
            extra["current_segment_id"] = edge.segment_id
            raise SessionError(
                409,
                "STALE_SEGMENT_ID",
                f"提交的 segment_id={payload.segment_id} 不是当前路段 "
                f"{edge.segment_id}；请刷新会话并以当前 step.step_uid 为准提交。",
                extra=extra,
            )

        elevator_id = edge.elevator_id
        if elevator_id is None:
            raise SessionError(
                409,
                "NOT_AN_ELEVATOR_SEGMENT",
                "当前下一步是普通通道，不是准备搭乘电梯，不能报告电梯停运。",
                extra={"current_edge_uid": edge.uid},
            )

        if payload.elevator_id and payload.elevator_id != elevator_id:
            raise SessionError(
                409,
                "OUTAGE_ELEVATOR_MISMATCH",
                f"当前准备搭乘的是 {elevator_id} 号梯，不是 {payload.elevator_id} 号梯。",
                extra={"current_elevator_id": elevator_id},
            )

        if session.reported_outage_elevator_id is not None:
            raise SessionError(
                409,
                "OUTAGE_ALREADY_REPORTED",
                f"本程已报告 {session.reported_outage_elevator_id} 号梯停运；"
                "一程至多一台梯停运，请按既有绕行路线继续。",
                extra={
                    "reported_outage_elevator_id": session.reported_outage_elevator_id
                },
            )

        if elevator_id in session.ridden_elevators:
            raise SessionError(
                409,
                "ELEVATOR_ALREADY_USED",
                f"{elevator_id} 号梯此前已成功乘坐，状态全程不变，不能再报告该梯停运。",
                extra={"ridden_elevator_ids": sorted(session.ridden_elevators)},
            )

        remaining = session.budget_minutes - session.elapsed_minutes
        fallback_minutes, fallback_edges = shortest_path(
            session.graph,
            session.current_point,
            session.destination,
            excluded_elevator_id=elevator_id,
        )

        if fallback_minutes is None or fallback_minutes > remaining:
            # This should be unreachable for a session created by the guaranteed planner.
            session.status = "failed"
            session.history.append(
                {
                    "type": "outage_without_guaranteed_fallback",
                    "elevator_id": elevator_id,
                    "at_point": session.current_point,
                    "remaining_minutes": remaining,
                    "fallback_minutes": fallback_minutes,
                }
            )
            raise SessionError(
                409,
                "NO_TIME_FOR_FALLBACK",
                f"{elevator_id} 号梯停运后，从当前位置用剩余 {remaining} 分钟"
                + (
                    "找不到绕行路线。"
                    if fallback_minutes is None
                    else f"最短绕行仍需 {fallback_minutes} 分钟。"
                ),
                extra={
                    "remaining_minutes": remaining,
                    "fallback_minutes": fallback_minutes,
                },
            )

        session.reported_outage_elevator_id = elevator_id
        session.route_kind = f"fallback_without_elevator_{elevator_id}"
        session.edge_uids = [item.uid for item in fallback_edges]
        # Position, elapsed time and step number are unchanged; only the step
        # occurrence changes, so the pre-outage identifier stops working.
        mint_step_occurrence(session, reason="outage_rerouted")
        session.history.append(
            {
                "type": "elevator_outage_reported",
                "elevator_id": elevator_id,
                "at_point": session.current_point,
                "edge_uid": edge.uid,
                "elevator_minutes_not_deducted": edge.minutes,
                "elapsed_minutes": session.elapsed_minutes,
                "remaining_minutes": remaining,
                "fallback_minutes": fallback_minutes,
                "fallback_edge_uids": [item.uid for item in fallback_edges],
            }
        )

        return guidance_response(
            session,
            f"已记录 {elevator_id} 号梯停运。您留在 {session.current_point}，"
            f"乘梯 {edge.minutes} 分钟未扣除，剩余 {remaining} 分钟；"
            f"已切换为避开 {elevator_id} 号梯全部路段、用时 {fallback_minutes} 分钟的绕行路线。",
        )
