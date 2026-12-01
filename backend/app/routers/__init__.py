"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import quarantine_flow, resource

# 固定路径的流转路由先注册，通用 /api/{module} 资源路由最后兜底。
ROUTERS = [quarantine_flow.router, quarantine_flow.release_router, resource]


def _router_of(item):
    return getattr(item, "router", item)
