import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import Components from 'unplugin-vue-components/vite'
// Element Plus 按组件子路径解析器：
// 官方 ElementPlusResolver 生成 `from: 'element-plus/es'` 全量入口，
// 库内部循环依赖使 rollup 摇树失效（实测 120/123 个组件全部进包）。
// 这里直接生成 per-component 子路径导入，只打包实际用到的组件。
// 注意：子路径必须带 /index.mjs（exports 映射 ./es/* -> ./es/*.mjs，目录形式无法解析）。
const EP_COMPONENT_DIR_ALIAS = {
  ElFormItem: 'form',
  ElOption: 'select',
  ElOptionGroup: 'select',
  ElRadioButton: 'radio',
  ElRadioGroup: 'radio',
  ElStep: 'steps',
  ElTableColumn: 'table',
  ElTabPane: 'tabs',
  ElDropdownMenu: 'dropdown',
  ElDropdownItem: 'dropdown',
}
function ElementPlusSubpathResolver() {
  return {
    type: 'component',
    resolve: (name) => {
      if (!name.startsWith('El')) return
      const dir =
        EP_COMPONENT_DIR_ALIAS[name] ||
        name.slice(2).replace(/([a-z0-9])([A-Z])/g, '$1-$2').toLowerCase()
      return { name, from: `element-plus/es/components/${dir}/index.mjs` }
    },
  }
}

export default defineConfig({
  plugins: [
    vue(),
    // Element Plus 组件按需引入（样式仍用全量 CSS，避免逐组件 style 导入的复杂度）
    Components({
      resolvers: [ElementPlusSubpathResolver()],
    }),
  ],
  server: {
    port: 5173,
    // 开发态局域网访问：放行 *.lan（vite 6+ 默认只允许 localhost 等受信 host）
    allowedHosts: ['.lan'],
    proxy: {
      // ws: true 必须带：终端 WebSocket 走 /api/hosts/{id}/terminal/ws（路径在 /api 下）。
      // 缺 ws:true 时 Vite 不转发 Upgrade 握手，开发模式下终端永远停在"正在连接…"
      //（实测 2026-11-08：同一请求 :8000 返回 101 Switching Protocols，:5173 超时无响应）。
      // 监控页的 /ws/hosts/... 是另一条已带 ws:true 的规则，所以只有终端坏掉。
      // target 写死 127.0.0.1：本机 hosts 里 localhost 同时解析 ::1 与 127.0.0.1，
      // uvicorn --host 0.0.0.0 只听 IPv4，写死免歧义（防御性；2026-11-20 的 5173 白屏
      // 根因实为 FilePanel TDZ 崩溃，与代理无关，勿再往 proxy 上找）。
      '/api': { target: 'http://127.0.0.1:8000', ws: true },
      '/ws': { target: 'ws://127.0.0.1:8000', ws: true },
      // 网关数据面是裸 /v1/*（前端同源 fetch，不经 api.js）：不在代理表里时
      // Vite 把 SPA index.html 当 200 吐回来 → 「Unexpected token '<' … not valid JSON」。
      // 实测 2026-11-27：:8000 正常 401/JSON，:5173 同请求拿回 text/html。
      '/v1': { target: 'http://127.0.0.1:8000', ws: true }
    }
  },
  build: {
    outDir: 'dist',
    chunkSizeWarningLimit: 1600,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes('node_modules')) return
          if (id.includes('monaco-editor')) return // 保持 Monaco 独立懒加载 chunk
          if (id.includes('element-plus')) return 'ep'
          // echarts 仅被 TrendChart/GaugeCard 动态 import：独立 chunk，随图表懒加载，不进首屏 vendor
          if (id.includes('echarts')) return 'echarts'
          return 'vendor'
        },
      },
    },
  }
})
