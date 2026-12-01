"""隔离记录领域服务：除转入/撤回外，补齐处置后的放行与延期流转。"""

from __future__ import annotations

from app.services import release_flow
from app.services.base import BaseModuleService
from app.store import store


class QuarantineService(BaseModuleService):
    MODULE = "quarantine"
    ENTITY = "隔离记录"
    OPERATION_TERM = "转入隔离"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "拒绝原因",
        "报文编号",
        "处置时限",
        "登记编号",
        "负责人",
        "生效版本",
        "附注",
        "更正正文",
        "放行单号",
        "投递编号",
        "当前去向",
        "拒绝说明",
        "接单责任",
        "延期冲突",
    ]
    REQUIRED_FIELDS = ["拒绝原因", "报文编号", "处置时限"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "待处置", "已延期", "已放行", "已撤回"]
    ACTION_RULES = {
        "转入隔离": "待处置",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "登记放行": "待处置",
        "人工放行": "待处置",
        "自动延期": "已延期",
        "续办放行": "已放行",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id, action, values=None):
        values = values or {}
        if action in ("登记放行", "人工放行", "放行"):
            code, payload = release_flow.release(entry_id, values)
            payload["ok"] = payload["ok"] and code < 400
            return payload.get("隔离"), payload["message"]
        if action in ("自动延期", "延期"):
            code, payload = release_flow.extend(
                entry_id,
                new_deadline=values.get("处置时限"),
                queue_faults=int(values.get("入队中断") or 0),
            )
            payload["ok"] = payload["ok"] and code < 400
            return payload.get("隔离"), payload["message"]
        if action in ("续办放行", "恢复投递"):
            order_id = int(values.get("放行单号") or 0)
            code, payload = release_flow.accept(order_id)
            payload["ok"] = payload["ok"] and code < 400
            return payload.get("隔离") or store.find(self.MODULE, entry_id), payload["message"]
        return super().run_action(entry_id, action)

    def todo(self, entry_id):
        entry = store.find(self.MODULE, entry_id)
        return release_flow.todo(entry) if entry else None

    def trace(self, entry_id):
        return release_flow.trace(entry_id)
