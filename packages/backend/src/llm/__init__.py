"""LLM 统一网关模块（基于原生 AsyncOpenAI）。

提供多模态能力：
- chat / structured_output: 对话、图像理解与结构化决策
- embed / embed_batch / embed_multimodal: 文本与多模态向量嵌入
- generate_image / generate_video: 图像与异步视频生成
"""

from src.llm.client import EMPTY_USAGE, LLMClient, LLMUsage, bind_cost_scope, clear_cost_scope
from src.llm.prompts import PromptTemplates

__all__ = [
    "EMPTY_USAGE",
    "LLMClient",
    "LLMUsage",
    "PromptTemplates",
    "bind_cost_scope",
    "clear_cost_scope",
]
