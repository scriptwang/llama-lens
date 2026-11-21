// treemap 专用懒注册（DuTreemap 动态 import）：不并入 echarts-dark，控 chunk 体积
import * as echarts from 'echarts/core'
import { TreemapChart } from 'echarts/charts'
import { TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

echarts.use([TreemapChart, TooltipComponent, CanvasRenderer])

export { echarts }
