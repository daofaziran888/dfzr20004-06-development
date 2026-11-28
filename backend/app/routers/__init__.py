"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import resource, pipeline_routes, weighing_routes

ROUTERS = [weighing_routes, resource, pipeline_routes]
