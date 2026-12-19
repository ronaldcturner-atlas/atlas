import { createServer } from 'node:http'
import pg from 'pg'
import { application, assets } from './app.mjs'
import { configuration, mailer } from './config.mjs'
import { schema, clean } from './store.mjs'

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
  setInterval(() => clean(db).catch(() => console.error('Demo cleanup failed')), 60000).unref()
  const server = createServer({ requestTimeout: 15000, headersTimeout: 10000 },
    application({ db, key, ownerDigest, pages, send: providerKey ? mailer(providerKey) : null }))
  server.listen(Number(process.env.PORT || 3000), '::')
  process.on('SIGTERM', () => server.close(() => db.end()))
}

start().catch(() => {
  console.error('Demo startup failed. Check the dedicated service configuration and database.')
  process.exit(1)
})
