import { createApp } from 'vue';
import App from './App.vue';
import '../styles/workbench.css';
import '../brand/Palette.css';
import '../styles/web.css';
import '../styles/reply.css';
import '../styles/chat-column.css';
import '../styles/workspace-layout.css';

document.documentElement.dataset.shell = 'web';

createApp(App).mount('#app');
