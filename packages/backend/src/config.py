# src/config.py
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    # Database
    database_url: str
    db_pool_size: int = 20
    db_max_overflow: int = 10
    db_echo: bool = False

    # Redis
    redis_url: str

    # LLM
    openai_api_key: str
    openai_base_url: str = "https://api.openai.com/v1"
    model_chat: str = "gpt-4o-mini"
    # 可选轻量工具模型：留空自动回退 model_chat；配置后将记忆抽取/评分/压缩/关系打分/群聊判定等
    # 后台结构化轻量任务分流至低价快模型，显著削减账单
    model_utility: str = ""
    # 图像/视频生成模型与异步轮询配置
    model_image: str = "agnes-image-2.1-flash"
    model_video: str = "agnes-video-v2.0"
    model_embedding: str = "text-embedding-3-small"
    embedding_model_key: str | None = None
    embedding_model_url: str | None = None
    llm_timeout: int = 30
    llm_max_retries: int = 2
    # 离线零 Key 演示模式：开启后跳过真实上游 API，返回确定性模拟响应与向量
    llm_mock_enabled: bool = False

    media_video_poll_interval: int = 5
    media_video_max_polls: int = 120
    # 异步视频生成后台轮询总超时（秒），与短时工具超时解耦
    media_video_timeout_seconds: float = 900.0

    # 多模型备用源（JSON 数组，按序尝试；单源失败冷却 5 分钟后退居末尾兜底）
    # 每项: {"api_key": "...", "base_url": "...", "model": "可选，缺省用对应主模型"}
    llm_fallback_sources: str = "[]"

    # LLM 单价（USD / 1M tokens），支持按模型名覆盖
    llm_price_input_per_mtoken: float = 0.5
    llm_price_output_per_mtoken: float = 1.5
    llm_model_prices: str = ""
    # 图像/视频单次生成定额估价（USD），用于纳入统一预算控制
    llm_price_image_usd: float = 0.04
    llm_price_video_usd: float = 0.25

    # 与迁移 0005 的物理列 halfvec(2048) 对齐；改此值必须同步新迁移重建列与 HNSW 索引
    embedding_dim: int = 2048

    # Embedding 实时维度探针：启动时对 MODEL_EMBEDDING 做一次真实调用，
    # 校验其输出维度与 EMBEDDING_DIM 一致——静态 DDL 校验管不到「换模型后输出维度漂移」，
    # 而错配会在向量写入时逐行失败并 5 次熔断、静默不可恢复。
    # 语义：探针成功但维度错配 → fail-fast；探针调用失败（网络/上游不可达）→ 告警放行
    # （boot 不硬依赖实时 API）。离线开发或本地无 embedding 服务时置 False 跳过
    embedding_probe_enabled: bool = True

    # 历史数据保留策略（0 表示永久保留）
    world_events_retention_days: int = 90
    world_snapshots_keep_latest: int = 3
    action_records_retention_months: int = 12
    state_history_retention_months: int = 6
    messages_retention_days: int = 180
    reflection_retention_days: int = 365  # 仅清理 tier=1 批次反思；tier=2 元反思永久保留
    diary_retention_days: int = 730
    person_memory_entry_retention_days: int = 180  # 仅清理已压缩条目
    archive_episode_retention_days: int = 365
    plans_retention_days: int = 90
    outbox_events_retention_days: int = 7
    retention_delete_batch_size: int = 5000

    # Observability
    otel_endpoint: str | None = None
    otel_service_name: str = "ai-town-backend"
    langfuse_host: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    loki_url: str = "http://loki:3100"
    log_level: str = "info"
    log_format: str = "json"
    # 日志文件轮转（RotatingFileHandler）：单文件上限与保留份数，
    # 长驻进程不轮转会写满磁盘
    log_file_max_bytes: int = 50_000_000
    log_backup_count: int = 5

    # Auth
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    jwt_expire_hours: int = 24
    api_key: str | None = None
    # 静态 API Key 绑定的 RBAC 角色（取值见 src/auth/roles.py）
    api_key_role: str = "admin"
    admin_username: str = "admin"
    admin_password: str = "admin123"
    # 扩展账号表（逗号分隔：username:password[:role]，role 可选 viewer/operator/admin，缺省回退 RBAC_ROLES 或 viewer）
    # 用于在同一部署下区分普通陪伴居民（viewer）与导演/运维人员（operator/admin）
    user_accounts: str = ""
    # 一键访客试玩开关（仅限非 production 的演示/评估环境；生产环境强制忽略并拒绝）
    demo_guest_login_enabled: bool = False
    demo_guest_username: str = "guest_visitor"
    # 默认每次访客登录签发隔离会话 ID（guest_visitor_<hex>），防多人试玩共享私聊记录与 WS 互踢
    demo_guest_shared_account: bool = False
    # Alertmanager webhook 回流鉴权 token：未配置时告警端点返回 403，
    # 与 alertmanager.yml 的 bearer_token 占位符替换值保持一致
    alert_webhook_token: str = ""
    # RBAC 角色配置（逗号分隔的用户名:角色列表）
    rbac_roles: str = ""  # 如 "admin:admin,viewer1:viewer,operator1:operator"

    # CORS（逗号分隔的具体来源列表；allow_credentials=True 与通配符 * 互斥，
    # 生产必须配置实际前端域名，如 "https://town.example.com,https://www.town.example.com"）
    cors_origins: str = ""

    # 运行环境标识：production 时启用安全 fail-fast（如默认口令禁止启动）
    environment: str = "development"

    # Cost Control
    llm_daily_budget_usd: float = 10.0
    llm_circuit_breaker_threshold: int = 5
    llm_circuit_breaker_recovery_timeout: int = 60
    # HALF_OPEN 试探名额自过期时长（秒）：持有者失联后自动释放，熔断器可自愈。
    # 需大于单次 LLM 调用的最坏耗时（超时 + 重试），默认 120s 覆盖 30s 超时 × 重试。
    llm_circuit_breaker_probe_timeout: int = 120

    # 分域配额（<=0 表示不限）与预留估价
    llm_daily_budget_per_character_usd: float = 1.0
    llm_daily_budget_per_user_usd: float = 0.5
    llm_reserve_estimate_usd: float = 0.02

    # Memory LLM Scoring
    memory_llm_scoring_enabled: bool = False

    # 记忆生命周期治理
    memory_retention_enabled: bool = True
    memory_retention_low_importance_days: int = 90
    memory_retention_mid_importance_days: int = 180
    memory_retention_permanent_importance: int = 7
    memory_retention_interval_seconds: int = 3600

    # 记忆压缩归档（压缩失败则整组跳过留待下周期，不未压缩先删除）
    memory_compression_enabled: bool = True
    memory_compression_min_batch: int = 5
    memory_compression_batch_limit: int = 5000

    # 向量化阶段语义去重
    memory_dedup_enabled: bool = True
    memory_dedup_similarity_threshold: float = 0.95
    memory_dedup_window_hours: int = 24

    # 记忆基础重要度（键必须与 actions/registry.py 中注册的 action_id 一致）
    action_base_importance: dict[str, int] = {
        "wait": 2,
        "charge_phone": 2,
        "sleep": 3,
        "relax": 3,
        "use_phone": 3,
        "eat": 4,
        "eat_at_home": 4,
        "read_book": 4,
        "move": 4,
        "study": 5,
        "chat_with": 6,
        "group_activity": 6,
        "work_parttime_cafe": 6,
        "work_parttime_store": 6,
    }
    action_emotion_importance_boost: int = 2
    memory_emotion_boost_max_total: int = 6

    # 记忆写入显著性门禁：满足「重要度达标 / 同场景社交 / 位置迁移」之一才落库
    memory_write_gate_enabled: bool = True
    memory_write_min_importance: int = 4
    # 记忆写前准入防线：阻断延迟提示注入写入长期记忆
    memory_admission_guard_enabled: bool = True

    # Plan 层级体系：当日计划滚动过期（创建超过 TTL 的 active daily 置 expired）
    daily_plan_ttl_hours: int = 24

    # 反思机制参数（此前硬编码为类常量，调参需改码发版）
    reflection_threshold: int = 20  # 未反思记忆达到该数量触发批次反思
    reflection_pool_size: int = 30  # 单次参与归纳的记忆池上限
    reflection_major_importance: int = 9  # 单条记忆达到该重要性即时触发反思（F1）
    reflection_major_cooldown_seconds: int = 300  # 重大事件反思的每角色冷却（防 LLM 风暴）

    # 结构化相遇：空闲时按概率触发与同场景角色闲聊
    social_encounter_enabled: bool = True
    social_encounter_probability: float = 0.25  # 每次空闲 Tick 触发闲聊的概率
    social_encounter_cooldown_seconds: int = 600  # 每角色相遇冷却（避免连续闲聊刷屏）
    meta_reflection_min_total: int = 6  # 累计反思达到该数量后才考虑元反思
    meta_reflection_cooldown_days: int = 7  # 两次元反思的最小间隔
    meta_source_limit: int = 10  # 元反思读取的最近 tier-1 反思条数

    # 计划自动推进：Action 完成后按标题与决策理由的字符二元组重叠
    # 启发式推进相关计划进度；0 关闭。delta 为单次推进百分比，overlap 为触发阈值
    plan_auto_progress_enabled: bool = True
    plan_auto_progress_delta: int = 10
    plan_auto_progress_overlap: float = 0.34
    # 计划自动完成与短期计划补救策略
    plan_auto_complete_enabled: bool = True
    plan_auto_complete_overlap: float = 0.5
    plan_remedy_enabled: bool = True
    plan_remedy_extend_hours: int = 24
    plan_remedy_max_extends: int = 2
    # 每角色 active short_term 计划上限：超限时最旧计划强制过期（硬防膨胀）
    plan_max_active_short_term: int = 20
    # 创建计划相似去重：标题 bigram 重叠超阈值 且 deadline 落在同时间窗内才算重复
    # （仅标题相似但 deadline 不同是改期/不同日期的安排，不误伤）
    plan_create_dedup_overlap: float = 0.6
    plan_create_dedup_window_hours: int = 12

    # 月度分区自动预创建与回收调度器（开发期与中小规模默认关闭，保留配置供大规模部署一键开启）
    partition_scheduler_enabled: bool = False

    # 记忆热点晋升阈值（借鉴 MemoryOS）：累计语义召回次数 >= N 的高价值记忆自动免受低/中档保留期清理（0=关闭）
    memory_hot_access_threshold: int = 3

    # HNSW 索引维护：保留周期大量 DELETE 后索引项不被 VACUUM 回收，
    # 中小规模默认关闭以减少后台运维开销；大规模部署可设为 True 定期在线重建
    hnsw_reindex_enabled: bool = False
    hnsw_reindex_interval_days: int = 30

    # Person Memory 热度上限：高频用户 heat 无界增长会与低频用户
    # 拉开数千倍差距，检索排序失去区分度；交互累加时钳制到该值
    person_memory_heat_cap: int = 500
    # 会话轮次防抖合并窗口（秒）：>0 时将同一用户短时间连发消息合并为一次事实抽取，0=立即可见不延迟
    person_memory_debounce_seconds: float = 0.0

    # 传闻单源传播上限：同一源记忆在窗口内最多扩散给 N 个听者，
    # 抑制多好友路径对同一事件的放大
    gossip_max_listeners_per_source: int = 3

    # 公开只读 GET 端点限流：每 IP 每分钟请求数上限，0 关闭
    public_get_rate_limit_per_minute: int = 120

    # HNSW 检索参数（SET LOCAL 事务内生效；调大提升召回率、增加延迟）
    hnsw_ef_search: int = 100

    # 混合检索候选池放大倍数：候选 LIMIT = top_k × 该值。混合公式只能
    # 重排 HNSW 召回的候选——池越小召回上界越低、多样性越差（原 2× 仅 20 条候选）；
    # 默认 4 在召回广度与检索延迟间取平衡
    retrieval_candidate_multiplier: int = 4
    # 记忆向量检索短 TTL 缓存（秒）：>0 时对高频重复 query_vec 召回结果做 L1 进程内 LRU + L2 Redis 跨副本缓存，
    # 降低大规模（>100 角色）场景下的 PG HNSW 计算峰值；0 表示关闭
    memory_retrieval_cache_ttl_seconds: int = 20
    memory_retrieval_cache_max_entries: int = 512

    # Person Memory 两层结构：未压缩事实条目达到阈值后合并进主档
    person_memory_compact_threshold: int = 20

    # World Engine & Simulation Plane
    # 声明式 World Pack 目录（留空默认使用仓库根目录下的 configs/）
    world_pack_dir: str = ""
    # 睡时认知整合：角色虚拟夜间睡眠期幂等整理当日记忆并刷新关系印象
    sleep_consolidation_enabled: bool = True
    # 预存储推理（Pre-Storage EDU）：高重要度事件异步用 utility 模型抽取三元组落入 character_facts
    pre_storage_reasoning_enabled: bool = True
    pre_storage_min_importance: int = 7
    # 单机模式默认 API 进程内置运行后台任务；多副本部署时 API 副本设为 False，
    # 由独立 worker 进程（python -m src.worker）统一承载仿真与维护任务。
    run_background_workers: bool = True
    simulation_shard_index: int = 0
    simulation_shard_total: int = 1
    # 独立 Worker 进程暴露 Prometheus /metrics 的端口（0 = 禁用）
    worker_metrics_port: int = 8001
    system1_enabled: bool = True
    action_duration_guard_enabled: bool = True
    # 连续二维情绪动力学（Valence-Arousal）：赋予角色情绪惯性与自然回落（零额外 LLM 调用）
    continuous_emotion_enabled: bool = True
    # PIANO 风格 Action Awareness：检测行动预期与实测偏差（打烊/扑空/受阻）并反馈至情绪与记忆
    action_awareness_enabled: bool = True
    # CitySim / AgentSociety 2 信念加权场景引力模型：零 LLM 成本推荐高契合度去处，抑制随机游走与人群扎堆
    scene_gravity_enabled: bool = True
    # 空闲自动降频（Eco 模式）：无活跃人类交互超过 N 分钟时自动降低角色仿真频率；0 表示禁用
    idle_autopause_minutes: int = 0
    idle_eco_multiplier: int = 5

    # 心理危机安全闸门：检测明确自伤/极端危机表达时跳出角色扮演并返回真实援助热线
    crisis_guard_enabled: bool = True
    # 虚拟时钟模式：accelerated（默认加速推演）| realtime（1:1 同步现实作息，推荐个人陪伴模式）
    world_clock_mode: str = "accelerated"
    # 轻量小镇故事导演（零 LLM 成本，按周期投放生活微事件打破日常同质化）
    story_director_enabled: bool = True
    story_director_interval_days: int = 2
    world_tick_seconds: int = 30
    world_tick_minutes: float = 10.0
    world_initial_time: str = ""
    world_weather_interval: int = 60
    world_snapshot_interval: int = 10
    world_full_snapshot_interval: int = 1000
    character_tick_seconds: int = 30
    character_max_concurrent: int = 10
    character_lock_ttl_seconds: int = 30

    # Tools / ReAct 工具调用
    # 单次工具执行超时（秒）：0 = 禁用超时。默认 60s 兜底——挂死工具（如外部 API
    # 无响应）若任其执行会占死角色 Tick 的信号量槽位与分布式锁；工具均为本地
    # async 函数，正常耗时远低于此值，视频生成已在调用方改为后台任务异步受理
    tool_timeout_seconds: float = 60.0
    # 创意媒体工具（draw_image / generate_video）默认关闭，避免通用 OpenAI/Ollama 部署浪费决策 Token；
    # 配置专用绘图/视频模型或在管理后台显式开启后自动注入决策工具列表
    media_tools_enabled: bool = False
    # 与决策 Prompt 上下文重叠的只读工具（world.get_world_info / world.list_scenes / self_info.get_relationships）
    # 默认关闭以节省决策 Token，需要时可一键开启
    redundant_readonly_tools_enabled: bool = False
    # 事件驱动精确唤醒调度（Redis ZSet 到期队列，减少未到期角色空转读写）
    event_driven_wakeup_enabled: bool = True
    # 开放互操作 A2A Agent Card 端点开关（默认关闭，接入外部 Agent 发现时设 True 一键开启）
    a2a_enabled: bool = False

    # 主动分享配置
    share_cooldown_seconds: int = 1800  # 分享冷却时间（秒），同一角色两次分享的最小间隔
    share_daily_limit: int = 8  # 单角色每日最大主动分享次数（防刷屏）
    share_adaptive_max_ignored: int = 3  # 同一角色对同一用户连续未回复达 N 次后自动暂停主动推送（0=禁用）
    share_probability_action: float = 0.6  # 特定 Action 完成时的分享概率（0.0-1.0）
    share_probability_mood: float = 0.5  # 强烈情绪时的分享概率（0.0-1.0）
    share_probability_location: float = 0.2  # 位置变化时的分享概率（0.0-1.0）
    share_probability_routine: float = 0.15  # 日常行为的分享概率（0.0-1.0）

    # 群体动力学·传闻传播：好友的高重要性经历以第二手记忆扩散，
    # 内容取自源记忆原文（模板拼接非 LLM 编造），importance 减半保真度递减
    gossip_enabled: bool = True
    gossip_importance_threshold: int = 7  # 源记忆重要性门槛（仅显著经历值得传播）
    gossip_window_hours: int = 24  # 源记忆与去重回窗（小时）；每好友每窗口最多传播 1 条
    gossip_max_per_tick: int = 1  # 单次 Tick 最多传播条数（控制记忆膨胀速率）
    gossip_relation_min: int = 20  # 好友关系强度门槛（传闻沿既有社交关系流动）

    # 群体动力学·群活动：同场景临时小聚的总参与人数上限（含发起者），
    # 控制单次群活动记忆写入与关系加固的规模
    group_activity_participant_max: int = 4

    # 角色间多轮对话：每轮双方各生成一句，轮数上限 3（控制单次 chat_with 的 LLM 成本）
    chat_with_max_rounds: int = 2
    # 对话结束后由 LLM 评估关系增量（替代固定 +5/+2）；关闭则回退固定值
    chat_quality_enabled: bool = True
    # 社交会话终止（交互-02 防无休止）：会话累计轮数硬上限（跨 Tick 延续后剩余配额递减）
    chat_max_turns: int = 6
    # 会话超时：超过 N 个世界 Tick 无人回应即自动结束
    chat_idle_ticks: int = 2
    # 用户对话链路注入反思/日记（默认关闭保持上下文精简；开启后角色在 QQ 对话中体现近期心境与长期倾向）
    chat_inject_cognition: bool = False

    # OneBot 适配器
    onebot_default_character_id: str | None = None
    # 机器人自身 QQ 号（用于群聊 @ 检测，从 OneBot 事件的 self_id 也能获取）
    onebot_self_id: str | None = None
    # 群聊是否仅在被 @ 时回复（默认 False：读取所有群消息并智能决策是否回复）
    onebot_group_at_only: bool = False
    # 群组-角色映射：JSON 字符串 {"群号": "角色UUID"}，未配置的群使用默认角色
    onebot_group_character_map: str = "{}"
    # OneBot 反向 WS 接入令牌：配置后强制校验 Authorization: Bearer / access_token 参数。
    # 生产环境（ENVIRONMENT=production）未配置将拒绝启动（无令牌端点可被任意伪造事件）
    onebot_access_token: str | None = None
    # 单群/单私聊每分钟入站消息上限：洪泛会逐条触发 judge+reply 两次 LLM
    # 调用打爆预算；超限静默丢弃。0=禁用
    onebot_rate_limit_per_minute: int = 20
    # OneBot 事件流长度上限（Streams 近似裁剪，防止历史条目无限累积）
    onebot_stream_maxlen: int = 10_000
    # 同一会话两条出站消息的最小间隔毫秒：降低 QQ 风控触发概率。0=禁用
    onebot_send_min_interval_ms: int = 1000
    # 心跳过期阈值秒：超过该时长未收到心跳的连接被主动 close，
    # 由 OneBot 实现自动重连，避免半开连接长期占据发送候选位
    onebot_heartbeat_stale_seconds: float = 90.0

    # 可插拔 TTS 语音合成适配器（激活角色卡 voice_preset）：none=禁用 / openai=OpenAI Audio Speech 兼容接口
    tts_provider: str = "none"
    tts_base_url: str = ""
    tts_api_key: str = ""
    tts_model: str = "tts-1"
    tts_default_voice: str = "alloy"
    tts_timeout_seconds: float = 30.0


settings = Settings()  # type: ignore[call-arg]

# 配套：空字符串归一为 None——setup_tracing 以 is None 判定「禁用」，
# ci 冒烟覆盖层用 OTEL_ENDPOINT="" 显式关闭 tracing，避免空串被当端点尝试导出
if settings.otel_endpoint is not None and not settings.otel_endpoint.strip():
    settings.otel_endpoint = None
