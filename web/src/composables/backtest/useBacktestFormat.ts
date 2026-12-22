import { fmtPct, fmtSignedPct, fmtRatio } from '../../utils/format'

export function useBacktestFormat() {

// ===== 格式化 =====
function pct(v: number | null | undefined): string { return fmtPct(v, 2) }
function num(v: number | null | undefined, digits = 4): string { return fmtRatio(v, digits) }
function pct1(v: number | null | undefined): string { return fmtPct(v, 1) }
function pctSigned(v: number | null | undefined, digits = 2): string { return fmtSignedPct(v, digits) }
function wan(v: number | null | undefined): string {
  return v == null || !Number.isFinite(v) ? '—' : `${(v / 10000).toLocaleString('zh-CN', { maximumFractionDigits: 2 })} 万`
}

function lastVal(arr: (number | null)[] | undefined): number | null {
  if (!arr || !arr.length) return null
  for (let i = arr.length - 1; i >= 0; i--) {
    if (arr[i] !== null && Number.isFinite(arr[i] as number)) return arr[i] as number
  }
  return null
}

function fmtCorr(v: number | null): string {
  if (v === null) return '—'
  return Number(v).toFixed(2)
}
// 按值正负着色
// A 股红涨绿跌：正收益→红、负收益→绿
function valueClass(v: number | null | undefined): string {
  if (v === null || v === undefined) return ''
  return Number(v) >= 0 ? 'text-red' : 'text-green'
}
// 比率类强调：<100% 说明有损耗（金色）；>100% 说明分子分母口径不一致（红色）。
function lossTone(v: number | null | undefined): string {
  if (v === null || v === undefined) return ''
  return Number(v) < 0.999999 ? 'text-orange' : ''
}
function fillRateTone(v: number | null | undefined): string {
  if (v === null || v === undefined) return ''
  if (Number(v) > 1.000001) return 'text-red'
  return Number(v) < 0.999999 ? 'text-orange' : ''
}
// 胜率 <50% 视为需关注（金色），不套用红涨绿跌（胜率不是收益）。
function winRateTone(v: number | null | undefined): string {
  if (v === null || v === undefined) return ''
  return Number(v) < 0.5 ? 'text-orange' : ''
}

function errMsg(e: any): string {
  const d = e?.response?.data
  if (d?.message) return d.message
  if (typeof d?.detail === 'string') return d.detail
  return e?.message || '请求失败'
}

return {
  pct,
  num,
  pct1,
  pctSigned,
  wan,
  lastVal,
  fmtCorr,
  valueClass,
  lossTone,
  fillRateTone,
  winRateTone,
  errMsg,
}
}
