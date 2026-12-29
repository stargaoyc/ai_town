"""系统级 API 路由

包含：
- /health 健康检查（服务状态、模块运行状态、World Tick ID）
- /api/v1/auth/login 登录接口（账号密码换取 JWT Token）
- /api/v1/modules 系统模块列表与运行状态
- /api/v1/duration/calculate 动态耗时计算
"""

import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from structlog import get_logger

from src.api.tools import _NAMESPACES as _TOOL_NAMESPACES
from src.auth import create_token
from src.auth.jwt_handler import _resolve_role
from src.auth.rbac import PrincipalWithRole
from src.auth.roles import ALL_ROLES, ROLE_ADMIN, ROLE_VIEWER
from src.config import settings
from src.runtime import (
    get_character_engine,
    get_duration_calculator,
    get_embedding_worker,
    get_llm,
    get_movement_system,
    get_onebot_adapter,
    get_partition_scheduler,
    get_rate_limiter,
    get_redis,
    get_registry,
    get_scene_loader,
    get_schedule_system,
    get_world_engine,
)
from src.schemas.api_out import AuthMeOut, DurationCalculateOut, LoginOut, ModulesListOut
from src.schemas.world import HealthOut
from src.security.rate_limit_dep import rate_limit

logger = get_logger(__name__)

router = APIRouter(tags=["system"])


@router.get("/health", response_model=HealthOut)
async def health() -> HealthOut:
    """健康检查：兼容单进程与 API-only / Worker 拆分部署模式。"""
    redis = get_redis()
    world_engine = get_world_engine()
    llm = get_llm()
    registry = get_registry()
    character_engine = get_character_engine()
    embedding_worker = get_embedding_worker()
    partition_scheduler = get_partition_scheduler()
    onebot_adapter = get_onebot_adapter()

    redis_alive = False
    world_tick = world_engine.tick_id if world_engine else 0
    current_world_time: dict[str, Any] | None = None

    if redis:
        try:
            await redis.ping()
            redis_alive = True
        except Exception:
            redis_alive = False

        if redis_alive:
            try:
                # API-only 模式下由独立 Worker 推进世界，直接从 Redis world:state 读取全局时钟
                ws_raw = await redis.hgetall("world:state")
                if ws_raw:
                    ws = {
                        (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): (
                            v.decode("utf-8") if isinstance(v, bytes | bytearray) else v
                        )
                        for k, v in ws_raw.items()
                    }
                    if not world_tick and ws.get("tick_id"):
                        try:
                            world_tick = int(str(ws["tick_id"]).strip().strip('"'))
                        except (TypeError, ValueError):
                            pass
                    current_world_time = {
                        "world_time": str(ws.get("world_time", "")).strip().strip('"'),
                        "weather": str(ws.get("weather", "sunny")).strip().strip('"') or "sunny",
                    }
            except Exception as exc:
                logger.debug("health_world_state_read_failed", error=str(exc))

    must_modules: dict[str, bool] = {
        "redis": redis_alive,
        "llm": llm is not None,
        "action_registry": registry is not None,
    }
    if settings.run_background_workers:
        must_modules["world_engine"] = world_engine is not None

    optional_modules = {
        "world_engine": world_engine is not None,
        "character_engine": character_engine is not None,
        "embedding_worker": embedding_worker is not None,
        "partition_scheduler": partition_scheduler is not None,
        "onebot_adapter": onebot_adapter._running if onebot_adapter else False,
    }

    degraded_reasons = [name for name, ok in must_modules.items() if not ok]
    if settings.run_background_workers and world_engine is not None and character_engine is None:
        degraded_reasons.append("character_engine")

    demo_guest_enabled = bool(
        settings.demo_guest_login_enabled and settings.environment.strip().lower() != "production"
    )

    return HealthOut(
        status="ok" if not degraded_reasons else "degraded",
        world_tick=world_tick,
        redis="connected" if redis_alive else "disconnected",
        must_modules=must_modules,
        optional_modules=optional_modules,
        current_world_time=current_world_time,
        degraded_reasons=degraded_reasons,
        demo_guest_enabled=demo_guest_enabled,
    )


def _parse_user_accounts(raw: str) -> dict[str, tuple[str, str | None]]:
    """解析 USER_ACCOUNTS（username:password[:role]，逗号分隔）。"""
    accounts: dict[str, tuple[str, str | None]] = {}
    for entry in (raw or "").split(","):
        item = entry.strip()
        if not item or ":" not in item:
            continue
        parts = item.split(":", 2)
        if len(parts) < 2:
            continue
        uname = parts[0].strip()
        pwd = parts[1].strip()
        role_raw = parts[2].strip().lower() if len(parts) == 3 and parts[2].strip() else None
        if not uname or not pwd:
            continue
        valid_role = role_raw if role_raw in ALL_ROLES else None
        accounts[uname] = (pwd, valid_role)
    return accounts


def _explicit_rbac_role(username: str) -> str | None:
    """若 RBAC_ROLES 显式映射了该用户，返回其合法角色，否则返回 None。"""
    for item in (settings.rbac_roles or "").split(","):
        entry = item.strip()
        if not entry or ":" not in entry:
            continue
        name, role = entry.split(":", 1)
        if name.strip() == username:
            cleaned = role.strip().lower()
            return cleaned if cleaned in ALL_ROLES else ROLE_VIEWER
    return None


@router.post(
    "/api/v1/auth/login", response_model=LoginOut, dependencies=[Depends(rate_limit("login", 5, 60, fail_closed=True))]
)
async def login(body: dict[str, Any]) -> dict[str, Any]:
    """登录接口 - 账号密码换取带 RBAC 角色的 JWT Token

    支持主管理员账号（ADMIN_USERNAME/ADMIN_PASSWORD）与扩展多角色账号（USER_ACCOUNTS），
    在同一部署下按角色区分居民陪伴视角（viewer）与导演运维控制台（operator/admin）。
    """
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    if not username or not password:
        raise HTTPException(status_code=400, detail="username and password are required")

    resolved_role: str | None = None
    if secrets.compare_digest(username, settings.admin_username) and secrets.compare_digest(
        password, settings.admin_password
    ):
        resolved_role = _explicit_rbac_role(username) or ROLE_ADMIN
    else:
        accounts = _parse_user_accounts(settings.user_accounts)
        account_entry = accounts.get(username)
        if account_entry is not None and secrets.compare_digest(password, account_entry[0]):
            explicit = _explicit_rbac_role(username)
            resolved_role = explicit or account_entry[1] or _resolve_role(username)

    if resolved_role is None:
        logger.warning("auth_login_failed", username=username)
        raise HTTPException(status_code=401, detail="Invalid username or password")

    token = create_token(username, claims={"role": resolved_role})
    logger.info("auth_login_success", user_id=username, role=resolved_role)

    return {
        "token": token,
        "user_id": username,
        "role": resolved_role,
        "expires_in": settings.jwt_expire_hours * 3600,
    }


@router.post(
    "/api/v1/auth/demo-guest",
    response_model=LoginOut,
    dependencies=[Depends(rate_limit("demo_guest", 10, 60, fail_closed=True))],
)
async def demo_guest_login() -> dict[str, Any]:
    """非生产演示环境专用「一键远方访客试玩」：仅签发最低权限 viewer 令牌，生产环境恒返回 404。"""
    if not settings.demo_guest_login_enabled or settings.environment.strip().lower() == "production":
        raise HTTPException(status_code=404, detail="Demo guest login is disabled")

    base_name = (settings.demo_guest_username or "guest_visitor").strip() or "guest_visitor"
    username = base_name if settings.demo_guest_shared_account else f"{base_name}_{secrets.token_hex(4)}"
    token = create_token(username, claims={"role": ROLE_VIEWER})
    logger.info("auth_demo_guest_login_success", user_id=username, role=ROLE_VIEWER)
    return {
        "token": token,
        "user_id": username,
        "role": ROLE_VIEWER,
        "expires_in": settings.jwt_expire_hours * 3600,
    }


@router.get("/api/v1/auth/me", response_model=AuthMeOut)
async def auth_me(user: PrincipalWithRole) -> dict[str, Any]:
    """返回当前登录主体与 RBAC 角色，供前端同步基于角色的视角与路由守卫。"""
    return {
        "user_id": user["user_id"],
        "role": user["role"],
        "auth_method": user["auth_method"],
    }


@router.post("/api/v1/system/alerts/webhook", status_code=204)
async def receive_alerts(request: Request) -> Response:
    """接收 Alertmanager webhook 告警（告警不再只进 UI）

    鉴权独立于 JWT 中间件（AuthMiddleware 已豁免该精确路径）：
    Authorization: Bearer <alert_webhook_token>，未配置 token 时一律 403。
    每条告警记结构化 warning 并累加 ai_town_alerts_received_total 计数器，
    使告警在日志与指标两个通道可见。
    """
    if not settings.alert_webhook_token:
        raise HTTPException(status_code=403, detail="alert webhook token not configured")

    auth_header = request.headers.get("Authorization", "")
    auth_parts = auth_header.split(" ", 1)
    provided = auth_parts[1].strip() if len(auth_parts) == 2 and auth_parts[0].lower() == "bearer" else ""
    if not provided or not secrets.compare_digest(provided, settings.alert_webhook_token):
        logger.warning("alert_webhook_auth_failed")
        raise HTTPException(status_code=403, detail="Invalid alert webhook token")

    try:
        payload = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from e

    from src.observability.metrics import ALERTS_RECEIVED_TOTAL

    raw_alerts = payload.get("alerts") if isinstance(payload, dict) else None
    alerts = raw_alerts if isinstance(raw_alerts, list) else []
    for alert in alerts:
        if not isinstance(alert, dict):
            continue
        raw_labels = alert.get("labels")
        labels = raw_labels if isinstance(raw_labels, dict) else {}
        raw_annotations = alert.get("annotations")
        annotations = raw_annotations if isinstance(raw_annotations, dict) else {}
        alertname = str(labels.get("alertname", "unknown"))
        status = str(alert.get("status", "unknown"))
        ALERTS_RECEIVED_TOTAL.labels(alertname=alertname).inc()
        logger.warning(
            "alert_received",
            alertname=alertname,
            status=status,
            severity=str(labels.get("severity", "unknown")),
            summary=str(annotations.get("summary", ""))[:200],
        )
    return Response(status_code=204)


@router.get("/api/v1/modules", response_model=ModulesListOut)
async def list_modules() -> dict[str, Any]:
    """列出所有系统模块及其运行状态

    Returns:
        模块列表（含类型、状态、依赖）
    """
    redis = get_redis()
    world_engine = get_world_engine()
    character_engine = get_character_engine()
    registry = get_registry()
    llm = get_llm()
    embedding_worker = get_embedding_worker()
    partition_scheduler = get_partition_scheduler()
    rate_limiter = get_rate_limiter()
    scene_loader = get_scene_loader()
    schedule_system = get_schedule_system()
    movement_system = get_movement_system()
    duration_calculator = get_duration_calculator()

    world_running = world_engine is not None
    if not world_running and redis is not None:
        try:
            world_running = bool(await redis.hget("world:state", "tick_id"))
        except Exception:
            world_running = False

    modules = [
        {
            "name": "world_engine",
            "type": "core",
            "status": "running" if world_running else "stopped",
            "description": "世界引擎（虚拟时钟 + 多维度演化）",
        },
        {
            "name": "character_tick",
            "type": "core",
            "status": (
                "running"
                if (character_engine is not None or (not settings.run_background_workers and world_running))
                else "stopped"
            ),
            "description": "角色仿真引擎（Virtual Actor + System 1/2 双系统）",
        },
        {
            "name": "action_registry",
            "type": "core",
            "status": "running" if registry else "stopped",
            "description": "Action 注册与执行系统",
        },
        {
            "name": "llm_client",
            "type": "core",
            "status": "running" if llm else "stopped",
            "description": "LLM 统一网关（原生 AsyncOpenAI）",
        },
        {
            "name": "embedding_worker",
            "type": "background",
            "status": "running" if embedding_worker and embedding_worker._running else "stopped",
            "description": "异步 Embedding 生成 Worker",
        },
        {
            "name": "partition_scheduler",
            "type": "background",
            "status": "running" if partition_scheduler and partition_scheduler.running else "stopped",
            "description": "数据库分区预创建与回收调度器",
        },
        {
            "name": "rate_limiter",
            "type": "security",
            "status": "running" if rate_limiter else "stopped",
            "description": "API 速率限制器",
        },
        {
            "name": "scene_loader",
            "type": "phase2",
            "status": "running" if scene_loader else "stopped",
            "description": "小镇场景加载器",
        },
        {
            "name": "schedule_system",
            "type": "phase2",
            "status": "running" if schedule_system else "stopped",
            "description": "角色作息系统",
        },
        {
            "name": "movement_system",
            "type": "phase2",
            "status": "running" if movement_system else "stopped",
            "description": "移动系统（连通矩阵 + 开放与容量校验）",
        },
        {
            "name": "duration_calculator",
            "type": "phase2",
            "status": "running" if duration_calculator else "stopped",
            "description": "动态耗时计算器",
        },
    ]

    # 计算工具命名空间模块真实启用状态（与 /api/v1/tools/servers 口径一致，禁用时展示 stopped）
    from src.api.tools import _namespace_tools
    from src.tools import get_enabled_tools

    try:
        enabled_tools = await get_enabled_tools()
    except Exception:
        enabled_tools = set()
    for cfg in _TOOL_NAMESPACES:
        ns_tools = _namespace_tools(cfg["name"])
        ns_enabled = any(t in enabled_tools for t in ns_tools) if ns_tools else False
        modules.append(
            {
                "name": f"tools.{cfg['name']}",
                "type": "tools",
                "status": "running" if ns_enabled else "stopped",
                "description": cfg["description"],
            }
        )

    return {
        "data": modules,
        "total": len(modules),
    }


# === 动态耗时计算 ===


@router.get("/api/v1/duration/calculate", response_model=DurationCalculateOut)
async def calculate_duration(
    base_duration: int,
    weather: str = "sunny",
    is_outdoor: bool = True,
    crowdedness: float = 0.0,
    stamina: int = 100,
    mood: str = "calm",
) -> dict[str, Any]:
    """计算动态耗时

    Args:
        base_duration: 基础耗时（分钟）
        weather: 天气
        is_outdoor: 是否户外
        crowdedness: 拥挤度 0-1
        stamina: 体力 0-100
        mood: 情绪
    """
    duration_calculator = get_duration_calculator()
    if not duration_calculator:
        raise HTTPException(status_code=503, detail="Duration calculator not initialized")

    modifiers = duration_calculator.compute_modifiers(weather, is_outdoor, crowdedness, stamina, mood)
    actual = duration_calculator.calculate_duration(base_duration, weather, is_outdoor, crowdedness, stamina, mood)

    return {
        "base_duration": base_duration,
        "actual_duration": actual,
        "modifiers": {
            "weather": modifiers.weather,
            "crowdedness": modifiers.crowdedness,
            "stamina": modifiers.stamina,
            "mood": modifiers.mood,
            "total": modifiers.total_multiplier(),
        },
    }
