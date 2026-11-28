<template>
  <div class="cluster">
    <BrandBar :hosts="hosts" :connected="connected" :degraded="degraded" />

    <!-- 网关视角板块：总览 / 接入 / API Keys / 观测 / 归档（接入与归档仅管理员） -->
    <datalist id="model-dl">
      <option v-for="m in modelFilterOpts" :key="m" :value="m"></option>
    </datalist>
    <nav class="tabs">
      <button v-for="t in tabs" :key="t.key" :class="{ on: tab === t.key }" @click="tab = t.key">{{ t.label }}</button>
    </nav>

    <main class="body">
      <!-- ============ 总览 ============ -->
      <div v-if="tabPerms.overview" v-show="tab === 'overview'" class="tab-pane">
        <!-- 网关概览 -->
        <div class="stat-cards ov-cards">
          <div class="stat-card">
            <span class="sc-k">网关地址</span>
            <b class="sc-v mono sc-url">{{ status ? shortBase(status.base_url) : '—' }}</b>
            <span class="sc-foot" v-if="status"><button class="mini" @click="copy(status.base_url)">复制完整地址</button></span>
          </div>
          <div class="stat-card">
            <span class="sc-k">在线主机</span>
            <b class="sc-v">{{ status ? status.hosts_online : '—' }}<span class="sc-sub">/ {{ status ? status.hosts_total : '—' }}</span></b>
            <span class="sc-foot dim">参与网关路由</span>
          </div>
          <div class="stat-card">
            <span class="sc-k">兜底主机</span>
            <b class="sc-v sc-host">{{ status ? (status.default_host || '—') : '—' }}</b>
            <span class="sc-foot dim">无匹配时落此</span>
          </div>
          <div class="stat-card">
            <span class="sc-k">审计保留</span>
            <b class="sc-v">{{ status ? status.audit_days : '—' }}<span class="sc-sub"> 天</span></b>
            <span class="sc-foot dim">链路 {{ status ? status.trace_days : '—' }} 天</span>
          </div>
          <div class="stat-card" v-if="status && status.db_size_mb">
            <span class="sc-k">存储占用</span>
            <b class="sc-v">{{ status.db_size_mb }}<span class="sc-sub"> MB</span></b>
            <span class="sc-foot dim">gateway.db</span>
          </div>
        </div>

        <!-- 主机列表 -->
        <section class="glass card">
          <div class="card-head">
            <h2>主机</h2>
            <span class="dim hint-inline">{{ hosts.length }} 台 · 在线 {{ onlineHosts }} 台</span>
          </div>
          <div class="host-list">
            <div v-for="h in hosts" :key="h.id" class="hl-row">
              <span class="hl-name"><i class="dot" :class="h.gateway_excluded ? 'warn' : (h.online ? 'ok' : 'off')"></i>{{ h.name }}</span>
              <span class="badge" :class="hostBadge(h)">{{ hostStateText(h) }}</span>
              <code class="mono hl-model" :title="h.model_name || ''">{{ h.model_name || '未加载模型' }}</code>
              <span class="hl-speed">{{ h.gen_speed_tps ? h.gen_speed_tps.toFixed(1) + ' t/s' : '—' }}</span>
              <!-- 负载升级成微型量表：名+条+数三段对齐，多主机可横向扫读 -->
              <span class="hl-meters">
                <span class="hm" v-if="h.cpu_pct != null">
                  <label>CPU</label><span class="hm-bar"><i :style="{ width: Math.min(100, h.cpu_pct) + '%' }"></i></span><b class="mono">{{ Math.round(h.cpu_pct) }}%</b>
                </span>
                <span class="hm" v-if="h.mem_pct != null">
                  <label>内存</label><span class="hm-bar"><i :style="{ width: Math.min(100, h.mem_pct) + '%' }"></i></span><b class="mono">{{ Math.round(h.mem_pct) }}%</b>
                </span>
                <span class="hm" v-if="gpuPct(h) != null">
                  <label>GPU</label><span class="hm-bar"><i :style="{ width: Math.min(100, gpuPct(h)) + '%' }"></i></span><b class="mono">{{ Math.round(gpuPct(h)) }}%</b>
                </span>
              </span>
              <span class="hl-meta" v-if="h.gateway_excluded"><span class="warn">已排除出网关</span></span>
            </div>
            <div v-if="!hosts.length" class="hl-empty">暂无主机</div>
          </div>
        </section>

        <!-- 模型总览 + 路由策略（两列） -->
        <div class="ov-cols">
          <section class="glass card">
            <div class="card-head">
              <h2>模型总览</h2>
              <span class="dim hint-inline">按模型文件聚合</span>
            </div>
            <p v-if="!modelGroups.length" class="dim">当前无已加载模型</p>
            <div v-for="g in modelGroups" :key="g.model" class="model-group">
              <div class="mg-model">
                <span class="mg-icon">◆</span>
                <code class="mono mg-name">{{ g.model }}</code>
                <span class="mg-count">{{ g.hosts.length }} 台</span>
                <span class="mg-usage mono">{{ usageOf(g.model) }}</span>
              </div>
              <div class="mg-hosts">
                <span v-for="h in g.hosts" :key="h.id" class="chip" :class="{ off: !h.online && !h.gateway_excluded, warn: h.gateway_excluded }">
                  <i class="dot" :class="h.gateway_excluded ? 'warn' : (h.online ? 'ok' : 'off')"></i>
                  {{ h.name }}
                  <em v-if="h.gateway_excluded">已排除</em>
                </span>
              </div>
            </div>
          </section>

          <section class="glass card">
            <div class="card-head">
              <h2>路由策略</h2>
              <button v-if="auth.isAdmin" class="mini" @click="tab = 'access'">去调整</button>
            </div>
            <div class="strat-list">
              <div class="strat-item" :class="{ on: status && status.strategy.affinity }">
                <span class="strat-dot"></span>
                <div class="strat-txt"><b>档1 模型亲和</b><span class="dim">按模型找承载主机</span></div>
                <span class="strat-state">{{ status && status.strategy.affinity ? '开' : '关' }}</span>
              </div>
              <div class="strat-item" :class="{ on: status && status.strategy.same_model_lb }">
                <span class="strat-dot"></span>
                <div class="strat-txt"><b>档2 同模型 LB</b><span class="dim">同模型多机按速度分流</span></div>
                <span class="strat-state">{{ status && status.strategy.same_model_lb ? '开' : '关' }}</span>
              </div>
              <div class="strat-item" :class="{ on: status && status.strategy.cross_model_fallback }">
                <span class="strat-dot"></span>
                <div class="strat-txt"><b>档3 跨模型降级</b><span class="dim">不可用时按规则降级</span></div>
                <span class="strat-state">{{ status && status.strategy.cross_model_fallback ? '开' : '关' }}</span>
              </div>
            </div>
          </section>
        </div>
      </div>

      <!-- ============ 接入 ============ -->
      <div v-if="tabPerms.access" v-show="tab === 'access'" class="tab-pane">
        <AccessTab :hosts="hosts" :status="status" :keys="keys"
          @refresh="load" @goto-keys="tab = 'keys'" />
      </div>

      <!-- ============ 测试 ============ -->
      <div v-if="tabPerms.test" v-show="tab === 'test'" class="tab-pane">
        <GatewayTestTab :keys="keys" @trace="openTraceById" />
      </div>

      <!-- ============ API Keys ============ -->
      <div v-if="tabPerms.keys" v-show="tab === 'keys'" class="tab-pane">
        <div class="stat-cards">
          <div class="stat-card">
            <span class="sc-k">Key 总数</span>
            <b class="sc-v">{{ keys.length }}</b>
            <span class="sc-foot dim">启用 {{ enabledKeys }} 个</span>
          </div>
          <div class="stat-card">
            <span class="sc-k">累计 Tokens</span>
            <b class="sc-v">{{ fmtNum(totalTokens) }}</b>
            <span class="sc-foot dim">全部 Key 合计</span>
          </div>
          <div class="stat-card">
            <span class="sc-k">累计费用</span>
            <b class="sc-v">{{ totalCost > 0 ? '¥' + totalCost.toFixed(4) : '—' }}</b>
            <span class="sc-foot dim">按模型单价计费</span>
          </div>
        </div>
        <section class="glass card">
          <div class="card-head">
            <h2>API Keys</h2>
            <button class="btn" @click="openCreate">+ 新建</button>
          </div>
          <table class="keys">
            <thead>
              <tr><th>名称</th><th>Key</th><th>额度(tokens)</th><th>已用</th><th>剩余</th><th>费用(已用/额度)</th><th>允许模型</th><th>有效期</th><th>状态</th><th></th></tr>
            </thead>
            <tbody>
              <tr v-for="k in keys" :key="k.id" class="clickable" @click="openKeyDetail(k)">
                <td>{{ k.name || '—' }}</td>
                <td><code class="mono">{{ mask(k.key) }}</code>
                  <button class="mini" @click.stop="copy(k.key)">复制</button></td>
                <td>{{ k.quota_tokens > 0 ? fmtNum(k.quota_tokens) : '不限' }}</td>
                <td>{{ fmtNum(k.used_tokens) }}</td>
                <td>{{ k.quota_tokens > 0 ? fmtNum(Math.max(0, k.quota_tokens - k.used_tokens)) : '—' }}</td>
                <td>{{ fmtCost(k.used_cost) }} / {{ k.quota_cost > 0 ? '¥' + k.quota_cost : '不限' }}</td>
                <td class="dim">{{ k.allowed_models || '不限' }}</td>
                <td class="dim">{{ k.expires_at ? k.expires_at.slice(0, 10) : '永久' }}</td>
                <td><span :class="k.enabled ? 'ok' : 'off'">{{ k.enabled ? '启用' : '禁用' }}</span></td>
                <td class="ops" @click.stop>
                  <button class="mini" @click="openEdit(k)">编辑</button>
                  <button class="mini" @click="toggle(k)">{{ k.enabled ? '禁用' : '启用' }}</button>
                  <button class="mini danger" @click="remove(k)">删除</button>
                </td>
              </tr>
              <tr v-if="!keys.length"><td colspan="10" class="empty">暂无 API key，点「新建」创建</td></tr>
            </tbody>
          </table>
          <p class="dim hint">点击行查看该 key 的用量趋势与最近请求</p>
        </section>
      </div>

      <!-- ============ 观测 ============ -->
      <div v-if="tabPerms.observe" v-show="tab === 'observe'" class="tab-pane">
        <!-- 时间带：与功耗页同款（页级 sticky，滚动时钉在 Tab 条下）。
             成本统计与请求审计共用这一条时间口径——审计卡内不再有独立时间筛选 -->
        <div class="time-bar">
          <span class="tb-label">时间范围</span>
          <span class="win-switch mono">
            <button v-for="p in SS_PRESETS" :key="p.k" :class="{ on: statWin === p.k && !statCustom }"
                    @click="pickStatWin(p.k)">{{ p.label }}</button>
            <button :class="{ on: !!statCustom }" @click="toggleStatCustom">自定义</button>
          </span>
          <el-date-picker v-if="statCustom" v-model="statCustom" type="datetimerange" size="small"
                          range-separator="~" start-placeholder="开始时间" end-placeholder="结束时间"
                          :shortcuts="sShortcuts" @change="loadStats" />
          <span class="dim mono tb-range">{{ statRangeText }}</span>
        </div>
        <section class="glass card">
          <div class="card-head">
            <h2>成本统计（在线库）</h2>
          </div>
          <div class="stat-cards">
            <div class="stat-card"><span class="sc-k">请求</span><b class="sc-v">{{ fmtNum(statSummary.requests) }}</b></div>
            <div class="stat-card"><span class="sc-k">Tokens</span><b class="sc-v">{{ fmtNum(statSummary.tokens) }}</b></div>
            <div class="stat-card"><span class="sc-k">费用</span><b class="sc-v">{{ statSummary.cost > 0 ? '¥' + statSummary.cost.toFixed(4) : '—' }}</b></div>
            <div class="stat-card"><span class="sc-k">降级</span><b class="sc-v" :class="statSummary.degraded ? 'warn' : ''">{{ statSummary.degraded }}</b></div>
            <div class="stat-card"><span class="sc-k">错误</span><b class="sc-v" :class="statSummary.errors ? 'err' : ''">{{ statSummary.errors }}</b></div>
          </div>
          <div ref="obsEc" class="obs-ec"></div>
          <div class="stat-cols">
            <div>
              <p class="ex-title">按 Key</p>
              <table class="keys mini-tbl">
                <thead><tr><th>Key</th><th>请求</th><th>Tokens</th><th>费用</th><th>降级</th><th>错误</th></tr></thead>
                <tbody>
                  <tr v-for="s in statsByKey" :key="s.group">
                    <td>{{ s.name }}</td><td>{{ s.requests }}</td><td>{{ fmtNum(s.tokens) }}</td>
                    <td>{{ s.cost > 0 ? '¥' + s.cost.toFixed(4) : '—' }}</td><td>{{ s.degraded }}</td><td>{{ s.errors }}</td>
                  </tr>
                  <tr v-if="!statsByKey.length"><td colspan="6" class="empty">暂无数据</td></tr>
                </tbody>
              </table>
            </div>
            <div>
              <p class="ex-title">按模型</p>
              <table class="keys mini-tbl">
                <thead><tr><th>模型</th><th>请求</th><th>Tokens</th><th>费用</th><th>降级</th><th>错误</th></tr></thead>
                <tbody>
                  <tr v-for="s in statsByModel" :key="s.group">
                    <td><code class="mono">{{ s.group || '—' }}</code></td><td>{{ s.requests }}</td><td>{{ fmtNum(s.tokens) }}</td>
                    <td>{{ s.cost > 0 ? '¥' + s.cost.toFixed(4) : '—' }}</td><td>{{ s.degraded }}</td><td>{{ s.errors }}</td>
                  </tr>
                  <tr v-if="!statsByModel.length"><td colspan="6" class="empty">暂无数据</td></tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>

        <section class="glass card">
          <div class="card-head">
            <h2>链路拓扑</h2>
            <span class="dim">客户端 → 网关 → 上游 · 窗口内聚合 · 点节点联动下方审计</span>
          </div>
          <TopoGraph :data="topo" :active="topoActive" @pick="topoPick" />
        </section>

        <section ref="auditSec" class="glass card">
          <div class="card-head">
            <h2>请求审计</h2>
            <div class="filters">
              <select v-model="f.key" class="sel" @change="reqFilterChanged()">
                <option value="">全部 Key</option>
                <option v-for="k in keys" :key="k.id" :value="k.id">{{ k.name || k.id }}</option>
              </select>
              <select v-model="f.host" class="sel" @change="reqFilterChanged()">
                <option value="">全部主机</option>
                <option v-for="h in hosts" :key="h.id" :value="h.id">{{ h.name }}</option>
              </select>
              <select v-model="f.degraded" class="sel" @change="reqFilterChanged()">
                <option value="">降级:全部</option>
                <option value="1">仅降级</option>
                <option value="0">仅正常</option>
              </select>
              <select v-model="f.status" class="sel" @change="reqFilterChanged()">
                <option value="">状态:全部</option>
                <option value="200">2xx</option>
                <option value="401">401</option>
                <option value="429">429</option>
                <option value="500">5xx</option>
              </select>
              <input v-model="f.model" class="sel" list="model-dl" placeholder="模型" @change="reqFilterChanged()" />
              <input v-model="f.ip" class="sel ip-in" placeholder="客户端 IP" @change="reqFilterChanged()" />
              <button class="mini" @click="loadRequests()">刷新</button>
            </div>
          </div>
          <table class="keys reqs">
            <thead>
              <tr><th>时间</th><th>Key</th><th>模型</th><th>目标</th><th>状态</th><th>Tokens</th><th>费用</th><th>TTFT</th><th>总耗时</th><th>重试</th><th>降级</th><th></th></tr>
            </thead>
            <tbody>
              <tr v-for="r in requests" :key="r.id" class="clickable" @click="openTrace(r)">
                <td class="nowrap">{{ fmtTs(r.ts) }}</td>
                <td>{{ keyName(r.api_key_id) }}</td>
                <td><code class="mono">{{ r.req_model }}</code></td>
                <td>{{ r.target_host || '—' }}</td>
                <td :class="r.status >= 200 && r.status < 300 ? 'ok' : 'err'">{{ r.status || '—' }}</td>
                <td>{{ r.prompt_tokens + r.completion_tokens }}</td>
                <td>{{ r.cost > 0 ? '¥' + r.cost.toFixed(4) : '—' }}</td>
                <td>{{ r.ttft_ms != null ? r.ttft_ms.toFixed(0) + 'ms' : '—' }}</td>
                <td>{{ r.total_ms != null ? r.total_ms.toFixed(0) + 'ms' : '—' }}</td>
                <td>{{ r.retries || 0 }}</td>
                <td>{{ r.degraded ? '是' : '' }}</td>
                <td class="ops"><button class="mini" @click.stop="openTrace(r)">详情</button></td>
              </tr>
              <tr v-if="!requests.length"><td colspan="12" class="empty">暂无请求记录</td></tr>
            </tbody>
          </table>
          <div v-if="reqTotal" class="pager-row">
            <el-pagination v-model:current-page="reqPage" v-model:page-size="reqSize"
                           :page-sizes="[10, 20, 50, 100, 200, 500]" layout="total, sizes, prev, pager, next, jumper"
                           :total="reqTotal" size="small" background
                           @current-change="loadRequests()" @size-change="reqSizeChanged()" />
          </div>
          <p class="dim hint">所有经网关的请求（含 Codex 等 API 调用）都会记录在此；点行或「详情」打开抽屉：链路透视 + 全量报文。
            <template v-if="status && status.audit_days === 0">审计与报文<b>永久保留</b>（不截断）；更早的数据在「归档」页按档查询。</template>
            <template v-else>审计数据保留 {{ status ? status.audit_days : '—' }} 天（更早的已自动清理）</template></p>
        </section>
      </div>

      <!-- ============ 归档 ============ -->
      <div v-if="tabPerms.archive && tab === 'archive'">
        <section class="panel">
          <div class="p-head">
            <h2>换库归档</h2>
            <div class="p-tools">
              <span class="dim">阈值</span>
              <input v-model.number="ap.threshold_mb" class="sel num" type="number" min="16" max="4096" />
              <span class="dim">MB · 在线库 {{ status ? status.db_size_mb : '—' }} MB</span>
              <span v-if="status && status.queue_dropped" class="warn-text dim">旁路丢弃 {{ status.queue_dropped }} 条</span>
              <button class="mini" @click="saveArchiveParams">保存</button>
              <button class="mini" :disabled="rolling" @click="rolloverNow">{{ rolling ? '归档中…' : '立即归档' }}</button>
            </div>
          </div>
          <p class="dim hint">在线库达阈值整库换出为归档文件（SQLite，报文完整不截断、只读查询）；换库瞬间秒级，不影响在线业务。</p>
          <div class="filters" style="margin-bottom:8px">
            <span class="dim">归档时间</span>
            <input type="datetime-local" v-model="alStart" class="sel" @change="alFilterChanged()" />
            <span class="dim">—</span>
            <input type="datetime-local" v-model="alEnd" class="sel" @change="alFilterChanged()" />
            <button class="mini" @click="alClearTime()">清除</button>
            <span class="dim">（按档内报文时间范围与窗口是否重叠筛选）</span>
          </div>
          <table class="keys">
            <thead>
              <tr><th>归档</th><th>报文时间范围</th><th>请求</th><th>链路</th><th>大小</th><th>校验(sha256)</th><th>状态</th><th></th></tr>
            </thead>
            <tbody>
              <tr v-for="a in archives" :key="a.id" class="clickable" @click="pickArchive(a)">
                <td><code class="mono">{{ a.id }}</code></td>
                <td class="nowrap">{{ a.t_min ? fmtTs(a.t_min) + ' ~ ' + fmtTs(a.t_max) : '—' }}</td>
                <td>{{ a.n_requests }}</td>
                <td>{{ a.n_spans }}</td>
                <td>{{ (a.size_bytes / 1048576).toFixed(1) }} MB</td>
                <td class="mono dim">{{ a.sha256 ? a.sha256.slice(0, 12) : '—' }}</td>
                <td><span v-if="a.file_exists" class="ok">完好</span><span v-else class="err-text">文件缺失</span></td>
                <td class="ops"><button class="mini" @click.stop="delArchive(a)">删除</button></td>
              </tr>
              <tr v-if="!archives.length"><td colspan="8" class="empty">暂无归档（在线库未达阈值，或所选时间内无归档）</td></tr>
            </tbody>
          </table>
          <div v-if="alTotal" class="pager-row">
            <el-pagination v-model:current-page="alPage" v-model:page-size="alSize"
                           :page-sizes="[10, 20, 50, 100, 200, 500]" layout="total, sizes, prev, pager, next, jumper"
                           :total="alTotal" size="small" background
                           @current-change="loadArchives()" @size-change="alSizeChanged()" />
          </div>
        </section>

        <section v-if="picked" class="panel">
          <div class="p-head">
            <h2>归档查询 · <code class="mono">{{ picked.id }}</code></h2>
            <div class="p-tools">
              <select v-model="af.key" class="sel" @change="arFilterChanged()">
                <option value="">全部 Key</option>
                <option v-for="k in keys" :key="k.id" :value="k.id">{{ k.name || k.id }}</option>
              </select>
              <select v-model="af.status" class="sel" @change="arFilterChanged()">
                <option value="">状态:全部</option>
                <option value="200">2xx</option>
                <option value="429">429</option>
                <option value="500">5xx</option>
              </select>
              <input v-model="af.model" class="sel" list="model-dl" placeholder="模型" @change="arFilterChanged()" />
              <input type="datetime-local" v-model="af.start" class="sel" @change="arFilterChanged()" />
              <span class="dim">—</span>
              <input type="datetime-local" v-model="af.end" class="sel" @change="arFilterChanged()" />
            </div>
          </div>
          <table class="keys reqs">
            <thead>
              <tr><th>时间</th><th>Key</th><th>模型</th><th>目标</th><th>状态</th><th>Tokens</th><th>费用</th><th>TTFT</th><th>总耗时</th><th></th></tr>
            </thead>
            <tbody>
              <tr v-for="r in arRows" :key="r.id" class="clickable" @click="openArchiveTrace(r)">
                <td class="nowrap">{{ fmtTs(r.ts) }}</td>
                <td>{{ keyName(r.api_key_id) }}</td>
                <td><code class="mono">{{ r.req_model }}</code></td>
                <td>{{ r.target_host || '—' }}</td>
                <td :class="r.status >= 200 && r.status < 300 ? 'ok' : 'err'">{{ r.status || '—' }}</td>
                <td>{{ r.prompt_tokens + r.completion_tokens }}</td>
                <td>{{ r.cost > 0 ? '¥' + r.cost.toFixed(4) : '—' }}</td>
                <td>{{ r.ttft_ms != null ? r.ttft_ms.toFixed(0) + 'ms' : '—' }}</td>
                <td>{{ r.total_ms != null ? r.total_ms.toFixed(0) + 'ms' : '—' }}</td>
                <td class="ops"><button class="mini" @click.stop="openArchiveTrace(r)">详情</button></td>
              </tr>
              <tr v-if="!arRows.length"><td colspan="10" class="empty">该档内暂无符合条件的请求</td></tr>
            </tbody>
          </table>
          <div v-if="arTotal" class="pager-row">
            <el-pagination v-model:current-page="arPage" v-model:page-size="arSize"
                           :page-sizes="[10, 20, 50, 100, 200, 500]" layout="total, sizes, prev, pager, next, jumper"
                           :total="arTotal" size="small" background
                           @current-change="loadArchiveReqs()" @size-change="arSizeChanged()" />
          </div>
        </section>
      </div>

      <!-- ============ 分析 ============ -->
      <div v-if="tabPerms.analytics && tab === 'analytics'">
        <AnalyticsTab />
      </div>
    </main>

    <!-- 新建 / 编辑 Key 对话框 -->
    <el-dialog v-model="showKeyDialog" :title="editing ? '编辑 API Key' : '新建 API Key'" width="460px">
      <el-form label-width="110px">
        <el-form-item label="名称"><el-input v-model="form.name" placeholder="必填，如 Codex-ai" maxlength="64" /></el-form-item>
        <el-form-item label="额度(tokens)"><el-input-number v-model="form.quota_tokens" :min="0" /></el-form-item>
        <el-form-item label="费用额度(元)"><el-input-number v-model="form.quota_cost" :min="0" :precision="2" /></el-form-item>
        <el-form-item label="允许模型">
        <el-select v-model="form.allowed_models_arr" multiple filterable allow-create default-first-option
          placeholder="留空=不限；勾选在用模型，或输入通配后回车" style="width: 100%">
          <el-option v-for="m in modelOpts" :key="m" :value="m" :label="m" />
        </el-select>
      </el-form-item>
        <el-form-item label="有效期"><el-date-picker v-model="form.expires_at" type="date" value-format="YYYY-MM-DD"
          placeholder="空 = 永久" clearable style="width: 100%" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="showKeyDialog = false">取消</el-button>
        <el-button type="primary" :disabled="!form.name.trim() || keySaving" @click="saveKey">{{ keySaving ? '提交中…' : (editing ? '保存' : '创建') }}</el-button>
      </template>
    </el-dialog>

    <!-- Key 详情抽屉 -->
    <el-drawer v-model="showKeyDetail" :title="keyDetail ? ('Key 详情：' + (keyDetail.name || keyDetail.id)) : 'Key 详情'" size="560px">
      <div v-if="keyDetail" class="kd">
        <div class="stat-cards">
          <div class="stat-card"><span class="sc-k">已用 Tokens</span><b class="sc-v">{{ fmtNum(keyDetail.used_tokens) }}</b></div>
          <div class="stat-card"><span class="sc-k">额度</span><b class="sc-v">{{ keyDetail.quota_tokens > 0 ? fmtNum(keyDetail.quota_tokens) : '不限' }}</b></div>
          <div class="stat-card"><span class="sc-k">已用费用</span><b class="sc-v">{{ fmtCost(keyDetail.used_cost) }}</b></div>
          <div class="stat-card"><span class="sc-k">费用额度</span><b class="sc-v">{{ keyDetail.quota_cost > 0 ? '¥' + keyDetail.quota_cost : '不限' }}</b></div>
        </div>
        <div class="kd-sec">
          <p class="ex-title">近 {{ keyTrendDays }} 天用量（按天）</p>
          <div v-if="keyTrend.length" class="trend">
            <div v-for="d in keyTrend" :key="d.day" class="trend-row">
              <span class="trend-day">{{ d.day.slice(5) }}</span>
              <div class="trend-track"><i :style="{ width: trendWidth(d.tokens) }"></i></div>
              <span class="trend-val">{{ fmtNum(d.tokens) }} tok · {{ d.requests }} 次</span>
            </div>
          </div>
          <p v-else class="dim">近 {{ keyTrendDays }} 天无请求</p>
        </div>
        <div class="kd-sec">
          <p class="ex-title">最近请求</p>
          <table class="keys mini-tbl">
            <thead><tr><th>时间</th><th>模型</th><th>目标</th><th>状态</th><th>Tokens</th><th>降级</th><th></th></tr></thead>
            <tbody>
              <tr v-for="r in keyReqs" :key="r.id" class="clickable" @click="openTrace(r)">
                <td class="nowrap">{{ fmtTs(r.ts) }}</td>
                <td><code class="mono">{{ r.req_model }}</code></td>
                <td>{{ r.target_host || '—' }}</td>
                <td :class="r.status >= 200 && r.status < 300 ? 'ok' : 'err'">{{ r.status || '—' }}</td>
                <td>{{ r.prompt_tokens + r.completion_tokens }}</td>
                <td>{{ r.degraded ? '是' : '' }}</td>
                <td class="ops"><button class="mini" @click.stop="openTrace(r)">链路</button></td>
              </tr>
              <tr v-if="!keyReqs.length"><td colspan="7" class="empty">暂无请求</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </el-drawer>

    <!-- 请求链路抽屉（旁路观测：内容详情 + span 瀑布） -->
    <el-drawer v-model="showTrace" title="请求链路" size="680px">
      <div v-if="traceReq" class="trace">
        <p class="row">请求 <code class="mono">{{ traceReq.id }}</code>
          <span v-if="traceReq.ts" class="dim">· {{ fmtTs(traceReq.ts) }}</span></p>
        <p class="row">模型 <code class="mono">{{ traceReq.req_model || '—' }}</code> → 目标 {{ traceReq.target_host || '—' }}（实际 {{ traceReq.served_by || '—' }}）</p>
        <p class="row">状态 <b :class="traceReq.status >= 200 && traceReq.status < 300 ? 'ok' : 'err'">{{ traceReq.status || '—' }}</b>
          · Tokens {{ (traceReq.prompt_tokens || 0) + (traceReq.completion_tokens || 0) }}（{{ traceReq.prompt_tokens || 0 }} + {{ traceReq.completion_tokens || 0 }}）
          · 费用 {{ fmtCost(traceReq.cost) }}</p>
        <p class="row dim">路径 {{ traceReq.path || '—' }} · Key {{ keyName(traceReq.api_key_id) }}
          · 首字 {{ traceReq.ttft_ms != null ? Math.round(traceReq.ttft_ms) + ' ms' : '—' }}
          · 总耗时 {{ traceReq.total_ms != null ? (traceReq.total_ms / 1000).toFixed(2) + ' s' : '—' }}
          · 重试 {{ traceReq.retries || 0 }}</p>
        <p v-if="traceReq.degraded" class="row warn-text">降级：{{ traceReq.served_by }}（served_by 标注）</p>
        <p v-if="traceReq.error" class="row err-text">错误：{{ traceReq.error }}</p>

        <!-- 内容详情（请求/响应预览，网关旁路捕获） -->
        <div v-if="traceReq.req_preview || traceReq.resp_preview" class="td-sec">
          <p class="ex-title">内容详情</p>
          <div v-if="traceReq.req_preview" class="td-block">
            <span class="td-k">请求<button class="mini" @click="copy(traceReq.req_preview)">复制</button></span>
            <PayloadView :raw="traceReq.req_preview" />
          </div>
          <div v-if="traceReq.resp_preview" class="td-block">
            <span class="td-k">响应<button class="mini" @click="copy(traceReq.resp_preview)">复制</button></span>
            <PayloadView :raw="traceReq.resp_preview" />
          </div>
        </div>

        <!-- span 瀑布 + 拓扑（与审计联动区同一组件） -->
        <div class="wf">
          <p class="ex-title">链路透视</p>
          <TracePanel :req="traceReq" :spans="traceSpans" />
        </div>
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { themeState } from '../theme'
import { ElMessage, ElMessageBox } from 'element-plus'
import BrandBar from '../components/BrandBar.vue'
import GatewayTestTab from '../components/GatewayTestTab.vue'
import AccessTab from '../components/AccessTab.vue'
import TopoGraph from '../components/TopoGraph.vue'
import AnalyticsTab from '../components/AnalyticsTab.vue'
import { usePortalStream } from '../stream'
import { api } from '../api'
import { fmtNum } from '../utils'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()

const allTabs = [
  { key: 'overview', label: '总览' },
  { key: 'access', label: '接入' },
  { key: 'test', label: '测试' },
  { key: 'keys', label: 'API Keys' },
  { key: 'observe', label: '观测' },
  { key: 'archive', label: '归档' },
  { key: 'analytics', label: '分析' },
]
// 子页签 = 二级页面点（gateway/<key>）：授了哪个点才显示并挂载哪个 pane——
// 未授权的 pane 不 mount（v-if），避免 403 弹窗风暴；后端 guard 是同一矩阵的墙。
const tabPerms = computed(() => Object.fromEntries(allTabs.map((t) => [t.key, auth.canPage('gateway/' + t.key)])))
const tabs = computed(() => allTabs.filter((t) => tabPerms.value[t.key]))
const tab = ref('overview')
// 刷新保持所选页签（会话级；无权限的存档值由 onMounted 兜底回退）
{ const saved = sessionStorage.getItem('gw-tab')
  if (saved) tab.value = saved }

const { hosts, connected, degraded } = usePortalStream()
const status = ref(null)
const keys = ref([])
const showKeyDialog = ref(false)
const editing = ref(null)
const form = reactive({ name: '', quota_tokens: 0, quota_cost: 0, allowed_models_arr: [], expires_at: '' })
// 模型下拉数据源：现有主机在跑的模型（去重）；allow-create 保留通配能力
const modelOpts = computed(() => [...new Set(hosts.value.map((h) => h.model_name).filter(Boolean))])
// 筛选用候选：在用模型 ∪ 当前已加载报文里出现过的模型（观测/归档 datalist 共用）
const modelFilterOpts = computed(() => [...new Set([
  ...modelOpts.value,
  ...requests.value.map((r) => r.req_model),
  ...arRows.value.map((r) => r.req_model),
].filter(Boolean))])

// 近 N 天用量按逻辑模型名挂到模型行（观测 stats 的 req_model 与聚合名宽松匹配）
function usageOf(name) {
  const norm = (x) => (x || '').toLowerCase().replace(/[\s/]/g, '')
  const n = norm(name)
  const s = statsByModel.value.find((r) => {
    const g = norm(r.group)
    return g === n || (n && g && (g.includes(n) || n.includes(g)))
  })
  if (!s) return '区间内无调用'
  return s.requests + ' 请求 · ' + fmtNum(s.tokens) + ' tok · ' + (s.cost > 0 ? '¥' + s.cost.toFixed(2) : '不计费')
}
// 模型总览：按模型聚合主机
const modelGroups = computed(() => {
  const map = new Map()
  for (const h of hosts.value) {
    if (!h.model_name) continue
    if (!map.has(h.model_name)) map.set(h.model_name, [])
    map.get(h.model_name).push(h)
  }
  return Array.from(map.entries()).map(([model, hs]) => ({ model, hosts: hs }))
})

function hostStateText(h) {
  if (h.gateway_excluded) return '已排除'
  return h.online ? '服务中' : '已摘除'
}
function hostBadge(h) {
  if (h.gateway_excluded) return 'warn'
  return h.online ? 'ok' : 'dim'
}
function shortBase(url) {
  return (url || '').replace(/^https?:\/\//, '')
}
const onlineHosts = computed(() => hosts.value.filter((h) => h.online).length)
function gpuPct(h) {
  const g = (h.gpus || []).map((x) => x.util_pct).filter((v) => v != null)
  return g.length ? Math.round(g.reduce((a, b) => a + b, 0) / g.length) : null
}
// Key 汇总
const enabledKeys = computed(() => keys.value.filter((k) => k.enabled).length)
const totalTokens = computed(() => keys.value.reduce((s, k) => s + (k.used_tokens || 0), 0))
const totalCost = computed(() => keys.value.reduce((s, k) => s + (k.used_cost || 0), 0))

// ---- 观测：成本统计 ----
const SS_PRESETS = [
  { k: 'today', label: '今日' },
  { k: 'yday', label: '昨日' },
  { k: 'd1', label: '24h', s: 86400 },
  { k: 'd7', label: '7d', s: 604800 },
  { k: 'd30', label: '30d', s: 2592000 },
]
const statWin = ref('d30')
const statCustom = ref(null)          // [startMs,endMs]：非空 = 自定义区间
function statSecs() {                 // [start,end] epoch 秒
  const now = Date.now()
  if (statCustom.value && statCustom.value[0] && statCustom.value[1]) {
    return [Math.floor(statCustom.value[0] / 1000), Math.floor(statCustom.value[1] / 1000)]
  }
  if (statWin.value === 'today') {
    const d = new Date(); d.setHours(0, 0, 0, 0)
    return [Math.floor(d.getTime() / 1000), Math.floor(now / 1000)]
  }
  if (statWin.value === 'yday') {
    const e = new Date(); e.setHours(0, 0, 0, 0)
    const st = new Date(e); st.setDate(st.getDate() - 1)
    return [Math.floor(st.getTime() / 1000), Math.floor(e.getTime() / 1000)]
  }
  const pr = SS_PRESETS.find((x) => x.k === statWin.value) || SS_PRESETS[4]
  return [Math.floor(now / 1000) - pr.s, Math.floor(now / 1000)]
}
function pickStatWin(k) { statCustom.value = null; statWin.value = k; loadStats() }
function toggleStatCustom() {
  if (statCustom.value) { statCustom.value = null; statWin.value = 'd30'; loadStats() }
  else {
    const now = Date.now()
    statCustom.value = [now - 7 * 86400000, now]
    statWin.value = ''
    loadStats()
  }
}
function fmtStatSec(ts) {
  const d = new Date(ts * 1000)
  const p = (n) => String(n).padStart(2, '0')
  return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes())
}
const statRangeText = computed(() => {
  const [st, en] = statSecs()
  const span = en - st
  const u = span >= 86400 ? (span / 86400).toFixed(1) + 'd' : Math.max(1, Math.round(span / 3600)) + 'h'
  return fmtStatSec(st) + ' ~ ' + fmtStatSec(en) + ' · ' + u
})
const sShortcuts = [
  { text: '最近24小时', value: () => { const e = new Date(); return [new Date(e - 86400000), e] } },
  { text: '今日', value: () => { const d = new Date(); d.setHours(0, 0, 0, 0); return [d, new Date()] } },
  { text: '昨日', value: () => { const e = new Date(); e.setHours(0, 0, 0, 0); const st = new Date(e); st.setDate(st.getDate() - 1); return [st, e] } },
  { text: '最近7天', value: () => { const e = new Date(); return [new Date(e - 7 * 86400000), e] } },
  { text: '最近30天', value: () => { const e = new Date(); return [new Date(e - 30 * 86400000), e] } },
  { text: '本月', value: () => { const d = new Date(); return [new Date(d.getFullYear(), d.getMonth(), 1), new Date()] } },
]
const statsByKey = ref([])
const statsByModel = ref([])
const statsByDay = ref([])
const obsEc = ref(null)
let obsEd = null
let obsChart = null
const statSummary = reactive({ requests: 0, tokens: 0, cost: 0, degraded: 0, errors: 0 })
let statsLoaded = false
async function loadStats() {
  const [start, end] = statSecs()
  // 时间带是全页唯一时间入口：统计一刷，审计（若已加载过）同步跟刷
  if (reqLoaded) loadRequests()
  try {
    const [byKey, byModel, byDay, topoD] = await Promise.all([
      api.gatewayStats({ group_by: 'key', start, end }),
      api.gatewayStats({ group_by: 'model', start, end }),
      api.gatewayStats({ group_by: 'day', start, end }),
      api.gatewayTopology({ start, end }),
    ])
    topo.value = topoD || {}
    statsByKey.value = byKey.stats || []
    statsByModel.value = byModel.stats || []
    statsByDay.value = byDay.stats || []
    await nextTick(renderObs)
    Object.assign(statSummary, { requests: 0, tokens: 0, cost: 0, degraded: 0, errors: 0 })
    for (const s of statsByKey.value) {
      statSummary.requests += s.requests
      statSummary.tokens += s.tokens
      statSummary.cost += s.cost
      statSummary.degraded += s.degraded
      statSummary.errors += s.errors
    }
    statsLoaded = true
  } catch (e) {
    ElMessage.error('加载统计失败：' + e.message)
  }
}

// 观测页日趋势：Tokens 柱 + 费用线 + 请求虚线（缺日留 null，不画假斜线）
function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || '#8fa3c8' }
async function renderObs() {
  const el = obsEc.value
  if (!el || !el.clientWidth) return
  if (!obsEd) obsEd = await import('../theme/echarts-dark')
  if (obsChart && obsChart.getDom() !== el) { obsChart.dispose(); obsChart = null }
  if (!obsChart || obsChart.isDisposed()) obsChart = obsEd.initChart(el)
  const map = {}
  for (const r of statsByDay.value) map[r.day] = r
  const labels = [], toks = [], costs = [], reqs = []
  const [st, en] = statSecs()
  let g0 = Math.floor(st / 86400)
  const g1 = Math.floor(en / 86400)
  if (g1 - g0 > 119) g0 = g1 - 119   // 极端区间截尾，标签不糊
  for (let g = g0; g <= g1; g++) {
    const key = new Date(g * 86400000).toISOString().slice(0, 10)
    const r = map[key]
    labels.push(key.slice(5))
    toks.push(r ? r.tokens : null)
    costs.push(r ? +r.cost.toFixed(4) : null)
    reqs.push(r ? r.requests : null)
  }
  const opt = obsEd.baseOption()
  opt.grid = { left: 58, right: 52, top: 34, bottom: 24 }
  opt.xAxis = { ...opt.xAxis, type: 'category', data: labels, boundaryGap: true,
    axisLabel: { ...opt.xAxis.axisLabel, formatter: null, hideOverlap: true }, splitLine: { show: false } }
  const ybase = { type: 'value', axisLabel: { color: cssVar('--text-dim'), fontSize: 10 },
    splitLine: { lineStyle: { color: cssVar('--card-border'), type: 'dashed' } } }
  opt.yAxis = [
    { ...ybase, minInterval: 1 },
    { ...ybase, axisLabel: { ...ybase.axisLabel, formatter: (v) => '\u00a5' + v }, splitLine: { show: false } },
  ]
  opt.legend = { show: true, right: 4, top: 2, itemWidth: 14, itemHeight: 8, itemGap: 14,
    textStyle: { color: cssVar('--text-dim'), fontSize: 11 }, data: ['Tokens', '费用', '请求'] }
  opt.series = [
    { name: 'Tokens', type: 'bar', barMaxWidth: 26, data: toks,
      itemStyle: { color: cssVar('--cyan'), opacity: 0.75, borderRadius: [3, 3, 0, 0] } },
    { name: '费用', type: 'line', yAxisIndex: 1, data: costs, smooth: true, symbolSize: 5, connectNulls: false,
      lineStyle: { color: cssVar('--amber'), width: 2 }, itemStyle: { color: cssVar('--amber') } },
    { name: '请求', type: 'line', data: reqs, showSymbol: false, connectNulls: false,
      lineStyle: { color: cssVar('--green'), width: 1.5, type: 'dashed' }, itemStyle: { color: cssVar('--green') } },
  ]
  obsChart.setOption(opt, true)
}

// ---- 观测：审计列表（页码分页；时间口径 = 页顶时间带，与成本统计共用）----
const requests = ref([])
const reqPage = ref(1)
const reqSize = ref(10)
const reqTotal = ref(0)
const f = reactive({ key: '', host: '', degraded: '', status: '', model: '', ip: '' })
let reqLoaded = false
const auditSec = ref(null)
// 链路拓扑汇聚（与统计共用页级时间带）；topoActive = 当前点中的节点
const topo = ref({})
const topoActive = ref(null)
async function loadRequests() {
  try {
    const [st, en] = statSecs()
    const params = { limit: reqSize.value, page: reqPage.value,
                     api_key_id: f.key, target_host: f.host, degraded: f.degraded,
                     model: f.model, since: st, until: en }
    if (f.status !== '') params.status = f.status
    if (f.ip) params.client_ip = f.ip
    const d = await api.gatewayRequests(params)
    requests.value = d.requests
    reqTotal.value = d.total || 0
  } catch (e) {
    ElMessage.error('加载请求记录失败：' + e.message)
  }
}
// 任何筛选/时间变化都回第 1 页（否则停留的旧页码在新结果集里可能越界）
function reqFilterChanged() { reqPage.value = 1; loadRequests() }
function reqSizeChanged() { reqPage.value = 1; loadRequests() }

// 拓扑节点点击 → 变成审计过滤条件（再点同一节点取消）→ 滚到审计表
function topoPick(p) {
  const same = topoActive.value && topoActive.value.kind === p.kind
               && topoActive.value.value === p.value
  topoActive.value = same ? null : p
  f.host = (!same && p.kind === 'host') ? p.value : ''
  f.ip = (!same && p.kind === 'client') ? p.value : ''
  reqFilterChanged()
  nextTick(() => auditSec.value && auditSec.value.scrollIntoView({ behavior: 'smooth', block: 'start' }))
}

// ---- 归档（换库归档 + 按档查询，不与在线联查）----
const archives = ref([])
const ap = reactive({ threshold_mb: 256 })
const picked = ref(null)
const arRows = ref([])
const af = reactive({ key: '', status: '', model: '', start: '', end: '' })
let archLoaded = false
// 归档索引：时间过滤（档内报文范围与窗口重叠）+ 页码分页
const alStart = ref('')
const alEnd = ref('')
const alPage = ref(1)
const alSize = ref(10)
const alTotal = ref(0)
function toLocalInput(ts) {
  const d = new Date(ts * 1000)
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`
}
async function loadArchives() {
  try {
    const params = { limit: alSize.value, page: alPage.value }
    if (alStart.value) { const t = Date.parse(alStart.value); if (!Number.isNaN(t)) params.start = t / 1000 }
    if (alEnd.value) { const t = Date.parse(alEnd.value); if (!Number.isNaN(t)) params.end = t / 1000 }
    const d = await api.gatewayArchives(params)
    archives.value = d.archives || []
    alTotal.value = d.total || 0
    const pd = await api.gatewayParams()
    ap.threshold_mb = pd.threshold_mb
  } catch (e) {
    ElMessage.error('加载归档列表失败：' + e.message)
  }
}
function alFilterChanged() { alPage.value = 1; loadArchives() }
function alSizeChanged() { alPage.value = 1; loadArchives() }
function alClearTime() { alStart.value = ''; alEnd.value = ''; alFilterChanged() }
async function saveArchiveParams() {
  try {
    await api.gatewayParamsPut({ threshold_mb: ap.threshold_mb })
    ElMessage.success('归档阈值已保存')
  } catch (e) {
    ElMessage.error('保存失败：' + e.message)
  }
}
const rolling = ref(false)
async function rolloverNow() {
  if (rolling.value) return   // 实测双击连发两个 rollover：在飞期间禁用
  rolling.value = true
  try {
    await api.gatewayRollover()
    ElMessage.success('换库已排期（下一个刷盘周期执行）')
    setTimeout(async () => { await loadArchives(); await load() }, 3000)
  } catch (e) {
    ElMessage.error('换库排期失败：' + e.message)
  } finally {
    rolling.value = false
  }
}
function pickArchive(a) {
  picked.value = a
  arRows.value = []
  arPage.value = 1
  // 时间窗预填该档报文范围（可自由改）；换档不残留上一档的窗口
  af.start = a.t_min ? toLocalInput(a.t_min) : ''
  af.end = a.t_max ? toLocalInput(a.t_max) : ''
  loadArchiveReqs()
}
// 归档查询：页码分页（与在线审计同一机制、同一分页条形态）
const arPage = ref(1)
const arSize = ref(10)
const arTotal = ref(0)
async function loadArchiveReqs() {
  if (!picked.value) return
  try {
    const params = { limit: arSize.value, page: arPage.value, api_key_id: af.key, model: af.model }
    if (af.status !== '') params.status = af.status
    if (af.start) { const t = Date.parse(af.start); if (!Number.isNaN(t)) params.since = t / 1000 }
    if (af.end) { const t = Date.parse(af.end); if (!Number.isNaN(t)) params.until = t / 1000 }
    const d = await api.gatewayArchiveRequests(picked.value.id, params)
    arRows.value = d.requests
    arTotal.value = d.total || 0
  } catch (e) {
    ElMessage.error('归档查询失败：' + e.message)
  }
}
function arFilterChanged() { arPage.value = 1; loadArchiveReqs() }
function arSizeChanged() { arPage.value = 1; loadArchiveReqs() }
async function openArchiveTrace(r) {
  traceReq.value = { ...r }
  traceSpans.value = []
  showTrace.value = true
  try {
    const d = await api.gatewayArchiveDetail(picked.value.id, r.id)
    if (d.request) traceReq.value = d.request
    traceSpans.value = d.spans || []
  } catch (e) {
    ElMessage.error('加载归档详情失败：' + e.message)
  }
}
async function delArchive(a) {
  try {
    await ElMessageBox.confirm(`删除归档 ${a.id}？永久保留的数据，删除不可恢复。`,
      '确认', { type: 'warning', confirmButtonText: '删除', confirmButtonClass: 'el-button--danger' })
  } catch (e) { return }
  try {
    await api.gatewayDeleteArchive(a.id)
    if (picked.value && picked.value.id === a.id) picked.value = null
    await loadArchives()
    ElMessage.success('已删除')
  } catch (e) {
    ElMessage.error('删除失败：' + e.message)
  }
}

// ---- 链路瀑布图 ----
const showTrace = ref(false)
const traceReq = ref(null)
const traceSpans = ref([])
async function openTrace(r) {
  traceReq.value = { ...r }
  traceSpans.value = []
  showTrace.value = true
  try {
    const d = await api.gatewayTrace(r.id)
    traceSpans.value = d.spans || []
    if (d.request) traceReq.value = { ...r, ...d.request }
  } catch (e) {
    ElMessage.error('加载链路失败：' + e.message)
  }
}
// 测试页下钻：审计行/spans 异步落库，未落库时先用测试页快照，落库后自动补全
async function openTraceById(payload) {
  const id = payload.id
  traceReq.value = { cost: 0, ...payload.partial }
  traceSpans.value = []
  showTrace.value = true
  for (let i = 0; i < 4; i++) {
    try {
      const d = await api.gatewayTrace(id)
      if (d.request) traceReq.value = d.request
      if (d.spans && d.spans.length) { traceSpans.value = d.spans; return }
    } catch { /* 重试 */ }
    await new Promise((r) => setTimeout(r, 1200))
  }
}

// ---- Key 详情 ----
const showKeyDetail = ref(false)
const keyDetail = ref(null)
const keyReqs = ref([])
const keyTrend = ref([])
async function openKeyDetail(k) {
  keyDetail.value = k
  keyReqs.value = []
  keyTrend.value = []
  showKeyDetail.value = true
  try {
    const [rq, st30] = await Promise.all([
      api.gatewayRequests({ limit: 50, api_key_id: k.id }),
      api.gatewayStats({ group_by: 'day', days: keyTrendDays.value, api_key_id: k.id }),
    ])
    keyReqs.value = rq.requests || []
    keyTrend.value = (st30.stats || []).slice().reverse()
  } catch (e) {
    ElMessage.error('加载 key 详情失败：' + e.message)
  }
}
const keyTrendDays = computed(() => Math.min(30, (status.value && status.value.audit_days) || 30))
const maxKeyTokens = computed(() => Math.max(1, keyTrend.value.reduce((m, d) => Math.max(m, d.tokens), 1)))
function trendWidth(tokens) { return Math.max(1, tokens / maxKeyTokens.value * 100) + '%' }

// ---- 工具 ----
function keyName(id) {
  const k = keys.value.find((x) => x.id === id)
  return k ? (k.name || k.id) : (id || '—')
}
function fmtTs(ts) {
  if (!ts) return '—'
  return new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false })
}
function fmtCost(c) { return c > 0 ? '¥' + Number(c).toFixed(4) : '—' }
function mask(k) { return k && k.length > 12 ? k.slice(0, 6) + '…' + k.slice(-4) : k }

// 剪贴板：非 HTTPS 环境（http://dev.lan）clipboard API 不可用，回退 execCommand（同 PlaygroundTab）
function copy(t) {
  const doCopy = () => {
    const ta = document.createElement('textarea')
    ta.value = t
    ta.style.position = 'fixed'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.focus()
    ta.select()
    let okc = false
    try { okc = document.execCommand('copy') } catch { okc = false }
    document.body.removeChild(ta)
    return okc
  }
  const run = () => {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(t)
    }
    return new Promise((resolve, reject) => {
      if (doCopy()) resolve()
      else reject(new Error('copy failed'))
    })
  }
  run().then(() => ElMessage.success('已复制'))
    .catch(() => ElMessage.warning('复制失败，请手动选择'))
}

// ---- 网关 / keys ----
async function load() {
  try {
    status.value = await api.gatewayStatus()
    keys.value = (await api.gatewayKeys()).keys
  } catch (e) {
    ElMessage.error('加载网关信息失败：' + e.message)
  }
}
function openCreate() {
  editing.value = null
  form.name = ''; form.quota_tokens = 0; form.quota_cost = 0; form.allowed_models_arr = []; form.expires_at = ''
  showKeyDialog.value = true
}
function openEdit(k) {
  editing.value = k
  form.name = k.name || ''
  form.quota_tokens = k.quota_tokens || 0
  form.quota_cost = k.quota_cost || 0
  form.allowed_models_arr = (k.allowed_models || '').split(',').map((x) => x.trim()).filter(Boolean)
  form.expires_at = k.expires_at ? k.expires_at.slice(0, 10) : ''
  showKeyDialog.value = true
}
const keySaving = ref(false)
async function saveKey() {
  if (keySaving.value) return   // 实测双击连发两个 POST：在飞期间禁用
  keySaving.value = true
  try {
    const { allowed_models_arr, ...rest } = form
    const payload = { ...rest, allowed_models: allowed_models_arr.join(','),
                      expires_at: form.expires_at ? form.expires_at + 'T23:59:59Z' : '' }
    if (editing.value) {
      await api.gatewayUpdateKey(editing.value.id, payload)
      ElMessage.success('已保存')
    } else {
      await api.gatewayCreateKey(payload)
      ElMessage.success('已创建')
    }
    showKeyDialog.value = false
    await load()
  } catch (e) { ElMessage.error(e.message) }
  finally { keySaving.value = false }
}
async function toggle(k) {
  try { await api.gatewayUpdateKey(k.id, { enabled: !k.enabled }); await load() }
  catch (e) { ElMessage.error(e.message) }
}
async function remove(k) {
  // key 被外部集成使用，误删即断流且不可恢复：必须二次确认（与归档/用户删除一致）
  try {
    await ElMessageBox.confirm(
      `删除 Key「${k.name || k.id}」？该 key 立即失效、外部集成即断流，不可恢复。`,
      '确认', { type: 'warning', confirmButtonText: '删除', confirmButtonClass: 'el-button--danger' })
  } catch (e) { return }
  try { await api.gatewayDeleteKey(k.id); await load() }
  catch (e) { ElMessage.error(e.message) }
}
// 页签数据按需加载（watch 对初始值不触发——记忆页签后必须手动补一次，否则空表）
function activateTab(v) {
  sessionStorage.setItem('gw-tab', v)
  if (v === 'observe') {
    if (!reqLoaded) { reqLoaded = true; loadRequests() }
    if (!statsLoaded) loadStats(); else nextTick(renderObs)
  }
  if (v === 'archive' && !archLoaded) { archLoaded = true; loadArchives() }
}
onMounted(() => {
  // 默认落点/记忆值校验：当前页签无权限则落到第一个有权限的子页签
  if (!tabPerms.value[tab.value] && tabs.value.length) tab.value = tabs.value[0].key
  load()
  if (tabPerms.value.observe) loadStats()
  activateTab(tab.value)
  window.addEventListener('resize', onObsResize)
})
onBeforeUnmount(() => {
  window.removeEventListener('resize', onObsResize)
  if (obsChart && !obsChart.isDisposed()) obsChart.dispose()
})
function onObsResize() { if (obsChart && !obsChart.isDisposed()) obsChart.resize() }
watch(themeState, () => { renderObs() })
// tab 切入按需加载（与 onMounted 共用 activateTab）
watch(tab, activateTab)
</script>

<style scoped>
.num { width: 84px; }

/* 与主机详情页 Tab 条同档：紧凑、单行、sticky。改这里要同步 HostDetailView .tabs */
.tabs {
  position: sticky;
  top: 56px;
  z-index: 19;
  display: flex;
  gap: 2px;
  padding: 4px 16px 0;
  background: color-mix(in srgb, var(--bg) 85%, transparent);
  backdrop-filter: blur(12px);
}
.tabs button {
  padding: 3px 12px;
  font-size: 12px;
  font-weight: 500;
  line-height: 1.4;
  color: var(--text-dim);
  background: transparent;
  border: 1px solid transparent;
  border-bottom: none;
  border-radius: 6px 6px 0 0;
  cursor: pointer;
  transition: color .15s, background .15s;
}
.tabs button:hover { color: var(--text); }
.tabs button.on {
  color: var(--cyan);
  background: var(--card-bg);
  border-color: var(--card-border);
}
.body { padding: 20px 24px; max-width: 1640px; margin: 0 auto; }
.tab-pane { display: flex; flex-direction: column; gap: 16px; animation: pane-in .18s ease; }
@keyframes pane-in { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }
.card { padding: 18px 20px; transition: border-color .2s; }
.card:hover { border-color: var(--card-border-hover); }
.card h2 {
  font-size: 15px; margin: 0 0 14px; color: var(--text);
  display: flex; align-items: center; gap: 8px;
}
.card h2::before {
  content: ''; width: 3px; height: 14px; background: var(--cyan);
  box-shadow: 0 0 6px var(--cyan); border-radius: 2px; flex: none;
}
.card-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; gap: 12px; flex-wrap: wrap; }
.card-head h2 { margin: 0; }
.row { margin: 6px 0; color: var(--text-dim); font-size: 13px; display: flex; align-items: center; flex-wrap: wrap; gap: 4px; }
.row b { color: var(--green); }
.dim { color: var(--text-faint); }
.err-text { color: var(--red); }
.warn-text { color: var(--amber); }
.mono { font-family: var(--mono, ui-monospace, monospace); }
code.mono { background: rgba(0, 229, 255, 0.08); padding: 2px 6px; border-radius: 4px; color: var(--cyan); }
/* 路由策略 */
.strategy { display: flex; flex-direction: column; gap: 10px; }
.st-row { display: flex; align-items: center; gap: 10px; }
.st-name { font-size: 13px; color: var(--text); min-width: 96px; }
.st-desc { font-size: 12px; }
.fb { margin-top: 6px; }
.fb-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }
.fb-editor {
  width: 100%; background: var(--inset-bg); border: 1px solid var(--card-border);
  border-radius: 6px; padding: 8px 10px; font-size: 12px; color: var(--text-dim);
  font-family: var(--mono, ui-monospace, monospace); resize: vertical;
}
.hint-inline { font-size: 12px; }
.model-group { padding: 12px 0; border-bottom: 1px solid rgba(143, 163, 200, 0.08); }
.model-group:last-child { border-bottom: none; padding-bottom: 0; }
.mg-model { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
.mg-icon { color: var(--cyan); font-size: 12px; }
.mg-name { font-size: 13px; }
.mg-count { font-size: 11px; color: var(--text-faint); border: 1px solid var(--card-border); border-radius: 10px; padding: 1px 8px; }
.mg-usage { margin-left: auto; font-size: 11px; color: var(--text-dim); font-variant-numeric: tabular-nums; }
.obs-ec { width: 100%; height: 220px; margin: 2px 0 14px; }
.mg-hosts { display: flex; gap: 8px; flex-wrap: wrap; padding-left: 20px; }
.chip {
  display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--text-dim);
  border: 1px solid var(--card-border); border-radius: 12px; padding: 3px 11px;
  transition: border-color .15s, color .15s;
}
.chip.off { color: var(--text-faint); }
.chip.warn { color: var(--amber); border-color: rgba(255, 197, 61, 0.35); }
.chip em { font-style: normal; font-size: 10px; color: var(--amber); }
/* 主机列表 */
.host-list { display: flex; flex-direction: column; }
.hl-row {
  display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
  padding: 10px 12px; border-bottom: 1px solid var(--card-border);
  transition: background .15s;
}
.hl-row:last-child { border-bottom: none; }
.hl-row:hover { background: var(--card-inset); }
.hl-name { display: flex; align-items: center; gap: 8px; font-size: 14px; font-weight: 600; color: var(--text); min-width: 130px; }
/* 模型胶囊不再 flex:1——超宽屏下曾被拉成 2300px 空槽（用户「赶工」观感主因），
   改为内容宽 + 超长省略 */
.hl-model { flex: 0 1 auto; min-width: 120px; max-width: 420px; font-size: 12px; background: var(--inset-bg);
  padding: 3px 10px; border-radius: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: var(--cyan); }
.hl-speed { font-size: 13px; font-weight: 600; color: var(--cyan); min-width: 72px; text-align: right; font-variant-numeric: tabular-nums; }
.hl-meters { display: flex; gap: 14px; margin-left: auto; flex: none; }
.hm { display: flex; align-items: center; gap: 7px; font-size: 11px; color: var(--text-faint); }
.hm label { width: 28px; letter-spacing: .3px; }
.hm-bar { width: 58px; height: 4px; border-radius: 2px; background: var(--inset-bg); overflow: hidden; }
.hm-bar i { display: block; height: 100%; min-width: 2px; border-radius: 2px; background: var(--cyan); opacity: .75; transition: width .3s; }
.hm b { width: 40px; text-align: right; font-weight: 500; color: var(--text-dim); font-variant-numeric: tabular-nums; }
.hl-meta { display: flex; gap: 10px; flex-wrap: wrap; font-size: 11px; color: var(--text-dim); }
.hl-empty { text-align: center; color: var(--text-faint); padding: 24px; }
/* 两列布局 */
.ov-cols { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
@media (max-width: 900px) { .ov-cols { grid-template-columns: 1fr; } }
/* 路由策略 */
.strat-list { display: flex; flex-direction: column; gap: 10px; }
.strat-item {
  display: flex; align-items: center; gap: 10px;
  border: 1px solid var(--card-border); border-radius: 8px; padding: 10px 12px;
  background: var(--card-inset);
}
.strat-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--text-faint); flex: none; }
.strat-item.on .strat-dot { background: var(--green); box-shadow: 0 0 8px var(--green); }
.strat-txt { display: flex; flex-direction: column; gap: 2px; flex: 1; min-width: 0; }
.strat-txt b { font-size: 13px; color: var(--text); }
.strat-txt .dim { font-size: 11px; }
.strat-state { font-size: 12px; color: var(--text-faint); flex: none; }
.strat-item.on .strat-state { color: var(--green); }
.dot { width: 7px; height: 7px; border-radius: 50%; display: inline-block; }
.dot.ok { background: var(--green); }
.dot.off { background: var(--text-faint); }
.dot.warn { background: var(--amber); }
.warn { color: var(--amber); }
.ex { margin: 12px 0; }
.ex-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }
.ex-title { font-size: 12px; color: var(--text-faint); }
.ex pre {
  background: var(--inset-bg); border: 1px solid var(--card-border); border-radius: 6px;
  padding: 10px 12px; font-size: 12px; color: var(--text-dim);
  white-space: pre-wrap; word-break: break-all; margin: 0;
}
.btn {
  background: rgba(0, 229, 255, 0.12); color: var(--cyan); border: 1px solid var(--card-border);
  border-radius: 6px; font-size: 12px; padding: 5px 12px; cursor: pointer; font-family: inherit;
}
.btn:hover { background: rgba(0, 229, 255, 0.2); }
.keys { width: 100%; border-collapse: collapse; font-size: 13px; }
.keys th, .keys td { text-align: left; padding: 9px 12px; border-bottom: 1px solid var(--card-border); }
.keys th {
  color: var(--text-faint); font-weight: 600; font-size: 11px; letter-spacing: 0.4px;
  background: rgba(0, 229, 255, 0.03);
}
.keys.reqs td { font-size: 12px; }
.mini-tbl { font-size: 12px; }
.mini-tbl th, .mini-tbl td { padding: 6px 8px; }
.ok { color: var(--green); }
.off { color: var(--text-faint); }
.err { color: var(--red); }
.nowrap { white-space: nowrap; }
.ops { white-space: nowrap; }
.clickable { cursor: pointer; }
.keys tbody tr { transition: background .12s; }
.keys tbody tr:hover td { background: rgba(0, 229, 255, 0.04); }
.mini {
  background: transparent; border: 1px solid var(--card-border); color: var(--text-dim);
  border-radius: 4px; font-size: 11px; padding: 2px 8px; cursor: pointer; margin-left: 6px; font-family: inherit;
}
.mini:hover { color: var(--cyan); border-color: var(--card-border-hover); }
.mini.danger:hover { color: var(--red); border-color: var(--red); }
.empty { text-align: center; color: var(--text-faint); padding: 20px; }
.filters { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.sel {
  background-color: var(--inset-bg-strong);
  background-image: var(--select-arrow);
  background-repeat: no-repeat;
  background-position: right 8px center;
  background-size: 10px 6px;
  color: var(--text); border: 1px solid var(--card-border-hover);
  border-radius: 6px; font-size: 12px; padding: 5px 26px 5px 10px; font-family: inherit;
}
.sel:focus { border-color: var(--cyan); }
.sel:disabled { opacity: 0.5; cursor: not-allowed; }
.hint { font-size: 12px; margin: 10px 0 0; }
/* 成本统计 */
.stat-cards { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
.stat-card {
  flex: 1; min-width: 130px; position: relative; overflow: hidden;
  background: var(--card-inset-grad);
  border: 1px solid var(--card-border);
  border-radius: 10px; padding: 12px 16px; display: flex; flex-direction: column; gap: 6px;
  transition: border-color .15s, transform .15s, box-shadow .15s;
}
.stat-card::before {
  content: ''; position: absolute; left: 0; top: 0; bottom: 0; width: 3px;
  background: linear-gradient(180deg, var(--cyan), transparent); opacity: 0.55;
}
.stat-card:hover { border-color: var(--card-border-hover); transform: translateY(-2px); box-shadow: 0 6px 18px rgba(0, 229, 255, 0.12); }
.sc-k { font-size: 10px; color: var(--text-faint); letter-spacing: 1.5px; text-transform: uppercase; }
.sc-v { font-size: 26px; color: var(--text); font-weight: 600; line-height: 1.2; font-variant-numeric: tabular-nums; }
.sc-sub { font-size: 13px; color: var(--text-dim); font-weight: 400; margin-left: 3px; }
.sc-foot { font-size: 11px; color: var(--text-faint); margin-top: 2px; }
.sc-url { font-size: 16px; word-break: break-all; font-weight: 500; letter-spacing: 0; }
.sc-host { font-size: 18px; }
/* 观测页时间带：页级 sticky——滚动时钉在 Tab 条（top 56 + 条约 28 高）之下常驻。
   样式与功耗页 .time-bar 同款（PowerTab 副本），改这里同步那边 */
.time-bar {
  position: sticky;
  top: 84px;
  z-index: 15;
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  margin: 0 0 14px; padding: 8px 12px;
  border: 1px solid var(--card-border); border-radius: 9px;
  background: color-mix(in srgb, var(--bg) 85%, transparent);
  backdrop-filter: blur(12px);
}
.tb-label { font-size: 12px; color: var(--text-dim); font-weight: 600; }
.tb-range { margin-left: auto; font-size: 11px; }
.win-switch { display: inline-flex; gap: 4px; margin-left: 0; }
.win-switch button {
  background: transparent;
  border: 1px solid var(--card-border);
  color: var(--text-dim);
  font-size: 11px;
  padding: 2px 10px;
  border-radius: 12px;
  cursor: pointer;
}
.win-switch button.on {
  color: var(--cyan);
  border-color: rgba(0, 229, 255, 0.5);
  background: rgba(0, 229, 255, 0.08);
}
.time-bar :deep(.el-date-editor--datetimerange) { width: 300px; }
.stat-cols { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; }
/* Key 详情 */
.kd { display: flex; flex-direction: column; gap: 18px; }
.kd-sec { display: flex; flex-direction: column; gap: 8px; }
.trend { display: flex; flex-direction: column; gap: 5px; max-height: 260px; overflow-y: auto; }
.trend-row { display: flex; align-items: center; gap: 8px; font-size: 11px; }
.trend-day { color: var(--text-faint); min-width: 44px; }
.trend-track { flex: 1; height: 8px; background: var(--track-bg); border-radius: 4px; overflow: hidden; }
.trend-track i { display: block; height: 100%; background: rgba(0, 229, 255, 0.5); border-radius: 4px; }
.trend-val { color: var(--text-dim); min-width: 130px; text-align: right; }
/* 链路瀑布图 */
.trace .row { margin: 8px 0; }
.wf { margin-top: 16px; }
table.users tr.sel td, table.reqs tr.sel td { background: rgba(0, 229, 255, 0.07); }
/* 内容详情 */
.td-sec { margin: 14px 0; }
.td-block { margin-bottom: 10px; }
.td-k {
  display: inline-block; font-size: 11px; color: var(--text-faint);
  border: 1px solid var(--card-border); border-radius: 4px 4px 0 0;
  padding: 1px 8px; margin-bottom: -1px; background: var(--chip-inset);
}
.td-pre {
  background: var(--inset-bg); border: 1px solid var(--card-border); border-radius: 6px;
  padding: 8px 12px; font-size: 12px; color: var(--text-dim);
  white-space: pre-wrap; word-break: break-word; margin: 0;
  max-height: 220px; overflow-y: auto;
}

@media (max-width: 900px) {
  /* 窄屏 Tab 不等宽挤压（字竖排），改横向滚动保证全部页签可达 */
  .tabs { padding: 4px 8px 0; overflow-x: auto; scrollbar-width: thin; }
  .tabs button { flex: 0 0 auto; }
  /* 主机行量表不再挤爆文档宽：折行，模型胶囊收缩让位 */
  .hl-row { flex-wrap: wrap; row-gap: 6px; }
  .hl-meters { margin-left: 0; flex-wrap: wrap; gap: 6px 14px; flex: 0 1 auto; min-width: 0; }
  .hl-model { min-width: 0; max-width: 40vw; }
  /* 分页行窄屏居中折行，不撑文档宽 */
  .pager-row { flex-wrap: wrap; row-gap: 4px; }
}
</style>
