import { createRouter, createWebHistory } from 'vue-router'

import Overview from '@/views/Overview.vue'
import WeighingView from '@/views/WeighingView.vue'
import WorkbenchView from '@/views/WorkbenchView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'overview', component: Overview },
    { path: '/weighing', name: 'weighing', component: WeighingView },
    { path: '/:moduleKey', name: 'module', component: WorkbenchView, props: true },
  ],
})

export default router
