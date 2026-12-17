<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import ReplyText from './ReplyText.vue';
import WebActivity from './WebActivity.vue';
import { elapsedLabel, processCaption, type TurnActivity } from './turnActivity';

const props = defineProps<{ activity: TurnActivity; finalizing?: boolean; thinking?: string; thinkingLive?: boolean }>();
const finished = computed(() => !!props.finalizing || props.activity.answered);
const singleGroup = computed(() => {
  const { parts, omitted, hasThinking } = props.activity;
  return parts.length === 1 && parts[0].kind === 'tools' && !omitted && !hasThinking ? parts[0] : undefined;
});
const elapsed = computed(() => props.activity.elapsed ? elapsedLabel(props.activity.elapsed) : undefined);
const label = computed(() => processCaption(props.activity, props.thinkingLive));
// Only the transition into an answer closes the transcript. A subsequent
// refresh of the same turn must not close a disclosure the reader reopened.
const open = ref(!finished.value);
const thinkingOpen = ref(false);
watch(finished, done => { open.value = !done; });
function toggle(event: Event) {
  const expanded = (event.currentTarget as HTMLDetailsElement).open;
  if (props.activity.hasThinking) thinkingOpen.value = expanded;
  else open.value = expanded;
}
</script>

<template>
  <WebActivity v-if="singleGroup" :key="finished ? 'recorded' : 'live'" :turn-id="activity.turnId"
    :group="singleGroup" :settled="finished" :elapsed="elapsed" class="web-process" />
  <component v-else :is="finished || activity.hasThinking ? 'details' : 'div'" class="web-process turn-process"
    :data-turn-id="activity.turnId" :open="(activity.hasThinking ? thinkingOpen : finished && open) || undefined"
    :data-finished="finished || undefined" :data-thinking="activity.hasThinking || undefined" @toggle.self="toggle">
    <summary v-if="finished || activity.hasThinking" class="process-summary">
      <span class="process-label" :title="label" :role="activity.hasThinking ? 'status' : undefined">{{ label }}</span>
      <span v-if="elapsed" class="process-duration">· {{ elapsed }}</span>
      <WebIcon name="right" />
    </summary>
    <div v-if="activity.hasThinking ? thinkingOpen : open" class="process-content"
      :tabindex="activity.hasThinking ? 0 : undefined">
      <p v-if="activity.omitted" class="process-omitted">另有 {{ activity.omitted }} 项较早的操作</p>
      <p v-if="activity.thinkingOmitted" class="process-omitted">另有 {{ activity.thinkingOmitted }} 段较早的思考</p>
      <template v-for="part of activity.parts" :key="part.kind + '-' + part.id">
        <article v-if="part.kind === 'comment'" class="web-commentary" :data-message-id="part.id">
          <ReplyText :text="part.text" hide-copy />
        </article>
        <p v-else-if="part.kind === 'thought'" class="process-thought">{{ part.text }}</p>
        <WebActivity v-else :turn-id="activity.turnId" :group="part" :embedded="finished || activity.hasThinking" />
      </template>
      <p v-if="thinking?.trim()" class="process-thought">{{ thinking }}</p>
    </div>
  </component>
</template>

<style scoped>
.web-process { min-width: 0; width: 100%; }
.process-summary { display: flex; align-items: center; gap: .44rem; width: 100%; min-height: 2rem;
  color: var(--muted); font-size: .85rem; line-height: 1.5; list-style: none; cursor: pointer; }
.process-summary::-webkit-details-marker { display: none; }
.process-label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.process-summary::after { content: ''; flex: 1; height: 1px; margin-left: .4rem; background: var(--line); }
.process-summary:hover, .process-summary:focus-visible { color: var(--ink); }
.process-duration { white-space: nowrap; font-variant-numeric: tabular-nums; }
.process-summary :deep(svg) { flex: none; width: .84rem; height: .84rem; transition: transform .15s ease; }
.turn-process[open] > .process-summary :deep(svg) { transform: rotate(90deg); }
.process-content { display: flex; min-width: 0; flex-direction: column; gap: .55rem; }
.web-commentary { min-width: 0; overflow-wrap: anywhere; }
.web-commentary + .web-commentary { margin-top: .25rem; }
.turn-process:is([data-finished], [data-thinking]) .process-content { margin: .6rem 0 1rem .2rem; padding-left: 1rem;
  border-left: 1px solid var(--line); font-size: .94rem; color: color-mix(in srgb, var(--ink) 78%, var(--muted)); }
.turn-process[data-thinking] .process-content { max-height: min(17rem, 35dvh); overflow: auto; overscroll-behavior: contain;
  scrollbar-width: thin; }
.process-thought { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.process-omitted { margin: 0; color: var(--muted); font-size: .84rem; }
@media (prefers-reduced-motion: reduce) { .process-summary :deep(svg) { transition: none; } }
</style>
