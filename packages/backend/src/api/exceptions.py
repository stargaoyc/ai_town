"""全局异常处理

统一错误响应格式，区分 HTTPException（透传）、ValueError/TypeError（400）、其他异常（500）。
内部异常不直接暴露 str(e)，返回通用错误消息 + trace_id 供排查。
"""

import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from structlog import get_logger

logger = get_logger(__name__)


async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """全局异常处理器

    - HTTPException: 透传 status_code 和 detail
    - ValueError / TypeError: 返回 400
    - 其他异常: 返回 500，不暴露内部错误信息
    """
    trace_id = str(uuid.uuid4())

    if isinstance(exc, HTTPException):
        # HTTPException 透传（保留 Retry-After / WWW-Authenticate 等标准响应头）
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "detail": exc.detail,
                "trace_id": trace_id,
            },
            headers=exc.headers,
        )

    if isinstance(exc, (ValueError, TypeError)):
        # ValueError/TypeError 可能是客户端入参问题，也可能是服务端 bug
        # （业务代码传错类型等）。响应统一泛化为 400、不暴露 str(exc)，
        # 但必须带 exc_info 记 full traceback，否则服务端 bug 会被当作
        # 客户端错误静默吞掉，无法定位
        logger.error(
            "client_error",
            trace_id=trace_id,
            path=request.url.path,
            method=request.method,
            error=str(exc),
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return JSONResponse(
            status_code=400,
            content={
                "detail": "Bad request",
                "trace_id": trace_id,
                "error_code": "bad_request",
            },
        )

    # 未知异常：记录完整堆栈，返回通用错误消息
    logger.error(
        "unhandled_exception",
        trace_id=trace_id,
        path=request.url.path,
        method=request.method,
        error=str(exc),
        exc_info=True,
    )
    return JSONResponse(
        status_code=500,
        content={
            "detail": "Internal server error",
            "trace_id": trace_id,
            "error_code": "internal_error",
        },
    )


def register_exception_handlers(app: FastAPI) -> None:
    """注册全局异常处理器到 FastAPI 应用"""
    app.add_exception_handler(Exception, global_exception_handler)
