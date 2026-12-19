import { createPublicKey, verify } from 'node:crypto'

// No database or owner credentials leave the Demo service. The only caller
// outside Railway holds a signing key, scoped to this exact request.
export const sheetPath = '/leads/sheet'
export const audience = 'POST https://demo.atlasscheduling.com' + sheetPath
export const readerRole = 'demo_sheet_reader'

export function sheetAccess(publicKey, read, now = Date.now) {
  const key = createPublicKey({ key: Buffer.from(publicKey, 'base64'), format: 'der', type: 'spki' })
  if (key.asymmetricKeyType !== 'rsa' || key.asymmetricKeyDetails.modulusLength !== 3072) {
    throw new Error('Invalid sheet verification key')
  }
  const used = new Map()
  return async input => {
    const { timestamp, nonce, signature } = input
    const time = now()
    if (Object.keys(input).length !== 3 || !Number.isSafeInteger(timestamp) ||
        Math.abs(time - timestamp) > 60000 || typeof nonce !== 'string' || !/^[a-f0-9]{64}$/.test(nonce) ||
        typeof signature !== 'string' || !/^[A-Za-z0-9+/]{512}$/.test(signature)) return null
    const bytes = Buffer.from([audience, timestamp, nonce].join('\n'))
    if (!verify('sha256', bytes, key, Buffer.from(signature, 'base64'))) return null
    for (const [id, expiry] of used) if (expiry < time) used.delete(id)
    if (used.has(nonce)) return null
    used.set(nonce, timestamp + 60000)
    return { leads: await read() }
  }
}

// Run once at startup on the already identity-checked, isolated Demo DB.
// Only the initial creation needs the password. Never reset an existing login.
export async function provisionReader(client, password) {
  if (!/^[a-f0-9]{64}$/.test(password)) throw new Error('Missing reader credential')
  await client.query('BEGIN')
  try {
    await client.query('SELECT pg_advisory_xact_lock(19287, 1)')
    const found = await client.query("SELECT 1 FROM pg_roles WHERE rolname = 'demo_sheet_reader'")
    if (!found.rows.length) {
      await client.query("SELECT set_config('demo.reader_password', $1, true)", [password])
      await client.query(`DO $body$
        BEGIN
          EXECUTE format('CREATE ROLE demo_sheet_reader LOGIN NOINHERIT NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 3 PASSWORD %L',
            current_setting('demo.reader_password'));
        END $body$`)
      await client.query('ALTER ROLE demo_sheet_reader SET default_transaction_read_only = on')
      await client.query('GRANT USAGE ON SCHEMA public TO demo_sheet_reader')
      await client.query(`GRANT SELECT (email, first_verified, last_verified, visits, contact_opt_in_at)
        ON public.demo_leads TO demo_sheet_reader`)
    }
    await client.query('COMMIT')
  } catch (error) {
    await client.query('ROLLBACK')
    throw error
  }
}

// Fail closed on privilege drift. Never use the normal application pool to export.
export async function readLeads(pool) {
  const client = await pool.connect()
  try {
    const { rows } = await client.query(`SELECT current_user = 'demo_sheet_reader'
      AND session_user = current_user AND current_database() = 'demo_leads'
      AND current_setting('transaction_read_only') = 'on'
      AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
      AND NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member = pg_roles.oid)
      AND NOT has_column_privilege('public.demo_leads', 'id', 'SELECT')
      AND NOT EXISTS (
        SELECT 1 FROM pg_class WHERE relnamespace = 'public'::regnamespace
          AND relkind IN ('r', 'p', 'v', 'm', 'f')
          AND (has_table_privilege(oid, 'DELETE, TRUNCATE, TRIGGER')
            OR has_any_column_privilege(oid, 'INSERT, UPDATE, REFERENCES')
            OR (relname <> 'demo_leads' AND has_any_column_privilege(oid, 'SELECT')))
      ) AS safe FROM pg_roles WHERE rolname = current_user`)
    if (rows[0]?.safe !== true) throw new Error('Unexpected sheet reader permissions')
    return (await client.query(`SELECT email, first_verified, last_verified, visits,
      contact_opt_in_at IS NOT NULL AS contact_permission, contact_opt_in_at
      FROM public.demo_leads ORDER BY last_verified DESC, email`)).rows
  } finally {
    client.release()
  }
}
