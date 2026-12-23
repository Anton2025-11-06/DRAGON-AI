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
- CLI    第五类 CLI 托管：厂商不给 MCP 配置、只给一条登录命令（npm 装的 CLI，如
         dingtalk-workspace-cli 的 `dws auth login -y --no-browser`），登录态落在那台
         机器的 CLI 私有目录里。平台照样不碰 code，只做「沙箱内后台跑登录命令 →
         从输出里抠授权链接 → 轮询状态命令 → 把 token 收回凭证库」。执行通道只有
         harness 的沙箱有，所以这一类的认证口挂在 service_harness，只能从深度探索页
         现场发起，MCP 列表页不支持（那边根本没有可执行命令的沙箱）。

凭证归属（tb_mcp_server.auth_scope）：
- SHARED 全平台共用一份（owner 在管理页填一次），静态凭证的默认；值存 auth_secret，
  绝不出现在任何响应体里。
- USER   每人一份（谁用谁认证），OAuth/设备码/CLI 固定如此——扫码登进去的是个人身份，
  拿别人的 token 越权是事故。静态凭证也可选这档。

USER 档静态凭证的存放约定：值整份 JSON 存进 tb_mcp_credential.access_token，并用
auth_type='STATIC' 标记。不另开列是因为这批值没有过期语义（不带 TTL、不参与续期），
多一列只会让「哪份是 token、哪份是字段值」在库里变得难以分辨。

OAUTH 遇到非标 IdP 时的四个口子（钉钉一类：端点没有 .well-known，参数名与编码方式
全是厂商自己的），都开在 auth_config 上，标准 OAuth 一个都不填、行为不变：
- pkce=false          授权跳转不拼 code_challenge/code_challenge_method（有的厂商直接拒）；
- tokenBody="json"    换 token 用 JSON 请求体而不是 OAuth 规范的表单编码；
- paramAliases        出站参数改名，如 {"grant_type":"grantType","client_id":"clientId"}；
- authorizeParams     往授权跳转追加厂商私有参数，如 {"prompt":"consent"}；
- resource=false      不发 RFC8707 的 resource 参数（厂商不认，带上会报参数非法）。
入站方向不靠配置：响应体同时认 snake_case 与 camelCase（见 _KEYS_*），钉钉回
accessToken/expireIn 也能落库。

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
import re
import secrets
import shlex
import time
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import parse_qs, quote, urlencode, urlparse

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
AUTH_CLI = "CLI"
AUTH_TYPES = (AUTH_NONE, AUTH_STATIC, AUTH_OAUTH, AUTH_DEVICE, AUTH_CLI)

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
# CLI 托管授权会话存活时间：沙箱内 npm 装包 + 用户扫码，比设备码更慢，同样给 15 分钟
_CLI_TTL = 900
# 沙箱里跑 CLI 前额外补的 PATH：npm -i -g 的 bin 目录在不同基础镜像里位置不一致，
# 非登录 shell（nohup sh 起的）常常拿不到它，不补就会出现「命令写对了却 command not found」
_CLI_PATH_EXTRA = "/usr/local/bin:/usr/bin:/usr/local/npm/bin:/root/.npm-global/bin"
# 一次探针最多读回多少字节（日志可能刷得很长，读多了白占沙箱往返的带宽）
_CLI_PROBE_TAIL = 4000
# CLI 的 loginEnv 声明里撞上这些词的键名，下发前端时脱敏成 ENV_MASK（回写按库里旧值补回）：
# DWS_CLIENT_SECRET 这类要能配，但 auth_config 是所有能看到这条连接的人都读得到的
ENV_MASK = "***"
_ENV_SECRET_RE = re.compile(r"SECRET|TOKEN|PASSWORD|CREDENTIAL|KEY", re.I)
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# 与 IdP 的握手超时（发现/注册/换 token 都是单次小请求，不该拖住页面）
_HTTP_TIMEOUT = 10.0
# PKCE 方法：只支持 S256 就够（MCP 规范强制 PKCE，plain 已废弃）
_PKCE_METHOD = "S256"
_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

# Redis 键前缀（与 common_constants.constant 的 PREFIX_* 同一命名风格）
_PREFIX_STATE = "mcp:oauth:state:"
_PREFIX_DEVICE = "mcp:device:pending:"
_PREFIX_CLI = "mcp:cli:pending:"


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
    if type_ in (AUTH_OAUTH, AUTH_DEVICE, AUTH_CLI):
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
    if type_ == AUTH_CLI:
        # 命令声明只收字符串：拼进沙箱脚本的东西一旦是 dict/list，落盘就是一行坏 shell
        for key in ("authUrlDomain", "checkCommand", "installCommand", "loginCommand",
                    "logoutCommand", "pathExtra", "scanHint", "statusCommand",
                    "loginCodeParam", "tokenCommand", "tokenField", "tokenPath"):
            if cfg.get(key) is not None and not isinstance(cfg.get(key), str):
                raise McpAuthError(f"CLI 认证声明的 {key} 必须是字符串命令或文案")
        # 深链参数名：默认 user_code（钉钉/GitHub/MS 都是这个），厂商叫法不同才需要改；
        # 显式填空串是「不要拼码，给裸链就行」。参数名会拼进 URL，所以只收合法标识符
        code_param = cfg.get("loginCodeParam")
        if isinstance(code_param, str) and code_param.strip() \
                and not _CLI_CODE_PARAM_RE.fullmatch(code_param.strip()):
            raise McpAuthError(f"CLI 认证声明的 loginCodeParam 不是合法的参数名: {code_param}")
        # loginEnv 是要 export 进沙箱 shell 的，键名必须像个变量名（值只收标量，dict/list
        # 一落脚本就是坏 shell）；靠正则挡掉「键名里藏分号」这种拼接口子。不叫 env 是因为
        # env 这个键已被「STDIO 子进程环境变量注入」占用（见 build_stdio_env）
        env = cfg.get("loginEnv")
        if env is not None:
            if not isinstance(env, dict) or len(env) > 20:
                raise McpAuthError("CLI 认证声明的 loginEnv 必须是不超过 20 项的 JSON 对象")
            for name, value in env.items():
                if not _ENV_NAME_RE.fullmatch(str(name)):
                    raise McpAuthError(f"CLI 认证声明的环境变量名不合法: {name}")
                if isinstance(value, bool) or not isinstance(value, (str, int, float)) \
                        or len(str(value)) > 500:
                    raise McpAuthError(
                        f"CLI 认证声明的环境变量 {name} 的值要是不超过 500 字的标量")
            cfg["loginEnv"] = {str(k): str(v) for k, v in env.items()}
        if not str(cfg.get("loginCommand") or "").strip():
            raise McpAuthError("CLI 托管认证必须声明登录命令（loginCommand）")
        if not str(cfg.get("statusCommand") or "").strip():
            raise McpAuthError("CLI 托管认证必须声明状态命令（statusCommand）：没有它判不了登录是否完成")
        if cfg.get("statusMatchJson") is not None and not isinstance(cfg.get("statusMatchJson"), dict):
            raise McpAuthError("CLI 认证声明的 statusMatchJson 必须是 JSON 对象")
        pattern = str(cfg.get("statusMatch") or "").strip()
        if pattern:
            try:
                re.compile(pattern)
            except re.error as e:
                raise McpAuthError(f"statusMatch 不是合法的正则：{e}") from e
        elif not cfg.get("statusMatchJson"):
            raise McpAuthError("CLI 托管认证要声明登录判据（statusMatch 正则 或 statusMatchJson 键值）")
        # 取 token 的口是**可选项**：这一类认证的登录态本来就由 CLI 自己在沙箱里维护，平台
        # 只负责登记「这个人认证过了」。厂商肯把 token 交出来（填了 tokenCommand/tokenPath）
        # 才多存一份用于注入建连；不肯给的（dws 就是 auth status 只回状态、auth export 只回
        # 一个含解密材料的包）根本没有可注的东西，硬逼着声明一个口只会让人对着永远读不到的
        # 字段反复盲改。没声明时 build_injection/build_stdio_env 如实回空注入。
        return {"authType": AUTH_CLI, "authConfig": cfg, "authScope": SCOPE_USER}
    # OAuth / 设备码：既不能发现也不能手填的配置，存进去只会在认证时报一个看不懂的错
    if not has_url and not str(cfg.get("issuer") or "").strip():
        raise McpAuthError(f"{type_} 认证需要连接地址（用于发现授权服务器）或手填 issuer")
    return {"authType": type_, "authConfig": cfg, "authScope": scope}


# ==================== 凭证存取 ====================

def _now() -> datetime:
    """统一取 naive 本地时刻：expires_at 的写入与比较都走这个函数，
    不与 DB 的 CURRENT_TIMESTAMP 混用（应用与库可能处在不同时区的容器里）。"""
    return datetime.now()


def _pick(payload: dict, *keys: str) -> str:
    """按候选键名取第一个非空值（标准 OAuth 回 snake_case，钉钉一类回 camelCase）。"""
    for key in keys:
        raw = payload.get(key)
        if raw in (None, ""):
            continue
        text = str(raw).strip()
        if text:
            return text
    return ""


# token 响应的字段别名：同一个含义在标准 OAuth 与厂商 API 里叫法不同，入站一律两套都认
_KEYS_ACCESS = ("access_token", "accessToken")
_KEYS_REFRESH = ("refresh_token", "refreshToken")
_KEYS_EXPIRES = ("expires_in", "expireIn", "expiresIn")
_KEYS_REFRESH_EXPIRES = ("refresh_expires_in", "refreshExpiresIn", "refreshExpireIn")
_KEYS_TOKEN_TYPE = ("token_type", "tokenType")
# 绝对到期时刻：CLI 的 status 输出常给 expires_at（RFC3339）而不给 expires_in（秒）
_KEYS_EXPIRES_AT = ("expires_at", "expiresAt", "expireAt")


def _expiry(payload: dict, *keys: str) -> Optional[datetime]:
    """token 响应里的有效期（秒）→ 绝对到期时刻；缺字段按不过期存。

    多候选键：钉钉的 userAccessToken 回的是 expireIn，只认 expires_in 会把它当成
    长期有效存下来，于是直到建连拿 401 才发现 token 早过期了（最难查的那种）。
    """
    for key in keys:
        try:
            secs = int(payload.get(key) or 0)
        except (TypeError, ValueError):
            secs = 0
        if secs > 0:
            return _now() + timedelta(seconds=secs)
    return None


def _expiry_abs(payload: dict) -> Optional[datetime]:
    """响应里的**绝对**到期时刻 → naive 本地时刻（与 _expiry 两条路任选其一命中）。

    只认 expires_in（秒）的话，dws 这类只回 expires_at 的 CLI 会被存成「长期有效」：
    页面一直绿着，真调用才 401，而 CLI 托管又没有服务端续期口能纠正它。纳秒精度不是
    fromisoformat 吃的位数（最多到微秒），先砍掉小数位再解；纯数字按 unix 秒。
    """
    raw = _pick(payload, *_KEYS_EXPIRES_AT)
    if not raw:
        return None
    text = re.sub(r"\.\d+", "", raw).strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.fromtimestamp(float(raw))
        except (TypeError, ValueError, OSError):
            return None
    return at.astimezone().replace(tzinfo=None) if at.tzinfo else at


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
                          client_id: str = "", issuer: str = "",
                          require_access: bool = True) -> McpCredential:
    """写入/覆盖一个用户的凭证（(mcp_id,user_id) 唯一，有则改）。

    payload 是 token 端点的原始响应（或 CLI 取回来的等价 JSON）：只认标准字段，
    但同一个标准字段的两套命名都认（access_token/accessToken 一类，见 _KEYS_*），
    厂商私有的其它附加字段仍然丢弃。不靠配置映射是因为这些叫法差异就那么几个，
    写成可配项反而让每个连接都要往 auth_config 里填一遍。
    refresh_token 缺省时**保留旧值**：不少 IdP 续期时不下发新的 refresh_token，
    直接覆盖会把续期能力弄没（下一次就彻底要重连）。
    require_access=False 只给 CLI 托管的「只登记登录态」那一路（厂商不外泄 token）：
    这种行 access_token 留空，但认证状态与有效期照记，auth_status 仍回「已认证」。
    """
    access = _pick(payload, *_KEYS_ACCESS)
    if not access and require_access:
        raise McpAuthError("授权服务器没有返回 access_token", code="MCP_AUTH_BAD_TOKEN")
    scope = _pick(payload, "scope")[:500] or None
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
        row.token_type = (_pick(payload, *_KEYS_TOKEN_TYPE) or "Bearer")[:32]
        row.scope = scope
        row.expires_at = _expiry(payload, *_KEYS_EXPIRES) or _expiry_abs(payload)
        row.refresh_expires_at = _expiry(payload, *_KEYS_REFRESH_EXPIRES)
        new_refresh = _pick(payload, *_KEYS_REFRESH)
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
    """作废 Redis 里的中间态（OAuth state / 设备码会话 / CLI 登录会话）。

    state 键里没有 mcp_id（键名就是一串随机 state），只能整批扫一遍按值筛：这批键
    TTL 只有 10 分钟、量级是「正在扫码的人数」，扫不起事故。清失败只留短命垃圾键，
    不值得让它盖住主流程，所以整体吞异常。
    """
    try:
        redis = redis_client.client
        suffix = f"{mcp_id}:{user_id if user_id is not None else '*'}"
        gone: list = []
        # 设备码与 CLI 的会话键都带 mcp_id:user_id，按同一规则一次扫掉
        for prefix in (_PREFIX_DEVICE, _PREFIX_CLI):
            gone += [key async for key in
                     redis.scan_iter(match=f"{prefix}{suffix}", count=200)]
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
    # pkce=false 是显式关掉的口子（钉钉一类 authorize 端点见到 code_challenge 就报参数非法），
    # 不填时仍按「服务器说了支持 S256 就带」的旧行为走
    use_pkce = cfg.get("pkce") is not False and bool(meta.get("pkceS256"))
    verifier, challenge = _pkce_pair() if use_pkce else ("", "")
    state = secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
    }
    if use_pkce:
        params["code_challenge"] = challenge
        params["code_challenge_method"] = _PKCE_METHOD
    scope = str(cfg.get("scopes") or meta.get("scopesSupported") or "").strip()
    if scope:
        params["scope"] = scope
    resource_cfg = cfg.get("resource")
    resource = "" if resource_cfg is False else str(resource_cfg or row.url or "").strip()
    if resource:
        # RFC8707 resource indicator：MCP 授权规范要求带上，否则部分网关会发一个
        # audience 不对的 token（换到 token 照样 401，是最难查的一种失败）。
        # 不认这一参数的厂商 IdP 用 auth_config.resource=false 关掉（与手填具体值区分开）
        params["resource"] = resource
    extra = cfg.get("authorizeParams")
    if isinstance(extra, dict):
        # 厂商私有参数（钉钉的 prompt=consent 一类）：只补缺，不覆盖上面那几项标准的
        for name, value in extra.items():
            text = str(value or "").strip()
            if name and text and str(name) not in params:
                params[str(name)] = text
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
    tokens = await _post_token(token_url, payload, auth=_basic_auth(cfg, payload["client_id"]),
                               cfg=cfg)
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


def _alias_params(payload: dict, aliases: Any) -> dict:
    """按 paramAliases 改出站参数名（钉钉的 grantType/clientId 一类），空值照旧丢掉。

    改名放在发送前最后一道，上游几个调用点始终按标准名写 payload：否则同一个
    grant_type 会在代码里以两种拼写出现，续期那条路更容易漏改。
    """
    mapping = aliases if isinstance(aliases, dict) else {}
    out: dict = {}
    for key, value in payload.items():
        if not value:
            continue
        out[str(mapping.get(key) or key)] = value
    return out


async def _post_token(url: str, payload: dict, auth: Optional[tuple] = None,
                      cfg: Optional[dict] = None) -> dict:
    """打 token_endpoint：默认表单编码（OAuth 规范要求，不是 JSON）。

    非标 IdP 靠 cfg 改两处（钉钉的 userAccessToken 就是 JSON body + camelCase 参数名）：
    tokenBody="json" 换编码方式，paramAliases 换参数名。响应体不需要配，
    save_credential 两边命名都认。
    """
    if not url:
        raise McpAuthError("缺少 token_endpoint，请在认证配置里手填 tokenUrl")
    cfg = cfg or {}
    body = _alias_params(payload, cfg.get("paramAliases"))
    as_json = str(cfg.get("tokenBody") or "").strip().lower() == "json"
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True,
                                     trust_env=False) as http:
            send = {"auth": auth, "headers": {"Accept": "application/json"}}
            r = await http.post(url, json=body if as_json else None,
                                data=None if as_json else body, **send)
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
    if not error and _pick(tokens, *_KEYS_ACCESS):
        await redis_client.delete(_device_key(row.id, user_id))
        await save_credential(row.id, user_id, auth_type=AUTH_DEVICE, payload=tokens,
                              client_id=str(ctx.get("clientId") or ""),
                              issuer=str(ctx.get("issuer") or ""))
        log.info("mcp device auth done: id={} user={}", row.id, user_id)
        return {"status": "authorized", "authorized": True,
                "expiresAt": _ts(_expiry(tokens, *_KEYS_EXPIRES))}
    if error == "authorization_pending":
        return {"status": "pending", "authorized": False, "interval": interval}
    if error == "slow_down":
        interval += 5
        # 必须带上刚写入的 lastPoll：用轮询前的旧 ctx 重写会把节流时间戳洗掉，
        # 下一轮立刻再打 token 端点，持续违反 slow_down 会被 IdP 吊销 device_code
        await redis_client.set(_device_key(row.id, user_id),
                               {**ctx, "lastPoll": now, "interval": interval}, expire=ttl)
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


# ==================== CLI 托管认证（第 5 类：登录命令跑在沙箱里） ====================
# 形态取自 workbuddy 的连接器目录（cli.json 里的 init/auth/status/statusMatch/
# authUrlDomain），差别只有一处、但是决定性的：workbuddy 把登录态留在本机 CLI 里就够
# 了，而我们的 MCP 建连发生在 arq worker 进程，拿不到沙箱内那份文件——所以这里必须
# 多走一步「把 token 收回平台」。执行通道由调用方注入（service_harness 传沙箱 Bash），
# 本模块不 import harness，避免 service_workflow 反向依赖。

# 沙箱命令执行器：收一条 shell 命令，回 stdout 文本（失败抛异常）
RunCommand = Callable[[str], Awaitable[str]]

# 探针输出的分段标记（一次命令带回三份料，分隔串自己打，按位置切）
_CLI_SEP_ST = "===MCPCLI_ST==="
_CLI_SEP_LOG = "===MCPCLI_LOG==="
_CLI_SEP_EXIT = "===MCPCLI_EXIT==="
# 「上一次登录进程还活着」的标记（接续会话用，见 _cli_resume）
_CLI_SEP_LIVE = "===MCPCLI_LIVE==="
# 命令输出里的授权链接：截到空白/引号/尖括号为上，行尾的常见标点单独剔
_CLI_URL_RE = re.compile(r"https?://[^\s'\"<>\]\[]+")
# 设备短码（RFC 8628 的 user_code，钉钉是 XXXX-XXXX）与它在链接里的默认参数名：
# 厂商常常两条链接都打（带码深链 + 裸链），裸链还得人回日志里手抄短码
_CLI_CODE_PARAM = "user_code"
_CLI_CODE_PARAM_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,40}")
_CLI_CODE_SHAPE = r"[A-Z0-9]{4,6}(?:-[A-Z0-9]{3,6})?"
_CLI_CODE_KW_RE = re.compile(
    rf"(?:user[\s_-]?code|auth(?:orization)?[\s_-]?code|device[\s_-]?code|\bcode\b"
    rf"|授权码|验证码|设备码|代码)\s*[:：=]?\s*({_CLI_CODE_SHAPE})", re.I)
# 裸形状这一路只认带连字符的（钉钉/GitHub 同形）且保持大小写敏感：不要求连字符的话，
# 「FILE」「ERROR」这类四个字母的大写词都会被当成短码抓走
_CLI_CODE_RE = re.compile(r"\b([A-Z0-9]{4,6}-[A-Z0-9]{3,6})\b")
# 登录态目录清单的分段标记（一次命令带回配置目录与 XDG 两份，分隔串自己打）
_CLI_HINT_XDG = "===MCPCDI_XDG==="
# 装包失败落盘的标记文件后缀（与后台脚本同名，探针按存在性判）
_CLI_SCRIPT_SUFFIX = ".sh"
_CLI_FAIL_SUFFIX = ".fail"
# 报错行识别：给用户挑「能说明原因的那几行」，而不是日志末尾那两行
_CLI_ERR_RE = re.compile(
    r"(?i)\b(error|err!|failed|failure|not found|no such|denied|permission|timed out"
    r"|timeout|enotfound|eai_again|econnrefused|unauth|cannot)\b")
# 噪声行：npm 收尾必打的那句日志路径，对排障毫无价值，还会把真原因挤出摘要
_CLI_NOISE_RE = re.compile(r"(?i)complete log of this run|_logs/.*debug-\d+\.log")


def _q(value: str) -> str:
    """shell 单参数引号（与 sandbox_file_service._q 同一招，这里不跨服务 import）。"""
    return shlex.quote(value)


def _cli_key(mcp_id: int, user_id: int) -> str:
    return f"{_PREFIX_CLI}{mcp_id}:{user_id}"


def _cli_path_extra(cfg: dict) -> str:
    """跑 CLI 前额外补的 PATH：镜像里 npm -g 的 bin 目录位置不固定，写认证配置能盖。"""
    return str(cfg.get("pathExtra") or "").strip() or _CLI_PATH_EXTRA


def _cli_env(cfg: dict) -> dict:
    """声明跑登录/状态命令前要导出的环境变量：沙箱里没有本机 keychain，认证目录
    （DWS_CONFIG_DIR）、渠道码（DWS_CHANNEL）这类只能显式给，否则装好了、状态命令
    却读到另一个空配置目录。与子进程注入用的 env 是两个不同的东西。"""
    raw = cfg.get("loginEnv")
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if _ENV_NAME_RE.fullmatch(str(k))}


def _cli_shell_head(path_extra: str, env: dict) -> str:
    """执行环境前缀（补 PATH + 导出变量），不含结尾分隔符，由调用方接 "; "。

    值一律引住、不做二次展开：不引的话用户写的 $PATH 会在 export 那一刻就被洗掉；
    只有 ~ 开头按路径处理（交给沙箱 shell 展开 $HOME），与 tokenPath 同一口径。
    """
    lines = [f"export PATH={_q(path_extra)}:\"$PATH\""]
    lines += [f"export {k}={_cli_home_path(env[k])}" for k in sorted(env)]
    return "; ".join(lines)


def _cli_ctx_head(ctx: dict) -> str:
    """回放 start_cli 存进会话的执行环境，用于探针与取 token 的命令。

    命令通道每条都是新 shell：启动脚本里 export 过的 PATH/env 不会带过来。不补就是
    「登录确实成了、状态命令却 command not found」——判据永远对不上，最难查的那种。
    """
    path_extra = str(ctx.get("pathExtra") or "").strip() or _CLI_PATH_EXTRA
    env = ctx.get("loginEnv")
    return _cli_shell_head(path_extra, env if isinstance(env, dict) else {})


async def _cli_run(run: RunCommand, command: str, label: str) -> str:
    """跑一条沙箱命令：把执行通道的异常翻译成人话（沙箱挂了 ≠ 认证配错了）。"""
    try:
        return await run(command)
    except McpAuthError:
        raise
    except Exception as e:  # noqa: BLE001  沙箱后端/传输异常的类型不归本模块定义
        raise McpAuthError(f"沙箱里{label}失败：{str(e)[:200]}",
                           code="MCP_AUTH_SANDBOX") from e


def _cli_urls(text: str) -> list:
    return [u.rstrip(".,;)") for u in _CLI_URL_RE.findall(text or "")]


def _cli_code_in_url(url: str, param: str) -> str:
    """链接里已带的短码（<param>=XXXX）：有就是厂商给的 verification_uri_complete。"""
    if not param or not url:
        return ""
    hit = re.search(rf"[?&]{re.escape(param)}=([^&#\s]+)", url, re.I)
    return hit.group(1) if hit else ""


def _cli_code(text: str, param: str) -> str:
    """抠设备短码：先看链接里已带的，再看「授权码: XXXX-XXXX」这类行。

    按形状扫之前先把 URL 片段抹掉而不是丢掉整行：钉钉那条链接里的 callerUmt 是一长串带
    连字符的 base64，与短码同形；而「请访问 https://… 并输入代码 XXXX-XXXX」这种一行里
    既有链接又有码的写法很常见，按行丢会把码一起丢掉。
    """
    for url in _cli_urls(text):
        got = _cli_code_in_url(url, param)
        if got:
            return got
    plain = _CLI_URL_RE.sub(" ", text or "")
    hit = _CLI_CODE_KW_RE.search(plain) or _CLI_CODE_RE.search(plain)
    return hit.group(1) if hit else ""


def _cli_url(text: str, domain: str, param: str = _CLI_CODE_PARAM, code: str = "") -> str:
    """挑一条授权链接：带短码的深链优先，其次按声明域名，最后才取末条。

    dws 会把两条都打出来——先「授权链接（已填入授权码）」，再「手动输入授权码的链接」。
    按「取最后一条」的老写法恰好选中要人肉输码的那条，点进去还得回日志里手抄短码。
    只打裸链的厂商，这里按扫到的短码自己补上参数。
    """
    urls = _cli_urls(text)
    if not urls:
        return ""
    if param:
        deep = [u for u in urls if _cli_code_in_url(u, param)]
        if deep:
            return deep[-1]
    if domain:
        hit = [u for u in urls if domain.lower() in u.lower()]
        if hit:
            return hit[-1]
    picked = urls[-1]
    if param and code and not _cli_code_in_url(picked, param):
        sep = "&" if "?" in picked else "?"
        picked = f"{picked}{sep}{param}={quote(code, safe='')}"
    return picked


def _first_json(text: str) -> dict:
    """从一段输出里取第一个能解析成对象的 JSON（CLI 常把日志与 JSON 混着打）。"""
    body = text or ""
    start = body.find("{")
    while start >= 0:
        try:
            data, _end = json.JSONDecoder().raw_decode(body[start:])
        except ValueError:
            start = body.find("{", start + 1)
            continue
        if isinstance(data, dict):
            return data
        start = body.find("{", start + 1)
    return {}


def _cli_status_matched(text: str, ctx: dict) -> bool:
    """判「CLI 现在算不算已登录」：正则命中，或声明的每个键值都能在输出的 JSON 里对上。"""
    pattern = str(ctx.get("statusMatch") or "").strip()
    if pattern:
        try:
            return bool(re.search(pattern, text or ""))
        except re.error:  # 保存时校验过，这里只库内旧数据可能撞上的重新编译失败
            return pattern in (text or "")
    want = ctx.get("statusMatchJson")
    if isinstance(want, dict) and want:
        data = _first_json(text)
        return bool(data) and all(str(data.get(k)) == str(v) for k, v in want.items())
    return False


def _cli_home_path(path: str) -> str:
    """~ 前缀 → 交给沙箱 shell 展开的 $HOME，其余一律引住（不放开拼接）。"""
    raw = (path or "").strip()
    if raw.startswith("~/"):
        return '"$HOME"/' + _q(raw[2:])
    return _q(raw)


def _cli_tail(text: str) -> str:
    """日志摘要（只给用户看进度，不当判据）：优先挑报错行，最多六行、六百字。

    不能只取末尾两行：npm 的最后一行永远是「A complete log of this run can be found
    in /root/.npm/_logs/…debug-0.log」，真正把原因的 code ENOTFOUND 那几行在它上面，
    按尾部取恰好只留下那句没用的。
    """
    rows = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    rows = [ln for ln in rows if not _CLI_NOISE_RE.search(ln)] or rows
    hits = [ln for ln in rows if _CLI_ERR_RE.search(ln)]
    return "\n".join((hits or rows)[-6:])[:600]


def _cli_split(out: str) -> tuple:
    """探针输出 → (状态命令输出, 日志尾部, 登录进程是否已退出, 装包是否失败)。"""
    body = out or ""
    status_text, log_text = body, ""
    if _CLI_SEP_ST in status_text:
        status_text = status_text.split(_CLI_SEP_ST, 1)[1]
    if _CLI_SEP_LOG in status_text:
        status_text, log_text = status_text.split(_CLI_SEP_LOG, 1)
    exit_text = ""
    if _CLI_SEP_EXIT in log_text:
        log_text, exit_text = log_text.split(_CLI_SEP_EXIT, 1)
    return (status_text.strip(), log_text.strip(), "EXITED" in exit_text,
            "INSTALL_FAIL" in exit_text)


def _cli_launch_script(cfg: dict) -> str:
    """拼后台脚本：[补 PATH] → [按需装包] → [跑登录命令]。

    装包与登录串在同一只后台进程里，是因为两者都慢（npm -g 动辄一两分钟，登录要等人
    扫码），放到请求里同步等只会先把前端超时拖出来。命令按 Linux 写法声明（沙箱内
    没有 win32 那一分支），workbuddy 同款配置搬到这边取 win32 那条去掉 .cmd 后缀。
    """
    lines = ["#!/bin/sh", _cli_shell_head(_cli_path_extra(cfg), _cli_env(cfg))]
    install = str(cfg.get("installCommand") or "").strip()
    check = str(cfg.get("checkCommand") or "").strip()
    if install:
        # 装了又装只是浪费一次 npm 往返：写了 check 就当探针，探不过才装
        guard = f" || {{ touch \"${{0%{_CLI_SCRIPT_SUFFIX}}}{_CLI_FAIL_SUFFIX}\"; }}"
        skip = f"( {check} ) >/dev/null 2>&1 ||" if check else ""
        # 装包失败必须留下能事后判定的痕迹：随后登录报的 command not found 只是后果，
        # 用户对着那句只会去改 pathExtra，真原因（沙箱出网到不了 npm 源）被埋在它上面。
        # 标记另落一个同名 .fail 文件，而不是只打进日志——日志尾部才回读，会被截掉。
        lines.append(f"{skip} ( {install} ) 2>&1{guard}")
    lines.append(f"( {str(cfg.get('loginCommand') or '').strip()} )")
    return "\n".join(lines) + "\n"


async def _cli_resume(run: RunCommand, row: McpServer, user_id: int) -> Optional[dict]:
    """上一次登录还在沙箱里跑着就接上它，不再重新来一遍。

    每点一次都 logout + 清凭证 + 重装 + 重拉登录，代价是用户手上那个还没扫的设备码当场
    作废：关掉弹窗又点开的人会遇到「我刚扫的码怎么失效了」，然后反复重扫。
    这里认出「同一个人在同一条连接上还有一次没结束的登录」，把它已经打出的链接与短码
    原样交回去，让弹窗接着轮那一份。

    进程已退出、会话已过期、沙箱问不动都回 None —— 宁可重来一轮，也不要接一个死会话。
    """
    key = _cli_key(row.id, user_id)
    ctx = await redis_client.get(key, to_dict=True)
    if not isinstance(ctx, dict) or not ctx.get("base"):
        return None
    base = str(ctx["base"])
    # 存活标记打在日志之前、日志按分隔串切在后面：登录输出里恰好出现同样的串也不会误判
    probe = (f"{_cli_ctx_head(ctx)}; P=$(cat {base}.pid 2>/dev/null); "
             f'if [ -n "$P" ] && kill -0 "$P" 2>/dev/null; then echo {_q(_CLI_SEP_LIVE)}; fi; '
             f'echo {_q(_CLI_SEP_LOG)}; tail -c {_CLI_PROBE_TAIL} {base}.log 2>/dev/null')
    try:
        out = await _cli_run(run, probe, "接续上次的登录")
    except McpAuthError as e:
        # 问不动就当没有这回事，照常起新一轮（起新轮的命令若也失败会另报）
        log.warning("mcp cli resume failed id={} user={}: {}", row.id, user_id, e)
        return None
    head, _, log_text = (out or "").partition(_CLI_SEP_LOG)
    if _CLI_SEP_LIVE not in head:
        return None
    try:
        left = int(await redis_client.client.ttl(key))
    except (TypeError, ValueError):  # 读不到剩余时间就不接，照常重起一轮
        return None
    if left <= 0:
        return None
    # 链接与短码从已有日志里再扫一遍：登录命令早就打出来了，没必要让人再等一轮轮询
    param = str(ctx.get("codeParam") or "")
    code = _cli_code(log_text, param)
    url = _cli_url(log_text, str(ctx.get("domain") or ""), param, code)
    log.info("mcp cli auth resumed: id={} user={} base={} url_backed={}", row.id, user_id,
             base, bool(url))
    return {
        "resumed": True,
        "stage": "waiting" if url else "installing",
        "expiresIn": left,
        "authUrl": url,
        "userCode": code,
        "logTail": _cli_tail(log_text),
        "scanHint": (f"沙箱里已有一次登录在等你扫码（授权码 {code}），接着完成即可" if code
                     else "已接上沙箱里还在进行的那次登录，不需要重新装包"),
    }


async def logout_cli(row: McpServer, user_id: int, run: RunCommand) -> dict:
    """在沙箱里跑该连接声明的 logoutCommand，撤掉厂商 CLI 自己那份登录态。

    两处都要它，而且都要「尽力而为、不拦路」，所以这里把失败收进返回值而不是抛出去：

    - start_cli 每轮认证前：沙箱是进程级常驻的（manager + 租约），上一轮的登录态还在的话，
      第一次探针就会因 statusMatch 命中而直接报「已认证」—— 用户根本没扫码，收回的可能是
      一个月前那份、甚至别人的身份，想换账号重连更是换不掉；而从没登录过时 logout 本就
      非零退出，为它报个错纯属噪音。
    - 页面上的「登出」（见 McpServerService.revoke_cli）：撤凭证的底线是平台不再替你存这份
      token，沙箱那一步起不来时也该让人登得掉，不能把登出堵死在一条执行通道上。

    命令自己接一句 echo 收尾：logout 的退出码表征不了成败（厂商 CLI 各有各的脾气），只要
    这条被通道送到位就算做过了，输出全部丢弃。

    配置用 soft_loads 而不是 _loads：脏 auth_config 只该让「沙箱那一步没做成」，不该让
    已经清完的平台侧登出反过来报 500（能写进库的配置都在保存时校过，这里是兜底）。

    :return: {logoutDeclared: 是否声明了登出命令, logoutOk: 是否执行到位,
              logoutError: 没执行到位的原因（给人原话，别只说「失败」）}
    """
    cfg = soft_loads(row.auth_config)
    logout = str(cfg.get("logoutCommand") or "").strip()
    if not logout:
        return {"logoutDeclared": False, "logoutOk": False, "logoutError": ""}
    head = _cli_shell_head(_cli_path_extra(cfg), _cli_env(cfg))
    try:
        await _cli_run(run, f"{head}; ( {logout} ) >/dev/null 2>&1; echo LOGOUT_DONE",
                       "撤掉登录态")
    except McpAuthError as e:
        log.warning("mcp cli logout failed id={} user={}: {}", row.id, user_id, e)
        return {"logoutDeclared": True, "logoutOk": False, "logoutError": str(e)[:200]}
    return {"logoutDeclared": True, "logoutOk": True, "logoutError": ""}


async def start_cli(row: McpServer, user_id: int, run: RunCommand,
                    force: bool = False) -> dict:
    """在沙箱里后台拉起一次 CLI 登录（登录命令是阻塞的，要等用户把码扫完）。

    首次发起时授权链接还没被打出来，所以回执里没有 authUrl，只有 stage —— 链接靠
    poll_cli 从日志里捞（这也是这一类弹窗必须轮询、不能一次性展示的原因）；而接上上一次
    登录时（_cli_resume）链接多半已经在日志里了，那份回执会直接带出来。

    登录命令必须选「不依赖本机回调」的形态（dws 是 --device，厂商 CLI 常叫 device /
    no-browser+轮询）：沙箱里的 127.0.0.1 与用户浏览器的 127.0.0.1 不是同一台机器，
    拿 loopback 回调接 code 的流程在这里天生跑不通——页面扫完码，回跳打到用户自己
    的空端口上，沙箱里的 CLI 永远等不到。
    """
    cfg = _loads(row.auth_config, "auth_config")
    if not str(cfg.get("loginCommand") or "").strip():
        raise McpAuthError("该连接没有声明 CLI 登录命令（loginCommand），请让创建人补齐认证配置")
    # 保存时已经校过，这里再守一道：库里的旧行或绕过校验写进来的配置，最迟在发起时
    # 说清，而不是让人扫完码才发现下一环节跑不下去
    if not str(cfg.get("statusCommand") or "").strip():
        raise McpAuthError("该连接没有声明 CLI 状态命令（statusCommand），请让创建人补齐认证配置")
    # 先接上还没跑完的那一轮，再考虑重来：重复点连接器不该变成重复认证（前一个设备码
    # 会被下面的 logout 作废）。force 是用户在弹窗里明确要「换个账号重登」时才给。
    # 接续只是省一次扫码，这一步问不通就照常起新一轮，不能因此把认证入口卡死。
    if not force:
        try:
            reused = await _cli_resume(run, row, user_id)
        except Exception as e:  # noqa: BLE001
            log.warning("mcp cli resume errored id={} user={}: {}", row.id, user_id, e)
            reused = None
        if reused is not None:
            return reused
    # 每次认证都先撤掉上一次那份再拉新的登录（为什么必须撤、撤不动时为什么不拦路，
    # 都写在 logout_cli 里）；这里只当尽力清理，结果不参与判断。
    await logout_cli(row, user_id, run)
    # 平台侧那份登记也一并清掉：新登录完成之前不该还显示「已认证」
    await revoke_credential(row.id, user_id)
    try:
        ttl = min(int(cfg.get("loginTimeout") or 0) or _CLI_TTL, _CLI_TTL)
    except (TypeError, ValueError):
        ttl = _CLI_TTL
    base = f"/tmp/mcp-cli-{row.id}-{user_id}-{secrets.token_hex(8)}"
    # 脚本经 base64 落盘再执行：base64 字母表里没有 shell 元字符，可以裸拼，免掉
    # 「命令里再套一层引号」那种一碰空格就散的写法（登录命令里常常带参数）
    b64 = base64.b64encode(_cli_launch_script(cfg).encode("utf-8")).decode("ascii")
    await _cli_run(run, f"printf %s {b64} | base64 -d > {base}.sh", "写入登录脚本")
    # & 把整条后台链甩出去，前台只 echo 一个 pid 与 STARTED：nohup + </dev/null 是必要的，
    # 否则命令通道关闭 stdio 时会把刚拉起的登录进程一起带走
    await _cli_run(run, f"nohup sh {base}.sh > {base}.log 2>&1 < /dev/null & "
                        f"echo $! > {base}.pid; echo STARTED", "启动登录命令")
    await redis_client.set(_cli_key(row.id, user_id), {
        "base": base, "ttl": ttl,
        # 执行环境随会话存一份：后面的探针/取 token 命令是新 shell，得原样回放
        "pathExtra": _cli_path_extra(cfg), "loginEnv": _cli_env(cfg),
        "domain": str(cfg.get("authUrlDomain") or "").strip(),
        # 没声明就用 user_code；显式声明空串是「不要把码拼到链接上」
        "codeParam": (_CLI_CODE_PARAM if "loginCodeParam" not in cfg
                      else str(cfg.get("loginCodeParam") or "").strip()),
        "statusCommand": str(cfg.get("statusCommand") or "").strip(),
        "statusMatch": str(cfg.get("statusMatch") or "").strip(),
        "statusMatchJson": cfg.get("statusMatchJson") or {},
        "tokenCommand": str(cfg.get("tokenCommand") or "").strip(),
        "tokenPath": str(cfg.get("tokenPath") or "").strip(),
        "tokenField": str(cfg.get("tokenField") or "").strip(),
    }, expire=ttl)
    log.info("mcp cli auth start: id={} user={} script={}", row.id, user_id, base)
    return {"stage": "starting", "expiresIn": ttl,
            "scanHint": str(cfg.get("scanHint") or
                            "正在沙箱里准备登录程序，稍候会自动给出授权链接")}


def _pick_nested(data: dict, *keys: str) -> str:
    """_pick 的一层嵌套版：厂商经常把 token 装在 body/data/profile 这类子对象里。

    只往下一层，不再深递归：到那一层就够覆盖实际见过的形状，再深就只是在猜。
    """
    got = _pick(data, *keys)
    if got:
        return got
    for val in data.values():
        if isinstance(val, dict):
            got = _pick(val, *keys)
            if got:
                return got
    return ""


async def _cli_dir_hint(run: RunCommand, ctx: dict, path: str) -> str:
    """tokenPath 没读出东西时，把登录态可能藏在哪几处如实列出来（只列名字）。

    这一类配置最难查的地方是「厂商到底把登录态写在哪个文件」，让人自己去工作间里翻
    不如直接把候选摆出来：不然用户会对着「没读到 token」反复改三版配置还在猜。

    两处 ls 都得带 A：不带 A 时连 .data.lock 都不会出现在清单里，而厂商真正藏起来的
    凭据恰好就是这种点开头的文件（dws 把 token 交给系统钥匙串后端时就是这样，配置目录
    里只剩一个记录版本的 token.json）。配置目录之外再看 XDG 那两个标准位置：无头容器
    里没有钥匙串后端可用，CLI 的登录态常常落在那儿而不是配置目录。两段合一次命令拿回：
    每多跑一条沙箱命令就多一次 attach。
    """
    raw = (path or "").strip()
    if "/" not in raw:
        return ""
    parent = raw.rsplit("/", 1)[0]
    # 用 _cli_home_path 而不是自己拼 "$HOME"+尾串：后者会把 tokenPath 里的反引号、$( )
    # 原样送进沙箱 shell（这个路径是用户写的认证配置），而读文件那条口本来就引住了
    shown = _cli_home_path(parent) if parent != "~" else '"$HOME"'
    # 目录名要拼进 shell，只留安全字符（认证配置是用户写的，不能放开成拼接面）；
    # 开头的点也剔掉——XDG 惯例用不带点的名字（~/.dws ↔ ~/.local/share/dws）
    stem = re.sub(r"[^A-Za-z0-9._-]", "", parent.rsplit("/", 1)[-1]).lstrip(".") or "cli"
    xdg = (f'for d in "$HOME/.local/share/{stem}" "$HOME/.config/{stem}"; do '
           f'[ -d "$d" ] && ls -1A "$d" 2>/dev/null; done | tail -n 10')
    try:
        listing = await _cli_run(run, f"{_cli_ctx_head(ctx)}; ls -1A {shown} 2>&1 | "
                                      f"tail -n 20; echo {_q(_CLI_HINT_XDG)}; {xdg}",
                                 "列出登录态目录")
    except McpAuthError:
        return ""  # 提示拿不到不该盖住真正的错
    head, _, tail = (listing or "").partition(_CLI_HINT_XDG)
    names = "、".join(ln.strip() for ln in head.splitlines() if ln.strip())[:260]
    xdg_names = "、".join(ln.strip() for ln in tail.splitlines() if ln.strip())[:140]
    parts = [f"目录 {parent} 里现有：{names}"] if names else []
    if xdg_names:
        parts.append(f"$HOME/.local/share/{stem} 与 $HOME/.config/{stem} 里现有：{xdg_names}")
    return f"；{'；'.join(parts)}" if parts else ""


async def _cli_tokens(run: RunCommand, ctx: dict, status_text: str = "") -> dict:
    """把沙箱里的登录态取回来，标准化成 token 响应形状（存进平台凭证库）。

    没声明取 token 的口就当这一步不需要做：这一类认证的登录态本来就由 CLI 自己在沙箱里
    维护，平台只登记「这个人认证过了」。此时把 statusCommand 那份输出原样交回去，让
    poll_cli 从中读到 expires_at 之类的有效期，不额外多跑一条沙箱命令。

    声明了口却取不到才报错：那说明配置指错了地方，默默当成成功会得到一条「弹窗说已认证、
    真正调用时始终 401」的连接，比直接报错难查得多。报错时把「实际读到了什么」带上（看到
    的键名、目录里的文件、命令自己的输出尾部），只说「没读到」等于让人回去盲改。
    """
    cmd = str(ctx.get("tokenCommand") or "").strip()
    path = str(ctx.get("tokenPath") or "").strip()
    if not cmd and not path:
        return _first_json(status_text)
    head = _cli_ctx_head(ctx)
    if cmd:
        out = await _cli_run(run, f"{head}; ( {cmd} ) 2>&1 | tail -c {_CLI_PROBE_TAIL}",
                             "读取登录凭证")
    else:
        out = await _cli_run(run, f"{head}; cat {_cli_home_path(path)} 2>&1 | "
                                  f"tail -c {_CLI_PROBE_TAIL}", "读取登录凭证")
    data = _first_json(out)
    field = str(ctx.get("tokenField") or "").strip()
    token = (_pick_nested(data, field) if field else "") or _pick_nested(data, *_KEYS_ACCESS)
    if token:
        return {**data, "access_token": token}
    if data:
        # 读回来一份 JSON 却没有通行证字段：几乎总是 tokenField 指错了名字，或者那个
        # 文件只存元数据而真 token 在别处（厂商把登录态交给系统钥匙串时就是这样，
        # dws 的 token.json 里就只有版本与时间）。把实际看到的键与同目录的文件一起带回去：
        # 前者让人改对一个字段名，后者直接指出该改读哪个文件。
        keys = "、".join(sorted(str(k) for k in data)[:12])
        hint = await _cli_dir_hint(run, ctx, path) if path else ""
        raise McpAuthError(f"CLI 已登录，但按声明的口读到的内容里没有通行证字段"
                           f"（读到的键：{keys or '无'}）{hint}。这些很可能只是状态而不是 token："
                           "这类 CLI 压根不外泄 token 的话，把 tokenCommand/tokenPath 删掉即可"
                           "（不声明就是只登记登录态，不取 token 也能用）；确定厂商给了 token "
                           "才把口指到真正存 token 的文件或能打出 token 的命令上",
                           code="MCP_AUTH_BAD_TOKEN")
    # 只命令口允许「整行就是个 token」；读文件时拿不到 JSON 基本等于读错了路径
    # （cat 的报错也在 2>&1 里），不当 token 存，否则会把一串报错存进凭证库
    line = next((ln.strip() for ln in reversed((out or "").splitlines()) if ln.strip()), "") \
        if cmd else ""
    if not line:
        detail = _cli_tail(out) or "（没有读到任何输出）"
        hint = await _cli_dir_hint(run, ctx, path) if path else ""
        raise McpAuthError(f"CLI 已登录，但按声明的口没读到 token：{detail}{hint}；"
                           "请修正认证配置里的 tokenCommand（要能把 token 打到标准输出）"
                           "或 tokenPath", code="MCP_AUTH_BAD_TOKEN")
    return {"access_token": line}


async def poll_cli(row: McpServer, user_id: int, run: RunCommand) -> dict:
    """问一次沙箱：授权链接出来了吗？CLI 说自己登录成了吗？成了就登记登录态。

    三份料合成一次命令拿回：每跑一条沙箱命令都要先 attach，拆成三次问会把「探针
    本身抖动」的概率乘三，而且白等两个来回。
    """
    ctx = await redis_client.get(_cli_key(row.id, user_id), to_dict=True)
    if not isinstance(ctx, dict) or not ctx.get("base"):
        return {"status": "none", "authorized": False}
    base = str(ctx["base"])
    status_cmd = str(ctx.get("statusCommand") or "")
    # 状态命令「还没登录」时常常退出码非零，那不是执行失败：管道到 tail 把退出码洗成 0，
    # 否则 _run 会按 ERROR 抛出，把一次正常的「还没扫」报成沙箱故障
    probe = (f"{_cli_ctx_head(ctx)}; echo {_q(_CLI_SEP_ST)}; "
             f"( {status_cmd} ) 2>&1 | tail -c {_CLI_PROBE_TAIL}; "
             f"echo {_q(_CLI_SEP_LOG)}; tail -c {_CLI_PROBE_TAIL} {base}.log 2>/dev/null; "
             f"echo {_q(_CLI_SEP_EXIT)}; P=$(cat {base}.pid 2>/dev/null); "
             f'if [ -n "$P" ] && ! kill -0 "$P" 2>/dev/null; then echo EXITED; fi; '
             f'if [ -f {base}{_CLI_FAIL_SUFFIX} ]; then echo INSTALL_FAIL; fi')
    out = await _cli_run(run, probe, "探测登录状态")
    status_text, log_text, exited, install_failed = _cli_split(out)
    # 链接与短码都从登录输出里扫（日志没有才退到状态命令输出）：带码深链优先，
    # 码本身另外回一份，让用户能核对、也能在只能开在别的设备上时手抄
    body = log_text or status_text
    param = str(ctx.get("codeParam") or "")
    code = _cli_code(body, param)
    auth_url = _cli_url(body, str(ctx.get("domain") or ""), param, code)
    st_hit = _cli_status_matched(status_text, ctx)
    matched = st_hit or _cli_status_matched(log_text, ctx)
    if matched:
        # 没声明 token 口时不再跑命令，直接用命中判据的那份输出取有效期
        tokens = await _cli_tokens(run, ctx, status_text if st_hit else log_text)
        await redis_client.delete(_cli_key(row.id, user_id))
        cfg = _loads(row.auth_config, "auth_config")
        cred = await save_credential(row.id, user_id, auth_type=AUTH_CLI, payload=tokens,
                                     issuer=str(cfg.get("issuer") or ""),
                                     require_access=False)
        log.info("mcp cli auth done: id={} user={} token_backed={} expires_at={}", row.id,
                 user_id, bool(cred.access_token), cred.expires_at)
        return {"status": "authorized", "authorized": True, "authUrl": auth_url,
                "expiresAt": _ts(cred.expires_at)}
    if exited:
        # 进程跑了又走了、却没检测到登录成功：装包失败与登录失败在沙箱里只差一行输出，
        # 但修法完全相反（前者管出网与源，后者管命令本身），混成一句等于没说
        await redis_client.delete(_cli_key(row.id, user_id))
        detail = _cli_tail(log_text or status_text)
        if install_failed:
            message = ("沙箱里安装登录命令这一步就失败了，登录根本没跑起来（所以也没有"
                       "授权链接可跳转）：" + (detail or "装包命令非零退出") +
                       "。多是沙箱出网到不了 npm 源，可在 installCommand 里加 "
                       "--registry=https://registry.npmmirror.com 再试；命令其实已在镜像里，"
                       "就把 checkCommand 写对或直接清空 installCommand")
        else:
            message = ("沙箱里的登录进程已退出但未检测到登录成功：" +
                       (detail or "命令可能没装好或不在 PATH（认证配置里可调 "
                                 "installCommand/pathExtra）"))
        return {"status": "failed", "authorized": False, "message": message[:800]}
    return {"status": "pending", "authorized": False, "authUrl": auth_url,
            "userCode": code, "logTail": _cli_tail(log_text), "waitSeconds": 3,
            "stage": "waiting" if auth_url else "installing"}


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
    }
    # resource 与 start_oauth 同一套口径：显式 resource=false（钉钉一类见了就报参数非法）
    # 时绝不能带——这里漏判的话会变成「初次授权成功、一小时后续期必 400」
    resource_cfg = cfg.get("resource")
    resource = "" if resource_cfg is False else str(resource_cfg or row.url or "")
    if resource:
        # 续期也要带 resource：不带时部分网关会发一个 audience 缺省的 token
        payload["resource"] = resource
    try:
        return await _post_token(cfg.get("tokenUrl") or meta.get("tokenEndpoint") or "",
                                 payload, auth=_basic_auth(cfg, client_id), cfg=cfg)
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
    # CLI 托管的登录命令只能跑在沙箱里，不说在哪一页发起，用户会在管理页找半天入口
    where = "（该类认证只能在深度探索页现场发起，登录命令要跑在沙箱里）" \
        if _norm_auth(row.auth_type) == AUTH_CLI else ""
    return McpAuthError(f"MCP 连接「{row.name}」尚未认证，请先完成连接认证{where}",
                        needs_auth=True, code="MCP_AUTH_REQUIRED")


async def get_access_token(row: McpServer, user_id: int) -> dict:
    """取一个当前可用的访问令牌（剩余时间不足先自动续期）。

    :raises McpAuthError: 未认证 / 已过期且续不上（needs_auth=True）
    """
    cfg = _loads(row.auth_config, "auth_config")
    cred = await get_credential(row.id, user_id)
    # CLI 托管可能只登记了登录态（厂商不外泄 token）：那种行没有 access_token，但「认证过了」
    # 是真的，所以这一类不按「有没有 token」判未认证；取回空值交给调用方跳过注入
    cli_hosted = _norm_auth(row.auth_type) == AUTH_CLI
    if cred is None or cred.status == CRED_REVOKED \
            or (not cred.access_token and not cli_hosted):
        raise _required_error(row, user_id)
    if cred.status == CRED_EXPIRED or _is_expired(cred.expires_at):
        # CLI 托管没有服务端可续这条路：refresh 要重跑登录命令，那是沙箱里的事，
        # 去 discover 一个不存在的 token_endpoint 只会白绕一圈，直接把状态如实报出去
        tokens = None if cli_hosted else await _refresh(row, cred, cfg)
        if not tokens:
            await mark_expired(row.id, user_id)
            raise McpAuthError(f"MCP 连接「{row.name}」的登录态已过期，请重新认证"
                               + ("（到深度探索页重新发起，登录命令要跑在沙箱里）"
                                  if cli_hosted else ""),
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
    # CLI 的 loginEnv 里同样可能塞机密（DWS_CLIENT_SECRET 一类）：按键名判，命中的值脱敏，
    # 回写时由 mcp_service 按库里旧值补回（见 ENV_MASK）
    env = out.get("loginEnv")
    if isinstance(env, dict):
        out["loginEnv"] = {k: (ENV_MASK if _ENV_SECRET_RE.search(str(k)) and str(v).strip() else v)
                           for k, v in env.items()}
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
    if not token["accessToken"]:
        # CLI 只登记了登录态（厂商不外泄 token）：登录态在沙箱那边的 CLI 手里，平台没有可
        # 注入的东西。回空比塞一个空 Bearer 头好——后者只会让 server 回个看不懂的 401
        return {}, {}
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
    if not token["accessToken"]:
        return {}  # 同 build_injection：CLI 只登记了登录态时没有可注入的凭证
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
