"""隔离放行流转：登记放行单 → 投递受理核销 → 入队失败续办。

跨模块的写入（隔离记录 + 放行单）在一个 store 事务内完成；投递归属由队列自身的
`flow_claims` 表在同一事务内判定，因此延期与放行不会给同一报文各发一条新投递。
"""

from __future__ import annotations

from datetime import datetime
import os

from app import dispatch_feature
from app.store import store

RELEASE = "release"
QUARANTINE = "quarantine"

ORDER_HOLDING = "待受理"
ORDER_DONE = "已核销"
ORDER_RETURNED = "已退回"

Q_PENDING = "待处置"
Q_EXTENDED = "已延期"
Q_RELEASED = "已放行"
Q_CLOSED = "已确认"
Q_WITHDRAWN = "已撤回"


def _now() -> datetime:
    """当前时刻；设置 WORKBENCH_NOW 可固定时点做时限演练。"""
    pinned = os.environ.get("WORKBENCH_NOW")
    return datetime.fromisoformat(pinned) if pinned else datetime.now()


def _parse(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None


def _fmt(value) -> str | None:
    return value.isoformat(sep=" ", timespec="seconds") if value else None


def _same(left, right) -> bool:
    return str(left or "").strip() == str(right or "").strip()


def _quarantine(quarantine_id: int):
    return store.find(QUARANTINE, quarantine_id)


def _quarantine_by_reference(reference: str):
    return next(
        (row for row in store.rows(QUARANTINE) if str(row.get("报文编号")) == str(reference)),
        None,
    )


def _orders_for(reference: str):
    return [row for row in store.rows(RELEASE) if str(row.get("隔离编号")) == str(reference)]


def _open_order(reference: str):
    return next(
        (row for row in _orders_for(reference) if row.get("status") in (ORDER_HOLDING, ORDER_DONE)),
        None,
    )


def current_body(quarantine) -> str | None:
    """隔离记录上寄存的、已经更正的当前正文。"""
    corrections = quarantine.get("更正正文") or {}
    return corrections.get(str(quarantine.get("id")))


def _effective_deadline(quarantine) -> datetime | None:
    return _parse(quarantine.get("处置时限"))


def _expired(quarantine) -> bool:
    deadline = _effective_deadline(quarantine)
    return deadline is not None and _now() >= deadline


def _keep_pending(quarantine, *, abnormal=True) -> None:
    """人工放行不成立时只保留待处置，不给出任何新的处理资格。"""
    quarantine["status"] = Q_PENDING
    quarantine["pending"] = True
    quarantine["abnormal"] = abnormal
    quarantine["放行单号"] = quarantine.get("放行单号") or ""


def _delivery(order):
    if not order.get("投递编号"):
        return None
    try:
        return dispatch_feature.job(int(str(order.get("投递编号")))
                                    )
    except (TypeError, ValueError):
        return None


def _record_destination(quarantine, order=None) -> None:
    """把当前去向写回隔离记录，按隔离记录查询即可看到投递状态。"""
    if order is not None and order.get("投递编号"):
        quarantine["放行单号"] = str(order["id"])
        quarantine["投递编号"] = str(order["投递编号"])
        job = _delivery(order)
        quarantine["当前去向"] = (
            f"放行投递 #{order['投递编号']}（{job['state']}）" if job
            else f"放行投递 #{order['投递编号']}（已失效）"
        )
    elif quarantine.get("延期投递编号"):
        job = None
        try:
            job = dispatch_feature.job(int(str(quarantine["延期投递编号"])))
        except (TypeError, ValueError):
            job = None
        quarantine["当前去向"] = (
            f"延期投递 #{quarantine['延期投递编号']}（{job['state']}）" if job
            else f"延期投递 #{quarantine['延期投递编号']}（已失效）"
        )


def _fail(code: int, message: str, **extra) -> tuple[int, dict]:
    return code, dict(ok=False, message=message, **extra)


# ---------------------------------------------------------------- 人工放行


def release(quarantine_id: int, values: dict, *, queue_faults: int = 0) -> tuple[int, dict]:
    """人工放行：先核对隔离原因与当前正文，再登记放行单并交投递受理。"""
    with store.edit_many(QUARANTINE, RELEASE):
        quarantine = store.find(QUARANTINE, quarantine_id)
        if quarantine is None:
            return _fail(404, f"隔离记录 {quarantine_id} 不存在或已归档")
        if quarantine.get("status") in (Q_CLOSED, Q_WITHDRAWN):
            return _fail(409, "隔离记录已终结，不能再开新的放行单", **{"隔离": quarantine})

        code, message = _gate(quarantine, values)
        if code:
            _keep_pending(quarantine)
            return _fail(code, message, **{"隔离": quarantine})

        reference = str(quarantine.get("报文编号"))
        order = _open_order(reference)
        if order is not None and order.get("status") == ORDER_DONE:
            # 已受理过的同一隔离编号：查到的就是原受理结果，不再生成新投递。
            job = _delivery(order)
            if job is not None:
                _record_destination(quarantine, order)
                return 200, dict(
                    ok=True, message="同一隔离编号已受理，返回原受理结果",
                    **{"放行单": order, "投递": job, "隔离": quarantine},
                )
        if order is None:
            rows = store.rows(RELEASE)
            order = {
                "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
                "隔离编号": reference,
                "报文编号": values.get("报文编号") or reference,
                "拒绝原因": quarantine.get("拒绝原因"),
                "放行正文": values.get("放行正文"),
                "放行人": values.get("放行人") or quarantine.get("负责人"),
                "登记编号": values.get("登记编号"),
                "附注": values.get("附注"),
                "投递编号": None,
                "拒绝说明": "",
                "首次拒绝说明": "",
                "入队失败次数": 0,
                "受理时刻": None,
                "status": ORDER_HOLDING,
                "pending": True,
                "abnormal": False,
            }
            rows.append(order)
        quarantine["status"] = Q_PENDING
        quarantine["pending"] = True
        quarantine["abnormal"] = False
        quarantine["放行单号"] = str(order["id"])
        quarantine["放行人"] = order.get("放行人")
        quarantine.pop("延期冲突", None)
        order_id = order["id"]

    code, payload = intake(
        order_id, store.find(RELEASE, order_id)["报文编号"],
        store.find(RELEASE, order_id)["放行正文"], queue_faults=queue_faults,
    )
    payload.setdefault("放行单", store.find(RELEASE, order_id))
    payload.setdefault("隔离", store.find(QUARANTINE, quarantine_id))
    return code, payload


def _gate(quarantine, values) -> tuple[int, str]:
    if not _same(values.get("拒绝原因"), quarantine.get("拒绝原因")):
        return 422, "拒绝原因与隔离记录不一致，保留待处置"
    body = current_body(quarantine)
    if not body:
        return 422, "缺少已经更正的当前正文，保留待处置"
    if not _same(values.get("放行正文"), body):
        return 422, "放行正文与当前正文不一致，保留待处置"
    return 0, ""


# ---------------------------------------------------------------- 投递受理


def intake(order_id: int, reference: str, message: str, *, queue_faults: int = 0) -> tuple[int, dict]:
    """投递受理按放行单核销：同一张单重复提交只对应一条活动投递。"""
    order = store.find(RELEASE, order_id)
    if order is None:
        return _fail(404, f"隔离放行单 {order_id} 不存在或已归档")
    if not str(message or "").strip():
        return _fail(422, "缺少放行正文，无法交还投递", **{"放行单": order})

    quarantine = _quarantine_by_reference(order.get("隔离编号"))
    probe = dispatch_feature.probe(reference)
    if probe["owner"] == dispatch_feature.FLOW_EXTENSION:
        return _reject(
            order, quarantine,
            "该报文已由延期流程受理，人工放行不能重复获得新投递",
        )
    if probe["reused"] and probe["order_id"] == int(order_id):
        with store.edit_many(RELEASE, QUARANTINE):
            order = store.find(RELEASE, order_id)
            _mark_done(order, probe["job"])
            quarantine = _quarantine_by_reference(order.get("隔离编号"))
            if quarantine is not None:
                quarantine["status"] = Q_RELEASED
                quarantine["pending"] = False
                _record_destination(quarantine, order)
        return 200, dict(
            ok=True, message="同一隔离编号已受理，返回原受理结果",
            **{"放行单": order, "投递": probe["job"],
               **({"隔离": quarantine} if quarantine else {})},
        )
    if probe["reused"] and probe["owner"] == dispatch_feature.FLOW_RELEASE \
            and probe["order_id"] != int(order_id):
        return _reject(
            order, quarantine,
            "该报文已由另一张放行单受理，不能重复入队",
        )

    if queue_faults:
        dispatch_feature.arm_failures(queue_faults)
    admitted = dispatch_feature.admit(
        reference, message, dispatch_feature.FLOW_RELEASE, order_id
    )
    if admitted["interrupted"]:
        with store.edit_many(RELEASE, QUARANTINE):
            order = store.find(RELEASE, order_id)
            order["入队失败次数"] = int(order.get("入队失败次数") or 0) + 1
            order["拒绝说明"] = order.get("拒绝说明") or admitted["reason"]
            order["首次拒绝说明"] = order.get("首次拒绝说明") or admitted["reason"]
            order["status"] = ORDER_HOLDING
            order["pending"] = True
            quarantine = _quarantine_by_reference(order.get("隔离编号"))
            if quarantine is not None:
                _keep_pending(quarantine)
                quarantine["拒绝说明"] = order["拒绝说明"]
        return 503, dict(
            ok=False, message=admitted["reason"],
            **{"放行单": order,
               "投递": None,
               **({"隔离": quarantine} if quarantine else {})},
        )
    if admitted["conflict"]:
        return _reject(order, quarantine, admitted["reason"])

    with store.edit_many(RELEASE, QUARANTINE):
        order = store.find(RELEASE, order_id)
        _mark_done(order, admitted["job"])
        quarantine = _quarantine_by_reference(order.get("隔离编号"))
        if quarantine is not None:
            quarantine["status"] = Q_RELEASED
            quarantine["pending"] = False
            quarantine["abnormal"] = False
            _record_destination(quarantine, order)
    return 200, dict(
        ok=True, message="放行单已核销，投递已受理",
        **{"放行单": order, "投递": admitted["job"],
           **({"隔离": quarantine} if quarantine else {})},
    )


def _mark_done(order, job) -> None:
    order["status"] = ORDER_DONE
    order["pending"] = False
    order["abnormal"] = False
    order["投递编号"] = str(job["id"])
    order["受理时刻"] = _fmt(_now())
    # 原拒绝说明保留在案，续办成功后也不抹掉。
    order["最近受理结果"] = "已受理"


def _reject(order, quarantine, message: str) -> tuple[int, dict]:
    """入队或归属冲突都只记拒绝说明，放行单仍待受理，值班人可稍后继续。"""
    with store.edit_many(RELEASE, QUARANTINE):
        order = store.find(RELEASE, order["id"])
        order["status"] = ORDER_HOLDING
        order["pending"] = True
        order["abnormal"] = True
        order["拒绝说明"] = message
        order["首次拒绝说明"] = order.get("首次拒绝说明") or message
        quarantine = _quarantine_by_reference(order.get("隔离编号"))
        if quarantine is not None:
            _keep_pending(quarantine)
            quarantine["拒绝说明"] = message
    return 409, dict(
        ok=False, message=message,
        **{"放行单": order, "投递": None,
           **({"隔离": quarantine} if quarantine else {})},
    )


def accept(order_id: int, *, queue_faults: int = 0,
           new_body: str | None = None) -> tuple[int, dict]:
    """值班人用同一张放行单续办；已核销的重复提交回放原受理结果。

    new_body 只允许等于隔离记录上已经更正的当前正文；正文变了必须重新走人工放行。
    """
    order = store.find(RELEASE, order_id)
    if order is None:
        return _fail(404, f"隔离放行单 {order_id} 不存在或已归档")
    if order.get("status") == ORDER_RETURNED:
        return _fail(409, "放行单已退回，不能续办", **{"放行单": order})
    if order.get("status") == ORDER_DONE:
        # 已核销的单不再入队，按当前投递回放受理结果。
        job = _delivery(order)
        quarantine = _quarantine_by_reference(order.get("隔离编号"))
        message = "同一隔离编号已受理，返回原受理结果" if job else "投递已失效，按原放行结果回放"
        return 200, dict(
            ok=True, message=message,
            **{"放行单": order, "投递": job,
               **({"隔离": quarantine} if quarantine else {})},
        )
    quarantine = _quarantine_by_reference(order.get("隔离编号"))
    body = current_body(quarantine) if quarantine else None
    if new_body is not None and not _same(new_body, body):
        with store.edit_many(RELEASE, QUARANTINE):
            order = store.find(RELEASE, order_id)
            return _reject(order, quarantine, "放行正文与当前正文不一致，需重新人工放行")
    return intake(order_id, order.get("报文编号"), order.get("放行正文"),
                  queue_faults=queue_faults)

# ---------------------------------------------------------------- 自动延期


def extend(quarantine_id: int, *, new_deadline: str | None = None,
           queue_faults: int = 0) -> tuple[int, dict]:
    """自动延期：时限到达后接单；若同一报文已有放行投递则拒绝，不发放第二条。"""
    with store.edit_many(QUARANTINE):
        quarantine = store.find(QUARANTINE, quarantine_id)
        if quarantine is None:
            return _fail(404, f"隔离记录 {quarantine_id} 不存在或已归档")
        if quarantine.get("status") in (Q_CLOSED, Q_WITHDRAWN):
            return _fail(409, "隔离记录已终结，不能再延期", **{"隔离": quarantine})
        if not _expired(quarantine):
            return _fail(409, "处置时限尚未到达，无需延期", **{"隔离": quarantine})

        reference = str(quarantine.get("报文编号"))
        order = _open_order(reference)
        if order is not None:
            quarantine["延期冲突"] = "人工放行已交投递受理，延期请求被拒"
            quarantine["最近处理时刻"] = _fmt(_now())
            if quarantine.get("status") not in (Q_RELEASED, Q_EXTENDED):
                quarantine["status"] = Q_EXTENDED
            return _fail(
                409,
                "人工放行与自动延期冲突：同一报文不能获得两次新投递，延期请求被拒",
                **{"隔离": quarantine, "放行单": order},
            )

        probe = dispatch_feature.probe(reference)
        if probe["owner"] == dispatch_feature.FLOW_RELEASE and probe["job"]:
            quarantine["延期冲突"] = "该报文已由放行流程受理"
            return _fail(409, "该报文已由放行流程受理，延期不能重复获得新投递",
                         **{"隔离": quarantine})

        if queue_faults:
            dispatch_feature.arm_failures(queue_faults)
        admitted = dispatch_feature.admit(
            reference, current_body(quarantine) or reference,
            dispatch_feature.FLOW_EXTENSION,
        )
        if admitted["interrupted"]:
            quarantine["拒绝说明"] = admitted["reason"]
            quarantine["最近处理时刻"] = _fmt(_now())
            return _fail(503, admitted["reason"], **{"隔离": quarantine})
        if admitted["conflict"]:
            quarantine["延期冲突"] = admitted["reason"]
            return _fail(409, admitted["reason"], **{"隔离": quarantine})

        now = _now()
        quarantine["status"] = Q_EXTENDED
        quarantine["pending"] = True
        quarantine["abnormal"] = True
        quarantine["最近处理时刻"] = _fmt(now)
        quarantine["接单责任"] = "自动延期"
        quarantine["原处置时限"] = quarantine.get("处置时限")
        if new_deadline:
            quarantine["处置时限"] = new_deadline
        quarantine["延期投递编号"] = str(admitted["job"]["id"])
        # 延期后要等本次处理完成才重新具备处置资格。
        quarantine["可处置起点"] = quarantine["最近处理时刻"]
        _record_destination(quarantine)
        return 200, dict(
            ok=True, message="延期已登记，延期后的处理资格重新计算",
            **{"隔离": quarantine, "投递": admitted["job"]},
        )


# ---------------------------------------------------------------- 查询与待办


def todo(quarantine) -> dict:
    """待办口径：延期后的处理资格与已经接单的责任分开返回。"""
    reference = str(quarantine.get("报文编号"))
    order = _open_order(reference)
    job = _delivery(order) if order else None
    extension_job = None
    if quarantine.get("延期投递编号"):
        try:
            extension_job = dispatch_feature.job(int(str(quarantine["延期投递编号"])))
        except (TypeError, ValueError):
            extension_job = None

    deadline = _effective_deadline(quarantine)
    eligible_from = _parse(quarantine.get("可处置起点")) or deadline
    extended = quarantine.get("status") == Q_EXTENDED
    released = quarantine.get("status") == Q_RELEASED
    closed = quarantine.get("status") in (Q_CLOSED, Q_WITHDRAWN)

    assignee = None
    claimed = False
    if released:
        # 放行单已核销：责任在投递受理与执行节点，不再具备人工处置资格。
        claimed = True
        assignee = (job or {}).get("worker") or quarantine.get("放行人") or "投递受理"
    elif closed:
        claimed = True
        assignee = quarantine.get("接单责任") or None
    elif extended:
        if extension_job is not None and extension_job["state"] != "已完成":
            claimed = True
            assignee = extension_job["worker"] or "自动延期（未完成）"
        elif extension_job is not None:
            # 延期处理已完成，按可处置起点重新具备资格。
            claimed = False
        elif quarantine.get("接单责任"):
            claimed = True
            assignee = quarantine.get("接单责任")
    elif quarantine.get("接单责任"):
        claimed = True
        assignee = quarantine.get("接单责任")

    if released:
        state = "已放行待投递"
        eligible = False
    elif closed:
        state = "已终结"
        eligible = False
    elif claimed:
        state = "已接单"
        eligible = False
    elif extended:
        state = "延期后待处置"
        eligible = bool(eligible_from) and _now() >= eligible_from
    elif deadline is not None and _now() < deadline:
        state = "未到时限"
        eligible = False
    else:
        state = "待处置"
        eligible = True

    return dict(
        隔离编号=reference,
        隔离记录=quarantine.get("id"),
        状态=state,
        处理资格=eligible,
        处理资格自=_fmt(eligible_from) if (extended and not claimed) else None,
        已接单的责任=claimed,
        接单人=assignee,
        延期=extended,
        延期投递编号=quarantine.get("延期投递编号") or None,
        放行单号=quarantine.get("放行单号") or None,
        当前去向=quarantine.get("当前去向") or "尚未恢复投递",
        拒绝原因=quarantine.get("拒绝原因"),
        拒绝说明=quarantine.get("拒绝说明") or "",
    )


def trace(quarantine_id: int) -> dict | None:
    """按隔离编号回查：当前去向、放行单、投递与原拒绝原因都在同一份记录里。"""
    quarantine = _quarantine(quarantine_id)
    if quarantine is None:
        return None
    order = _open_order(str(quarantine.get("报文编号")))
    job = _delivery(order) if order else None
    if job is None and quarantine.get("延期投递编号"):
        try:
            job = dispatch_feature.job(int(str(quarantine["延期投递编号"])))
        except (TypeError, ValueError):
            job = None
    return dict(
        隔离记录=quarantine,
        待办=todo(quarantine),
        放行单=order,
        投递=job,
        原拒绝原因=quarantine.get("拒绝原因"),
        拒绝说明=(order or {}).get("拒绝说明") or quarantine.get("拒绝说明") or "",
        当前去向=quarantine.get("当前去向") or "尚未恢复投递",
    )


def trace_by_reference(reference: str) -> dict | None:
    quarantine = _quarantine_by_reference(reference)
    return trace(quarantine["id"]) if quarantine is not None else None


def pending_orders() -> list[dict]:
    return [row for row in store.rows(RELEASE) if row.get("status") == ORDER_HOLDING]
