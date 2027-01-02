/** 与后端 now_shanghai() / today_shanghai() 同口径：按 Asia/Shanghai(UTC+8) 取自然日 YYYY-MM-DD。
 *
 * 不用 new Date().toISOString().slice(0,10)：UTC 部署或本机非 UTC+8 时，
 * 上海 00:00–08:00 会取到前一天，跨年零点更会前后差一整年。
 */
export function shanghaiToday(now: Date = new Date()): string {
  // +8h 后取 UTC 日期即上海自然日，完全不依赖本机时区（也不用 getTimezoneOffset）
  return new Date(now.getTime() + 480 * 60000).toISOString().slice(0, 10)
}
