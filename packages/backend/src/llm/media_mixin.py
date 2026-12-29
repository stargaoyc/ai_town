"""LLM 媒体生成能力 Mixin（图像与异步视频生成，从 llm/client.py 抽离）。"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, cast

import httpx
from openai import AsyncOpenAI
from structlog import get_logger

from src.config import settings

logger = get_logger(__name__)


class MediaGenerationMixin:
    """提供图像与异步视频生成能力，统一接入 media 能力熔断器与定额预算。"""

    openai: AsyncOpenAI

    if TYPE_CHECKING:

        async def _get_http_client(self) -> httpx.AsyncClient: ...

        async def _check_cost_control(
            self,
            essential: bool = False,
            *,
            capability: str = "chat",
            reserve_estimate: float | None = None,
        ) -> None: ...

        async def _record_cost_control_success(
            self,
            tokens: int,
            cost: float,
            *,
            capability: str = "chat",
        ) -> None: ...

        async def _record_cost_control_failure(
            self,
            *,
            capability: str = "chat",
            count_breaker: bool = True,
        ) -> None: ...

    async def generate_image(
        self,
        prompt: str,
        size: str = "1K",
        ratio: str = "1:1",
        image: list[str] | None = None,
        return_base64: bool = False,
    ) -> str:
        """生成图像，接入 media 能力熔断器、定额预算与 Prometheus 指标。"""
        if settings.llm_mock_enabled:
            return "https://example.invalid/mock-image.png"
        start_perf = time.perf_counter()
        est_cost = settings.llm_price_image_usd
        await self._check_cost_control(capability="media", reserve_estimate=est_cost)
        try:
            extra_body: dict[str, Any] = {}
            if image:
                extra_body["image"] = image
            if return_base64:
                extra_body["return_base64"] = True

            response = await self.openai.images.generate(
                model=settings.model_image,
                prompt=prompt,
                size=cast(Any, size),
                extra_body=extra_body,
            )
            if not response.data:
                raise ValueError("image_generation_empty_response")
            result = response.data[0].b64_json if return_base64 else response.data[0].url
            if result is None:
                raise ValueError("image_generation_no_result")

            elapsed = time.perf_counter() - start_perf
            from src.observability.metrics import LLM_CALL_DURATION, LLM_CALL_TOTAL, LLM_COST_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_image, status="success").inc()
            LLM_CALL_DURATION.labels(model=settings.model_image).observe(elapsed)
            LLM_COST_TOTAL.inc(est_cost)
            await self._record_cost_control_success(0, est_cost, capability="media")
            logger.info("image_generated", prompt_length=len(prompt), size=size, ratio=ratio)
            return result
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="media", count_breaker=False)
            raise
        except Exception:
            await self._record_cost_control_failure(capability="media")
            from src.observability.metrics import LLM_CALL_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_image, status="failed").inc()
            raise

    async def generate_video(
        self,
        prompt: str,
        image: str | None = None,
        width: int = 1152,
        height: int = 768,
        num_frames: int = 121,
        frame_rate: int = 24,
        negative_prompt: str | None = None,
        seed: int | None = None,
    ) -> str:
        """提交异步视频任务并轮询完成，接入 media 能力熔断器、定额预算与 Prometheus 指标。"""
        if settings.llm_mock_enabled:
            return "https://example.invalid/mock-video.mp4"
        start_perf = time.perf_counter()
        est_cost = settings.llm_price_video_usd
        await self._check_cost_control(capability="media", reserve_estimate=est_cost)
        try:
            body: dict[str, Any] = {
                "model": settings.model_video,
                "prompt": prompt,
                "width": width,
                "height": height,
                "num_frames": num_frames,
                "frame_rate": frame_rate,
            }
            if image:
                body["image"] = image
            if negative_prompt:
                body["negative_prompt"] = negative_prompt
            if seed is not None:
                body["seed"] = seed

            base_url = settings.openai_base_url.rstrip("/")
            api_base = base_url.removesuffix("/v1")
            client = await self._get_http_client()
            create_resp = await client.post(
                f"{base_url}/videos",
                json=body,
                headers={
                    "Authorization": f"Bearer {settings.openai_api_key}",
                    "Content-Type": "application/json",
                },
            )
            create_resp.raise_for_status()
            task_data = create_resp.json()
            if not isinstance(task_data, dict):
                raise ValueError(f"video_task_invalid_payload: {type(task_data).__name__}")
            video_id = task_data.get("video_id") or task_data.get("id")
            if not video_id:
                raise ValueError(f"video_task_no_id: {task_data}")

            video_url = await self._poll_video_result(api_base, str(video_id))
            elapsed = time.perf_counter() - start_perf
            from src.observability.metrics import LLM_CALL_DURATION, LLM_CALL_TOTAL, LLM_COST_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_video, status="success").inc()
            LLM_CALL_DURATION.labels(model=settings.model_video).observe(elapsed)
            LLM_COST_TOTAL.inc(est_cost)
            await self._record_cost_control_success(0, est_cost, capability="media")
            logger.info("video_generated", video_id=video_id, prompt_length=len(prompt))
            return video_url
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="media", count_breaker=False)
            raise
        except Exception:
            await self._record_cost_control_failure(capability="media")
            from src.observability.metrics import LLM_CALL_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_video, status="failed").inc()
            raise

    async def _poll_video_result(self, api_base: str, video_id: str) -> str:
        client = await self._get_http_client()
        headers = {"Authorization": f"Bearer {settings.openai_api_key}"}
        max_polls = settings.media_video_max_polls
        poll_interval = settings.media_video_poll_interval
        for attempt in range(max_polls):
            await asyncio.sleep(poll_interval)
            resp = await client.get(f"{api_base}/agnesapi", params={"video_id": video_id}, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError(f"video_poll_invalid_payload: {type(data).__name__}")
            status = data.get("status", "")
            logger.debug("video_poll", video_id=video_id, status=status, attempt=attempt + 1)
            if status == "completed":
                url = data.get("url")
                if not url:
                    raise RuntimeError(f"video_completed_no_url: {data}")
                return str(url)
            if status == "failed":
                raise RuntimeError(f"video_generation_failed: {data.get('error')}")
        raise TimeoutError(f"video_poll_timeout: video_id={video_id}, max_polls={max_polls}")
