# 🛠 DRAGON-AI 部署指南

> 这里是唯一的部署入口。README 只讲「能干什么」，**怎么跑起来全在这一页**。
> 英文：[DEPLOY.en.md](DEPLOY.en.md) · 返回：[README.md](../README.md)

---

## 一、环境要求

| 依赖 | 版本 | 用途 |
|---|---|---|
| Python | 3.11+ | 后端 |
| Node.js / pnpm | 20.12+ / 10+ | 前端构建 |
| MySQL | 8.x | 业务数据 |
| Redis | 5+（建议 7.x） | 登录态 / 限流 / 队列 |
| Nacos | 2.x+ | 注册 + 配置中心，**必须有** |
| Elasticsearch | 8.x | 知识库切片与向量索引（开知识库才需要） |
| Neo4j | 5.x | 知识图谱（开图谱增强检索才需要） |
| 阿里云 OSS / NAS | 可选 | 对象存储 / 沙箱持久卷 |
| OpenSandbox Server | 自托管（可选） | 深度探索沙箱；不开该功能可不部署 |

最小可跑组合：MySQL + Redis + Nacos。知识库、图谱、深度探索三块按需再加 ES / Neo4j / OpenSandbox。

---

## 二、新环境初始化（四步）

### 1. 建库灌种子

一份文件搞定 28 张业务表 + 角色 / 管理员 / 部门 / 菜单 / 权限点，重复执行安全（建表 `IF NOT EXISTS`、种子 `INSERT IGNORE`）：

```bash
mysql --default-character-set=utf8mb4 -h <host> -u root -p < sql/v2_init.sql
```

初始账号 `admin / Admin@123`，**首次登录后立即改密码**。

存量老库按版本跑 `sql/old/` 下的增量脚本跟上最新列与权限点。

### 2. 建 Nacos 配置

`data_id` = 服务名：`service_system` / `service_login` / `service_workflow` / `service_rag` / `service_gateway` / `service_harness`，以及 `arq_workflow` / `arq_ragflow`。内容照抄 [`sql/old/init_nacos.yaml`](../sql/old/init_nacos.yaml) 改连接信息。

三个必须注意的点：

- `arq_*` 的 `redis.url` **必须与对应服务的生产者同源**，否则任务投了没人消费；
- graphflow 不新增 `data_id`，与 ragflow 同读 `arq_ragflow` 段，只有队列名独立；
- 深度探索需要 `service_harness` 段（`opensandbox` / `agentscope` / `skills` 三小块），其中 `opensandbox.domain` 未配则该模块只告警不启动。

### 3. 起后端

六个服务 + 四条 worker 流水线，见下面「本机启动」或「Docker」。

### 4. 起前端

```bash
cd ui-ai && pnpm install && pnpm build:antd
```

产物交给 nginx，把 `/api` 反代到网关（模板见 [`docker/nginx.ui.conf.template`](../docker/nginx.ui.conf.template)）。

---

## 三、本机启动

```bash
pip install -r requirements.txt

python -m service.service_gateway.gateway      # :18000 唯一对外入口
python -m service.service_system.system        # :9001
python -m service.service_login.login          # :9004
python -m service.service_workflow.workflow    # :9003
python -m service.service_rag.rag              # :9002（需 ES + Neo4j）
python -m service.service_harness.harness      # :9005（需 OpenSandbox 沙箱服务）

# arq worker：-t 必填，四条流水线各起一个进程组（队列完全隔离）
python -m arq_tasks.run_workers -t workflow  -n 4 -p 1
python -m arq_tasks.run_workers -t ragflow   -n 2 -p 1
python -m arq_tasks.run_workers -t graphflow -n 2 -p 1
python -m arq_tasks.run_workers -t harness   -n 2 -p 1

cd ui-ai && pnpm install && pnpm dev:antd      # :5666（已配 /api → 127.0.0.1:18000）
```

`-n` 是每条流水线的进程数，`-p` 是起始端口偏移。分片数存在 Redis 而非 Nacos，所以队列监控页改完即时生效，不用重启。

---

## 四、Docker

只有一个后端镜像 + 一个前端镜像，**容器起哪个进程由注入的 `SERVICE_NAME` 决定**。

前后端拆成两个 compose：先起后端，前端错峰再 build，避免一次 `--build` 同时编译前后端打爆内存。

```bash
cp docker/.env.example docker/.env   # 填 NACOS_ADDR

docker compose -f docker/docker-compose.backend.yml up -d --build   # 6 服务 + 4 worker（+ 可选 OpenSandbox）
docker compose -f docker/docker-compose.ui.yml up -d --build        # 前端：等后端起来后再执行
# 浏览器打开 http://<host>:8080（UI_PORT）
```

两个 compose 已覆盖全部服务与四条流水线。逐容器 `docker run` 示例、环境变量（`SERVICE_NAME` / `NACOS_ADDR` / `<服务名>_port` / `ARQ_WORKERS` / `SPLIT_NUMBER` 等）细节见 [`docker/`](../docker) 与 [`scripts/`](../scripts)——容器与裸机共用同一份启动脚本。

---

## 五、深度探索沙箱（可选模块）

不启用深度探索可以完全跳过这一步。要启用，需要一台自托管的 OpenSandbox Server，以及两点准备：

- **镜像**：建议用自带网关 venv 的自制镜像（`docker/customSandboxImage.file` 就是它的 Dockerfile，已预装 node/npm、playwright 与 git 等），首建即可跳过分钟级引导；
- **持久卷**：工作区按用户挂持久卷（宿主机 NAS 目录映射到容器 `/workspace`），沙箱被服务端按最大存活时间销毁重建后产出物仍在，步骤见 [`docker/沙箱volume挂载到阿里云oss或nas步骤`](../docker/沙箱volume挂载到阿里云oss或nas步骤)。

开发环境用的 ES / Nacos / Neo4j 镜像准备说明见 [`docker/es-nacos-neo4j开发环境镜像`](../docker/es-nacos-neo4j开发环境镜像)。

---

## 六、目录结构

```
├── common/            # 公共层：app 引导 / nacos / 中间件 / 权限 / 模型 / 解析 / 存储 / 连接池，不放业务逻辑
├── service/           # 业务微服务，一服务一端口
│   ├── service_gateway/   :18000 路由转发 + 鉴权 + 限流 + AI 模型网关
│   ├── service_system/    :9001  RBAC + 模型广场 + 运营监控
│   ├── service_login/     :9004  登录注册
│   ├── service_workflow/  :9003  编排域（execution / workflow_engine / routers…）
│   ├── service_rag/       :9002  知识库：配置 / 文档 / 检索 / 图谱 / 评测 / 订阅 / 开放 API
│   └── service_harness/   :9005  深度探索：会话 / 轮次 / SSE / 沙箱文件代理 + agent（ReAct / workspace 工厂 / 技能种入）
├── arq_tasks/         # 四条流水线的 worker 配置 + 任务函数 + 多进程入口（run_workers -t …）
├── ui-ai/             # 前端 vben v5 monorepo（apps/web-antd 是实际使用的 app）
├── scripts/           # 启动脚本：容器与裸机共用同一份
├── docker/            # Dockerfile（后端）· Dockerfile.ui（前端）· compose · nginx 模板 · 沙箱镜像说明
├── sql/               # v2_init.sql（新环境唯一入口）· old/init_nacos.yaml · old/（历史增量脚本）
├── docs/              # 本文档与设计文档
└── k8s/               # 预留，尚未编写清单
```

---

## 七、运行时拓扑

```
前端 ui-ai (Vue3 + vben v5)  ── 只发 /api/**，同源代理（vite / nginx），浏览器不跨域
        │
        ▼
service_gateway :18000 ── 唯一对外入口：路由发现(Nacos) · JWT · 限流 · 审计 · x-trace-id · API Key
        │                       /api/model：OpenAI 兼容模型入口（key → 限流 → 厂商 → SSE）
        ▼
system :9001 · login :9004 · workflow :9003 · rag :9002 · harness :9005
        │                       │ 异步执行（Redis 分片队列，四条独立流水线）
        │   arq workflow · arq ragflow · arq graphflow · arq harness
        ▼
基础设施  Nacos（注册 + 全部业务配置）· MySQL · Redis · 阿里云 OSS · ES · Neo4j · OpenSandbox 云沙箱
```

**几条贯穿全局的约定**（改代码前先看一眼，能省很多坑）：

1. 一个 `create_app` 引导所有服务，依赖初始化失败会回滚 Nacos 注册；
2. 上层鉴权、底层裸查——ES / Neo4j / 存储只按服务层下发的 id 白名单裸查，自身不做权限判断；
3. 环境差异只存在于 Nacos，代码不写死连接串；
4. 存储只搬字节，换后端不改代码（文档解析在内存做，无盘化）；
5. 沙箱 manager 是**每进程一份常驻单例**，业务侧只调 `attach_workspace()` 且不释放——任何路径都不许 pause 远端沙箱（`close_all` 会连带打断别的在跑轮次）。改这块要同时重启 worker 与 API 两个进程。

---

## 八、相关文档

| 文档 | 内容 |
|---|---|
| [`sql/v2_init.sql`](../sql/v2_init.sql) | 新环境数据库初始化唯一入口 |
| [`sql/old/init_nacos.yaml`](../sql/old/init_nacos.yaml) | Nacos 配置样例（storage 段字段含义、arq 流水线同源关系） |
| [`docker/`](../docker) | 前后端 Dockerfile、compose、nginx 模板、沙箱镜像与持久卷挂载步骤 |
| [`scripts/`](../scripts) | 六个服务与四条 worker 的启动脚本（容器/裸机共用） |

---

返回 [README.md](../README.md)
