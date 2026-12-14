# Security Policy

## Supported Versions

Only the latest commit on the `main` branch receives active security fixes.

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities.

Instead, report security issues privately via GitHub Security Advisories (or contact the repository maintainers directly) with:
- A clear description of the vulnerability and potential impact
- Minimal reproduction steps or proof-of-concept
- Affected component/file paths and configuration (e.g., `ENVIRONMENT=production`, OneBot adapter, RBAC, prompt injection)

We aim to acknowledge reports within **48 hours** and provide a remediation plan or patch within **7 days** for critical issues.

## Production Security Baseline

Before exposing AI Town outside localhost, verify all of the following:
1. Set `ENVIRONMENT=production` to enable startup fail-fast secret & CORS checks.
2. Replace all default credentials (`POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `JWT_SECRET`, `ADMIN_PASSWORD`, `API_KEY`, `ONEBOT_ACCESS_TOKEN`, `ALERT_WEBHOOK_TOKEN`).
3. Configure explicit `CORS_ORIGINS` (never `*` with credentials) and terminate TLS at an upstream reverse proxy.
4. Keep `uvicorn` running with `--proxy-headers` and restrict `--forwarded-allow-ips` to your reverse proxy subnet so per-IP rate limiting reflects real client addresses.
5. Keep `/metrics` blocked on the public reverse proxy (enabled by default in `packages/frontend/nginx.conf`).
