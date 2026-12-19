const element = id => document.getElementById(id)
const status = element('status')
const rows = element('results')
const dialog = document.querySelector('dialog')
const format = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' })
let selected = null
let search = ''
let page = 0
let busy = false
let expires = 0

function signOut() {
  document.body.replaceChildren()
  location.replace('/owner-login')
}
window.addEventListener('pagehide', () => document.body.replaceChildren())
window.addEventListener('pageshow', event => { if (event.persisted) location.reload() })
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && expires && Date.now() >= expires) signOut()
})

async function request(path, data = {}) {
  const response = await fetch(path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    signal: AbortSignal.timeout(12000), cache: 'no-store',
  })
  if (response.status === 401) signOut()
  if (!response.ok) throw new Error()
  return response
}

async function run(action) {
  if (busy) return
  busy = true
  status.textContent = ''
  try {
    await action()
  } catch {
    status.textContent = 'Unable to complete the request. Please try again.'
  } finally {
    busy = false
  }
}

async function show(target, filter) {
  const result = await (await request('/leads/search', { page: target, search: filter })).json()
  if (!result.data.length && target > 0) return show(0, filter)
  page = target
  search = filter
  rows.replaceChildren()
  for (const lead of result.data) {
    const row = rows.insertRow()
    for (const text of [lead.email, format.format(new Date(lead.first_verified)),
      format.format(new Date(lead.last_verified)), lead.visits, lead.contact_opt_in_at ? 'Opted in' : 'No']) {
      row.insertCell().textContent = text
    }
    const button = document.createElement('button')
    button.textContent = 'Delete'
    button.className = 'danger'
    button.setAttribute('aria-label', 'Delete ' + lead.email)
    button.onclick = () => {
      selected = lead.id
      element('remove-email').textContent = lead.email
      dialog.returnValue = 'cancel'
      dialog.showModal()
    }
    row.insertCell().append(button)
  }
  if (!result.data.length) status.textContent = search ? 'No matching visitors.' : 'No verified visits yet.'
  element('previous').disabled = !page
  element('next').disabled = !result.more
  element('page').textContent = 'Page ' + (page + 1)
  element('export').disabled = !result.data.length
  element('export').textContent = search ? 'Export matches' : 'Export CSV'
}

element('filters').onsubmit = event => {
  event.preventDefault()
  void run(() => show(0, element('search').value.trim()))
}
element('previous').onclick = () => run(() => show(page - 1, search))
element('next').onclick = () => run(() => show(page + 1, search))
element('logout').onclick = () => {
  document.body.replaceChildren()
  void request('/auth/owner/exit').catch(() => {}).finally(signOut)
}
dialog.onclose = () => {
  if (dialog.returnValue !== 'delete' || selected === null) return
  const id = selected
  selected = null
  void run(async () => {
    await request('/leads/delete', { id })
    await show(page, search)
    status.textContent = 'Lead deleted.'
  })
}
element('export').onclick = () => run(async () => {
  const blob = await (await request('/leads/export', { search })).blob()
  const link = document.createElement('a')
  link.download = 'atlas-demo-leads.csv'
  link.href = URL.createObjectURL(blob)
  link.click()
  setTimeout(() => URL.revokeObjectURL(link.href), 1000)
})

void run(async () => {
  const now = Date.now()
  const { remaining } = await (await request('/auth/owner/check')).json()
  expires = now + remaining
  setTimeout(signOut, Math.max(0, expires - Date.now()))
  await show(0, '')
})
