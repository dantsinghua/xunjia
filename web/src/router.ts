import { createRouter, createWebHashHistory } from 'vue-router'

const pages = {
  quote: () => import('./pages/Quote.vue'),
  monitor: () => import('./pages/Monitor.vue'),
  chat: () => import('./pages/Chat.vue'),
  link: () => import('./pages/Link.vue'),
}
/** 首屏只加载当前页;其余页面空闲后预取,发布新版本替换旧分片后已打开的工作台仍能切页。 */
export function prefetchPages(): void {
  for (const load of Object.values(pages)) void load().catch(() => {})
}

export const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/', redirect: '/quote' },
    { path: '/quote', component: pages.quote, meta: { title: '意向询价' } },
    { path: '/monitor', component: pages.monitor, meta: { title: '机器人监控' } },
    { path: '/chat', component: pages.chat, meta: { title: '智能问答' } },
    { path: '/link', component: pages.link, meta: { title: '系统设置' } },
  ],
})
