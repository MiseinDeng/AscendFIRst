<template>
  <svg class="workbench-mark" viewBox="0 0 56 52" fill="none" stroke-linecap="round"
    stroke-linejoin="round" aria-hidden="true" focusable="false">
    <g stroke="currentColor" stroke-width="1.55">
      <path d="m5 34 23 13 23-13" />
      <path class="tile-core" d="m5 26 23 13 23-13" />
    </g>
    <g class="tile-top">
      <path d="m5 18 23-13 23 13-23 13Z" fill="var(--brand-red)" stroke="var(--brand-red)" />
      <path d="m12.7 13.7 23 13m-15.4-17 23 13m-30.6 0 23-13m-15.4 17 23-13"
        stroke="var(--paper)" stroke-width=".9" opacity=".78" />
    </g>
  </svg>
</template>

<style scoped>
.workbench-mark {
  display: block; width: 3.12rem; margin: 0 auto .92rem;
  color: var(--control); overflow: visible;
}
@media (prefers-reduced-motion: no-preference) {
  .tile-top, .tile-core { transition: translate .25s cubic-bezier(.2,.75,.24,1); }
  .workbench-mark:hover .tile-core { translate: 0 -2px; }
  .workbench-mark:hover .tile-top { translate: 0 -5px; }
}
@media (max-height: 640px) { .workbench-mark { width: 2.55rem; margin-bottom: .54rem; } }
@media (max-height: 475px) { .workbench-mark { display: none; } }
</style>
