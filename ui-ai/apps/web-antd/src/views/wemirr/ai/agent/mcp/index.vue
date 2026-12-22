<script lang="ts">
import { defineAsyncComponent, defineComponent, onMounted, ref } from 'vue';

import { useFs } from '@fast-crud/fast-crud';

import AclGrantModal from '../../shared/components/AclGrantModal.vue';
import createCrudOptions from './crud';

const ToolsModal = defineAsyncComponent(() => import('./ToolsModal.vue'));
const AuthModal = defineAsyncComponent(() => import('./AuthModal.vue'));

export default defineComponent({
  name: 'McpServerConfigPageList',
  components: {
    AclGrantModal,
    AuthModal,
    ToolsModal,
  },
  setup() {
    const crudRef = ref();
    const crudBinding = ref();
    // useFs 在 onMounted 里才拿得到 expose，但弹窗回调要能用它刷新，先占个位
    let crudExpose: any = null;

    // 工具查看弹窗
    const toolsModalVisible = ref(false);
    const selectedMcpServer = ref<any>(null);

    const openToolsModal = (mcpServer: any) => {
      selectedMcpServer.value = mcpServer;
      toolsModalVisible.value = true;
    };

    // 资源授权弹窗（ACL）：整表提交，当前授权行由弹窗自己拉
    const grantModalVisible = ref(false);
    const grantItem = ref<any>(null);

    const openGrantModal = (row: any) => {
      grantItem.value = row;
      grantModalVisible.value = true;
    };

    // 连接认证弹窗：认证只改后端存的凭证，本页要知道的唯一事实是「列得重画」
    const authModalVisible = ref(false);
    const authItem = ref<any>(null);

    const openAuthModal = (row: any) => {
      authItem.value = row;
      authModalVisible.value = true;
    };

    const onAuthSuccess = () => crudExpose?.doRefresh();

    onMounted(() => {
      const fs = useFs({
        crudBinding,
        crudRef,
        createCrudOptions,
        context: {
          openAuthModal,
          openGrantModal,
          openToolsModal,
        },
      });

      crudExpose = fs.crudExpose;
      crudExpose.doRefresh();
    });

    return {
      crudBinding,
      crudRef,
      toolsModalVisible,
      selectedMcpServer,
      grantModalVisible,
      grantItem,
      authModalVisible,
      authItem,
      onAuthSuccess,
    };
  },
});
</script>

<template>
  <fs-page class="page-layout-card">
    <fs-crud v-if="crudBinding" ref="crudRef" v-bind="crudBinding" />

    <ToolsModal
      :visible="toolsModalVisible"
      @update:visible="toolsModalVisible = $event"
      :mcp-server="selectedMcpServer"
    />

    <AclGrantModal
      v-if="grantItem"
      v-model:open="grantModalVisible"
      :key="grantItem.id"
      resource-code="mcp"
      :resource-id="grantItem.id"
      :resource-name="grantItem.name"
    />

    <AuthModal
      v-if="authItem"
      v-model:open="authModalVisible"
      :key="authItem.id"
      :mcp-id="authItem.id"
      :mcp-name="authItem.name"
      @success="onAuthSuccess"
    />
  </fs-page>
</template>
