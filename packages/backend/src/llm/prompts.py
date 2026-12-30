"""Prompt 模板 - 全部外置于 configs/prompts/*.yaml

单一真相源：所有 LLM Prompt 模板只存在于 YAML 文件中，
代码内不保留任何内置兜底模板。启动时校验必需模板，缺失即失败（fail-fast）。
"""

from pathlib import Path

import yaml
from structlog import get_logger

logger = get_logger(__name__)

# 启动必需的模板集合：缺失任何一个都拒绝启动，
# 防止 YAML 被误删后系统用过期逻辑静默运行
REQUIRED_TEMPLATES = frozenset(
    {
        "chat",
        "chat_quality",
        "chat_turn",
        "context_compress",
        "daily_plan",
        "decision",
        "decision_react",
        "decision_tools",
        "diary",
        "group_activity",
        "group_reply",
        "memory_compress",
        "memory_score",
        "person_memory",
        "person_memory_compact",
        "pre_storage_edu",
        "reflection",
        "reflection_meta",
        "safety",
        "share_event",
        "share_routine",
        "sleep_consolidation",
    }
)


def _find_prompts_dir() -> Path:
    """查找 Prompt 模板目录：优先使用 WORLD_PACK_DIR/prompts，缺省向上查找 configs/prompts。"""
    from src.config import settings

    if settings.world_pack_dir and settings.world_pack_dir.strip():
        pack_dir = Path(settings.world_pack_dir.strip())
        if not pack_dir.is_absolute():
            here = Path(__file__).resolve()
            for parent in here.parents:
                candidate = parent / pack_dir / "prompts"
                if candidate.is_dir():
                    return candidate
        elif (pack_dir / "prompts").is_dir():
            return pack_dir / "prompts"

    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "configs" / "prompts"
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError(f"configs/prompts not found in any parent of {here}; 容器部署需挂载 ./configs:/app/configs")


class PromptTemplates:
    """Prompt 模板管理器"""

    def __init__(self, config_dir: Path | None = None) -> None:
        """初始化 Prompt 模板管理器

        Args:
            config_dir: 配置文件目录，默认为 configs/prompts
        """
        self.config_dir = config_dir or _find_prompts_dir()
        self.templates: dict[str, str] = {}
        self.system_templates: dict[str, str] = {}
        self._load_templates()

    def _load_templates(self) -> None:
        """从 YAML 文件原子加载并校验模板（失败时不破坏已加载的旧模板）。"""
        if not self.config_dir.exists():
            raise RuntimeError(
                f"Prompt 配置目录不存在: {self.config_dir}。"
                f"所有 Prompt 模板必须外置于该目录（见 docs/rules/prompt-style.md）"
            )

        new_templates: dict[str, str] = {}
        new_system_templates: dict[str, str] = {}
        for yaml_file in self.config_dir.glob("*.yaml"):
            try:
                with yaml_file.open(encoding="utf-8") as f:
                    data = yaml.safe_load(f)
                    if not isinstance(data, dict):
                        continue
                    tpl_name = data.get("name")
                    tpl_body = data.get("template")
                    if isinstance(tpl_name, str) and tpl_name.strip() and isinstance(tpl_body, str) and tpl_body:
                        clean_name = tpl_name.strip()
                        new_templates[clean_name] = tpl_body
                        sys_tpl = data.get("system_template")
                        if isinstance(sys_tpl, str) and sys_tpl:
                            new_system_templates[clean_name] = sys_tpl
                        logger.debug(
                            "template_loaded",
                            name=clean_name,
                            file=str(yaml_file),
                            has_system=isinstance(sys_tpl, str) and bool(sys_tpl),
                        )
            except Exception as e:
                logger.error("template_load_error", file=str(yaml_file), error=str(e))

        missing = REQUIRED_TEMPLATES - set(new_templates)
        if missing:
            raise RuntimeError(
                f"缺少必需的 Prompt 模板: {sorted(missing)}。请在 {self.config_dir} 下补齐对应 YAML 文件"
            )

        self.templates = new_templates
        self.system_templates = new_system_templates

    def get(self, name: str, default: str | None = None) -> str:
        """获取模板

        Args:
            name: 模板名称
            default: 显式传入的回退值；未找到且未传时抛出 KeyError

        Returns:
            模板字符串

        Raises:
            KeyError: 模板不存在且未提供 default
        """
        if name in self.templates:
            return self.templates[name]
        if default is not None:
            return default
        raise KeyError(f"Prompt 模板不存在: {name}")

    def render(self, name: str, /, **kwargs: str | int | float) -> str:
        """渲染模板

        Args:
            name: 模板名称
            **kwargs: 模板参数

        Returns:
            渲染后的模板字符串
        """
        template = self.get(name)
        try:
            return template.format(**kwargs)
        except KeyError as e:
            logger.error("template_render_error", name=name, missing_key=str(e))
            raise ValueError(f"模板参数缺失: {e}") from e

    def has_system(self, name: str) -> bool:
        """检查模板是否有对应的 system_template

        Args:
            name: 模板名称

        Returns:
            是否存在 system_template
        """
        return name in self.system_templates

    def render_system(self, name: str, /, **kwargs: str | int | float) -> str:
        """渲染系统模板（作为 SystemMessage 发送）

        Args:
            name: 模板名称
            **kwargs: 模板参数

        Returns:
            渲染后的系统模板字符串
        """
        template = self.system_templates.get(name)
        if template is None:
            return ""
        try:
            return template.format(**kwargs)
        except KeyError as e:
            logger.error("system_template_render_error", name=name, missing_key=str(e))
            raise ValueError(f"系统模板参数缺失: {e}") from e

    def reload(self) -> None:
        """原子热更新模板：先在临时字典中加载校验，全部通过后再切换，失败时保留旧模板。"""
        self._load_templates()
        logger.info(
            "templates_reloaded",
            count=len(self.templates),
            system_count=len(self.system_templates),
        )
