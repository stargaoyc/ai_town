## Summary

<!-- Explain what this PR changes and why. Link related issue or RFC. -->

## Type of Change

- [ ] Bug fix
- [ ] New feature
- [ ] Refactor / architecture improvement
- [ ] Documentation / config

## Checklist

- [ ] Backend lint & format pass (`uv run ruff check src/ tests/` & `uv run ruff format --check src/ tests/`)
- [ ] Backend strict typecheck passes (`uv run mypy src/ tests/`)
- [ ] Backend tests pass (`uv run pytest`)
- [ ] OpenAPI contract & frontend generated types synced (`export_openapi.py` & `pnpm gen:api`) if API changed
- [ ] Frontend lint, typecheck, and tests pass (`pnpm run lint && pnpm run typecheck && pnpm run test:run && pnpm run build`)
- [ ] No secrets, `.env`, or runtime data committed
