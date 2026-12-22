from typing import Optional
from pydantic import Field, BaseModel



class McpServerSaveRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128, description="服务名称")
    type: str = Field("SSE", description="连接类型 SSE/STREAMABLE_HTTP/STDIO")
    url: Optional[str] = Field(None, max_length=500, description="SSE / Streamable HTTP 连接地址")
    command: Optional[str] = Field(None, max_length=255, description="STDIO 启动命令")
    args: Optional[str] = Field(None, max_length=1000, description="STDIO 参数 JSON 数组")
    env: Optional[str] = Field(None, max_length=1000, description="环境变量 JSON 对象")
    # 描述必填：harness agent 挂载 MCP 工具时把它拼进工具 description，
    # 缺失会让智能体不知道这条连接能做什么，无法做工具选择。
    description: str = Field(..., min_length=1, max_length=500,
                             description="MCP 描述（这个连接是做什么的，用于智能体工具选择，必填）")
    status: bool = True
    # ---- 连接认证（语义与取值见 service_workflow/services/mcp_auth.py 文件头）----
    # auth_type 为 None = 本次不动认证配置；auth_secret 只写不读（响应里没有这一项）
    auth_type: Optional[str] = Field(None, description="认证方式 NONE/STATIC/OAUTH/DEVICE/CLI")
    auth_config: Optional[dict] = Field(None, description="认证声明：表单字段与注入映射 / OAuth 端点覆盖 / CLI 命令")
    auth_secret: Optional[dict] = Field(None, description="连接级共享凭证值（仅 STATIC+SHARED）")
    auth_scope: Optional[str] = Field(None, description="凭证归属 SHARED-连接级共用 / USER-每人一份")


class McpServerTestRequest(BaseModel):
    """按参数测试连接（添加/编辑表单测试按钮使用，无需保存）"""
    name: Optional[str] = None
    type: str = "SSE"
    url: Optional[str] = None
    command: Optional[str] = None
    args: Optional[str] = None
    env: Optional[str] = None
    auth_type: Optional[str] = None
    auth_config: Optional[dict] = None
    auth_values: Optional[dict] = Field(None, description="表单里现填的凭证值（只在本次探测用，不落库）")
    auth_scope: Optional[str] = None


class McpServerPageRequest(BaseModel):
    """分页查询请求体（前端 fast-crud POST 风格）"""
    current: int = 1
    size: int = 10
    name: Optional[str] = None
    status: Optional[bool] = None


class McpToolCallRequest(BaseModel):
    """调用 MCP 工具（工作流工具节点 / 页面调试）"""
    tool_name: str = Field(..., min_length=1, max_length=128, description="工具名称")
    arguments: dict = Field(default_factory=dict, description="调用参数 JSON 对象")


class McpStaticValuesRequest(BaseModel):
    """静态凭证取值（表单按 auth_config.fields 动态渲染，key 即字段 key）"""
    values: dict = Field(default_factory=dict, description="凭证字段值，空对象视为清空")


class McpOAuthStartRequest(BaseModel):
    """发起一次授权码跳转

    redirect_uri 一般由前端按当前页面 origin 传（开发态 vite 代理、部署态 nginx/LB
    入口各不相同，后端从请求头推容易推出容器内地址）；不传则后端回退按
    X-Forwarded-Host 重建。
    """
    redirect_uri: Optional[str] = Field(None, max_length=500, description="授权回跳地址")


class McpAuthDiscoverRequest(BaseModel):
    """保存前探一下授权服务器（编辑表单里的「发现端点」）

    只读 .well-known 与 RFC9728 元数据、不做动态注册：注册会产生真实 client 记录，
    不该在用户只是填表时就发生。
    """
    url: Optional[str] = Field(None, max_length=500)
    auth_type: str = Field("OAUTH", description="OAUTH/DEVICE（设备码要多探一个端点；CLI 没有授权服务器可探）")
    auth_config: Optional[dict] = None