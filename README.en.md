<div align="center">

<img src="docs/logo.png" width="160" alt="DRAGON-AI logo" />

# DRAGON-AI

**An open-source, enterprise-grade AI middle platform — the "cloud AI workbench" experience, running inside your own data centre.**

Model gateway · Knowledge RAG · Knowledge graph · Workflow orchestration · An agent that really runs code · Enterprise permission governance · Local/cloud dual-mode desktop app

[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Demo](https://img.shields.io/badge/Live_demo-viewer%20%2F%20viewer-FF6A00)](http://8.146.233.56:12345)
[![Desktop](https://img.shields.io/badge/Desktop-DRAGON--AI--DESKTOP-1F6FEB)](https://github.com/Anton2025-11-06/DRAGON-AI-DESKTOP)
[![Stars](https://img.shields.io/github/stars/Anton2025-11-06/DRAGON-AI?style=social)](https://github.com/Anton2025-11-06/DRAGON-AI)
[![Gitee](https://img.shields.io/badge/Gitee-faster_in_China-C71D23)](https://gitee.com/Anton2022/dragon-ai)

<br/>

### 👉 **[ Cloud demo — nothing to install ](http://8.146.233.56:12345)**

User `viewer` · Password `viewer` · a read-only demo account, poke around freely

### 💻 **[ DRAGON-AI Desktop · local & cloud dual-mode desktop workbench ](https://github.com/Anton2025-11-06/DRAGON-AI-DESKTOP)**

Apache-2.0 · same account as the cloud, capabilities shared

[中文](README.md) / [English](README.en.md)

</div>

> In one line: **Dify's orchestration + RAGFlow's knowledge base + a WorkBuddy-style sandboxed agent + the enterprise permission layer none of them have** — one workspace, one account system, one ACL engine.
>
> And now there is a desktop app too: **the same agent runtime on your own machine — local & cloud dual mode, one click apart, fully wired into the cloud** (see the DRAGON-AI Desktop section below).

---

## ⚡ 30 seconds of numbers

**6** business services ｜ **4** non-preempting execution pipelines ｜ **21** workflow node types ｜ **12** model capabilities × **3** providers ｜ **4** agent collaboration modes ｜ **5** MCP auth flavours ｜ **7** resource types sharing one ACL engine ｜ **5** RAGAS retrieval metrics ｜ **28** tables created by a single SQL file

---

## 🔥 What it does for you

- 🤖 **Give it a sentence, get a deliverable back** — the deep-exploration agent installs dependencies, writes code, runs commands and looks things up inside **a cloud sandbox that belongs to you alone**; reports and data files land in the workspace on the right, click to preview or download.
- 📚 **Turn company documents into answers with citations** — document / image-text / audio-video knowledge bases, hybrid retrieval over BM25 + dense vectors + rerank + graph, and **the retrieval itself can be scored** (five built-in RAGAS metrics).
- 🔁 **Freeze a cross-department process into an API** — a visual canvas with 21 node types, including a **human-approval node** and nested sub-workflows; the execution contract has exactly three concepts: `executionId` / `pendingApprovals` / `submit`.
- 🧩 **One endpoint governs every model in the company** — OpenAI-compatible entry plus a model square: onboard → apply → approve → issue key → quota/QPS → connectivity test → toggle online, fully audited.
- 🔌 **Can't connect the Chinese platforms? This one can** — MCP connectors support five auth modes: NONE / STATIC / OAUTH / DEVICE / **CLI**. Non-standard IdPs (DingTalk, Feishu: JSON bodies, camelCase fields, optional PKCE) are configurable, and vendors that require their own CLI to log in get it run inside the sandbox — with a genuine one-click logout.
- 📤 **Your knowledge base feeds external agents directly** — publish retrieval as a REST or MCP service (Streamable HTTP / SSE); external agents subscribe with a token. Tool parameters are **pruned per subscription profile**, and the effective mode plus every ignored input is echoed back.

---

## 💻 DRAGON-AI Desktop: the local & cloud dual-mode desktop workbench

Beyond the cloud platform there is a **desktop app built from zero**: [DRAGON-AI-DESKTOP](https://github.com/Anton2025-11-06/DRAGON-AI-DESKTOP) (Electron 33 + a local agentscope harness, Apache-2.0). It is not a shell around the cloud — it puts the same agent runtime on your own machine: **one account, one knowledge base, one skill repo, one orchestration model**, switchable between "local run" and "cloud run" in one click.

### 🔁 Local & cloud dual mode, one click apart

| | 🖥 Local run | ☁️ Cloud run |
|---|---|---|
| Where the agent runs | Your own machine (local agentscope harness, SQLite store) | DRAGON-AI cloud (one persistent sandbox per user) |
| Whose model keys | Any OpenAI-compatible / DashScope key you configure | Models already granted in the cloud |
| Where files live | Local workspace — data never leaves your machine | Cloud sandbox persistent volume — pick it up from any machine |
| Where state lives | Local SQLite; no MySQL / Redis / Nacos needed | Cloud MySQL / Redis / ES / Neo4j |
| Best for | Intranet work, sensitive files, offline / weak network | Keep going from anywhere, keep running after you close the lid |

### 🔗 Desktop × cloud: one account, everything shared

- **One account**: sign in to the cloud from the desktop (the endpoint field accepts your own private deployment); agents, knowledge bases, skills and connectors are shared under the same account.
- **Two-way orchestration sync**: single / team / goal / SOP — configurations created on the desktop push to the cloud for sharing; cloud-created ones pull down and run on the local runtime.
- **Knowledge base direct**: upload and retrieve from the desktop against the enterprise knowledge base (hybrid retrieval + citations).
- **Shared skill repo**: pull cloud skills to run locally; upload local skills back for the team.
- **MCP connectors + CLI login**: connectors that need a vendor CLI log in inside the cloud sandbox (QR / login), with auth state verified live on the desktop.

### 🆕 What the desktop does on its own

- 🖱 **Built-in Computer Use**: enumerate windows, take screenshots, drive mouse and keyboard on your own apps; a top-of-screen "operating · ESC to stop" overlay, **ESC takes over at any moment**, per-call tool-permission approval (ask / bypass).
- 🎙 **Voice that works offline**: transcription first goes through the vendor-key auto tier (qwen3-asr-flash / whisper-1 / glm-asr, zero config), and falls back to a **local whisper** model (faster-whisper) — transcribes Chinese with no network after install.
- ⏰ **Scheduled tasks (desktop-only)**: `every:30m` / `daily:09:30` / five-field cron; each run opens a local session and leaves a run record.
- 📬 **Send queue (desktop-only)**: keep typing while a turn is running — queue, drag to reorder, edit, delete; "guide" injects a queued message into the live turn.
- 🧠 **Long-term memory + human-in-the-loop**: agentscope native memory; AskUser suspends and resumes from the breakpoint (same protocol as the cloud).
- 📄 **In-place local artifact preview**: docx / pptx / xlsx / Markdown / code (Monaco) / HTML rendered right in the window, no download.
- 📁 All local state lives under the user-data directory; nothing written to system dirs.

### 🥊 Against the desktop peers: WorkBuddy / DSH — and whatever you use today

> Legend: ✅ have it ｜ ⚠️ partial / tied to an ecosystem or paid tier ｜ ❌ nothing published

| Capability | **DRAGON-AI Desktop** | WorkBuddy (Tencent) | DSH (DeepSeek Harness) |
|---|:--:|:--:|:--:|
| Positioning | open-source desktop workbench + self-hosted AI middle platform | closed-source commercial office AI workbench | open-source agent runtime framework |
| Built from zero, source yours | ✅ Apache-2.0; desktop through platform, fully readable and modifiable | ❌ closed | ✅ MIT |
| Local / cloud dual mode | ✅ one click; one account, same data both ways | ✅ local + cloud (cloud tied to Tencent's ecosystem) | ⚠️ mostly local; cloud is DIY |
| Interop with a cloud platform | ✅ point it at your own private platform: KB / skills / orchestration / models / connectors | ⚠️ Tencent's own ecosystem | ❌ bring your own model API, no companion platform |
| Computer Use (drive local apps) | ✅ window enumeration + screenshots + input + ESC takeover + per-call approval | ⚠️ file operations in authorised folders | ⚠️ via plugins / tools |
| Voice input | ✅ vendor-key auto tier + local whisper offline fallback | ✅ | ⚠️ plugin needed |
| Scheduled tasks | ✅ every / daily / cron | ✅ local + cloud | ✅ local |
| Multi-agent orchestration | ✅ single / team / goal / SOP, synced with the cloud | ⚠️ built-in expert parallelism | ✅ workflows / sub-agents |
| Approval + human-in-the-loop | ✅ per-tool ask / bypass + AskUser breakpoint resume | ⚠️ | ⚠️ plugin-based |
| Private deployment (ACL / audit / model distribution included) | ✅ whole backend into your own data centre; the desktop connects to it | ❌ closed SaaS | ⚠️ self-hosted framework, no governance layer |
| Cost shape | your hardware + your model keys; no seat subscription | subscription | pay-per-token |
| Time to first result | install and go; or point it at your own platform | low | medium–high (environment / plugins) |

> Wrap-up: **WorkBuddy hands you a finished car, DSH hands you a chassis you can rebuild, DRAGON-AI hands you the car + the chassis + the fleet control tower (the cloud platform) — all open source, all able to move into your own data centre.** Rows for WorkBuddy / DSH come from public information; everything moves fast and wrong cells are welcome as issues — and feel free to bring whichever platform you use today for a line-by-line comparison.
>
> **If your shortlist reads "enterprise private deployment + in-house development + no commercial procurement"**: the cloud platform moves into your own data centre, the desktop connects straight to it, and every line is Apache-2.0 — no feature gating, no seat subscription. **Try the hosted cloud and the desktop app first, then decide whether to bring it in-house.**

---

## 🎯 Against the peers worth comparing: everything they have, plus what they don't

Only the products that actually belong in the same conversation: **table A** is the "one sentence → a real deliverable" class of cloud workbenches and enterprise agent platforms, **table B** is the low-code orchestration / knowledge-base class. We chase A on experience and compete with B on engineering and governance.

> Legend: ✅ have it ｜ ⚠️ partial or paid-tier only ｜ ❌ nothing published ｜ 🚧 **on our roadmap, not built yet**

### A. Cloud workbenches / enterprise agent platforms

| Capability | **DRAGON-AI** | WorkBuddy | BISHENG | MaxKB | Aliyun AgentStudio |
|---|:--:|:--:|:--:|:--:|:--:|
| Form factor | self-hosted open-source platform | cloud + desktop client, closed | open source, private deploy | open-source community + paid edition | managed on Aliyun (dedicated edition on-prem) |
| One sentence → a real deliverable | ✅ one cloud sandbox per user, really runs code | ✅ 100+ built-in experts in parallel | ✅ Task Mode ships PPT / Excel / Word | ⚠️ mostly workflow assembly | ✅ managed runtime, resumable |
| **Artifacts persist across sessions + inline preview** | ✅ persistent volume, survives rebuilds | ⚠️ mostly local files | ❌ | ❌ | ⚠️ platform-side session store |
| Enterprise KB (multimodal + citations) | ✅ docs / image-text / audio-video | ⚠️ local files mostly | ✅ knowledge spaces + file-level ACL | ✅ | ✅ Bailian knowledge base |
| Graph-enhanced retrieval | ✅ own pipeline + checkpoint resume | ❌ | ❌ | ❌ | ⚠️ |
| **Measurable retrieval quality (5 RAGAS metrics)** | ✅ built in | ❌ | ⚠️ home-grown eval | ⚠️ app evaluation | ⚠️ platform evaluation |
| 🚧 **Agent-level evaluation & auto-tuning** (eval sets · version diff · regression runs · data flywheel) | 🚧 roadmap | ⚠️ enterprise governance | ✅ AgentOps | ⚠️ app evaluation | ✅ eval + observability + auto-optimisation |
| Visual workflow orchestration | ✅ 21 nodes + human approval + sub-flows | ⚠️ | ✅ loops / parallel / batch | ✅ 25+ nodes incl. code | ✅ |
| **Model choice & distribution** | ✅ your own keys: apply → approve → key → quota → on/off | ❌ platform picks | ⚠️ registry + quota | ⚠️ provider setup | ⚠️ in-platform catalogue |
| Enterprise governance | ✅ 7 resource types on one ACL engine + dept tree + 5 data scopes + audit + rate limits | ⚠️ enterprise tier | ✅ RBAC + ReBAC + SSO + approval + audit | ✅ workspaces + roles + user-group grants | ✅ cloud RAM |
| Expose knowledge / capability to external agents | ✅ REST + MCP both ways, inputs pruned per subscription | ⚠️ MCP / Skills | ✅ publish apps as APIs | ⚠️ external API | ✅ ecosystem gateway + MCP marketplace |
| **Non-standard Chinese IdPs & vendor CLI login** | ✅ 5 MCP auth modes, incl. vendor CLI inside the sandbox + real logout | ⚠️ own ecosystem | ⚠️ | ⚠️ | ⚠️ own ecosystem |
| **Per-step execution trace** (tokens / latency / sources) | ✅ hundreds of spans per turn | ⚠️ | ⚠️ | ⚠️ run logs | ✅ observability suite |
| Source you can read and extend | ✅ Apache-2.0, no extra clauses | ❌ closed | ✅ Apache-2.0 | ⚠️ GPLv3, copyleft on forks | ❌ SaaS |
| Cost shape | one server + your own model keys | token subscription | your own hardware + effort | self-hosted / paid edition | usage-based billing |

### B. Low-code orchestration & knowledge-base frameworks

| Capability | **DRAGON-AI** | Dify | RAGFlow | HiAgent |
|---|:--:|:--:|:--:|:--:|
| Licence & private deployment | ✅ Apache-2.0, no extra limits | ⚠️ additional terms (multi-tenant SaaS / keep branding) | ✅ Apache-2.0 | commercial licence, full-stack private deploy |
| Visual workflow orchestration | ✅ 21 nodes | ✅ | ✅ | ✅ low- + high-code hybrid |
| Knowledge base + hybrid retrieval + rerank | ✅ four-way fusion | ✅ | ✅ deep document parsing | ✅ |
| Graph-enhanced retrieval | ✅ own pipeline + checkpoint resume | ❌ | ✅ GraphRAG | ⚠️ |
| **Measurable retrieval quality (5 RAGAS metrics)** | ✅ built in | ❌ | ❌ | ⚠️ home-grown eval |
| 🚧 **Agent-level evaluation & auto-tuning** | 🚧 roadmap | ⚠️ logs + annotated datasets | ❌ | ✅ full Agent DevOps loop |
| **A sandbox where the agent really runs code** | ✅ persistent, one per user | ⚠️ code-node sandbox | ⚠️ | ✅ isolated sandboxes (per session) |
| **Persistent sandbox artifacts + inline multi-format preview** | ✅ persistent volume, survives rebuilds | ❌ | ❌ | ❌ |
| Multi-agent collaboration | ✅ single / team / goal / SOP | ⚠️ agent node | ⚠️ | ✅ agent cluster scheduling |
| Human-in-the-loop (ask, then resume) | ✅ AskUser + breakpoint resume | ⚠️ | ⚠️ | ⚠️ |
| **Per-step execution trace** | ✅ hundreds of spans per turn | ⚠️ logs / observability plugin | ⚠️ | ✅ Agent DevOps observability |
| **Model distribution governance** (apply-approve-key-quota-toggle) | ✅ | ❌ | ❌ | ⚠️ unified model access + quota |
| **Resource-level ACL** (7 types × user/role/dept/group/everyone) | ✅ one engine | ⚠️ workspace roles | ⚠️ | ✅ enterprise RBAC + multi-tenancy + SSO |
| MCP: consumes *and* exposes | ✅ both ways, 5 auth modes | ✅ consume only | ⚠️ | ✅ MCP gateway + two-way plugins |
| One OpenAI-compatible entry (12 capability types) | ✅ | ⚠️ app API | ❌ | ⚠️ |

> **Wrap-up**: in table A we ship "the WorkBuddy experience, inside your own data centre"; in table B the point is "equally open and self-hostable, but with retrieval evaluation, model distribution and permission governance actually finished".
>
> Both tables reflect the commonly documented capabilities of each product's public edition; versions move fast and mistakes are inevitable — open an issue and we'll fix it.

### 🏆 The four things peers rarely have

1. **The sandbox is persistent — the workspace is yours.** Not "throwaway container, results gone". A per-user persistent volume keeps installed dependencies, skill packs and deliverables across sessions, and they survive the platform destroying and rebuilding the sandbox.
2. **Retrieval quality is a metric, not a vibe.** Five RAGAS scores (faithfulness / answer relevance / context precision / context recall / answer correctness) plus three latency phases (retrieve / generate / judge), computed asynchronously in the background. (That is the *retrieval* layer; agent-level eval sets and automated regression are still ahead of us — roadmap item #1.)
3. **Models are *distributed*, not *configured*.** Apply, approve, issue key, quota, connectivity test, online/offline — a full enterprise distribution flow; 12 capability types (OCR, text-to-image, image-to-video, speech both ways, …) behind one OpenAI-compatible entry.
4. **One permission engine, three consumers of the same decision.** Seven resource types resolve through `ADMIN ∪ owner ∪ data scope ∪ explicit grant`, and the list push-down, the per-row button and the 403 all read that single result — so you never get "the API blocked it but the button is still lit". The closest peers on enterprise permissions are BISHENG (RBAC + ReBAC + file-level grants) and HiAgent (enterprise RBAC / multi-tenancy / SSO); what sets ours apart is that **model distribution** (apply → approve → key → quota → on/off) goes through the same engine and the same audit trail.

---

## 🕹 Deep exploration: why "WorkBuddy-class workbench, self-hosted" is a fair claim

| What you see | What runs underneath |
|---|---|
| Thinking, tool calls and answers **interleaved as one timeline** in arrival order, each segment collapsible | SSE frame protocol + one stream per turn; switch away and back without losing live fragments |
| The agent **stops to ask you for a parameter**, then resumes from the breakpoint | AskUser human-in-the-loop, AgentState in Redis handed across processes |
| Deliverables auto-render as **file cards**, previewable in the workspace | `present_output` registers them → `turn.artifacts` persists with the message → inline preview for images / PDF / audio-video / Markdown / code / CSV / HTML |
| When an external page is needed (device codes and the like), a **card gives the link and opens the tab for you** | `present_link` + `turn.links` frames; one-shot links are never persisted |
| An MCP connector that needs auth? The modal **scans the QR / runs the vendor CLI right there**, then ticks the checkbox for you | five auth modes + a sandbox exec channel + live auth-state probing |
| Every turn expands into **which model, which ReAct iteration, how many tokens, how long, which sources were hit** | execution-trace spans, model and tool steps accounted individually |

Mounted resources (skills / tools / MCP connections / knowledge-base retrieval) can **change every turn** and are ACL-checked with the same engine as the picker. Questions can also be queued, reordered by drag, and sent while a turn is still running.

---

## 🏢 Enterprise governance: the real dividing line

- **A permission point *is* a menu row**: one dataset drives both front-end button visibility and the backend `@has_permission` check, with five data scopes (all / dept & below / own dept / self only / custom dept set).
- **Audit and rate limiting**: an end-to-end `x-trace-id` surviving gateway → service → worker, sensitive fields masked automatically, per-module rate limits hot-reloaded, online sessions force-logout-able and all four pipelines observable.
- **Multi-tenancy that isn't faked with workspaces**: user / role / department tree / user group as grant subjects, per-action, with "everyone" being an explicit grant too.
- **Sessions die instantly**: JWT + Redis, revoked on logout rather than waiting for the token to expire.

---

## 🧱 The architecture, in one picture

![DRAGON-AI Architecture](docs/项目总体架构.drawio.png)

📺 **3-minute tour**: [▶ GitHub](https://github.com/Anton2025-11-06/DRAGON-AI/raw/master/docs/AI%E4%B8%AD%E5%8F%B0%E4%BB%8B%E7%BB%8D.mp4) · [▶ Gitee (faster in China)](https://gitee.com/Anton2022/dragon-ai/raw/master/docs/AI%E4%B8%AD%E5%8F%B0%E4%BB%8B%E7%BB%8D.mp4) — GitHub strips inline `<video>`, so use the link; local previewers play the embedded video below.

<video src="./docs/AI%E4%B8%AD%E5%8F%B0%E4%BB%8B%E7%BB%8D.mp4" controls width="100%" type="video/mp4"></video>

**Engineering choices** (deliberately not expanded here): Python 3.11 + fully async FastAPI · SQLAlchemy 2.0 · Pydantic v2 · Vue 3.5 + vben v5 · MySQL / Redis / ES / Neo4j / OSS · arq sharded queues (`crc32 % shards` stable routing, scale by adding processes) · AgentScope ReAct + self-hosted OpenSandbox · official MCP SDK · Nacos for registry and config, with no connection string hard-coded anywhere.

---

## 📌 Development status (honest)

**✅ Done, usable today**: `service_gateway` (incl. the AI model gateway), `service_system` (RBAC / ACL / model square / monitors), `service_login`, `service_workflow` (canvas / 21 nodes / submit / approval / memory), `service_rag` (three kb types / hybrid retrieval / graph pipeline / RAGAS / subscriptions / open API), `service_harness` (four orchestration modes + persistent cloud sandbox / timeline / AskUser / artifact rendering / execution trace), the four arq pipelines, and the `ui-ai` front end.

**💻 The desktop app ships too**: **DRAGON-AI Desktop** (Electron 33 + a local agentscope harness, Apache-2.0) — local / cloud dual mode in one click, built-in Computer Use (ESC takeover + per-call approval), vendor-key auto tier + local whisper offline speech, scheduled tasks, send queue, in-place artifact preview; source at [DRAGON-AI-DESKTOP](https://github.com/Anton2025-11-06/DRAGON-AI-DESKTOP).

**📋 Planned — empty package skeletons, do not read as features**: `service_datasets`, `service_train`, `service_inference`, `service_eval_model`, `service_notebook` — they reserve a package directory, a rate-limit bucket name and a gateway alias, nothing more.

**⚠️ A gap we own**: **agent-level evaluation and auto-tuning** (eval-set management, batch runs with version diffing, promoting live conversations into samples, automatic prompt/orchestration improvement suggestions) **does not exist yet** — that is what the 🚧 rows above mark. What we do have is *retrieval*-layer scoring (five RAGAS metrics); we are a full loop behind HiAgent and Aliyun AgentStudio here, and it is roadmap item #1.

---

## 🗺 Roadmap

1. **Agent evaluation & auto-tuning (our biggest current gap)**: eval sets → batch runs with version diffing → one click to turn live conversations into samples → automatic prompt/orchestration improvement suggestions, so that shipping a new prompt stops being a manual guess-and-check loop
2. Knowledge base: keep tuning the graph vector projection and retrieval fusion; deepen the audio-video layout; expand graphflow to more shards
3. Agent orchestration: cross-team artifact sharing, finer scheduling and failure recovery (the four modes already run; this deepens them)
4. Datasets / training / inference / evaluation / Notebook
5. Kubernetes manifests and a Helm chart

---

## 🛠 Want it in your own environment?

**→ Deployment lives here: [docs/DEPLOY.en.md](docs/DEPLOY.en.md)** ([中文](docs/DEPLOY.md))

One page covers: requirements, the single-SQL initialisation, Nacos essentials, running locally, Docker Compose, the sandbox image and persistent-volume mount, project layout and runtime topology.

---

## 💬 Community

Issues and PRs are very welcome — attaching the execution trace of the offending turn makes bugs much faster to pin down.

<table>
<tr>
<td width="50%">

**Try the cloud and the desktop app, then decide whether to bring it in-house**

🚀 http://8.146.233.56:12345
`viewer` / `viewer`

💻 [DRAGON-AI Desktop](https://github.com/Anton2025-11-06/DRAGON-AI-DESKTOP)
📦 [GitHub](https://github.com/Anton2025-11-06/DRAGON-AI)
🇨🇳 [Gitee mirror](https://gitee.com/Anton2022/dragon-ai)

</td>
<td width="50%">

**WeChat for feedback / to join the user group**
(mention DRAGON-AI)

<img src="docs/chatME.png" width="180" alt="WeChat QR code" />

</td>
</tr>
</table>

---

<p align="center">If this saved you a week of integration work, a Star is appreciated ⭐</p>
