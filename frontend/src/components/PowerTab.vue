<template>
  <div class="power-tab">
    <!-- 统一时间带（用户「时间在顶部统一选择」）：一次选定同时驱动
         功耗趋势 / 功耗分析 / 审计时间轴；原先两套档散在卡内互相打架 -->
    <div class="time-bar">
      <span class="tb-label">时间范围</span>
      <span class="win-switch mono">
        <button v-for="p in TK_PRESETS" :key="p.k" :class="{ on: tk === p.k && !tCustom }"
                @click="pickTk(p.k)">{{ p.label }}</button>
        <button :class="{ on: !!tCustom }" @click="toggleTCustom">自定义</button>
      </span>
      <el-date-picker v-if="tCustom" v-model="tCustom" type="datetimerange" size="small"
                      range-separator="~" start-placeholder="开始时间" end-placeholder="结束时间"
                      @change="pickTCustom" />
      <span class="dim mono tb-range">{{ tRangeText }}</span>
    </div>
    <!-- ============ 本机实时功耗 + 趋势 ============ -->
    <section class="glass card">
      <div class="card-head">
        <h2>{{ hostLabel || hostId }} · 实时功耗</h2>
        <div class="hhead">
          <span class="badge" :class="stateBadge(h)">{{ stateText(h) }}</span>
          <span class="est mono">{{ h.est_w != null ? h.est_w + ' W' : '—' }}</span>
          <button class="mini" :class="{ busy: waking }" :disabled="waking || h.state !== 'offline'"
                  :title="waking ? 'WOL 已发出，正在盯开机（最长 2 分钟）…'
                          : h.state !== 'offline' ? '主机在线，无需唤醒' : '发送 WOL 魔法包唤醒'"
                  @click="wake()">
            <span v-if="waking" class="spin"></span>{{ waking ? '唤醒中…' : '⚡ WOL 唤醒' }}
          </button>
        </div>
      </div>

      <div class="hgrid">
        <!-- 左：实时态 -->
        <div class="hstate">
          <div class="hrow">
            <span class="dim">估算功耗</span>
            <b class="mono">{{ h.est_w != null ? h.est_w + ' W' : '—' }}</b>
            <span class="dim">= base + CPU 模型 + Σ GPU 实测</span>
          </div>
          <div class="hrow" v-if="h.details">
            <span class="dim">CPU</span><span class="mono">{{ fmtPct(h.details.cpu_pct) }}</span>
            <span class="dim">GPU 合计</span><span class="mono">{{ h.gpu_total_w != null ? h.gpu_total_w + ' W' : '—' }}</span>
            <span class="dim">会话</span><span class="mono">{{ h.active_sessions ?? '—' }}</span>
          </div>
          <div class="cond" v-if="h.details">
            <span class="citem" :class="ok(h.details.gpu_ok)"><i></i>GPU 空闲</span>
            <span class="citem" :class="ok(h.details.cpu_ok)"><i></i>CPU 空闲</span>
            <span class="citem" :class="ok(h.details.sess_ok)"><i></i>无真人会话</span>
            <span class="citem err" v-if="h.details.gpu_error"><i></i>GPU 读数异常（按繁忙处理）</span>
          </div>
          <!-- 功耗构成：把估算式拆到脸上。公式与后端 estimate_w 逐字一致
               （base + 空闲→满载线性 CPU 模型 + Σ GPU 实测），参数就是本页主机级配置 -->
          <div class="pw-comp" v-if="comp && compTotal > 0">
            <div class="pw-comp-head">
              <span class="dim">功耗构成</span>
              <span class="dim">合计 <b class="mono">{{ compTotal.toFixed(1) }} W</b></span>
            </div>
            <div class="pw-comp-bar">
              <i class="s-base" :style="{ flex: comp.base || 0.001 }" :title="'底耗 base ' + comp.base + ' W'"></i>
              <i class="s-cpu" :style="{ flex: comp.cpu || 0.001 }" :title="'CPU 模型 ' + comp.cpu.toFixed(1) + ' W（空闲 ' + cfg.cpu_idle_w + ' → 满载 ' + cfg.cpu_max_w + ' W 线性）'"></i>
              <i class="s-gpu" :style="{ flex: comp.gpu || 0.001 }" :title="'GPU 实测合计 ' + comp.gpu + ' W（nvidia-smi 即时）'"></i>
            </div>
            <div class="pw-comp-legend">
              <span><i class="dot base"></i>底耗 <b class="mono">{{ comp.base }} W</b></span>
              <span><i class="dot cpu"></i>CPU 模型 <b class="mono">{{ comp.cpu.toFixed(1) }} W</b></span>
              <span><i class="dot gpu"></i>GPU 实测 <b class="mono">{{ comp.gpu }} W</b></span>
            </div>
          </div>
          <div class="hrow" v-if="h.idle_since">
            <span class="dim">空闲中</span>
            <b class="mono">{{ idleLeft() }}</b>
            <span class="dim">后触发动作（{{ policy.idle_minutes }} 分钟）</span>
          </div>
          <div class="hrow" v-else-if="h.last_action">
            <span class="dim">上次动作</span>
            <b>{{ actionText(h.last_action) }}</b>
            <span class="dim mono">{{ ts(h.last_action_ts) }}</span>
          </div>
          <div class="hrow" v-if="h.suspended">
            <span class="badge warn">已按计划挂起/关机</span>
            <span class="dim">需 WOL 唤醒后恢复监控</span>
          </div>
        </div>

        <!-- 右：功耗曲线（区间由顶部时间带统一选定，卡内不再摆第二套档） -->
        <div class="htrend">
          <div class="trend-head">
            <span class="dim">{{ tLabel }}</span>
            <span class="dim mono" v-if="tier">数据层 {{ tier }}</span>
          </div>
          <TrendChart title="功耗趋势" unit="W" :series="series" :span="win" :height="170" />
        </div>
      </div>

      <!-- 主机级配置 -->
      <details class="cfg">
        <summary>主机级配置（WOL 与功耗模型参数）</summary>
        <div class="cfg-grid">
          <label>base W（整机底耗）<input type="number" step="1" min="0" v-model.number="cfg.base_w" /></label>
          <label>CPU 空闲 W<input type="number" step="1" min="0" v-model.number="cfg.cpu_idle_w" /></label>
          <label>CPU 满载 W<input type="number" step="1" min="0" v-model.number="cfg.cpu_max_w" /></label>
          <label>GPU 空闲阈值 W<input type="number" step="1" min="0" v-model.number="cfg.gpu_power_w" /></label>
          <label>GPU 空闲 util %<input type="number" step="1" min="0" v-model.number="cfg.gpu_util_pct" /></label>
          <label>CPU 空闲 %<input type="number" step="1" min="0" v-model.number="cfg.cpu_pct" /></label>
          <label class="mac-label">WOL MAC
            <span class="mac-row">
              <input type="text" class="mono" placeholder="自动探测（留空）" v-model="cfg.mac" />
              <button class="btn sm" :disabled="macRefreshing"
                      title="SSH 读默认路由网卡的真实 MAC 并落库（主机须在线）。换网卡后旧 MAC 格式合法但发不出去，这里实测纠正"
                      @click="refreshMac">{{ macRefreshing ? '探测中…' : '刷新 MAC' }}</button>
            </span>
          </label>
          <label>WOL 广播地址<input type="text" class="mono" v-model="cfg.broadcast" /></label>
        </div>
        <div class="cfg-foot">
          <label class="sw-row auth-sw">
            <el-switch v-model="cfg.actions_allowed" size="large" />
            <span class="s-txt">
              <b>允许自动动作</b>
              <em class="dim">{{ cfg.actions_allowed
                ? '开着：窗口内达标会真的挂起 / 关机，下方手动按钮也可用'
                : '关着：suspend / poweroff 自动降级为 log（只记审计），下方手动按钮同样不可用' }}</em>
            </span>
            <span class="sw-state" :class="{ ok: !!cfg.actions_allowed }">{{ cfg.actions_allowed ? '已放行' : '未放行' }}</span>
          </label>
          <div class="cfg-foot-btns">
            <span class="dirty-dot" v-if="cfgDirty">● 有改动未保存</span>
            <button class="btn" :disabled="!cfgDirty" @click="discardCfg">放弃修改</button>
            <button class="btn" :class="{ primary: cfgDirty }" :disabled="cfgSaving || !cfgDirty" @click="saveCfg">
              {{ cfgSaving ? '保存中…' : (cfgDirty ? '保存主机配置' : '已保存') }}
            </button>
          </div>
        </div>
      </details>
    </section>

    <!-- ============ 空闲策略：先回答"现在到底会不会动手"，再谈参数 ============ -->
    <section class="glass card policy" :class="'st-' + verdict.key">
      <div class="card-head">
        <h2>空闲策略</h2>
        <div class="hhead">
          <span class="dirty-dot" v-if="policyDirty">● 有改动未保存</span>
          <span class="dim mono saved-at" v-if="savedAt">本机最后保存 {{ savedAt }}</span>
          <button class="btn" :disabled="!policyDirty" @click="discardPolicy">放弃修改</button>
          <button class="btn" :class="{ primary: policyDirty }" :disabled="policySaving || !policyDirty" @click="savePolicy">
            {{ policySaving ? '保存中…' : (policyDirty ? '保存策略' : '已保存') }}
          </button>
        </div>
      </div>

      <!-- 判决条：一句话 + 原因 + 下一个时间点；颜色就是"会不会真动手" -->
      <div class="verdict" :class="verdict.key">
        <span class="v-led"></span>
        <div class="v-main">
          <b>{{ verdict.text }}</b>
          <em>{{ verdict.why }}</em>
        </div>
        <div class="v-side" v-if="verdict.when">
          <span class="v-k">{{ verdict.whenLabel }}</span>
          <b class="mono">{{ verdict.when }}</b>
        </div>
      </div>

      <!-- 总开关：它决定整张卡有没有颜色，所以最大、离标题最近、绝不跟着变灰 -->
      <label class="master" :class="{ on: !!policy.enabled }">
        <el-switch v-model="policy.enabled" :active-value="1" :inactive-value="0" size="large" />
        <span class="m-txt">
          <b>启用自动动作</b>
          <em class="dim">{{ policy.enabled
            ? '开着：窗口内累计空闲达标，就执行下面「达标后做什么」里的动作'
            : '关着：只观察和统计，不会挂起、不会关机 —— 下面所有设置都不生效' }}</em>
        </span>
        <span class="m-state">{{ policy.enabled ? '开关 · 开' : '开关 · 关' }}</span>
      </label>

      <!-- 24 小时时间表：停用了就全灰，只有"真会动手"才上色。
           窗口直接在这条上拖（以前只能在下面表单里选 HH:MM，改一次窗口要滚上滚下） -->
      <div class="tl-wrap" :class="{ dimmed: !policy.enabled, dragging: winDragging }">
        <div class="tl-title">
          <span class="dim">24 小时检测窗口 · 按住条子拖就能划窗口，两端把手微调（15 分钟一档）</span>
          <span class="tl-ctl">
            <button v-for="p in WIN_PRESETS" :key="p.label" class="pre-btn" :class="{ on: isPreset(p) }"
                    :title="`窗口 ${p.start} → ${p.end}`" @click="applyWinPreset(p)">{{ p.label }}</button>
            <el-popover placement="bottom-end" trigger="click" :width="240" v-model:visible="preciseOpen">
              <template #reference>
                <button class="pre-btn" :class="{ on: preciseOpen }" title="精确设定窗口起/止（分钟级表单）">精确</button>
              </template>
              <div class="prec">
                <label>窗口起
                  <el-time-select v-model="policy.window_start" start="00:00" step="00:15" end="23:45"
                                  placeholder="00:00" arrow-control />
                </label>
                <label>窗口止
                  <el-time-select v-model="policy.window_end" start="00:15" step="00:15" end="23:45"
                                  placeholder="09:00" arrow-control />
                </label>
                <em class="dim">起点晚于止点 = 跨午夜窗口；要整天请点【全天】（内部记作 00:00 → 24:00）</em>
              </div>
            </el-popover>
            <span class="dim mono">{{ winText() }}</span>
          </span>
        </div>
        <div ref="tlRef" class="tl" @pointerdown="onWinDown">
          <div class="now-lab mono" :style="{ left: `calc(3px + (100% - 6px) * ${nowFrac / 100})` }">现在 {{ nowHM }}</div>
          <div v-for="i in 24" :key="i" class="cell" :class="cellClass(i - 1)" :title="winDragging ? '' : hourTip(i - 1)"></div>
          <!-- 起止把手：微调边界；在格子空白处按下则是重新划一个窗口 -->
          <div class="hd" data-edge="start" :style="{ left: handleLeft(policy.window_start) }"
               title="窗口起点 {{ policy.window_start }}（按住左右拖）"></div>
          <div class="hd" data-edge="end" :style="{ left: handleLeft(policy.window_end) }"
               title="窗口止点 {{ policy.window_end }}（按住左右拖）"></div>
          <div class="now" :style="{ left: `calc(3px + (100% - 6px) * ${nowFrac / 100})` }" :title="'现在 ' + nowHM"></div>
        </div>
        <div class="tl-x">
          <span v-for="t in ['00', '03', '06', '09', '12', '15', '18', '21', '24']" :key="t">{{ t }}</span>
        </div>
        <div class="tl-legend">
          <span class="lg" v-for="l in legend" :key="l.k"><i :class="'lg-' + l.k"></i>{{ l.t }}</span>
        </div>
        <!-- 现在离触发还有多远：只有策略启用才有意义 -->
        <div class="idle-bar" :class="{ none: !h.idle_since }" v-if="policy.enabled">
          <span class="dim">本机空闲累计</span>
          <div class="ib-track"><div class="ib-fill" :class="{ hit: idlePct >= 100 }" :style="{ width: idlePct + '%' }"></div></div>
          <span class="mono" :class="{ 'warn-text': idlePct >= 100 }">{{ idleText }}</span>
        </div>
      </div>

      <!-- 窗口设置已经搬进上方时间轴（拖 + 预设 + 精确弹层），这里只剩两个问题 -->
      <div class="pform" :class="{ dimmed: !policy.enabled }">
        <div class="pgroup">
          <div class="pg-head"><b>1 · 多久算空闲</b><em class="dim">窗口内连续空闲；有负载或退出窗口就清零</em></div>
          <div class="pg-body">
            <label>连续空闲（分钟）
              <input type="number" min="1" max="1440" v-model.number="policy.idle_minutes" />
            </label>
            <div class="presets">
              <span class="dim">时长预设</span>
              <button v-for="m in IDLE_PRESETS" :key="m" :class="{ on: policy.idle_minutes === m }" @click="policy.idle_minutes = m">{{ m }} 分</button>
            </div>
            <label class="sw-row">
              <el-switch v-model="policy.check_sessions" :active-value="1" :inactive-value="0" size="large" />
              <span class="s-txt"><b>有真人会话就不算空闲</b><em class="dim">检测到登录 / SSH 会话时不判空闲</em></span>
            </label>
          </div>
        </div>

        <div class="pgroup">
          <div class="pg-head"><b>2 · 达标后做什么</b><em class="dim">真动手还要主机级【允许自动动作】放行</em></div>
          <div class="pg-body">
            <label>空闲动作
              <el-select v-model="policy.action" style="width: 100%">
                <el-option label="仅记录 log（不动手）" value="log" />
                <el-option label="挂起 suspend" value="suspend" />
                <el-option label="关机 poweroff" value="poweroff" />
              </el-select>
            </label>
            <div class="auth-line" :class="cfg.actions_allowed ? 'ok' : 'no'">
              <b>{{ cfg.actions_allowed ? '✓ 本机允许自动动作' : '✕ 本机未允许自动动作' }}</b>
              <em>{{ cfg.actions_allowed
                ? '达标会真的 ' + actionText(policy.action) + '（恢复用 WOL / 电源键）'
                : '达标只写审计（自动降级 log）。要真动手，去上方【主机级配置】勾选「允许自动动作」' }}</em>
            </div>
          </div>
        </div>
      </div>

      <p class="pf-note warn-text" v-if="windowInvalid">{{ windowInvalid }}</p>
      <p class="pf-note warn-text" v-if="policyDirty">
        上面是预览：改动还没保存，服务器仍按上次保存的策略执行（按服务器口径，现在{{ inWin ? '在' : '不在' }}检测窗口）。
        15 秒一次的自动刷新不会覆盖你没保存的改动，但刷新页面会丢 —— 改完请点【保存策略】。
      </p>
      <p class="pf-note dim" v-if="sch && sch.last_error">调度器异常：{{ sch.last_error }}</p>

      <!-- 手动操作：与时间表无关，立刻执行；仍受主机级【允许自动动作】约束 -->
      <div class="manual">
        <span class="manual-label">
          <b>手动操作</b>
          <em class="dim">不等窗口、不等空闲累计，点了就执行；恢复用上方【⚡ WOL 唤醒】。未勾选【允许自动动作】的主机不可用</em>
        </span>
        <div class="manual-btns">
          <button class="btn warn-btn" :class="{ busy: actBusy === 'suspend' }"
                  :disabled="actBusy !== '' || !canManualAction || h.state === 'offline'"
                  :title="actBusy === 'suspend' ? '挂起指令已发出，正在盯下线…'
                          : canManualAction ? '立即挂起本机（suspend，内存态保留，WOL/电源键恢复）' : suspendDisabledTip"
                  @click="manualAction('suspend')">
            <span v-if="actBusy === 'suspend'" class="spin"></span>{{ actBusy === 'suspend' ? '挂起中…' : '⏸ 立即挂起' }}
          </button>
          <button class="btn danger" :class="{ busy: actBusy === 'poweroff' }"
                  :disabled="actBusy !== '' || !canManualAction || h.state === 'offline'"
                  :title="actBusy === 'poweroff' ? '关机指令已发出，正在盯下线…'
                          : canManualAction ? '立即关机（poweroff，比挂起重，只能 WOL/电源键恢复）' : suspendDisabledTip"
                  @click="manualAction('poweroff')">
            <span v-if="actBusy === 'poweroff'" class="spin"></span>{{ actBusy === 'poweroff' ? '关机中…' : '⏻ 立即关机' }}
          </button>
        </div>
      </div>

      <details class="cfg adv">
        <summary>判定口径与高级项（夜间功耗报告 / 完整判定条件）</summary>

        <!-- 以前这里只有一个孤零零的下拉框叫「夜间报告时刻」，谁看得懂它管什么：
             它只管几点生成那张夜间功耗报告，统计区间是写死的一整夜 -->
        <div class="adv-report">
          <div class="ar-row">
            <b>夜间功耗报告 · 几点生成</b>
            <el-time-select v-model="policy.report_at" start="00:00" step="00:05" end="23:55"
                            placeholder="09:35" arrow-control style="width: 112px" />
          </div>
          <p class="dim ar-why">
            到点自动生成一张【夜间功耗报告】，统计区间固定为<b>前一日 21:00 → 当日 09:30</b>（这一夜机器在干什么、闲了多久、耗了多少电）。
            这个时刻只决定几点生成，不改变统计区间；到点面板没开着也会在下次启动时补生成，不会整天没有报告。
            它是<b>面板级设置</b>：报告一天只给全面板生成一张，在任意主机页面改它都是改全局，不会各主机一个报告时刻。
          </p>
          <p class="pf-note warn-text" v-if="reportAtEarly">
            当前设的 {{ policy.report_at }} 早于统计区间终点 09:30：生成时最后 {{ reportMissMin }} 分钟的数据还没落库，
            报告会缺这一段。建议改成 09:35 之后再生成。
          </p>
        </div>

        <p class="pf-note dim">
          口径：窗口内连续空闲（CPU ≤ 阈值 且 各 GPU 功耗 &lt; 阈值，可选无真人会话）达到「连续空闲」时长即执行动作；
          未授权主机（未勾选「允许自动动作」）自动降级为 log。离开窗口或负载恢复会立即打断空闲累计。
          上面这张时间表<b>每台主机独立保存</b>：只改当前这台，不影响其他主机（从没保存过的主机按面板默认策略执行）。
          会不会真动手由每台主机各自的【允许自动动作】决定（在上方「主机级配置」里）。唯一的全局项是「夜间报告时刻」。
        </p>
      </details>
    </section>

    <!-- ============ 功耗分析（仅本机 · 选定时间区间，图与统计即时重算） ============ -->
    <section class="glass card">
      <div class="card-head pr-head">
        <h2>功耗分析（{{ hostLabel || hostId }}）</h2>
      </div>
      <p class="dim mono pr-win" v-if="prWin">统计区间 {{ prWinText }} · 估算能耗（下限值）· 只显示本机</p>
      <div class="nr" v-if="prData && prData.online_sec">
        <div class="nr-kpis">
          <div class="nr-kpi big">
            <span class="nr-v">{{ prData.energy_wh.toFixed(1) }}</span>
            <span class="nr-k">区间能耗 Wh（{{ (prData.energy_wh / 1000).toFixed(2) }} kWh）</span>
          </div>
          <div class="nr-kpi">
            <span class="nr-v">{{ nrDur(prData.online_sec) }}</span>
            <span class="nr-k">在线</span>
          </div>
          <div class="nr-kpi idle">
            <span class="nr-v">{{ nrDur(prData.idle_sec) }}</span>
            <span class="nr-k">空闲</span>
          </div>
          <div class="nr-kpi busy">
            <span class="nr-v">{{ nrDur(prData.busy_sec) }}</span>
            <span class="nr-k">繁忙</span>
          </div>
          <div class="nr-kpi">
            <span class="nr-v">{{ Math.round(prData.w_avg) }}<span class="nr-unit">W</span></span>
            <span class="nr-k">平均功耗</span>
          </div>
          <div class="nr-kpi">
            <span class="nr-v">{{ Math.round(prData.w_max) }}<span class="nr-unit">W</span></span>
            <span class="nr-k">峰值功耗</span>
          </div>
        </div>

        <div class="nr-split">
          <div class="nr-bar">
            <i class="seg idle" :style="{ flex: prData.idle_sec || 0.001 }" :title="'空闲 ' + nrDur(prData.idle_sec)"></i>
            <i class="seg busy" :style="{ flex: prData.busy_sec || 0.001 }" :title="'繁忙 ' + nrDur(prData.busy_sec)"></i>
            <i class="seg off" :style="{ flex: prOffline || 0.001 }" :title="'无采样（离线/挂起，不计能耗） ' + nrDur(prOffline)"></i>
          </div>
          <div class="nr-legend">
            <span><i class="dot idle"></i>空闲</span>
            <span><i class="dot busy"></i>繁忙</span>
            <span><i class="dot off"></i>无采样（离线/挂起，不计能耗）</span>
          </div>
        </div>

        <div class="nr-chart-title">{{ prData.granularity === 'day' ? '每日能耗' : '每小时能耗' }}（{{ prWinText }} · Wh，悬停看数值）</div>
        <div class="nr-cols">
          <div class="nr-col" v-for="b in prBuckets" :key="b.ts"
               :title="prBucketLbl(b) + ' · ' + (b.n ? b.wh.toFixed(1) + ' Wh' : '无采样')">
            <span class="nr-col-v mono" v-if="b.n">{{ b.wh >= 100 ? Math.round(b.wh) : b.wh.toFixed(0) }}</span>
            <div class="nr-col-bar" :class="{ hole: !b.n }" :style="b.n ? { height: (b.wh / prMax * 100) + '%' } : {}"></div>
            <span class="nr-col-x mono">{{ prTick(b) }}</span>
          </div>
        </div>

        <div class="nr-chart-title" v-if="prData.events && prData.events.length">区间功耗事件</div>
        <div class="nr-events" v-if="prData.events && prData.events.length">
          <div class="nr-ev" v-for="(e, i) in prData.events" :key="i">
            <span class="mono dim">{{ nrHM(e.ts) }}</span>
            <span class="nr-ev-t" :class="'k-' + (e.type || '').replace(/_/g, '-')">{{ e.type }}</span>
            <span class="nr-ev-m">{{ e.msg }}</span>
          </div>
        </div>
        <p v-else class="dim">区间内无功耗事件（未触发空闲判定/动作）。</p>
        <p class="dim nr-note">口径：功耗 = base + CPU 模型 + Σ GPU 实测（1 分钟聚合）；挂起/离线底耗未计。与夜间报告同一套算法与数据源。</p>
      </div>
      <p class="dim" v-else-if="prBusy">统计中…</p>
      <p class="dim" v-else-if="prErr">{{ prErr }}</p>
      <p class="dim" v-else>该区间没有采样数据（离线、挂起或尚未接入）。</p>
    </section>

    <!-- ============ 功耗审计（本机 · 服务端分页） ============ -->
    <section class="glass card">
      <div class="card-head">
        <h2>功耗审计（{{ hostLabel || hostId }}）</h2>
        <span class="dim">空闲开始 / 中断 / 动作 / 唤醒 / 报告</span>
      </div>
      <!-- 时间轴泳道：啥时候干了啥，一眼看完；明细仍在下表。
           类名刻意用 audtl-*：.tl/.tl-* 已被本组件的 24 小时窗口刷子占（同名会把 SVG 塞进 30px 高的 flex 带） -->
      <div class="audtl" v-if="tlEvents.length">
        <div class="audtl-cap dim">
          {{ tLabel }} · {{ tlEvents.length }} 条<template v-if="tlTrunc">（事件超上限，仅最近 {{ tlEvents.length }} 条）</template>
          · 悬停看点
          <span class="audtl-key"><i class="k-idle"></i>空闲开始</span>
          <span class="audtl-key"><i class="k-idle-o"></i>空闲中断</span>
          <span class="audtl-key"><i class="k-susp"></i>挂起</span>
          <span class="audtl-key"><i class="k-off"></i>关机</span>
          <span class="audtl-key"><i class="k-wake"></i>唤醒</span>
          <span class="audtl-key"><i class="k-cfg"></i>配置/其他</span>
        </div>
        <svg class="audtl-svg" :viewBox="'0 0 ' + TL_W + ' ' + TL_H">
          <g v-for="(t, i) in tlTicks" :key="'g' + i">
            <line :x1="t.x" :y1="TL_TOP" :x2="t.x" :y2="TL_TOP + TL_LANES.length * TL_LH" class="audtl-grid" />
            <text :x="t.x" :y="TL_H - 8" class="audtl-tick" text-anchor="middle">{{ t.label }}</text>
          </g>
          <g v-for="(ln, i) in TL_LANES" :key="'l' + i">
            <line :x1="TL_L" :y1="tlLaneY(i)" :x2="TL_W - TL_R" :y2="tlLaneY(i)" class="audtl-base" />
            <text :x="TL_L - 10" :y="tlLaneY(i) + 4" class="audtl-lane" text-anchor="end">{{ ln }}</text>
          </g>
          <template v-for="(e, i) in tlEvents" :key="'e' + i">
            <rect v-if="e.shape === 'r'" :x="e.x - 4" :y="e.y - 4" width="8" height="8" rx="2" :class="e.cls">
              <title>{{ e.tip }}</title>
            </rect>
            <circle v-else :cx="e.x" :cy="e.y" :r="e.r" :class="e.cls">
              <title>{{ e.tip }}</title>
            </circle>
          </template>
        </svg>
      </div>
      <div class="aud-bar">
        <label class="aud-size">每页
          <select v-model.number="audLimit">
            <option :value="15">15</option>
            <option :value="25">25</option>
            <option :value="50">50</option>
            <option :value="100">100</option>
          </select> 条
        </label>
        <span class="dim">第 {{ audPage }} / {{ audPages }} 页 · 共 {{ audTotal }} 条</span>
        <span class="aud-nav">
          <button :disabled="audPage <= 1" @click="gotoAudPage(1)">最前</button>
          <button :disabled="audPage <= 1" @click="gotoAudPage(audPage - 1)">上一页</button>
          <button :disabled="audPage >= audPages" @click="gotoAudPage(audPage + 1)">下一页</button>
          <button :disabled="audPage >= audPages" @click="gotoAudPage(audPages)">最后</button>
        </span>
      </div>
      <table class="tbl" v-if="actions.length">
        <thead><tr><th>时间</th><th>事件</th><th>详情</th></tr></thead>
        <tbody>
          <tr v-for="(a, i) in actions" :key="audOffset + i">
            <td class="mono">{{ ts(a.ts) }}</td>
            <td><span class="badge" :class="actionBadge(a.action)">{{ actionText(a.action) }}</span></td>
            <td class="dim">{{ a.detail }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else class="dim">暂无记录。</p>
    </section>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import TrendChart from './TrendChart.vue'
import { api } from '../api.js'
import { ElMessage } from 'element-plus/es/components/message/index.mjs'

const props = defineProps({
  hostId: { type: String, required: true },
  active: { type: Boolean, default: false },
  hostLabel: { type: String, default: '' }
})

// ---- 统一时间带：一次选定，趋势图/功耗分析/审计时间轴同源 ----
// 相对档（5m…1h）走内存环形缓冲保分钟级细节；24h/7d/30d 走历史库 window；
// 今日/昨日/自定义是绝对区间，走 history 端点的 start&end（后端已支持）。
const TK_PRESETS = [
  { k: 'm5', label: '5m', s: 300 },
  { k: 'm15', label: '15m', s: 900 },
  { k: 'm30', label: '30m', s: 1800 },
  { k: 'h1', label: '1h', s: 3600 },
  { k: 'today', label: '今日' },
  { k: 'yday', label: '昨日' },
  { k: 'd24', label: '24h', s: 86400 },
  { k: 'd7', label: '7d', s: 604800 },
  { k: 'd30', label: '30d', s: 2592000 }
]
const tk = ref('today')          // 默认当天（原功耗分析默认档，用户选定）
const tCustom = ref(null)        // [startMs, endMs]：非空 = 自定义区间
function tBoundsNow() {          // 每次装载现算：「近」档的终点是当下
  const nowS = Math.floor(Date.now() / 1000)
  if (tCustom.value) {
    const a = Math.floor(tCustom.value[0] / 1000), b = Math.floor(tCustom.value[1] / 1000)
    return [Math.min(a, b), Math.max(a, b)]
  }
  const p = TK_PRESETS.find(x => x.k === tk.value)
  if (p && p.s) return [nowS - p.s, nowS]
  const d = new Date()
  const day0 = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime() / 1000
  if (tk.value === 'today') return [day0, nowS]
  return [day0 - 86400, day0]    // yday
}
const tLabel = computed(() => {
  if (tCustom.value) return '自定义区间'
  const p = TK_PRESETS.find(x => x.k === tk.value)
  if (p && p.s) return '近 ' + p.label
  return tk.value === 'today' ? '今日' : '昨日'
})
const tRangeText = computed(() => {
  const b = tBoundsNow()
  const f = (t) => { const d = new Date(t * 1000); return (d.getMonth()+1) + '-' + String(d.getDate()).padStart(2,'0') + ' ' + String(d.getHours()).padStart(2,'0') + ':' + String(d.getMinutes()).padStart(2,'0') }
  return f(b[0]) + ' ~ ' + f(b[1])
})
function pickTk(k) { tCustom.value = null; tk.value = k; reloadTime() }
function toggleTCustom() {
  if (tCustom.value) { tCustom.value = null; reloadTime(); return }   // 再点「自定义」退回快捷档
  const d = new Date()
  const day0 = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
  tCustom.value = [day0, Date.now()]   // 默认铺开今天，改两端即生效
  reloadTime()
}
function pickTCustom() {
  if (tCustom.value && tCustom.value[0] != null && tCustom.value[1] != null) reloadTime()
}
function reloadTime() { loadHistory(); loadRange(); loadTl() }

// 常见需求一键设窗（全天用 24:00 作为止点，否则 HH:MM 表达不了整天）。
// 标签要短：它们现在挤在时间轴标题行里，长标签会把窗口读数挤下去
const WIN_PRESETS = [
  { label: '全天', start: '00:00', end: '24:00' },
  { label: '仅夜间', start: '00:00', end: '09:00' },
  { label: '跨午夜', start: '22:00', end: '06:00' },
  { label: '白天', start: '09:00', end: '21:00' }
]
const IDLE_PRESETS = [15, 30, 60, 120, 180]

const h = reactive({
  state: '', raw_state: '', online: false, suspended: false,
  est_w: null, gpu_total_w: null, active_sessions: null,
  details: null, idle_since: null, idle_sec: 0,
  last_action: null, last_action_ts: null
})
const cfg = reactive({
  base_w: 40, cpu_idle_w: 45, cpu_max_w: 135, gpu_power_w: 25,
  gpu_util_pct: 10, cpu_pct: 5, mac: '', broadcast: '10.0.0.255', actions_allowed: false
})
const policy = reactive({
  enabled: 0, window_start: '00:00', window_end: '09:00',
  idle_minutes: 180, action: 'log', check_sessions: 1, report_at: '09:05'
})
// 「服务器口径」窗口态：按本机已保存的策略（savedSnap）判当前时刻在不在窗口。
// overview.in_window 是面板级（全局）值——策略按主机独立之后继续读它，
// 「服务器仍按上次保存的策略执行」这句提示会跟着别的主机的窗口走，本机提示就是错的
const inWin = computed(() => {
  void nowFrac.value
  if (!savedSnap.value) return false
  const p = JSON.parse(savedSnap.value)
  const s = hmMin(p.window_start)
  const e = p.window_end === '24:00' ? 1440 : hmMin(p.window_end)
  if (s == null || e == null || s === e) return false
  const d = new Date(), m = d.getHours() * 60 + d.getMinutes()
  return s < e ? (m >= s && m < e) : (m >= s || m < e)
})
// 表单是否偏离「服务端已保存值」：驱动【保存策略】的可用/高亮，也挡住 15 秒轮询把没保存的编辑抹掉
// （旧版 loadAll 每 15 秒无条件 Object.assign(policy, p)，改一半就被还原 —— 「到底生效没有」看不清的元凶之一）。
const savedSnap = ref('')
const savedAt = ref('')
function normPolicy(p) {
  return JSON.stringify({
    enabled: p.enabled ? 1 : 0, window_start: p.window_start || '', window_end: p.window_end || '',
    idle_minutes: Number(p.idle_minutes) || 0, action: p.action || 'log',
    check_sessions: p.check_sessions ? 1 : 0, report_at: p.report_at || ''
  })
}
const policyDirty = computed(() => savedSnap.value !== '' && normPolicy(policy) !== savedSnap.value)
function applyPolicy(p) {
  const n = { ...p, enabled: p.enabled ? 1 : 0, check_sessions: p.check_sessions ? 1 : 0 }
  if (policyDirty.value) return          // 正在编辑：服务端值不覆盖未保存改动
  Object.assign(policy, n)
  savedSnap.value = normPolicy(n)
}
function discardPolicy() {
  if (!savedSnap.value) return
  Object.assign(policy, JSON.parse(savedSnap.value))
}
const nowHM = ref('')
const nowLocal = ref('—')
const nowFrac = ref(0)          // 当前时刻在 24 小时轴上的位置
const sch = ref(null)
const win = ref(3600)
const series = ref([])
const tier = ref('')
const actions = ref([])
// 审计日志走服务端分页：以前是「全局拉 100 条再按主机过滤」，
// 别的机器刷屏时这台的历史直接被挤出窗口，翻都翻不到。
const audLimit = ref(25)
const audPage = ref(1)
const audTotal = ref(0)
const audPages = computed(() => Math.max(1, Math.ceil(audTotal.value / audLimit.value)))
const audOffset = computed(() => (audPage.value - 1) * audLimit.value)

async function loadActions() {
  try {
    const r = await api.powerActions({
      mid: props.hostId, limit: audLimit.value, offset: audOffset.value
    })
    actions.value = r.rows || []
    audTotal.value = r.total || 0
    const pages = Math.max(1, Math.ceil(audTotal.value / audLimit.value))
    if (audPage.value > pages) { audPage.value = pages; await loadActions() }
  } catch (e) { console.error('[power] 审计日志加载失败', e) }
}

function gotoAudPage(p) {
  const next = Math.min(Math.max(1, p), audPages.value)
  if (next === audPage.value) return
  audPage.value = next
  loadActions()
}

watch([audLimit, () => props.hostId], () => {
  audPage.value = 1
  loadActions()
})

// ---- 审计时间轴：区间内事件按泳道画点（啥时候干了啥），明细仍走下表分页 ----
// 窗口=顶部时间带选定区间（原先硬编码 30 天，和页面上另一套时间控件打架）
const TL_W = 1000
const TL_L = 62
const TL_R = 12
const TL_TOP = 10
const TL_LH = 30
const TL_LANES = ['空闲', '动作', '唤醒', '配置']
const TL_H = TL_TOP + TL_LANES.length * TL_LH + 26
const TL_LIMIT = 200   // 端点上限；触顶时诚实标注截断
// 未知 action 落「配置」泳道灰点：新增事件类型不会把图弄崩，只是暂时不分类
const TL_MAP = {
  idle_start: { lane: 0, shape: 'c', cls: 'tl-idle' },
  idle_break: { lane: 0, shape: 'co', cls: 'tl-idle-o' },
  idle_break_offline: { lane: 0, shape: 'co', cls: 'tl-idle-o' },
  action_suspend: { lane: 1, shape: 'r', cls: 'tl-amber' },
  suspend: { lane: 1, shape: 'r', cls: 'tl-amber' },
  action_poweroff: { lane: 1, shape: 'r', cls: 'tl-red' },
  poweroff: { lane: 1, shape: 'r', cls: 'tl-red' },
  action_log: { lane: 1, shape: 'ro', cls: 'tl-amber-o' },
  action_error: { lane: 1, shape: 'ro', cls: 'tl-red' },
  wake: { lane: 2, shape: 'c', cls: 'tl-green' },
  wake_error: { lane: 2, shape: 'c', cls: 'tl-red' },
  config: { lane: 3, shape: 'c', cls: 'tl-dim' },
  power_report: { lane: 3, shape: 'c', cls: 'tl-dim' },
  mac_refresh: { lane: 3, shape: 'c', cls: 'tl-dim' },
  mac_refresh_error: { lane: 3, shape: 'c', cls: 'tl-dim' },
  mac_corrected: { lane: 3, shape: 'c', cls: 'tl-dim' }
}
const tlRaw = ref([])
const tlTrunc = ref(false)
const tlWin = ref(null)          // 装载时锁定的 [w0,w1]（秒）：轴与点同源，不随渲染时刻漂移

async function loadTl() {
  try {
    const r = await api.powerActions({ mid: props.hostId, limit: TL_LIMIT })
    const b = tBoundsNow()
    tlWin.value = b
    tlRaw.value = (r.rows || []).filter(a => a.ts >= b[0] && a.ts <= b[1])
    tlTrunc.value = (r.rows || []).length >= TL_LIMIT
  } catch (e) { tlRaw.value = []; tlTrunc.value = false }
}
watch(() => props.hostId, reloadTime)   // 换主机=换数据源，三块一起换

function tlLaneY(i) { return TL_TOP + i * TL_LH + TL_LH / 2 }
const tlTicks = computed(() => {
  const b = tlWin.value
  if (!b) return []
  const span = b[1] - b[0]
  const out = []
  if (span <= 2 * 86400) {
    // ≤2 天：钉在整点，小时级步进（目标 ~8 根）
    const stepH = span <= 6 * 3600 ? 1 : span <= 12 * 3600 ? 2 : span <= 86400 ? 3 : 6
    const step = stepH * 3600
    for (let t = Math.ceil(b[0] / step) * step; t <= b[1]; t += step) {
      const d = new Date(t * 1000)
      out.push({
        x: TL_L + (t - b[0]) / span * (TL_W - TL_L - TL_R),
        label: String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0')
      })
    }
  } else {
    // >2 天：网格钉在本地午夜，自然日步进（目标 ~6-8 根）
    const stepD = Math.max(1, Math.ceil(span / 86400 / 7))
    const aligned = new Date(b[1] * 1000); aligned.setHours(0, 0, 0, 0)
    for (let k = 0; ; k++) {
      const tt = new Date(aligned.getTime() - k * stepD * 86400 * 1000).getTime() / 1000
      if (tt < b[0]) break
      const d = new Date(tt * 1000)
      out.push({
        x: TL_L + (tt - b[0]) / span * (TL_W - TL_L - TL_R),
        label: String(d.getMonth() + 1) + '/' + String(d.getDate()).padStart(2, '0')
      })
      if (k > 64) break
    }
    out.reverse()
  }
  return out
})
const tlEvents = computed(() => {
  const b = tlWin.value
  if (!b) return []
  const span = Math.max(1, b[1] - b[0])
  return tlRaw.value.map(a => {
    const m = TL_MAP[a.action] || { lane: 3, shape: 'c', cls: 'tl-dim' }
    return {
      x: TL_L + (Math.min(Math.max(a.ts, b[0]), b[1]) - b[0]) / span * (TL_W - TL_L - TL_R),
      y: tlLaneY(m.lane),
      shape: m.shape,
      r: m.shape === 'co' ? 3.6 : 4,
      cls: m.cls,
      tip: ts(a.ts) + ' · ' + actionText(a.action) + (a.detail ? '\n' + a.detail : '')
    }
  })
})
// ---- 功耗分析区块：区间由顶部时间带统一选定，这里只持有 /range 结果 ----
const prData = ref(null)         // GET /range 返回（stats + buckets + events）
const prWin = ref(null)          // 后端钳过的实际窗口 [w0, w1]（秒）
const prErr = ref('')
const prBusy = ref(false)
const policySaving = ref(false)
const cfgSaving = ref(false)
const waking = ref(false)
const actBusy = ref('')
let timer = null

// ---------------- 窗口/生效状态（回答"策略到底生效没"）----------------

// 全天 = 00:00 → 24:00（HH:MM 表达不了整天）。现在只有【全天】预设会写它，
// 所以只读即可（原来配的是下方「全天检测」开关，那个开关已随窗口表单一起移除）
const allDay = computed(() => policy.window_start === '00:00' && policy.window_end === '24:00')

function hmMin(v) {
  const m = /^(\d{1,2}):(\d{2})$/.exec(String(v || '').trim())
  if (!m) return null
  return Number(m[1]) * 60 + Number(m[2])
}

function winEndMin() {
  return policy.window_end === '24:00' ? 1440 : hmMin(policy.window_end)
}

function hourOn(hour) {
  // 用小时中点判定，避免 00:00 / 09:00 这类边界在 24 格里产生歧义
  const s = hmMin(policy.window_start), e = winEndMin()
  if (s == null || e == null) return false
  const m = hour * 60 + 30
  if (s <= e) return s <= m && m < e
  return m >= s || m < e
}

// 当前时刻是否落在窗口内：按「表单里的窗口」实时算。
// 服务端的 in_window 只反映已保存的策略 —— 刚把窗口改成全天，结论还写「不在窗口」，就是以前直接读它造成的。
const inWinNow = computed(() => {
  void nowFrac.value                      // 跟 15 秒轮询的时钟走，保证跨点会翻转
  const s = hmMin(policy.window_start), e = winEndMin()
  if (s == null || e == null || s === e) return false
  const d = new Date(), m = d.getHours() * 60 + d.getMinutes()
  return s < e ? (m >= s && m < e) : (m >= s || m < e)
})

function hourTip(hour) {
  const lbl = `${String(hour).padStart(2, '0')}:00–${String((hour + 1) % 24).padStart(2, '0')}:00`
  if (!policy.enabled) return `${lbl}：窗口时段，但策略未启用 → 不会动作`
  return `${lbl}：${hourOn(hour) ? '检测中，达标会' + actionText(policy.action) : '不检测（空闲累计会被清零）'}`
}

function winText() {
  const s = policy.window_start || '?', e = policy.window_end || '?'
  if (allDay.value) return '全天 00:00 → 24:00'
  const sMin = hmMin(s), eMin = winEndMin()
  const cross = sMin != null && eMin != null && sMin > eMin
  return `${s} → ${e}${cross ? '（跨午夜）' : ''}`
}

const windowInvalid = computed(() => {
  const s = hmMin(policy.window_start), e = winEndMin()
  if (s == null || e == null) return '窗口时间格式非法（应为 HH:MM，止点可为 24:00）。'
  if (s === e) return `起止相同（${policy.window_start}→${policy.window_end}）等于永不检测；要全天请点时间轴上的【全天】预设。`
  return ''
})

const canManualAction = computed(() => !!cfg.actions_allowed)
const suspendDisabledTip = computed(() => {
  if (!cfg.actions_allowed) return '该主机未勾选【允许自动动作】，手动挂起/关机同样被拦截（先在下方勾选并保存）'
  if (h.state === 'offline') return '主机已离线，无需挂起（要恢复用 WOL 唤醒）'
  return ''
})

// 一张卡只给一个结论：会不会动手 / 为什么 / 下一次是什么时候。颜色分档：
// armed=会真动手 · wait=已启用但当前不在窗口 · tooth=在窗口但不动手 · off=停用（全灰） · bad=参数非法（永不生效）

function fmtDur(m) {
  if (m == null) return ''
  return m >= 60 ? `${Math.floor(m / 60)} 小时 ${m % 60} 分` : `${m} 分`
}
function minsToWindow() {
  const s = hmMin(policy.window_start), e = winEndMin()
  if (s == null || e == null) return null
  const d = new Date(), cur = d.getHours() * 60 + d.getMinutes()
  if (s <= e) return cur < s ? s - cur : (1440 - cur + s)
  return cur < e ? e - cur : s - cur     // 跨午夜窗口：窗口外只可能落在 [e, s)
}
function winEnter() {
  const m = minsToWindow()
  if (m == null || m <= 0) return ''
  const t = new Date(Date.now() + m * 60000)
  return `${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')}（还 ${fmtDur(m)}）`
}

const nextFire = computed(() => {
  if (!policy.enabled || !inWinNow.value || !cfg.actions_allowed || policy.action === 'log') return ''
  if (!h.idle_since) return ''
  const left = policy.idle_minutes * 60 - (h.idle_sec || 0)
  if (left <= 0) return '条件已满足（下一个 tick 执行）'
  const t = new Date(Date.now() + left * 1000)
  return `${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')} 左右`
})
const nextFireText = computed(() => (h.idle_since ? nextFire.value || '—' : '本机当前不空闲，计时未启动'))

const verdict = computed(() => {
  if (windowInvalid.value) {
    return { key: 'bad', text: '参数非法 · 永远不会生效', why: windowInvalid.value, whenLabel: '', when: '' }
  }
  if (!policy.enabled) {
    return { key: 'off', text: '已停用 · 什么都不会做', why: '【启用自动动作】关着：只统计空闲，不挂起、不关机', whenLabel: '窗口', when: winText() }
  }
  if (!inWinNow.value) {
    return { key: 'wait', text: '已启用 · 但现在不在窗口', why: `窗口 ${winText()} 之外：空闲累计清零，进窗口后重新计时`, whenLabel: '下次进窗口', when: winEnter() }
  }
  if (policy.action === 'log') {
    return { key: 'tooth', text: '在窗口 · 但只记录，不动手', why: `空闲动作设为「仅记录 log」：连续空闲满 ${policy.idle_minutes} 分只写审计日志`, whenLabel: '动作', when: '仅记录，不动手' }
  }
  if (!cfg.actions_allowed) {
    return { key: 'tooth', text: '在窗口 · 但本机不放行自动动作', why: `本机未勾选【允许自动动作】：连续空闲满 ${policy.idle_minutes} 分只写审计（自动降级 log）`, whenLabel: '放行', when: '去上方【主机级配置】勾选' }
  }
  return { key: 'armed', text: '生效中 · 现在会检测并按策略动手', why: `窗口内连续空闲 ≥ ${policy.idle_minutes} 分钟 → ${actionText(policy.action)}`, whenLabel: '预计执行', when: nextFireText.value }
})

// 时间表格子颜色 = 这一小时会不会真动手；停用就一律灰，绝不给"看起来像开着"的颜色
function cellClass(hour) {
  if (!hourOn(hour)) return ''
  if (!policy.enabled || windowInvalid.value) return 'off'
  if (policy.action === 'log' || !cfg.actions_allowed) return 'tooth'
  return inWinNow.value ? 'on' : 'wait'
}

const legend = computed(() => {
  const base = [{ k: 'no', t: '不检测（空闲累计清零）' }]
  if (windowInvalid.value || !policy.enabled) return [{ k: 'off', t: '窗口时段（策略已停用 → 不会动手）' }, ...base]
  if (policy.action === 'log' || !cfg.actions_allowed) return [{ k: 'tooth', t: '窗口内（只记录，不动手）' }, ...base]
  const head = [{ k: 'on', t: '会检测并按策略动手' }]
  if (!inWinNow.value) head.push({ k: 'wait', t: '窗口时段（当前时刻不在窗口内）' })
  return [...head, ...base]
})

// 现在离触发还有多远：进度条比任何一句说明都直白
const idlePct = computed(() => {
  const need = Math.max(1, (Number(policy.idle_minutes) || 1) * 60)
  return Math.max(0, Math.min(100, Math.round(((h.idle_sec || 0) / need) * 100)))
})
const idleText = computed(() => {
  const need = Number(policy.idle_minutes) || 0
  if (!h.idle_since) return '当前不空闲 · 未起算'
  const m = Math.floor((h.idle_sec || 0) / 60)
  return m >= need ? `已达标 ${m} 分 ≥ ${need} 分` : `${m} / ${need} 分 · 还差 ${need - m} 分`
})

function isPreset(p) {
  return policy.window_start === p.start && policy.window_end === p.end
}
function applyWinPreset(p) {
  policy.window_start = p.start
  policy.window_end = p.end
}

// ---------------- 直接在时间轴上拖窗口 ----------------
// 以前只能在下方的 HH:MM 下拉里改，改一次窗口要在表单和预览之间来回滚。
// 交互约定：
//   · 在格子上按住拖动 = 划窗口：按下点是起点，拖到哪里就是止点；
//     往左拖自然得到跨午夜窗口（22:00 → 06:00），不需要额外开关。
//   · 按住两端的把手 = 微调某一条边，另一个端点不动。
//   · 步长 15 分钟，与【精确】弹层里的 el-time-select step 一致，避免两边取整打架。
const tlRef = ref(null)
const winDragging = ref(false)
const preciseOpen = ref(false)
const WIN_STEP = 15

function minsFromEvent(ev) {
  const el = tlRef.value
  if (!el) return null
  const r = el.getBoundingClientRect()
  const pad = 3                        // .tl 的 padding：格子与把手都画在内边距之内
  const inner = r.width - pad * 2
  if (inner <= 0) return null
  const frac = Math.min(1, Math.max(0, (ev.clientX - r.left - pad) / inner))
  return Math.round((frac * 1440) / WIN_STEP) * WIN_STEP
}

function fmtHM(m) {
  if (m >= 1440) return '24:00'
  return `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`
}

function handleLeft(v) {
  const m = hmMin(v)
  const f = m === null ? 0 : Math.min(1440, m)
  return `calc(3px + (100% - 6px) * ${f / 1440})`
}

function setWinEdge(edge, m) {
  if (edge === 'start') policy.window_start = fmtHM(Math.min(Math.max(m, 0), 1440 - WIN_STEP))
  else policy.window_end = fmtHM(Math.min(Math.max(m, WIN_STEP), 1440))
}

let dragEdge = 'end'
function onWinMove(ev) {
  if (!winDragging.value) return
  const m = minsFromEvent(ev)
  if (m !== null) setWinEdge(dragEdge, m)
}
function onWinUp() {
  winDragging.value = false
  window.removeEventListener('pointermove', onWinMove)
  window.removeEventListener('pointerup', onWinUp)
}
function onWinDown(ev) {
  if (ev.button !== 0) return
  const m = minsFromEvent(ev)
  if (m === null) return
  ev.preventDefault()
  winDragging.value = true
  const edge = (ev.target && ev.target.dataset && ev.target.dataset.edge) || ''
  if (edge) {
    dragEdge = edge
    setWinEdge(edge, m)
  } else {
    const start = Math.min(m, 1440 - WIN_STEP)
    policy.window_start = fmtHM(start)
    dragEdge = 'end'
    // 只点一下（没拖动）也给一个合法的最小窗口，免得落下「起止相同 = 永不检测」的坑
    policy.window_end = fmtHM(m === start ? start + WIN_STEP : m)
  }
  window.addEventListener('pointermove', onWinMove)
  window.addEventListener('pointerup', onWinUp)
}

// 报告统计区间终点固定 09:30（backend/power/report.py 的 WINDOW_END_HM）。
// 生成时刻早于它，最后那一段样本还没落库 → 报告必然缺一截。
const REPORT_WIN_END_MIN = 9 * 60 + 30
const reportAtEarly = computed(() => {
  const m = hmMin(policy.report_at)
  return m !== null && m < REPORT_WIN_END_MIN
})
const reportMissMin = computed(() => {
  const m = hmMin(policy.report_at)
  return m === null ? 0 : REPORT_WIN_END_MIN - m
})

function stateBadge(x) {
  if (x.suspended) return 'warn'
  if (x.state === 'idle') return 'ok'
  if (x.state === 'busy') return 'warn'
  return 'dim'
}
function stateText(x) {
  if (x.suspended) return '已挂起'
  const t = { idle: '空闲', busy: '繁忙', offline: '离线', unknown: '待判定' }[x.state] || x.state || '—'
  // state 为迟滞后的稳定态；与即时判定不一致 = 正在阈值抖动，尚未切换
  return (x.raw_state && x.raw_state !== x.state) ? t + '（抖动中）' : t
}
function actionBadge(a) {
  const k = String(a || '').replace(/^action_/, '')
  if (k === 'poweroff' || k === 'error' || a === 'wake_error' || a === 'mac_refresh_error') return 'danger'
  if (k === 'suspend' || a === 'idle_start' || a === 'idle_break') return 'warn'
  if (a === 'config' || a === 'power_report' || String(a || '').startsWith('mac_')) return 'dim'
  return 'ok'
}
function actionText(a) {
  return {
    idle_start: '空闲开始', idle_break: '空闲中断', log: '记录 log', action_log: '记录 log',
    suspend: '挂起', action_suspend: '挂起',
    poweroff: '关机', action_poweroff: '关机',
    action_error: '动作失败', wake: 'WOL 唤醒', wake_error: '唤醒失败',
    mac_corrected: 'MAC 纠正', mac_refresh: 'MAC 刷新', mac_refresh_error: 'MAC 刷新失败',
    idle_break_offline: '离线重置', config: '配置变更', power_report: '夜间报告'
  }[a] || a
}
function ok(v) { return v ? 'y' : 'n' }

// 功耗构成分解：与后端 power/estimator.py estimate_w 同一公式——
// base + (cpu_idle_w + pct/100 × max(0, cpu_max_w-cpu_idle_w)) + Σ GPU 实测
const comp = computed(() => {
  if (h.est_w == null) return null
  const pct = h.details && h.details.cpu_pct != null ? h.details.cpu_pct : 0
  const cpu = cfg.cpu_idle_w + (pct / 100) * Math.max(0, cfg.cpu_max_w - cfg.cpu_idle_w)
  return { base: cfg.base_w, cpu: Math.round(cpu * 10) / 10, gpu: h.gpu_total_w ?? 0 }
})
const compTotal = computed(() => comp.value ? comp.value.base + comp.value.cpu + comp.value.gpu : 0)
function fmtPct(v) { return v == null ? '—' : v.toFixed(1) + '%' }
function ts(t) {
  if (!t) return '—'
  return new Date(t * 1000).toLocaleString('zh-CN', { hour12: false })
}
function idleLeft() {
  const left = Math.max(0, policy.idle_minutes * 60 - (h.idle_sec || 0))
  return `${Math.floor(left / 60)}:${String(Math.floor(left % 60)).padStart(2, '0')} 剩余`
}

function bindOverview(o) {
  sch.value = o.scheduler
  // o.in_window 是全局（面板级）窗口态，不再喂给本机提示：
  // 「按服务器口径在不在窗口」现在由 inWin computed 按本机已保存策略算
  const d = o.now ? new Date(o.now * 1000) : new Date()
  nowHM.value = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
  nowLocal.value = o.now_local || nowHM.value
  nowFrac.value = (d.getHours() * 60 + d.getMinutes()) / 1440 * 100
  const s = (o.hosts || []).find((x) => x.mid === props.hostId)
  if (!s) return
  h.state = s.state
  h.raw_state = s.raw_state
  h.online = s.state !== 'offline'
  h.suspended = !!s.suspended
  h.est_w = s.est_w
  h.gpu_total_w = s.gpu_total_w
  h.active_sessions = s.active_sessions
  h.details = s.details
  h.idle_since = s.idle_since
  h.idle_sec = s.idle_sec
  h.last_action = s.last_action
  h.last_action_ts = s.last_action_ts
}

async function loadAll() {
  try {
    // 策略按主机取（改一台只管一台）：这台没保存过自己的策略时，后端回退全局行，
    // 行为与旧版一致；一旦保存过，就与其他主机彻底解耦
    const [o, p] = await Promise.all([
      api.powerOverview(), api.powerHostPolicy(props.hostId)
    ])
    bindOverview(o)
    applyPolicy(p)
  } catch (e) { console.error('[power] 加载失败', e) }
  loadActions()
  loadTl()
}

async function loadHistory() {
  // 相对档走 window（≤1h 吃内存环形缓冲，分钟级细节不丢）；
  // 今日/昨日/自定义是绝对区间走 start&end（历史库路径）
  const b = tBoundsNow()
  win.value = b[1] - b[0]
  const p = !tCustom.value && TK_PRESETS.find(x => x.k === tk.value)
  const params = p && p.s ? { window: p.s } : { start: b[0], end: b[1] }
  try {
    const r = await api.powerHistory(props.hostId, params)
    tier.value = r.tier || ''
    const s = r.series || {}
    series.value = [
      { name: '估算功耗', ts: (s.power_est || {}).ts || [], values: (s.power_est || {}).values || [], color: '#00e5ff', area: true },
      { name: 'GPU 合计', ts: (s.gpu_power || {}).ts || [], values: (s.gpu_power || {}).values || [], color: '#00ff9d', step: true },
      { name: 'CPU %', ts: (s.cpu || {}).ts || [], values: (s.cpu || {}).values || [], color: '#ff9d00' }
    ]
  } catch (e) {
    console.error('[power] 历史加载失败', props.hostId, e)
    series.value = []
  }
}

async function loadCfg() {
  try {
    const c = await api.powerHostConfig(props.hostId)
    applyCfg(c)
  } catch (e) { console.error('[power] 主机配置加载失败', props.hostId, e) }
}

// 主机级配置同样有「改了但没保存 = 什么都没改」的问题：给它同一套快照 / 脏标记 / 放弃修改
const cfgSnap = ref('')
function normCfg(c) {
  return JSON.stringify({
    base_w: Number(c.base_w) || 0, cpu_idle_w: Number(c.cpu_idle_w) || 0, cpu_max_w: Number(c.cpu_max_w) || 0,
    gpu_power_w: Number(c.gpu_power_w) || 0, gpu_util_pct: Number(c.gpu_util_pct) || 0, cpu_pct: Number(c.cpu_pct) || 0,
    mac: String(c.mac || '').trim(), broadcast: String(c.broadcast || '').trim(), actions_allowed: !!c.actions_allowed
  })
}
const cfgDirty = computed(() => cfgSnap.value !== '' && normCfg(cfg) !== cfgSnap.value)
function applyCfg(c) {
  if (cfgDirty.value) return               // 正在编辑：服务端值不覆盖未保存改动
  // actions_allowed 在库里是 0/1，EP 开关认的是 true/false：不转换就会「实际已放行、开关显示成关」
  Object.assign(cfg, { ...c, actions_allowed: !!c.actions_allowed })
  cfgSnap.value = normCfg(cfg)
}
function discardCfg() {
  if (!cfgSnap.value) return
  Object.assign(cfg, JSON.parse(cfgSnap.value))
}

// 换主机时清掉上一台的快照：未保存的编辑属于上一台，留着会把它的值串到新主机上
watch(() => props.hostId, () => {
  savedSnap.value = ''; cfgSnap.value = ''; savedAt.value = ''
  // savedAt 必须一起清：不清的话换到另一台，「本机最后保存」显示的还是上一台的时间
})

async function savePolicy() {
  if (windowInvalid.value) { alert(windowInvalid.value); return }
  policySaving.value = true
  try {
    const r = await api.powerSaveHostPolicy(props.hostId, { ...policy })
    savedAt.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
    // 以服务端回传值作新基线。不能只靠 loadAll→applyPolicy 更新快照：
    // applyPolicy 有「不覆盖未保存改动」的守卫（policyDirty 为真时直接 return），
    // 保存成功那一刻表单恰恰是 dirty 的 → 快照永远停在旧值 → 「已保存却还亮未保存」。
    savedSnap.value = normPolicy(r)
    await loadAll()
  } catch (e) { alert('策略保存失败：' + e.message) } finally { policySaving.value = false }
}

async function saveCfg() {
  cfgSaving.value = true
  try {
    const r = await api.powerSaveHostConfig(props.hostId, { ...cfg })
    // 与 savePolicy 同款坑：cfgDirty 为真时 applyCfg 的守卫会挡掉快照更新，
    // 保存成功后必须用服务端回传值直接立新基线，脏点才会熄
    cfgSnap.value = normCfg(r)
    await loadCfg()
  } catch (e) { alert('主机配置保存失败：' + e.message) } finally { cfgSaving.value = false }
}

// ---------------- 发指令后的「盯翻转」：请求返回 ≠ 机器已变 ----------------
// 旧行为：请求一返回就清 busy，弹一句「已发送」后页面装死，全靠 15s 轮询自己翻 →
// 「发了唤醒半天没反应」「机器醒了唤醒按钮还亮着」。
// 新行为：按钮保持转圈，3s 快轮回读 overview 盯 h.state 翻转：
//   唤醒 → 等离开 offline/suspended（最长 120s，开机爬坡慢）；挂起/关机 → 等进 offline（最长 30s）。
//   翻转即报成功并让按钮各归各位；超时才认输，给出可执行的下一步（首查 Wake-on 开关）。
let powerWatchTimer = null
function clearPowerWatch() {
  if (powerWatchTimer) { clearInterval(powerWatchTimer); powerWatchTimer = null }
  waking.value = false
  actBusy.value = ''
}
function armPowerWatch(action) {
  const name = props.hostLabel || props.hostId
  const timeoutMs = action === 'wake' ? 120000 : 30000
  const deadline = Date.now() + timeoutMs
  if (powerWatchTimer) clearInterval(powerWatchTimer)
  powerWatchTimer = setInterval(async () => {
    await loadAll().catch(() => {})
    const flipped = action === 'wake'
      ? (h.state !== 'offline' && !h.suspended)
      : (h.state === 'offline' || !!h.suspended)
    if (flipped) {
      clearPowerWatch()
      ElMessage.success(action === 'wake'
        ? `${name} 已重新上线（唤醒成功）`
        : `${name} 已下线（${action === 'suspend' ? '挂起' : '关机'} 生效）`)
    } else if (Date.now() >= deadline) {
      clearPowerWatch()
      if (action === 'wake') {
        ElMessage.warning(`${name} 在 ${Math.round(timeoutMs / 1000)}s 内没有上线。首查网卡 Wake-on 开关`
          + `（点【刷新 MAC】可顺带查看）——开关是关的，MAC 再对也叫不醒；确认开着仍不醒去 BIOS 查 Wake-on。`)
      } else {
        ElMessage.warning(`${name} 未在下线窗口内断开，${action === 'suspend' ? '挂起' : '关机'}指令可能未生效，请确认`)
      }
    }
  }, 3000)
}

async function wake() {
  if (!confirm(`向 ${props.hostLabel || props.hostId} 发送 WOL 魔法包？\n（主机醒着时会实测网卡 MAC，与存储值不符自动纠正）`)) return
  waking.value = true
  try {
    const r = await api.powerWake(props.hostId)
    ElMessage.info(`WOL 已发送（MAC ${r.mac}，${r.broadcast_targets} 个广播目标），正在等待开机…`)
    // MAC 可能已被服务端探测纠正：回读而不是本地赋值（本地赋值会凭空出现「有改动未保存」）
    await loadCfg()
    armPowerWatch('wake')   // 不清 waking：菊花转着盯上线，翻回来才算成功
  } catch (e) {
    ElMessage.error('WOL 失败：' + e.message)
    waking.value = false
  }
}

const macRefreshing = ref(false)
async function refreshMac() {
  if (cfgDirty.value) { alert('有未保存的配置改动——先保存或放弃，再刷新 MAC，免得互相踩'); return }
  macRefreshing.value = true
  try {
    const r = await api.powerMacRefresh(props.hostId)
    let msg = r.changed ? `网卡 MAC 已更新：${r.old} → ${r.new}`
            : (r.old ? `存储值与现网卡一致：${r.new}` : `MAC 已实测填入：${r.new}`)
    if (r.wol_disabled) {
      msg += `\n\n⚠ 注意：该网卡 Wake-on 开关是关的（ethtool 显示 ${r.wol_flag}）——MAC 再对 WOL 也醒不来。\n在目标主机执行 ethtool -s <网卡> wol g（重启后失效，需 BIOS 或 systemd 持久化）`
    }
    alert(msg)
    await loadCfg()
  } catch (e) { alert('MAC 刷新失败：' + e.message) } finally { macRefreshing.value = false }
}

// 手动挂起/关机：不等窗口、不等空闲累计，但走后端同一条授权 + 审计路径
async function manualAction(action) {
  const name = props.hostLabel || props.hostId
  const label = action === 'suspend' ? '挂起（suspend）' : '关机（poweroff）'
  const impact = `当前状态 ${stateText(h)} · GPU 合计 ${h.gpu_total_w ?? '—'} W · 活跃会话 ${h.active_sessions ?? '—'} · 估算 ${h.est_w ?? '—'} W`
  const recover = action === 'suspend'
    ? '挂起后该主机上正在跑的推理请求与任务会被中断；恢复需在功耗页点【⚡ WOL 唤醒】（前提：该主机网卡/BIOS 已开 Wake-on-LAN），或按电源键。'
    : '关机比挂起更重：内存态全部丢失，只能 WOL 或按电源键恢复，引擎不会自启的话要手动拉起。'
  const first = `确认对 ${name} 立即${label}？\n\n影响面：${impact}\n\n${recover}`
  if (!confirm(first)) return
  if (action === 'poweroff' && !confirm(`再确认一次：${name} 真的要现在${label}吗？此操作不可撤销。`)) return
  actBusy.value = action
  try {
    await api.powerHostAction(props.hostId, action)
    ElMessage.info(`已发送${label}指令，正在等待 ${name} 下线…`)
    armPowerWatch(action)   // 保持菊花，盯 h.state 进 offline/suspended 才判成功
  } catch (e) {
    alert(`${label} 失败：${e.message}`)
    actBusy.value = ''
  }
}

async function loadRange() {
  const b = tBoundsNow()
  prBusy.value = true
  prErr.value = ''
  try {
    const d = await api.powerRange(props.hostId, b[0], b[1])
    prData.value = d
    prWin.value = d.window
  } catch (e) {
    prData.value = null
    prWin.value = null
    prErr.value = '统计失败：' + (e.message || e)
  } finally {
    prBusy.value = false
  }
}

const prBuckets = computed(() => (prData.value && prData.value.buckets) || [])
const prMax = computed(() => Math.max(1, ...prBuckets.value.map(b => b.wh)))
const prOffline = computed(() => {
  if (!prData.value || !prWin.value) return 0
  return Math.max(0, prWin.value[1] - prWin.value[0] - (prData.value.online_sec || 0))
})
// x 轴最多 ~16 个刻度，桶多则抽稀（柱子本身每个都在，tooltip 全覆盖）
const prTickEvery = computed(() => Math.max(1, Math.ceil(prBuckets.value.length / 16)))
function prTick(b) {
  const i = prBuckets.value.indexOf(b)
  if (i % prTickEvery.value) return ''
  const d = new Date(b.ts * 1000)
  if (prData.value && prData.value.granularity === 'day') {
    return (d.getMonth() + 1) + '/' + String(d.getDate()).padStart(2, '0')
  }
  return String(d.getHours()).padStart(2, '0')
}
function prBucketLbl(b) {
  const p = (n) => String(n).padStart(2, '0')
  const f = (d) => p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes())
  const gran = prData.value && prData.value.granularity
  const nominal = b.ts + (gran === 'day' ? 86400 : 3600)
  // 桶可被区间边界切短（如 7d 档首尾是不完整的天）：label 按实际统计段写，不谎称全天
  const lo = prWin.value ? Math.max(b.ts, prWin.value[0]) : b.ts
  const hi = prWin.value ? Math.min(nominal, prWin.value[1]) : nominal
  return f(new Date(lo * 1000)) + ' → ' + f(new Date(hi * 1000))
}
const prWinText = computed(() => {
  if (!prWin.value) return ''
  const p = (n) => String(n).padStart(2, '0')
  const f = (s) => {
    const d = new Date(s * 1000)
    return (d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes())
  }
  return f(prWin.value[0]) + ' → ' + f(prWin.value[1])
})
function nrDur(sec) {
  sec = Math.max(0, Math.round(sec || 0))
  const p = (n) => String(n).padStart(2, '0')
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60)
  // 「6h01m」挤成一坨是终端审美；KPI 大字号下要「6h 01m」的呼吸
  if (h) return h + 'h ' + p(m) + 'm'
  if (m) return m + 'm ' + p(sec % 60) + 's'
  return sec + 's'
}
// 区间可跨天：事件时刻带上日期，只有 HH:MM 会分不清哪天的动作
function nrHM(ts) {
  const d = new Date(ts * 1000)
  return String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0') +
    ' ' + String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0')
}

function startPolling() {
  if (timer) return
  timer = setInterval(loadAll, 15000)
}
function stopPolling() {
  if (timer) { clearInterval(timer); timer = null }
  // 切走 Tab 时发后观察也不能留：busy 状态复位，回来按真实 state 渲染
  if (powerWatchTimer) { clearInterval(powerWatchTimer); powerWatchTimer = null }
  waking.value = false
  actBusy.value = ''
}

async function load() {
  await Promise.all([loadAll(), loadCfg(), loadHistory(), loadRange()])
}

watch(() => props.active, (v) => {
  if (v) { load(); startPolling() } else {
    stopPolling()
    prData.value = null; prWin.value = null; prErr.value = ''
  }
})
onMounted(() => { if (props.active) load() })
onBeforeUnmount(() => {
  stopPolling()
  // 拖动窗口时监听挂在 window 上，卸载必须摘掉，否则切走 Tab 还在改 policy
  window.removeEventListener('pointermove', onWinMove)
  window.removeEventListener('pointerup', onWinUp)
})
</script>

<style scoped>
.power-tab { display: flex; flex-direction: column; gap: 16px; }
.card { padding: 18px 20px; transition: border-color .2s; }
.card:hover { border-color: var(--card-border-hover); }
.card h2 {
  font-size: 15px; margin: 0; color: var(--text);
  display: flex; align-items: center; gap: 8px;
}
.card h2::before {
  content: ''; width: 3px; height: 14px; background: var(--cyan);
  box-shadow: 0 0 6px var(--cyan); border-radius: 2px; flex: none;
}
.card-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; gap: 12px; flex-wrap: wrap; }
.dim { color: var(--text-faint); font-size: 12px; }
.mono { font-family: var(--mono, ui-monospace, monospace); }

/* 按钮 */
.btn {
  background: rgba(0, 229, 255, 0.12); color: var(--cyan); border: 1px solid var(--card-border);
  border-radius: 6px; font-size: 12px; padding: 6px 14px; cursor: pointer; font-family: inherit;
}
.btn:hover:not(:disabled) { background: rgba(0, 229, 255, 0.2); }
.btn:disabled { opacity: .5; cursor: default; }
.mini {
  background: transparent; color: var(--text-dim); border: 1px solid var(--card-border);
  border-radius: 5px; font-size: 11px; padding: 3px 9px; cursor: pointer; font-family: inherit;
}
.mini:hover:not(:disabled) { color: var(--cyan); border-color: var(--card-border-hover); }
.mini:disabled { opacity: .5; cursor: default; }
/* 发指令后的进行中态：菊花转 + 主题色高亮。busy 不许变淡——淡掉的菊花像卡死 */
.spin {
  display: inline-block;
  width: 11px;
  height: 11px;
  margin-right: 4px;
  border: 1.5px solid currentColor;
  border-right-color: transparent;
  border-radius: 50%;
  animation: pwr-spin 0.8s linear infinite;
}
.mini.busy, .mini.busy:disabled, .btn.busy, .btn.busy:disabled { opacity: 1; cursor: progress; }
.mini.busy { color: var(--cyan); border-color: rgba(0, 229, 255, 0.55); }
.btn.warn-btn.busy { background: rgba(255, 197, 61, 0.22); }
.btn.danger.busy { background: rgba(255, 77, 79, 0.22); }
@keyframes pwr-spin { to { transform: rotate(360deg); } }

/* 主机卡 */
.hhead { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.est { font-size: 16px; font-weight: 700; color: var(--cyan); }
.hgrid { display: grid; grid-template-columns: minmax(280px, 1fr) 2fr; gap: 18px; }
@media (max-width: 900px) { .hgrid { grid-template-columns: 1fr; } }
.hstate { display: flex; flex-direction: column; gap: 10px; }
.hrow { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; font-size: 13px; color: var(--text-dim); }
.hrow b { color: var(--text); }
.cond { display: flex; flex-wrap: wrap; gap: 8px; }
/* 功耗构成条：左列留白的填充物——拆解式与顶部估算式同口径 */
.pw-comp { display: flex; flex-direction: column; gap: 6px; margin-top: 2px; }
.pw-comp-head { display: flex; justify-content: space-between; align-items: baseline; font-size: 11px; }
.pw-comp-head b { color: var(--text); font-size: 12px; }
.pw-comp-bar { display: flex; height: 14px; border-radius: 7px; overflow: hidden; background: var(--inset-bg); }
.pw-comp-bar i { min-width: 2px; }
.pw-comp-bar .s-base { background: var(--text-faint); opacity: 0.55; }
.pw-comp-bar .s-cpu { background: var(--amber); opacity: 0.8; }
.pw-comp-bar .s-gpu { background: var(--green); opacity: 0.75; }
.pw-comp-legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 11px; color: var(--text-dim); }
.pw-comp-legend b { color: var(--text); font-weight: 500; }
.pw-comp-legend .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 5px; }
.pw-comp-legend .dot.base { background: var(--text-faint); opacity: 0.7; }
.pw-comp-legend .dot.cpu { background: var(--amber); }
.pw-comp-legend .dot.gpu { background: var(--green); }
.citem {
  display: inline-flex; align-items: center; gap: 5px; font-size: 11px;
  border: 1px solid var(--card-border); border-radius: 10px; padding: 2px 9px; color: var(--text-dim);
}
.citem i { width: 6px; height: 6px; border-radius: 50%; background: var(--text-faint); }
.citem.y { color: var(--green); border-color: rgba(0, 255, 157, 0.3); }
.citem.y i { background: var(--green); box-shadow: 0 0 5px var(--green); }
.citem.err { color: var(--amber); border-color: rgba(255, 197, 61, 0.4); }
.citem.err i { background: var(--amber); }

/* 趋势 */
.htrend { display: flex; flex-direction: column; gap: 6px; }
.trend-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
/* 统一时间带：一页一个时间入口，置顶 */
.time-bar {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  margin: 0 0 12px; padding: 8px 12px;
  border: 1px solid var(--card-border); border-radius: 9px; background: var(--inset-bg);
}
.time-bar .win-switch { margin-left: 0; }
.tb-label { font-size: 12px; color: var(--text-dim); font-weight: 600; }
.tb-range { margin-left: auto; font-size: 11px; }

/* 判决条：整张卡的颜色由它决定（生效有色 / 停用全灰） */
.verdict {
  display: flex; align-items: center; gap: 12px; margin: 0 0 14px; padding: 11px 14px;
  border: 1px solid var(--card-border); border-radius: 9px; background: var(--inset-bg);
}
.verdict .v-led { width: 10px; height: 10px; border-radius: 50%; flex: none; background: var(--text-faint); }
.verdict .v-main { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.verdict .v-main b { font-size: 15px; }
.verdict .v-main em { font-style: normal; font-size: 12px; line-height: 1.6; color: var(--text-dim); }
.verdict .v-side { margin-left: auto; flex: none; display: flex; flex-direction: column; gap: 2px; text-align: right; }
.verdict .v-k { font-size: 11px; color: var(--text-faint); }
.verdict .v-side b { font-size: 13px; color: var(--text); }
.verdict.armed { border-color: rgba(0, 229, 255, 0.45); background: rgba(0, 229, 255, 0.08); }
.verdict.armed .v-led { background: var(--cyan); box-shadow: 0 0 10px var(--cyan); }
.verdict.armed .v-main b, .verdict.armed .v-side b { color: var(--cyan); }
.verdict.wait { border-color: rgba(0, 229, 255, 0.22); background: rgba(0, 229, 255, 0.04); }
.verdict.wait .v-led { background: rgba(0, 229, 255, 0.55); }
.verdict.tooth { border-color: rgba(255, 197, 61, 0.4); background: rgba(255, 197, 61, 0.07); }
.verdict.tooth .v-led { background: var(--amber); box-shadow: 0 0 8px rgba(255, 197, 61, 0.6); }
.verdict.tooth .v-main b, .verdict.tooth .v-side b { color: var(--amber); }
.verdict.off .v-main b, .verdict.off .v-main em, .verdict.off .v-side b { color: var(--text-faint); }
.verdict.bad { border-color: rgba(255, 93, 93, 0.45); background: rgba(255, 93, 93, 0.07); }
.verdict.bad .v-led { background: #ff5d5d; box-shadow: 0 0 8px rgba(255, 93, 93, 0.6); }
.verdict.bad .v-main b { color: #ff8585; }
.policy { border-left: 3px solid var(--card-border); }
.policy.st-armed { border-left-color: var(--cyan); }
.policy.st-wait { border-left-color: rgba(0, 229, 255, 0.45); }
.policy.st-tooth { border-left-color: var(--amber); }
.policy.st-bad { border-left-color: #ff5d5d; }
.dirty-dot { color: var(--amber); font-size: 12px; }
.saved-at { font-size: 11px; }
.btn.primary { background: rgba(0, 229, 255, 0.16); color: var(--cyan); border-color: rgba(0, 229, 255, 0.45); }
.btn.primary:hover:not(:disabled) { background: rgba(0, 229, 255, 0.26); }

/* 停用 = 全灰：时间表与表单一起失去颜色，只有总开关保持有色（它是唯一能翻盘的控件） */
.tl-wrap.dimmed, .pform.dimmed { filter: grayscale(1); opacity: 0.5; }

/* 总开关：整张卡最大的一颗 */
.master {
  display: flex; align-items: center; gap: 14px; margin: 0 0 16px; padding: 12px 14px;
  border: 1px solid var(--card-border); border-radius: 9px; background: var(--inset-bg); cursor: pointer;
}
.master.on { border-color: rgba(0, 229, 255, 0.4); }
.master .m-txt { display: flex; flex-direction: column; gap: 3px; }
.master .m-txt b { font-size: 14px; color: var(--text); }
.master .m-txt em { font-style: normal; font-size: 12px; line-height: 1.6; }
.master .m-state {
  margin-left: auto; flex: none; font-size: 11px; padding: 3px 10px; border-radius: 999px;
  border: 1px solid var(--card-border); color: var(--text-faint);
}
.master.on .m-state { color: var(--cyan); border-color: rgba(0, 229, 255, 0.45); background: rgba(0, 229, 255, 0.1); }
/* 用 scale 放大，不去改 EP 内部几何（版本稳、点击热区同步放大） */
.master :deep(.el-switch) { transform: scale(1.35); transform-origin: left center; margin: 0 8px 0 2px; }
.master :deep(.el-switch), .sw-row :deep(.el-switch) { --el-switch-on-color: var(--cyan); --el-switch-off-color: rgba(143, 163, 200, 0.28); }
.sw-row :deep(.el-switch) { transform: scale(1.15); transform-origin: left center; }

/* 24 小时生效时间轴 */
.tl-wrap { display: flex; flex-direction: column; gap: 5px; margin-bottom: 16px; }
.tl-title { display: flex; justify-content: space-between; gap: 10px; font-size: 12px; color: var(--text-dim); flex-wrap: wrap; }
.tl {
  display: flex; gap: 2px; height: 30px; padding: 3px; position: relative; margin-top: 16px;
  background: var(--inset-bg); border: 1px solid var(--card-border); border-radius: 7px;
  cursor: crosshair;            /* 按住就能划窗口 */
  touch-action: none;           /* 触屏上拖动别被浏览器当成滚页吃掉 */
}
.tl .cell { flex: 1; border-radius: 3px; background: rgba(143, 163, 200, 0.10); }
.tl .cell.on { background: rgba(0, 229, 255, 0.34); box-shadow: inset 0 0 0 1px rgba(0, 229, 255, 0.65); }
.tl .cell.wait { background: rgba(0, 229, 255, 0.10); box-shadow: inset 0 0 0 1px rgba(0, 229, 255, 0.30); }
.tl .cell.tooth { background: rgba(255, 197, 61, 0.22); box-shadow: inset 0 0 0 1px rgba(255, 197, 61, 0.45); }
.tl .cell.off { background: rgba(143, 163, 200, 0.10); box-shadow: inset 0 0 0 1px rgba(143, 163, 200, 0.25); }
.tl .now {
  position: absolute; top: 1px; bottom: 1px; width: 2px;
  background: var(--amber); box-shadow: 0 0 7px var(--amber); pointer-events: none;
}
.tl .now-lab {
  position: absolute; top: -15px; transform: translateX(-50%);
  font-size: 10px; color: var(--amber); white-space: nowrap; pointer-events: none;
}
/* 窗口起止把手：条上 4px，命中区左右各外扩 6px（不然 4px 根本按不准） */
.tl .hd {
  position: absolute; top: -3px; bottom: -3px; width: 4px; margin-left: -2px; z-index: 3;
  background: var(--cyan); border-radius: 2px; cursor: ew-resize;
  box-shadow: 0 0 6px rgba(0, 229, 255, 0.55);
}
.tl .hd::after { content: ''; position: absolute; left: -6px; right: -6px; top: -3px; bottom: -3px; }
.tl .hd:hover { background: #fff; }
.tl-wrap.dragging { user-select: none; }
.tl-wrap.dragging .tl { cursor: grabbing; }
.tl-note { margin: 0; font-size: 11px; }
.tl-x { display: flex; justify-content: space-between; font-size: 10px; color: var(--text-faint); }
.tl-ctl { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.pre-btn {
  background: transparent; color: var(--text-dim); border: 1px solid var(--card-border);
  border-radius: 5px; font-size: 11px; padding: 2px 9px; cursor: pointer; font-family: inherit;
}
.pre-btn:hover { color: var(--text); border-color: var(--card-border-hover); }
.pre-btn.on { color: var(--cyan); border-color: rgba(0, 229, 255, 0.5); background: rgba(0, 229, 255, 0.1); }
.prec { display: flex; flex-direction: column; gap: 9px; }
.prec label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--text-dim); }
.prec em { font-size: 11px; font-style: normal; line-height: 1.5; }
.prec :deep(.el-time-select) { width: 100%; }
.tl-legend { display: flex; gap: 14px; flex-wrap: wrap; }
.tl-legend b { color: var(--amber); }
.lg { display: inline-flex; align-items: center; gap: 6px; font-size: 11px; color: var(--text-dim); }
.lg i { width: 10px; height: 10px; border-radius: 3px; display: inline-block; }
.lg-on { background: rgba(0, 229, 255, 0.34); box-shadow: inset 0 0 0 1px rgba(0, 229, 255, 0.65); }
.lg-wait { background: rgba(0, 229, 255, 0.10); box-shadow: inset 0 0 0 1px rgba(0, 229, 255, 0.30); }
.lg-tooth { background: rgba(255, 197, 61, 0.22); box-shadow: inset 0 0 0 1px rgba(255, 197, 61, 0.45); }
.lg-off { background: rgba(143, 163, 200, 0.10); box-shadow: inset 0 0 0 1px rgba(143, 163, 200, 0.25); }
.lg-no { background: rgba(143, 163, 200, 0.10); }
.idle-bar { display: flex; align-items: center; gap: 10px; margin-top: 4px; font-size: 11px; color: var(--text-dim); }
.ib-track { flex: 1; max-width: 520px; height: 6px; border-radius: 999px; background: var(--inset-bg); border: 1px solid var(--card-border); overflow: hidden; }
.idle-bar.none .ib-track { opacity: .45; }
.ib-fill { height: 100%; border-radius: 999px; background: linear-gradient(90deg, rgba(0, 229, 255, 0.45), var(--cyan)); transition: width .4s; }
.ib-fill.hit { background: var(--amber); }

/* 预设 */
.presets { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-bottom: 12px; }
.presets button {
  background: transparent; color: var(--text-dim); border: 1px solid var(--card-border);
  border-radius: 5px; font-size: 11px; padding: 3px 10px; cursor: pointer; font-family: inherit;
}
.presets button:hover { color: var(--text); border-color: var(--card-border-hover); }
.presets button.on { color: var(--cyan); border-color: rgba(0, 229, 255, 0.5); background: rgba(0, 229, 255, 0.1); }
.presets .sep { margin-left: 10px; }

/* 夜间报告（本机）：KPI + 13h 分解条 + 每小时能耗柱图 + 事件轨，不再贴 Markdown */
.nr { margin-top: 14px; display: flex; flex-direction: column; gap: 14px; }
.nr-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 10px; }
.nr-kpi {
  display: flex; flex-direction: column; gap: 2px; padding: 10px 12px;
  border: 1px solid var(--card-border); border-radius: 9px; background: var(--inset-bg);
}
.nr-kpi .nr-v {
  /* 大数字不进 mono 栈：等宽终端味 + h/m 小写糊在一起就是「丑」的根源。
     系统 sans + 等宽数字（跳字不抖），单位独立成弱视觉的尾巴 */
  font-size: 21px; font-weight: 650; color: var(--text);
  font-variant-numeric: tabular-nums; letter-spacing: 0; line-height: 1.3;
}
.nr-kpi .nr-unit { font-size: 11px; font-weight: 500; color: var(--text-dim); margin-left: 4px; }
.nr-kpi .nr-k { font-size: 11px; color: var(--text-dim); }
.nr-kpi.big .nr-v { font-size: 29px; color: var(--cyan); }
.nr-kpi.idle .nr-v { color: var(--green); }
.nr-kpi.busy .nr-v { color: var(--amber); }
.nr-split { display: flex; flex-direction: column; gap: 6px; }
.nr-bar { display: flex; height: 12px; border-radius: 6px; overflow: hidden; background: var(--inset-bg); }
.nr-bar .seg { min-width: 2px; }
.nr-bar .seg.idle { background: var(--green); opacity: 0.75; }
.nr-bar .seg.busy { background: var(--amber); opacity: 0.8; }
.nr-bar .seg.off { background: var(--text-faint); opacity: 0.35; }
.nr-legend { display: flex; gap: 16px; font-size: 11px; color: var(--text-dim); }
.nr-legend .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 5px; }
.nr-legend .dot.idle { background: var(--green); }
.nr-legend .dot.busy { background: var(--amber); }
.nr-legend .dot.off { background: var(--text-faint); }
.nr-chart-title { font-size: 12px; color: var(--text-dim); letter-spacing: 1px; }
/* 每小时能耗竖柱：纯 CSS 13 根立条（无采样桶=虚线洞，不依赖 echarts） */
.nr-cols { display: flex; align-items: stretch; gap: 6px; height: 168px; }
.nr-col { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: flex-end; gap: 3px; min-width: 0; }
.nr-col-v { font-size: 10px; color: var(--text-faint); }
.nr-col-bar { width: 100%; max-width: 40px; background: var(--cyan); opacity: 0.8; border-radius: 3px 3px 0 0; min-height: 3px; }
.nr-col-bar.hole { background: transparent; border: 1px dashed var(--text-faint); opacity: 0.35; min-height: 16px; border-bottom: none; }
.nr-col-x { font-size: 10px; color: var(--text-dim); padding-top: 4px; border-top: 1px solid var(--card-border); width: 100%; text-align: center; }
.nr-events { display: flex; flex-direction: column; gap: 6px; }
.nr-ev { display: flex; align-items: baseline; gap: 10px; font-size: 12px; color: var(--text-dim); }
.nr-ev-t {
  font-size: 11px; padding: 1px 8px; border-radius: 4px; white-space: nowrap;
  border: 1px solid var(--card-border); color: var(--text);
}
.nr-ev-t.k-power-suspend, .nr-ev-t.k-power-poweroff { color: var(--amber); border-color: rgba(255, 197, 61, 0.4); }
.nr-ev-t.k-power-wake { color: var(--green); border-color: rgba(0, 255, 157, 0.4); }
.nr-ev-t.k-power-idle-start { color: var(--cyan); border-color: rgba(0, 229, 255, 0.4); }
.nr-ev-m { line-height: 1.5; }
.nr-note { font-size: 11px; line-height: 1.6; }

/* 策略表单：三个问题 = 三个分组，不再是一排 auto-fill 的字段汤 */
.pform { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 12px; }
.pgroup {
  display: flex; flex-direction: column; gap: 10px; padding: 12px 14px;
  border: 1px solid var(--card-border); border-radius: 9px; background: var(--inset-bg);
}
.pg-head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; padding-bottom: 8px; border-bottom: 1px solid var(--card-border); }
.pg-head b { font-size: 13px; color: var(--text); }
.pg-head em { font-style: normal; font-size: 11px; }
.pg-body { display: flex; flex-direction: column; gap: 10px; }
.pg-body label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--text-dim); }
.pg-body label.off { opacity: 0.45; }
.pg-body label.sw-row, .cfg-foot label.sw-row { display: flex; flex-direction: row; align-items: center; gap: 12px; cursor: pointer; }
.pg-body .s-txt, .cfg-foot .s-txt { display: flex; flex-direction: column; gap: 2px; max-width: 620px; }
.pg-body .s-txt b, .cfg-foot .s-txt b { font-size: 13px; color: var(--text); }
.pg-body .s-txt em, .cfg-foot .s-txt em { font-style: normal; font-size: 11px; line-height: 1.5; }
.auth-line { display: flex; flex-direction: column; gap: 3px; padding: 8px 10px; border-radius: 7px; border: 1px solid var(--card-border); }
.auth-line b { font-size: 12px; }
.auth-line em { font-style: normal; font-size: 11px; line-height: 1.6; color: var(--text-dim); }
.auth-line.ok { border-color: rgba(0, 255, 157, 0.3); background: rgba(0, 255, 157, 0.06); }
.auth-line.ok b { color: var(--green); }
.auth-line.no { border-color: rgba(255, 197, 61, 0.35); background: rgba(255, 197, 61, 0.06); }
.auth-line.no b { color: var(--amber); }
.presets { margin-bottom: 0; }
/* 授权状态胶囊：把「有没有放行自动动作」写成可读结论，而不是一个 13px 的原生勾 */
.sw-state { flex: none; font-size: 11px; padding: 3px 10px; border-radius: 999px; border: 1px solid var(--card-border); color: var(--text-faint); }
.sw-state.ok { color: var(--green); border-color: rgba(0, 255, 157, 0.35); background: rgba(0, 255, 157, 0.08); }
input[type='number'], input[type='text'] {
  background: var(--inset-bg); border: 1px solid var(--card-border); border-radius: 6px;
  padding: 6px 8px; font-size: 13px; color: var(--text); font-family: inherit;
}
input:focus { outline: none; border-color: var(--card-border-hover); }
.pf-note { font-size: 11px; line-height: 1.7; margin: 0; }
.warn-text { color: var(--amber); }

/* EP 控件在本主题下的贴合（EP 变量已由 ctl-theme.css 统一，这里只调尺寸） */
.pg-body :deep(.el-select), .pg-body :deep(.el-time-select) { width: 100%; }
/* EP 2.9 的 select 外壳是 .el-select__wrapper（旧规则只写 .el-input__wrapper，一直没命中，
   导致这几个下拉在暗色主题下发灰、跟卡片不是一个底色） */
.pform :deep(.el-select__wrapper), .prec :deep(.el-select__wrapper) {
  background: var(--inset-bg); box-shadow: 0 0 0 1px var(--card-border) inset; min-height: 32px; border-radius: 6px;
}
.pform :deep(.el-select__wrapper.is-focused), .prec :deep(.el-select__wrapper.is-focused) { box-shadow: 0 0 0 1px var(--cyan) inset; }
.pform :deep(.el-select__wrapper.is-disabled), .prec :deep(.el-select__wrapper.is-disabled) { background: transparent; box-shadow: 0 0 0 1px var(--card-border) inset; }
.pform :deep(.el-select__selected-item), .prec :deep(.el-select__selected-item) { color: var(--text); font-size: 13px; }
.pform :deep(.el-select__placeholder), .prec :deep(.el-select__placeholder) { color: var(--text-faint); }

/* 手动操作：紧贴策略卡，避免"按钮在哪"的寻宝游戏 */
.manual {
  display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap;
  margin-top: 16px; padding-top: 12px; border-top: 1px dashed var(--card-border);
}
.manual-label { display: flex; flex-direction: column; gap: 3px; font-size: 13px; color: var(--text); }
.manual-label em { font-style: normal; max-width: 620px; line-height: 1.6; }
.manual-btns { display: flex; gap: 8px; flex: none; }
.btn.warn-btn { background: rgba(255, 197, 61, 0.12); color: var(--amber); }
.btn.warn-btn:hover:not(:disabled) { background: rgba(255, 197, 61, 0.2); }
.btn.danger { background: rgba(255, 93, 93, 0.12); color: var(--red, #ff5d5d); border-color: rgba(255, 93, 93, 0.35); }
.btn.danger:hover:not(:disabled) { background: rgba(255, 93, 93, 0.2); color: #ff8585; }

/* 夜间功耗报告：说明 + 生成时刻 + 「设太早会缺一截」的实时警告 */
.adv-report { display: flex; flex-direction: column; gap: 8px; padding-bottom: 10px; }
.ar-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.ar-row b { font-size: 13px; color: var(--text); }
.ar-why { margin: 0; font-size: 12px; line-height: 1.65; }
.ar-why b { color: var(--text); }

/* 主机级配置 */
.cfg { margin-top: 14px; border-top: 1px dashed var(--card-border); padding-top: 10px; }
.cfg summary { font-size: 12px; color: var(--text-dim); cursor: pointer; user-select: none; }
.cfg summary:hover { color: var(--cyan); }
.cfg-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); gap: 10px 16px; margin-top: 12px; }
.cfg-grid label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--text-dim); }
/* WOL MAC 行：输入框 + 【刷新 MAC】按钮并排，按钮不抢输入框宽度 */
.mac-row { display: flex; gap: 6px; align-items: center; }
.mac-row input { flex: 1; min-width: 0; }
.mac-row .btn.sm { flex: none; padding: 4px 8px; font-size: 11px; }
.cfg-foot { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-top: 14px; flex-wrap: wrap; }
.cfg-foot-btns { display: flex; gap: 8px; align-items: center; }

/* 报告 */
/* 功耗分析：时间区间快捷档（与历史趋势同款控件语言）+ 自定义 datetimerange */
.pr-head { flex-wrap: wrap; gap: 10px; }
.win-switch { display: inline-flex; gap: 4px; margin-left: auto; }.win-switch button {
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
/* el-date-picker 根节点不带 scoped 属性，必须 :deep() 从父级穿透（同 HostDetailView 的坑） */
.time-bar :deep(.el-date-editor--datetimerange) { flex: none; width: 300px; max-width: 300px; --el-date-editor-width: 300px; }
.time-bar :deep(.el-range-input) { font-size: 12px; }
.pr-win { font-size: 11px; margin: 2px 0 6px; }

/* 审计时间轴（SVG 泳道）：一类一色，实心=发生，空心=反向/中性事件 */
.audtl { margin: 2px 0 12px; }
.audtl-cap { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; font-size: 11px; margin-bottom: 2px; }
.audtl-key { display: inline-flex; align-items: center; gap: 5px; color: var(--text-dim); }
.audtl-key i { width: 9px; height: 9px; display: inline-block; }
.audtl-key .k-idle { border-radius: 50%; background: var(--cyan); }
.audtl-key .k-idle-o { border-radius: 50%; border: 1.5px solid var(--cyan); }
.audtl-key .k-susp { border-radius: 2px; background: var(--amber); }
.audtl-key .k-off { border-radius: 2px; background: var(--red); }
.audtl-key .k-wake { border-radius: 50%; background: var(--green); }
.audtl-key .k-cfg { border-radius: 50%; background: var(--text-faint); }
.audtl-svg { width: 100%; height: auto; display: block; }
.audtl-grid { stroke: var(--card-border); stroke-width: 1; }
.audtl-base { stroke: rgba(143, 163, 200, 0.14); stroke-width: 1; }
.audtl-lane { fill: var(--text-dim); font-size: 12px; }
.audtl-tick { fill: var(--text-faint); font-size: 10px; }
.audtl-svg circle, .audtl-svg rect { cursor: pointer; }
.audtl-svg circle:hover, .audtl-svg rect:hover { stroke: #fff; stroke-width: 1; }
.tl-idle { fill: var(--cyan); opacity: 0.85; }
.tl-idle-o { fill: rgba(0, 229, 255, 0.08); stroke: var(--cyan); stroke-width: 1.4; }
.tl-amber { fill: var(--amber); opacity: 0.9; }
.tl-amber-o { fill: rgba(255, 197, 61, 0.08); stroke: var(--amber); stroke-width: 1.4; }
.tl-red { fill: var(--red); opacity: 0.9; }
.tl-green { fill: var(--green); opacity: 0.9; }
.tl-dim { fill: var(--text-faint); opacity: 0.8; }

/* 审计表 */
.aud-bar { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin: 0 0 8px; font-size: 12px; }
.aud-size { display: inline-flex; align-items: center; gap: 4px; color: var(--text-dim); }
.aud-size select {
  background: var(--card-inset); color: var(--text); border: 1px solid var(--border);
  border-radius: 4px; padding: 2px 4px; font: inherit;
}
.aud-nav { display: inline-flex; gap: 4px; margin-left: auto; }
.aud-nav button {
  background: var(--card-inset); color: var(--text); border: 1px solid var(--border);
  border-radius: 4px; padding: 3px 8px; font: inherit; cursor: pointer;
}
.aud-nav button:hover:not(:disabled) { border-color: var(--accent); color: var(--accent); }
.aud-nav button:disabled { opacity: .4; cursor: default; }
.tbl { width: 100%; border-collapse: collapse; font-size: 12px; }
.tbl th {
  text-align: left; color: var(--text-faint); font-weight: 500; padding: 6px 10px;
  border-bottom: 1px solid var(--card-border);
}
.tbl td { padding: 6px 10px; border-bottom: 1px solid rgba(143, 163, 200, 0.08); color: var(--text-dim); }
.tbl tr:hover td { background: var(--card-inset); }
</style>
