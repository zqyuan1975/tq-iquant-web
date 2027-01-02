<template>
  <div class="ie-page">
    <div class="ie-head">
      <div>
        <h2>指数增强 · ETF 核心 + hybrid 卫星</h2>
        <p class="ie-sub">卫星腿走既有真实回测主链路（备选股池 / TQ 公式 / PIT / hybrid 退出），核心 ETF 按目标权重 T 日收盘决策、T+1 开盘无前视再平衡。</p>
      </div>
      <button class="btn btn-primary" data-test="ie-config-new" @click="openConfig()">新建指增配置</button>
    </div>

    <div v-if="error" class="ie-error" data-test="ie-error">{{ error }}</div>
    <div v-if="warnings.length" class="ie-warn" data-test="ie-warnings">
      {{ warnings.join('；') }}
    </div>

    <!-- 讨论定稿四档预设 -->
    <section class="ie-card ie-presets" data-test="ie-preset-panel">
      <div class="ie-preset-head">
        <div>
          <div class="ie-card-title" style="margin-bottom:4px">建议四档 · 核心 ETF : 公式1动态卫星</div>
          <p class="ie-hint">
            {{ presetCategory?.default_etf || '512500.SH' }} 核心（daily 再平衡防漂移）+
            {{ presetCategory?.name || '中证500' }} 基准 + hybrid 卫星；档位来自研究风险预算（docs/plans/0024 §7.4，TE≤5%），线上真实表现以批量回测对比为准。
          </p>
          <p class="ie-hint" data-test="ie-catalog-note">{{ catalog?.note || '价格指数基准（不含分红再投）；ETF 后复权含分红，主动收益含股息差。' }}</p>
        </div>
        <div class="ie-preset-actions">
          <label class="ie-inline-label">指增指数类别
            <select v-model="presetIndexCode" data-test="ie-preset-index" @change="reloadPresets()">
              <option v-for="c in categories" :key="c.index_code" :value="c.index_code">
                {{ c.name }}（{{ c.default_etf }}）
              </option>
            </select>
          </label>
          <label class="ie-inline-label">卫星组合
            <select v-model.number="deployPortfolioId" data-test="ie-deploy-ps">
              <option v-for="p in portfolios" :key="p.id" :value="p.id">{{ p.name }}</option>
            </select>
          </label>
          <button class="btn btn-primary" data-test="ie-deploy-presets" :disabled="deploying" @click="deployPresets">
            {{ deploying ? '部署中…' : '一键部署四档' }}
          </button>
        </div>
      </div>
      <div class="ie-preset-grid">
        <div v-for="p in presets" :key="p.tier" class="ie-preset-card" :class="{ ready: deployedTiers.has(p.tier) }"
             data-test="ie-preset-card">
          <div class="ie-preset-top">
            <strong>{{ p.tier }}</strong>
            <span class="ie-preset-state">{{ deployedTiers.has(p.tier) ? '已部署' : '待部署' }}</span>
          </div>
          <div class="ie-preset-sub">核心 {{ (p.core_weight * 100).toFixed(0) }}% / 卫星 {{ ((1 - p.core_weight) * 100).toFixed(0) }}% · {{ p.rebalance_mode }}</div>
          <div class="ie-preset-ref">{{ PRESET_RESEARCH[p.tier] || '' }}</div>
        </div>
      </div>
    </section>

    <div class="ie-grid">
      <!-- 配置列表 -->
      <section class="ie-card">
        <div class="ie-card-title">组合配置 <span class="ie-count">{{ sortedConfigs.length }}</span></div>
        <div v-if="!sortedConfigs.length" class="ie-empty">暂无配置，点击右上角新建</div>
        <div v-for="c in sortedConfigs" :key="c.id" class="ie-config-row" :class="{ active: selectedConfigId === c.id }"
             data-test="ie-config-row" @click="selectedConfigId = c.id">
          <div class="ie-row-main">
            <strong>{{ c.name }}</strong>
            <span class="ie-tag ie-tier">{{ tierOf(c.core_weight) }}</span>
            <span class="ie-tag">{{ c.etf_code }} · 核心 {{ (c.core_weight * 100).toFixed(0) }}%</span>
            <span class="ie-tag">{{ c.rebalance_mode }} · 卫星 {{ c.satellite_exit_mode }}/{{ c.satellite_time_stop_bars ?? '—' }}日</span>
            <span v-if="c.satellite_params && Object.keys(c.satellite_params).length" class="ie-tag ie-custom" :title="JSON.stringify(c.satellite_params)">卫星参数已覆盖</span>
            <span v-if="c.enabled === false" class="ie-tag ie-off">已停用</span>
          </div>
          <div class="ie-row-actions" @click.stop>
            <button class="btn btn-sm" @click="openConfig(c)">编辑</button>
            <button class="btn btn-sm" data-test="ie-toggle-enabled" @click="toggleEnabled(c)">{{ c.enabled === false ? '启用' : '停用' }}</button>
            <button class="btn btn-sm ie-danger" @click="removeConfig(c)">删除</button>
          </div>
        </div>
        <details v-if="disabledConfigs.length" class="ie-disabled" data-test="ie-disabled-configs">
          <summary>已停用配置（{{ disabledConfigs.length }}）</summary>
          <div v-for="c in disabledConfigs" :key="c.id" class="ie-config-row">
            <div class="ie-row-main">
              <strong>{{ c.name }}</strong>
              <span class="ie-tag ie-off">已停用</span>
            </div>
            <div class="ie-row-actions" @click.stop>
              <button class="btn btn-sm" data-test="ie-enable-config" @click="toggleEnabled(c)">启用</button>
            </div>
          </div>
        </details>
      </section>

      <!-- 运行编排 -->
      <section class="ie-card">
        <div class="ie-card-title">发起指增回测</div>
        <div class="ie-form">
          <label>配置
            <select v-model="selectedConfigId" data-test="ie-config-select">
              <option :value="null">请选择配置</option>
              <option v-for="c in configs" :key="c.id" :value="c.id">{{ c.name }}</option>
            </select>
          </label>
          <div class="ie-inline">
            <label>开始日期<input v-model="runForm.start_date" type="date" data-test="ie-start" /></label>
            <label>结束日期<input v-model="runForm.end_date" type="date" data-test="ie-end" /></label>
          </div>
          <button class="btn btn-primary" :disabled="running || batchRunning || !selectedConfigId" data-test="ie-run" @click="submitRun">
            {{ running ? '编排运行中（卫星回测 + 核心合成）…' : '运行当前配置' }}
          </button>
          <button class="btn" :disabled="running || batchRunning || !presetConfigIds.length" data-test="ie-run-batch" @click="submitBatch">
            {{ batchRunning ? '四档编排中（首档算卫星，其余复用）…' : '批量运行四档（共享卫星腿）' }}
          </button>
          <p class="ie-hint">卫星回测与现有回测共用并发锁与全部风控闸门；四档同窗口共享一次卫星回测（复用真实 BacktestRecord），其余仅做核心合成。</p>
        </div>
      </section>
    </div>

    <!-- 四档对比（最近一次批量运行） -->
    <section v-if="batchResults.length" class="ie-card" data-test="ie-compare-panel">
      <div class="ie-card-title">四档对比 <span class="ie-count">{{ batchResults[0]?.start_date }} ~ {{ batchResults[0]?.end_date }}</span>
        <span class="ie-hint" style="margin-left:12px">线上真实回测口径（PIT + 真实撮合 + 风控）；四档共享同一卫星腿记录，仅核心权重不同，与研究探针试算不可直接类比</span>
      </div>
      <div class="ie-table-wrap"><table class="ie-table">
        <thead><tr><th>档位</th><th>状态</th><th>累计收益</th><th>基准累计</th><th>主动年化</th><th>TE</th><th>IR</th><th>Beta</th><th>超额最大回撤</th><th>卫星记录</th></tr></thead>
        <tbody>
          <tr v-for="r in batchResults" :key="r.id">
            <td><strong>{{ r.config_snapshot?.tier || tierOf(r.config_snapshot?.core_weight) }}</strong></td>
            <td><span :class="r.status === 'completed' ? 'ie-ok' : 'ie-bad'">{{ r.status === 'completed' ? '完成' : r.status === 'failed' ? '失败' : r.status }}</span></td>
            <td :class="tone(r.metrics?.total_return)">{{ pctSigned(r.metrics?.total_return) }}</td>
            <td>{{ pctSigned(r.metrics?.benchmark_return) }}</td>
            <td :class="tone(r.metrics?.active_annual)">{{ pctSigned(r.metrics?.active_annual) }}</td>
            <td>{{ pct(r.metrics?.te_annual) }}</td>
            <td :class="tone(r.metrics?.ir_annual)">{{ num(r.metrics?.ir_annual, 3) }}</td>
            <td>{{ num(r.metrics?.beta, 3) }}</td>
            <td class="ie-down">{{ pct(r.metrics?.max_active_drawdown) }}</td>
            <td>{{ r.satellite_record_id ? `#${r.satellite_record_id}${r.metrics?.satellite_reused ? ' 复用' : ''}` : '—' }}</td>
          </tr>
        </tbody>
      </table></div>
    </section>

    <!-- 运行历史 -->
    <section class="ie-card">
      <div class="ie-card-title">运行记录 <span class="ie-count">{{ runs.length }}</span></div>
      <div v-if="!runs.length" class="ie-empty">暂无运行记录</div>
      <table v-else class="ie-table" data-test="ie-runs-table">
        <thead><tr><th>ID</th><th>档位</th><th>配置</th><th>区间</th><th>状态</th><th>年化收益</th><th>主动年化</th><th>TE</th><th>IR</th><th>卫星记录</th><th></th></tr></thead>
        <tbody>
          <tr v-for="r in runs" :key="r.id">
            <td>#{{ r.id }}</td>
            <td>{{ r.config_snapshot?.tier || tierOf(r.config_snapshot?.core_weight) || '—' }}</td>
            <td>{{ r.config_snapshot?.name || `配置 ${r.config_id}` }}</td>
            <td>{{ r.start_date }} ~ {{ r.end_date }}</td>
            <td><span :class="r.status === 'completed' ? 'ie-ok' : 'ie-bad'">{{ r.status === 'completed' ? '完成' : r.status === 'failed' ? '失败' : r.status }}</span></td>
            <td :class="tone(r.metrics?.annual_return)">{{ pct(r.metrics?.annual_return) }}</td>
            <td :class="tone(r.metrics?.active_annual)">{{ pct(r.metrics?.active_annual) }}</td>
            <td>{{ pct(r.metrics?.te_annual) }}</td>
            <td>{{ num(r.metrics?.ir_annual, 3) }}</td>
            <td>{{ r.satellite_record_id ? `#${r.satellite_record_id}` : '—' }}</td>
            <td><button class="btn btn-sm" data-test="ie-detail-open" @click="openRun(r.id)">详情</button></td>
          </tr>
        </tbody>
      </table>
    </section>

    <!-- 运行详情 -->
    <section v-if="detail" class="ie-card" data-test="ie-detail">
      <div class="ie-card-title">
        运行结果 #{{ detail.id }} · {{ detail.config_snapshot?.name }}
        <span class="ie-hint" style="margin-left:12px">{{ detail.start_date }} ~ {{ detail.end_date }}</span>
      </div>
      <div v-if="detail.status === 'failed'" class="ie-error">{{ detail.error || detail.error_message }}</div>
      <template v-else-if="m">
        <div class="ie-rel-panel" data-test="ie-relative-panel">
          <div class="ie-rel-head">
            <div>
              <div class="ie-rel-title">风险收益分析 · 相对收益口径</div>
              <div class="ie-hint">独立于「回测管理」的绝对收益视图；主口径基准 = {{ benchmarkText }}</div>
            </div>
            <span class="ie-rel-badge">主动年化 {{ pctSigned(m.active_annual) }} · IR {{ num(m.ir_annual, 3) }} · TE {{ pct(m.te_annual) }}</span>
          </div>

          <!-- 相对收益核心指标卡 -->
          <div class="ie-kpis" data-test="ie-kpis">
            <div class="ie-kpi"><span>累计超额</span><strong :class="tone(m.active_cumulative)">{{ pctSigned(m.active_cumulative) }}</strong></div>
            <div class="ie-kpi"><span>主动年化</span><strong :class="tone(m.active_annual)">{{ pctSigned(m.active_annual) }}</strong></div>
            <div class="ie-kpi"><span>信息比率 IR</span><strong :class="tone(m.ir_annual)">{{ num(m.ir_annual, 3) }}</strong></div>
            <div class="ie-kpi"><span>跟踪误差 TE</span><strong>{{ pct(m.te_annual) }}</strong></div>
            <div class="ie-kpi"><span>超额最大回撤</span><strong class="ie-down">{{ pct(m.max_active_drawdown) }}</strong></div>
            <div class="ie-kpi"><span>日均跟踪偏离</span><strong>{{ pct(m.mean_abs_active_daily) }}</strong></div>
            <div class="ie-kpi"><span>超额日胜率</span><strong>{{ pct(m.active_win_rate) }}</strong></div>
            <div class="ie-kpi"><span>Beta（对基准）</span><strong>{{ num(m.beta, 3) }}</strong></div>
          </div>

          <!-- 相对收益可视化：净值 / 超额净值 / 超额回撤 -->
          <div class="ie-charts">
            <div class="ie-chart-wrap">
              <div class="ie-chart-title">净值走势（起点归一 = 1）<span class="ie-hint">红线=指增组合 · 灰线={{ m.benchmark_index || detail.config_snapshot?.total_return_index || detail.config_snapshot?.benchmark_index }}</span></div>
              <svg viewBox="0 0 960 200" class="ie-chart" preserveAspectRatio="none" data-test="ie-nav-chart">
                <line x1="0" y1="100" x2="960" y2="100" stroke="var(--border)" stroke-dasharray="4 4" />
                <polyline :points="chartPath('nav')" fill="none" stroke="var(--red)" stroke-width="2.4" />
                <polyline :points="chartPath('bnav')" fill="none" stroke="var(--ink-faint)" stroke-width="1.6" />
              </svg>
            </div>
            <div class="ie-chart-wrap">
              <div class="ie-chart-title">超额净值（组合 ÷ 同口径基准，起点 = 1）<span class="ie-hint">红=正超额 · 绿=负超额</span></div>
              <svg viewBox="0 0 960 200" class="ie-chart" preserveAspectRatio="none" data-test="ie-excess-chart">
                <line x1="0" y1="100" x2="960" y2="100" stroke="var(--border)" stroke-dasharray="4 4" />
                <polyline :points="chartPath('excessNav')" fill="none" :stroke="excessNavTone" stroke-width="2.2" />
              </svg>
            </div>
            <div class="ie-chart-wrap">
              <div class="ie-chart-title">超额回撤（相对超额净值峰值）<span class="ie-hint">绿=超额回撤 · 峰值 {{ pct(m.max_active_drawdown) }}</span></div>
              <svg viewBox="0 0 960 160" class="ie-chart ie-chart-dd" preserveAspectRatio="none" data-test="ie-excess-dd-chart">
                <line x1="0" y1="16" x2="960" y2="16" stroke="var(--border)" stroke-dasharray="4 4" />
                <polygon :points="chartArea('excessDD')" fill="var(--green)" fill-opacity="0.18" />
                <polyline :points="chartPath('excessDD')" fill="none" stroke="var(--green)" stroke-width="1.8" />
              </svg>
            </div>
          </div>

          <!-- 指数增强标准口径分组指标表 -->
          <div class="ie-metrics-grid" data-test="ie-metric-table">
            <div class="ie-metric-block">
              <div class="ie-metric-head">收益类</div>
              <table class="ie-table"><tbody>
                <tr><td>累计收益</td><td :class="tone(m.total_return)">{{ pctSigned(m.total_return) }}</td></tr>
                <tr><td>基准累计</td><td>{{ pctSigned(m.benchmark_return) }}</td></tr>
                <tr><td>累计超额（算术差）</td><td :class="tone(m.active_cumulative)">{{ pctSigned(m.active_cumulative) }}</td></tr>
                <tr><td>年化收益</td><td :class="tone(m.annual_return)">{{ pctSigned(m.annual_return) }}</td></tr>
                <tr><td>基准年化</td><td>{{ pctSigned(m.benchmark_annual_return) }}</td></tr>
                <tr><td>主动年化</td><td :class="tone(m.active_annual)">{{ pctSigned(m.active_annual) }}</td></tr>
                <tr><td>超额日胜率</td><td>{{ pct(m.active_win_rate) }}</td></tr>
              </tbody></table>
            </div>
            <div class="ie-metric-block">
              <div class="ie-metric-head">风险类（相对口径）</div>
              <table class="ie-table"><tbody>
                <tr><td>年化波动率 / 基准</td><td>{{ pct(m.vol_annual) }} / {{ pct(m.benchmark_vol_annual) }}</td></tr>
                <tr><td>年化跟踪误差 TE</td><td>{{ pct(m.te_annual) }}</td></tr>
                <tr><td>日均跟踪偏离</td><td>{{ pct(m.mean_abs_active_daily) }}</td></tr>
                <tr><td>信息比率 IR</td><td :class="tone(m.ir_annual)">{{ num(m.ir_annual, 3) }}</td></tr>
                <tr><td>最大回撤 / 基准</td><td>{{ pct(m.max_drawdown) }} / {{ pct(m.benchmark_max_drawdown) }}</td></tr>
                <tr><td>超额最大回撤</td><td class="ie-down">{{ pct(m.max_active_drawdown) }}</td></tr>
                <tr><td>Beta（对基准）</td><td>{{ num(m.beta, 3) }}</td></tr>
              </tbody></table>
            </div>
            <div class="ie-metric-block">
              <div class="ie-metric-head">交易与结构</div>
              <table class="ie-table"><tbody>
                <tr><td>年化单边换手</td><td>{{ num(m.ann_turnover, 2) }}x</td></tr>
                <tr><td>核心 / 卫星换手</td><td>{{ num(m.core_turnover_annual, 2) }}x / {{ num(m.satellite_turnover_annual, 2) }}x</td></tr>
                <tr><td>核心目标 / 平均权重</td><td>{{ pct(m.target_core_weight) }} / {{ pct(m.core_weight_mean) }}</td></tr>
                <tr><td>核心权重最大偏离</td><td>{{ pct(m.core_weight_max_dev) }}</td></tr>
                <tr><td>核心调仓天数</td><td>{{ m.core_trade_days }}</td></tr>
                <tr><td>交易日数 / 年数</td><td>{{ m.bars }} / {{ num(m.years, 2) }}</td></tr>
              </tbody></table>
            </div>
          </div>

          <!-- 分年度相对收益 -->
          <div v-if="m.yearly && m.yearly.length" class="ie-yearly" data-test="ie-yearly-table">
            <div class="ie-chart-title">分年度相对收益<span class="ie-hint">首年含建仓日，其余年度以前一交易日收盘为基期</span></div>
            <div class="ie-table-wrap"><table class="ie-table">
              <thead><tr><th>年份</th><th>交易日</th><th>组合收益</th><th>基准收益</th><th>超额收益</th><th>TE</th><th>IR</th><th>超额最大回撤</th><th>超额日胜率</th></tr></thead>
              <tbody>
                <tr v-for="y in m.yearly" :key="y.year">
                  <td>{{ y.year }}</td>
                  <td>{{ y.bars }}</td>
                  <td :class="tone(y.total_return)">{{ pctSigned(y.total_return) }}</td>
                  <td>{{ pctSigned(y.benchmark_return) }}</td>
                  <td :class="tone(y.active_return)">{{ pctSigned(y.active_return) }}</td>
                  <td>{{ pct(y.te_annual) }}</td>
                  <td :class="tone(y.ir_annual)">{{ num(y.ir_annual, 3) }}</td>
                  <td class="ie-down">{{ pct(y.max_active_drawdown) }}</td>
                  <td>{{ pct(y.active_win_rate) }}</td>
                </tr>
              </tbody>
            </table></div>
          </div>

          <p v-if="compareMetrics" class="ie-hint">
            {{ compareLabel }} {{ compareCode }} 对照（有效至 {{ compareMetrics.valid_until }}）：
            主动年化 {{ pctSigned(compareMetrics.active_annual) }} · TE {{ pct(compareMetrics.te_annual) }} · IR {{ num(compareMetrics.ir_annual, 3) }} · 超额最大回撤 {{ pct(compareMetrics.max_active_drawdown) }}
          </p>
          <p v-if="benchmarkTruncated" class="ie-hint">
            主口径基准（全收益）仅有效至 {{ m.benchmark_valid_until }}，本次区间在该日截断；价格指数对照见上。
          </p>
          <p v-if="m.satellite_params_customized" class="ie-warn" data-test="ie-sat-customized">
            卫星腿自定义回测参数：{{ Object.entries(m.satellite_params || {}).map(([k, v]) => `${k}=${v}`).join(' · ') }}。与默认四档口径不完全可比，跨档对照请先统一卫星参数。
          </p>
          <p v-if="m.warnings?.length" class="ie-warn" data-test="ie-metrics-warnings">
            {{ m.warnings.join('；') }}
          </p>
          <p class="ie-hint">口径：{{ m.caliber }}。累计超额 = 组合累计收益 − 基准累计收益；超额净值 = 归一组合净值 ÷ 归一基准净值。</p>
          <button v-if="detail.satellite_record_id" class="btn btn-sm" data-test="ie-open-satellite" @click="openSatelliteRecord">
            查看卫星回测 #{{ detail.satellite_record_id }}（成交与退出原因统计）
          </button>
        </div>

        <details>
          <summary>日序列明细（{{ detail.daily_series?.length || 0 }} 行）</summary>
          <div class="ie-table-wrap">
            <table class="ie-table">
              <thead><tr><th>日期</th><th>核心市值</th><th>卫星市值</th><th>组合总值</th><th>核心权重</th><th>ETF 收盘</th><th>调仓份额</th><th>费用</th></tr></thead>
              <tbody>
                <tr v-for="row in (detail.daily_series || [])" :key="row.date">
                  <td>{{ row.date }}</td>
                  <td>{{ money(row.core_value) }}</td>
                  <td>{{ money(row.satellite_value) }}</td>
                  <td>{{ money(row.total_value) }}</td>
                  <td>{{ pct(row.core_weight_actual) }}</td>
                  <td>{{ num(row.etf_close, 3) }}</td>
                  <td>{{ row.trade_shares }}</td>
                  <td>{{ money(row.fee) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </details>
      </template>
    </section>

    <!-- 配置弹窗 -->
    <div v-if="configModal" class="ie-modal-mask">
      <div class="ie-modal" data-test="ie-config-modal">
        <div class="ie-card-title">{{ editingId ? '编辑指增配置' : '新建指增配置' }}</div>
        <div class="ie-form">
          <label>配置名称<input v-model="configForm.name" data-test="ie-cfg-name" placeholder="如：中证500指增" /></label>
          <label>指增指数类别（平台指数池 + 已核验 ETF）
            <select v-model="configForm.index_code" data-test="ie-cfg-index" @change="onCategoryChange">
              <option v-for="c in categories" :key="c.index_code" :value="c.index_code">
                {{ c.name }}（{{ c.benchmark_index }} · {{ c.default_etf }}）
              </option>
            </select>
          </label>
          <label>卫星组合（既有组合策略）
            <select v-model.number="configForm.portfolio_strategy_id" data-test="ie-cfg-ps">
              <option :value="0">请选择</option>
              <option v-for="p in portfolios" :key="p.id" :value="p.id">{{ p.name }}</option>
            </select>
          </label>
          <div class="ie-inline">
            <label>核心 ETF
              <select v-model="configForm.etf_code" data-test="ie-cfg-etf" @change="onEtfChange">
                <option v-for="e in configEtfOptions" :key="e.code" :value="e.code">
                  {{ e.name }}（{{ e.code }} · TE {{ (e.te * 100).toFixed(2) }}%）
                </option>
                <option v-if="!configEtfOptions.some((e) => e.code === configForm.etf_code)" :value="configForm.etf_code">
                  自定义（{{ configForm.etf_code }}）
                </option>
              </select>
            </label>
            <label>主基准<input v-model="configForm.benchmark_index" placeholder="000905.SH" /></label>
            <label>全收益对照（可空）<input v-model="configForm.total_return_index" placeholder="留空=价格指数基准" /></label>
          </div>
          <p v-if="configCategory?.note" class="ie-hint" data-test="ie-cfg-cat-note">{{ configCategory.note }}</p>
          <p v-if="poolMismatchWarning" class="ie-warn" data-test="ie-cfg-pool-warn">{{ poolMismatchWarning }}</p>
          <div class="ie-inline">
            <label>核心目标权重 (0~1)<input v-model.number="configForm.core_weight" type="number" step="0.05" min="0" max="1" data-test="ie-cfg-weight" /></label>
            <div class="ie-quick-tier">
              <span class="ie-quick-label">四档快捷</span>
              <span class="ie-tier-picks">
                <button v-for="p in presets" :key="p.tier" type="button" class="btn btn-sm ie-tier-pick"
                        :class="{ active: Math.abs((configForm.core_weight ?? 0) - p.core_weight) < 1e-6 }"
                        :data-test="`ie-pick-${p.tier.replace(':', '_')}`" @click.stop="pickTier(p.core_weight)">
                  {{ p.tier }}
                </button>
              </span>
            </div>
            <label>再平衡模式
              <select v-model="configForm.rebalance_mode" data-test="ie-cfg-rebalance">
                <option value="threshold">threshold（偏离阈值）</option>
                <option value="daily">daily（每日）</option>
                <option value="weekly">weekly（每周）</option>
                <option value="buy_hold">buy_hold（买入持有）</option>
              </select>
            </label>
            <label>偏离阈值<input v-model.number="configForm.rebalance_threshold" type="number" step="0.01" min="0" max="1" /></label>
          </div>
          <div class="ie-inline">
            <label>卫星退出模式
              <select v-model="configForm.satellite_exit_mode" data-test="ie-cfg-exit">
                <option value="hybrid">hybrid（全风控 + 最长持有）</option>
                <option value="live">live（原三段风控）</option>
                <option value="trailing">trailing（仅移动止损）</option>
                <option value="signal">signal（仅最长持有）</option>
              </select>
            </label>
            <label>卫星最长持有交易日<input v-model.number="configForm.satellite_time_stop_bars" type="number" min="1" data-test="ie-cfg-bars" /></label>
          </div>
          <div class="ie-inline">
            <label>ETF 佣金率<input v-model.number="configForm.etf_commission_rate" type="number" step="0.00005" /></label>
            <label>ETF 滑点<input v-model.number="configForm.etf_slippage" type="number" step="0.0001" /></label>
          </div>
          <label class="ie-check-row"><input v-model="configForm.enabled" type="checkbox" data-test="ie-cfg-enabled" /> 启用该配置（停用后不占预设与批量运行，历史运行记录保留）</label>
          <details class="ie-sat-params" data-test="ie-sat-params">
            <summary>卫星腿回测参数（高级，可选覆盖；留空＝默认口径不漂移）</summary>
            <p class="ie-hint">卫星腿复用真实 run_backtest 主链路（PIT + 创懿动量模型 + 真实撮合）。仅 run 级白名单参数可覆盖；退出模式、最长持有天数、PIT 与基准口径由指增配置唯一控制，防口径漂移。</p>
            <div class="ie-sat-group">
              <div class="ie-sat-title">口径与采纳门槛</div>
              <div class="ie-inline">
                <label>卫星复权口径
                  <select v-model="satForm.dividend_mode" data-test="ie-sat-dividend">
                    <option value="">默认 exact（不复权真实价+公司行为入账）</option>
                    <option value="exact">exact</option><option value="front">front</option>
                    <option value="back">back</option><option value="dual">dual</option>
                  </select>
                </label>
                <label>评估口径
                  <select v-model="satForm.evaluation_profile">
                    <option value="">跟随默认 absolute</option>
                    <option value="absolute">absolute</option><option value="relative">relative</option>
                  </select>
                </label>
                <label>OOS 门槛比例<input v-model="satForm.oos_gate_min_ratio" type="number" step="0.05" min="0.1" max="2" data-test="ie-sat-oos-ratio" placeholder="不启用" /></label>
                <label class="ie-check-row"><input v-model="satForm.is_oos_gate_enabled" type="checkbox" /> 启用 IS/OOS 采纳门槛</label>
              </div>
            </div>
            <div class="ie-sat-group">
              <div class="ie-sat-title">费用、风控与门控</div>
              <div class="ie-inline">
                <label class="ie-check-row"><input v-model="satForm.fee_reserve_enabled" type="checkbox" data-test="ie-sat-fee-reserve" /> 费用预留</label>
                <label class="ie-check-row"><input v-model="satForm.daily_close_peak_enabled" type="checkbox" /> 日末 peak 保护</label>
                <label class="ie-check-row"><input v-model="satForm.limit_fill_enabled" type="checkbox" /> 限价穿越撮合</label>
                <label>日内亏损分母
                  <select v-model="satForm.daily_loss_basis">
                    <option value="">跟随组合</option><option value="equity">equity</option><option value="initial">initial</option>
                  </select>
                </label>
                <label>市场多空门控
                  <select v-model="satForm.market_gate_enabled">
                    <option value="">跟随组合</option><option value="true">强制开启</option><option value="false">强制关闭</option>
                  </select>
                </label>
                <label>单笔上限（元，0=不限）<input v-model="satForm.max_order_amount" type="number" min="0" placeholder="跟随策略" /></label>
              </div>
            </div>
            <div class="ie-sat-group">
              <div class="ie-sat-title">滑点、成交量与执行档位</div>
              <div class="ie-inline">
                <label>自适应滑点
                  <select v-model="satForm.adaptive_slippage_enabled">
                    <option value="">跟随组合</option><option value="true">开启</option><option value="false">关闭</option>
                  </select>
                </label>
                <label>冲击系数<input v-model="satForm.slippage_impact_coef" type="number" step="0.01" placeholder="跟随" /></label>
                <label>成交量约束
                  <select v-model="satForm.volume_limit_enabled">
                    <option value="">跟随组合</option><option value="true">开启</option><option value="false">关闭</option>
                  </select>
                </label>
                <label>成交量比例<input v-model="satForm.volume_limit_ratio" type="number" step="0.01" placeholder="跟随" /></label>
                <label>流动性口径
                  <select v-model="satForm.liquidity_caliber">
                    <option value="">跟随组合</option><option value="same_day_bar">same_day_bar</option><option value="prev5d_avg">prev5d_avg</option>
                  </select>
                </label>
                <label>滑点分母口径
                  <select v-model="satForm.slippage_caliber">
                    <option value="">跟随组合</option><option value="same_day_bar">same_day_bar</option><option value="prev5d_avg">prev5d_avg</option>
                  </select>
                </label>
                <label>执行档位
                  <select v-model="satForm.execution_profile">
                    <option value="">跟随组合</option><option value="legacy">legacy</option><option value="realistic">realistic</option>
                  </select>
                </label>
                <label class="ie-check-row"><input v-model="satForm.partial_fill_enabled" type="checkbox" /> 部分成交顺延</label>
                <label class="ie-check-row"><input v-model="satForm.first_bar_no_fill" type="checkbox" /> 首根 bar 不成交</label>
              </div>
            </div>
            <div class="ie-sat-group">
              <div class="ie-sat-title">容量模型（v1 linear / v3 sqrt 因果口径）与日级参与率</div>
              <div class="ie-inline">
                <label>容量模型
                  <select v-model="satForm.capacity_model" data-test="ie-sat-capacity-model">
                    <option value="">默认 linear</option><option value="linear">linear（v1）</option><option value="sqrt">sqrt（v3 因果压测档）</option>
                  </select>
                </label>
                <label>冲击系数 k<input v-model="satForm.capacity_impact_k" type="number" step="0.01" placeholder="0.10" /></label>
                <label>单日参与率 中小盘<input v-model="satForm.capacity_daily_ratio_small" type="number" step="0.001" placeholder="0.005" /></label>
                <label>单日参与率 大盘<input v-model="satForm.capacity_daily_ratio_large" type="number" step="0.001" placeholder="0.01" /></label>
                <label>5日参与率 中小盘<input v-model="satForm.capacity_5d_ratio_small" type="number" step="0.001" placeholder="0.015" /></label>
                <label>5日参与率 大盘<input v-model="satForm.capacity_5d_ratio_large" type="number" step="0.001" placeholder="0.02" /></label>
                <label>大盘成交额阈值（元）<input v-model="satForm.capacity_large_turnover" type="number" step="100000000" placeholder="50亿" /></label>
                <label>冲击 base<input v-model="satForm.capacity_impact_base" type="number" step="0.0001" placeholder="0" /></label>
                <label>冲击上限 cap<input v-model="satForm.capacity_impact_cap" type="number" step="0.01" placeholder="0.05" /></label>
                <label>残量顺延交易日<input v-model="satForm.capacity_slice_ttl_bars" type="number" min="0" placeholder="3" /></label>
                <label>冲击分母口径
                  <select v-model="satForm.capacity_volume_caliber">
                    <option value="">跟随默认 prev5d_avg</option><option value="prev5d_avg">prev5d_avg</option><option value="same_day_bar">same_day_bar</option>
                  </select>
                </label>
                <label>资金封顶（元）<input v-model="satForm.equity_cap" type="number" min="0" placeholder="跟随" /></label>
                <label>封顶处理
                  <select v-model="satForm.equity_cap_mode">
                    <option value="">跟随组合</option><option value="cap">cap</option><option value="distribute">distribute</option>
                  </select>
                </label>
                <label>日级参与率
                  <select v-model="satForm.daily_participation_enabled">
                    <option value="">跟随组合</option><option value="true">开启</option><option value="false">关闭</option>
                  </select>
                </label>
                <label>日级参与率比例<input v-model="satForm.daily_participation_ratio" type="number" step="0.01" placeholder="跟随" /></label>
                <label>分钟粒度
                  <select v-model="satForm.intraday_granularity">
                    <option value="">跟随组合</option><option value="5m">5m</option><option value="1m">1m</option>
                  </select>
                </label>
                <label class="ie-check-row"><input v-model="satForm.bond_t0_enabled" type="checkbox" /> 可转债 T+0</label>
                <label class="ie-check-row"><input v-model="satForm.bond_lot_enabled" type="checkbox" /> 可转债 10 张最小单位</label>
              </div>
            </div>
          </details>
          <div class="ie-modal-actions">
            <button class="btn" @click="configModal = false">取消</button>
            <button class="btn btn-primary" data-test="ie-cfg-save" @click="saveConfig">保存</button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  createIndexEnhanceConfig, deleteIndexEnhanceConfig, ensureIndexEnhancePresets,
  getIndexEnhanceCatalog, getIndexEnhanceConfigs, getIndexEnhancePresets, getIndexEnhanceRun,
  getIndexEnhanceRuns, getPortfolios, runIndexEnhance, runIndexEnhanceBatch,
  takeLastApiWarnings, updateIndexEnhanceConfig,
  type IndexEnhanceCatalog, type IndexEnhanceCategory,
  type IndexEnhanceConfig, type IndexEnhanceConfigInput, type IndexEnhancePreset,
  type IndexEnhanceRun, type PortfolioItem,
} from '../api'
import { shanghaiToday } from '../utils/shanghaiDate'

const PRESET_TIERS: [string, number][] = [['9:1', 0.9], ['8:2', 0.8], ['7.5:2.5', 0.75], ['7:3', 0.7]]
// 仅作风险预算定位说明，不展示探针收益数字（探针未含 PIT/涨跌停/仓位约束，不可作线上预期）
const PRESET_RESEARCH: Record<string, string> = {
  '9:1': '低 TE 稳健档 · 核心权重最高',
  '8:2': '基准增强档 · TE 预算较宽',
  '7.5:2.5': '平衡增强档 · 卫星弹性提升',
  '7:3': '研究试算下 TE≤5% 的最强整档',
}
function pickTier(w: number) {
  configForm.core_weight = w
}
function tierOf(w?: number | null): string {
  if (w == null || !Number.isFinite(w)) return ''
  const hit = PRESET_TIERS.find(([, v]) => Math.abs(w - v) < 1e-6)
  return hit ? hit[0] : `${(w * 10).toFixed(1)}:${((1 - w) * 10).toFixed(1)}`
}

// ?run=<id> 深链：必须在 setup 顶层取 route（在 loadAll 等异步回调里调用
// useRoute() 拿不到当前组件实例的注入上下文，深链会静默失效）。
const route = useRoute()
const router = useRouter()

const configs = ref<IndexEnhanceConfig[]>([])
const presets = ref<IndexEnhancePreset[]>([])
const catalog = ref<IndexEnhanceCatalog | null>(null)
const categories = computed<IndexEnhanceCategory[]>(() => catalog.value?.categories || [])
const presetIndexCode = ref('000905')
const deployPortfolioId = ref(0)
const presetCategory = computed(() => categories.value.find(
  (c) => c.index_code === presetIndexCode.value) || null)
const configCategory = computed(() => categories.value.find(
  (c) => c.index_code === configForm.index_code) || null)
const configEtfOptions = computed(() => configCategory.value?.etfs || [])
const poolMismatchWarning = computed(() => {
  const cat = configCategory.value
  const psId = configForm.portfolio_strategy_id
  if (!cat || !psId) return ''
  const p = portfolios.value.find((x) => Number(x.id) === Number(psId)) as any
  const poolCode = String(p?.stock_pool_code || p?.pool_code || p?.index_code ||
    p?.benchmark_index || '').toUpperCase()
  if (!poolCode || poolCode.slice(0, 6) === cat.index_code) return ''
  return `卫星组合「${p?.name || psId}」的股票池/基准（${poolCode}）与所选指数 ${cat.name}（${cat.index_code}）不一致，合成结果含风格/成分偏离。`
})
const portfolios = ref<PortfolioItem[]>([])
const runs = ref<IndexEnhanceRun[]>([])
const detail = ref<IndexEnhanceRun | null>(null)
const selectedConfigId = ref<number | null>(null)
const error = ref('')
const warnings = ref<string[]>([])
const running = ref(false)
const batchRunning = ref(false)
const deploying = ref(false)
const batchResults = ref<IndexEnhanceRun[]>([])
const configModal = ref(false)
const editingId = ref<number | null>(null)

const runForm = reactive({
  start_date: '2021-01-04',
  end_date: shanghaiToday(),
})
const emptyConfig = (): IndexEnhanceConfigInput => ({
  name: '', portfolio_strategy_id: 0, index_code: '000905',
  etf_code: '512500.SH',
  benchmark_index: '000905.SH', total_return_index: 'H00905.CSI',
  core_weight: 0.8, rebalance_mode: 'daily', rebalance_threshold: 0.02,
  satellite_exit_mode: 'hybrid', satellite_time_stop_bars: 20, satellite_params: {},
  etf_commission_rate: 0.00025, etf_slippage: 0.0002, enabled: true,
})
const configForm = reactive<IndexEnhanceConfigInput>(emptyConfig())

// 卫星腿回测参数覆盖（默认全部空 = 不覆盖，口径零漂移）
const SAT_BOOL_FIELDS = [
  'is_oos_gate_enabled', 'fee_reserve_enabled', 'daily_close_peak_enabled',
  'limit_fill_enabled', 'partial_fill_enabled', 'first_bar_no_fill',
  'bond_t0_enabled', 'bond_lot_enabled',
] as const
const SAT_TRISTATE_FIELDS = [
  'market_gate_enabled', 'adaptive_slippage_enabled',
  'volume_limit_enabled', 'daily_participation_enabled',
] as const
const SAT_NUM_FIELDS = [
  'oos_gate_min_ratio', 'max_order_amount', 'slippage_impact_coef', 'volume_limit_ratio',
  'capacity_impact_k', 'capacity_daily_ratio_small', 'capacity_daily_ratio_large',
  'capacity_5d_ratio_small', 'capacity_5d_ratio_large', 'capacity_large_turnover',
  'capacity_impact_base', 'capacity_impact_cap', 'capacity_slice_ttl_bars',
  'equity_cap', 'daily_participation_ratio',
] as const
const SAT_STR_FIELDS = [
  'dividend_mode', 'evaluation_profile', 'daily_loss_basis', 'liquidity_caliber',
  'slippage_caliber', 'execution_profile', 'capacity_model', 'capacity_volume_caliber',
  'equity_cap_mode', 'intraday_granularity',
] as const
const satForm = reactive<Record<string, any>>(
  [...SAT_BOOL_FIELDS, ...SAT_TRISTATE_FIELDS, ...SAT_NUM_FIELDS, ...SAT_STR_FIELDS]
    .reduce((acc, k) => { acc[k] = ''; return acc }, {} as Record<string, any>))

function resetSatForm(params?: Record<string, unknown> | null) {
  for (const k of Object.keys(satForm)) satForm[k] = ''
  const p = params || {}
  for (const k of SAT_BOOL_FIELDS) satForm[k] = p[k] === true
  for (const k of SAT_TRISTATE_FIELDS) {
    satForm[k] = p[k] === undefined || p[k] === null ? '' : String(Boolean(p[k]))
  }
  for (const k of [...SAT_NUM_FIELDS, ...SAT_STR_FIELDS]) {
    if (p[k] !== undefined && p[k] !== null) satForm[k] = String(p[k])
  }
}
function collectSatParams(): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const k of SAT_BOOL_FIELDS) if (satForm[k] === true) out[k] = true
  for (const k of SAT_TRISTATE_FIELDS) {
    if (satForm[k] === 'true') out[k] = true
    else if (satForm[k] === 'false') out[k] = false
  }
  for (const k of SAT_NUM_FIELDS) {
    if (satForm[k] !== '' && satForm[k] !== null && Number.isFinite(Number(satForm[k]))) {
      out[k] = Number(satForm[k])
    }
  }
  for (const k of SAT_STR_FIELDS) if (satForm[k] !== '' && satForm[k] != null) out[k] = satForm[k]
  return out
}

function onCategoryChange() {
  const cat = configCategory.value
  if (!cat) return
  configForm.benchmark_index = cat.benchmark_index
  configForm.etf_code = cat.default_etf
  // 仅中证500 保留历史 H00905.CSI 默认（本地无该序列时编排层会自动回退）；
  // 其它类别留空，避免把 500 的全收益指数错配到别的指数上
  configForm.total_return_index = cat.index_code === '000905' ? 'H00905.CSI' : null
  if (!configForm.name || /指增\s*\d/.test(configForm.name)) {
    configForm.name = `${cat.name}指增 8:2（核心:卫星）`
  }
}
function onEtfChange() {
  // 用户手选 ETF 后不清空指数类别；仅在 ETF 不属于当前类别时提示
}
async function reloadPresets(code?: string) {
  const target = code || presetIndexCode.value
  autoPickDeployPortfolio(target)
  try {
    presets.value = await getIndexEnhancePresets(target) || []
  } catch { /* 下拉切换失败不阻断页面 */ }
}
// 停用的历史口径配置不占栏目（其运行记录仍保留在下方历史列表中）
const sortedConfigs = computed(() => configs.value
  .filter((c) => c.enabled !== false)
  .sort((a, b) => b.core_weight - a.core_weight))
const disabledConfigs = computed(() => configs.value
  .filter((c) => c.enabled === false)
  .sort((a, b) => a.id - b.id))
// 按「预设名称 → ETF+基准+权重 → 类别基准+权重」精确匹配，避免切换指数类别后
// 批量运行串到旧指数类别的同权重配置上。
function matchPresetConfig(p: IndexEnhancePreset): IndexEnhanceConfig | undefined {
  const byName = sortedConfigs.value.find((c) => c.name === p.name)
  if (byName) return byName
  const byEtf = sortedConfigs.value.find((c) => c.core_weight === p.core_weight
    && (!p.etf_code || c.etf_code === p.etf_code)
    && (!p.benchmark_index || c.benchmark_index === p.benchmark_index))
  if (byEtf) return byEtf
  const cat = presetCategory.value
  return cat ? sortedConfigs.value.find((c) => c.core_weight === p.core_weight
    && c.benchmark_index === cat.benchmark_index) : undefined
}
const deployedTiers = computed(() => new Set(presets.value
  .map((p) => matchPresetConfig(p))
  .filter((c): c is IndexEnhanceConfig => !!c)
  .map((c) => c.tier || tierOf(c.core_weight))))
const presetConfigIds = computed(() => presets.value
  .map((p) => matchPresetConfig(p)?.id)
  .filter((id): id is number => id !== undefined))

function autoPickDeployPortfolio(code: string) {
  const cat = categories.value.find((c) => c.index_code === code)
  if (!cat) return
  const hit = portfolios.value.find((p) => p.name.includes(`${cat.name}绝对收益`))
  if (hit) deployPortfolioId.value = hit.id
}

async function loadAll() {
  error.value = ''
  warnings.value = takeLastApiWarnings()
  try {
    const [cs, ps, rs, pres, cat] = await Promise.all([
      getIndexEnhanceConfigs(), getPortfolios(), getIndexEnhanceRuns(),
      getIndexEnhancePresets(presetIndexCode.value),
      typeof getIndexEnhanceCatalog === 'function' ? getIndexEnhanceCatalog() : Promise.resolve(null),
    ])
    configs.value = cs || []
    portfolios.value = ps || []
    runs.value = rs || []
    presets.value = pres || []
    catalog.value = cat
    if (!deployPortfolioId.value) {
      deployPortfolioId.value = configs.value[0]?.portfolio_strategy_id || portfolios.value[0]?.id || 0
    }
    autoPickDeployPortfolio(presetIndexCode.value)
    if (!selectedConfigId.value && configs.value.length) {
      selectedConfigId.value = sortedConfigs.value[0].id
    }
    if (!detail.value && runs.value.length) {
      // 从回测管理「指增结果」跳转时按 ?run=<id> 精确定位，否则默认最新一次运行
      const wanted = Number(route?.query?.run)
      const target = runs.value.find((r) => r.id === wanted) || runs.value[0]
      await openRun(target.id)
    }
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '加载失败'
  }
}
onMounted(loadAll)

function openConfig(c?: IndexEnhanceConfig) {
  editingId.value = c?.id ?? null
  const base = c ? { ...c } : emptyConfig()
  if (c) {
    // 由基准/ETF 反查指数类别，保证编辑弹窗的下拉与既有配置一致
    const matched = categories.value.find((x) => x.benchmark_index === c.benchmark_index)
      || categories.value.find((x) => x.etfs.some((e) => e.code === c.etf_code))
    base.index_code = matched?.index_code || '000905'
  }
  Object.assign(configForm, base)
  resetSatForm(c?.satellite_params)
  configModal.value = true
}

async function saveConfig() {
  error.value = ''
  try {
    const payload = { ...configForm, satellite_params: collectSatParams() }
    if (editingId.value) {
      await updateIndexEnhanceConfig(editingId.value, payload)
    } else {
      const created = await createIndexEnhanceConfig(payload)
      selectedConfigId.value = created.id
    }
    configModal.value = false
    await loadAll()
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '保存失败'
  }
}

async function deployPresets() {
  error.value = ''
  deploying.value = true
  try {
    const psId = deployPortfolioId.value || configs.value[0]?.portfolio_strategy_id || portfolios.value[0]?.id
    await ensureIndexEnhancePresets(psId, presetIndexCode.value)
    await reloadPresets(presetIndexCode.value)
    await loadAll()
    if (presetConfigIds.value.length) selectedConfigId.value = presetConfigIds.value[0]
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '四档部署失败'
  } finally {
    deploying.value = false
  }
}

async function submitBatch() {
  const ids = presetConfigIds.value
  if (!ids.length || running.value) return
  error.value = ''
  batchRunning.value = true
  try {
    const results = await runIndexEnhanceBatch({
      config_ids: ids, start_date: runForm.start_date, end_date: runForm.end_date,
    })
    batchResults.value = results || []
    const failed = batchResults.value.filter((r) => r.status === 'failed')
    if (failed.length) {
      error.value = failed.map((r) => `${r.config_snapshot?.tier || r.config_id}: ${r.error || r.error_message || '编排失败'}`).join('；')
    }
    await loadAll()
    const first = batchResults.value.find((r) => r.status === 'completed')
    if (first) await openRun(first.id)
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '四档批量运行失败'
  } finally {
    batchRunning.value = false
  }
}

async function toggleEnabled(c: IndexEnhanceConfig) {
  error.value = ''
  try {
    await updateIndexEnhanceConfig(c.id, { ...c, enabled: c.enabled === false })
    await loadAll()
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '切换启用状态失败'
  }
}

async function removeConfig(c: IndexEnhanceConfig) {
  if (!window.confirm(`确认删除配置「${c.name}」？若已有历史运行记录将被拒绝，可改用「停用」保留全部历史。`)) return
  try {
    await deleteIndexEnhanceConfig(c.id)
    if (selectedConfigId.value === c.id) selectedConfigId.value = null
    await loadAll()
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '删除失败'
  }
}

async function submitRun() {
  if (!selectedConfigId.value) return
  error.value = ''
  running.value = true
  try {
    const res = await runIndexEnhance({
      config_id: selectedConfigId.value,
      start_date: runForm.start_date,
      end_date: runForm.end_date,
    })
    if (res?.status === 'failed') {
      error.value = res.error || res.error_message || '指增编排失败'
    }
    await loadAll()
    if (res?.id) await openRun(res.id)
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '运行失败'
  } finally {
    running.value = false
  }
}

function openSatelliteRecord() {
  const id = detail.value?.satellite_record_id
  if (id) router?.push({ path: '/backtest', query: { record: String(id) } })
}

async function openRun(id: number) {
  try {
    detail.value = await getIndexEnhanceRun(id)
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '读取运行详情失败'
  }
}

// 主口径/对照口径文案：新 run 主基准=全收益（价格指数进对照位）；
// 老 run 只有 total_return_benchmark（当时是全收益对照），按旧标签展示。
const compareMetrics = computed(() => {
  const v = m.value
  if (!v) return null
  return v.compare_benchmark || v.total_return_benchmark || null
})
const compareLabel = computed(() => (m.value?.compare_benchmark ? '价格指数' : '全收益指数'))
const compareCode = computed(() => (
  m.value?.compare_benchmark
    ? (m.value?.compare_index || detail.value?.config_snapshot?.benchmark_index || '')
    : (detail.value?.config_snapshot?.total_return_index || '')
))
const benchmarkText = computed(() => {
  const v = m.value
  if (!v) return '—'
  const code = v.benchmark_index || detail.value?.config_snapshot?.total_return_index ||
    detail.value?.config_snapshot?.benchmark_index || '—'
  return v.benchmark_caliber === 'total_return' || v.compare_benchmark
    ? `${code}（全收益，含分红再投；价格指数见对照位）`
    : `${code}（价格指数，不含分红）`
})
const benchmarkTruncated = computed(() => {
  const until = m.value?.benchmark_valid_until
  const end = detail.value?.end_date
  return !!until && !!end && String(until) < String(end)
})

const series = computed(() => detail.value?.daily_series || [])
// 相对收益指标：新 run 用后端权威值；老 run 缺新增字段时从日序列按同公式现算兜底
const m = computed(() => {
  const base = detail.value?.metrics
  if (!base) return null
  const rows = relSeries.value
  if (rows.length < 3) return base
  const pr: number[] = [], br: number[] = [], ac: number[] = []
  for (let i = 1; i < rows.length; i++) {
    const p = rows[i].nav / rows[i - 1].nav - 1
    const b = rows[i].bnav / rows[i - 1].bnav - 1
    pr.push(p); br.push(b); ac.push(p - b)
  }
  const mean = (v: number[]) => v.reduce((s, x) => s + x, 0) / v.length
  const std = (v: number[]) => Math.sqrt(v.reduce((s, x) => s + (x - mean(v)) ** 2, 0) / (v.length - 1))
  const mp = mean(pr), mb = mean(br)
  const cov = pr.reduce((s, p, i) => s + (p - mp) * (br[i] - mb), 0) / (pr.length - 1)
  const varB = br.reduce((s, b) => s + (b - mb) ** 2, 0) / (br.length - 1)
  let peak = 1, bdd = 0
  for (const r of rows) { peak = Math.max(peak, r.bnav); bdd = Math.min(bdd, r.bnav / peak - 1) }
  const last = rows[rows.length - 1]
  return {
    ...base,
    benchmark_return: base.benchmark_return ?? (last.bnav - 1),
    active_cumulative: base.active_cumulative ??
      (base.total_return != null && base.benchmark_return != null
        ? base.total_return - base.benchmark_return : last.nav - last.bnav),
    active_win_rate: base.active_win_rate ?? (ac.filter((a) => a > 0).length / ac.length),
    mean_abs_active_daily: base.mean_abs_active_daily ?? (ac.reduce((s, a) => s + Math.abs(a), 0) / ac.length),
    vol_annual: base.vol_annual ?? (std(pr) * Math.sqrt(252)),
    benchmark_vol_annual: base.benchmark_vol_annual ?? (std(br) * Math.sqrt(252)),
    beta: base.beta ?? (varB > 0 ? cov / varB : null),
    benchmark_max_drawdown: base.benchmark_max_drawdown ?? bdd,
  }
})

// 相对收益序列（起点归一 = 1）：净值、基准净值、超额净值、超额回撤；
// 从日序列现算，老运行记录无新指标字段也能展示三张图。
type RelPoint = { date: string; nav: number; bnav: number; excessNav: number; excessDD: number }
const relSeries = computed<RelPoint[]>(() => {
  const rows = series.value
  if (!rows.length) return []
  const p0 = Number(rows[0].total_value) || 1
  const b0 = Number(rows[0].benchmark_close) || 1
  let peak = 1
  return rows.map((r) => {
    const nav = (Number(r.total_value) || p0) / p0
    const bnav = (Number(r.benchmark_close) || b0) / b0
    const excessNav = bnav > 0 ? nav / bnav : 1
    peak = Math.max(peak, excessNav)
    const excessDD = peak > 0 ? excessNav / peak - 1 : 0
    return { date: String(r.date), nav, bnav, excessNav, excessDD }
  })
})
function chartBounds(key: keyof RelPoint): [number, number] {
  const vals = relSeries.value.map((r) => Number(r[key]) || 0)
  if (!vals.length) return [0, 1]
  if (key === 'excessDD') return [Math.min(...vals, -0.01), 0]
  // 以 1.0 为中心对称留白，使 y=100 的虚线严格对应起点基准线
  const d = Math.max(Math.max(...vals) - 1, 1 - Math.min(...vals), 1e-6) * 1.08
  return [1 - d, 1 + d]
}
function chartXY(key: keyof RelPoint, top: number, bottom: number): [number, number][] {
  const rows = relSeries.value
  if (rows.length < 2) return []
  const [lo, hi] = chartBounds(key)
  const span = Math.max(hi - lo, 1e-9)
  return rows.map((r, i) => [
    (i / (rows.length - 1)) * 960,
    bottom - ((Number(r[key]) - lo) / span) * (bottom - top),
  ])
}
const chartPath = (key: keyof RelPoint): string =>
  chartXY(key, key === 'excessDD' ? 16 : 20, key === 'excessDD' ? 150 : 180)
    .map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ')
const chartArea = (key: keyof RelPoint): string => {
  const pts = chartXY(key, 16, 150)
  if (!pts.length) return ''
  return '0,16 ' + pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ') + ' 960,16'
}
const excessNavTone = computed(() => {
  const last = relSeries.value[relSeries.value.length - 1]?.excessNav ?? 1
  return last >= 1 ? 'var(--red)' : 'var(--green)'
})

const pctSigned = (v: number | null | undefined) => v === null || v === undefined || !Number.isFinite(v)
  ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(2)}%`
const pct = (v: number | null | undefined) => v === null || v === undefined || !Number.isFinite(v) ? '—' : `${(v * 100).toFixed(2)}%`
const num = (v: number | null | undefined, d = 2) => v === null || v === undefined || !Number.isFinite(v) ? '—' : Number(v).toFixed(d)
const money = (v: number | null | undefined) => v === null || v === undefined ? '—' : Number(v).toLocaleString('en-US', { maximumFractionDigits: 0 })
const tone = (v: number | null | undefined) => v === null || v === undefined ? '' : (v >= 0 ? 'ie-up' : 'ie-down')
</script>

<style scoped>
.ie-page { padding: 18px 22px 40px; color: var(--ink); }
.ie-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 16px; }
.ie-head h2 { margin: 0 0 6px; font-size: 18px; }
.ie-sub, .ie-hint { margin: 0; font-size: 12px; color: var(--ink-faint); line-height: 1.6; }
.ie-error { background: rgba(224, 100, 105, 0.12); color: var(--red); padding: 10px 14px; border-radius: 8px; margin-bottom: 14px; font-size: 13px; }
.ie-warn { background: var(--hover-bg); color: var(--ink); padding: 8px 14px; border-radius: 8px; margin-bottom: 14px; font-size: 12px; }
.ie-presets { border-left: 3px solid var(--accent); }
.ie-preset-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; margin-bottom: 10px; }
.ie-preset-actions { display: flex; align-items: flex-end; gap: 10px; flex-wrap: wrap; }
.ie-inline-label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--ink-faint); }
.ie-inline-label select { min-width: 240px; }
.ie-preset-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 10px; }
.ie-preset-card { border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; background: var(--card-bg); }
.ie-preset-card.ready { border-color: var(--accent); background: var(--accent-light); }
.ie-preset-top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }
.ie-preset-top strong { font-size: 15px; }
.ie-preset-state { font-size: 11px; color: var(--ink-faint); }
.ie-preset-card.ready .ie-preset-state { color: var(--accent); }
.ie-preset-sub { font-size: 12px; color: var(--ink); margin-bottom: 4px; }
.ie-preset-ref { font-size: 11px; color: var(--ink-faint); line-height: 1.5; }
.ie-tier { color: var(--accent); font-weight: 600; }
.ie-quick-tier { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--ink-faint); flex: 1; }
.ie-tier-picks { display: flex; gap: 4px; flex-wrap: wrap; }
.ie-tier-pick.active { border-color: var(--accent); color: var(--accent); }
.ie-grid { display: grid; grid-template-columns: 1.3fr 1fr; gap: 14px; margin-bottom: 14px; }
@media (max-width: 980px) { .ie-grid { grid-template-columns: 1fr; } }
.ie-card { background: var(--chart-bg); border: 1px solid var(--border); border-radius: var(--radius); padding: 14px 16px; margin-bottom: 14px; }
.ie-card-title { font-size: 14px; font-weight: 600; margin-bottom: 12px; display: flex; align-items: center; }
.ie-count { font-size: 11px; color: var(--ink-faint); margin-left: 8px; font-weight: 400; }
.ie-empty { color: var(--ink-faint); font-size: 12px; padding: 16px 0; }
.ie-config-row { display: flex; justify-content: space-between; align-items: center; gap: 10px; padding: 10px 12px; border-radius: 8px; border: 1px solid transparent; cursor: pointer; }
.ie-config-row:hover { background: var(--hover-bg); }
.ie-config-row.active { border-color: var(--accent); background: var(--accent-light); }
.ie-row-main { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 13px; }
.ie-tag { font-size: 11px; color: var(--ink-faint); background: var(--hover-bg); padding: 2px 7px; border-radius: 4px; }
.ie-row-actions { display: flex; gap: 6px; }
.ie-danger { color: var(--red); }
.ie-off { color: var(--ink-faint); opacity: 0.8; }
.ie-disabled { margin-top: 10px; font-size: 12px; color: var(--ink-faint); }
.ie-disabled summary { cursor: pointer; padding: 6px 10px; }
.ie-check-row { display: flex; flex-direction: row !important; align-items: center; gap: 8px; }
.ie-check-row input { width: auto !important; }
.ie-custom { color: var(--accent); }
.ie-sat-params { border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; }
.ie-sat-params > summary { cursor: pointer; font-size: 12px; font-weight: 600; color: var(--ink); }
.ie-sat-group { margin-top: 10px; padding-top: 8px; border-top: 1px dashed var(--border); }
.ie-sat-title { font-size: 12px; font-weight: 600; margin-bottom: 6px; color: var(--ink); }
.ie-sat-params .ie-hint { margin-top: 6px; }
.ie-form { display: flex; flex-direction: column; gap: 10px; }
.ie-form label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--ink-faint); flex: 1; }
.ie-form input, .ie-form select { padding: 7px 9px; border: 1px solid var(--border); border-radius: 6px; background: var(--card-bg); color: var(--ink); font-size: 13px; width: 100%; box-sizing: border-box; }
.ie-inline { display: flex; gap: 10px; flex-wrap: wrap; }
.ie-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.ie-table th, .ie-table td { padding: 8px 10px; text-align: left; border-bottom: 1px solid var(--border); white-space: nowrap; }
.ie-table th { color: var(--ink-faint); font-weight: 600; font-size: 11px; }
.ie-table-wrap { max-height: 420px; overflow: auto; margin-top: 8px; }
.ie-ok { color: var(--green); }
.ie-bad { color: var(--red); }
.ie-up { color: var(--red); }
.ie-down { color: var(--green); }
.ie-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(128px, 1fr)); gap: 10px; margin-bottom: 16px; }
.ie-kpi { border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; display: flex; flex-direction: column; gap: 4px; }
.ie-kpi span { font-size: 11px; color: var(--ink-faint); }
.ie-kpi strong { font-size: 16px; }
.ie-chart-wrap { margin: 10px 0 12px; }
.ie-chart-title { font-size: 12px; color: var(--ink-faint); margin-bottom: 6px; display: flex; justify-content: space-between; }
.ie-chart { width: 100%; height: 200px; display: block; }
.ie-chart-dd { height: 140px; }
.ie-rel-panel { border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; background: var(--card-bg); }
.ie-rel-head { display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 10px; margin-bottom: 12px; }
.ie-rel-title { font-size: 14px; font-weight: 600; margin-bottom: 3px; }
.ie-rel-badge { font-size: 12px; font-weight: 600; padding: 4px 10px; border-radius: 6px; background: var(--hover-bg); color: var(--ink); }
.ie-charts { display: grid; grid-template-columns: 1fr; gap: 10px; margin: 14px 0; }
.ie-metrics-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin: 16px 0; }
@media (max-width: 980px) { .ie-metrics-grid { grid-template-columns: 1fr; } }
.ie-metric-block { border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
.ie-metric-head { font-size: 12px; font-weight: 600; padding: 8px 10px; background: var(--hover-bg); }
.ie-metric-block .ie-table td:last-child { text-align: right; font-family: var(--font-mono); }
.ie-yearly { margin: 16px 0; }
.ie-yearly .ie-chart-title { justify-content: flex-start; gap: 10px; margin-bottom: 8px; }
.ie-modal-mask { position: fixed; inset: 0; background: rgba(0, 0, 0, 0.45); display: flex; align-items: center; justify-content: center; z-index: 1000; }
.ie-modal { width: min(680px, 94vw); max-height: 90vh; overflow: auto; background: var(--chart-bg); border-radius: 12px; padding: 18px 20px; }
.ie-modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 8px; }
details summary { cursor: pointer; font-size: 13px; color: var(--ink-faint); margin-top: 10px; }
</style>
