export function notificationDate(search: string): Date | null {
  const value = new URLSearchParams(search).get('date')
  if (!value || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return null
  const date = new Date(`${value}T12:00:00`)
  const [year, month, day] = value.split('-').map(Number)
  if (date.getFullYear() !== year || date.getMonth() + 1 !== month || date.getDate() !== day) return null
  return date
}

export function personalTradeUrl(base: string, search: string): string {
  const id = new URLSearchParams(search).get('trade_id')
  return `${base}/shift-trades/${id && /^\d+$/.test(id) ? `?trade_id=${id}` : ''}`
}
