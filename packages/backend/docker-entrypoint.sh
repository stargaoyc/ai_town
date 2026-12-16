#!/bin/sh
# 启动前通过 PostgreSQL advisory lock 协调执行数据库迁移（RUN_MIGRATIONS=1 默认），
# 确保多副本同时启动时不发生并发 DDL/DML 竞态。
set -e

if [ "${RUN_MIGRATIONS:-1}" = "1" ]; then
    echo "[entrypoint] running alembic upgrade head (advisory-lock coordinated)..."
    python -m scripts.migrate_with_lock
else
    echo "[entrypoint] RUN_MIGRATIONS=0, skipping migrations"
fi

if [ "${AUTO_SEED_DEMO:-0}" = "1" ]; then
    echo "[entrypoint] seeding demo characters if empty..."
    python -m scripts.seed_demo || true
fi

exec "$@"
