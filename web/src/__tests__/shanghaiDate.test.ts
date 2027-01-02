import { describe, it, expect } from 'vitest'
import { shanghaiToday } from '../utils/shanghaiDate'

describe('shanghaiToday — 跨年/时区口径', () => {
  it('UTC 2026-12-31 16:30 对应上海 2027-01-01（不取本机 UTC 年）', () => {
    expect(shanghaiToday(new Date('2026-12-31T16:30:00Z'))).toBe('2027-01-01')
  })
  it('上海 2027-01-01 00:10 对应 UTC 2026-12-31 16:10，仍给 2027-01-01', () => {
    expect(shanghaiToday(new Date('2026-12-31T16:10:00Z'))).toBe('2027-01-01')
  })
})
