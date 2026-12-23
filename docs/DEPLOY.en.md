# 🛠 DRAGON-AI Deployment Guide

> The single deployment entry point. The README only says *what it does* — **how to run it lives here**.
> 中文：[DEPLOY.md](DEPLOY.md) · Back: [README.en.md](../README.en.md)

---

## 1. Requirements

| Dependency | Version | Purpose |
|---|---|---|
| Python | 3.11+ | Back end |
| Node.js / pnpm | 20.12+ / 10+ | Front-end build |
| MySQL | 8.x | Business data |
| Redis | 5+ (7.x recommended) | Sessions / rate limits / queues |
| Nacos | 2.x+ | Registry + config centre, **mandatory** |
| Elasticsearch | 8.x | Knowledge-base chunks and vector index (only if the KB module is used) |
| Neo4j | 5.x | Knowledge graph (only if graph-enhanced retrieval is used) |
| Aliyun OSS / NAS | optional | Object storage / sandbox persistent volume |
| OpenSandbox Server | self-hosted (optional) | Sandbox runtime for deep exploration; not needed if the feature stays off |

Minimal working set: MySQL + Redis + Nacos. Add ES / Neo4j / OpenSandbox only for the knowledge-base, graph and deep-exploration modules.

---

## 2. Initialising a fresh environment (four steps)

### 2.1 Create the schema and seed data

One file covers 28 business tables plus role / admin / department / menu / permission seeds, and is safe to re-run (`CREATE TABLE IF NOT EXISTS`, every seed is `INSERT IGNORE`):

```bash
mysql --default-character-set=utf8mb4 -h <host> -u root -p < sql/v2_init.sql
```

Initial account `admin / Admin@123` — **change the password right after the first login**.
For an existing database, run the incremental scripts under `sql/old/` by version to catch up on columns and permission points.

### 2.2 Create the Nacos configs

One `data_id` per service name: `service_system` / `service_login` / `service_workflow` / `service_rag` / `service_gateway` / `service_harness`, plus `arq_workflow` / `arq_ragflow`. Copy [`sql/old/init_nacos.yaml`](../sql/old/init_nacos.yaml) and change the connection details.

Three things that must be right:

- every `arq_*` `redis.url` **must share the producer service's Redis**, otherwise jobs are enqueued but never consumed;
- graphflow adds no new `data_id` — it reads the `arq_ragflow` section, only the queue name is separate;
- deep exploration needs the `service_harness` section (`opensandbox` / `agentscope` / `skills`); if `opensandbox.domain` is unset the module logs a warning and stays off instead of blocking start-up.

### 2.3 Start the back end

Six services plus the four worker pipelines — see "Running locally" or "Docker" below.

### 2.4 Start the front end

```bash
cd ui-ai && pnpm install && pnpm build:antd
```

Serve the static output with nginx and proxy `/api` to the gateway (template: [`docker/nginx.ui.conf.template`](../docker/nginx.ui.conf.template)).

---

## 3. Running locally

```bash
pip install -r requirements.txt

python -m service.service_gateway.gateway      # :18000 the single external entry
python -m service.service_system.system        # :9001
python -m service.service_login.login          # :9004
python -m service.service_workflow.workflow    # :9003
python -m service.service_rag.rag              # :9002 (needs ES + Neo4j)
python -m service.service_harness.harness      # :9005 (needs an OpenSandbox server)

# arq workers: -t is required, one process group per pipeline (fully separated queues)
python -m arq_tasks.run_workers -t workflow  -n 4 -p 1
python -m arq_tasks.run_workers -t ragflow   -n 2 -p 1
python -m arq_tasks.run_workers -t graphflow -n 2 -p 1
python -m arq_tasks.run_workers -t harness   -n 2 -p 1

cd ui-ai && pnpm install && pnpm dev:antd      # :5666 (already proxies /api → 127.0.0.1:18000)
```

`-n` is the process count per pipeline, `-p` the starting port offset. The shard count lives in Redis rather than Nacos, so resizing from the queue monitor page takes effect immediately without a restart.

---

## 4. Docker

One back-end image + one front-end image; **which process a container runs is decided by the injected `SERVICE_NAME`**.

Two compose files on purpose: bring the back end up first, then build/run the front end, so a single `--build` never compiles both at once and OOMs the host.

```bash
cp docker/.env.example docker/.env   # fill in NACOS_ADDR

docker compose -f docker/docker-compose.backend.yml up -d --build   # 6 services + 4 workers (+ optional OpenSandbox)
docker compose -f docker/docker-compose.ui.yml up -d --build        # front end, after the back end is up
# open http://<host>:8080 (UI_PORT)
```

The compose files already cover every service and all four pipelines. Per-container `docker run` examples, environment variables (`SERVICE_NAME` / `NACOS_ADDR` / `<service_name>_port` / `ARQ_WORKERS` / `SPLIT_NUMBER`, …) and start-up script details live in [`docker/`](../docker) and [`scripts/`](../scripts) — containers and bare metal share the same scripts.

---

## 5. Deep-exploration sandbox (optional module)

Skip this entirely if deep exploration stays off. To enable it you need a self-hosted OpenSandbox Server, plus two preparations:

- **Image**: [`docker/customSandboxImage.file`](../docker/customSandboxImage.file) is the Dockerfile of a custom image that already ships the gateway venv (plus node/npm, playwright and git), so the first build skips the minute-long bootstrap;
- **Persistent volume**: the workspace mounts a per-user persistent volume (a host NAS directory mapped to the container's `/workspace`), so deliverables survive even after the server destroys and rebuilds the sandbox on its max-lifetime limit — steps in [`docker/沙箱volume挂载到阿里云oss或nas步骤`](../docker/沙箱volume挂载到阿里云oss或nas步骤).

Notes on the dev images for ES / Nacos / Neo4j: [`docker/es-nacos-neo4j开发环境镜像`](../docker/es-nacos-neo4j开发环境镜像).

---

## 6. Project layout

```
├── common/            # shared layer: app bootstrap / nacos / middleware / permission / model / parser / storage / pools
├── service/           # business micro-services, one port each
│   ├── service_gateway/   :18000 routing + auth + rate limit + AI model gateway
│   ├── service_system/    :9001  RBAC + model square + ops monitors
│   ├── service_login/     :9004  login / register
│   ├── service_workflow/  :9003  orchestration (execution / workflow_engine / routers…)
│   ├── service_rag/       :9002  knowledge base: configs / docs / retrieval / graph / eval / subscriptions / open API
│   └── service_harness/   :9005  deep exploration: sessions/turns/SSE/sandbox file proxy + agent (ReAct / workspace factory / skill seeding)
├── arq_tasks/         # worker settings for all four pipelines + task functions + multi-process launcher
├── ui-ai/             # front end, vben v5 monorepo (apps/web-antd is the one we ship)
├── scripts/           # start-up scripts, shared by containers and bare metal
├── docker/            # Dockerfile (back end) · Dockerfile.ui (front end) · compose · nginx template · sandbox image notes
├── sql/               # v2_init.sql (the only fresh-install entry) · old/init_nacos.yaml · old/ (historical incrementals)
├── docs/              # this guide plus design docs
└── k8s/               # reserved, no manifests yet
```

---

## 7. Runtime topology

```
Front end ui-ai (Vue3 + vben v5)  ── only calls /api/**, same-origin via vite/nginx, no CORS
        │
        ▼
service_gateway :18000 ── the single external entry: Nacos discovery · JWT · rate limit · audit · x-trace-id · API key
        │                       /api/model: OpenAI-compatible entry (key → quota → vendor → SSE)
        ▼
system :9001 · login :9004 · workflow :9003 · rag :9002 · harness :9005
        │                       │ async execution (Redis sharded queue, four independent pipelines)
        │   arq workflow · arq ragflow · arq graphflow · arq harness
        ▼
Infra  Nacos (registry + all business config) · MySQL · Redis · Aliyun OSS · ES · Neo4j · OpenSandbox
```

**Conventions that run through the codebase** (read them before touching code, they save hours):

1. one `create_app` bootstraps every service, rolling back the Nacos registration if a dependency fails to initialise;
2. authorise at the top, query raw at the bottom — ES / Neo4j / storage only query by the id allow-list handed down and never make permission decisions;
3. environment differences exist only in Nacos, no connection string in code;
4. storage moves bytes only, so swapping backends changes no code (parsing happens in memory);
5. the sandbox manager is **one long-lived singleton per process**; business code only calls `attach_workspace()` and never releases — no code path may pause a remote sandbox (`close_all` would interrupt other running turns). Changes here require restarting both the worker and the API process.

---

## 8. Further reading

| Document | Content |
|---|---|
| [`sql/v2_init.sql`](../sql/v2_init.sql) | The only database initialisation entry for a fresh environment |
| [`sql/old/init_nacos.yaml`](../sql/old/init_nacos.yaml) | Nacos config sample (what every `storage:` field means and how the arq pipelines stay in sync) |
| [`docker/`](../docker) | Front/back Dockerfiles, compose files, nginx template, sandbox image & persistent-volume steps |
| [`scripts/`](../scripts) | Start-up scripts for the six services and four workers (shared by containers and bare metal) |

---

Back to [README.en.md](../README.en.md)
