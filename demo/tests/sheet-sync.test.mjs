import test from 'node:test'
import assert from 'node:assert/strict'
import { syncDemoLeads } from '../../tools/sync-demo-leads.mjs'

const owner = 'owner@example.org'
const date = '2026-12-19T13:05:03.014Z'
const first = { email: '=test@example.org', first_verified: date, last_verified: date, visits: 1,
  contact_permission: true, contact_opt_in_at: date }

function fixture() {
  const file = { id: 'target', shared: false, permissions: [{ type: 'user', role: 'owner', emailAddress: owner }] }
  const properties = { sheetId: 0, title: 'Demo Leads', gridProperties: { rowCount: 2, columnCount: 26 } }
  const headings = ['Email', 'First verified (UTC)', 'Last verified (UTC)', 'Visits', 'Contact permission', 'Opt-in (UTC)']
  const rows = [{ values: headings.map(stringValue => ({ userEnteredValue: { stringValue } })) }]
  let batches = 0
  const api = {
    get_file_metadata: () => file,
    get_spreadsheet_metadata: () => ({ sheets: [{ properties }] }),
    get_spreadsheet_cells: ({ ranges }) => {
      const [, from, to] = ranges[0].match(/^'Demo Leads'!A(\d+):F(\d+)$/)
      return { sheets: [{ properties, data: [{ rowData: rows.slice(+from - 1, +to) }] }] }
    },
    batch_update_spreadsheet: ({ requests }) => {
      batches++
      assert.ok(requests.filter(r => r.updateCells).length <= 10)
      for (const { updateCells, appendDimension } of requests) {
        if (appendDimension) properties.gridProperties.rowCount += appendDimension.length
        else {
          const { range, rows: [updated] } = updateCells
          assert.equal(range.sheetId, 0)
          assert.equal(range.endColumnIndex, 6)
          assert.ok(range.endRowIndex <= properties.gridProperties.rowCount)
          rows[range.startRowIndex] = updated
        }
      }
      return { replies: [] }
    },
  }
  const tools = Object.fromEntries(Object.entries(api).map(([name, fn]) => [
    'mcp__codex_apps__google_drive_' + name, p => ({ structuredContent: fn(p) }),
  ]))
  const sync = leads => syncDemoLeads(tools, file.id, owner, async () => leads)
  return { file, rows, sync, batches: () => batches }
}

test('new leads, repeat visits, opt-out, sorted rows, and reruns stay one row per address', async () => {
  const { rows, sync, batches } = fixture()
  const input = [first, ...Array.from({ length: 11 }, (_, i) => ({ ...first, email: 'user' + i + '@example.org' }))]
  assert.equal((await sync(input)).added, 12)
  assert.equal(batches(), 2)
  assert.equal(rows[1].values[0].userEnteredValue.stringValue, '@')
  assert.equal(rows[1].values[0].chipRuns[0].chip.personProperties.email, first.email)
  assert.equal((await sync(input)).unchanged, 12)
  assert.equal(batches(), 2)
  ;[rows[1], rows[2]] = [rows[2], rows[1]]
  const again = { ...first, email: ' =TEST@example.org ', visits: 2,
    last_verified: '2026-12-20T13:00:00.000Z', contact_permission: false, contact_opt_in_at: null }
  const result = await sync([again])
  assert.equal(result.updated, 1)
  assert.equal(result.absentFromSourceKept, 11)
  assert.equal(rows.length, 13)
  assert.equal(rows[2].values[3].userEnteredValue.numberValue, 2)
  assert.equal(rows[2].values[4].userEnteredValue.stringValue, 'No')
  assert.deepEqual(rows[2].values[5], {})
  assert.equal((await sync([again])).unchanged, 1)
  assert.equal(batches(), 3)
})

test('changed access, duplicate addresses and changed headings stop the sync before writes', async () => {
  const { file, rows, sync, batches } = fixture()
  file.shared = true
  await assert.rejects(sync([first]), /private/)
  file.shared = false
  await assert.rejects(sync([first, first]), /duplicate/)
  rows[0].values[0].userEnteredValue.stringValue = 'Other'
  await assert.rejects(sync([first]), /headings/)
  assert.equal(batches(), 0)
})
