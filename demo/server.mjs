import { createServer } from 'node:http'
import pg from 'pg'
import { application, assets } from './app.mjs'
import { configuration, mailer } from './config.mjs'
import { schema, clean } from './store.mjs'
import { provisionReader, readerRole, readLeads, sheetAccess } from './sheet-reader.mjs'

async function startSheetReader(db, database, env) {
  const password = env.DEMO_SHEET_DB_PASSWORD
  const publicKey = env.DEMO_SHEET_PUBLIC_KEY
  if (!publicKey && !password) return {}
  if (!password || [database.password, env.DEMO_CODE_KEY, env.DEMO_OWNER_SHA256].includes(password)) {
    throw new Error('Invalid sheet reader configuration')
  }
  const pool = new pg.Pool({ ...database, user: readerRole, password, max: 1 })
  pool.on('error', () => console.error('Demo sheet connection failed'))
  const sheet = sheetAccess(publicKey, () => readLeads(pool))
  const client = await db.connect()
  try {
    await provisionReader(client, password)
  } finally {
    client.release()
  }
  return { pool, sheet }
}

async function start() {
  const { database, key, ownerDigest, providerKey } = configuration(process.env)
  const pages = await assets()
  const db = new pg.Pool(database)
  db.on('error', () => console.error('Demo database connection failed'))
  const { rows } = await db.query(`SELECT current_database() AS name, current_user AS role,
    to_regclass('public.django_migrations') IS NOT NULL AS atlas`)
  if (rows[0].name !== database.database || rows[0].role !== database.user || rows[0].atlas) {
    throw new Error('Unexpected database')
  }
  await db.query(schema)
  await clean(db)
  const reader = providerKey ? await startSheetReader(db, database, process.env).catch(() => {
    // Configuration errors must not take guest verification or owner access offline.
    console.error('Demo sheet reader disabled. Check its dedicated settings.')
    return {}
  }) : {}
  setInterval(() => clean(db).catch(() => console.error('Demo cleanup failed')), 60000).unref()
  const server = createServer({ requestTimeout: 15000, headersTimeout: 10000 },
    application({ db, key, ownerDigest, pages, sheet: reader.sheet, send: providerKey ? mailer(providerKey) : null }))
  server.listen(Number(process.env.PORT || 3000), '::')
  process.on('SIGTERM', () => server.close(() => Promise.all([db.end(), reader.pool?.end()])))
}

start().catch(() => {
  console.error('Demo startup failed. Check the dedicated service configuration and database.')
  process.exit(1)
})
