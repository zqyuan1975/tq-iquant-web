import { describe, it, expect, vi } from 'vitest'
import {
  api, runWalkForward, getWalkForwardRun, runParamPerturb, getParamPerturbRun,
  runReplay, getReplayJob, waitReplayJob, getReplayStatus, getSelectionReplayQuality,
  recomputeSelectionFactorValidation, getSelectionAsOf, getSelectionGpSnapshots,
  recomputeSelectionSchemes, rebuildSelectionIntervals,
  getIndexEnhanceConfigs, createIndexEnhanceConfig, updateIndexEnhanceConfig,
  deleteIndexEnhanceConfig, getIndexEnhanceRuns, getIndexEnhanceRun, runIndexEnhance,
  type WalkForwardRequest, type ParamPerturbRequest, type ReplayJob,
} from '../api'

// #14：响应拦截器测试 — 直接用真实 api 实例，桩掉 adapter 返回可控响应。
// 拦截器在 api/index.ts 创建实例时已注册，此处验证其行为：
//   - HTTP 200 + body.code === 0 → 正常 resolve（返回完整 response）
//   - HTTP 200 + body.code !== 0 → reject（带 response.data，供 errMsg 读 message）
//   - HTTP 200 + 无 code 字段（非统一格式）→ 透传 resolve，不误拦
//   - HTTP 404/500 → axios 自身 reject，拦截器不动（errMsg 已处理 response.data.detail）

function stubAdapter(data: any, status = 200) {
  return vi.fn(async () => ({
    data,
    status,
    statusText: status === 200 ? 'OK' : 'ERR',
    headers: {},
    config: {} as any,
  }))
}

describe('api 响应拦截器 (#14)', () => {
  it('code === 0 → resolve，返回完整 response（调用方读 res.data.data）', async () => {
    ;(api as any).defaults.adapter = stubAdapter({ code: 0, message: 'ok', data: { id: 1 } })
    const res = await api.get('/x')
    expect(res.data.code).toBe(0)
    expect(res.data.data).toEqual({ id: 1 })
  })

  it('code !== 0 → reject 一个带 response 的错误（errMsg 能读 message）', async () => {
    ;(api as any).defaults.adapter = stubAdapter({ code: 400, message: '组合不存在' })
    await expect(api.get('/x')).rejects.toThrow('组合不存在')
    try {
      await api.get('/x')
    } catch (e: any) {
      // reject 的 error 带 response.data，errMsg 的 e?.response?.data?.message 路径生效
      expect(e.response?.data?.code).toBe(400)
      expect(e.response?.data?.message).toBe('组合不存在')
    }
  })

  it('无 code 字段（非统一格式，如 {"ok":true}）→ 透传 resolve，不误拦', async () => {
    ;(api as any).defaults.adapter = stubAdapter({ ok: true })
    const res = await api.get('/x')
    expect(res.data.ok).toBe(true)
  })

  it('HTTP 500 → axios reject（拦截器不干预，错误体是服务端返回）', async () => {
    // #13 后端未捕获异常 → {code:500,message,data:null} + HTTP 500
    ;(api as any).defaults.adapter = stubAdapter({ code: 500, message: '服务器内部错误', data: null }, 500)
    await expect(api.get('/x')).rejects.toMatchObject({ response: { status: 500 } })
  })
})

// C8/P2b 新端点：URL 与入参透传（spy 覆盖方法，避免真实网络）
describe('walk-forward / param-perturb api', () => {
  it('runWalkForward POST /backtest/walk-forward 并透传 payload', async () => {
    const spy = vi.spyOn(api, 'post').mockResolvedValue({
      data: { code: 0, message: 'ok', data: { run_id: 1, status: 'completed', windows_passed: '2/2', overall_pass: true, error: null } },
    } as any)
    const req: WalkForwardRequest = {
      portfolio_strategy_id: 3, name: 'wf', start_date: '2020-01-01', end_date: '2024-01-01',
      train_years: 3, test_years: 1, oos_gate_min_ratio: 0.5, dividend_mode: 'front', evaluation_profile: 'absolute',
    }
    const r = await runWalkForward(req)
    expect(spy).toHaveBeenCalledWith('/backtest/walk-forward', req)
    expect(r.overall_pass).toBe(true)
    spy.mockRestore()
  })

  it('getWalkForwardRun GET /backtest/walk-forward/{id}', async () => {
    const spy = vi.spyOn(api, 'get').mockResolvedValue({
      data: { code: 0, message: 'ok', data: { id: 7 } },
    } as any)
    await getWalkForwardRun(7)
    expect(spy).toHaveBeenCalledWith('/backtest/walk-forward/7')
    spy.mockRestore()
  })

  it('runParamPerturb POST /backtest/param-perturb 并透传 payload', async () => {
    const spy = vi.spyOn(api, 'post').mockResolvedValue({
      data: { code: 0, message: 'ok', data: { run_id: 2, status: 'completed', rounds_run: '4/4', most_sensitive: 'stop_loss_ratio', error: null } },
    } as any)
    const req: ParamPerturbRequest = {
      portfolio_strategy_id: 3, name: 'pp', start_date: '2020-01-01', end_date: '2024-01-01',
      perturb_pct: 0.1, dividend_mode: 'front', evaluation_profile: 'absolute',
    }
    const r = await runParamPerturb(req)
    expect(spy).toHaveBeenCalledWith('/backtest/param-perturb', req)
    expect(r.most_sensitive).toBe('stop_loss_ratio')
    spy.mockRestore()
  })

  it('getParamPerturbRun GET /backtest/param-perturb/{id}', async () => {
    const spy = vi.spyOn(api, 'get').mockResolvedValue({
      data: { code: 0, message: 'ok', data: { id: 9 } },
    } as any)
    await getParamPerturbRun(9)
    expect(spy).toHaveBeenCalledWith('/backtest/param-perturb/9')
    spy.mockRestore()
  })
})

// 2026-12-05：回放「仅 GP」复选框失效 + 启动即报完成的回归测试
describe('selection replay api 契约', () => {
  const job = (over: Partial<ReplayJob> = {}): ReplayJob => ({
    job_id: 'abc123', kind: 'full', status: 'running', finished: false,
    total: 2, done: 0, failed: 0, errors: [],
    as_ofs: ['2024-04-30', '2025-06-30'],
    started_at: '2026-12-05T00:00:00Z', finished_at: null,
    ...over,
  })

  it('runReplay 透传 gp_only，并返回 job_id 供轮询', async () => {
    const spy = vi.spyOn(api, 'post').mockResolvedValue({
      data: { code: 0, message: 'ok', data: {
        started: true, job_id: 'abc123', kind: 'gp_only',
        as_ofs: ['2024-04-30'], note: '',
      } },
    } as any)
    const req = { as_ofs: ['2024-04-30'], gp_only: true }
    const r = await runReplay(req)
    expect(spy).toHaveBeenCalledWith('/selection/replay/run', req)
    expect(r.job_id).toBe('abc123')
    expect(r.kind).toBe('gp_only')
    spy.mockRestore()
  })

  it('getReplayJob 按 job_id 查询，不以历史 status 代替', async () => {
    const spy = vi.spyOn(api, 'get').mockResolvedValue({
      data: { code: 0, message: 'ok', data: job({ done: 1 }) },
    } as any)
    const r = await getReplayJob('abc123')
    expect(spy).toHaveBeenCalledWith('/selection/replay/job', { params: { job_id: 'abc123' } })
    expect(r.done).toBe(1)
    spy.mockRestore()
  })

  it('waitReplayJob 轮询到 finished 才返回，进度回调逐次上报', async () => {
    const seq = [
      job({ done: 0 }),
      job({ done: 1 }),
      job({ done: 2, status: 'finished', finished: true, finished_at: '2026-12-05T00:00:10Z' }),
    ]
    const getSpy = vi.spyOn(api, 'get').mockImplementation(async () => ({
      data: { code: 0, message: 'ok', data: seq.shift() },
    } as any))
    const seen: number[] = []
    const r = await waitReplayJob('abc123', {
      intervalMs: 0, maxTicks: 5, sleep: async () => {},
      onProgress: (j) => seen.push(j.done),
    })
    expect(seen).toEqual([0, 1, 2])
    expect(r.finished).toBe(true)
    expect(r.done).toBe(2)
    expect(getSpy).toHaveBeenCalledTimes(3)
    getSpy.mockRestore()
  })

  it('waitReplayJob 遇失败批次抛错，不等到超时', async () => {
    const getSpy = vi.spyOn(api, 'get').mockResolvedValue({
      data: { code: 0, message: 'ok', data: job({
        done: 2, failed: 1, status: 'failed', finished: true,
        errors: ['2025-06-30: ReplayError: GP 取数失败'],
      }) },
    } as any)
    await expect(waitReplayJob('abc123', { sleep: async () => {} }))
      .rejects.toThrow('GP 取数失败')
    expect(getSpy).toHaveBeenCalledTimes(1)
    getSpy.mockRestore()
  })

  it('waitReplayJob 超过 maxTicks 抛超时，避免无限轮询', async () => {
    const getSpy = vi.spyOn(api, 'get').mockResolvedValue({
      data: { code: 0, message: 'ok', data: job() },
    } as any)
    await expect(waitReplayJob('abc123', {
      intervalMs: 0, maxTicks: 2, sleep: async () => {},
    })).rejects.toThrow('轮询超时')
    expect(getSpy).toHaveBeenCalledTimes(2)
    getSpy.mockRestore()
  })
})

// 2026-12-05：质量警告上屏 + 重算预览 + P3 补数入口契约
describe('selection quality / ops api 契约', () => {
  it('getReplayStatus 暴露 phases[].warnings', async () => {
    const spy = vi.spyOn(api, 'get').mockResolvedValue({
      data: { code: 0, message: 'ok', data: { phases: [
        { as_of: '2024-04-30', warnings: ['ST：历史状态未参与筛选'] },
      ] } },
    } as any)
    const r = await getReplayStatus()
    expect(spy).toHaveBeenCalledWith('/selection/replay/status')
    expect(r.phases[0].warnings).toEqual(['ST：历史状态未参与筛选'])
    spy.mockRestore()
  })

  it('getSelectionReplayQuality 按 as_of 现场核对', async () => {
    const spy = vi.spyOn(api, 'get').mockResolvedValue({
      data: { code: 0, message: 'ok', data: { warnings: ['K 线缺失'] } },
    } as any)
    await getSelectionReplayQuality('2024-04-30')
    expect(spy).toHaveBeenCalledWith('/selection/replay/quality', {
      params: { as_of: '2024-04-30' },
    })
    spy.mockRestore()
  })

  it('因子回验重算只读预览，不落库', async () => {
    const spy = vi.spyOn(api, 'post').mockResolvedValue({
      data: { code: 0, message: 'ok', data: { persisted: false, as_of: '2026-12-04' } },
    } as any)
    const r = await recomputeSelectionFactorValidation()
    expect(spy).toHaveBeenCalledWith('/selection/factor-validation/recompute', { as_of: null })
    expect(r.persisted).toBe(false)
    spy.mockRestore()
  })

  it('P3 补数端点路径与确认语义', async () => {
    const post = vi.spyOn(api, 'post').mockResolvedValue({
      data: { code: 0, message: 'ok', data: {} },
    } as any)
    const get = vi.spyOn(api, 'get').mockResolvedValue({
      data: { code: 0, message: 'ok', data: [] },
    } as any)
    await getSelectionAsOf('2024-04-30')
    expect(get).toHaveBeenCalledWith('/selection/asof', {
      params: { day: '2024-04-30', pool_key: undefined, include_codes: true },
    })
    await getSelectionGpSnapshots('2024-04-01', '2024-04-30')
    expect(get).toHaveBeenCalledWith('/selection/gp/snapshots', {
      params: { start: '2024-04-01', end: '2024-04-30', codes: undefined },
    })
    await recomputeSelectionSchemes('2024-04-30')
    expect(post).toHaveBeenCalledWith('/selection/recompute', {
      as_of: '2024-04-30', force: false,
    })
    await rebuildSelectionIntervals()
    expect(post).toHaveBeenCalledWith('/selection/replay/intervals')
    post.mockRestore()
    get.mockRestore()
  })
})

// 指数增强 API：api 实例 baseURL='/api'，各调用路径不得再重复写 '/api' 前缀，
// 否则 axios 拼出 /api/api/index-enhancement/... 导致「接口不存在」。
describe('指数增强 api 路径', () => {
  it('7 个端点均使用不含 /api 前缀的相对路径（与 baseURL 拼接后为 /api/index-enhancement/...）', async () => {
    expect(api.defaults.baseURL).toBe('/api')
    const ok = { data: { code: 0, message: 'ok', data: {} } } as any
    const get = vi.spyOn(api, 'get').mockResolvedValue(ok)
    const post = vi.spyOn(api, 'post').mockResolvedValue(ok)
    const put = vi.spyOn(api, 'put').mockResolvedValue(ok)
    const del = vi.spyOn(api, 'delete').mockResolvedValue(ok)
    const req: any = { name: 'x', portfolio_strategy_id: 1 }

    await getIndexEnhanceConfigs()
    await createIndexEnhanceConfig(req)
    await updateIndexEnhanceConfig(1, req)
    await deleteIndexEnhanceConfig(1)
    await getIndexEnhanceRuns(1)
    await getIndexEnhanceRun(1)
    await runIndexEnhance({ config_id: 1, start_date: '2025-01-01', end_date: '2025-06-30' })

    const urls = [
      ...get.mock.calls, ...post.mock.calls, ...put.mock.calls, ...del.mock.calls,
    ].map((c) => String(c[0]))
    expect(urls).toHaveLength(7)
    for (const u of urls) {
      expect(u.startsWith('/index-enhancement/')).toBe(true)
      expect(u.startsWith('/api/')).toBe(false)
    }
    get.mockRestore(); post.mockRestore(); put.mockRestore(); del.mockRestore()
  })
})
