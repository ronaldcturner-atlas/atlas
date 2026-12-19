export function configuration(env) {
  // During provisioning, only the database health check is available.
  const setupOnly = env.DEMO_SETUP_ONLY === 'true'
  // An explicit service identity and a fixed private endpoint guard against
  // pointing the Demo at the scheduling clone or the shared ATLAS database.
  if (env.RAILWAY_ENVIRONMENT_NAME !== 'mobile-beta' ||
      env.RAILWAY_GIT_BRANCH !== 'mobile-beta' ||
      env.RAILWAY_SERVICE_NAME !== 'atlas-demo' ||
      env.RAILWAY_PROJECT_ID !== 'e5e03001-7183-4c12-8766-2c52e49608e5' ||
      env.RAILWAY_ENVIRONMENT_ID !== 'f7eecb02-0e5a-4bb5-81e6-a1f15fa3ebb0' ||
      Object.keys(env).some(name => /^(DATABASE_URL|PG[A-Z_]+|ATLAS_.+|RESEND_API_KEY|SECRET_KEY|BACKEND_.+)$/.test(name)) ||
      !/^[a-f0-9]{64}$/.test(env.DEMO_OWNER_SHA256 || '') ||
      !/^[a-f0-9]{64}$/.test(env.DEMO_CODE_KEY || '') ||
      (env.DEMO_SETUP_ONLY !== undefined && !['true', 'false'].includes(env.DEMO_SETUP_ONLY)) ||
      (!setupOnly && !/^re_[A-Za-z0-9_-]{16,}$/.test(env.DEMO_RESEND_KEY || '')) ||
      !/^[!-~]{32,128}$/.test(env.DEMO_PG_PASSWORD || '') ||
      new Set([env.DEMO_CODE_KEY, env.DEMO_PG_PASSWORD, env.DEMO_OWNER_SHA256]).size !== 3) {
    throw new Error('Missing or unsafe Demo configuration')
  }
  return {
    database: { host: 'demo-leads.railway.internal', port: 5432, database: 'demo_leads',
      user: 'demo_user', password: env.DEMO_PG_PASSWORD, max: 5,
      connectionTimeoutMillis: 5000, statement_timeout: 8000 },
    key: env.DEMO_CODE_KEY, ownerDigest: env.DEMO_OWNER_SHA256,
    providerKey: setupOnly ? null : env.DEMO_RESEND_KEY,
  }
}

export function mailer(providerKey, request = fetch) {
  return async ({ scope, email, code }) => {
    const name = scope === 'owner' ? 'Demo Leads owner sign-in' : 'ATLAS Scheduling Demo'
    const result = await request('https://api.resend.com/emails', {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(8000),
      headers: { Authorization: 'Bearer ' + providerKey, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        from: 'ATLAS Demo <access@verify.atlasscheduling.com>', to: [email],
        subject: 'Your code for ' + name,
        text: 'Enter ' + code + ' for ' + name + '. It expires in 10 minutes. ' +
          'Do not share this code. If you did not request it, ignore this email.',
      }),
    })
    if (!result.ok || !(await result.json())?.id) throw new Error('Demo delivery failed')
  }
}
