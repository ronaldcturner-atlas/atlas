import test, { before, beforeEach, after } from 'node:test'
import assert from 'node:assert/strict'
import { createHash, randomBytes } from 'node:crypto'
import { createServer } from 'node:http'
import { PGlite } from '@electric-sql/pglite'
import { application, assets, origin } from '../app.mjs'
import { schema, clean } from '../store.mjs'
import { configuration, mailer } from '../config.mjs'

const owner = 'owner@example.org'
const email = 'visitor@example.org'
const ownerDigest = createHash('sha256').update(owner).digest('hex')
const db = new PGlite()
const inbox = []
const key = randomBytes(32).toString('hex')
let server, base

before(async () => {
  await db.exec(schema)
  const demo = application({ db, key, ownerDigest, pages: await assets(), send: async message => {
    if (message.email === 'fail@example.org') throw new Error('Simulated outage')
    inbox.push(message)
  } })
  server = createServer((req, res) => {
    req.headers.host = new URL(origin).host
    demo(req, res)
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  base = 'http://127.0.0.1:' + server.address().port
})

beforeEach(async () => {
  await db.exec('TRUNCATE demo_leads, demo_codes, demo_sessions, demo_limits')
  inbox.length = 0
})

after(async () => {
  server?.close()
  await db.close()
})

const call = (url, body, cookie = '', headers = {}) => fetch(base + url, {
  method: body === undefined ? 'GET' : 'POST', redirect: 'manual',
  headers: { origin, 'Content-Type': 'application/json', 'X-Forwarded-Proto': 'https', cookie, ...headers },
  body: JSON.stringify(body),
})
const leads = async () => (await db.query('SELECT * FROM demo_leads')).rows
const getCookie = r => r.headers.get('set-cookie')?.split(';')[0]

async function request(scope = 'visitor', address = email) {
  const result = await call('/auth/' + scope + '/send', { email: address })
  assert.equal(result.status, 200)
  const { nonce, code } = await result.json()
  assert.equal(code, undefined)
  return { nonce, email: address, code: inbox.at(-1)?.code }
}
async function login(scope = 'visitor', address = email) {
  const response = await call('/auth/' + scope + '/verify', await request(scope, address))
  assert.equal(response.status, 200)
  assert.match(response.headers.get('set-cookie'), /^__Host-demo-\w+=[a-f0-9]{64}; Path=\/; Secure; HttpOnly; SameSite=Strict; Max-Age=\d+$/)
  return getCookie(response)
}

test('setup allows only database health checks, even at the public hostname', async () => {
  const handler = application({ db, key, ownerDigest, pages: await assets(), send: null })
  const probe = createServer((req, res) => {
    req.headers.host = new URL(origin).host
    handler(req, res)
  })
  await new Promise(resolve => probe.listen(0, '127.0.0.1', resolve))
  try {
    const url = 'http://127.0.0.1:' + probe.address().port
    const headers = { origin, 'X-Forwarded-Proto': 'https', 'Content-Type': 'application/json' }
    assert.equal((await fetch(url + '/health', { headers })).status, 200)
    for (const path of ['/', '/leads', '/walkthrough', '/owner-login', '/walkthrough.js']) {
      assert.equal((await fetch(url + path, { headers })).status, 503)
    }
    for (const path of ['/auth/visitor/send', '/auth/owner/send', '/leads/export']) {
      const reply = await fetch(url + path, { method: 'POST', headers, body: JSON.stringify({ email }) })
      assert.equal(reply.status, 503)
    }
    assert.equal((await leads()).length, 0)
    assert.equal((await db.query('SELECT * FROM demo_codes')).rows.length, 0)
  } finally {
    await new Promise(resolve => probe.close(resolve))
  }
})

test('the public artifact and unauthenticated routes cannot open the walkthrough, owner page or ATLAS', async () => {
  assert.equal((await call('/')).status, 200)
  assert.equal((await call('/walkthrough')).headers.get('location'), '/')
  assert.equal((await call('/leads')).headers.get('location'), '/owner-login')
  for (const route of ['/leads.js', '/walkthrough.js']) assert.equal((await call(route)).status, 401)
  for (const route of ['/leads/search', '/leads/export', '/leads/delete']) assert.equal((await call(route, {})).status, 401)
  for (const route of ['/api/users/', '/api/optimizer/', '/demo', '/playground', '/server.mjs', '/.env', '/schema.sql']) {
    assert.equal((await call(route)).status, 404)
  }
  const bundle = (await assets()).get('/walkthrough.js').data.toString()
  assert.doesNotMatch(bundle, /Sign in as guest|\/api\/|VITE_BACKEND|DEMO_OWNER|DEMO_RESEND|demo-leads\.railway/)
  assert.match(bundle, /How many facilities/)
})

test('only verified visits count, concurrent redemption counts once, contact choice and email deduplicate', async () => {
  const data = await request()
  assert.match(data.code, /^\d{6}$/)
  assert.equal((await leads()).length, 0)
  const stored = JSON.stringify((await db.query('SELECT * FROM demo_codes')).rows)
  assert.ok(!stored.includes(email))
  const redeem = () => call('/auth/visitor/verify', { ...data, contact: true })
  const both = await Promise.all([redeem(), redeem()])
  assert.deepEqual(both.map(r => r.status).sort(), [200, 401])
  assert.equal((await redeem()).status, 401)
  const initial = (await leads())[0]
  assert.ok(initial.contact_opt_in_at)
  assert.equal(initial.visits, 1)
  await db.exec('DELETE FROM demo_limits')
  await login('visitor', email.toUpperCase())
  const updated = await leads()
  assert.equal(updated.length, 1)
  assert.equal(updated[0].visits, 2)
  assert.deepEqual(initial.first_verified, updated[0].first_verified)
  assert.equal(updated[0].contact_opt_in_at, null)
})

test('the owner address in the public Demo has no owner privileges, including forged cookies', async () => {
  const visitor = await login('visitor', owner)
  assert.equal((await call('/walkthrough', undefined, visitor)).status, 200)
  assert.equal((await call('/walkthrough.js', undefined, visitor)).status, 200)
  for (const cookie of [visitor, visitor.replace('visitor', 'owner'), 'sessionid=fake-atlas-cookie']) {
    assert.equal((await call('/leads', undefined, cookie)).status, 303)
    for (const path of ['search', 'export', 'delete']) {
      assert.equal((await call('/leads/' + path, { id: 1, owner: true }, cookie)).status, 401)
    }
  }
  const unauthorized = await request('owner', 'owner+alias@example.org')
  assert.equal(inbox.length, 1)
  assert.equal((await call('/auth/owner/verify', unauthorized)).status, 401)
  const claim = await request('owner', owner)
  assert.equal((await call('/auth/visitor/verify', claim)).status, 401)
  assert.equal((await call('/auth/owner/verify', { ...claim, email })).status, 401)
  assert.equal((await call('/auth/owner/verify', claim)).status, 200)
  assert.equal((await leads()).length, 1)
})

test('owner can search, export filtered formula-safe CSV and delete, and cannot reuse a signed-out session', async () => {
  await login()
  await login('visitor', '=test@example.org')
  const cookie = await login('owner', owner)
  assert.equal((await leads()).length, 2)
  const page = await call('/leads', undefined, cookie)
  assert.equal(page.status, 200)
  assert.match(page.headers.get('cache-control'), /no-store/)
  const check = await (await call('/auth/owner/check', {}, cookie)).json()
  assert.ok(check.remaining > 0 && check.remaining <= 900000)
  const { data } = await (await call('/leads/search', { search: 'ViSit' }, cookie)).json()
  assert.equal(data.length, 1)
  assert.equal(data[0].email, email)
  const csv = await (await call('/leads/export', { search: '=test' }, cookie)).text()
  assert.match(csv, /"'=test@example.org"/)
  assert.ok(!csv.includes(email))
  assert.equal((await call('/leads/delete', { id: data[0].id }, cookie, { origin: 'https://www.atlasscheduling.com' })).status, 403)
  assert.equal((await leads()).length, 2)
  assert.equal((await call('/leads/delete', { id: data[0].id }, cookie)).status, 200)
  assert.equal((await leads()).length, 1)
  await call('/auth/owner/exit', {}, cookie)
  assert.equal((await call('/leads/search', {}, cookie)).status, 401)
})

test('codes expire, are throttled, are replaced on resend and stop after five bad guesses', async () => {
  const first = await request()
  assert.equal((await call('/auth/visitor/send', { email })).status, 429)
  await db.exec('DELETE FROM demo_limits')
  const next = await request()
  const verify = input => call('/auth/visitor/verify', input)
  assert.equal((await verify(first)).status, 401)
  for (let i = 0; i < 5; i++) {
    assert.equal((await verify({ ...next, code: next.code === '000000' ? '111111' : '000000' })).status, 401)
  }
  assert.equal((await verify(next)).status, 401)
  const expired = await request('visitor', 'expired@example.org')
  await db.exec('UPDATE demo_codes SET expires = now()')
  assert.equal((await verify(expired)).status, 401)
  await clean(db)
  assert.equal((await db.query('SELECT * FROM demo_codes')).rows.length, 0)
  assert.equal((await leads()).length, 0)
})

test('absolute and idle expiry are enforced on the server', async () => {
  const visitor = await login()
  await db.exec('UPDATE demo_sessions SET idle_until = now()')
  assert.equal((await call('/auth/visitor/check', {}, visitor)).status, 401)
  const cookie = await login('owner', owner)
  await db.exec('UPDATE demo_sessions SET expires = now()')
  assert.equal((await call('/leads/export', {}, cookie)).status, 401)
  await clean(db)
  assert.equal((await db.query('SELECT * FROM demo_sessions')).rows.length, 0)
})

test('provider failure and invalid or cross-site requests do not create leads', async () => {
  const send = (email, headers) => call('/auth/visitor/send', { email }, '', headers)
  assert.equal((await send('fail@example.org')).status, 503)
  assert.equal((await db.query('SELECT * FROM demo_codes')).rows.length, 0)
  assert.equal((await send(email, { origin: 'https://other.example' })).status, 403)
  assert.equal((await send(email, { 'Content-Type': 'text/plain' })).status, 403)
  assert.equal((await send(email, { 'X-Forwarded-Proto': 'http' })).status, 403)
  assert.equal((await send('invalid\ncc:other@example.org')).status, 400)
  assert.equal((await send('x'.repeat(2100))).status, 400)
  assert.equal(inbox.length, 0)
  assert.equal((await leads()).length, 0)
})

test('production requires the dedicated database on the approved service, and email uses the Demo sender only', async () => {
  const env = {
    RAILWAY_ENVIRONMENT_NAME: 'mobile-beta', RAILWAY_GIT_BRANCH: 'mobile-beta', RAILWAY_SERVICE_NAME: 'atlas-demo',
    RAILWAY_PROJECT_ID: 'e5e03001-7183-4c12-8766-2c52e49608e5',
    RAILWAY_ENVIRONMENT_ID: 'f7eecb02-0e5a-4bb5-81e6-a1f15fa3ebb0',
    DEMO_OWNER_SHA256: ownerDigest, DEMO_CODE_KEY: key,
    DEMO_PG_PASSWORD: randomBytes(32).toString('hex'), DEMO_RESEND_KEY: 're_' + randomBytes(16).toString('hex'),
  }
  for (const patch of [{ DATABASE_URL: 'other' }, { PGHOST: 'other' }, { RESEND_API_KEY: 'other' },
    { RAILWAY_ENVIRONMENT_NAME: 'other' }, { RAILWAY_GIT_BRANCH: 'other' },
    { DEMO_OWNER_SHA256: '' }, { DEMO_CODE_KEY: '' }, { DEMO_RESEND_KEY: '' },
    { DEMO_PG_PASSWORD: '' }, { RAILWAY_SERVICE_NAME: 'backend-web' }]) {
    assert.throws(() => configuration({ ...env, ...patch }))
  }
  assert.equal(configuration(env).database.host, 'demo-leads.railway.internal')
  assert.equal(configuration({ ...env, DEMO_SETUP_ONLY: 'true', DEMO_RESEND_KEY: undefined }).providerKey, null)
  assert.equal(configuration({ ...env, DEMO_SETUP_ONLY: 'true' }).providerKey, null)
  assert.throws(() => configuration({ ...env, DEMO_SETUP_ONLY: 'true', DATABASE_URL: 'other' }))
  assert.throws(() => configuration({ ...env, DEMO_SETUP_ONLY: 'typo' }))
  await mailer(env.DEMO_RESEND_KEY, async (url, options) => {
    assert.equal(url, 'https://api.resend.com/emails')
    const message = JSON.parse(options.body)
    assert.deepEqual(message.to, [owner])
    assert.match(message.from, /@verify.atlasscheduling.com/)
    assert.match(message.text, /Demo Leads owner/)
    return Response.json({ id: 'simulated' })
  })({ email: owner, code: '000123', scope: 'owner' })
})
