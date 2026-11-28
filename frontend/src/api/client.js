import axios from 'axios'
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import router from '../router'

// 会话失效（cookie 过期/登出）：把 auth store 的会话态判死，防 guard 的缓存把它当活的
function markSessionDead() {
  import('../stores/auth').then(({ useAuthStore }) => {
    try { useAuthStore().session = false } catch { /* store 未就绪 */ }
  }).catch(() => {})
}

const http = axios.create({ baseURL: '/api', timeout: 120000, withCredentials: true })
// 鉴权走 httpOnly cookie（登录时后端下发）：JS 拿不到 token，URL 也不再带 token。

http.interceptors.response.use(
  (res) => {
    const body = res.data
    if (body && typeof body === 'object' && 'code' in body) {
      if (body.code === 0) return body.data
      if (body.code === 3001) {
        markSessionDead()
        router.push('/login')
      }
      // grouping：同文案错误合并为一条带计数，防连点/错误风暴时 toast 堆叠糊屏
      if (!res.config?.silent) ElMessage({ message: body.msg || '请求失败', type: 'error', grouping: true })
      return Promise.reject(new Error(body.msg))
    }
    return body
  },
  (err) => {
    const body = err.response?.data
    if (err.response?.status === 401 || body?.code === 3001) {
      markSessionDead()
      router.push('/login')
    }
    if (!err.config?.silent) ElMessage({ message: body?.msg || err.message || '网络错误', type: 'error', grouping: true })
    return Promise.reject(err)
  },
)

export default http
