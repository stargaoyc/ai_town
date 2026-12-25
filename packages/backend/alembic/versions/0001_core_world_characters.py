"""Domain 1: 核心基础设施、世界演化、角色档案与实时状态。

合并原开发期 0001–0028 中属于世界与角色底座的全部终态结构：
- 扩展：pgvector（PG18 原生内建 uuidv7()，不含已淘汰的 pg_trgm）
- 通用触发器函数：update_updated_at()
- 表：characters / character_states / character_state_history / action_records /
      world_events / world_snapshots / outbox_events
- 分区助手：pre_create_partitions(months_ahead)

Revision ID: 0001_core_world_characters
Revises:
Create Date: 2026-12-22
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001_core_world_characters"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. 向量扩展（uuidv7 由 PG18 内建提供）
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    # 2. 通用 updated_at 自动维护触发器函数
    op.execute(
        """
        CREATE OR REPLACE FUNCTION update_updated_at()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )

    # 3. characters（角色静态档案）
    op.execute(
        """
        CREATE TABLE characters (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            name VARCHAR(100) NOT NULL,
            age INTEGER,
            occupation VARCHAR(100),
            traits JSONB NOT NULL DEFAULT '{}'::jsonb,
            backstory TEXT,
            avatar_url VARCHAR(500),
            voice_preset VARCHAR(100),
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_characters_updated_at
        BEFORE UPDATE ON characters
        FOR EACH ROW EXECUTE FUNCTION update_updated_at()
        """
    )

    # 4. character_states（角色实时权威状态 + 连续二维情绪 + 乐观锁）
    op.execute(
        """
        CREATE TABLE character_states (
            character_id UUID PRIMARY KEY REFERENCES characters(id) ON DELETE CASCADE,
            location VARCHAR(50),
            stamina INTEGER NOT NULL DEFAULT 80,
            satiety INTEGER NOT NULL DEFAULT 60,
            mood VARCHAR(20),
            mood_valence DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            mood_arousal DOUBLE PRECISION NOT NULL DEFAULT 0.35,
            money INTEGER NOT NULL DEFAULT 500,
            inventory JSONB NOT NULL DEFAULT '{}'::jsonb,
            current_action JSONB,
            action_ends_at TIMESTAMPTZ,
            phone_battery INTEGER NOT NULL DEFAULT 75,
            social_energy INTEGER NOT NULL DEFAULT 60,
            version INTEGER NOT NULL DEFAULT 1,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        ) WITH (fillfactor = 85)
        """
    )
    op.execute(
        """
        ALTER TABLE character_states SET (
            autovacuum_vacuum_scale_factor = 0.05,
            autovacuum_analyze_scale_factor = 0.02
        )
        """
    )
    op.execute(
        """
        CREATE INDEX idx_char_states_location
        ON character_states (location)
        WHERE location IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_character_states_updated_at
        BEFORE UPDATE ON character_states
        FOR EACH ROW EXECUTE FUNCTION update_updated_at()
        """
    )

    # 5. character_state_history（状态趋势历史，按月 RANGE 分区 + DEFAULT 兜底）
    op.execute(
        """
        CREATE TABLE character_state_history (
            id UUID NOT NULL DEFAULT uuidv7(),
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            location VARCHAR(50),
            stamina INTEGER NOT NULL,
            satiety INTEGER NOT NULL,
            mood VARCHAR(20),
            money INTEGER NOT NULL,
            phone_battery INTEGER NOT NULL,
            social_energy INTEGER NOT NULL,
            action_id VARCHAR(100),
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
        ) PARTITION BY RANGE (recorded_at)
        """
    )
    op.execute(
        """
        CREATE TABLE character_state_history_default
        PARTITION OF character_state_history DEFAULT
        """
    )
    op.execute("CREATE INDEX idx_csh_char_time ON character_state_history (character_id, recorded_at)")

    # 6. action_records（行为审计与回放日志，按月 RANGE 分区 + DEFAULT 安全兜底）
    op.execute(
        """
        CREATE TABLE action_records (
            id UUID NOT NULL DEFAULT uuidv7(),
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            action_id VARCHAR(100) NOT NULL,
            action_name VARCHAR(100) NOT NULL,
            params JSONB,
            reason TEXT,
            result TEXT,
            duration_minutes INTEGER NOT NULL,
            location VARCHAR(50),
            related_characters UUID[] NOT NULL DEFAULT ARRAY[]::UUID[],
            timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (id, timestamp)
        ) PARTITION BY RANGE (timestamp)
        """
    )
    op.execute(
        """
        CREATE TABLE action_records_default
        PARTITION OF action_records DEFAULT
        """
    )
    op.execute("CREATE INDEX idx_action_char_time ON action_records (character_id, timestamp DESC)")
    op.execute("CREATE INDEX idx_ar_action ON action_records (action_id)")
    op.execute("CREATE INDEX idx_ar_params ON action_records USING gin (params jsonb_path_ops)")

    # 7. world_events（世界差分事件溯源，UNIQUE 幂等约束）
    op.execute(
        """
        CREATE TABLE world_events (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            tick_id BIGINT NOT NULL,
            event_type VARCHAR(30) NOT NULL,
            event_key VARCHAR(100) NOT NULL DEFAULT 'default',
            payload JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_world_events_tick_type_key UNIQUE (tick_id, event_type, event_key)
        )
        """
    )
    op.execute("CREATE INDEX idx_world_events_tick ON world_events (tick_id)")
    op.execute("CREATE INDEX idx_world_events_type_time ON world_events (event_type, created_at)")
    op.execute("CREATE INDEX idx_world_events_created_at ON world_events (created_at)")

    # 8. world_snapshots（冷启动全量世界快照）
    op.execute(
        """
        CREATE TABLE world_snapshots (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            tick_id BIGINT NOT NULL,
            world_time TIMESTAMPTZ,
            weather VARCHAR(20),
            locations JSONB,
            resources JSONB,
            active_events JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX idx_world_tick ON world_snapshots (tick_id)")

    # 9. outbox_events（Transactional Outbox 跨平面事件中继）
    op.execute(
        """
        CREATE TABLE outbox_events (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            event_type VARCHAR(80) NOT NULL,
            aggregate_type VARCHAR(50) NOT NULL,
            aggregate_id VARCHAR(100) NOT NULL,
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            published_at TIMESTAMPTZ
        )
        """
    )
    op.execute(
        """
        CREATE INDEX idx_outbox_unpublished
        ON outbox_events (created_at)
        WHERE published_at IS NULL
        """
    )
    op.execute("CREATE INDEX idx_outbox_aggregate ON outbox_events (aggregate_type, aggregate_id)")

    # 10. 月度分区预创建函数（大规模部署开启 PARTITION_SCHEDULER_ENABLED 后自动续建）
    op.execute(
        """
        CREATE OR REPLACE FUNCTION pre_create_partitions(months_ahead INT DEFAULT 3)
        RETURNS VOID AS $$
        DECLARE
            i INT;
            target_month DATE;
            partition_name TEXT;
            start_date TIMESTAMPTZ;
            end_date TIMESTAMPTZ;
        BEGIN
            FOR i IN 0..months_ahead LOOP
                target_month := date_trunc('month', CURRENT_TIMESTAMP + (i || ' months')::interval)::date;
                start_date := target_month::timestamptz;
                end_date := (target_month + INTERVAL '1 month')::timestamptz;

                partition_name := 'action_records_' || to_char(target_month, 'YYYY_MM');
                IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname = partition_name) THEN
                    BEGIN
                        EXECUTE format(
                            'CREATE TABLE %I PARTITION OF action_records FOR VALUES FROM (%L) TO (%L)',
                            partition_name, start_date, end_date
                        );
                    EXCEPTION
                        WHEN undefined_table OR duplicate_table OR check_violation THEN
                            NULL;
                    END;
                END IF;

                partition_name := 'character_state_history_' || to_char(target_month, 'YYYY_MM');
                IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname = partition_name) THEN
                    BEGIN
                        EXECUTE format(
                            'CREATE TABLE %I PARTITION OF character_state_history FOR VALUES FROM (%L) TO (%L)',
                            partition_name, start_date, end_date
                        );
                    EXCEPTION
                        WHEN undefined_table OR duplicate_table OR check_violation THEN
                            NULL;
                    END;
                END IF;
            END LOOP;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    # 建库时预创建当月与未来 6 个月分区，开发期关闭调度器亦可平稳运行
    op.execute("SELECT pre_create_partitions(6)")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS pre_create_partitions(INT)")
    op.execute("DROP TABLE IF EXISTS outbox_events CASCADE")
    op.execute("DROP TABLE IF EXISTS world_snapshots CASCADE")
    op.execute("DROP TABLE IF EXISTS world_events CASCADE")
    op.execute("DROP TABLE IF EXISTS action_records CASCADE")
    op.execute("DROP TABLE IF EXISTS character_state_history CASCADE")
    op.execute("DROP TABLE IF EXISTS character_states CASCADE")
    op.execute("DROP TABLE IF EXISTS characters CASCADE")
    op.execute("DROP FUNCTION IF EXISTS update_updated_at()")
