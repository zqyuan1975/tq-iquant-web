import { api, type ApiResponse } from './index'

// 缠论说明书 1.02 时间表（/api/chan/timetable）。只读/复盘，不生成、不执行委托。

export interface ChanTimetableTask {
  key: string
  window: string
  task: string
  status: 'pending' | 'due' | 'done' | 'missed' | 'running'
  result_ok?: boolean | null
  retry_at?: string
}

export interface ChanTimetableStatus {
  settings: {
    enabled: boolean
    premarket_at: string
    premarket_end: string
    hourly_watch: string[]
    postmarket_at: string
    postmarket_retry_at: string
    postmarket_end: string
  }
  phase: string
  now: string
  running: boolean
  timetable: ChanTimetableTask[]
  today: {
    day: string | null
    premarket: Record<string, any> | null
    hourly: Array<Record<string, any>>
    postmarket: Record<string, any> | null
    core_codes: string[]
    errors: Array<Record<string, any>>
  }
}

export async function getChanTimetable() {
  const res = await api.get<ApiResponse<ChanTimetableStatus>>('/chan/timetable/status')
  return res.data.data
}

export async function runChanPremarket(date?: string) {
  const res = await api.post<ApiResponse<Record<string, any>>>(
    '/chan/timetable/premarket/run', date ? { date } : {})
  return res.data.data
}

export async function runChanHourly(boundary?: string) {
  const res = await api.post<ApiResponse<Record<string, any>>>(
    '/chan/timetable/hourly/run', boundary ? { boundary } : {})
  return res.data.data
}

export async function runChanPostmarket(req?: { date?: string; rebuild?: boolean }) {
  const res = await api.post<ApiResponse<Record<string, any>>>(
    '/chan/timetable/postmarket/run', req || {})
  return res.data.data
}

/** 指定日（默认今日）已落盘的盘前/每小时/盘后结果回读；缺哪段就是 null。 */
export interface ChanTimetableHistory {
  date: string
  premarket: Record<string, any> | null
  hourly: Record<string, any> | null
  postmarket: Record<string, any> | null
}

export async function getChanTimetableHistory(date?: string) {
  const res = await api.get<ApiResponse<ChanTimetableHistory>>(
    '/chan/timetable/history', { params: date ? { date } : {} })
  return res.data.data
}
