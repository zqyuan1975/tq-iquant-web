import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import Troubleshooting from '../views/Troubleshooting.vue'

const {
  mockGetHealthOverview, mockGetTdxGateStatus, mockSetTdxGateOverride,
  mockClearTdxGateOverride, mockLiquidateAllSessions, mockGetLiveEngineRegistry,
} = vi.hoisted(() => ({
  mockGetHealthOverview: vi.fn(),
  mockGetTdxGateStatus: vi.fn(),
  mockSetTdxGateOverride: vi.fn(),
  mockClearTdxGateOverride: vi.fn(),
  mockLiquidateAllSessions: vi.fn(),
  mockGetLiveEngineRegistry: vi.fn(),
}))
vi.mock('../api', () => ({
  getHealthOverview: mockGetHealthOverview,
  getTdxGateStatus: mockGetTdxGateStatus,
  setTdxGateOverride: mockSetTdxGateOverride,
  clearTdxGateOverride: mockClearTdxGateOverride,
  liquidateAllSessions: mockLiquidateAllSessions,
  getLiveEngineRegistry: mockGetLiveEngineRegistry,
}))

function _gate(override: any = null, maxMinutes: number | null = 120) {
  return {
    enabled: true,
    config: maxMinutes === null ? undefined : { override_max_minutes: maxMinutes },
    policy: {
      now: '2026-11-23T20:00:00+08:00', trading_day: false, live_running: true,
      window: 'after_close', override: !!override, protected: false,
      p1_allowed: true, p2_allowed: false, p2_quota_active: false,
      p1_quota_active: false, next_p2_open_at: null,
    },
    override,
    channel_held: false,
    stats: {},
  }
}

const RouterLinkStub = {
  props: ['to'],
  template: '<a :href="to"><slot /></a>',
}

function _overview(problems: any[], sessions: any[] = [
  {
    id: 1, name: '01', engine: 'iquant', status: 'running', registered: true,
    bridge: { online: true, status: 'running' },
    channel: { primary: { online: true, configured: true }, backup: null },
    channel_ok: true, channel_guard: { available: true, ok: true, failed: [] },
  },
  {
    id: 2, name: '02', engine: 'goldminer', status: 'stopped', registered: false,
    bridge: { online: null, status: 'stopped' },
    channel: { primary: { online: false, configured: true }, backup: null },
    channel_ok: false, channel_guard: { available: true, ok: false, failed: ['client_online'] },
  },
]) {
  return {
    generated_at: '2026-11-23T20:03:23+08:00',
    level: 'warn', problems, sessions, channels: {},
    core: {}, watchdog: {}, tasks: {}, disk: {}, backup: {}, notify: {},
    alert_totals: { open_decisions: 0, deferred_orders: 0, pending_approvals: 0 },
  }
}

describe('故障向导：可修复与观察项分开', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockGetTdxGateStatus.mockResolvedValue(_gate())
    mockGetLiveEngineRegistry.mockResolvedValue({
      pid: 23680, port: 8001, engines: [], db_active_without_engine: [],
    })
  })

  it('只有带 fix 的进故障列表且动作可点击；外部处理项归观察', async () => {
    mockGetHealthOverview.mockResolvedValue(_overview([
      { level: 'warn', text: '会话「01」有 3 条未处理告警', kind: 'open_decisions',
        impact: '告警堆积会掩盖新问题', fix: { label: '去决策页签批量确认',
                                             to: '/live?tab=decisions' } },
      { level: 'warn', text: '会话「01」数据体检未完成：抽样未覆盖', kind: 'data_incomplete',
        impact: '本次抽样未覆盖全部标的，非数据缺失',
        observe: '盘后可在实盘工作台重跑数据体检' },
    ]))
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    const text = w.text()
    expect(text).toContain('可修复故障（1）')
    expect(text).toContain('观察项（1')
    expect(text).toContain('去决策页签批量确认')
    expect(w.find('a[href="/live?tab=decisions"]').exists()).toBe(true)
    expect(text).toContain('影响：告警堆积会掩盖新问题')
    expect(text).toContain('外部处理：盘后可在实盘工作台重跑数据体检')
    // 观察项不应渲染成可点击的修复按钮
    expect(w.findAll('a[href="/live?tab=decisions"]')).toHaveLength(1)
    w.unmount()
  })
})

describe('故障向导：高危运维入口（二次确认 + 结果反馈）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockGetHealthOverview.mockResolvedValue(_overview([]))
    mockGetTdxGateStatus.mockResolvedValue(_gate())
  })

  it('TQ 闸覆盖：原因必填，确认后带 confirm=true 调接口并回显结果', async () => {
    mockSetTdxGateOverride.mockResolvedValue({ override: {}, decision_event_id: 1 })
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    await w.find('[data-test="gate-override-open"]').trigger('click')
    expect(w.find('[data-test="gate-modal"]').exists()).toBe(true)

    // 未填原因 → 拦在本地，不调接口
    await w.find('[data-test="gate-confirm"]').trigger('click')
    await flushPromises()
    expect(mockSetTdxGateOverride).not.toHaveBeenCalled()
    expect(w.find('[data-test="gate-modal-error"]').text()).toContain('覆盖原因')

    await w.find('[data-test="gate-reason"]').setValue('盘后补算')
    await w.find('[data-test="gate-confirm"]').trigger('click')
    await flushPromises()
    expect(mockSetTdxGateOverride).toHaveBeenCalledWith(
      { confirm: true, reason: '盘后补算', minutes: 30 })
    expect(w.find('[data-test="ops-feedback"]').text()).toContain('TQ 闸已临时覆盖 30 分钟')
    w.unmount()
  })

  it('TQ 闸覆盖：弹窗上限跟随后端 override_max_minutes（默认 120），超限拦在本地', async () => {
    mockSetTdxGateOverride.mockResolvedValue({ override: { minutes: 120 }, decision_event_id: 2 })
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    await w.find('[data-test="gate-override-open"]').trigger('click')
    expect(w.find('[data-test="gate-modal"]').text()).toContain('覆盖时长（分钟，1–120）')
    expect(w.find('[data-test="gate-minutes"]').attributes('max')).toBe('120')

    await w.find('[data-test="gate-minutes"]').setValue(121)
    await w.find('[data-test="gate-reason"]').setValue('盘后补算')
    await w.find('[data-test="gate-confirm"]').trigger('click')
    await flushPromises()
    expect(mockSetTdxGateOverride).not.toHaveBeenCalled()
    expect(w.find('[data-test="gate-modal-error"]').text()).toContain('1–120')

    await w.find('[data-test="gate-minutes"]').setValue(120)
    await w.find('[data-test="gate-confirm"]').trigger('click')
    await flushPromises()
    expect(mockSetTdxGateOverride).toHaveBeenCalledWith(
      { confirm: true, reason: '盘后补算', minutes: 120 })
    w.unmount()
  })

  it('TQ 闸覆盖：后端自定义上限时文案同步，缺失时兜底 120', async () => {
    mockGetTdxGateStatus.mockResolvedValue(_gate(null, 90))
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    await w.find('[data-test="gate-override-open"]').trigger('click')
    expect(w.find('[data-test="gate-modal"]').text()).toContain('覆盖时长（分钟，1–90）')
    expect(w.find('[data-test="gate-minutes"]').attributes('max')).toBe('90')
    w.unmount()

    mockGetTdxGateStatus.mockResolvedValue(_gate(null, null))
    const w2 = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    await w2.find('[data-test="gate-override-open"]').trigger('click')
    expect(w2.find('[data-test="gate-modal"]').text()).toContain('覆盖时长（分钟，1–120）')
    w2.unmount()
  })

  it('紧急全平：未输入 LIQUIDATE 不调接口；确认后展示每会话受理/被拦/顺延数', async () => {
    mockLiquidateAllSessions.mockResolvedValue({
      results: [{
        session_id: 1, submitted: 3, blocked: 1, deferred: 0, errors: 0,
        details: [{ code: '600000', quantity: 100, status: 'blocked',
                    reason: 'T+1 可卖不足或审批未通过' }],
      }],
    })
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    await w.find('[data-test="liquidate-open"]').trigger('click')
    expect(w.find('[data-test="liquidate-modal"]').exists()).toBe(true)

    await w.find('[data-test="liquidate-confirm"]').trigger('click')
    await flushPromises()
    expect(mockLiquidateAllSessions).not.toHaveBeenCalled()
    expect(w.find('[data-test="liquidate-error"]').text()).toContain('LIQUIDATE')

    await w.find('[data-test="liquidate-confirm-text"]').setValue('LIQUIDATE')
    await w.find('[data-test="liquidate-confirm"]').trigger('click')
    await flushPromises()
    expect(mockLiquidateAllSessions).toHaveBeenCalledWith('LIQUIDATE', undefined)
    const fb = w.find('[data-test="ops-feedback"]').text()
    expect(fb).toContain('#1 受理 3 笔 / 被拦 1 笔 / 顺延 0 笔')
    expect(fb).toContain('600000')
    expect(fb).toContain('T+1 可卖不足')
    w.unmount()
  })

  it('紧急全平：填写操作者时随请求提交（写审计）', async () => {
    mockLiquidateAllSessions.mockResolvedValue({
      results: [{ session_id: 2, submitted: 0, blocked: 0, deferred: 2, details: [] }],
    })
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    await w.find('[data-test="liquidate-open"]').trigger('click')
    await w.find('[data-test="liquidate-confirm-text"]').setValue('LIQUIDATE')
    await w.find('[data-test="liquidate-operator"]').setValue('张三')
    await w.find('[data-test="liquidate-confirm"]').trigger('click')
    await flushPromises()
    expect(mockLiquidateAllSessions).toHaveBeenCalledWith('LIQUIDATE', undefined, '张三')
    expect(w.find('[data-test="ops-feedback"]').text()).toContain('顺延 2 笔')
    w.unmount()
  })

  it('一键清仓：选柜台可卖量口径时仅向勾选的在线引擎推送并展示跳过数', async () => {
    mockLiquidateAllSessions.mockResolvedValue({
      results: [{
        session_id: 1, submitted: 5, blocked: 0, deferred: 0, skipped: 4,
        details: [{ code: '000001', quantity: 300, status: 'skipped',
                    reason: '柜台可卖量=0（T+1/无真实持仓），跳过' }],
      }],
    })
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    await w.find('[data-test="liquidate-open"]').trigger('click')
    expect((w.find('[data-test="liquidate-mode-rules"]').element as HTMLInputElement).checked).toBe(true)
    await w.find('[data-test="liquidate-mode-counter"]').setValue()
    expect(w.find('[data-test="liquidate-confirm"]').exists()).toBe(false)
    await w.find('[data-test="liquidate-confirm-text"]').setValue('LIQUIDATE')
    await w.find('[data-test="liquidate-execute"]').trigger('click')
    await flushPromises()
    expect(mockLiquidateAllSessions).toHaveBeenCalledWith(
      'LIQUIDATE', undefined, undefined, 'counter_available', undefined, [1])
    const fb = w.find('[data-test="ops-feedback"]').text()
    expect(fb).toContain('受理 5 笔')
    expect(fb).toContain('跳过 4 笔')
    expect(fb).toContain('柜台可卖量=0')
    w.unmount()
  })

  it('一键清仓引擎在线判别：离线引擎禁选，未勾选时不推送，取消勾选后只推所选', async () => {
    mockLiquidateAllSessions.mockResolvedValue({ results: [] })
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    await w.find('[data-test="liquidate-open"]').trigger('click')
    await w.find('[data-test="liquidate-mode-counter"]').setValue()
    const block = w.find('[data-test="liquidate-engines"]').text()
    expect(block).toContain('QMT / 迅投')
    expect(block).toContain('在线')
    expect(block).toContain('会话未运行')
    expect(w.find('[data-test="liquidate-engine-check-1"]').attributes('disabled')).toBeUndefined()
    expect(w.find('[data-test="liquidate-engine-check-2"]').attributes('disabled')).toBeDefined()
    expect((w.find('[data-test="liquidate-engine-check-1"]').element as HTMLInputElement).checked).toBe(true)

    // 取消唯一在线勾选 → 确认执行禁用
    await w.find('[data-test="liquidate-engine-check-1"]').setValue(false)
    expect(w.find('[data-test="liquidate-execute"]').attributes('disabled')).toBeDefined()
    // 全选在线恢复
    await w.find('[data-test="liquidate-select-all"]').trigger('click')
    expect(w.find('[data-test="liquidate-execute"]').attributes('disabled')).toBeUndefined()
    await w.find('[data-test="liquidate-confirm-text"]').setValue('LIQUIDATE')
    await w.find('[data-test="liquidate-execute"]').trigger('click')
    await flushPromises()
    expect(mockLiquidateAllSessions).toHaveBeenCalledWith(
      'LIQUIDATE', undefined, undefined, 'counter_available', undefined, [1])
    w.unmount()
  })

  it('一键清仓刷新后引擎掉线：自动剔除已离线勾选，不把指令推向离线引擎', async () => {
    const offline = _overview([], [{
      id: 1, name: '01', engine: 'iquant', status: 'running', registered: true,
      bridge: { online: false, status: 'running' },
      channel: { primary: { online: false, configured: true }, backup: null },
      channel_ok: false,
    }])
    // onMounted / 打开弹窗时在线；手动刷新在线状态后变离线
    mockGetHealthOverview.mockResolvedValueOnce(_overview([]))
      .mockResolvedValueOnce(_overview([]))
      .mockResolvedValue(offline)
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    await w.find('[data-test="liquidate-open"]').trigger('click')
    await w.find('[data-test="liquidate-mode-counter"]').setValue()
    expect((w.find('[data-test="liquidate-engine-check-1"]').element as HTMLInputElement).checked).toBe(true)
    await w.find('[data-test="liquidate-engines"] button').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="liquidate-engine-1"]').text()).toContain('桥心跳离线')
    expect((w.find('[data-test="liquidate-engine-check-1"]').element as HTMLInputElement).checked).toBe(false)
    expect(w.find('[data-test="liquidate-execute"]').attributes('disabled')).toBeDefined()
    await w.find('[data-test="liquidate-confirm-text"]').setValue('LIQUIDATE')
    await w.find('[data-test="liquidate-execute"]').trigger('click')
    expect(mockLiquidateAllSessions).not.toHaveBeenCalled()
    w.unmount()
  })

  it('集合竞价清仓：勾选后作为第 5 参传 auction=true 并提示已排入 09:15 队列', async () => {
    mockLiquidateAllSessions.mockResolvedValue({
      results: [{
        session_id: 1, submitted: 0, blocked: 0, deferred: 30, skipped: 0,
        auction_pending: true, details: [],
      }],
      auction: true,
    })
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    await w.find('[data-test="liquidate-open"]').trigger('click')
    expect((w.find('[data-test="liquidate-auction"]').element as HTMLInputElement).checked).toBe(false)
    await w.find('[data-test="liquidate-mode-counter"]').setValue()
    await w.find('[data-test="liquidate-auction"]').setValue(true)
    await w.find('[data-test="liquidate-confirm-text"]').setValue('LIQUIDATE')
    await w.find('[data-test="liquidate-execute"]').trigger('click')
    await flushPromises()
    expect(mockLiquidateAllSessions).toHaveBeenCalledWith(
      'LIQUIDATE', undefined, undefined, 'counter_available', true, [1])
    const fb = w.find('[data-test="ops-feedback"]').text()
    expect(fb).toContain('集合竞价清仓')
    expect(fb).toContain('09:15 集合竞价放行队列')
    expect(fb).toContain('顺延 30 笔')
    w.unmount()
  })

  it('清仓口径两选项带可见说明并随选择切换当前口径', async () => {
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    await w.find('[data-test="liquidate-open"]').trigger('click')
    const help = w.find('[data-test="liquidate-mode-help"]').text()
    expect(help).toContain('如何选')
    expect(help).toContain('按交易规则提交')
    expect(help).toContain('一键清仓')
    expect(help).toContain('柜台可卖量')
    expect(help).toContain('虚拟 T+1')
    expect(help).toContain('不保证成交')
    expect(w.find('[data-test="liquidate-mode-current"]').text()).toContain('按交易规则提交')
    await w.find('[data-test="liquidate-mode-counter"]').setValue()
    expect(w.find('[data-test="liquidate-mode-current"]').text()).toContain('一键清仓')
    w.unmount()
  })

  it('引擎注册表 Network Error：清掉旧 pid 并提示重启可重试', async () => {
    mockGetLiveEngineRegistry.mockResolvedValueOnce({
      pid: 45732, port: 8001, engines: [], db_active_without_engine: [],
    }).mockRejectedValueOnce(new Error('Network Error'))
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    expect(w.find('[data-test="engine-registry"]').text()).toContain('pid 45732')
    await w.find('[data-test="engine-registry"] button').trigger('click')
    await flushPromises()
    const text = w.find('[data-test="engine-registry"]').text()
    expect(text).toContain('Network Error')
    expect(text).toContain('后端可能正在重启')
    expect(text).not.toContain('pid 45732')
    w.unmount()
  })

  it('TQ 闸覆盖失败时给出原因', async () => {
    mockGetTdxGateStatus.mockResolvedValue(_gate({
      minutes: 30, reason: '旧覆盖', operator: 'ops',
      started_at: '2026-11-23T19:00:00+08:00',
      expires_at: '2026-11-23T19:30:00+08:00', active: true,
    }))
    mockClearTdxGateOverride.mockRejectedValue(new Error('网络不通'))
    const w = mount(Troubleshooting, {
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    await flushPromises()
    expect(w.find('[data-test="gate-override-active"]').text()).toContain('旧覆盖')
    await w.find('[data-test="gate-clear"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="ops-feedback"]').text()).toContain('解除覆盖失败：网络不通')
    w.unmount()
  })
})
