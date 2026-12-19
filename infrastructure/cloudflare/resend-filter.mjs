// Cloudflare custom domain only. No credentials, database, storage or request logging.
const inbox = "https://events.atlasscheduling.com/resend";
const atlas = "https://www.atlasscheduling.com/api/notifications/webhooks/resend/";
const signed = ["svix-id", "svix-timestamp", "svix-signature"];
const reply = status => new Response(null, { status });

export default {
  async fetch(request) {
    if (request.method !== "POST" || request.url !== inbox) return reply(404);
    const headers = new Headers({ "content-type": "application/json" });
    for (const key of signed) {
      const value = request.headers.get(key);
      if (!value) return reply(400);
      headers.set(key, value);
    }
    if (request.headers.get("content-type")?.split(";")[0].trim().toLowerCase() !== "application/json") return reply(415);
    const limit = 262144;
    if (Number(request.headers.get("content-length")) > limit || !request.body) return reply(413);
    const reader = request.body.getReader();
    const chunks = [];
    let size = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > limit) {
        await reader.cancel();
        return reply(413);
      }
      chunks.push(value);
    }
    const body = await new Blob(chunks).arrayBuffer();
    let event;
    try {
      event = JSON.parse(new TextDecoder("utf-8", { fatal: true, ignoreBOM: false }).decode(body));
    } catch {
      return reply(400);
    }
    if (event?.type !== "email.delivered" || !event.data?.email_id) return reply(503);
    const from = event.data.from;
    if (from === "ATLAS Demo <access@verify.atlasscheduling.com>" || from === "access@verify.atlasscheduling.com") return reply(200);
    if (from !== "ATLAS Beta <notifications@mail.atlasscheduling.com>" && from !== "notifications@mail.atlasscheduling.com") return reply(503);
    // ATLAS verifies the original signed bytes before accepting any event.
    try {
      const response = await fetch(atlas, { method: "POST", headers, body, redirect: "manual" });
      return reply(response.status === 200 ? 200 : 503);
    } catch {
      return reply(503);
    }
  }
};
