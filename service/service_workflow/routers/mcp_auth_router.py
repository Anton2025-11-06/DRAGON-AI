import json

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from common.common_entity.response_schema import ApiResponse
from common.common_permission.permission import get_login_user, has_permission
from service.service_workflow.models.mcp import (
    McpAuthDiscoverRequest, McpOAuthStartRequest, McpStaticValuesRequest,
)
from service.service_workflow.services.mcp_service import McpServerService

# MCP 连接认证：与 /mcp-server（连接配置管理）分开一条前缀，语义也不同——
# 这里全是「我这个人能不能用这条连接」，管理口才是「这条连接怎么配」。
# 因此现场认证只卡 use（能被授权使用就该能认证），不额外要求 mcp 编辑权限，
# 否则被授权的使用者会卡在没有权限、只能找 owner 代扫一次码。
auth_router = APIRouter(prefix="/mcp-auth", tags=["MCP连接认证"])

# 浏览器直接打过来的授权回跳（无登录态，身份从 state 里取）：网关侧必须在
# TokenCheckMiddleware.WHITE_LIST_PREFIX 放行这一条，否则弹窗里只会看到一个 403。
_CALLBACK_PATH = "/api/workflow/mcp-auth/oauth/callback"

# 回跳后的落地页：把结果交给 opener（父窗口据此收尾并刷新状态），顺带自己关掉。
# 父窗口拿不到 message（被拦截/用户直接访问本地址）时，页面文案也说得清发生了什么；
# 前端另有轮询 status 作兜底，不依赖这次 postMessage 成功。
_RESULT_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>MCP 连接认证</title></head>
<body style="font-family:system-ui,-apple-system,'Segoe UI',sans-serif;padding:40px;color:#333">
<p id="tip">正在完成认证……</p>
<script>
var payload = __PAYLOAD__;
document.getElementById('tip').textContent = payload.ok
  ? '认证成功，本窗口即将关闭。'
  : ('认证未完成：' + payload.message);
try { if (window.opener) { window.opener.postMessage(payload, window.location.origin); } } catch (e) {}
if (payload.ok) { setTimeout(function () { window.close(); }, 1500); }
</script>
</body></html>"""


def _result_html(ok: bool, message: str, mcp_id: int = 0) -> HTMLResponse:
    payload = {"type": "mcp-oauth-callback", "ok": bool(ok), "mcpId": mcp_id,
               "message": (message or "")[:300]}
    html = _RESULT_HTML.replace("__PAYLOAD__", json.dumps(payload, ensure_ascii=False))
    return HTMLResponse(content=html, status_code=200)


def _callback_uri(request: Request, override: str = "") -> str:
    """授权回跳地址：前端传的最准（它知道用户地址栏那一层），没传才按转发头重建。

    重建只保证「同源可达」：nginx/LB 会把真实 host 写进 X-Forwarded-Host，而下游
    看到的 Host 是网关改写后的容器地址（172.18.0.x:9003），直接拿来注册进 IdP 必然
    回跳失败，所以这里拿不到可信 host 时宁缺勿错——报错让人改表单，不猜一个错的。
    """
    if override:
        return override.strip()
    proto = (request.headers.get("x-forwarded-proto") or "http").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    if not host:
        raise ValueError("无法确定授权回跳地址（缺少对外入口 host），请从页面发起认证")
    return f"{proto}://{host}{_CALLBACK_PATH}"


@auth_router.get("/{mcp_id}/status", summary="查询我对该连接的认证状态")
async def auth_status(request: Request, mcp_id: int):
    try:
        data = await McpServerService.auth_status(await get_login_user(request), mcp_id)
        return ApiResponse.success(data=data)
    except ValueError as e:
        return ApiResponse.error(400, str(e))


@auth_router.post("/{mcp_id}/connect", summary="发起现场认证（按认证方式分派）")
async def connect(request: Request, mcp_id: int, body: McpOAuthStartRequest):
    """一个口子覆盖三种认证：回 mode 让前端决定弹表单、开新窗口还是展示扫码码。

    data.mode：NONE-无需认证 / STATIC-回 fields 要填表 / OAUTH-回 authorizeUrl 开新窗口
    / DEVICE-回 verificationUri + userCode 并轮 poll。
    """
    try:
        login_user = await get_login_user(request)
        data = await McpServerService.connect(login_user, mcp_id,
                                              _callback_uri(request, body.redirect_uri or ""))
        return ApiResponse.success(data=data)
    except ValueError as e:
        return ApiResponse.error(400, str(e))


@auth_router.post("/{mcp_id}/poll", summary="轮询认证结果（设备码主用，OAuth 兜底）")
async def poll(request: Request, mcp_id: int):
    try:
        return ApiResponse.success(data=await McpServerService.poll_auth(
            await get_login_user(request), mcp_id))
    except ValueError as e:
        return ApiResponse.error(400, str(e))


@auth_router.post("/{mcp_id}/values", summary="保存静态凭证取值")
async def save_values(request: Request, mcp_id: int, body: McpStaticValuesRequest):
    try:
        data = await McpServerService.save_static_values(
            await get_login_user(request), mcp_id, body.values)
        return ApiResponse.success(data=data, message="凭证已保存")
    except ValueError as e:
        return ApiResponse.error(400, str(e))


@auth_router.delete("/{mcp_id}", summary="断开认证（清本人凭证）")
async def revoke(request: Request, mcp_id: int):
    try:
        await McpServerService.revoke_auth(await get_login_user(request), mcp_id)
        return ApiResponse.success(message="已断开认证")
    except ValueError as e:
        return ApiResponse.error(400, str(e))


@auth_router.post("/discover", summary="发现授权服务器端点（编辑表单用）")
@has_permission("workflow:mcp:test-internal")
async def discover(request: Request, body: McpAuthDiscoverRequest):
    """保存前探一下 .well-known：把 discover 结果摊给表单，端点填错在保存前就能看见。

    这条会真发外部请求（探测任意 url），所以与编辑页的「测试连接」同一档权限卡；
    下面的现场认证入口则只卡到具体连接，不卡菜单权限。
    """
    await get_login_user(request)
    try:
        data = await McpServerService.discover_auth(body.url, body.auth_type,
                                                   body.auth_config or {})
        return ApiResponse.success(data=data)
    except ValueError as e:
        return ApiResponse.error(400, str(e))


@auth_router.get("/oauth/callback", summary="授权码回跳（浏览器直连，无登录态）")
async def oauth_callback(request: Request, code: str = "", state: str = "",
                         error: str = "", error_description: str = ""):
    """IdP 回跳落点：换 token 落库，然后回一个把结果交给父窗口的极简页面。

    不返回 JSON：这是浏览器地址栏里的一次跳转，回 JSON 用户只会看到一串代码，
    也看不出「可以关掉这个窗口了」。失败也不跳回登录页——用户是在新窗口里认证的，
    原地说清原因更有用（父窗口那边靠轮询兜底）。
    """
    if error:
        return _result_html(False, error_description or error)
    if not code or not state:
        return _result_html(False, "回跳缺少 code/state")
    try:
        done = await McpServerService.complete_oauth(state, code)
        return _result_html(True, "认证成功", int(done.get("mcpId") or 0))
    except ValueError as e:
        return _result_html(False, str(e))
