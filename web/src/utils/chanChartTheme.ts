/**
 * 缠论线图表主题适配层（与 Backtest.vue:58-110 同范式，不改原文件）。
 * 只做主题色注入，不含任何纪律数值/业务口径，不违反 vendored 单一事实源。
 */
import type { ECharts } from 'echarts'

export function cssVar(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim()
}

function merge(target: Record<string, any>, src: Record<string, any>): Record<string, any> {
  const out: Record<string, any> = { ...target }
  for (const key of Object.keys(src)) {
    const v = src[key]
    if (v && typeof v === 'object' && !Array.isArray(v) && out[key] && typeof out[key] === 'object') {
      out[key] = merge(out[key], v)
    } else {
      out[key] = v
    }
  }
  return out
}

function chartBase(): Record<string, any> {
  return {
    textStyle: { color: cssVar('--ink-soft') },
    legend: { textStyle: { color: cssVar('--ink-soft') } },
    xAxis: {
      axisLabel: { color: cssVar('--ink-soft') },
      axisLine: { lineStyle: { color: cssVar('--line') } },
      splitLine: { lineStyle: { color: cssVar('--line') } },
      nameTextStyle: { color: cssVar('--ink-soft') },
    },
    yAxis: {
      axisLabel: { color: cssVar('--ink-soft') },
      axisLine: { lineStyle: { color: cssVar('--line') } },
      splitLine: { lineStyle: { color: cssVar('--line') } },
      nameTextStyle: { color: cssVar('--ink-soft') },
    },
  }
}

export function applyBase(option: Record<string, any>): Record<string, any> {
  const base = chartBase()
  const out: Record<string, any> = {
    ...option,
    textStyle: merge(base.textStyle, option.textStyle || {}),
  }
  for (const key of ['legend', 'xAxis', 'yAxis']) {
    if (out[key] === undefined) continue
    out[key] = Array.isArray(out[key])
      ? out[key].map((inst: unknown) => merge(base[key], inst as Record<string, any>))
      : merge(base[key], out[key])
  }
  return out
}

export function setThemed(chart: ECharts | null, option: Record<string, any>) {
  chart?.setOption(applyBase(option), true)
}

/** A 股红涨绿跌：与平台 --red / --green 语义一致 */
export const UP = () => cssVar('--red')
export const DOWN = () => cssVar('--green')
