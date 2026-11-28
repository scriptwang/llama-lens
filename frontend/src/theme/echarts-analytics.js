// 分析页专用 echarts 子集：sankey + heatmap + line + bar/graph（内容分析）。懒加载 chunk，不进首屏。
import * as echarts from 'echarts/core'
import { SankeyChart, HeatmapChart, LineChart, BarChart, GraphChart } from 'echarts/charts'
import {
  GridComponent,
  TooltipComponent,
  LegendComponent,
  VisualMapComponent,
  TitleComponent,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

echarts.use([
  SankeyChart, HeatmapChart, LineChart, BarChart, GraphChart,
  GridComponent, TooltipComponent, LegendComponent,
  VisualMapComponent, TitleComponent,
  CanvasRenderer,
])

export { echarts }
