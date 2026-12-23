<script lang="ts" setup>
/**
 * MCP 现场连接认证弹窗：把「五种认证方式」的差异全吃在一个组件里。
 *
 * 调用方只给 mcpId，弹窗自己问后端「这条连接要怎么认证」（connect 回 mode），
 * 然后按方式呈现四种完全不同的交互：
 * - STATIC：按 auth_config.fields 渲染动态表单，值交给 /values 接口
 *   （SHARED 档写连接配置、USER 档写本人凭证，选哪档由后端按 auth_scope 判）；
 * - OAUTH：新窗口打开授权页 → 同源回跳页 postMessage + 轮询 status 双保险；
 * - DEVICE：展示 userCode + 打开扫码页 + 按服务端给的 interval 轮询；
 * - CLI：登录命令跑在沙箱里，发起时链接还没打印出来，只能轮询把链接从输出里扫出来。
 *   这一类只在深度探索页可用（cliAllowed）：管理页那个进程里没有沙箱，命令跑不了。
 *
 * 为什么 OAuth 要同时听 postMessage 又轮询：postMessage 只有回跳页能发，用户一旦
 * 换了浏览器标签、或回跳被插件拦掉，父页面就永远等不到 —— 那时轮询是唯一能把
 * 「其实已经认证成功」告诉用户的路子。反过来只做轮询会在两次轮询之间白等几秒。
 *
 * 弹窗自己只负责把状态改对：emit('success') 的意思是「认证状态变了，你刷新一下」，
 * 断开认证也走这一个事件——挂载/刷新怎么做是调用方的事（管理页刷那一行，
 * 深度探索页则接着把连接挂上去），这里不替调用方决定下一步。
 */
import type { McpAuthFieldDecl, McpAuthStatus } from './api';

import { computed, onBeforeUnmount, ref, watch } from 'vue';

import { message } from 'ant-design-vue';

import { copyToClipboard } from '#/utils/clipboard';

import * as api from './api';

interface Props {
  /** 是否允许发起 CLI 托管认证：只应给有沙箱可跑命令的深度探索页 */
  cliAllowed?: boolean;
  mcpId?: null | number;
  mcpName?: string;
  open: boolean;
  /** 当前会话 id：CLI 登录在该会话的沙箱里跑，留空则用本人默认工作区 */
  sessionId?: string;
}

const props = withDefaults(defineProps<Props>(), {
  cliAllowed: false,
  mcpId: null,
  mcpName: '',
  sessionId: '',
});

const emit = defineEmits<{
  (e: 'update:open', value: boolean): void;
  (
    e: 'success',
    payload: { expiresAt?: null | number; mcpId: number; revoked?: boolean },
  ): void;
}>();

/**
 * none-该连接不需要认证 / form-填静态凭证 / oauth-已给跳转链接 /
 * device-等扫码 / cli-沙箱里登录后等链接 / done-已认证 /
 * failed-这一步没走通（带原因）
 */
type Phase =
  'cli' | 'device' | 'done' | 'failed' | 'form' | 'loading' | 'none' | 'oauth';

const phase = ref<Phase>('loading');
const status = ref<Partial<McpAuthStatus>>({});
const values = ref<Record<string, string>>({});
const errorText = ref('');
const submitting = ref(false);

// connect 回的一次性现场：跳转地址、扫码码、剩余有效秒数
const authorizeUrl = ref('');
const scanHint = ref('');
const userCode = ref('');
const verifyUri = ref('');
const expiresIn = ref(0);
const remain = ref(0);
const pollNote = ref('');
// CLI 专用的两份进度：沙箱里现在在哪个阶段、登录日志尾部（只看进度不当判据）
const cliStage = ref('');
const cliLog = ref('');
// 轮询连续失败次数（第二次才判死）与「能不能只重试一次取回」：后者跟着失败来源走，
// 超时造成的失败不该再给重试按钮（会话已经作废了）
let pollFails = 0;
const cliRetryable = ref(false);

let pollTimer: null | ReturnType<typeof setTimeout> = null;
let tickTimer: null | ReturnType<typeof setInterval> = null;
let stopped = true;

const fields = computed<McpAuthFieldDecl[]>(
  () => status.value.authConfig?.fields || [],
);

/** 值只按 fields 声明收，多出来的键不送给后端（避免表单残留污染配置） */
const declaredKeys = computed(() => fields.value.map((f) => f.key));

const isUserScope = computed(() => status.value.authScope === 'USER');

/** token 到期时刻的人话版：拿不到具体时间就说「长期有效」，不拿 undefined 去拼日期 */
const expiryText = computed(() => {
  const at = status.value.expiresAt;
  if (!at) return '长期有效';
  return new Date(at * 1000).toLocaleString();
});

/**
 * 该字段是不是密钥：声明没写 secret 时按字段名末段猜一个（AK/API_KEY/TOKEN 这类）。
 * 猜错只是把明文框换成密码框，不影响取值，所以宁可倾向当密钥处理。
 */
function isSecret(decl: McpAuthFieldDecl): boolean {
  if (typeof decl.secret === 'boolean') return decl.secret;
  const last =
    String(decl.key || '')
      .split(/[^0-9A-Z]+/i)
      .findLast(Boolean)
      ?.toLowerCase() ?? '';
  return [
    'ak',
    'api_key',
    'apikey',
    'cert',
    'credential',
    'key',
    'password',
    'secret',
    'token',
  ].some((hint) => last === hint || last.endsWith(hint));
}

function required(decl: McpAuthFieldDecl): boolean {
  // 缺省即必填，与后端 missing_static_fields 同口径（那边也是 required 默认 True）
  return decl.required !== false;
}

function missing(decl: McpAuthFieldDecl): boolean {
  return required(decl) && !String(values.value[decl.key] || '').trim();
}

function stopTimers() {
  if (pollTimer) clearTimeout(pollTimer);
  if (tickTimer) clearInterval(tickTimer);
  pollTimer = null;
  tickTimer = null;
}

function later(seconds: number) {
  stopTimers();
  if (stopped) return;
  pollTimer = setTimeout(() => void checkOnce(), Math.max(1, seconds) * 1000);
}

/** 每秒走一次授权会话倒计时（设备码/CLI 共用）；到 0 就停手，把「重新发起」摆出来 */
function startTick() {
  if (tickTimer) clearInterval(tickTimer);
  tickTimer = setInterval(() => {
    if (remain.value > 0) remain.value -= 1;
    if (remain.value <= 0) {
      // 先记下原本在哪个阶段：phase 一被置成 failed 就再也读不到 'cli' 了
      const isCli = phase.value === 'cli';
      stopTimers();
      phase.value = 'failed';
      errorText.value = isCli
        ? '沙箱登录会话已超时，请重新发起认证'
        : '授权码已超时，请重新发起认证';
    }
  }, 1000);
}

function finish(expiresAt?: null | number) {
  const id = Number(props.mcpId || 0);
  status.value = {
    ...status.value,
    authorized: true,
    expiresAt: expiresAt ?? null,
  };
  stopTimers();
  phase.value = 'done';
  message.success('连接认证完成');
  emit('success', { expiresAt: expiresAt ?? null, mcpId: id });
  close();
}

/** 问一次结果：OAUTH/DEVICE/CLI 三条路都靠它推进（设备码还带回新的轮询节奏） */
async function checkOnce() {
  if (stopped || !props.mcpId) return;
  try {
    if (phase.value === 'cli') {
      // CLI 走 harness 的沙箱口：一次往返带回了链接、进度与结果（探成则后端顺手把
      // token 收回凭证库，worker 建连只能用库里那份，不收回来说什么都是假的「已认证」）
      const ret = await api.CliAuthPoll(props.mcpId, props.sessionId);
      pollFails = 0;
      if (ret.authorized) {
        finish(ret.expiresAt ?? null);
        return;
      }
      authorizeUrl.value = ret.authUrl || authorizeUrl.value;
      cliLog.value = ret.logTail || cliLog.value;
      cliStage.value = ret.stage || cliStage.value;
      pollNote.value = '';
      if (ret.status === 'failed' || ret.status === 'none') {
        stopTimers();
        phase.value = 'failed';
        errorText.value =
          ret.message ||
          (ret.status === 'none'
            ? '沙箱里的登录会话已结束，请重新发起认证'
            : '沙箱里的登录没有成功');
        return;
      }
      later(ret.waitSeconds || 3);
      return;
    }
    const ret = await api.AuthPoll(props.mcpId);
    if (ret.authorized) {
      finish(ret.expiresAt ?? null);
      return;
    }
    if (phase.value === 'device') {
      if (ret.status === 'slow_down') {
        pollNote.value = '授权服务器让我们慢一点，已放慢轮询';
        later(ret.interval || 8);
        return;
      }
      if (ret.status === 'expired' || ret.status === 'none') {
        stopTimers();
        phase.value = 'failed';
        errorText.value = '设备码已失效，请重新发起认证';
        return;
      }
      if (ret.status === 'denied') {
        stopTimers();
        phase.value = 'failed';
        errorText.value = ret.message || '你在授权页拒绝了这次认证';
        return;
      }
      later(ret.waitSeconds || ret.interval || 5);
    } else {
      // OAUTH：status 里没有 pending 一说，没认证就接着问
      later(3);
    }
  } catch (error: any) {
    const msg = error?.message || '未知错误';
    if (phase.value === 'cli') {
      // CLI 这一路的报错几乎都是配置指错了地方或沙箱起不来，重试不会自己好：连着
      // 两次就停下来把话说完，而不是在「正在安装」那行底下永远挂着一句橙色小字
      // （只给一次容错，免得一次网络抖动就把刚扫完的码判死）
      pollFails += 1;
      if (pollFails >= 2) {
        stopTimers();
        phase.value = 'failed';
        cliRetryable.value = true;
        errorText.value = `沙箱里检查登录结果失败：${msg}`;
        return;
      }
      pollNote.value = `查询认证状态失败：${msg}`;
      later(3);
      return;
    }
    // 一次网络抖动不该把用户的扫码过程判死，接着轮下一次
    pollNote.value = `查询认证状态失败：${msg}`;
    later(phase.value === 'device' ? 5 : 3);
  }
}

/** 回到轮询：配置改对了而沙箱里那份登录态还在时，不该逼用户再扫一次码 */
function retryCli() {
  pollFails = 0;
  cliRetryable.value = false;
  pollNote.value = '';
  errorText.value = '';
  phase.value = 'cli';
  if (remain.value <= 0) remain.value = 60;
  startTick();
  later(1);
}

async function start() {
  if (!props.mcpId) return;
  stopped = false;
  stopTimers();
  pollNote.value = '';
  errorText.value = '';
  authorizeUrl.value = '';
  cliStage.value = '';
  cliLog.value = '';
  pollFails = 0;
  cliRetryable.value = false;
  phase.value = 'loading';
  try {
    // 先问一句现在通没通：已认证的连接不该被再推去扫一次码（那会用一次新授权
    // 覆盖掉手上还能用的 token，而且用户会怀疑自己刚才白扫了）
    const st = await api.AuthStatus(props.mcpId);
    status.value = st;
    if (st.needsAuth === false) {
      phase.value = 'none';
      return;
    }
    if (st.authorized) {
      phase.value = 'done';
      return;
    }
    if (st.authType === 'CLI') {
      // 不能“先试一下 workflow 的 connect”：那边的进程没有沙箱，登录后果本就不能在这跑，
      // 与其拿一句后端抛的 400 不如这里就说清去哪一页
      if (!props.cliAllowed) {
        phase.value = 'failed';
        errorText.value =
          'CLI 托管认证的登录命令要跑在沙箱里，请在深度探索页现场发起（本页不支持）';
        return;
      }
      const cli = await api.CliAuthConnect(props.mcpId, props.sessionId);
      status.value = { ...st, ...(cli as Partial<McpAuthStatus>) };
      scanHint.value = cli.scanHint || '';
      expiresIn.value = Number(cli.expiresIn || 0);
      // 装包与登录串在一只后台进程里，此刻只能看到“已投递”，链接靠轮询从日志里抓
      cliStage.value = 'installing';
      phase.value = 'cli';
      remain.value = expiresIn.value;
      startTick();
      later(2);
      return;
    }
    const ret = await api.AuthConnect(props.mcpId);
    status.value = { ...st, ...(ret as Partial<McpAuthStatus>) };
    authorizeUrl.value = ret.authorizeUrl || '';
    scanHint.value = ret.scanHint || '';
    userCode.value = ret.userCode || '';
    verifyUri.value = ret.verificationUriComplete || ret.verificationUri || '';
    expiresIn.value = Number(ret.expiresIn || 0);
    if (ret.mode === 'NONE') {
      phase.value = 'none';
      return;
    }
    if (ret.mode === 'STATIC') {
      values.value = {};
      phase.value = 'form';
      return;
    }
    if (ret.mode === 'DEVICE') {
      phase.value = 'device';
      remain.value = expiresIn.value;
      startTick();
      later(ret.interval || 5);
      return;
    }
    phase.value = 'oauth';
  } catch (error: any) {
    phase.value = 'failed';
    errorText.value = error?.message || '发起认证失败';
  }
}

/** 必须跟着用户点击走：浏览器会拦掉非手势触发的 window.open */
function openAuthorize() {
  if (!authorizeUrl.value) return;
  window.open(authorizeUrl.value, 'mcp-oauth', 'width=760,height=720');
  // 弹窗被拦时用户还能看见链接；轮询无论如何都开起来，回不来 message 也能靠它收尾
  later(3);
}

/** CLI 的链接常常要到另一台设备上打开（沙箱是远端进程，自己弹不了浏览器），所以给复制 */
async function copyAuthUrl() {
  const ok = await copyToClipboard(authorizeUrl.value);
  if (ok) message.success('授权链接已复制');
  else message.warning('复制失败，请手动选中复制');
}

async function submitForm() {
  if (!props.mcpId) return;
  const lack = fields.value.filter((f) => missing(f)).map((f) => f.key);
  if (lack.length > 0) {
    message.warning(`请填写：${lack.join('、')}`);
    return;
  }
  const picked: Record<string, string> = {};
  for (const key of declaredKeys.value) {
    const val = String(values.value[key] || '').trim();
    if (val) picked[key] = val;
  }
  submitting.value = true;
  try {
    const ret = await api.AuthSaveValues(props.mcpId, picked);
    finish(ret?.expiresAt ?? null);
  } catch (error: any) {
    message.error(error?.message || '凭证保存失败');
  } finally {
    submitting.value = false;
  }
}

async function doRevoke() {
  if (!props.mcpId) return;
  try {
    await api.AuthRevoke(props.mcpId);
    message.success('已断开认证');
    // 与认证完成共用一个事件（调用方都是「刷新一下」），靠 revoked 区分方向：
    // 深度探索页据此决定要不要提醒用户重新提问
    emit('success', { mcpId: Number(props.mcpId), revoked: true });
    // 断开后不算认证完成，但页面需要知道状态变了：留在 done 之外的表单里重填
    await start();
  } catch (error: any) {
    message.error(error?.message || '断开认证失败');
  }
}

async function copyCode() {
  const ok = await copyToClipboard(userCode.value);
  if (ok) message.success('验证码已复制');
  else message.warning('复制失败，请手动选中复制');
}

function close() {
  stopped = true;
  stopTimers();
  emit('update:open', false);
}

function onMessage(event: MessageEvent) {
  // 只认自己 origin 发来的回跳结果：第三方脚本 postMessage 不该能冒充认证成功
  if (event.origin !== window.location.origin) return;
  const data: any = event.data;
  if (!data || data.type !== 'mcp-oauth-callback') return;
  if (data.ok) {
    finish(null);
  } else if (data.message) {
    phase.value = 'failed';
    errorText.value = data.message;
  }
}

window.addEventListener('message', onMessage);
watch(
  () => props.open,
  (open) => {
    // 关掉就要把轮询停掉：浏览器后台页签里一个停不下来的 poll 会一直打后端
    if (open) {
      void start();
    } else {
      stopped = true;
      stopTimers();
    }
  },
  // 必须 immediate：调用方都是「同一个 tick 里把 open 置真 + 重建组件」（v-if/:key），
  // 新实例 setup 时 open 已经是 true，不等值变化的 watch 一次都不会触发，
  // 于是 start() 不跑、弹窗永远停在转圈上。immediate 为 false 时走 else 分支，无副作用。
  { immediate: true },
);
onBeforeUnmount(() => {
  stopped = true;
  stopTimers();
  window.removeEventListener('message', onMessage);
});
</script>

<template>
  <a-modal
    :footer="null"
    :open="open"
    :title="`MCP 连接认证${mcpName ? ` - ${mcpName}` : ''}`"
    width="560px"
    @cancel="close"
  >
    <a-spin :spinning="phase === 'loading'">
      <!-- 无需认证：早说清楚，别让页面停在一个没有按钮的空弹窗里 -->
      <template v-if="phase === 'none'">
        <a-alert
          message="该连接无需认证，可直接使用"
          show-icon
          type="success"
        />
        <div class="auth-actions">
          <a-button type="primary" @click="close">知道了</a-button>
        </div>
      </template>

      <!-- 静态凭证：字段完全由 auth_config.fields 决定，页面不硬编任何厂商字段 -->
      <template v-else-if="phase === 'form'">
        <a-alert
          :message="
            isUserScope
              ? '这份凭证只属于你的账号，其他用户各填各的'
              : '这份凭证全平台共用，请填写你有权限的那套密钥'
          "
          show-icon
          type="info"
        />
        <a-form class="auth-form" layout="vertical">
          <a-form-item
            v-for="decl in fields"
            :key="decl.key"
            :help="
              missing(decl) && values[decl.key] !== undefined
                ? '必填'
                : undefined
            "
            :label="decl.label || decl.key"
            :required="required(decl)"
          >
            <a-input-password
              v-if="isSecret(decl)"
              v-model:value="values[decl.key]"
              :placeholder="decl.placeholder || `请输入 ${decl.key}`"
              autocomplete="new-password"
            />
            <a-input
              v-else
              v-model:value="values[decl.key]"
              :placeholder="decl.placeholder || `请输入 ${decl.key}`"
            />
          </a-form-item>
        </a-form>
        <div v-if="fields.length === 0" class="auth-tip">
          这条连接声明了静态凭证但没写字段，请让创建人在「编辑」里补齐认证配置
          （fields 与 headers/query）。
        </div>
        <div class="auth-actions">
          <a-button :loading="submitting" type="primary" @click="submitForm">
            保存凭证
          </a-button>
          <a-button v-if="status.authorized" @click="doRevoke">
            断开认证
          </a-button>
          <a-button @click="close">取消</a-button>
        </div>
      </template>

      <!-- 授权码跳转 -->
      <template v-else-if="phase === 'oauth'">
        <a-alert
          :message="scanHint || '在新窗口完成登录/扫码，回来后自动继续'"
          show-icon
          type="info"
        />
        <div class="auth-tip">
          <span>授权地址：</span>
          <a :href="authorizeUrl" rel="noopener" target="_blank">点此打开</a>
        </div>
        <div v-if="pollNote" class="auth-note">{{ pollNote }}</div>
        <div class="auth-actions">
          <a-button type="primary" @click="openAuthorize">
            打开授权页面
          </a-button>
          <a-button @click="checkOnce">我已完成，立即检查</a-button>
          <a-button @click="close">稍后再说</a-button>
        </div>
      </template>

      <!-- 设备码：用户码是给人抄的，所以放大 + 可复制，倒计时说明它还有效 -->
      <template v-else-if="phase === 'device'">
        <div class="auth-code">
          <span class="auth-code-text">{{
            userCode || '（未返回验证码）'
          }}</span>
          <a-button size="small" type="link" @click="copyCode">复制</a-button>
        </div>
        <a-alert
          message="用手机或另一台设备打开下面的地址，输入上面的验证码完成登录/扫码"
          show-icon
          type="info"
        />
        <div class="auth-tip">
          <a v-if="verifyUri" :href="verifyUri" rel="noopener" target="_blank">
            打开授权页面
          </a>
          <span v-if="remain > 0" class="auth-count">剩余 {{ remain }} 秒</span>
        </div>
        <div v-if="pollNote" class="auth-note">{{ pollNote }}</div>
        <div class="auth-actions">
          <a-button @click="checkOnce">我已经扫了，立即检查</a-button>
          <a-button @click="close">取消</a-button>
        </div>
      </template>

      <!-- CLI 托管：链接要等沙箱里的登录命令打出来，所以先转着圈等，链接到了再变可点 -->
      <template v-else-if="phase === 'cli'">
        <a-alert
          :message="
            scanHint || '正在沙箱里准备登录程序，稍候会自动给出授权链接'
          "
          show-icon
          type="info"
        />
        <!-- 链接是登录命令打到日志里的，平台只能事后捞出来交给用户点：浏览器会拦掉非
             手势触发的 window.open，所以这一路永远是「可点」而不是「已自动跳转」 -->
        <div v-if="authorizeUrl" class="auth-url">{{ authorizeUrl }}</div>
        <div class="auth-tip">
          <a-button
            v-if="authorizeUrl"
            size="small"
            type="link"
            @click="copyAuthUrl"
          >
            复制链接
          </a-button>
          <span v-else>
            {{
              cliStage === 'waiting'
                ? '沙箱里的登录命令还没打出授权链接，可直接看下面的日志'
                : '沙箱正在安装登录程序（npm 装包可能要一两分钟）……'
            }}
          </span>
          <span v-if="remain > 0" class="auth-count">剩余 {{ remain }} 秒</span>
        </div>
        <div v-if="cliLog" class="auth-log">{{ cliLog }}</div>
        <div v-if="pollNote" class="auth-note">{{ pollNote }}</div>
        <div class="auth-actions">
          <a-button v-if="authorizeUrl" type="primary" @click="openAuthorize">
            打开授权页面
          </a-button>
          <a-button @click="checkOnce">我已经登录了，立即检查</a-button>
          <a-button @click="close">取消</a-button>
        </div>
      </template>

      <!-- 已认证：把到期时间摊开，顺手给「断开」，省得用户去管理页找 -->
      <template v-else-if="phase === 'done'">
        <a-alert
          :message="`已认证，token 到期时间：${expiryText}`"
          show-icon
          type="success"
        />
        <div class="auth-tip">
          到期前平台会自动续期；续不上时会重新提示你认证。
        </div>
        <div class="auth-actions">
          <a-button danger @click="doRevoke">断开认证</a-button>
          <a-button type="primary" @click="close">关闭</a-button>
        </div>
      </template>

      <template v-else-if="phase === 'failed'">
        <a-alert :message="errorText || '认证未完成'" show-icon type="error" />
        <!-- 失败时把日志尾部留着：那几行往往就是真正原因（装包失败、命令没找到） -->
        <div v-if="cliLog" class="auth-log">{{ cliLog }}</div>
        <div class="auth-actions">
          <a-button v-if="cliRetryable" @click="retryCli">再查一次</a-button>
          <a-button type="primary" @click="start">重新发起认证</a-button>
          <a-button @click="close">关闭</a-button>
        </div>
      </template>
    </a-spin>
  </a-modal>
</template>

<style scoped>
.auth-actions {
  display: flex;
  gap: 8px;
  justify-content: flex-end;
  margin-top: 16px;
}

.auth-form {
  margin-top: 12px;
}

.auth-tip {
  display: flex;
  gap: 12px;
  align-items: center;
  margin-top: 8px;
  font-size: 12px;
  color: #8c8c8c;
}

.auth-note {
  margin-top: 8px;
  font-size: 12px;
  color: #faad14;
}

.auth-count {
  color: #faad14;
}

/* CLI 的授权链接是从沙箱日志里捞的，整行摊开便于核对与手工复制 */
.auth-url {
  padding: 8px 10px;
  margin-top: 8px;
  font-family: ui-monospace, Consolas, monospace;
  font-size: 12px;
  color: #1677ff;
  word-break: break-all;
  white-space: pre-wrap;
  background: #f0f7ff;
  border-radius: 6px;
}

/* 沙箱里登录命令的日志尾部：等装包时用户需要看到“真的在动”，但不当判据 */
.auth-log {
  padding: 8px 10px;
  margin-top: 8px;
  font-family: ui-monospace, Consolas, monospace;
  font-size: 12px;
  line-height: 1.5;
  color: #8c8c8c;
  word-break: break-all;
  white-space: pre-wrap;
  background: #fafafa;
  border-radius: 6px;
}

.auth-code {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 12px;
  margin-bottom: 12px;
  background: #fafafa;
  border: 1px dashed #d9d9d9;
  border-radius: 8px;
}

.auth-code-text {
  font-family: ui-monospace, Consolas, monospace;
  font-size: 26px;
  font-weight: 600;
  letter-spacing: 4px;
}
</style>
