# -*- coding: utf-8 -*-
"""harness 沙箱文件代理：把每用户的 OpenSandbox 工作区代理成文件浏览器五口。

与旧 demo（service_workflow 的 sandbox_service，本地目录版）保持同一套响应
形状（files / file / upload / download），前端切换只换 URL 不换结构；删除口是
harness 这边新加的（旧 demo 那份本地目录版没有，前端多一个行内按钮）。

执行通道（agentscope 官方文档确认的口径，v2.0.9）：
- ``workspace.get_backend()`` 拿到绑定沙箱的执行后端；
- ``Bash(backend=...)`` 在沙箱里执行 shell——镜像契约必含 python3 / tar /
  base64（agentscope 文件工具自身就靠它们），元信息用 python3 单行输出
  JSON、路径经环境变量传入（杜绝 shell 注入）；
- 上传走 backend.write_file 直写原始字节（后端专用文件 API、不经 shell、内部先
  mkdir -p 建父目录，不受单命令行参数 ~128KiB 限制，也无 base64 分块/解码开销）；
  下载直接走 backend.read_file 取原始字节——Bash 工具回传会截断大段 stdout，
  二进制的 base64 被切成非 4 倍长度就报 Incorrect padding（大文件必现），
  read_file 是后端专用文件 API、不经 shell、整份返回；目录先在沙箱内 tar.gz
  落临时文件再 read_file。

workspace 生命周期（复用进程级 manager 单例，跨请求缓存）：
- workspace 由 workspace_factory.attach_workspace 经进程级 manager 单例分配：
  assign_workspace_id（PER_USER 幂等，与 arq 轮次指向同一只沙箱）+ get_workspace
  （内部已 initialize，沙箱还在时走 reattach+resume 快路径）；
- manager 单例在 API 进程启动时建立（bootstrap 的 enable_workspace_manager），退出
  时 stop_manager 统一 close_all；四口不再每请求起临时 manager、作用域退出也不再
  close_all——沙箱进 TTL 缓存跨请求复用；
- PER_USER 下 session_id 只是 manager 定位入参、不参与 workspace 归属，
  文件浏览无会话上下文时留空即可。
"""
from __future__ import annotations

import posixpath
import secrets
import shlex
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Callable

from common.common_log.log_init import log


# ==================== 业务异常（router 转 400） ====================


class HarnessSandboxError(Exception):
    """沙箱文件操作的预期内失败（路径非法 / 后端未配置 / 命令失败）。"""


# ==================== 大小限制 ====================

READ_TEXT_MAX = 200 * 1024  # 文本预览截断（字节）
UPLOAD_MAX = 200 * 1024 * 1024  # 上传上限（单文件 200MB；backend.write_file 直写原始字节）
DOWNLOAD_MAX = 200 * 1024 * 1024  # 下载上限（backend.read_file 单次整份回传）

# 工作区绝对根目录（OpenSandbox 镜像契约，沙箱内固定为 /workspace）。
# 历史上曾试过读 workspace.workdir，但那个属性有时是宿主机路径、有时直接读不到，
# 一旦与沙箱内实际目录对不上，命令里的 `cd <workdir>` 会静默失败、后续 python 无输出（
# 曾表现为 list_dir 返 “无输出”），直接把这里锁为固定常量最稳。
WORKSPACE_ROOT = "/workspace"


# ==================== workspace 连接 ====================


@asynccontextmanager
async def _sandbox_entry(user_id: int, session_id=None) -> AsyncGenerator[dict]:
    """取当前用户沙箱并包成一个 async with 作用域（复用进程级 manager 单例）。

    走 workspace_factory.attach_workspace：经进程级 manager 单例 assign_workspace_id
    （PER_USER 幂等，与 arq 轮次指向同一 workspace）+ get_workspace（已 initialize）。
    不再每请求临时起 manager、退出也不再 close_all——沙箱进 manager 的 TTL 缓存跨
    请求复用，进程退出由 bootstrap 的 stop_manager 统一释放。session_id 仅 manager
    定位入参，PER_USER 下不影响归属，文件浏览无会话上下文时留空即可。
    """
    from service.service_harness.agent.workspace_factory import (
        attach_workspace, workspace_id_of,
    )

    workspace = await attach_workspace({"user_id": user_id}, session_id)
    raw_workdir = str(getattr(workspace, "workdir", "") or "")
    # 锁定 WORKSPACE_ROOT，不再拿 workspace.workdir 当错-与前端契约对齐；
    # 两者不一致时只当情报留痕，不作为错误。
    if raw_workdir and raw_workdir.rstrip("/") != WORKSPACE_ROOT:
        log.warning(
            "harness sandbox: workspace.workdir={} 与固定契约 {} 不一致，仍用 {}",
            raw_workdir, WORKSPACE_ROOT, WORKSPACE_ROOT)
    # 用 manager 分配的 workspace_id（回填在 workspace 对象上），取不到才回落
    # 旧的 harness-{user_id} 手工约定，仅避免写空 id。
    ws_id = str(getattr(workspace, "workspace_id", "") or "") or workspace_id_of(user_id)
    # entry 只携 workspace 本体（+ id/workdir）：backend / bash 不入 dict，
    # 一律用时经 _backend(entry)/_bash(entry) 从 workspace 现取（见下）。
    yield {
        "workspace_id": ws_id,
        "workspace": workspace,
        "workdir": WORKSPACE_ROOT,
    }


def _backend(entry: dict):
    """统一从 workspace 现取执行后端。

    OpenSandbox/Docker/E2B 在 reattach 时可能更换 backend 实例，agentscope
    官方建议「beginning an operation 时从 workspace 解析」而非缓存私有的
    ``_backend``，所以 backend/bash 不预先塞进 entry dict，而是用时现取。
    """
    return entry["workspace"].get_backend()


def _bash(entry: dict):
    """统一从 workspace 的后端现取一个 Bash 执行工具（每次新建、不缓存）。"""
    from agentscope.tool import Bash

    return Bash(backend=_backend(entry))


async def _run(entry: dict, command: str) -> str:
    """在沙箱里执行一条命令并取 stdout 文本（失败抛业务异常）。

    Bash.call 是 async generator function，await _bash(entry)() 返回的是
    AsyncGenerator[ToolChunk, None] 对象本身，而非 ToolChunk——必须用
    async for 消费才能拿到真正的 chunk；否则 getattr(chunk, "state") 永远为
    None、_chunk_text 永远为空字符串（命令失败静默不报错、成功也没输出）。
    Bash.call 每次只 yield 一个 chunk（is_last=True），取最后一个即可。
    """
    try:
        gen = await _bash(entry)(command=command)  # AsyncGenerator[ToolChunk, None]
        chunk = None
        async for c in gen:
            chunk = c  # 正常只进一次循环，保留兼容多 chunk 的写法
    except HarnessSandboxError:
        raise
    except Exception as e:  # noqa: BLE001  agentscope 内部异常 / 参数名不符
        log.warning("harness sandbox exec failed: {}", e)
        raise HarnessSandboxError(f"沙箱执行通道异常：{e}") from e
    if chunk is None:
        # generator 未 yield 任何 chunk（理论上不应出现，防御性处理）
        return ""
    state = getattr(chunk, "state", None)
    state_name = str(getattr(state, "name", state) or "")
    text = _chunk_text(chunk)
    if "ERROR" in state_name.upper():
        raise HarnessSandboxError(f"沙箱命令失败：{(text or state_name)[:300]}")
    return text


def _chunk_text(chunk) -> str:
    """把 ToolChunk 的 content blocks 拼成纯文本（非文本块跳过）。"""
    parts: list[str] = []
    for block in getattr(chunk, "content", None) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


# ==================== 交给其它模块的命令通道（MCP CLI 托管认证） ====================


@asynccontextmanager
async def command_channel(login_user: dict, session_id=None) -> AsyncGenerator[Callable]:
    """开一条「在当前用户沙箱里连续执行命令」的通道，回一个 run(command) 执行器。

    为什么不是一个简单的 run(user, cmd) 函数：CLI 托管认证要在同一个沙箱里连跑
    装包/登录/状态/取凭证好几条命令，逐条重新 attach 会把 reattach 抖动放大成
    整轮失败，而且白付几次分钟级冷启动的价钱，所以给一个作用域内复用 entry 的执行器。

    命令文本由调用方拼好（那是连接创建人在认证配置里声明的命令，不是终端用户输入），
    失败一律抛 HarnessSandboxError，由路由层转 400。
    """
    async with _sandbox_entry(int(login_user.get("user_id") or 0), session_id) as entry:

        async def run(command: str) -> str:
            return await _run(entry, command)

        yield run


# ==================== 路径安全（全部相对 workdir） ====================


def _safe_rel(path: str) -> str:
    """前端路径 → workdir 相对路径；兼容两种写法，逃逸即拒。

    - 新式绝对：以 WORKSPACE_ROOT (/workspace) 为前缀，例 /workspace 或 /workspace/sub。
      前端面包屑、上传、下载都按这一支传。
    - 旧式相对：''/'sub'/'sub/file'，直接当 workdir 下相对。
    带开斜杠、但不在 /workspace 下的（如 /etc/passwd）一律拒 为“非法路径”；相对写法
    里的 ../ 同样拒。
    """
    raw = (path or "").strip().replace("\\", "/")
    if raw.startswith("/"):
        if raw == WORKSPACE_ROOT or raw.startswith(WORKSPACE_ROOT + "/"):
            raw = raw[len(WORKSPACE_ROOT):]
        else:
            raise HarnessSandboxError("非法路径")
    rel = raw.strip("/")
    if not rel:
        return ""
    norm = posixpath.normpath(rel)
    if norm in (".", ""):
        return ""
    if norm == ".." or norm.startswith("../"):
        raise HarnessSandboxError("非法路径")
    return norm


def _join_rel(dir_path: str, filename: str) -> str:
    """上传目标 = 目录 + 净化后的文件名（basename 防穿越）。"""
    name = posixpath.basename((filename or "").replace("\\", "/"))
    if not name or name in (".", ".."):
        raise HarnessSandboxError("非法文件名")
    rel = _safe_rel(dir_path)
    return f"{rel}/{name}" if rel else name


def _q(value: str) -> str:
    """shell 单参数安全引号（workdir/相对路径/脚本统一走这里）。"""
    return shlex.quote(value)


# ==================== 沙箱内 python 辅助脚本（python3 -c） ====================

# 列目录：输出 [{name,type,size,mtime}] 的 JSON；目录不存在输出 {"error":..}
_LS_SCRIPT = """import os,json,time
base=os.environ['HP']
if not os.path.isdir(base):
    print('{"error":"not_dir"}')
else:
    items=[]
    for n in sorted(os.listdir(base)):
        p=os.path.join(base,n)
        try:
            st=os.stat(p)
        except OSError:
            continue
        items.append({'name':n,'type':'dir' if os.path.isdir(p) else 'file','size':st.st_size,'mtime':time.strftime('%Y-%m-%d %H:%M',time.localtime(st.st_mtime))})
    print(json.dumps(items))"""

# 读文件：NUL 预检分二进制/文本；文本截断打标；二进制只回标记不回内容
# （f-string 内插限额；脚本内的 %d/%s 是沙箱里 python 自己的格式化，不参与外层）
_READ_SCRIPT = f"""import os
p=os.environ['HP']
if not os.path.isfile(p):
    print('ERR:not_file')
else:
    d=open(p,'rb').read()
    if b'\\x00' in d[:4096]:
        print('BIN:%d' % len(d))
    else:
        t=d[:{READ_TEXT_MAX}].decode('utf-8','replace')
        print('TXT:'+t+('\\n[文件较大，已截断]' if len(d)>{READ_TEXT_MAX} else ''))"""


# ==================== 五口实现 ====================


async def list_dir(login_user: dict, path: str = "", session_id=None) -> dict:
    """目录列表（响应形状与旧沙箱口一致，前端零改动）。"""
    async with _sandbox_entry(int(login_user.get("user_id") or 0), session_id) as entry:
        rel = _safe_rel(path)
        # 必须走 _LS_SCRIPT（python3 -c 输出 JSON），不能用原始 ls：
        # 原始 ls 输出纯文件名，json.loads 解析必然失败。
        # _safe_rel 同时防住路径穿越（ls {path} 旧写法直接拼接，有 shell 注入风险）。
        # rel='' 时代表根目录 /workspace；os.path.isdir('') 恒 False 会误报 not_dir，
        # 故 cd 进去后用 '.' 代替空串，让 _LS_SCRIPT 正确列出当前目录。
        hp = rel or "."
        out = await _run(
            entry,
            f"cd {_q(entry['workdir'])} && HP={_q(hp)} python3 -c {_q(_LS_SCRIPT)}",
        )
        import json

        # 沙箱脚本恒有输出；空 stdout 说明执行通道没回料（reattach/传输抖动），
        # 取最后一行非空内容再解析，失败时把原始输出与路径带进日志便于定位。
        lines = [ln for ln in out.splitlines() if ln.strip()]
        if not lines:
            log.warning("harness sandbox list_dir 无输出: workspace={} path={}",
                        entry.get("workspace_id"), path)
            raise HarnessSandboxError("沙箱目录读取失败：无输出") from None
        try:
            items = json.loads(lines[-1])
        except ValueError as e:
            log.warning("harness sandbox list_dir 解析失败: {} raw={}", e, out[:200])
            raise HarnessSandboxError("沙箱目录读取失败") from None
        if isinstance(items, dict) and items.get("error") == "not_dir":
            raise HarnessSandboxError("目录不存在")
        # 前端面包屑统一按工作区绝对路径展示，这里把 rel 拼回 /workspace 前缀；
        # 到根时 parent_path 也指 /workspace 自身（前端自己会按 atRoot 判断是否 disable 回退）。
        cur_abs = WORKSPACE_ROOT if not rel else f"{WORKSPACE_ROOT}/{rel}"
        parent_rel = posixpath.dirname(rel)
        parent_abs = WORKSPACE_ROOT if not parent_rel else f"{WORKSPACE_ROOT}/{parent_rel}"
        return {
            "workspace": entry["workspace_id"],
            "current_path": cur_abs,
            "parent_path": parent_abs,
            "items": items,
        }


async def read_text_file(login_user: dict, path: str, session_id=None) -> dict:
    """查看文件：文本截断预览；二进制只回标记（内容走下载口）。"""
    async with _sandbox_entry(int(login_user.get("user_id") or 0), session_id) as entry:
        rel = _safe_rel(path)
        out = await _run(
            entry,
            f"cd {_q(entry['workdir'])} && HP={_q(rel)} python3 -c {_q(_READ_SCRIPT)}",
        )
        body = out[4:] if out[:4] in ("TXT:", "BIN:") else ""
        if out.startswith("ERR:"):
            raise HarnessSandboxError("文件不存在")
        if out.startswith("BIN:"):
            return {"path": rel, "name": posixpath.basename(rel),
                    "size": int(body or 0), "truncated": False,
                    "content": "（二进制文件，请下载后查看）", "binary": True}
        return {"path": rel, "name": posixpath.basename(rel),
                "size": len(body.encode("utf-8", "replace")),
                "truncated": "[文件较大，已截断]" in body,
                "content": body, "binary": False}


async def save_file(login_user: dict, dir_path: str, filename: str,
                    content: bytes, session_id=None) -> dict:
    """上传：直接经 backend.write_file 写原始字节进沙箱。

    后端专用文件 API（files.write_files），不经 shell、不受 Linux 单命令行参数
    128KiB 上限约束，也没有 base64 分块/解码与多次命令往返的开销；父目录由
    write_file 内部 mkdir -p 自建，无需再单独建目录。
    """
    if len(content) > UPLOAD_MAX:
        raise HarnessSandboxError(f"文件超过 {UPLOAD_MAX // 1024 // 1024}MB 限制")
    async with _sandbox_entry(int(login_user.get("user_id") or 0), session_id) as entry:
        target = _join_rel(dir_path, filename)
        backend = _backend(entry)
        abs_path = backend.join_path(entry["workdir"], target)
        try:
            await backend.write_file(abs_path, content)
        except HarnessSandboxError:
            raise
        except Exception as e:  # noqa: BLE001  write_file 后端/传输异常
            log.warning("harness sandbox write_file failed: path={} {}", abs_path, e)
            raise HarnessSandboxError(f"文件写入沙箱失败：{e}") from e
        # 回绝对路径，前端添加附件时直接把它作为 attachment.path 传给 /chat
        return {"name": posixpath.basename(target), "size": len(content),
                "path": abs_path}


async def delete_entry(login_user: dict, path: str, session_id=None) -> dict:
    """删除工作区里的一个文件或文件夹（文件夹连带里面的内容一起没）。

    作用域天然只在本人的那一只沙箱：workspace 由 _sandbox_entry 按 user_id 分配，
    路径经 _safe_rel 归一后恒落在 /workspace 以里，这里再单独拒删工作区根目录
    ——清空 workdir 等于把沙箱契约目录拆掉，后续对话与文件浏览都没了落点。

    删、查都走 backend 的专用文件 API（与 _pack_dir 清理临时 tar、技能刷新删旧
    副本同一颗 delete_path，不经 shell，目录连带子项一并删）。删前删后各一次
    exists 复核：本条链路吃过「命令没真执行但也不报错」的亏（见 list_dir 的空
    stdout 注释），不可逆操作不能靠「没抛异常」就当成功，否则前端报「已删除」
    而文件还在原地。
    """
    async with _sandbox_entry(int(login_user.get("user_id") or 0), session_id) as entry:
        rel = _safe_rel(path)
        if not rel:
            raise HarnessSandboxError("不能删除工作区根目录")
        backend = _backend(entry)
        abs_path = backend.join_path(entry["workdir"], rel)
        try:
            if not await backend.file_exists(abs_path):
                raise HarnessSandboxError("文件或目录不存在")
            await backend.delete_path(abs_path)
            if await backend.file_exists(abs_path):
                raise HarnessSandboxError("删除未生效（路径仍存在），请刷新目录后重试")
        except HarnessSandboxError:
            raise
        except Exception as e:  # noqa: BLE001  delete_path 后端/传输异常
            log.warning("harness sandbox delete failed: path={} {}", abs_path, e)
            raise HarnessSandboxError(f"删除失败：{e}") from e
        # 沙箱文件不绑会话，但删完至少该在当前目录列表里消失；留痕便于回溯误删
        log.info("harness sandbox deleted: workspace={} path={}",
                 entry["workspace_id"], rel)
        return {"path": abs_path, "name": posixpath.basename(rel)}


async def _stat_size(entry: dict, rel: str) -> int:
    """文件字节数（下载前的限额检查；目录返回 0）。"""
    out = await _run(
        entry, f"cd {_q(entry['workdir'])} && wc -c < {_q(rel)} 2>/dev/null || echo 0")
    try:
        return int(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return 0


async def _read_bytes(entry: dict, rel: str) -> tuple[bytes, str, bool]:
    """下载单文件：走 backend.read_file 直接取原始字节（size 检查在先）。

    不经 Bash 工具回传 base64——那个通道会把大段 stdout 截断，二进制被切
    成非 4 倍长度就报 base64 "Incorrect padding"（大文件必现）。read_file 是
    后端专用文件 API，整份返回、不经 shell。在已连接的 entry 作用域内调用。

    返回 (字节, 文件名, 是否目录)——目录场景由 _pack_dir 走 zip。
    """
    size = await _stat_size(entry, rel)
    if size > DOWNLOAD_MAX:
        raise HarnessSandboxError(f"文件超过 {DOWNLOAD_MAX // 1024 // 1024}MB 下载限制")
    backend = _backend(entry)
    abs_path = backend.join_path(entry["workdir"], rel)
    try:
        data = await backend.read_file(abs_path)
    except Exception as e:  # noqa: BLE001  read_file 文件缺失/后端异常
        log.warning("harness sandbox read_file failed: path={} {}", abs_path, e)
        raise HarnessSandboxError("文件不存在或读取失败") from e
    if not data:
        raise HarnessSandboxError("文件不存在或为空")
    return data, posixpath.basename(rel), False


async def _pack_dir(entry: dict, rel: str) -> tuple[bytes, str, bool]:
    """下载目录：沙箱内 tar.gz 落 /tmp 临时文件，再经 backend.read_file 取字节。

    同样避开 Bash 回传 base64 的大 stdout 截断坑（见 _read_bytes）。响应头按
    zip 呈现给浏览器。在已连接 entry 内调用。
    """
    backend = _backend(entry)
    tmp = f"/tmp/harness-dl-{secrets.token_hex(8)}.tar.gz"
    try:
        await _run(entry,
                   f"tar czf {_q(tmp)} -C {_q(entry['workdir'])} {_q(rel)} 2>/dev/null")
        data = await backend.read_file(tmp)
    except HarnessSandboxError:
        raise
    except Exception as e:  # noqa: BLE001
        log.warning("harness sandbox pack dir failed: rel={} {}", rel, e)
        raise HarnessSandboxError("目录不存在或打包失败") from e
    finally:
        try:
            await backend.delete_path(tmp)
        except Exception as e:  # noqa: BLE001
            log.warning("harness sandbox temp cleanup failed: {}", e)
    if not data:
        raise HarnessSandboxError("目录不存在或为空")
    if len(data) > DOWNLOAD_MAX:
        raise HarnessSandboxError(f"目录超过 {DOWNLOAD_MAX // 1024 // 1024}MB 下载限制")
    return data, f"{posixpath.basename(rel)}.zip", True


async def download(login_user: dict, path: str, session_id=None) -> tuple[bytes, str, bool]:
    """下载分流：文件回原样字节，目录打包 tar.gz（文件名带 .zip）。

    判型与读取/打包全在同一 _sandbox_entry 作用域内一次完成（避免重复
    attach/reattach）；判型在沙箱内一条 test 完成（D=目录/F=文件/N=不存在）。
    返回 (字节, 下载名, 是否目录)。
    """
    async with _sandbox_entry(int(login_user.get("user_id") or 0), session_id) as entry:
        rel = _safe_rel(path)
        if not rel:
            raise HarnessSandboxError("非法路径")
        kind = await _run(
            entry,
            f"cd {_q(entry['workdir'])} && (test -d {_q(rel)} && echo D "
            f"|| (test -f {_q(rel)} && echo F || echo N))",
        )
        marker = (kind.strip().splitlines() or ["N"])[-1][-1:]
        if marker == "D":
            return await _pack_dir(entry, rel)
        if marker == "F":
            return await _read_bytes(entry, rel)
        raise HarnessSandboxError("文件或目录不存在")
