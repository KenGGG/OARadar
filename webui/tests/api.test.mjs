import assert from "node:assert/strict"
import test from "node:test"
import { api, patchApi, postApi, setUnauthorizedHandler } from "../src/lib/api.ts"
import { pollDelay } from "../src/lib/polling.ts"

test("writes preserve false values and the complete CSRF token", async t => {
  t.mock.method(globalThis, "fetch", async (_url, init) => {
    assert.equal(init.headers["x-csrf-token"], "abc==")
    assert.equal(init.body, "false")
    return new Response(null, { status: 204 })
  })
  const cookie = ["other=1", "oa_csrf=abc=="].join("; ")
  const original = Object.getOwnPropertyDescriptor(globalThis, "document")
  globalThis.document = { cookie }
  t.after(() => {
    if (original) Object.defineProperty(globalThis, "document", original)
    else Reflect.deleteProperty(globalThis, "document")
  })
  await postApi("/test", false)
  await patchApi("/test", false)
})

test("requests report expiry, backend details and malformed success responses", async t => {
  let expired = 0
  setUnauthorizedHandler(() => { expired++ })
  t.after(() => setUnauthorizedHandler(null))
  const replies = [
    new Response("", { status: 401 }),
    Response.json({ detail: "synthetic failure" }, { status: 409 }),
    new Response("<html>"),
  ]
  t.mock.method(globalThis, "fetch", () => replies.shift())
  await assert.rejects(api("/test"), /401|会话/)
  assert.equal(expired, 1)
  await assert.rejects(api("/test"), /synthetic failure/)
  await assert.rejects(api("/test"), /网页/)
})

test("polling backs off after failures and limits the longest interval", () => {
  assert.equal(pollDelay(true), 5000)
  assert.equal(pollDelay(false), 15000)
  assert.equal(pollDelay(true, 1), 10000)
  assert.equal(pollDelay(false, 10), 60000)
})
