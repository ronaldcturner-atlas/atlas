import test from 'node:test'
import assert from 'node:assert/strict'
import { generateKeyPairSync, randomBytes, sign } from 'node:crypto'
import { createServer } from 'node:http'
import { PGlite } from '@electric-sql/pglite'
import { application, origin } from '../app.mjs'
import { schema } from '../store.mjs'
import { audience, provisionReader, readLeads, sheetAccess, sheetPath } from '../sheet-reader.mjs'

const { publicKey, privateKey } = generateKeyPairSync('rsa', { modulusLength: 3072 })
const spki = publicKey.export({ type: 'spki', format: 'der' }).toString('base64')
function request(timestamp = Date.now(), target = audience) {
  const nonce = randomBytes(32).toString('hex')
  const signature = sign('sha256', Buffer.from([target, timestamp, nonce].join('\n')), privateKey)
  return { timestamp, nonce, signature: signature.toString('base64') }
}

test('sheet access is separate from visitor and owner sessions, fixed, signed and short-lived', async t => {
  let reads = 0
  const sheet = sheetAccess(spki, async () => { reads++; return [] })
  const demo = application({ db: {}, key: 'test', send: async () => {}, sheet })
  const server = createServer((req, res) => {
    req.headers.host = new URL(origin).host
    demo(req, res)
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  t.after(() => server.close())
  const post = (data, path = sheetPath, overrides = {}) => fetch('http://127.0.0.1:' + server.address().port + path, {
    method: 'POST', headers: { origin, 'Content-Type': 'application/json', 'X-Forwarded-Proto': 'https', ...overrides },
    body: JSON.stringify(data),
  })
  const valid = request()
  for (const body of [{}, { owner: true }, request(Date.now() - 61000), request(Date.now() + 90000),
    request(Date.now(), 'POST ' + origin + '/leads/delete'), { ...valid, nonce: '1'.repeat(64) },
    { ...valid, signature: 'A'.repeat(512) }, { ...valid, sql: 'SELECT 1' }]) {
    assert.equal((await post(body)).status, 401)
  }
  for (const role of ['visitor', 'owner']) {
    assert.equal((await post({}, sheetPath, { cookie: '__Host-demo-' + role + '=' + 'f'.repeat(64) })).status, 401)
  }
  assert.equal((await post(valid, sheetPath, { origin: 'https://other.example' })).status, 403)
  assert.equal((await post(valid, sheetPath, { 'X-Forwarded-Proto': 'http' })).status, 403)
  for (const path of ['/leads/delete', '/leads/search', '/leads/export']) {
    assert.equal((await post(valid, path)).status, 401)
  }
  assert.equal(reads, 0)
  const responses = await Promise.all([post(valid), post(valid)])
  assert.deepEqual(responses.map(r => r.status).sort(), [200, 401])
  const success = responses.find(r => r.ok)
  assert.equal(success.headers.get('set-cookie'), null)
  assert.match(success.headers.get('cache-control'), /no-store/)
  assert.deepEqual(await success.json(), { leads: [] })
  assert.equal(reads, 1)
})

test('a dedicated database login sees only the five source columns and cannot write, even without read-only mode', async t => {
  const initial = new PGlite()
  await initial.exec('CREATE DATABASE demo_leads')
  const loadDataDir = await initial.dumpDataDir()
  await initial.close()
  const db = new PGlite({ database: 'demo_leads', loadDataDir })
  t.after(() => db.close())
  await db.exec(schema)
  const secret = randomBytes(32).toString('hex')
  await provisionReader(db, secret)
  await provisionReader(db, secret)
  const pool = { connect: () => ({ query: db.query.bind(db), release() {} }) }
  await assert.rejects(readLeads(pool), /permissions/)
  await db.exec(`INSERT INTO demo_leads(email, visits) VALUES ('a@example.org', 3);
    INSERT INTO demo_leads(email, contact_opt_in_at) VALUES ('b@example.org', now())`)
  await db.exec(`BEGIN; GRANT SELECT ON demo_codes TO demo_sheet_reader;
    SET LOCAL SESSION AUTHORIZATION demo_sheet_reader; SET TRANSACTION READ ONLY`)
  await assert.rejects(readLeads(pool), /permissions/)
  await db.exec('ROLLBACK')
  await db.exec('SET SESSION AUTHORIZATION demo_sheet_reader')
  for (const query of ['SELECT id FROM demo_leads', 'SELECT * FROM demo_sessions',
    'SELECT * FROM demo_codes', 'SELECT * FROM demo_limits', 'DELETE FROM demo_leads',
    'UPDATE demo_leads SET visits = 1', "INSERT INTO demo_leads(email) VALUES ('c@example.org')",
    'TRUNCATE demo_leads']) {
    await assert.rejects(db.query(query), { code: '42501' })
  }
  await db.exec('SET default_transaction_read_only=on')
  const rows = await readLeads(pool)
  assert.equal(rows.length, 2)
  assert.deepEqual(Object.keys(rows[0]), ['email', 'first_verified', 'last_verified', 'visits', 'contact_permission', 'contact_opt_in_at'])
  assert.equal(rows.find(r => r.email === 'a@example.org').visits, 3)
  assert.equal(rows.find(r => r.email === 'a@example.org').contact_permission, false)
  assert.equal(rows.find(r => r.email === 'b@example.org').contact_permission, true)
})
