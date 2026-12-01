"""Durable handoff queue. Each acquisition and acknowledgement is a single transaction.

Besides ordinary deliveries the queue arbitrates which quarantine flow (延期或放行) owns a
message. A claim row is inserted in the same transaction as the delivery, so one message can
never obtain two new deliveries from two flows.
"""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/dispatch", tags=["投递"])

FLOW_DISPATCH = "投递"
FLOW_RELEASE = "放行"
FLOW_EXTENSION = "延期"


class Delivery(BaseModel):
    reference: str = Field(min_length=1, max_length=100, pattern=r"\S")
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    # 指定隔离放行单时，本次受理核销该单；入队失败可用同一张放行单续办。
    release_id: int | None = Field(default=None, ge=1)


class Lease(BaseModel):
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")


class Receipt(BaseModel):
    token: str = Field(min_length=1, max_length=100)


class Faults(BaseModel):
    """演练用：预置若干次入队中断，验证失败留痕与续办。"""

    enqueue_failures: int = Field(default=0, ge=0, le=100)


class EnqueueInterrupted(Exception):
    """投递队列暂时不可用；本次入队没有留下任何投递或占用。"""


@contextmanager
def database():
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS deliveries (id INTEGER PRIMARY KEY, reference TEXT UNIQUE NOT NULL, message TEXT NOT NULL, worker TEXT, token TEXT, expires REAL, done INTEGER NOT NULL DEFAULT 0, origin TEXT NOT NULL DEFAULT '投递', holder TEXT)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS flow_claims (reference TEXT PRIMARY KEY, origin TEXT NOT NULL, holder TEXT, created REAL NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS queue_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def public(row):
    state = (
        "已完成"
        if row["done"]
        else "执行中"
        if (row["expires"] or 0) > time.time()
        else "待领取"
    )
    return dict(
        id=row["id"],
        reference=row["reference"],
        message=row["message"],
        state=state,
        worker=row["worker"],
        origin=row["origin"],
    )


def _consume_fault(conn) -> bool:
    row = conn.execute(
        "SELECT value FROM queue_meta WHERE key='enqueue_failures'"
    ).fetchone()
    armed = int(row[0]) if row else 0
    if armed <= 0:
        return False
    conn.execute(
        "UPDATE queue_meta SET value=? WHERE key='enqueue_failures'", (str(armed - 1),)
    )
    return True


def _existing(conn, reference):
    return conn.execute(
        "SELECT * FROM deliveries WHERE reference=?", (reference,)
    ).fetchone()


def admit(reference: str, message: str, origin: str, holder=None) -> dict:
    """尝试占用报文并生成投递；同一事务内判定归属，失败不留任何残留。"""
    with database() as conn:
        delivery = _existing(conn, reference)
        claim = conn.execute(
            "SELECT * FROM flow_claims WHERE reference=?", (reference,)
        ).fetchone()
        owner = claim["origin"] if claim else (delivery["origin"] if delivery else None)
        if owner and owner != origin:
            return dict(
                ok=False,
                interrupted=False,
                conflict=True,
                reason=f"该报文已由{owner}流程受理，不能重复获得新投递",
                origin=owner,
            )
        if delivery is not None:
            if delivery["message"] != message:
                return dict(
                    ok=False,
                    interrupted=False,
                    conflict=True,
                    reason="该报文编号已用于另一条投递",
                    origin=delivery["origin"],
                )
            return dict(ok=True, interrupted=False, conflict=False, job=public(delivery), reused=True)
        if _consume_fault(conn):
            return dict(
                ok=False,
                interrupted=True,
                conflict=False,
                reason="入队中断：投递队列暂时不可用，可用同一张放行单续办",
            )
        conn.execute(
            "INSERT INTO flow_claims(reference, origin, holder, created) VALUES (?,?,?,?)",
            (reference, origin, str(holder) if holder is not None else None, time.time()),
        )
        conn.execute(
            "INSERT INTO deliveries(reference, message, origin, holder) VALUES (?,?,?,?)",
            (reference, message, origin, str(holder) if holder is not None else None),
        )
        row = _existing(conn, reference)
        return dict(ok=True, interrupted=False, conflict=False, job=public(row), reused=False)


def job(job_id: int):
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        return public(row) if row is not None else None


def probe(reference: str) -> dict:
    """只读查询报文当前归属；已有投递时返回原投递，供重复提交回放。"""
    with database() as conn:
        delivery = _existing(conn, reference)
        claim = conn.execute(
            "SELECT * FROM flow_claims WHERE reference=?", (reference,)
        ).fetchone()
    holder = claim["holder"] if claim else (delivery["holder"] if delivery else None)
    owner = claim["origin"] if claim else (delivery["origin"] if delivery else None)
    return dict(
        owner=owner,
        reused=delivery is not None,
        order_id=int(holder) if holder not in (None, "") else None,
        job=public(delivery) if delivery is not None else None,
    )


def arm_failures(count: int) -> int:
    with database() as conn:
        row = conn.execute(
            "SELECT value FROM queue_meta WHERE key='enqueue_failures'"
        ).fetchone()
        current = int(row[0]) if row else 0
        conn.execute(
            "INSERT INTO queue_meta(key,value) VALUES ('enqueue_failures',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(count),),
        )
        return current


def armed_failures() -> int:
    with database() as conn:
        row = conn.execute(
            "SELECT value FROM queue_meta WHERE key='enqueue_failures'"
        ).fetchone()
        return int(row[0]) if row else 0


@router.post("/jobs")
def enqueue(item: Delivery):
    if item.release_id is not None:
        from app.services import release_flow

        # 显式按放行单受理：仍先做隔离原因与当前正文的核对。
        quarantine = release_flow._quarantine_by_reference(item.reference.strip())
        if quarantine is None:
            raise HTTPException(404, "找不到与该报文编号对应的隔离记录")
        code, payload = release_flow.release(
            quarantine["id"],
            {
                "拒绝原因": quarantine.get("拒绝原因"),
                "放行正文": item.message.strip(),
                "放行单号": item.release_id,
            },
        )
        target = payload.get("投递")
        if code >= 400:
            raise HTTPException(code, payload.get("message"))
        if payload.get("放行单", {}).get("id") != item.release_id:
            code, payload = release_flow.accept(
                item.release_id, new_body=item.message.strip()
            )
            target = payload.get("投递")
            if code >= 400:
                raise HTTPException(code, payload.get("message"))
        return target or payload["放行单"]
    result = admit(item.reference, item.message, FLOW_DISPATCH)
    if result["conflict"]:
        raise HTTPException(409, "该业务编号已用于另一条消息")
    if result["interrupted"]:
        raise HTTPException(503, result["reason"])
    return result["job"]


@router.get("/jobs")
def jobs(reference: str | None = None):
    with database() as conn:
        if reference:
            rows = conn.execute(
                "SELECT * FROM deliveries WHERE reference=? ORDER BY id DESC", (reference,)
            )
        else:
            rows = conn.execute("SELECT * FROM deliveries ORDER BY id DESC LIMIT 100")
        return [public(row) for row in rows]


@router.post("/claim")
def claim(item: Lease):
    with database() as conn:
        now = time.time()
        row = conn.execute(
            "SELECT id FROM deliveries WHERE done=0 AND COALESCE(expires,0)<=? ORDER BY id LIMIT 1",
            (now,),
        ).fetchone()
        if row is None:
            raise HTTPException(409, "暂时没有可领取的投递")
        token = uuid4().hex
        conn.execute(
            "UPDATE deliveries SET worker=?,token=?,expires=? WHERE id=?",
            (item.worker, token, now + 60, row["id"]),
        )
        return dict(id=row["id"], token=token, expires=now + 60)


@router.post("/jobs/{job_id}/ack")
def acknowledge(job_id: int, receipt: Receipt):
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        if row["token"] != receipt.token or (
            not row["done"] and row["expires"] <= time.time()
        ):
            raise HTTPException(409, "租约已失效，重新领取后确认")
        conn.execute("UPDATE deliveries SET done=1 WHERE id=?", (job_id,))
        return dict(id=job_id, state="已完成")


@router.post("/faults")
def faults(item: Faults):
    """演练开关：下一次入队按预置次数中断，便于验证续办路径。"""
    previous = arm_failures(item.enqueue_failures)
    return dict(ok=True, armed=item.enqueue_failures, previous=previous)


@router.get("/faults")
def fault_state():
    return dict(armed=armed_failures())
