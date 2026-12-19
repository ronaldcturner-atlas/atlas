// Called by the PC task using its existing Google Drive connection. Keep the
// sheet ID, owner's email, signing key and lead data out of the checkout.
export async function syncDemoLeads(tools, spreadsheetId, owner, readSource) {
  const headings = ['Email', 'First verified (UTC)', 'Last verified (UTC)', 'Visits', 'Contact permission', 'Opt-in (UTC)']
  const check = (condition, reason) => { if (!condition) throw new Error(reason) }
  const call = async (name, params) => {
    const result = await tools['mcp__codex_apps__google_drive_' + name](params)
    check(!result.isError && result.structuredContent, 'Google Sheets operation failed: ' + name)
    return result.structuredContent
  }
  const privateFile = async () => {
    const file = await call('get_file_metadata', {
      fileId: spreadsheetId, includePermissionsForView: 'published',
      fields: 'id,name,mimeType,trashed,shared,permissions(type,role,emailAddress,view)',
    })
    const p = file.permissions?.[0]
    check(file.id === spreadsheetId && file.shared === false && !file.trashed &&
      file.permissions.length === 1 && p.role === 'owner' && p.type === 'user' && p.emailAddress === owner,
    'Destination must be private to the designated owner')
  }
  await privateFile()
  const id = { spreadsheet_id: spreadsheetId }
  const meta = await call('get_spreadsheet_metadata', id)
  const tab = meta.sheets.find(s => s.properties.sheetId === 0)?.properties
  check(tab?.title === 'Demo Leads' && tab.gridProperties.columnCount >= 6, 'Demo Leads tab changed')
  const cells = async (start, end) => {
    const sheet = await call('get_spreadsheet_cells', {
      ...id, ranges: ["'Demo Leads'!A" + start + ':F' + end],
      cell_fields: 'userEnteredValue,formattedValue,dataValidation,chipRuns,userEnteredFormat(numberFormat)',
    })
    const data = sheet.sheets[0]
    check(data?.properties?.sheetId === 0 && data.data?.length === 1, 'Unexpected sheet response')
    return data.data[0].rowData ?? []
  }
  const normalize = value => value.trim().toLowerCase()
  const address = cell => cell?.chipRuns?.[0]?.chip?.personProperties?.email ?? cell?.userEnteredValue?.stringValue
  const numeric = c => c?.userEnteredValue?.numberValue
  const matches = (a, b) => {
    if (!a || normalize(address(a[0]) ?? '') !== address(b[0]) || numeric(a[3]) !== numeric(b[3]) ||
      a[4]?.userEnteredValue?.stringValue !== b[4].userEnteredValue.stringValue) return false
    return [1, 2, 5].every(i => numeric(b[i]) === undefined ? !a[i]?.userEnteredValue :
      Math.abs(numeric(a[i]) - numeric(b[i])) * 86400000 < 0.5 &&
      a[i]?.userEnteredFormat?.numberFormat?.type === 'DATE_TIME')
  }
  const records = new Map()
  let last = 1
  const capacity = tab.gridProperties.rowCount
  for (let start = 1; start <= capacity; start += 500) {
    const rows = await cells(start, Math.min(start + 499, capacity))
    if (start === 1) check(headings.every((h, i) => rows[0]?.values?.[i]?.userEnteredValue?.stringValue === h),
      'Lead headings have changed')
    rows.forEach(({ values = [] }, offset) => {
      const row = start + offset
      if (row === 1) return
      check(!values.some(c => c.dataValidation || c.userEnteredValue?.formulaValue), 'Unexpected validation or formula')
      if (!values.some(c => c.userEnteredValue || c.chipRuns?.length)) return
      const email = normalize(address(values[0]) ?? '')
      check(email.includes('@') && !records.has(email), 'Missing or duplicate sheet address')
      records.set(email, { row, values })
      last = row
    })
  }
  const source = await readSource()
  check(Array.isArray(source), 'Missing Demo Leads export')
  const seen = new Set()
  const changes = []
  let added = 0
  const stamp = s => {
    if (s === null) return {}
    const time = Date.parse(s)
    check(Number.isFinite(time) && new Date(time).toISOString() === s, 'Invalid UTC timestamp')
    return { userEnteredValue: { numberValue: time / 86400000 + 25569 },
      userEnteredFormat: { numberFormat: { type: 'DATE_TIME', pattern: 'yyyy-mm-dd hh:mm:ss.000' } } }
  }
  for (const lead of source) {
    const email = normalize(lead.email)
    check(!seen.has(email) && /^[!-~]+@[a-z0-9.-]+$/.test(email) && Number.isSafeInteger(lead.visits) &&
      lead.visits > 0 && lead.first_verified && lead.last_verified && lead.first_verified <= lead.last_verified &&
      lead.contact_permission === (lead.contact_opt_in_at !== null), 'Invalid or duplicate source record')
    seen.add(email)
    const values = [
      { userEnteredValue: { stringValue: '@' }, chipRuns: [{ startIndex: 0, chip: {
        personProperties: { email, displayFormat: 'EMAIL' },
      } }] },
      stamp(lead.first_verified), stamp(lead.last_verified),
      { userEnteredValue: { numberValue: lead.visits }, userEnteredFormat: { numberFormat: { type: 'NUMBER', pattern: '#,##0' } } },
      { userEnteredValue: { stringValue: lead.contact_permission ? 'Yes' : 'No' } }, stamp(lead.contact_opt_in_at),
    ]
    const previous = records.get(email)
    if (previous && matches(previous.values, values)) continue
    if (!previous) added++
    changes.push({ row: previous?.row ?? ++last, values, previous })
  }
  const missing = records.size - (seen.size - added)
  let size = capacity
  for (let i = 0; i < changes.length; i += 10) {
    const chunk = changes.slice(i, i + 10)
    const requests = []
    const end = Math.max(...chunk.map(c => c.row))
    if (end > size) {
      requests.push({ appendDimension: { sheetId: 0, dimension: 'ROWS', length: end - size } })
      size = end
    }
    // Recheck each destination immediately before writing, including after sorting.
    for (const { row, values, previous } of chunk) {
      if (row <= capacity) {
        const current = (await cells(row, row))[0]?.values ?? []
        check(previous ? JSON.stringify(current) === JSON.stringify(previous.values) :
          !current.some(c => c.userEnteredValue || c.dataValidation || c.chipRuns?.length), 'Destination row changed')
      }
      requests.push({ updateCells: {
        range: { sheetId: 0, startRowIndex: row - 1, endRowIndex: row, startColumnIndex: 0, endColumnIndex: 6 },
        rows: [{ values }], fields: 'userEnteredValue,chipRuns,userEnteredFormat.numberFormat',
      } })
    }
    await privateFile()
    await call('batch_update_spreadsheet', { ...id, requests })
    for (const { row, values } of chunk) {
      const after = (await cells(row, row))[0]?.values
      check(matches(after, values) && after[0].chipRuns?.[0]?.chip?.personProperties?.email === address(values[0]),
        'Could not verify Demo Leads row ' + row)
    }
  }
  return { verified: seen.size, added, updated: changes.length - added, unchanged: seen.size - changes.length,
    absentFromSourceKept: missing }
}
