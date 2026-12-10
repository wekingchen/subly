# Subly · 你的自托管续费雷达

Self-hosted subscription / renewal radar with built-in **SQLite** (zero-config), Chinese UI, **Telegram + Bark + signed Webhook** reminders, multi-user approval, service icon library, backups, and real-time logs.

你的自托管续费雷达：集中管理订阅、域名、VPS、保号套餐与提醒通道，内置 **SQLite** 零配置，支持 **Telegram + Bark + Webhook** 多通道提醒、注册审核、服务图标库、备份恢复与实时日志。

- **Source / 源码**: `<your-repo-url>`
- **Image / 镜像**: `<your-dockerhub-namespace>/subly:latest` 或 `ghcr.io/<your-github-username>/subly:latest`

> Built-in SQLite, no external database needed. Persist `/app/data` to keep the SQLite DB, uploaded icons, and built-in icon-library cache.
> 内置 SQLite，无需外部数据库。请持久化 `/app/data`，其中包含 SQLite 数据库、上传图标和内置图标库缓存。

## Quick start / 快速开始

```bash
docker run -d --name subly \
  -p 8842:8000 \
  -e JWT_SECRET="$(openssl rand -hex 32)" \
  -e ADMIN_USERNAME=admin \
  -e ADMIN_PASSWORD='please-change-this-admin-password' \
  -e ADMIN_EMAIL=admin@example.com \
  -e TZ=Asia/Shanghai \
  -v subly_data:/app/data \
  --restart unless-stopped \
  <your-dockerhub-namespace>/subly:latest
```

Then open `http://<host>:8842` and log in with the initial admin account — no setup wizard needed.

启动后打开 `http://<host>:8842`，使用初始管理员账号登录即可，无需安装向导。

API docs / Swagger UI: `http://<host>:8842/docs`.

## docker-compose

```yaml
services:
  app:
    image: <your-dockerhub-namespace>/subly:latest
    container_name: subly
    restart: unless-stopped
    environment:
      JWT_SECRET: please-change-this-to-a-random-secret
      AUTH_COOKIE_SECURE: "false" # HTTPS reverse proxy: true; direct HTTP: false
      ALLOW_INSECURE_DEFAULTS: "false"
      TZ: Asia/Shanghai
      ADMIN_USERNAME: admin
      ADMIN_PASSWORD: please-change-this-admin-password
      ADMIN_EMAIL: admin@example.com
      REQUIRE_ADMIN_APPROVAL: "true"
      REMINDER_SCAN_TIME: "09:00"
      LOG_LEVEL: INFO
      SLOW_REQUEST_MS: "1000"
      EXCHANGE_API_BASE: USD
      EXCHANGE_API_URL: https://open.er-api.com/v6/latest/
      EXCHANGE_API_KEY: ""
      TELEGRAM_BOT_TOKEN: ""
      ICON_FETCH_ENABLED: "true"
      ICON_FETCH_GOOGLE_ENABLED: "true"
      ICON_FETCH_TIMEOUT_S: "2.0"
      ICON_FETCH_MAX_BYTES: "262144"
      ICON_FETCH_CONCURRENCY: "6"
      ICON_FETCH_SVG_ENABLED: "true"
      # Optional SMTP email verification / 可选注册邮箱验证：
      # SMTP_HOST: "smtp.example.com"
      # SMTP_PORT: "587"
      # SMTP_USER: ""
      # SMTP_PASSWORD: ""
      # SMTP_FROM: "noreply@example.com"
      # SMTP_TLS: "true"
      # Add after the first successful login if you bind-mount a host directory
      # for /app/data (e.g. on a NAS): a startup that cannot find the database
      # file then refuses to start instead of creating a new one in an empty
      # directory, and the database is only ever opened, never created.
      # Leave unset on a fresh deployment. DB_PATH must then be a plain file
      # path: an existing instance whose DB_PATH is a SQLite URI (file:... with
      # uri=true) or empty must change DB_PATH before enabling this. An
      # explicit :memory: database still starts, but holds no data on disk.
      # DATA_INITIALIZED: "true"
    volumes:
      - subly_data:/app/data
    ports:
      - "8842:8000"
volumes:
  subly_data:
```

## Environment variables / 环境变量

| Var | Description |
|-----|-------------|
| `JWT_SECRET` | **Required.** Random secret for auth tokens. Empty, placeholder, or shorter than 32 characters is rejected at startup. |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` / `ADMIN_EMAIL` | Initial admin account created on first boot; the initial password must be at least 12 characters and not a known default. Existing admins are never reset from env. |
| `ALLOW_INSECURE_DEFAULTS` | Default `false`. Local demos only; never enable on an internet-facing deployment. |
| `FORWARDED_ALLOW_IPS` | Trusted reverse-proxy IP/CIDR for Uvicorn proxy headers. Never use `*` when the app port is directly exposed to untrusted clients. |
| `TZ` | Timezone, e.g. `Asia/Shanghai`. |
| `DB_PATH` | SQLite file path, default `data/subly.db`. Usually keep the default inside `/app/data`. An empty value means an in-memory database that is never written to disk. It must be a plain file path once `DATA_INITIALIZED` is set (see the next row). / SQLite 数据库文件路径，默认 `data/subly.db`，一般保持在 `/app/data` 下。留空表示内存数据库，数据不会写入磁盘；设置 `DATA_INITIALIZED` 后必须是普通文件路径（见下一行）。 |
| `DATA_INITIALIZED` | Optional. Declares "this instance already has data". When set to `true`, a startup that cannot find the database file refuses to start (and logs `DATA_INITIALIZED 已设置但找不到数据库文件`) instead of creating a new database in an empty directory. Recommended for existing instances that bind-mount a host path (common on NAS), where storage may come up later than the container after a host reboot. Leave it unset on a fresh deployment and add it after the first successful login. An unrecognized non-empty value fails startup before database initialization. Limits: it checks that the file exists before starting and then only ever opens an existing database, but it does not check whose data is inside, so it does not recognise a database left in the directory by an earlier mis-started boot, and it does not repair damage already done or replace backups. It also requires `DB_PATH` to be a plain file path: an existing instance whose `DB_PATH` is a SQLite URI (`file:` with `uri=true`, which works normally without this variable) cannot enable this variable until `DB_PATH` is changed to a plain path, and an empty `DB_PATH` is refused as well. An explicit in-memory database (`:memory:`) is still allowed, but it holds no data on disk, so this variable does nothing for it — a successful start with `:memory:` does not mean your data is protected. Retrying on failure needs both a restart policy such as `unless-stopped` and Subly actually running with a single worker and auto-reload off. What decides this is how Subly really runs, not whether the start command was overridden: more than one worker or auto-reload on means a failed startup does not exit the container, so the restart policy never fires. This can come from the start arguments (`--workers 2`, `--reload`) or, without touching the start command at all, from environment variables: uvicorn's own `UVICORN_WORKERS` and `UVICORN_RELOAD`, and `WEB_CONCURRENCY`. For the worker count the priority is start arguments, then `UVICORN_WORKERS`, then `WEB_CONCURRENCY` (read only when neither of the first two is given) — so `--workers 1` in the start command wins over `WEB_CONCURRENCY=2`. With the image's default start command all three of those environment variables take effect. / 可选。声明「本实例已有数据」：设为 `true` 后，启动时找不到数据库文件则拒绝启动（日志输出 `DATA_INITIALIZED 已设置但找不到数据库文件`），不在空目录里新建数据库。用宿主机路径挂载数据目录的已有实例建议设置；新部署先不设置，首次登录成功后再加。不识别的非空值会在建库前报错。限制：启动时预检数据库文件是否存在，之后只打开已存在的库、绝不新建；但它不核对数据库里是不是你的数据，识别不出目录里残留的库，也不能修复已经发生的问题、不替代备份。它还要求 `DB_PATH` 是普通文件路径：已有实例的 `DB_PATH` 如果是 SQLite URI（`file:` 开头并带 `uri=true`，不设本变量时可以正常使用），要先把 `DB_PATH` 改成普通路径再开启本变量；`DB_PATH` 留空同样会被拒绝。显式写 `:memory:`（内存数据库）仍会放行，但数据不落在磁盘上，本变量对它不起作用——用 `:memory:` 启动成功不代表你的数据受到了保护。自动重试需要同时满足两个条件：容器带自动重启策略（如 `unless-stopped`），并且 Subly 实际以单个 worker、关闭自动重载的方式运行。决定这一点的是 Subly 实际怎么运行，而不是启动命令有没有被覆盖：worker 数大于 1 或开启自动重载时，启动失败容器不会退出，重启策略不会触发。这既可能来自启动参数（`--workers 2`、`--reload`），也可能在启动命令原封不动的情况下来自环境变量：uvicorn 自己的 `UVICORN_WORKERS`、`UVICORN_RELOAD`，以及 `WEB_CONCURRENCY`。worker 数的优先级是启动参数 > `UVICORN_WORKERS` > `WEB_CONCURRENCY`（只有前两者都没给时才读）——例如启动命令里写了 `--workers 1`，环境里的 `WEB_CONCURRENCY=2` 就不生效。按镜像默认的启动命令部署时，这三个环境变量都会生效。 |
| `REMINDER_SCAN_TIME` | Daily renewal scan time, e.g. `09:00`. |
| `REQUIRE_ADMIN_APPROVAL` | Whether new registrations require admin approval. Default `true`. |
| `APP_PUBLIC_URL` | Public Subly address, e.g. `https://subly.example.com`; used for private iCal feed URLs, Bark test-push links, and device-reachable uploaded/built-in subscription icons. Real renewal click-through still uses the subscription's own `url`. |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_FROM` / `SMTP_TLS` | Optional SMTP settings for registration email verification. |
| `TELEGRAM_BOT_TOKEN` | Declared but not used in sending; configure Telegram Bot Token, Chat ID, API reverse proxy, and HTTP proxy per user in the web Settings page. |
| `EXCHANGE_API_BASE` / `EXCHANGE_API_URL` / `EXCHANGE_API_KEY` | Exchange-rate source and optional API key. |
| `LOG_LEVEL` | Backend log level. Default `INFO`. Logs go to stdout / `docker logs`. |
| `SLOW_REQUEST_MS` | Requests slower than this threshold emit `slow_request` warnings. Default `1000`. |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | Access token lifetime. Default `60`. |
| `REFRESH_TOKEN_EXPIRE_DAYS` | Refresh token lifetime. Default `14`. |
| `AUTH_COOKIE_NAME` | HttpOnly refresh cookie name. Default `subly_refresh`. |
| `AUTH_COOKIE_SECURE` | Set `true` behind HTTPS; keep `false` for direct HTTP LAN access. |
| `AUTH_COOKIE_SAMESITE` | Refresh cookie SameSite policy. Default `lax`. |
| `ICON_FETCH_ENABLED` | Enable on-demand favicon downloads for the built-in icon library. Default `true`. |
| `ICON_FETCH_GOOGLE_ENABLED` | Enable Google favicon provider. Disable it if your network cannot reach Google. Default `true`. |
| `ICON_FETCH_TIMEOUT_S` | Per-attempt icon fetch timeout in seconds. Default `2.0`. |
| `ICON_FETCH_MAX_BYTES` | Maximum icon download size in bytes. Default `262144`. |
| `ICON_FETCH_CONCURRENCY` | Cold-cache favicon download concurrency. Default `6`. |
| `ICON_FETCH_SVG_ENABLED` | Accept and sanitize remote SVG favicons. Default `true`. |

Authentication tokens use PyJWT with an internal HS256-only allowlist; the algorithm is not configurable. Authentication endpoints use an in-memory rate limit for the default single-worker deployment. SMTP delivery failures do not leave a reserved username/email; expired pending registrations can restart with the same username, email, and password. Disabled, unapproved, or unverified users cannot continue with existing access/refresh tokens. Browser access tokens stay in memory, refresh tokens use an HttpOnly cookie backed by one-time server-side refresh sessions, replayed/ logged-out tokens are rejected, legacy localStorage tokens migrate once, wildcard CORS is removed, and HTML responses carry CSP/security headers.

认证令牌使用 PyJWT，代码内仅允许 HS256 且不暴露算法配置；认证入口按默认单 worker 部署使用内存限流；SMTP 发送失败不会占用用户名/邮箱，验证码过期后可用相同注册信息重新获取，禁用、未审核或未验证用户的现有 Access/Refresh Token 也会被拒绝。浏览器 Access Token 仅驻留内存，Refresh Token 使用 HttpOnly Cookie 与一次性服务端 session，刷新后的旧 token 和 logout 后 token 均不可重放；旧 localStorage Token 首次加载后自动迁移并删除。同源部署不开放 wildcard CORS，HTML 响应带 CSP 与通用安全头。

Configure Bark Device Key, server, sound, group, and optional non-negative TTL in the web Settings page. On iOS 15+, renewal pushes can use each subscription's image icon. Absolute HTTP(S) icons work directly; uploaded and built-in icons need `APP_PUBLIC_URL` set to an address reachable by the receiving device. Missing or unusable icons are omitted, and real renewal click-through still uses the subscription's own `url`.

请在网页「设置」里配置 Bark Device Key、服务器、提示音、分组与 TTL。iOS 15+ 的真实续费提醒可显示订阅图片图标：绝对 HTTP(S) 图标可直接使用；上传图标和内置图标需要配置接收设备可访问的 `APP_PUBLIC_URL`。图标不可用时仍正常推送并使用 Bark 默认图标，真实提醒点击地址继续使用订阅自身 `url`。

设置页也可生成私有 iCal 订阅链接。公网云日历需要可访问的 HTTPS `APP_PUBLIC_URL`；链接等同访问凭据，只在生成/重置时显示一次，重置或撤销后旧链接立即失效。生产构建支持 PWA 安装，离线缓存仅包含静态离线页和品牌图标，不包含账户、订阅或 API 数据。

## Volumes / 数据卷

- `/app/data` — SQLite database file, uploaded icons, and built-in icon-library cache. **Persist this directory.** The entrypoint repairs ownership of legacy root-owned volume contents, then immediately drops to UID/GID `10001` for Uvicorn. Named volumes and bind mounts are supported when the host filesystem allows ownership changes. Run with the default entrypoint (root repairs then drops to `10001`) or with `user: "10001:10001"`; any other non-root UID is rejected at startup.

Required schema migrations fail fast instead of starting with a partial database structure. Pull requests run backend/frontend tests, lint, builds, Compose validation, and blocking dependency audits; any known Python vulnerability, dependency-resolution failure, or High/Critical npm finding fails verification. Main/tag/manual release runs build amd64/arm64 archives once, scan those exact artifacts with a Trivy gate for fixable High/Critical findings, run Chromium smoke tests, then publish the same artifacts. Release tags must point into main history and publish only their version tag, so tagging an older commit cannot roll back `latest`. To keep the repository on a single `main` branch, automated Dependabot version-update pull requests are disabled. Python, npm, GitHub Actions, and base-image upgrades are planned manually, while release-image Trivy scans continue to cover fixable High/Critical vulnerabilities.

必需结构迁移失败会直接停止启动，避免半迁移运行。PR 运行后端/前端测试、lint、构建、Compose 校验与阻断式依赖审计；任何已知 Python 漏洞、依赖解析失败或 High/Critical npm 漏洞都会使验证失败；main/tag/手动发布才分别构建 amd64/arm64 归档，对同一批产物执行可修复 High/Critical 的 Trivy 门禁与 Chromium smoke，通过后直接发布而不二次重建。发布 tag 必须指向 `main` 历史且只写对应版本 tag，给旧提交补 tag 不会回滚 `latest`。为保持仓库只存在 `main`，不启用 Dependabot 自动 version-update PR；Python、npm、GitHub Actions 与基础镜像升级统一人工规划，发布产物继续由 Trivy 覆盖可修复的 High/Critical 漏洞。

## Features / 功能

- Multi-user auth, registration, SMTP email verification, admin approval, account enable/disable, admin role management.
- Recurring and one-time subscriptions with plan, notes, remark, URL, VPS IP fields, bundles, family members, calendar visibility, sorting, and per-subscription reminder days.
- Credit card repayment reminders: manage multiple cards with statement day, planned due day, and reminder rules only — no card numbers, CVV, expiry, or banking credentials. Month-end-anchored dates feed the shared renewal + repayment calendar, private iCal, and the same Telegram/Bark/Webhook reliable delivery; messages state planned dates only and defer to the bank statement.
- Telegram + Bark + HMAC-SHA256 signed Webhook reminders backed by a reliable Outbox, automatic retry/dead-letter handling, stable Webhook Delivery IDs, attempt history, and admin scan-to-enqueue.
- Dashboard, calendar, reports, multi-currency, live FX refresh, Chinese UI, and 5 themes.
- Built-in service management with multi-category service library, favicon cache, SVG sanitization, visible fallback icons, and prewarm tasks.
- Per-user backup/restore and admin full-site backup/restore.
- Real-time activity logs and stdout request logs.
- Built-in SQLite, zero config, Docker/NAS friendly.

## License

MIT License
