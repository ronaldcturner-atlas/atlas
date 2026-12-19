import { readFile } from 'node:fs/promises'
import { isIP } from 'node:net'
import { makeStore, normalize, pageSize, lifetime } from './store.mjs'
import { sheetPath } from './sheet-reader.mjs'

export const origin = 'https://demo.atlasscheduling.com'
const cookies = { owner: '__Host-demo-owner', visitor: '__Host-demo-visitor' }
const paths = { owner: '/leads', visitor: '/walkthrough' }
const login = { owner: '/owner-login', visitor: '/' }
const formats = {
  html: 'text/html; charset=utf-8', css: 'text/css; charset=utf-8',
  js: 'text/javascript; charset=utf-8', png: 'image/png',
}

// There is no static directory, catch-all route, API proxy or guest fallback.
const files = {
  '/': ['public/access.html'],
  '/owner-login': ['public/access.html'],
  '/access.js': ['public/access.js'],
  '/access.css': ['public/access.css'],
  '/style.css': ['dist/style.css'],
  '/atlas-logo.png': ['dist/atlas-logo.png'],
  '/leads': ['public/leads.html', 'owner'],
  '/leads.js': ['public/leads.js', 'owner'],
  '/walkthrough': ['public/walkthrough.html', 'visitor'],
  '/walkthrough.js': ['dist/walkthrough.js', 'visitor'],
}
export async function assets() {
  const map = new Map()
  for (const [route, [file, scope]] of Object.entries(files)) {
    const data = await readFile(new URL(file, import.meta.url))
    map.set(route, { scope, data, type: formats[file.split('.').pop()] })
  }
  return map
}

function cookie(scope, value = '') {
  return cookies[scope] + '=' + value + '; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=' +
    (value ? lifetime[scope] : 0)
}

function readCookie(req, scope) {
  const entry = (req.headers.cookie || '').split(/;\s*/).find(c => c.startsWith(cookies[scope] + '='))
  const token = entry?.split('=')[1]
  return /^[a-f0-9]{64}$/.test(token) ? token : ''
}

function csv(data) {
  const rows = [['Email', 'First verified (UTC)', 'Last verified (UTC)', 'Visits', 'Contact permission', 'Opt-in (UTC)']]
  for (const row of data) {
    const email = /^[=+@-]/.test(row.email) ? "'" + row.email : row.email
    rows.push([email, row.first_verified.toISOString(), row.last_verified.toISOString(),
      row.visits, row.contact_opt_in_at ? 'Yes' : 'No', row.contact_opt_in_at?.toISOString() || ''])
  }
  return '\uFEFF' + rows.map(row => row.map(v => '"' + String(v).replaceAll('"', '""') + '"').join(',')).join('\r\n')
}

async function parse(req) {
  let raw = ''
  for await (const part of req) {
    if (raw.length + part.length > 2048) return null
    raw += part
  }
  try {
    const input = JSON.parse(raw)
    return input && typeof input === 'object' && !Array.isArray(input) ? input : null
  } catch {
    return null
  }
}

export function application({ db, key, ownerDigest, send, pages, sheet }) {
  const store = send ? makeStore({ db, key, ownerDigest, send }) : null

  return async (req, res) => {
    const json = (status, data = {}) => res.writeHead(status, { 'Content-Type': 'application/json' }).end(JSON.stringify(data))
    const redirect = location => res.writeHead(303, { Location: location }).end()
    res.setHeader('Cache-Control', 'private, no-store')
    res.setHeader('Referrer-Policy', 'no-referrer')
    res.setHeader('X-Content-Type-Options', 'nosniff')
    res.setHeader('X-Frame-Options', 'DENY')
    res.setHeader('X-Robots-Tag', 'noindex, nofollow')
    res.setHeader('Cross-Origin-Resource-Policy', 'same-origin')
    res.setHeader('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
    try {
      const route = req.url
      if (req.method === 'GET' && route === '/health') {
        await db.query('SELECT 1')
        return json(200, { ok: true })
      }
      if (!store) return json(503, { error: 'Demo access is not available yet.' })
      if (req.headers.host !== new URL(origin).host || req.headers['x-forwarded-proto'] !== 'https') return json(403)
      res.setHeader('Strict-Transport-Security', 'max-age=31536000')
      if (req.method === 'GET') {
        const file = pages.get(route)
        if (!file) return json(404)
        if (file.scope && !await store.authorized(file.scope, readCookie(req, file.scope))) {
          return route === paths[file.scope] ? redirect(login[file.scope]) : json(401)
        }
        return res.writeHead(200, { 'Content-Type': file.type }).end(file.data)
      }
      if (req.method !== 'POST' || req.headers.origin !== origin ||
          req.headers['content-type']?.split(';')[0] !== 'application/json') return json(403)
      const input = await parse(req)
      if (!input) return json(400)
      if (route === sheetPath && sheet) {
        const result = await sheet(input)
        return result ? json(200, result) : json(401)
      }
      const auth = /^\/auth\/(visitor|owner)\/(send|verify|exit|check)$/.exec(route)
      if (auth) {
        const [, scope, action] = auth
        const previous = readCookie(req, scope)
        if (action === 'exit') {
          await store.logout(previous)
          res.setHeader('Set-Cookie', cookie(scope))
          return json(200)
        }
        if (action === 'check') {
          const remaining = await store.authorized(scope, previous)
          return remaining ? json(200, { remaining }) : json(401)
        }

        const email = normalize(input.email)
        if (!email) return json(400)
        const remote = req.headers['x-real-ip']
        const ip = isIP(remote || '') ? remote : req.socket.remoteAddress
        if (action === 'send') {
          const nonce = await store.issue(scope, email, ip)
          return nonce ? json(200, { nonce }) : json(429)
        }
        if (typeof input.code !== 'string' || !/^\d{6}$/.test(input.code) ||
            typeof input.nonce !== 'string' || !/^[a-f0-9]{64}$/.test(input.nonce)) return json(400)
        const token = await store.verify(scope, email, input.nonce, input.code, input.contact, ip)
        if (!token) return json(401)
        if (previous) await store.logout(previous)
        res.setHeader('Set-Cookie', cookie(scope, token))
        return json(200)
      }
      if (!['/leads/search', '/leads/export', '/leads/delete'].includes(route)) return json(404)
      if (!await store.authorized('owner', readCookie(req, 'owner'))) return json(401)
      if (route === '/leads/delete') {
        if (!Number.isSafeInteger(input.id) || input.id < 1 || input.id > 2147483647) return json(400)
        await store.remove(input.id)
        return json(200)
      }
      const { search = '', page = 0 } = input
      if (typeof search !== 'string' || search.length > 254 || search.includes('\0') ||
          !Number.isSafeInteger(page) || page < 0 || page > 1000000) return json(400)
      if (route === '/leads/export') {
        const data = await store.list(search.trim(), null)
        return res.writeHead(200, {
          'Content-Type': 'text/csv; charset=utf-8',
          'Content-Disposition': 'attachment; filename="atlas-demo-leads.csv"',
        }).end(csv(data))
      }
      const rows = await store.list(search.trim(), page)
      return json(200, { data: rows.slice(0, pageSize), more: rows.length > pageSize })
    } catch {
      // Never put request bodies, addresses, codes or pg/provider errors in Railway logs.
      console.error('Demo request failed')
      return json(503)
    }
  }
}
