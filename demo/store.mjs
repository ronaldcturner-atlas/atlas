import { readFile } from 'node:fs/promises'
import { createHash, createHmac, randomBytes, randomInt } from 'node:crypto'

export const schema = await readFile(new URL('./schema.sql', import.meta.url), 'utf8')
export const pageSize = 50
export const lifetime = { owner: 900, visitor: 3600 }

export function normalize(value) {
  if (typeof value !== 'string' || !/^[!-~]+$/.test(value.trim())) return ''
  const email = value.trim().toLowerCase()
  const [local, domain, extra] = email.split('@')
  if (email.length > 254 || !domain || extra !== undefined ||
      !/^[a-z0-9.!#$%&'*+/=?^_{}|~-]{1,64}$/.test(local) ||
      local.startsWith('.') || local.endsWith('.') || local.includes('..') ||
      !domain.includes('.') || !domain.split('.').every(part =>
        /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(part))) return ''
  return email
}

export async function clean(db) {
  await db.query('DELETE FROM demo_codes WHERE expires <= now() OR remaining <= 0')
  await db.query('DELETE FROM demo_limits WHERE expires <= now()')
  await db.query('DELETE FROM demo_sessions WHERE expires <= now() OR idle_until <= now()')
}

export function makeStore({ db, key, ownerDigest, send }) {
  const hash = (...args) => createHmac('sha256', key).update(JSON.stringify(args)).digest('hex')
  const subjectFor = (scope, email) => hash('subject', scope, email)
  const ownerHash = subjectFor('owner', ownerDigest)
  const isOwner = email => createHash('sha256').update(email).digest('hex') === ownerDigest
  const random = () => randomBytes(32).toString('hex')

  async function limit(bucket, seconds, maximum) {
    const { rows } = await db.query(`
      INSERT INTO demo_limits(bucket, expires) VALUES ($1, now() + $2 * interval '1 second')
      ON CONFLICT (bucket) DO UPDATE SET
        uses = CASE WHEN demo_limits.expires <= now() THEN 1 ELSE demo_limits.uses + 1 END,
        expires = CASE WHEN demo_limits.expires <= now() THEN excluded.expires ELSE demo_limits.expires END
      WHERE demo_limits.expires <= now() OR demo_limits.uses < $3
      RETURNING uses`, [bucket, seconds, maximum])
    return rows.length === 1
  }

  async function issue(scope, email, ip) {
    const subject = subjectFor(scope, email)
    const nonce = random()
    if (!await limit(hash('send-ip', scope, ip), 3600, 20) ||
        !await limit(hash('cooldown', subject), 60, 1) ||
        !await limit(hash('hour', subject), 3600, 5)) return null
    if (scope === 'owner' && !isOwner(email)) return nonce
    if (!await limit(hash('send-global', scope), 3600, 100)) return null
    const code = String(randomInt(1_000_000)).padStart(6, '0')
    await db.query(`INSERT INTO demo_codes (subject, nonce, proof) VALUES ($1, $2, $3)
      ON CONFLICT (subject) DO UPDATE SET nonce = excluded.nonce, proof = excluded.proof,
      remaining = excluded.remaining, expires = excluded.expires`, [subject, nonce, hash(subject, nonce, code)])
    try {
      await send({ email, code, scope })
    } catch {
      await db.query('DELETE FROM demo_codes WHERE subject = $1 AND nonce = $2', [subject, nonce])
      throw new Error('Email delivery unavailable')
    }
    return nonce
  }

  async function verify(scope, email, nonce, code, contact, ip) {
    if (!await limit(hash('verify-ip', scope, ip), 600, 60)) return null
    if (scope === 'owner' && !isOwner(email)) return null
    const subject = subjectFor(scope, email)
    const proof = hash(subject, nonce, code)
    const token = random()
    // A row lock serializes competing claims. A successful claim consumes the code,
    // writes the verified visit and creates a new session in one atomic statement.
    const { rows } = await db.query(`
      WITH attempt AS (
        UPDATE demo_codes SET remaining = CASE WHEN proof = $3 THEN 0 ELSE remaining - 1 END
        WHERE subject = $1 AND nonce = $2 AND expires > now() AND remaining > 0
        RETURNING proof = $3 AS valid
      ), visit AS (
        INSERT INTO demo_leads (email, contact_opt_in_at)
        SELECT $4, CASE WHEN $5 THEN now() END FROM attempt WHERE valid AND $6 = 'visitor'
        ON CONFLICT (email) DO UPDATE SET visits = demo_leads.visits + 1, last_verified = now(),
          contact_opt_in_at = excluded.contact_opt_in_at
      )
      INSERT INTO demo_sessions (token_hash, scope, owner_hash, expires)
      SELECT $7, $6, $8, now() + $9 * interval '1 second' FROM attempt WHERE valid
      RETURNING scope`, [subject, nonce, proof, email, contact === true, scope,
      hash('session', token), scope === 'owner' ? ownerHash : null, lifetime[scope]])
    return rows.length ? token : null
  }

  async function authorized(scope, token) {
    if (!token) return false
    const { rows } = await db.query(`
      UPDATE demo_sessions SET idle_until = now() + interval '15 minutes'
      WHERE token_hash = $1 AND scope = $2 AND (scope <> 'owner' OR owner_hash = $3)
        AND expires > now() AND idle_until > now()
      RETURNING floor(extract(epoch FROM expires - now()) * 1000)::integer AS remaining`,
    [hash('session', token), scope, ownerHash])
    return rows[0]?.remaining || 0
  }

  async function list(search, page) {
    const { rows } = await db.query(`
      SELECT id, email, first_verified, last_verified, visits, contact_opt_in_at
      FROM demo_leads WHERE strpos(email, lower($1)) > 0
      ORDER BY last_verified DESC, id DESC LIMIT $2 OFFSET $3`,
      [search, page === null ? null : pageSize + 1, (page ?? 0) * pageSize])
    return rows
  }

  return { issue, verify, authorized, list,
    logout: token => db.query('DELETE FROM demo_sessions WHERE token_hash = $1', [hash('session', token)]),
    remove: id => db.query('DELETE FROM demo_leads WHERE id = $1', [id]),
  }
}
