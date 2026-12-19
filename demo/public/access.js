const element = id => document.getElementById(id)
const owner = location.pathname === '/owner-login'
const prefix = owner ? '/auth/owner/' : '/auth/visitor/'
const email = element('email')
const code = element('code')
const status = element('status')
const submit = element('submit')
let nonce = ''
let cooldown

if (owner) {
  document.title = 'Owner sign-in | ATLAS Scheduling'
  element('title').textContent = 'Demo Leads'
  element('intro').textContent = 'Owner access only. Enter your designated email to receive a one-time sign-in code.'
  element('disclosure').hidden = true
}

function message(text, error = false) {
  status.textContent = text
  status.hidden = !text
  status.className = error ? 'login-error' : ''
}

function step(value) {
  nonce = value
  email.readOnly = Boolean(nonce)
  element('challenge').hidden = element('actions').hidden = code.disabled = !nonce
  code.required = Boolean(nonce)
  code.value = ''
  submit.textContent = nonce ? (owner ? 'Open Demo Leads' : 'Start the Demo') : 'Email me a code'
  if (nonce) code.focus()
  else email.focus()
}

async function request(verify) {
  if (submit.disabled) return
  submit.disabled = true
  element('change').disabled = true
  element('resend').disabled = true
  message(verify ? 'Checking your code…' : 'Requesting your code…')
  try {
    const response = await fetch(prefix + (verify ? 'verify' : 'send'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      signal: AbortSignal.timeout(15000),
      body: JSON.stringify({ email: email.value, nonce, code: code.value, contact: element('contact').checked }),
    })
    if (!response.ok) {
      if (response.status === 429) message('Too many attempts. Please wait before trying again.', true)
      else if (response.status === 400) message('Check your email address and try again.', true)
      else if (response.status === 401) message('That code is incorrect or expired. Check the latest email or request a new code.', true)
      else message('Verification is unavailable. Please try again shortly.', true)
      return
    }
    if (verify) {
      location.replace(owner ? '/leads' : '/walkthrough')
      return
    }
    step((await response.json()).nonce)
    message((owner ? 'If this is the owner address, check your inbox.' : 'Check your inbox.') + ' Your code expires in 10 minutes.')
    cooldown = setTimeout(() => {
      cooldown = null
      element('resend').disabled = false
    }, 60000)
  } catch {
    message('Unable to reach the Demo. Please try again.', true)
  } finally {
    submit.disabled = element('change').disabled = false
    element('resend').disabled = Boolean(cooldown)
  }
}

element('access').addEventListener('submit', event => {
  event.preventDefault()
  void request(Boolean(nonce))
})
element('resend').onclick = () => request(false)
element('change').onclick = () => {
  clearTimeout(cooldown)
  cooldown = null
  step('')
  message('')
}
