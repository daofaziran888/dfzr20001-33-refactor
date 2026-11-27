"""业务路由汇总：所有模块共用一套资源路由，流水线路由独立注册。"""
from __future__ import annotations

from app.routers import resource, pipeline_routes, shipment_routes

# shipment_routes 的静态路径需在 resource 的 /api/{module} 动态路径之前注册
ROUTERS = [shipment_routes, resource, pipeline_routes]
