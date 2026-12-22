# -*- coding: utf-8 -*-
"""MCP 连接认证：静态凭证注入 + 标准 MCP OAuth 2.1（PKCE）+ 设备码扫码 + token 缓存与过期校验。

认证方式取值（tb_mcp_server.auth_type）与它覆盖的 workbuddy 连接器形态：
- NONE   直连不带凭证。覆盖 workbuddy 的 auth={mode:'server-side'}（平台代持，
         客户端本来就不该带东西）；也是全部旧数据的默认值，行为与改造前完全一致。
- STATIC 静态凭证 → 按映射注入请求头 / URL query / STDIO 环境变量。覆盖实测里占多数的
         两种：setup.mcpServers.<n>.auth={type:'token',schema,headers:{H:{field,prefix}}}
         （104 个，header 名五花八门：Authorization/x-api-key/X-Tenant-Key/access-token…）
         与 urlTemplatedMcpServers 的 urlTemplate="…?ak=${VAR}"（14 个）。
         多字段（AK+SK、tenant+loginName+password）与 injectionRules 的多 token 注入
         都落在「多个 field → 多个 header」这一形状里，不需要额外概念。
- OAUTH  标准 MCP OAuth 2.1：/.well-known 发现 → RFC7591 动态注册 → 授权码 + PKCE
         → access_token（示例 1 小时）+ refresh_token（示例 30 天）自动续期。这就是
         「带 TTL 的页面跳转扫码登录」那类（24haowan-space / aiwho-warroom /
         beluga-mcp-prod / aimoderator 等），也是实测里 mode:'oauth' 的 18 个。
- DEVICE 设备码：device_authorization_endpoint 换 device_code/user_code/verification_uri
         → 用户去扫码或另一台设备打开链接输码 → 轮询 token_endpoint 直到不再返回
         authorization_pending（beishujiang 一类）。

凭证归属（tb_mcp_server.auth_scope）：
- SHARED 全平台共用一份（owner 在管理页填一次），静态凭证的默认；值存 auth_secret，
  绝不出现在任何响应体里。
- USER   每人一份（谁用谁认证），OAuth/设备码固定如此——扫码登进去的是个人身份，
  拿别人的 token 越权是事故。静态凭证也可选这档。

USER 档静态凭证的存放约定：值整份 JSON 存进 tb_mcp_credential.access_token，并用
auth_type='STATIC' 标记。不另开列是因为这批值没有过期语义（不带 TTL、不参与续期），
多一列只会让「哪份是 token、哪份是字段值」在库里变得难以分辨。

并发与失效口径：
- 本服务每次 MCP 调用都是现场建连（见 mcp_service 文件头），所以「注入」只发生在
  构造传输层那一刻，不存在持着旧 token 的长连接要刷新。
- 过期判定在取凭证时做：access_token 剩余 < _REFRESH_SKEW 秒就先用 refresh_token 续，
  续不上（refresh 也过期 / 被撤销）则标 EXPIRED 并抛 McpAuthError，让前端引导重连。
- 建连拿到 401 时调用方应 revoke_credential(mcp_id, user_id)：本模块不自动重试，因为
  MCP SDK 抛出的异常类型跨版本不稳定，把「401 → 请重新认证」的判断留在报错文案里更可控。
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from datetime import datetime, timedelta
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from sqlalchemy import delete, select

from common.common_log.log_init import log
from common.common_mysql.mysql import mysql_client
from common.common_redis.redis import client as redis_client
from service.service_workflow.models.agent_entity import McpCredential, McpServer

# ==================== 常量 ====================

AUTH_NONE = "NONE"
AUTH_STATIC = "STATIC"
AUTH_OAUTH = "OAUTH"
AUTH_DEVICE = "DEVICE"
AUTH_TYPES = (AUTH_NONE, AUTH_STATIC, AUTH_OAUTH, AUTH_DEVICE)

SCOPE_SHARED = "SHARED"
SCOPE_USER = "USER"

CRED_ACTIVE = "ACTIVE"
CRED_REVOKED = "REVOKED"
CRED_EXPIRED = "EXPIRED"

# access_token 到期前多少秒就提前续期：留够一次建连 + initialize 的余量，
# 免得卡在边界上、请求发出时正好过期（表现为一次莫名 401）
_REFRESH_SKEW = 60
# OAuth 授权跳转中间态（state → 现场信息）存活时间：够用户扫一次码
_STATE_TTL = 600
# 设备码轮询会话存活时间：设备码本身一般 15 分钟作废，取同量级上限
_DEVICE_TTL = 900
# 与 IdP 的握手超时（发现/注册/换 token 都是单次小请求，不该拖住页面）
_HTTP_TIMEOUT = 10.0
# PKCE 方法：只支持 S256 就够（MCP 规范强制 PKCE，plain 已废弃）
_PKCE_METHOD = "S256"
_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

# Redis 键前缀（与 common_constants.constant 的 PREFIX_* 同一命名风格）
_PREFIX_STATE = "mcp:oauth:state:"
_PREFIX_DEVICE = "mcp:device:pending:"


def _norm_auth(type_: Any) -> str:
    """认证方式归一：前端/外部 JSON 写小写、带中划线（如 mcp-oauth）也能认。"""
    text = str(type_ or AUTH_NONE).strip().upper().replace("-", "_")
    return text if text in AUTH_TYPES else AUTH_NONE


class McpAuthError(ValueError):
    """认证类错误：需要前端「去认证」而不是「改配置」。

    带 needs_auth 让调用方能区分「没认证/已过期（用户自己能解决）」与「端点配错了
    （要 owner 改配置）」，深度探索页据此决定是否弹现场认证框。
    """

    def __init__(self, message: str, *, needs_auth: bool = False, code: str = "MCP_AUTH"):
        super().__init__(message)
        self.code = code
        self.needs_auth = needs_auth


def _loads(raw: Optional[str], label: str) -> dict:
    """列值 → dict（空即空字典；非 JSON 对象按配置错误抛出，绝不静默当成没配）。"""
    if not raw or not str(raw).strip():
        return {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as e:
        raise McpAuthError(f"{label} 不是合法的 JSON 对象：{e}") from e
    if not isinstance(data, dict):
        raise McpAuthError(f"{label} 必须是 JSON 对象")
    return data


def soft_loads(raw: Optional[str]) -> dict:
    """只读口径（列表页/下拉）用的宽容版：脏数据回空对象而不是抱错。

    写入时已经 validate 过，这里再抛 ValueError 只会让整张列表页 500，
    比「这条连接的认证配置看不了」严重得多。
    """
    try:
        return _loads(raw, "auth_config")
    except McpAuthError:
        return {}


def dump_json(data: Any) -> Optional[str]:
    """dict → 列值（空对象存 NULL，避免列里塞一串 "{}" 占位）。"""
    if not data:
        return None
    return json.dumps(data, ensure_ascii=False)


# ==================== 声明校验（保存连接配置时调，防脏配置入库） ====================

def validate_auth_config(auth_type: str, auth_config: Optional[dict],
                         auth_scope: str, has_url: bool) -> dict:
    """校验并归一认证声明，返回 {authType, authConfig, authScope}（可直接落库）。

    :param has_url: 该连接是否已填 http 地址（OAUTH/DEVICE 靠它推 issuer，纯 STDIO 开不了）
    """
    type_ = _norm_auth(auth_type)
    scope = str(auth_scope or SCOPE_SHARED).strip().upper() or SCOPE_SHARED
    if type_ in (AUTH_OAUTH, AUTH_DEVICE):
        # 扫码登进去的是个人身份，绝不能退化成全平台共用一份 token
        scope = SCOPE_USER
    elif scope not in (SCOPE_SHARED, SCOPE_USER):
        raise McpAuthError(f"凭证归属不支持: {auth_scope}（可选 {SCOPE_SHARED}/{SCOPE_USER}）")
    cfg = dict(auth_config or {})
    if type_ == AUTH_NONE:
        return {"authType": AUTH_NONE, "authConfig": {}, "authScope": SCOPE_SHARED}
    if type_ == AUTH_STATIC:
        fields = cfg.get("fields") or []
        if not isinstance(fields, list) or not fields:
            raise McpAuthError("静态凭证至少要声明一个字段（fields）")
        keys: list = []
        for f in fields:
            key = str((f or {}).get("key") or "").strip()
            if not key:
                raise McpAuthError("静态凭证字段缺少 key")
            keys.append(key)
        if len(set(keys)) != len(keys):
            raise McpAuthError("静态凭证字段 key 重复")
        headers = cfg.get("headers") or {}
        query = cfg.get("query") or {}
        if not isinstance(headers, dict) or not isinstance(query, dict):
            raise McpAuthError("headers/query 必须是 JSON 对象")
        if not headers and not query:
            raise McpAuthError("静态凭证要声明注入位置（headers 或 query 至少一项）")
        for where, mapping in (("headers", headers), ("query", query)):
            for name, rule in mapping.items():
                field = str((rule or {}).get("field") or "").strip()
                if field and field not in keys:
                    raise McpAuthError(f"{where}.{name} 引用的字段 {field!r} 不在 fields 声明里")
        return {"authType": AUTH_STATIC, "authConfig": cfg, "authScope": scope}
    # OAuth / 设备码：既不能发现也不能手填的配置，存进去只会在认证时报一个看不懂的错
    if not has_url and not str(cfg.get("issuer") or "").strip():
        raise McpAuthError(f"{type_} 认证需要连接地址（用于发现授权服务器）或手填 issuer")
    return {"authType": type_, "authConfig": cfg, "authScope": scope}


# ==================== 凭证存取 ====================

def _now() -> datetime:
    """统一取 naive 本地时刻：expires_at 的写入与比较都走这个函数，
    不与 DB 的 CURRENT_TIMESTAMP 混用（应用与库可能处在不同时区的容器里）。"""
    return datetime.now()


def _expiry(payload: dict, key: str) -> Optional[datetime]:
    """token 响应里的 expires_in（秒）→ 绝对到期时刻；缺字段按不过期存。"""
    try:
        secs = int(payload.get(key) or 0)
    except (TypeError, ValueError):
        secs = 0
    return _now() + timedelta(seconds=secs) if secs > 0 else None


def _ts(value: Optional[datetime]) -> Optional[int]:
    """datetime → unix 秒（前端据此算倒计时；None 透传 = 显示「长期有效」）。"""
    return int(value.timestamp()) if value else None


async def get_credential(mcp_id: int, user_id: int) -> Optional[McpCredential]:
    async with mysql_client.get_session() as session:
        return (await session.execute(
            select(McpCredential).where(McpCredential.mcp_id == mcp_id,
                                        McpCredential.user_id == user_id)
        )).scalar_one_or_none()


async def save_credential(mcp_id: int, user_id: int, *, auth_type: str, payload: dict,
                          client_id: str = "", issuer: str = "") -> McpCredential:
    """写入/覆盖一个用户的凭证（(mcp_id,user_id) 唯一，有则改）。

    payload 是 token 端点的原始响应：只认标准字段（access_token/refresh_token/
    expires_in/refresh_expires_in/token_type/scope），厂商私有的附加字段一律丢弃。
    refresh_token 缺省时**保留旧值**：不少 IdP 续期时不下发新的 refresh_token，
    直接覆盖会把续期能力弄没（下一次就彻底要重连）。
    """
    access = str(payload.get("access_token") or "").strip()
    if not access:
        raise McpAuthError("授权服务器没有返回 access_token", code="MCP_AUTH_BAD_TOKEN")
    scope = str(payload.get("scope") or "").strip()[:500] or None
    async with mysql_client.get_session() as session:
        row = (await session.execute(
            select(McpCredential).where(McpCredential.mcp_id == mcp_id,
                                        McpCredential.user_id == user_id)
        )).scalar_one_or_none()
        if row is None:
            row = McpCredential(mcp_id=mcp_id, user_id=user_id)
            session.add(row)
        row.auth_type = auth_type
        row.access_token = access
        row.token_type = (str(payload.get("token_type") or "").strip() or "Bearer")[:32]
        row.scope = scope
        row.expires_at = _expiry(payload, "expires_in")
        row.refresh_expires_at = _expiry(payload, "refresh_expires_in")
        new_refresh = str(payload.get("refresh_token") or "").strip()
        if new_refresh:
            row.refresh_token = new_refresh
        row.client_id = (client_id or row.client_id or "")[:255] or None
        row.issuer = (issuer or row.issuer or "")[:255] or None
        row.status = CRED_ACTIVE
        await session.commit()
        await session.refresh(row)
        return row


async def save_user_values(row: McpServer, user_id: int, values: dict) -> None:
    """USER 档静态凭证：字段值整份 JSON 存 access_token（约定见模块 docstring）。"""
    blob = json.dumps(values, ensure_ascii=False)
    await save_credential(row.id, user_id, auth_type=AUTH_STATIC,
                          payload={"access_token": blob})


async def revoke_credential(mcp_id: int, user_id: int) -> bool:
    """断开认证（删行即断：下次取凭证自然走「未认证」分支，不必留 REVOKED 尸体）。"""
    async with mysql_client.get_session() as session:
        result = await session.execute(
            delete(McpCredential).where(McpCredential.mcp_id == mcp_id,
                                        McpCredential.user_id == user_id))
        await session.commit()
        return result.rowcount > 0


async def revoke_all(mcp_id: int, user_id: Optional[int] = None) -> int:
    """清一台连接名下的凭证（None=所有用户），并作废进行中的授权会话，回删除行数。

    update 换认证方式 / delete 删连接都必须调：连接没了就没人该再持有它的 token，
    半途的授权回调也不该把凭证写回一张已经换了认证模型的空档里。
    """
    async with mysql_client.get_session() as session:
        stmt = delete(McpCredential).where(McpCredential.mcp_id == mcp_id)
        if user_id is not None:
            stmt = stmt.where(McpCredential.user_id == user_id)
        result = await session.execute(stmt)
        await session.commit()
    await _drop_pending(mcp_id, user_id)
    return int(result.rowcount or 0)


async def _drop_pending(mcp_id: int, user_id: Optional[int] = None) -> None:
    """作废 Redis 里的中间态（OAuth state / 设备码会话）。

    state 键里没有 mcp_id（键名就是一串随机 state），只能整批扫一遍按值筛：这批键
    TTL 只有 10 分钟、量级是「正在扫码的人数」，扫不起事故。清失败只留短命垃圾键，
    不值得让它盖住主流程，所以整体吞异常。
    """
    try:
        redis = redis_client.client
        pattern = f"{_PREFIX_DEVICE}{mcp_id}:{user_id if user_id is not None else '*'}"
        gone: list = [key async for key in redis.scan_iter(match=pattern, count=200)]
        async for key in redis.scan_iter(match=f"{_PREFIX_STATE}*", count=200):
            raw = await redis.get(key)
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", "ignore")
            try:
                ctx = json.loads(raw) if raw else {}
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(ctx, dict) or int(ctx.get("mcpId") or 0) != mcp_id:
                continue
            if user_id is not None and int(ctx.get("userId") or 0) != user_id:
                continue
            gone.append(key)
        if gone:
            await redis_client.delete(*gone)
    except Exception as e:  # noqa: BLE001  Redis 抖动时宁可留几条短 TTL 的会话键
        log.warning("mcp pending auth cleanup failed mcp={} user={}: {}", mcp_id, user_id, e)


async def mark_expired(mcp_id: int, user_id: int) -> None:
    """续期失败 → 标 EXPIRED，让状态接口如实回「需要重新认证」。"""
    try:
        async with mysql_client.get_session() as session:
            cred = (await session.execute(
                select(McpCredential).where(McpCredential.mcp_id == mcp_id,
                                            McpCredential.user_id == user_id)
            )).scalar_one_or_none()
            if cred is not None:
                cred.status = CRED_EXPIRED
                await session.commit()
    except Exception as e:  # noqa: BLE001  标记失败不该盖住真正的认证错误
        log.warning("mcp credential mark expired failed mcp={} user={}: {}", mcp_id, user_id, e)


# ==================== OAuth 元数据发现（RFC 8414 / RFC 9728） ====================

def _origin(url: str) -> str:
    """scheme://host[:port]（丢掉 path）：MCP 单端点部署时 issuer 就是它。"""
    p = urlparse(url or "")
    if not p.scheme or not p.netloc:
        return ""
    return f"{p.scheme}://{p.netloc}"


def _join(base: str, path: str) -> str:
    return f"{base.rstrip('/')}/{path.lstrip('/')}" if base else path


async def _get_json(http: httpx.AsyncClient, url: str) -> Optional[dict]:
    try:
        r = await http.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError:
        return None
    if r.status_code >= 400:
        return None
    try:
        data = r.json()
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


async def _load_as_metadata(http: httpx.AsyncClient, issuer: str) -> Optional[dict]:
    """授权服务器元数据：先 RFC8414，再 OIDC  Discovery（部分实现只挂后者）。"""
    for path in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
        meta = await _get_json(http, _join(issuer, path))
        if meta:
            return meta
    return None


async def discover(mcp_url: str, cfg: Optional[dict] = None,
                   need_device: bool = False) -> dict:
    """发现授权服务器元数据，回可用端点集合（手填的永远优先于发现结果）。

    三级兜底，顺序即 MCP 授权规范的推荐顺序：
    1. auth_config 手填端点（私部署、IdP 不发 .well-known 时唯一出路）；
    2. issuer（手填或取 mcp_url 的 origin）上的 .well-known 元数据；
    3. MCP 端点回 401 且 WWW-Authenticate 带 resource_metadata= 时，先取那份 RFC9728
       元数据拿 authorization_servers[0]，再回到 2 —— aiwho-warroom 那类
       「MCP 端点与授权服务器不同域」的标准解法。

    :return: {issuer, authorizationEndpoint, tokenEndpoint, registrationEndpoint,
              deviceAuthorizationEndpoint, scopesSupported, pkceS256}
    """
    cfg = cfg or {}
    out: dict[str, Any] = {
        "issuer": str(cfg.get("issuer") or _origin(mcp_url)).rstrip("/"),
        "authorizationEndpoint": str(cfg.get("authorizeUrl") or ""),
        "tokenEndpoint": str(cfg.get("tokenUrl") or ""),
        "registrationEndpoint": str(cfg.get("registrationUrl") or ""),
        "deviceAuthorizationEndpoint": str(cfg.get("deviceAuthorizationUrl") or ""),
        "scopesSupported": str(cfg.get("scopes") or ""),
        "pkceS256": True,
    }
    got = out["authorizationEndpoint"] and out["tokenEndpoint"] \
        and (out["deviceAuthorizationEndpoint"] or not need_device)
    if got:
        return out
    if not out["issuer"]:
        raise McpAuthError("连接地址不是 http(s) 绝对地址，无法发现授权服务器")

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True,
                                 trust_env=False) as http:
        meta = await _load_as_metadata(http, out["issuer"])
        if not meta:
            prov = await _resource_metadata(http, mcp_url)
            servers = (prov or {}).get("authorization_servers") or []
            if servers and str(servers[0]).rstrip("/") != out["issuer"]:
                out["issuer"] = str(servers[0]).rstrip("/")
                meta = await _load_as_metadata(http, out["issuer"])
        if not meta:
            # MCP 端点与授权服务器同域、但只在 root 的 .well-known 上发布（RFC8414 允许
            # 按 issuer 路径拼），_load_as_metadata 已覆盖；仍拿不到就只能请手填
            meta = {}

    out["authorizationEndpoint"] = out["authorizationEndpoint"] \
        or str(meta.get("authorization_endpoint") or "")
    out["tokenEndpoint"] = out["tokenEndpoint"] or str(meta.get("token_endpoint") or "")
    out["registrationEndpoint"] = out["registrationEndpoint"] \
        or str(meta.get("registration_endpoint") or "")
    out["deviceAuthorizationEndpoint"] = out["deviceAuthorizationEndpoint"] \
        or str(meta.get("device_authorization_endpoint") or "")
    if not out["scopesSupported"]:
        scopes = meta.get("scopes_supported")
        if isinstance(scopes, list) and scopes:
            out["scopesSupported"] = " ".join(str(s) for s in scopes)
    methods = meta.get("code_challenge_methods_supported") or []
    out["pkceS256"] = not methods or _PKCE_METHOD in methods
    if not out["tokenEndpoint"]:
        raise McpAuthError(
            f"没能从 {out['issuer']} 发现 token_endpoint：在认证配置里手填 tokenUrl/authorizeUrl，"
            "或确认该服务发布了 /.well-known/oauth-authorization-server")
    return out


async def _resource_metadata(http: httpx.AsyncClient, mcp_url: str) -> Optional[dict]:
    """从 MCP 端点的 401 回执里取 RFC9728 受保护资源元数据。

    先直接 GET 一次 MCP 端点（不发 JSON-RPC）：实现要么回 401 + WWW-Authenticate
    带着 resource_metadata，要么把这份元数据平铺在 /.well-known/oauth-protected-resource，
    两种都试。
    """
    rm_url = ""
    try:
        r = await http.get(mcp_url, headers={"Accept": "application/json, text/event-stream"})
        if r.status_code == 401:
            www = (r.headers.get("www-authenticate") or "").replace(",", "&").replace(" ", "&")
            for seg in parse_qs(www).get("resource_metadata", []):
                if seg:
                    rm_url = seg
                    break
    except httpx.HTTPError:
        pass
    if not rm_url:
        rm_url = _join(_origin(mcp_url), "/.well-known/oauth-protected-resource")
    return await _get_json(http, rm_url)


# ==================== 动态客户端注册（RFC 7591） ====================

async def ensure_client_id(meta: dict, cfg: dict, redirect_uri: str, mcp_id: int,
                           user_id: int) -> str:
    """拿到可用的 client_id：配置写死优先 → 复用上次注册结果 → 动态注册。

    公共客户端（与 native/SPA 同款定位）不申请 client_secret：我们手上有 PKCE，
    而服务端没有安全处所能放住这份 secret（塞进 auth_config 等于明文入库）。
    """
    preset = str(cfg.get("clientId") or "").strip()
    if preset:
        return preset
    issuer = meta.get("issuer") or ""
    cached = await get_credential(mcp_id, user_id)
    # 同一个 issuer 才敢复用：换了授权服务器，注册的 client 也就作废了
    if cached and cached.client_id and (cached.issuer or "") == issuer:
        return cached.client_id
    endpoint = meta.get("registrationEndpoint") or ""
    if not endpoint:
        # 没有 registration_endpoint 又没配 clientId：只能按「该授权服务器接受匿名公共
        # 客户端」试。真实里不少 MCP 网关就是这么设计的，给个稳定默认值比直接报错友好
        return "dragon-ai-mcp"
    body = {
        "client_name": "DRAGON-AI MCP Client",
        "redirect_uris": [redirect_uri] if redirect_uri else [],
        "grant_types": ["authorization_code", "refresh_token", _DEVICE_GRANT],
        "response_types": ["code"],
        # token 端点认证方式：PKCE 公共客户端的标准取值
        "token_endpoint_auth_method": "none",
        "client_uri": "https://github.com/Anton2025-11-06/DRAGON-AI",
    }
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True,
                                     trust_env=False) as http:
            r = await http.post(endpoint, json=body, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise McpAuthError(f"动态注册客户端失败：{type(e).__name__}: {e}") from e
    try:
        data = r.json() if r.text else {}
    except (json.JSONDecodeError, ValueError):
        data = {}
    if r.status_code >= 400 or not isinstance(data, dict) or not data.get("client_id"):
        detail = (data or {}).get("error_description") if isinstance(data, dict) else None
        raise McpAuthError(
            f"动态注册客户端失败 {str(data.get('error')) if isinstance(data, dict) and data else f'HTTP {r.status_code}'}"
            f"：{detail or str(r.text)[:200]}")
    if data.get("client_secret"):
        # 对方发了 secret 但我们不用（PKCE 已够）：只记一行，绝不入库避免明文凭证
        log.info("mcp dynamic registration returned a client_secret (ignored, PKCE in use)")
    return str(data["client_id"])


# ==================== PKCE 与授权跳转 ====================

def _pkce_pair() -> tuple:
    """(code_verifier, code_challenge)：verifier 取 RFC7636 长度上限附近，
    challenge = base64url(sha256(verifier)) 去 padding。"""
    verifier = secrets.token_urlsafe(64)[:128]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


async def start_oauth(row: McpServer, user_id: int, redirect_uri: str) -> dict:
    """起一次授权码 + PKCE 跳转，回前端要用的 authorizeUrl（新开窗口/内嵌都行）。

    state 里绑好 mcp_id/user_id/code_verifier：回调是浏览器直接打过来的（无登录态），
    只能靠 state 认回「这是谁的哪台连接」——所以 state 必须一次性、短 TTL、服务端存。
    """
    cfg = _loads(row.auth_config, "auth_config")
    meta = await discover(row.url or "", cfg)
    if not meta["authorizationEndpoint"]:
        raise McpAuthError("没能发现 authorization_endpoint，请在认证配置里手填 authorizeUrl")
    if not meta.get("pkceS256"):
        log.warning("mcp oauth server={} 不支持 S256，PKCE 可能失效", row.id)
    client_id = await ensure_client_id(meta, cfg, redirect_uri, row.id, user_id)
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": _PKCE_METHOD,
    }
    scope = str(cfg.get("scopes") or meta.get("scopesSupported") or "").strip()
    if scope:
        params["scope"] = scope
    resource = str(cfg.get("resource") or row.url or "").strip()
    if resource:
        # RFC8707 resource indicator：MCP 授权规范要求带上，否则部分网关会发一个
        # audience 不对的 token（换到 token 照样 401，是最难查的一种失败）
        params["resource"] = resource
    authorize_url = f"{meta['authorizationEndpoint']}?{urlencode(params)}"
    await redis_client.set(_PREFIX_STATE + state, {
        "mcpId": row.id, "userId": user_id, "verifier": verifier,
        "clientId": client_id, "redirectUri": redirect_uri,
        "issuer": meta.get("issuer") or "", "tokenUrl": meta.get("tokenEndpoint") or "",
    }, expire=_STATE_TTL)
    log.info("mcp oauth start: id={} user={} issuer={}", row.id, user_id, meta.get("issuer"))
    return {"authorizeUrl": authorize_url, "state": state, "expiresIn": _STATE_TTL,
            "issuer": meta.get("issuer") or "",
            "scanHint": str(cfg.get("scanHint") or "在新窗口完成登录/扫码，回来后自动继续")}


async def complete_oauth(state: str, code: str) -> dict:
    """回调换 token（浏览器跳转触发，无登录态，身份从 state 里取）。"""
    raw = await redis_client.get(_PREFIX_STATE + state, to_dict=True)
    if not isinstance(raw, dict) or not raw:
        raise McpAuthError("授权会话已过期或不存在，请重新发起认证",
                           needs_auth=True, code="MCP_AUTH_STATE")
    await redis_client.delete(_PREFIX_STATE + state)
    row = await _load_server(int(raw.get("mcpId") or 0))
    if row is None:
        raise McpAuthError("MCP 连接不存在（已被删除？）")
    cfg = _loads(row.auth_config, "auth_config")
    token_url = str(raw.get("tokenUrl") or cfg.get("tokenUrl") or "")
    if not token_url:
        # 发起与回调可能落在不同 worker、且发现结果不该塞进 Redis：这里现发现一次
        meta = await discover(row.url or "", cfg)
        token_url = meta.get("tokenEndpoint") or ""
    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": str(raw.get("clientId") or ""),
        "redirect_uri": str(raw.get("redirectUri") or ""),
        "code_verifier": str(raw.get("verifier") or ""),
        "client_secret": str(cfg.get("clientSecret") or ""),
    }
    tokens = await _post_token(token_url, payload, auth=_basic_auth(cfg, payload["client_id"]))
    cred = await save_credential(row.id, int(raw.get("userId") or 0), auth_type=AUTH_OAUTH,
                                 payload=tokens, client_id=payload["client_id"],
                                 issuer=str(raw.get("issuer") or ""))
    log.info("mcp oauth done: id={} user={} expires_at={}", cred.mcp_id, cred.user_id,
             cred.expires_at)
    return {"mcpId": cred.mcp_id, "userId": cred.user_id, "expiresAt": _ts(cred.expires_at)}


def _basic_auth(cfg: dict, client_id: str) -> Optional[tuple]:
    """部分 IdP 要求 client_secret_basic；没配 secret 就不带。"""
    secret = str(cfg.get("clientSecret") or "").strip()
    return (client_id, secret) if secret and client_id else None


async def _post_token(url: str, payload: dict,
                      auth: Optional[tuple] = None) -> dict:
    """打 token_endpoint：表单编码（OAuth 规范要求，不是 JSON）。"""
    if not url:
        raise McpAuthError("缺少 token_endpoint，请在认证配置里手填 tokenUrl")
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True,
                                     trust_env=False) as http:
            r = await http.post(url, data={k: v for k, v in payload.items() if v}, auth=auth,
                                headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise McpAuthError(f"请求授权服务器失败：{type(e).__name__}: {e}") from e
    try:
        data = r.json() if r.text else {}
    except (json.JSONDecodeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if r.status_code >= 400:
        raise McpAuthError(
            f"换取令牌失败 {data.get('error') or f'HTTP {r.status_code}'}："
            f"{data.get('error_description') or str(r.text)[:200]}", code="MCP_AUTH_TOKEN")
    return data


async def _load_server(mcp_id: int) -> Optional[McpServer]:
    async with mysql_client.get_session() as session:
        return (await session.execute(
            select(McpServer).where(McpServer.id == mcp_id))).scalar_one_or_none()


# ==================== 设备码（扫码/跨设备授权） ====================

def _device_key(mcp_id: int, user_id: int) -> str:
    return f"{_PREFIX_DEVICE}{mcp_id}:{user_id}"


async def start_device(row: McpServer, user_id: int) -> dict:
    """申请设备码：回 verification_uri + user_code + 轮询节奏，前端展示并定时 poll。

    verification_uri_complete（已带上 user_code 的整链接）有就给——手机上直接点开最省事；
    没有则前端按 verification_uri + user_code 两段呈现（标准设备码 UX）。
    """
    cfg = _loads(row.auth_config, "auth_config")
    meta = await discover(row.url or "", cfg, need_device=True)
    endpoint = meta.get("deviceAuthorizationEndpoint") or ""
    if not endpoint:
        raise McpAuthError(
            "该授权服务器未提供 device_authorization_endpoint："
            "若它其实是「跳转登录页 + 回跳带 code」，请把认证方式改成 OAUTH；"
            "若确认支持设备码但没发布元数据，请在认证配置里手填 deviceAuthorizationUrl")
    client_id = await ensure_client_id(meta, cfg, "", row.id, user_id)
    payload = {"client_id": client_id}
    scope = str(cfg.get("scopes") or meta.get("scopesSupported") or "").strip()
    if scope:
        payload["scope"] = scope
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True,
                                     trust_env=False) as http:
            r = await http.post(endpoint, data=payload, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise McpAuthError(f"申请设备码失败：{type(e).__name__}: {e}") from e
    try:
        data = r.json() if r.text else {}
    except (json.JSONDecodeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if r.status_code >= 400 or not data.get("device_code"):
        raise McpAuthError(
            f"申请设备码失败 {data.get('error') or f'HTTP {r.status_code}'}："
            f"{data.get('error_description') or str(r.text)[:200]}")
    # 会话 TTL 取 device_code 剩余寿命与本平台上限的较小值：IdP 说 600 秒就不该留 900
    ttl = min(int(data.get("expires_in") or _DEVICE_TTL), _DEVICE_TTL)
    await redis_client.set(_device_key(row.id, user_id), {
        "deviceCode": str(data["device_code"]), "userCode": str(data.get("user_code") or ""),
        "tokenEndpoint": meta.get("tokenEndpoint") or "", "clientId": client_id,
        "clientSecret": str(cfg.get("clientSecret") or ""),
        "issuer": meta.get("issuer") or "", "interval": int(data.get("interval") or 5),
        "lastPoll": 0, "ttl": ttl,
    }, expire=ttl)
    return {"verificationUri": str(data.get("verification_uri") or ""),
            "verificationUriComplete": str(data.get("verification_uri_complete")
                                           or data.get("verification_uri") or ""),
            "userCode": str(data.get("user_code") or ""), "expiresIn": ttl,
            "interval": int(data.get("interval") or 5)}


async def poll_device(row: McpServer, user_id: int) -> dict:
    """轮询一次设备码，回 {status, authorized, expiresIn?, interval?, waitSeconds?}。

    status：pending（还没扫）/ authorized / slow_down（放慢节奏，回新 interval）/
            denied / expired / none（没有在进行的授权）。
    轮询频率由服务端按 interval 兜住（Redis 记 lastPoll）：前端定时器被浏览器节流、
    或用户多开了几个页签时 IdP 会回 slow_down，这里统一翻译成同一个形状给前端。
    """
    ctx = await redis_client.get(_device_key(row.id, user_id), to_dict=True)
    if not isinstance(ctx, dict) or not ctx:
        return {"status": "none", "authorized": False}
    cfg = _loads(row.auth_config, "auth_config")
    interval = max(int(ctx.get("interval") or 5), 1)
    ttl = max(int(ctx.get("ttl") or _DEVICE_TTL), 30)
    now = int(time.time())
    last = int(ctx.get("lastPoll") or 0)
    if now - last < interval:
        return {"status": "pending", "authorized": False, "interval": interval,
                "waitSeconds": interval - (now - last)}
    await redis_client.set(_device_key(row.id, user_id), {**ctx, "lastPoll": now}, expire=ttl)
    secret = str(ctx.get("clientSecret") or "")
    tokens = await _poll_token(ctx.get("tokenEndpoint") or "", {
        "grant_type": _DEVICE_GRANT, "device_code": ctx.get("deviceCode") or "",
        "client_id": ctx.get("clientId") or "", "client_secret": secret,
    }, auth=(ctx.get("clientId"), secret) if secret else None)
    error = str(tokens.get("error") or "")
    if not error and tokens.get("access_token"):
        await redis_client.delete(_device_key(row.id, user_id))
        await save_credential(row.id, user_id, auth_type=AUTH_DEVICE, payload=tokens,
                              client_id=str(ctx.get("clientId") or ""),
                              issuer=str(ctx.get("issuer") or ""))
        log.info("mcp device auth done: id={} user={}", row.id, user_id)
        return {"status": "authorized", "authorized": True,
                "expiresAt": _ts(_expiry(tokens, "expires_in"))}
    if error == "authorization_pending":
        return {"status": "pending", "authorized": False, "interval": interval}
    if error == "slow_down":
        interval += 5
        await redis_client.set(_device_key(row.id, user_id),
                               {**ctx, "interval": interval}, expire=ttl)
        return {"status": "slow_down", "authorized": False, "interval": interval}
    await redis_client.delete(_device_key(row.id, user_id))
    if error in ("expired_token", "invalid_grant"):
        return {"status": "expired", "authorized": False}
    return {"status": "denied", "authorized": False,
            "message": str(tokens.get("error_description") or error or "授权未完成")}


async def _poll_token(url: str, payload: dict, auth: Optional[tuple] = None) -> dict:
    """设备码轮询专用：把 authorization_pending 这类 400 当正常回执交回调用方判断。"""
    if not url:
        raise McpAuthError("缺少 token_endpoint，请在认证配置里手填 tokenUrl")
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True,
                                     trust_env=False) as http:
            r = await http.post(url, data={k: v for k, v in payload.items() if v}, auth=auth,
                                headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise McpAuthError(f"轮询授权状态失败：{type(e).__name__}: {e}") from e
    try:
        data = r.json() if r.text else {}
    except (json.JSONDecodeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if r.status_code >= 400 and not data.get("error"):
        data["error"] = f"HTTP {r.status_code}"
        data["error_description"] = str(r.text)[:200]
    return data


# ==================== 取有效凭证（过期校验 + 自动续期） ====================

def _is_expired(expires_at: Optional[datetime]) -> bool:
    return bool(expires_at) and expires_at - _now() <= timedelta(seconds=_REFRESH_SKEW)


async def _refresh(row: McpServer, cred: McpCredential, cfg: dict) -> Optional[dict]:
    """用 refresh_token 续一次；续不上回 None（调用方标 EXPIRED 并引导重连）。"""
    if not cred.refresh_token:
        return None
    if cred.refresh_expires_at and cred.refresh_expires_at <= _now():
        log.info("mcp refresh token expired id={} user={}", row.id, cred.user_id)
        return None
    try:
        meta = await discover(row.url or "", cfg)
    except McpAuthError as e:
        log.warning("mcp refresh discover failed id={}: {}", row.id, e)
        return None
    client_id = cred.client_id or str(cfg.get("clientId") or "")
    payload = {
        "grant_type": "refresh_token", "refresh_token": cred.refresh_token,
        "client_id": client_id, "client_secret": str(cfg.get("clientSecret") or ""),
        # 续期也要带 resource：不带时部分网关会发一个 audience 缺省的 token
        "resource": str(cfg.get("resource") or row.url or ""),
    }
    try:
        return await _post_token(cfg.get("tokenUrl") or meta.get("tokenEndpoint") or "",
                                 payload, auth=_basic_auth(cfg, client_id))
    except McpAuthError as e:
        log.warning("mcp refresh failed id={} user={}: {}", row.id, cred.user_id, e)
        return None


def _required_error(row: McpServer, user_id: int) -> McpAuthError:
    """「该认证了却没认证」的统一报错。

    user_id<=0 单独措辞：API Key / 定时触发的执行里根本没有用户，页面上再怎么点
    认证也不会多出这份凭证 —— 不说清这层，排障的人会对着一条无人发起的流程反复
    找「在哪里扫码」。
    """
    if int(user_id or 0) <= 0:
        return McpAuthError(
            f"MCP 连接「{row.name}」是按用户认证的（每人一份凭证），而本次执行没有用户身份"
            "（API Key / 定时触发不带用户），无法完成认证；请把该连接的凭证归属改为共享，"
            "或改由页面发起执行",
            needs_auth=True, code="MCP_AUTH_NO_USER")
    return McpAuthError(f"MCP 连接「{row.name}」尚未认证，请先完成连接认证",
                        needs_auth=True, code="MCP_AUTH_REQUIRED")


async def get_access_token(row: McpServer, user_id: int) -> dict:
    """取一个当前可用的访问令牌（剩余时间不足先自动续期）。

    :raises McpAuthError: 未认证 / 已过期且续不上（needs_auth=True）
    """
    cfg = _loads(row.auth_config, "auth_config")
    cred = await get_credential(row.id, user_id)
    if cred is None or not cred.access_token or cred.status == CRED_REVOKED:
        raise _required_error(row, user_id)
    if cred.status == CRED_EXPIRED or _is_expired(cred.expires_at):
        tokens = await _refresh(row, cred, cfg)
        if not tokens:
            await mark_expired(row.id, user_id)
            raise McpAuthError(f"MCP 连接「{row.name}」的登录态已过期，请重新认证",
                               needs_auth=True, code="MCP_AUTH_EXPIRED")
        cred = await save_credential(row.id, user_id, auth_type=cred.auth_type or AUTH_OAUTH,
                                     payload=tokens, client_id=cred.client_id or "",
                                     issuer=cred.issuer or "")
    return {"accessToken": cred.access_token, "tokenType": cred.token_type or "Bearer",
            "expiresAt": _ts(cred.expires_at), "scope": cred.scope or ""}


# ==================== 注入：凭证 → headers / query ====================

def _render(values: dict, rule: dict) -> str:
    """按 {field, prefix} 或 {template} 渲染一个注入值。

    prefix 对齐 workbuddy 的 headers.Authorization.prefix="Bearer "；template 是给
    「一个头里塞多个字段」这类（value_template:"Bearer ${access_token}"）留的口子。
    """
    template = str(rule.get("template") or "").strip()
    if template:
        out = template
        for key, val in values.items():
            out = out.replace(f"${{{key}}}", str(val))
        return out.strip()
    field = str(rule.get("field") or "").strip()
    raw = values.get(field)
    if raw in (None, ""):
        return ""
    return f"{rule.get('prefix') or ''}{raw}"


def public_config(cfg: Optional[dict]) -> dict:
    """auth_config 下发前端前的脱敏：声明结构原样给，密钥一律只回「已配置」布尔。

    clientSecret 是动态注册之外手填的机密，写回表单等于把它交给每个能看到这条
    连接的人；前端靠 hasClientSecret 显示「已配置（留空不改动）」。
    """
    out = dict(cfg or {})
    out["hasClientSecret"] = bool(str(out.get("clientSecret") or "").strip())
    out.pop("clientSecret", None)
    return out


def _mapping_values(cfg: dict, values: dict) -> tuple:
    """声明 + 值 → (headers, query)，任一映射项取不到值就丢掉该项。"""
    headers = {}
    for name, rule in (cfg.get("headers") or {}).items():
        v = _render(values, rule or {})
        if v:
            headers[str(name)] = v
    query = {}
    for name, rule in (cfg.get("query") or {}).items():
        v = _render(values, rule or {})
        if v:
            query[str(name)] = v
    return headers, query


async def resolve_values(row: McpServer, user_id: int) -> dict:
    """取「当前用户该带的静态凭证字段值」：USER 档读凭证表，SHARED 档读连接的 auth_secret。"""
    if row.auth_scope != SCOPE_USER:
        return _loads(row.auth_secret, "auth_secret")
    cred = await get_credential(row.id, user_id)
    if cred is None or not cred.access_token:
        raise _required_error(row, user_id)
    try:
        values = json.loads(cred.access_token)
    except (json.JSONDecodeError, TypeError) as e:
        raise McpAuthError(f"MCP 连接「{row.name}」的凭证内容异常，请重新认证",
                           needs_auth=True, code="MCP_AUTH_BAD_VALUES") from e
    if not isinstance(values, dict):
        raise McpAuthError(f"MCP 连接「{row.name}」的凭证内容异常，请重新认证",
                           needs_auth=True, code="MCP_AUTH_BAD_VALUES")
    return values


async def build_injection(row: McpServer, user_id: int) -> tuple:
    """按认证方式算出该带的 (headers, query)；回 ({}, {}) = 不需要注入。

    STDIO 传输拿不到 headers，调用方（mcp_service）会把这份值并进子进程环境变量，
    与 workbuddy 在 mcp.json 里写 env 的做法一致。
    """
    type_ = _norm_auth(row.auth_type)
    if type_ == AUTH_NONE:
        return {}, {}
    cfg = _loads(row.auth_config, "auth_config")
    if type_ == AUTH_STATIC:
        values = await resolve_values(row, user_id)
        headers, query = _mapping_values(cfg, values)
        if not headers and not query:
            raise McpAuthError(f"MCP 连接「{row.name}」的静态凭证还没填写完整",
                               needs_auth=True, code="MCP_AUTH_REQUIRED")
        return headers, query
    token = await get_access_token(row, user_id)
    values = {"access_token": token["accessToken"], "token_type": token["tokenType"]}
    mapping = cfg.get("headers") or {"Authorization": {"field": "access_token",
                                                      "prefix": f"{token['tokenType']} "}}
    headers, query = _mapping_values({"headers": mapping, "query": cfg.get("query") or {}},
                                     values)
    if not headers and not query:
        headers = {"Authorization": f"{token['tokenType']} {token['accessToken']}"}
    return headers, query


def missing_static_fields(cfg: dict, values: dict) -> list:
    """声明里标了必填、但当前取不到值的字段（前端据此提示还差哪几项）。

    只看 required：映射到 header 但没标必填的字段（可选的 tenantId 一类）留空是合法
    配置，注入时本来就按缺字段跳过（见 _mapping_values），把它算进「没填完」会让
    这条连接的状态永远红着、又指不出真正缺什么。
    """
    out: list = []
    for item in cfg.get("fields") or []:
        f = item or {}
        key = str(f.get("key") or "").strip()
        if key and f.get("required", True) and not str((values or {}).get(key) or "").strip():
            out.append(key)
    return sorted(out)


async def build_stdio_env(row: McpServer, user_id: int) -> dict:
    """STDIO 子进程的环境变量注入（字段名即环境变量名，对齐 workbuddy mcp.json 的 env）。

    声明里走 query 映射的那批（urlTemplate 一类）在子进程场景没有落点，折叠成
    大写同名变量交出去：STDIO server 通常本来就读这些环境变量（AK / TOKEN 等）。
    """
    type_ = _norm_auth(row.auth_type)
    if type_ == AUTH_NONE:
        return {}
    cfg = _loads(row.auth_config, "auth_config")
    if type_ == AUTH_STATIC:
        values = await resolve_values(row, user_id)
        env = {str(k).upper(): str(v) for k, v in values.items() if v not in (None, "")}
        for name, rule in (cfg.get("query") or {}).items():
            v = _render(values, rule or {})
            if v:
                env[str(name).upper()] = v
        if not env:
            raise McpAuthError(f"MCP 连接「{row.name}」的静态凭证还没填写完整",
                               needs_auth=True, code="MCP_AUTH_REQUIRED")
        return env
    token = await get_access_token(row, user_id)
    return {"MCP_ACCESS_TOKEN": token["accessToken"],
            "MCP_TOKEN_TYPE": token["tokenType"],
            **{f"MCP_{k}": str(v) for k, v in (cfg.get("env") or {}).items() if v}}


async def auth_states(rows: list, user_id: int) -> dict:
    """批量算一批连接对当前用户的认证状态（下拉/picker 用，一次查完不 N+1）。

    :return: {mcp_id: {authorized, expired, expiresAt}}——只给需要轮询的那三键，
             配置详情仍走单点的 auth_status（那里才要下发 authConfig）。
    """
    wanted = [r.id for r in rows if _norm_auth(r.auth_type) != AUTH_NONE]
    if not wanted:
        return {}
    async with mysql_client.get_session() as session:
        creds = (await session.execute(
            select(McpCredential).where(McpCredential.mcp_id.in_(wanted),
                                        McpCredential.user_id == user_id)
        )).scalars().all()
    by_id = {c.mcp_id: c for c in creds}
    out: dict = {}
    for r in rows:
        type_ = _norm_auth(r.auth_type)
        if type_ == AUTH_NONE:
            continue
        cred = by_id.get(r.id)
        if type_ == AUTH_STATIC:
            # 静态凭证不看 expires_at（无 TTL 语义），只看「必填项填齐了没有」；
            # USER 档那份值整份 JSON 存在 access_token 里（约定见模块 docstring）
            values = soft_loads(r.auth_secret) if r.auth_scope != SCOPE_USER \
                else soft_loads(cred.access_token if cred else None)
            out[r.id] = {"authorized": bool(values)
                         and not missing_static_fields(soft_loads(r.auth_config), values),
                         "expired": False, "expiresAt": None}
            continue
        if cred is None:
            out[r.id] = {"authorized": False, "expired": False, "expiresAt": None}
            continue
        out[r.id] = {
            "authorized": cred.status == CRED_ACTIVE and not _is_expired(cred.expires_at),
            "expired": cred.status == CRED_EXPIRED or bool(cred.expires_at) \
                and cred.expires_at <= _now(),
            "expiresAt": _ts(cred.expires_at),
        }
    return out


async def auth_status(row: McpServer, user_id: int) -> dict:
    """一台连接对「当前用户」的认证状态（不含任何 token 原文）。"""
    type_ = _norm_auth(row.auth_type)
    cfg = _loads(row.auth_config, "auth_config")
    out = {
        "authType": type_, "authScope": row.auth_scope or SCOPE_SHARED,
        "authConfig": public_config(cfg), "needsAuth": type_ != AUTH_NONE,
        "authorized": False, "expired": False, "expiresAt": None, "canRefresh": False,
        "missingFields": [],
    }
    if type_ == AUTH_NONE:
        out.update(needsAuth=False, authorized=True)
        return out
    if type_ == AUTH_STATIC:
        values = await _safe_values(row, user_id)
        out["missingFields"] = missing_static_fields(cfg, values)
        # 只校缺项不够：全字段都标为可选时不填也算“补齐了”，但一条都注入不出去
        out["authorized"] = bool(values) and not out["missingFields"]
        return out
    cred = await get_credential(row.id, user_id)
    if cred is None:
        return out
    out["authorized"] = cred.status == CRED_ACTIVE and not _is_expired(cred.expires_at)
    out["expired"] = cred.status == CRED_EXPIRED or bool(cred.expires_at) \
        and cred.expires_at <= _now()
    out["expiresAt"] = _ts(cred.expires_at)
    out["canRefresh"] = bool(cred.refresh_token)
    out["scope"] = cred.scope or ""
    out["issuer"] = cred.issuer or ""
    return out


async def _safe_values(row: McpServer, user_id: int) -> dict:
    """状态查询专用：取不到凭证就回空对象，绝不为「还没认证」这种正常态抛错。"""
    try:
        return await resolve_values(row, user_id)
    except McpAuthError:
        return {}
