<script setup lang="ts">
const paths={
gear:'M9 3l.7-1h4.6l.7 3 2 .9 2.4-1.2 2.2 3.8-2.2 1.9v3.2l2.2 1.9-2.2 3.8-2.4-1.2-2 .9-.7 3H9.7L9 19l-2-.9-2.4 1.2-2.2-3.8 2.2-1.9v-3.2L2.4 8.5l2.2-3.8L7 5.9l2-.9z M15.4 12a3.4 3.4 0 1 1-6.8 0 3.4 3.4 0 1 1 6.8 0',
list:'M9 6h12M9 12h12M9 18h12M3 6l1 1 2-2M3 12l1 1 2-2M3 18h2',
folder:'M3 19.5V6a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v1M3 19l2.6-8.3h16.6l-2.6 9H4z',
down:'m6 9 6 6 6-6',right:'m9 6 6 6-6 6',left:'m15 6-6 6 6 6',back:'M20 12H4m6-6-6 6 6 6',up:'M12 20V4m-7 7 7-7 7 7',add:'M5 12h14M12 5v14',close:'M6 6l12 12M18 6 6 18',ok:'m5 12 4.7 4.7L20 6.5',arrow:'M5 19 19 5M6 5h13v13',
box:'M3 7l9-5 9 5v10l-9 5-9-5z M3 7l9 5 9-5M12 12v10M8 4.5l9 5',redo:'M3 11a9 9 0 1 1 2 7 M3 5v6h6',find:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0m-2 5 6 6',doc:'M14 2H5v20h14V7z M14 2v6h5M8 12h8M8 16h6',shield:'m12 2 8 3v6q0 7-8 11-8-4-8-11V5z m-4 9 3 3 5-5',copy:'M9 8h12v13H9zM5 16H3V3h12v2',save:'M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4',pause:'M8 5v14m8-14v14',play:'M6 4v16l14-8z',chart:'M4 20V4M4 20h16M8 15l4-5 4 2 4-7',sun:'M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.4 1.4M19 19l-1.4-1.4M5 19l1.4-1.4M19 5l-1.4 1.4',chip:'M5 5h14v14H5zM9 9h6v6H9zM9 2v3M15 2v3M9 19v3m6-3v3M2 9h3m-3 6h3M19 9h3m-3 6h3',book:'M3 4q5-2 9 1 4-3 9-1v15q-5-2-9 1-4-3-9-1zM12 5v15',spark:'M11 4q0 8 8 8-8 0-8 8 0-8-8-8 8 0 8-8zM19 2v5M16.5 4.5h5'
};
defineProps<{ name: keyof typeof paths }>();
</script>

<template>
  <svg aria-hidden="true" class="web-icon" fill="none" stroke="currentColor" stroke-linecap="round"
    stroke-linejoin="round" stroke-width="1.7" viewBox="0 0 24 24"><path :d="paths[name]" /></svg>
</template>
