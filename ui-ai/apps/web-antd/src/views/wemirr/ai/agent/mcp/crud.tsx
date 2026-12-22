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
import { message, Modal, Tag } from 'ant-design-vue';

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
        editRequest: async ({ form }: EditReq) =>
          await api.UpdateObj(form.id, form),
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
            testConnection: {
              text: '测试连接',
              order: 4.5,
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
            discoverAuth: {
              text: '发现端点',
              order: 4.4,
              click: ({ form }: any) => void discoverEndpoints(form),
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
              placeholder: '必填，描述这个 MCP 连接是做什么的',
              rows: 2,
            },
            col: { span: 24 },
            helper:
              '作为深度探索智能体的工具描述，用于让模型判断该调用哪个工具，务必写清楚能力边界',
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
          column: {
            width: 150,
          },
        },
        command: {
          title: 'STDIO命令',
          type: 'text',
          form: {
            component: {
              placeholder: '例如: npx',
            },
            helper: 'STDIO模式下的可执行命令',
          },
          column: { show: false },
        },
        args: {
          title: 'STDIO参数',
          type: 'textarea',
          form: {
            component: {
              placeholder: '例如: ["@modelcontextprotocol/server-filesystem"]',
              rows: 3,
            },
            col: { span: 24 },
            helper: 'JSON数组格式，例如: ["arg1", "arg2"]',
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
            // rules: [
            //   { required: true, message: '请输入连接 URL', trigger: 'change' },
            // ],
            component: {
              placeholder:
                'SSE: http://localhost:3000/sse；HTTP: https://host/mcp',
            },
            helper:
              'SSE 填 sse 端点，Streamable HTTP 填 mcp 端点（两者不通用，按 server 文档选）',
          },
          column: { show: false },
        },
        env: {
          title: '环境变量',
          type: 'textarea',
          form: {
            col: { span: 24 },
            component: {
              placeholder: '例如: {"API_KEY": "your-key", "DEBUG": "true"}',
              rows: 3,
            },
            helper: 'JSON对象格式，例如: {"KEY": "value"}',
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
            helper:
              'OAuth/设备码的取值不填在这里：保存后点行上的「连接认证」完成扫码/登录，' +
              '平台缓存 token 并在到期前自动续期；CLI 托管的登录命令要跑在沙箱里，' +
              '只能到深度探索页现场发起',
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
              '「每人一份」每个用户自己填凭证；「连接级共用」一套密钥大家共用（只有静态凭证支持）',
          },
          column: { show: false },
        },
        authConfig: {
          title: '认证配置',
          type: 'textarea',
          form: {
            col: { span: 24 },
            component: {
              placeholder:
                '静态凭证: {"fields":[{"key":"API_KEY"}],"headers":{"Authorization":{"field":"API_KEY","prefix":"Bearer "}}}\n' +
                'OAuth/设备码: 留空即可（自动发现），只有端点特殊时才填 {"issuer":"...","tokenUrl":"..."}\n' +
                '非标 IdP: {"pkce":false,"tokenBody":"json","paramAliases":{"grant_type":"grantType"},"authorizeParams":{"prompt":"consent"}}\n' +
                'CLI 托管: {"installCommand":"npm i -g xxx-cli","checkCommand":"command -v xxx",' +
                '"loginCommand":"xxx auth login --device -y","statusCommand":"xxx auth status --format json",' +
                '"statusMatchJson":{"authenticated":true},"loginEnv":{"DWS_CHANNEL":"xxx"},' +
                '"tokenPath":"~/.xxx/token.json","tokenField":"accessToken","authUrlDomain":"login.xxx.com"}',
              rows: 5,
            },
            helper:
              '静态凭证必填 fields 与 headers/query；CLI 托管必填 loginCommand/statusCommand/' +
              '登录判据/token 取回口（tokenCommand 或 tokenPath）。CLI 的登录命令得选不依赖本机' +
              '回调的形态（沙箱里的 127.0.0.1 不是用户浏览器那台，拿 loopback 接 code 天生跑不通，' +
              'dws 用 --device）。clientSecret 与 loginEnv 里的机密值属于机密，下发时脱敏，' +
              '没改动就别重填',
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
              placeholder:
                '例如: {"API_KEY": "sk-xxxx"}（键与认证配置里的 fields[].key 对应）',
              rows: 3,
            },
            helper:
              '只有「静态凭证 + 连接级共用」会落库；留空表示不改动已存的值。归属为「每人一份」时请用「连接认证」填自己那份',
            rules: [jsonRule('凭证取值')],
            show: compute(
              ({ form }: any) => form?.authType === 'STATIC',
            ) as unknown as boolean,
          },
          column: { show: false },
          // 值绝不下发（接口只回 authConfigured 布尔），这里永远给空框
          valueBuilder({ row, form, key }: any) {
            if (row) row[key] = '';
            if (form) form[key] = '';
          },
        },
        authState: {
          title: '我的认证状态',
          type: 'text',
          form: { show: false },
          search: { show: false },
          column: {
            order: 45,
            width: 120,
            // 状态按「看列表这个人」算：USER 档认证每人一份，别人已认证不代表你能用
            render: ({ row }: any) => {
              if (!row.authType || row.authType === 'NONE') {
                return h(Tag, {}, () => '无需认证');
              }
              // 嵌套三元会被 prettier 和 unicorn 同时拉扯，这里直接展平
              let state = { color: 'orange', text: '未认证' };
              if (row.authorized) {
                state = { color: 'green', text: '已认证' };
              } else if (row.authExpired) {
                state = { color: 'red', text: '已过期' };
              }
              return h(Tag, { color: state.color }, () => state.text);
            },
          },
        },
        status: {
          title: '启用状态',
          type: 'dict-switch',
          form: {
            value: true,
            component: {
              checkedChildren: '启用',
              unCheckedChildren: '禁用',
            },
          },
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
            title: '测试MCP连接',
            onClick: (row) => void testConnection(row),
          }),
          connectAuth: aclRowButton({
            // 只卡 use：被授权的使用者也得能自己扫码，不能只能找 owner 代扫一次
            action: 'use',
            icon: SafetyCertificateOutlined,
            order: 2.5,
            text: '连接认证',
            // CLI 托管在本页连不上：登录命令要有沙箱可跑，而执行通道只在 service_harness 那边
            disabled: (row: any) => row?.authType === 'CLI',
            title:
              '按该连接声明的认证方式完成扫码/填凭证（CLI 托管不支持在这里发起，请到深度探索页现场认证）',
            onClick: (row) => openAuthModal?.(row),
          }),
          viewTools: aclRowButton({
            action: 'tools',
            icon: ToolOutlined,
            order: 3,
            show: hasPermission('workflow:mcp:toolList'),
            text: '查看工具',
            title: '查看MCP工具',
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
