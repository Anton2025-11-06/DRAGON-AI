import type {
  AddReq,
  CreateCrudOptionsProps,
  CreateCrudOptionsRet,
  DelReq,
  EditReq,
} from '@fast-crud/fast-crud';

import { h } from 'vue';

import { useAccess } from '@vben/access';

import {
  ApiOutlined,
  SafetyCertificateOutlined,
  ToolOutlined,
} from '@ant-design/icons-vue';
import { compute, dict } from '@fast-crud/fast-crud';
import { message, Modal } from 'ant-design-vue';

import { aclRowButton } from '#/plugin/fast-crud/acl-row';
import { hiddenIdColumn, statusDict } from '#/plugin/fast-crud/shared';

import * as api from './api';

/** 认证方式的字典（与后端 mcp_auth.AUTH_* 一一对应） */
const AUTH_TYPES = [
  { color: 'default', label: '无需认证', value: 'NONE' },
  { color: 'blue', label: '静态凭证', value: 'STATIC' },
  { color: 'purple', label: 'OAuth 跳转', value: 'OAUTH' },
  { color: 'orange', label: '设备码授权', value: 'DEVICE' },
  { color: 'cyan', label: 'CLI 托管登录', value: 'CLI' },
];

/** 声明了认证方式才需要填认证那一块（NONE 时整块收起，比灰着好读） */
const authDeclared = compute(
  ({ form }: any) => !!form?.authType && form.authType !== 'NONE',
) as unknown as boolean;

/** STDIO 起的是子进程，没有浏览器回跳地址，这两种认证选了也永远认证不完 */
const STDIO_UNSUPPORTED_AUTH = new Set(['DEVICE', 'OAUTH']);

/**
 * CLI 托管这一类在本页做不了需要真建连的事：它的登录态只能在沙箱里产生（执行通道
 * 只在 service_harness 那边），而且厂商常常压根不把 token 交出来（登录态由 CLI 自己维护，
 * 平台只登记认证状态）——本页既没法现场登录，也没有可注入的凭证去探测与拉工具清单。
 * 拿一个注定红的按钮摆在行上，只会让人反复改本来没写错的配置。
 */
const cliHosted = (row: any) => row?.authType === 'CLI';

/**
 * 认证配置的示例与说明，按「认证方式」各留一份。
 *
 * 原来一个 placeholder 把四种方式的示例全堆在一起，用户选了 CLI 还得自己在几段文字里
 * 认领哪一段是自己的、不相关的三段照样占满屏幕；改成跟着 authType 走，框里只出现
 * 当前这一种该看的内容，可以留空的那两类直接说「留空即可」。
 */
const AUTH_HINTS: Record<string, { helper: string; placeholder: string }> = {
  CLI: {
    placeholder:
      '{"installCommand":"npm i -g xxx-cli","checkCommand":"command -v xxx",' +
      '"loginCommand":"xxx auth login --device -y","logoutCommand":"xxx auth logout -y",' +
      '"statusCommand":"xxx auth status --format json",' +
      '"statusMatchJson":{"authenticated":true},"authUrlDomain":"login.xxx.com"}',
    helper:
      '必填：loginCommand、statusCommand、登录判据（statusMatch 或 statusMatchJson）。' +
      '登录命令得选不等本机回调的形态——沙箱里的 ' +
      '127.0.0.1 不是用户浏览器那台机器，dws 用 --device。' +
      '不必填 token：这类登录态由 CLI 自己在沙箱里维护，平台只登记你认证过；' +
      '厂商肯把 token 交出来时才填 tokenCommand/tokenPath（那就要真能读到）。' +
      '建议填 logoutCommand：每次发起认证都先撤掉上一次那份，否则沙箱里残留的旧登录态' +
      '会让第一次探针就命中，人没扫也报已认证。可选 installCommand/checkCommand/' +
      'loginTimeout/pathExtra/loginEnv（跑命令前导出到沙箱 shell，如 DWS_CHANNEL）',
  },
  DEVICE: {
    placeholder:
      '留空即可\n端点特殊时才填: {"issuer":"https://auth.example.com",' +
      '"deviceAuthorizationUrl":"https://.../device","scopes":"read"}',
    helper:
      '留空即可：保存后自动发现设备码端点。端点特殊时才填，可点「发现端点」先把端点填进来再改',
  },
  OAUTH: {
    placeholder:
      '留空即可\n端点特殊时才填: {"issuer":"https://auth.example.com",' +
      '"authorizeUrl":"...","tokenUrl":"...","scopes":"openid","clientId":"..."}',
    helper:
      '留空即可：保存后自动发现端点、按需动态注册客户端。要覆盖就点「发现端点」先把端点填进来再改；' +
      '钉钉这类非标 IdP 另有 pkce/tokenBody/paramAliases/authorizeParams 四个口子；' +
      'clientSecret 只写不读：这里不填即沿用已存的那份，填新值才替换，填空串才是清空',
  },
  STATIC: {
    placeholder:
      '{"fields":[{"key":"API_KEY","label":"API Key","secret":true}],' +
      '"headers":{"Authorization":{"field":"API_KEY","prefix":"Bearer "}}}',
    helper:
      '必填：fields（至少一项、key 不重复）+ headers 或 query 至少一个注入位置；' +
      '映射里引用的 field 必须在 fields 里声明过',
  },
};

/** 认证方式为空（老数据）或将来加了新类型时的兜底，别让框里一点提示都没有 */
const AUTH_HINT_FALLBACK = {
  helper: 'JSON 对象格式',
  placeholder: '{"...":"..."}',
};

/**
 * 按认证方式取示例/说明。
 *
 * fast-crud 运行时支持 compute 嵌在任何配置值里（含 component.placeholder），但它的
 * .d.ts 把这些位置都声明成了字面量类型，只能断言回去。
 */
function authHint(field: 'helper' | 'placeholder') {
  return compute(
    ({ form }: any) =>
      AUTH_HINTS[String(form?.authType || '')]?.[field] ??
      AUTH_HINT_FALLBACK[field],
  ) as unknown as string;
}

/** 认证配置里的 JSON 文本域就地校验：错到提交才报会被当成“保存失败”，看不出哪一行 */
function jsonRule(label: string) {
  return {
    trigger: 'blur',
    async validator(_rule: any, value: any) {
      try {
        api.parseAuthJson(value, label);
      } catch (error: any) {
        throw new Error(error?.message || `${label}格式不对`);
      }
    },
  };
}

/**
 * 「填充示例」用的样板配置。
 *
 * placeholder 里那串示例是压成一行的，抄进文本域还得自己补换行；这里直接给展开好的
 * 对象，交给 stringifyAuthJson 缩排成多行，用户改改值就能用，不必先跟括号搏斗。
 */
const SAMPLE_AUTH_CONFIG: Record<string, any> = {
  CLI: {
    installCommand: 'npm i -g xxx-cli',
    checkCommand: 'command -v xxx-cli',
    loginCommand: 'xxx-cli auth login --device -y',
    logoutCommand: 'xxx-cli auth logout -y',
    loginTimeout: 900,
    statusCommand: 'xxx-cli auth status --format json',
    statusMatchJson: { authenticated: true },
    authUrlDomain: 'login.xxx.com',
    pathExtra: '/usr/local/bin:/root/.npm-global/bin',
    loginEnv: { XXX_LANG: 'zh' },
    scanHint:
      '在打开的页面里确认授权即可，确认后可以关掉标签页，回到这里等结果',
  },
  STATIC: {
    fields: [{ key: 'API_KEY', label: 'API Key', secret: true }],
    headers: { Authorization: { field: 'API_KEY', prefix: 'Bearer ' } },
  },
};

/** STDIO 那两个框的样板：一个真跑得通的公共 server，比留空好抄 */
const SAMPLE_STDIO = {
  args: '["-y", "@modelcontextprotocol/server-filesystem", "/data"]',
  command: 'npx',
};

/** 两种 HTTP 端点不通用，各给一条按形态写的地址 */
const SAMPLE_URL = {
  SSE: 'http://127.0.0.1:3000/sse',
  STREAMABLE_HTTP: 'https://mcp.example.com/mcp',
};

/**
 * 按当前「连接类型 + 认证方式」把示例填进空框，已有内容一律不动。
 *
 * 与 discoverEndpoints 同一条口径：只填空格子，不能把刚改对的那一项盖掉。两处故意不碰——
 * OAuth/设备码的认证配置留空才是最优解（后端会自动发现），凭证取值是真密钥（填个假值只会
 * 把一个本来能成的连接测成鉴权失败）。
 */
function fillSample(form: any) {
  if (!form) {
    return;
  }
  const filled: string[] = [];
  const put = (key: string, label: string, value: string) => {
    const current = form[key];
    const blank =
      current === undefined ||
      current === null ||
      String(current).trim() === '';
    if (value && blank) {
      form[key] = value;
      filled.push(label);
    }
  };

  const type = String(form.type || 'SSE');
  if (type === 'STDIO') {
    put('command', '启动命令', SAMPLE_STDIO.command);
    put('args', '启动参数', SAMPLE_STDIO.args);
  } else {
    put(
      'url',
      '连接 URL',
      type === 'STREAMABLE_HTTP' ? SAMPLE_URL.STREAMABLE_HTTP : SAMPLE_URL.SSE,
    );
  }

  const authType = String(form.authType || '');
  const sample = SAMPLE_AUTH_CONFIG[authType];
  if (sample) {
    put('authConfig', '认证配置', api.stringifyAuthJson(sample));
  }
  if (authType === 'DEVICE' || authType === 'OAUTH') {
    message.info('OAuth / 设备码不必填认证配置：端点会在保存后自动发现');
  }
  if (authType === 'STATIC') {
    message.info('凭证取值没给示例：那是真密钥，示例值只会把连接测成鉴权失败');
  }

  if (filled.length === 0) {
    message.info('相关的框都已经填过了，没有需要补示例的空格');
    return;
  }
  message.success(`已填入示例：${filled.join('、')}，改成真实值后再保存`);
}

export default function createCrudOptions(
  props: CreateCrudOptionsProps,
): CreateCrudOptionsRet {
  const { openAuthModal, openGrantModal, openToolsModal } = props.context || {};
  // 操作按钮两层 AND：功能权限管这类事让不让你做，行上的 actions 管这一条你能不能做
  const { hasPermission } = useAccess();

  /** 按已保存的连接测一次：会真的外连第三方，所以后端卡的是「测试连接」 */
  async function testConnection(row: any) {
    const hide = message.loading('正在测试连接...', 0);
    try {
      const result = await api.TestConnection(row.id);
      hide();
      if (result.success) {
        Modal.success({
          content: h('div', [
            h('p', `服务器: ${result.serverName}`),
            h('p', `可用工具数量: ${result.toolCount}`),
            h('p', `响应时间: ${result.responseTime}ms`),
          ]),
          title: '连接测试成功',
        });
      } else if (result.authRequired) {
        // 未认证/已过期是用户自己能解的事：给一个「去认证」比只回一串红字有用
        Modal.confirm({
          cancelText: '知道了',
          content: result.errorMessage || '该连接需要先完成认证',
          okText: '去认证',
          onOk: () => openAuthModal?.(row),
          title: '连接需要认证',
        });
      } else {
        Modal.error({
          content: h('div', [
            h('p', { style: { color: 'red' } }, result.errorMessage),
            h('p', `响应时间: ${result.responseTime}ms`),
          ]),
          title: '连接测试失败',
        });
      }
    } catch (error: any) {
      hide();
      Modal.error({
        content: error.message || '未知错误',
        title: '连接测试失败',
      });
    }
  }

  /**
   * 探一次授权服务器（OAUTH/DEVICE 表单专用）：把 .well-known 的端点摊进 authConfig。
   *
   * 不是必经步骤——不点也行，后端在发起认证时会自己发现一次；这里只是让
   * 「端点填错了」在保存前就看见，而不是等用户去扫码时弹一个看不懂的错。
   */
  async function discoverEndpoints(form: any) {
    const type = String(form?.authType || '');
    if (type !== 'OAUTH' && type !== 'DEVICE') {
      message.info('只有 OAuth / 设备码认证需要探授权端点');
      return;
    }
    let config: any;
    try {
      config = api.parseAuthJson(form?.authConfig, '认证配置');
    } catch (error: any) {
      message.warning(error.message);
      return;
    }
    const hide = message.loading('正在发现授权端点...', 0);
    try {
      const meta = await api.AuthDiscover({
        authConfig: config || undefined,
        authType: type as any,
        url: form?.url,
      });
      hide();
      // 手填值优先：探到的只填空格子，不能把用户刚改对的那一项盖掉
      const merged = {
        ...config,
        authorizeUrl:
          String((config || {}).authorizeUrl || '') ||
          meta.authorizationEndpoint ||
          '',
        deviceAuthorizationUrl:
          String((config || {}).deviceAuthorizationUrl || '') ||
          meta.deviceAuthorizationEndpoint ||
          '',
        issuer: String((config || {}).issuer || '') || meta.issuer || '',
        registrationUrl:
          String((config || {}).registrationUrl || '') ||
          meta.registrationEndpoint ||
          '',
        scopes:
          String((config || {}).scopes || '') || meta.scopesSupported || '',
        tokenUrl:
          String((config || {}).tokenUrl || '') || meta.tokenEndpoint || '',
      };
      form.authConfig = api.stringifyAuthJson(merged);
      message.success('已填入发现的端点');
    } catch (error: any) {
      hide();
      Modal.error({
        content: error.message || '发现失败',
        title: '没能发现授权端点',
      });
    }
  }

  return {
    crudOptions: {
      request: {
        pageRequest: async (query: any) => {
          return await api.PageList(query);
        },
        addRequest: async ({ form }: AddReq) => await api.AddObj(form),
        editRequest: async ({ form, row }: EditReq) =>
          // 表单里已经没有「启用状态」这一项了，可后端把缺省当启用：不带这一项，
          // 改个描述就会把已停用的连接悄悄启用回去，所以按列表那一份原样透传
          await api.UpdateObj(form.id, {
            ...form,
            status: row?.status ?? form?.status,
          }),
        delRequest: async ({ row }: DelReq) => await api.DelObj(row.id),
      },
      toolbar: {
        buttons: {},
      },
      actionbar: {
        buttons: {
          add: { show: hasPermission('workflow:mcp:add') },
        },
      },
      form: {
        wrapper: {
          buttons: {
            // 表单底部“测试连接”按钮：放到确定(ok, order=5)左边，按当前表单参数测试，无需保存
            // CLI 托管不摆这个按钮：它的登录态只能在沙箱里产生，本页既登录不了也没有
            // 可注入的凭证，按参数探测必然失败——和行上那个按钮同一条口径（见 cliHosted）
            testConnection: {
              text: '测试连接',
              order: 4.5,
              show: compute(
                ({ form }: any) => form?.authType !== 'CLI',
              ) as unknown as boolean,
              async click({ form }: any) {
                const hide = message.loading('正在测试连接...', 0);
                try {
                  const result = await api.TestParams(form);
                  hide();
                  if (result.success) {
                    Modal.success({
                      title: '连接测试成功',
                      content: h('div', [
                        h('p', `服务器: ${result.serverName}`),
                        h('p', `可用工具数量: ${result.toolCount}`),
                        h('p', `响应时间: ${result.responseTime}ms`),
                      ]),
                    });
                  } else if (result.authRequired) {
                    // 表单未保存时无处存凭证（OAuth 的 token 只有保存后走完跳转才有），
                    // 这里只能告知下一步，不能给「去认证」按钮坑住一个不存在的连接 id
                    Modal.warning({
                      content:
                        result.errorMessage ||
                        '请先保存连接并完成认证，再回来测试',
                      title: '需要先完成认证',
                    });
                  } else {
                    Modal.error({
                      title: '连接测试失败',
                      content: h('div', [
                        h(
                          'p',
                          { style: { color: 'red' } },
                          result.errorMessage,
                        ),
                        h('p', `响应时间: ${result.responseTime}ms`),
                      ]),
                    });
                  }
                } catch (error: any) {
                  hide();
                  Modal.error({
                    title: '连接测试失败',
                    content: error.message || '未知错误',
                  });
                }
              },
            },
            // “发现端点”：只探 .well-known、不做动态注册（注册会在 IdP 那边留 client）
            // 只有 OAuth / 设备码有授权端点可探，其他方式下这个按钮纯属多余
            discoverAuth: {
              text: '发现端点',
              order: 4.4,
              show: compute(
                ({ form }: any) =>
                  form?.authType === 'DEVICE' || form?.authType === 'OAUTH',
              ) as unknown as boolean,
              click: ({ form }: any) => void discoverEndpoints(form),
            },
            // “填充示例”：按当前连接类型与认证方式，把样板 JSON 展开填进还空着的框
            fillSample: {
              text: '填充示例',
              order: 4.3,
              click: ({ form }: any) => fillSample(form),
            },
          },
        },
      },
      columns: {
        id: hiddenIdColumn,
        name: {
          title: '服务名称',
          type: 'text',
          search: { show: true },
          form: {
            rules: [{ required: true, message: '请输入服务名称' }],
            component: {
              placeholder: '请输入服务名称',
            },
          },
          column: { width: 180, ellipsis: true },
        },
        description: {
          title: '描述',
          type: 'textarea',
          form: {
            rules: [{ required: true, message: '请输入 MCP 描述' }],
            component: {
              placeholder: '这个 MCP 连接是做什么的',
              rows: 2,
            },
            col: { span: 24 },
            helper:
              '深度探索智能体靠这句话决定调不调这个工具，写清能做什么、不能做什么',
          },
          column: { width: 200, ellipsis: true, show: false },
        },
        type: {
          title: '连接类型',
          type: 'dict-radio',
          dict: dict({
            data: [
              { value: 'SSE', label: 'SSE', color: 'green' },
              {
                value: 'STREAMABLE_HTTP',
                label: 'Streamable HTTP',
                color: 'purple',
              },
              { value: 'STDIO', label: 'STDIO', color: 'blue' },
            ],
          }),
          addForm: {
            value: 'SSE',
          },
          form: {
            helper:
              'STDIO 起子进程，填启动命令；SSE / Streamable HTTP 填连接地址',
          },
          // 换了类型，能用的认证方式就跟着变了：这里顺手把已经不支持的那个值复位，
          // 免得留着一个下拉里都看不见的选项，保存到表单外才发现存不下去
          valueChange({ form, value }: any) {
            // 表格里单元格的值变化也会走到这里，那边没有 form
            if (!form) {
              return;
            }
            if (
              value === 'STDIO' &&
              STDIO_UNSUPPORTED_AUTH.has(String(form.authType))
            ) {
              form.authType = 'NONE';
              message.info(
                'STDIO 连接不支持 OAuth / 设备码，认证方式已复位为「无需认证」',
              );
            }
          },
          column: {
            width: 150,
          },
        },
        command: {
          title: '启动命令',
          type: 'text',
          form: {
            // 下面这几个框按连接类型出现：不相关的不占位置，用户不必在几个空框前认领
            show: compute(
              ({ form }: any) => form?.type === 'STDIO',
            ) as unknown as boolean,
            component: {
              placeholder: '例如: npx',
            },
          },
          column: { show: false },
        },
        args: {
          title: '启动参数',
          type: 'textarea',
          form: {
            show: compute(
              ({ form }: any) => form?.type === 'STDIO',
            ) as unknown as boolean,
            component: {
              placeholder:
                'JSON 数组，例如: ["@modelcontextprotocol/server-filesystem", "/data"]',
              rows: 3,
            },
            col: { span: 24 },
          },
          column: { show: false },
          // 将JSON字符串转换为格式化的文本用于显示
          valueBuilder({ value, row, key }: any) {
            if (value && typeof value === 'string') {
              try {
                JSON.parse(value);
                row[key] = value; // 保持原始JSON字符串
              } catch {
                row[key] = value;
              }
            }
          },
        },
        url: {
          title: '连接 URL',
          type: 'text',
          form: {
            // STDIO 靠 command/args 起子进程，地址字段只在两种 HTTP 模式下有意义。
            // fast-crud 运行时支持 form.show 传 compute（跟着当前表单值重算），但它的
            // .d.ts 把 show 声明成了 boolean，只能断言回去
            show: compute(
              ({ form }: any) => form?.type !== 'STDIO',
            ) as unknown as boolean,
            // rules 里的必填没留：STDIO 下 url 本就为空，一刀切的 required 会拦住保存
            component: {
              placeholder:
                'SSE: http://localhost:3000/sse；HTTP: https://host/mcp',
            },
            helper: '两种端点不通用，按 server 文档填',
          },
          column: { show: false },
        },
        env: {
          title: '环境变量',
          type: 'textarea',
          form: {
            // HTTP 模式的凭证进请求头，这份 env 只有 STDIO 子进程会真的读到
            // （后端对 SSE 只校验 JSON 格式是否合法，并不注入）
            show: compute(
              ({ form }: any) => form?.type === 'STDIO',
            ) as unknown as boolean,
            col: { span: 24 },
            component: {
              placeholder: '例如: {"API_KEY": "your-key", "DEBUG": "true"}',
              rows: 3,
            },
            helper: '注入给 STDIO 子进程；静态凭证会自动注入，不必写在这里',
          },
          column: { show: false },
        },
        authType: {
          title: '认证方式',
          type: 'dict-select',
          dict: dict({ data: AUTH_TYPES }),
          addForm: { value: 'NONE' },
          form: {
            col: { span: 12 },
            component: {
              // 下拉里只留当前连接类型用得上的方式（options 优先于 dict.data，
              // 列表那一列仍按完整字典渲染彩色标签）
              options: compute(({ form }: any) =>
                form?.type === 'STDIO'
                  ? AUTH_TYPES.filter(
                      (item) => !STDIO_UNSUPPORTED_AUTH.has(item.value),
                    )
                  : AUTH_TYPES,
              ) as unknown as any[],
            },
            helper:
              '选完方式，下面只出现这一种需要配的项；OAuth/设备码/CLI 的凭证不填这里，' +
              '保存后点行上的「连接认证」扫码或登录（前两种 token 自动续期，' +
              'CLI 托管的登录态在沙箱里，过期只能重新登录）',
          },
          column: { width: 110 },
        },
        authScope: {
          title: '凭证归属',
          type: 'dict-radio',
          dict: dict({
            data: [
              { label: '连接级共用', value: 'SHARED' },
              { label: '每人一份', value: 'USER' },
            ],
          }),
          addForm: { value: 'SHARED' },
          form: {
            // 扫码登进去的是个人身份，后端对 OAUTH/DEVICE/CLI 强制 USER，这里只让静态凭证选
            show: compute(
              ({ form }: any) => form?.authType === 'STATIC',
            ) as unknown as boolean,
            col: { span: 12 },
            helper:
              '连接级共用：密钥填在下面；每人一份：各自在「连接认证」里填',
          },
          column: { show: false },
        },
        authConfig: {
          title: '认证配置',
          type: 'textarea',
          form: {
            col: { span: 24 },
            component: {
              placeholder: authHint('placeholder'),
              rows: 5,
            },
            helper: authHint('helper'),
            rules: [jsonRule('认证配置')],
            show: authDeclared,
          },
          column: { show: false },
          // 后端下发的是对象，文本域要字符串；提交时再由 api 层转回去
          valueBuilder({ value, row, form, key }: any) {
            const text = api.stringifyAuthJson(value);
            if (row) row[key] = text;
            if (form) form[key] = text;
          },
        },
        authValues: {
          title: '凭证取值',
          type: 'textarea',
          form: {
            col: { span: 24 },
            component: {
              placeholder: '例如: {"API_KEY": "sk-xxxx"}',
              rows: 3,
            },
            helper: '键对应认证配置里的 fields[].key；留空表示不改动已存的值',
            rules: [jsonRule('凭证取值')],
            // 归属为「每人一份」时这些值属于各个用户，不归连接配置管
            show: compute(
              ({ form }: any) =>
                form?.authType === 'STATIC' && form?.authScope !== 'USER',
            ) as unknown as boolean,
          },
          column: { show: false },
          // 值绝不下发（接口只回 authConfigured 布尔），这里永远给空框
          valueBuilder({ row, form, key }: any) {
            if (row) row[key] = '';
            if (form) form[key] = '';
          },
        },
        status: {
          title: '启用状态',
          type: 'dict-switch',
          // 这一项不在添加/编辑表单里出现：新增一律是启用的（后端默认值），
          // 列表那一列只负责看出这条现在通不通得了，配置表单里少一个容易误点的开关
          form: { show: false },
          dict: statusDict(),
          column: {
            width: 120,
          },
        },
        // 创建人：按钮置灰时得知道找谁要授权（展示名由列表接口批量翻好）
        creatorName: {
          title: '创建人',
          type: 'text',
          column: { width: 110, ellipsis: true },
          form: { show: false },
          search: { show: false },
        },
      },
      rowHandle: {
        fixed: 'right',
        width: 400,
        buttons: {
          edit: aclRowButton({
            action: 'edit',
            order: 0,
            show: hasPermission('workflow:mcp:edit'),
            text: '编辑',
            // 自绘按钮走不到内置 edit 的默认行为，显式打开编辑表单
            onClick: (row, scope) =>
              props.crudExpose?.openEdit({ index: scope?.index, row }),
          }),
          remove: aclRowButton({
            action: 'delete',
            danger: true,
            order: 1,
            show: hasPermission('workflow:mcp:delete'),
            text: '删除',
            onClick: (row) => {
              Modal.confirm({
                content: `确定要删除MCP服务"${row.name}"吗？`,
                okType: 'danger',
                onOk: async () => {
                  await props.crudExpose?.doRemove(
                    { row },
                    { noConfirm: true },
                  );
                  message.success('删除成功');
                },
              });
            },
          }),
          testConnection: aclRowButton({
            action: 'test',
            icon: ApiOutlined,
            order: 2,
            show: hasPermission('workflow:mcp:test-external'),
            text: '测试连接',
            // 与「连接认证」同口径：CLI 托管在本页测不了，只能去深度探索页现场验证
            disabled: cliHosted,
            title: '测试MCP连接（CLI 托管请去深度探索页现场验证）',
            onClick: (row) => void testConnection(row),
          }),
          connectAuth: aclRowButton({
            // 只卡 use：被授权的使用者也得能自己扫码，不能只能找 owner 代扫一次
            action: 'use',
            icon: SafetyCertificateOutlined,
            order: 2.5,
            text: '连接认证',
            // 无需认证的连接没任何东西可认证，按钮摆着只会让人自问是不是漏了一步
            when: (row: any) => !!row?.authType && row.authType !== 'NONE',
            // CLI 托管在本页连不上：登录命令要有沙箱可跑，而执行通道只在 service_harness 那边
            disabled: cliHosted,
            title:
              '按该连接声明的认证方式完成扫码/填凭证（CLI 托管请去深度探索页现场认证）',
            onClick: (row) => openAuthModal?.(row),
          }),
          viewTools: aclRowButton({
            action: 'tools',
            icon: ToolOutlined,
            order: 3,
            show: hasPermission('workflow:mcp:toolList'),
            text: '查看工具',
            // 拉清单同样是现场建连，与「测试连接」同一个坑，也就同一条置灰规则
            disabled: cliHosted,
            title: '查看MCP工具（CLI 托管请去深度探索页现场认证后查看）',
            onClick: (row) => openToolsModal?.(row),
          }),
          grant: aclRowButton({
            action: 'share',
            order: 4,
            show: hasPermission('workflow:mcp:grant'),
            text: '授权',
            onClick: (row) => openGrantModal?.(row),
          }),
        },
      },
    },
  };
}
