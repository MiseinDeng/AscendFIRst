<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, request, type Connection } from '../../api/workspace';
import type { Approval } from './approval';
import type { ConversationRow } from './chat';
import ProposalCard from './ProposalCard.vue';

const props = defineProps<{
  record: Exclude<ConversationRow['content'], string>;
  known?: Approval;
  connection?: Connection;
}>();
const snapshot = computed(() => ({ ...props.record, digest: props.record.digest ?? '' }));
const detail = shallowRef<Approval>();
const error = ref('');
const opened = ref(false);
const attempt = ref(0);

// Older chat pages contain only an approval reference. Reading it must never
// add an item to the pending list or offer another decision.
watch([opened, () => props.connection, () => props.known, () => props.record.id, () => props.record.kind,
  () => props.record.digest, () => props.record.status, attempt], async (_, __, cleanup) => {
  detail.value = undefined;
  error.value = '';
  const c = props.connection;
  if (!opened.value || !c || props.known) return;
  const { id, kind, digest, status } = snapshot.value;
  if (!isWorkspaceId(id)) return;
  const controller = new AbortController();
  cleanup(() => controller.abort());
  try {
    const item = await request<Approval>('/approvals/' + id, c, undefined, { signal: controller.signal });
    if (controller.signal.aborted) return;
    // Historical pending/running records may predate a later decision. Match
    // the immutable digest before displaying its current status as read-only.
    const matchesState = item.status === status || (!!digest && ['pending', 'running'].includes(status) &&
      (status !== 'running' || item.status !== 'pending'));
    if (item.id !== id || item.kind !== kind || !matchesState || (digest && digest !== item.digest)) {
      error.value = '操作记录与这条消息不一致，未显示详情。';
      return;
    }
    detail.value = item;
  } catch (e) {
    if (!controller.signal.aborted) error.value = messageFor(e);
  }
});
</script>
<template>
  <ProposalCard web historical :approval="known ?? detail ?? snapshot" @reveal="opened = true">
    <template v-if="!known && !detail" #default>
      <p v-if="error" role="alert" class="web-note error">
        {{ error }} <button type="button" class="text-button" @click="attempt++">重试</button>
      </p>
      <p v-else role="status" class="web-note">{{ connection ? '正在读取操作记录…' : '等待重新连接…' }}</p>
    </template>
  </ProposalCard>
</template>
