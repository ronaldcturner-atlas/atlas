import test from 'node:test'
import assert from 'node:assert/strict'
import worker from './resend-filter.mjs'

const inbox = 'https://events.atlasscheduling.com/resend'
const atlas = 'https://www.atlasscheduling.com/api/notifications/webhooks/resend/'
const regular = 'ATLAS Beta <notifications@mail.atlasscheduling.com>'
const demo = 'ATLAS Demo <access@verify.atlasscheduling.com>'
const event = from => ({ type: 'email.delivered', data: {
  email_id: 'example', from, subject: 'A sample subject', to: ['test@example.invalid'],
} })
const signature = { 'svix-id': 'example', 'svix-timestamp': 'example', 'svix-signature': 'example' }
const headers = { 'content-type': 'application/json; charset=utf-8', ...signature, cookie: 'private', authorization: 'private' }

for (const [label, value, expected, upstream, options] of [
  ['Demo sender', event(demo), 200],
  ['Demo bare address', event('access@verify.atlasscheduling.com'), 200],
  ['ATLAS text in Demo subject', { ...event(demo), data: { ...event(demo).data, subject: regular } }, 200],
  ['ATLAS sender', event(regular), 200, 200],
  ['ATLAS bare address', event('notifications@mail.atlasscheduling.com'), 200, 200],
  ['unknown sender', event('test@example.invalid'), 503],
  ['missing sender', event(), 503],
  ['other event', { ...event(regular), type: 'email.sent' }, 503],
  ['malformed', '{', 400],
  ['oversized stream', 'x'.repeat(262145), 413],
  ['missing signature header', event(regular), 400, undefined, { headers: { ...headers, 'svix-signature': '' } }],
  ['unrelated path', event(regular), 404, undefined, { url: inbox + '/other' }],
  ['ATLAS unavailable', event(regular), 503, 0],
  ['ATLAS failure', event(regular), 503, 503],
  ['ATLAS redirect', event(regular), 503, 302],
  ['ATLAS rejects signature', event(regular), 503, 401],
  ['unexpected media type', event(regular), 415, undefined, { headers: { ...headers, 'content-type': 'text/plain' } }],
]) {
  test(label, async t => {
    const body = typeof value === 'string' ? value : JSON.stringify(value, null, 2) + '\n'
    const request = new Request(options?.url ?? inbox, { method: 'POST', headers: options?.headers ?? headers, body })
    const forward = t.mock.method(globalThis, 'fetch', async () => {
      if (!upstream) throw new Error('offline')
      return new Response(null, { status: upstream })
    })
    const response = await worker.fetch(request)
    assert.equal(response.status, expected)
    assert.equal(forward.mock.callCount(), upstream === undefined ? 0 : 1)
    if (upstream === undefined) return
    const [url, sent] = forward.mock.calls[0].arguments
    assert.equal(url, atlas)
    assert.equal(sent.method, 'POST')
    assert.equal(sent.redirect, 'manual')
    assert.deepEqual(Buffer.from(sent.body), Buffer.from(body))
    assert.deepEqual(Object.fromEntries(sent.headers), { 'content-type': 'application/json', ...signature })
  })
}
