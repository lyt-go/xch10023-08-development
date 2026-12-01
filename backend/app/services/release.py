"""隔离放行单领域服务：登记、动作路由与受理结果查询。"""

from __future__ import annotations

from app.services import release_flow
from app.services.base import BaseModuleService
from app.store import store


class ReleaseService(BaseModuleService):
    MODULE = "release"
    ENTITY = "隔离放行单"
    OPERATION_TERM = "受理放行"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "隔离编号",
        "报文编号",
        "拒绝原因",
        "放行正文",
        "放行人",
        "投递编号",
        "登记编号",
        "附注",
        "拒绝说明",
        "受理时刻",
    ]
    REQUIRED_FIELDS = ["隔离编号", "报文编号", "拒绝原因", "放行正文"]
    STATUS_ORDER = ["待受理", "已核销", "已退回"]
    ACTION_RULES = {
        "受理放行": "已核销",
        "恢复投递": "已核销",
        "提交确认": "待受理",
        "撤回记录": "已退回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values):
        """同一隔离编号只保留一张活动放行单：重复登记回放原单。"""
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        reference = str(values.get("隔离编号")).strip()
        rows = store.rows(self.MODULE)
        existing = next(
            (
                row for row in rows
                if str(row.get("隔离编号")) == reference
                and row.get("status") in ("待受理", "已核销")
            ),
            None,
        )
        if existing is not None:
            return existing, []
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["隔离编号"] = reference
        entry["拒绝说明"] = ""
        entry["投递编号"] = None
        entry["受理时刻"] = None
        entry["status"] = "待受理"
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    def run_action(self, entry_id, action):
        if action in ("受理放行", "恢复投递", "提交确认", "继续放行"):
            code, payload = release_flow.accept(entry_id)
            payload["ok"] = payload["ok"] and code < 400
            return payload.get("放行单"), payload["message"]
        return super().run_action(entry_id, action)

    def get_entry(self, entry_id):
        return store.find(self.MODULE, entry_id)


EARLY_ACTIONS = ("受理放行", "恢复投递", "提交确认", "继续放行")
