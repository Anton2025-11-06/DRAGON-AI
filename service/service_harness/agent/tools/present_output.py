# -*- coding: utf-8 -*-
"""present_* 登记桥：让智能体把「该直接交给页面的东西」显式声明出来。

为什么用「显式声明」而不是前端解析回复正文 / 扫工具结果：
- 深度探索是 ReAct 智能体，一轮里 Write/Edit/Bash 会产出大量中间产物（临时脚本、
  下载缓存、草稿文件），它们不是给用户的交付物。只有让模型自己在收尾时明确「这次
  哪些文件是最终产物」，才能严格区分最终输出物与中间产物（用户诉求：只对最终输出
  物做文件单渲染 + 自动预览）。同样的道理也适用于「要用户点进去的链接」：从正文里
  正则捞 URL 会把引用性链接（文档出处、参考网页）一并当成待办弹出去。
- 这两个工具都是纯声明口，不碰沙箱、无副作用：真正的「捕获」在 worker 事件循环里做
  （见 arq_tasks/tasks/harness.py：识别到登记调用就发 turn.artifacts / turn.links 帧，
  文件那份还随 ASSISTANT 行落库），call 只需回一句人话给模型确认。

为什么是**两个工具**而不是一份清单加 kind：两者的校验口径（/workspace 绝对路径 vs
http/https 白名单）和前端消费动作（右侧工作区预览 vs 新窗口打开）完全不同，混进一份
清单两头都要塞分支，回放与卡片同样分叉，不如各走各的帧。

路径口径：只接受 /workspace 前缀的沙箱绝对路径（与 sandbox_file_service.WORKSPACE_ROOT
一致）；非法/越界路径直接丢弃，绝不写入 artifacts。校验集中在 normalize_artifacts，
工具与 worker 共用同一份，避免两套口径。

本模块只被 arq worker import（同 harness_agent / kb_search_tool 的口径）。
"""
from __future__ import annotations

import posixpath
from typing import Any
from urllib.parse import urlparse

from agentscope.message import TextBlock
from agentscope.permission import (
    PermissionBehavior, PermissionContext, PermissionDecision,
)
from agentscope.tool import ToolBase, ToolChunk

from service.service_harness.agent.tools.purpose import PURPOSE_DESCRIPTION

# 沙箱工作区绝对根（与后端 WORKSPACE_ROOT 常量对齐；工具侧不 import service 层，
# 避免把纯 agent 依赖拉到文件服务上，这里只认这一个字符串前缀）
WORKSPACE_PREFIX = "/workspace/"

# 单轮最多登记多少个输出物（防模型一口气把整个工作区列进来）
MAX_OUTPUT_FILES = 20

# 单轮最多交给页面几个链接：这些是会真弹窗口/拉用户注意力的，宁少勿滥
MAX_OUTPUT_LINKS = 5
# 只放行浏览器能安全直达的协议：URL 是模型给的，而模型会被工具输出里的内容左右
# （CLI 打印的授权页、检索命中的网页），javascript: / file: / data: 一旦被自动打开
# 就是 XSS 与本地文件读取的通道，校验时直接丢
LINK_SCHEMES = frozenset({"http", "https"})
# 三段各自的长度上限（超 2048 的 URL 浏览器自己就不收了，长串多半是模型拼错的）
LINK_URL_MAX = 2048
LINK_NAME_MAX = 120
LINK_DESC_MAX = 300


def normalize_artifacts(files: Any) -> list[dict]:
    """present_output 入参 files → 干净的输出物引用 [{name,path,description}]。

    只保留 /workspace 前缀、不含 .. 越界的绝对路径；name 缺省取路径末段；按 path
    去重、限量。工具 call 用它算「登记了几份」，worker 用它拼 artifacts——两处同一
    份校验，发帧与落库口径才不会跟回放对不上。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for f in files or []:
        if not isinstance(f, dict):
            continue
        raw = str(f.get("path") or "").strip().replace("\\", "/")
        if not raw.startswith(WORKSPACE_PREFIX):
            continue
        if ".." in raw.split("/"):
            continue
        if raw in seen:
            continue
        name = str(f.get("name") or "").strip() or posixpath.basename(raw)
        # 展示名必须带文件后缀：前端既按 name 判预览类型、又按 name 定下载文件名，
        # 模型却常只给不带后缀的中文名（如“销售报告”），两头都坏——预览报“不支持”、
        # 下载下来是无扩展名打不开的文件。name 缺后缀时补上 path 的真实后缀
        # （posixpath.splitext 返回含点的扩展名；path 本身也没后缀则不补）。
        if not posixpath.splitext(name)[1]:
            name += posixpath.splitext(raw)[1]
        description = str(f.get("description") or "").strip()
        seen.add(raw)
        out.append({"name": name, "path": raw, "description": description})
        if len(out) >= MAX_OUTPUT_FILES:
            break
    return out


def _strip_invisible(value: str) -> str:
    """剔掉空白与控制字符：URL 里本就不该有这些（合法写法是 %20）。

    模型常把长链接断行写在两个行里、或带个零宽空格，直接丢弃会让用户复制回去也用
    不了，剔干净再校验更贴合实际输出。ch > " " 一并盖掉了空格、制表、换行与
    0x00-0x1f 的控制字符，0x7f 另外排掉。
    """
    return "".join(ch for ch in value if ch > " " and ch != "\x7f")


def normalize_links(links: Any) -> list[dict]:
    """present_link 入参 links → 干净的待打开链接 [{name,url,description}]。

    与 normalize_artifacts 同一条纪律：校验只留这一份，工具 call 回执与 worker 发帧
    才不会两套口径。只认 http/https；模型常常只给 login.dingtalk.com/device 这种
    缺协议的，看着像域名才补 https://（不像域名的就当它不是链接，否则
    “/workspace/tmp” 这种会被补成一个莫名其妙的网址）；按 url 去重、限量。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for item in links or []:
        if not isinstance(item, dict):
            continue
        raw = _strip_invisible(str(item.get("url") or ""))
        if not raw:
            continue
        try:
            parsed = urlparse(raw)
        except ValueError:
            continue
        scheme = (parsed.scheme or "").lower()
        if scheme:
            if scheme not in LINK_SCHEMES:
                continue
        else:
            # 没写协议：只有看着像域名（带点）或以 // 开头才补 https
            if not (raw.startswith("//") or "." in raw.split("/", 1)[0]):
                continue
            try:
                parsed = urlparse(f"https://{raw.lstrip('/')}")
            except ValueError:
                continue
            scheme = "https"
        if scheme not in LINK_SCHEMES or not parsed.netloc:
            continue
        url = parsed.geturl()[:LINK_URL_MAX]
        if url in seen:
            continue
        # 展示名缺省用主机名而不是整条 URL：卡片只有一行，带 query 的授权链接
        # 铺上去会把旁边的设备码挤掉
        name = str(item.get("name") or "").strip()[:LINK_NAME_MAX] \
            or (parsed.hostname or url)
        description = str(item.get("description") or "").strip()[:LINK_DESC_MAX]
        seen.add(url)
        out.append({"name": name, "url": url, "description": description})
        if len(out) >= MAX_OUTPUT_LINKS:
            break
    return out


# 手写 input_schema（不用 pydantic.model_json_schema）：嵌套 list[object] 经
# model_json_schema 会产出 $defs/$ref，虽多数 jsonschema 实现能解析，但显式字典
# 更稳、也让模型看到每一项的确切字段。
_PRESENT_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "files": {
            "type": "array",
            "maxItems": MAX_OUTPUT_FILES,
            "description": (
                "本轮最终交付给用户的文件清单（只放最终产物，不要放中间/临时文件；"
                "没有文件产物就完全别调本工具）。"),
            "items": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "沙箱工作区绝对路径，必须以 /workspace/ 开头。",
                    },
                    "name": {
                        "type": "string",
                        "description": (
                            "展示用文件名，建议直接带上文件后缀（如 report.xlsx）；"
                            "留空或漏了后缀，会自动按 path 的真实后缀补齐。"),
                    },
                    "description": {
                        "type": "string",
                        "description": "一句话说明这个文件是什么/给用户看什么（可留空）。",
                    },
                },
                "required": ["path"],
            },
        },
        "purpose": {
            "type": "string",
            "description": PURPOSE_DESCRIPTION,
        },
    },
    "required": ["files"],
}


class PresentOutput(ToolBase):
    """登记本轮最终交付文件（纯声明，不执行任何沙箱动作）。"""

    name: str = "present_output"

    description: str = (
        "在你即将结束本轮、且任务确实产出了交付给用户的文件时调用，把这些文件的"
        "沙箱绝对路径（/workspace/ 下）登记进来，前端会在对话里渲染成可点击文件卡片"
        "并自动在右侧工作区预览。只登记最终产物：中间脚本、临时数据、下载缓存都不算。"
        "没有交付文件就不要调用本工具。")

    input_schema: dict[str, Any] = _PRESENT_OUTPUT_SCHEMA

    is_read_only: bool = True
    is_concurrency_safe: bool = True
    is_state_injected: bool = False
    is_external_tool: bool = False

    async def check_permissions(
            self,
            tool_input: dict[str, Any],
            context: PermissionContext,
    ) -> PermissionDecision:
        # 纯声明、无副作用、不改沙箱：恒放行（它只是把路径报给前端，不执行任何东西）
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="present_output 仅登记交付文件路径，无副作用。",
        )

    async def call(self, files: list | None = None, purpose: str = ""):
        # purpose 只给用户当工具行标题看，登记本身不用它（同内置工具的约定）
        _ = purpose
        cleaned = normalize_artifacts(files)
        if not cleaned:
            return ToolChunk(
                content=[TextBlock(
                    text="没有有效的交付文件（路径必须是 /workspace 下的绝对路径），"
                         "本次未登记。")],
            )
        listed = "、".join(a["name"] for a in cleaned)
        return ToolChunk(
            content=[TextBlock(text=f"已登记 {len(cleaned)} 个最终交付文件：{listed}")],
            metadata={"artifacts": cleaned},
        )


_PRESENT_LINK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "links": {
            "type": "array",
            "maxItems": MAX_OUTPUT_LINKS,
            "description": (
                "本轮要用户亲自去打开的链接（只放需要他点进去操作的那些，"
                "最多 5 条；页面会自动打开第一条，其余渲染成可点卡片）。"),
            "items": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "完整链接，只支持 http/https。",
                    },
                    "name": {
                        "type": "string",
                        "description": (
                            "卡片上的一句话标题（如“钉钉设备码授权页”）；"
                            "留空则用主机名当标题。"),
                    },
                    "description": {
                        "type": "string",
                        "description": (
                            "打开之后要用户做什么，一句话（例如：把页面上"
                            "的设备码填进去再点确认）；可留空。"),
                    },
                },
                "required": ["url"],
            },
        },
        "purpose": {
            "type": "string",
            "description": PURPOSE_DESCRIPTION,
        },
    },
    "required": ["links"],
}


class PresentLink(ToolBase):
    """把要用户去打开的链接交给页面（纯声明，不执行任何动作）。"""

    name: str = "present_link"

    description: str = (
        "当你需要用户去一个外部页面亲手完成一件事时调用（打开授权页、填设备码、"
        "扫码、查看某个只有浏览器能打开的结果页），把链接交给前端：页面会渲染成"
        "醒目卡片，并尽力自动在新窗口打开。不要只在正文里贴裸链接——那对用户不算"
        "一个可点的待办。只登记 http/https 链接、只登记真的需要他点的那几条；"
        "引用出处、参考资料类链接正常写在正文里就行。")

    input_schema: dict[str, Any] = _PRESENT_LINK_SCHEMA

    is_read_only: bool = True
    is_concurrency_safe: bool = True
    is_state_injected: bool = False
    is_external_tool: bool = False

    async def check_permissions(
            self,
            tool_input: dict[str, Any],
            context: PermissionContext,
    ) -> PermissionDecision:
        # 同 present_output：纯声明、无副作用，它只是把 URL 报给前端，本身不访问任何东西
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="present_link 仅把链接交给页面展示，无副作用。",
        )

    async def call(self, links: list | None = None, purpose: str = ""):
        _ = purpose
        cleaned = normalize_links(links)
        if not cleaned:
            return ToolChunk(
                content=[TextBlock(text="没有有效的链接（只支持 http/https 的完整链接），"
                                        "本次未登记。")],
            )
        listed = "、".join(a["name"] for a in cleaned)
        return ToolChunk(
            content=[TextBlock(text=f"已把 {len(cleaned)} 个链接交给页面：{listed}")],
            metadata={"links": cleaned},
        )
