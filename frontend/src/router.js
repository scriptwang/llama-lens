import { createRouter, createWebHistory } from 'vue-router'
import PortalView from './views/PortalView.vue'
import HostDetailView from './views/HostDetailView.vue'
import LoginView from './views/LoginView.vue'
import ClusterView from './views/ClusterView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'portal', component: PortalView },
    { path: '/cluster', name: 'cluster', component: ClusterView },
    { path: '/host/:id', name: 'host', component: HostDetailView, props: true },
    { path: '/login', name: 'login', component: LoginView }
  ]
})

// 会话=服务器 httpOnly cookie：首跳 /auth/me 验一次（store 缓存结果），之后走内存态。
// auth 关闭时 LoginView 会自动以 local 登录放行。
router.beforeEach(async (to) => {
  if (to.path === '/login') return
  const { useAuthStore } = await import('./stores/auth')
  const store = useAuthStore()
  if (store.session === false) return { path: '/login', query: { redirect: to.fullPath } }
  const okSession = await store.checkSession()
  if (!okSession) return { path: '/login', query: { redirect: to.fullPath } }
})

export default router
