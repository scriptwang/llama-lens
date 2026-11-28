import { createRouter, createWebHistory } from 'vue-router'
import PortalView from './views/PortalView.vue'
import HostDetailView from './views/HostDetailView.vue'
import LoginView from './views/LoginView.vue'
import ClusterView from './views/ClusterView.vue'
import UserView from './views/UserView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'portal', component: PortalView },
    { path: '/gateway', name: 'gateway', component: ClusterView },
    { path: '/users', name: 'users', component: UserView, meta: { adminOnly: true } },
    { path: '/host/:id', name: 'host', component: HostDetailView, props: true },
    { path: '/login', name: 'login', component: LoginView }
  ]
})

// 会话=服务器 httpOnly cookie：首跳 /auth/me 验一次（store 缓存结果），之后走内存态。
// auth 关闭时 LoginView 会自动以 local 登录放行。
// 前端角色门只决定导航显隐；后端 perm.guard 是真正的闸（旧 /cluster 路由不保留）。
router.beforeEach(async (to) => {
  if (to.path === '/login') return
  const { useAuthStore } = await import('./stores/auth')
  const store = useAuthStore()
  if (store.session === false) return { path: '/login', query: { redirect: to.fullPath } }
  const okSession = await store.checkSession()
  if (!okSession) return { path: '/login', query: { redirect: to.fullPath } }
  if (to.meta.adminOnly && store.role !== 'admin') return { path: '/' }
  // 页面点门（与后端 guard 同矩阵）：目标页无权 → 落到第一个有权页；
  // 无任何页 → 放行 '/' 由页面自身展示空态（不再回跳 login，避免死循环）
  const need = to.name === 'portal' || to.name === 'host' ? 'host'
    : to.name === 'gateway' ? 'gateway' : null
  if (need && !store.canPage(need)) {
    if (store.canPage('host')) return { path: '/' }
    if (store.canPage('gateway')) return { path: '/gateway' }
    if (store.role === 'admin') return { path: '/users' }
  }
})

export default router
