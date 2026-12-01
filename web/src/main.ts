import { createApp } from 'vue'
import { Modal } from 'ant-design-vue'
import App from './App.vue'
import { prefetchPages, router } from './router'
import './styles.css'
import { startBuildVersionWatch } from './lib/buildVersion'

// 模板里只有 <a-modal> 依赖全局注册;ConfigProvider/App 在 App.vue 内按需引入,message/modal 走 App.useApp()。
createApp(App).use(Modal).use(router).mount('#app')
void router.isReady().then(() => setTimeout(prefetchPages, 2000))

declare const __XUNJIA_BUILD_VERSION__: string
if (__XUNJIA_BUILD_VERSION__ !== 'development') startBuildVersionWatch(__XUNJIA_BUILD_VERSION__)
