"""隔离放行流转的契约测试：核验、唯一活动投递、冲突、续办与回查。"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import dispatch_feature as dispatch
from app.services import release_flow


class QuarantineFlowTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "WORKBENCH_DB": str(Path(temp) / "workbench.db"),
                    "DISPATCH_DB": str(Path(temp) / "deliveries.db"),
                    "WORKBENCH_NOW": "2026-12-01T10:00:00",
                },
            )
        )
        self.i8 = release_flow._quarantine(8)

    def release(self, body="I8 更正后的正文：补齐校验码并重排字段", *, faults=0):
        return release_flow.release(
            8, {"拒绝原因": self.i8["拒绝原因"], "放行正文": body, "放行人": "值班甲"},
            queue_faults=faults,
        )

    def test_gate_checks_reason_and_current_body(self):
        code, result = release_flow.release(
            8, {"拒绝原因": "别的原因", "放行正文": self.i8["更正正文"]["8"]}
        )
        self.assertEqual(code, 422)
        self.assertEqual(result["隔离"]["status"], "待处置")
        self.assertTrue(result["隔离"]["pending"])
        self.assertIsNone(release_flow._open_order("I8"))

        code, result = release_flow.release(
            8, {"拒绝原因": self.i8["拒绝原因"], "放行正文": "过期的旧正文"}
        )
        self.assertEqual(code, 422)
        self.assertEqual(result["隔离"]["status"], "待处置")
        self.assertIsNone(release_flow._open_order("I8"))
        self.assertEqual(dispatch.jobs(reference="I8"), [])

    def test_release_is_idempotent_with_one_active_delivery(self):
        code, first = self.release()
        self.assertEqual(code, 200)
        self.assertEqual(first["放行单"]["status"], "已核销")
        order_id = first["放行单"]["id"]

        code, again = self.release()
        self.assertEqual(code, 200)
        self.assertEqual(again["投递"]["id"], first["投递"]["id"])

        code, accepted = release_flow.accept(order_id)
        self.assertEqual(code, 200)
        self.assertEqual(accepted["投递"]["id"], first["投递"]["id"])
        self.assertEqual(len(dispatch.jobs(reference="I8")), 1)

    def test_interrupted_intake_continues_with_same_order(self):
        code, first = self.release(faults=1)
        self.assertEqual(code, 503)
        order_id = first["放行单"]["id"]
        self.assertEqual(first["放行单"]["status"], "待受理")
        self.assertIn("入队中断", first["放行单"]["拒绝说明"])
        self.assertEqual(dispatch.jobs(reference="I8"), [])

        code, retry = release_flow.accept(order_id, queue_faults=1)
        self.assertEqual(code, 503)
        self.assertEqual(retry["放行单"]["入队失败次数"], 2)
        self.assertEqual(retry["放行单"]["首次拒绝说明"], first["放行单"]["拒绝说明"])

        code, done = release_flow.accept(order_id)
        self.assertEqual(code, 200)
        self.assertEqual(done["放行单"]["status"], "已核销")
        self.assertEqual(done["放行单"]["首次拒绝说明"], first["放行单"]["拒绝说明"])
        self.assertEqual(len(dispatch.jobs(reference="I8")), 1)

    def test_i8_release_and_extension_conflict_then_trace(self):
        code, first = self.release(faults=1)
        self.assertEqual(code, 503)
        order_id = first["放行单"]["id"]

        code, blocked = release_flow.extend(8)
        self.assertEqual(code, 409)
        self.assertIn("延期请求被拒", blocked["message"])
        self.assertEqual(blocked["隔离"]["延期冲突"], "人工放行已交投递受理，延期请求被拒")
        self.assertEqual(dispatch.jobs(reference="I8"), [])

        code, done = release_flow.accept(order_id)
        self.assertEqual(code, 200)
        self.assertEqual(dispatch.jobs(reference="I8")[0]["origin"], "放行")

        trace = release_flow.trace(8)
        self.assertEqual(trace["原拒绝原因"], self.i8["拒绝原因"])
        self.assertIn("放行投递", trace["当前去向"])
        self.assertEqual(trace["放行单"]["status"], "已核销")
        self.assertEqual(trace["拒绝说明"], first["放行单"]["拒绝说明"])

        lease = dispatch.claim(dispatch.Lease(worker="node-09"))
        trace = release_flow.trace(8)
        self.assertEqual(trace["待办"]["状态"], "已放行待投递")
        self.assertEqual(trace["待办"]["接单人"], "node-09")
        self.assertFalse(trace["待办"]["处理资格"])

    def test_extension_claims_the_message_once(self):
        code, extended = release_flow.extend(8, new_deadline="2026-12-02T09:00:00")
        self.assertEqual(code, 200)
        self.assertEqual(extended["隔离"]["status"], "已延期")
        self.assertEqual(len(dispatch.jobs(reference="I8")), 1)
        self.assertEqual(dispatch.jobs(reference="I8")[0]["origin"], "延期")

        todo = release_flow.todo(extended["隔离"])
        self.assertEqual(todo["状态"], "已接单")
        self.assertTrue(todo["已接单的责任"])
        self.assertFalse(todo["处理资格"])

        code, blocked = self.release()
        self.assertEqual(code, 409)
        self.assertIn("延期流程", blocked["message"])
        self.assertEqual(len(dispatch.jobs(reference="I8")), 1)

        lease = dispatch.claim(dispatch.Lease(worker="node-09"))
        dispatch.acknowledge(lease["id"], dispatch.Receipt(token=lease["token"]))
        todo = release_flow.todo(release_flow._quarantine(8))
        self.assertEqual(todo["状态"], "延期后待处置")
        self.assertTrue(todo["处理资格"])
        self.assertIsNotNone(todo["处理资格自"])

    def test_todo_before_deadline_has_no_processing_right(self):
        with patch.dict(os.environ, {"WORKBENCH_NOW": "2026-11-30T08:00:00"}):
            code, result = release_flow.extend(8)
            self.assertEqual(code, 409)
            self.assertIn("尚未到达", result["message"])
            todo = release_flow.todo(release_flow._quarantine(8))
            self.assertEqual(todo["状态"], "未到时限")
            self.assertFalse(todo["处理资格"])
            self.assertFalse(todo["已接单的责任"])

    def test_dispatch_intake_carries_release_order(self):
        delivery = dispatch.Delivery(
            reference="I8", message=self.i8["更正正文"]["8"], release_id=8
        )
        # 直接按放行单受理需要先登记放行单。
        code, first = self.release()
        order_id = first["放行单"]["id"]
        with self.assertRaises(HTTPException) as error:
            dispatch.enqueue(delivery)
        self.assertEqual(error.exception.status_code, 200 if False else 409)
        self.assertEqual(len(dispatch.jobs(reference="I8")), 1)

        # 续办入口同样只认同一张放行单。
        again = dispatch.enqueue(
            dispatch.Delivery(reference="I8", message=self.i8["更正正文"]["8"],
                              release_id=order_id)
        )
        self.assertEqual(again["id"], first["投递"]["id"])
        self.assertEqual(len(dispatch.jobs(reference="I8")), 1)


if __name__ == "__main__":
    unittest.main()
