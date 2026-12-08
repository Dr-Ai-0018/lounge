import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import vm from 'node:vm'
import ts from 'typescript'

function load(name, globals = {}, imports = {}) {
  const source = readFileSync(new URL(`../src/lib/${name}.ts`, import.meta.url), 'utf8')
  const compiled = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
    },
  }).outputText
  const context = {
    exports: {},
    URL,
    URLSearchParams,
    require: (path) => {
      assert.ok(path in imports, `Unexpected import: ${path}`)
      return imports[path]
    },
    ...globals,
  }
  vm.runInNewContext(compiled, context)
  return context.exports
}

const protocol = load('protocol')

test('wire validation accepts engine numeric run ids and nullable colors/client ids', () => {
  const parse = (event) => protocol.parseServerEvent(JSON.stringify(event))
  assert.equal(parse({ type: 'message.discarded', run_id: 42, author: 'willow' }).run_id, 42)
  assert.equal(parse({ type: 'message.discarded', run_id: {}, author: 'willow' }), null)
  assert.equal(parse({ type: 'message.delta', run_id: 42, author: 'willow', text: 'hello' }), null)
  assert.equal(parse({
    type: 'error',
    code: 'rejected',
    message: 'message is empty',
    client_id: null,
  }).client_id, null)
  assert.equal(parse({
    type: 'snapshot',
    me: 'alex',
    members: [{
      id: 'alex',
      display_name: 'Alex',
      kind: 'human',
      color: null,
    }],
    online: [],
    typing: [],
    messages: [],
    has_more: false,
  }).members[0].color, null)
})

function harness() {
  const instances = []
  const scheduled = new Map()
  const transitions = []
  const events = []
  let timerId = 0
  class FakeSocket {
    static OPEN = 1
    readyState = 1
    sent = []
    constructor(url) {
      this.url = url
      instances.push(this)
    }
    send(raw) {
      this.sent.push(JSON.parse(raw))
    }
    close() {
      this.readyState = 3
      this.onclose?.({ code: 1011 })
    }
  }
  const module = load('socket', {
    window: {
      location: {
        href: 'https://example.test/?token=a%2Bb',
        protocol: 'https:',
        search: '?token=a%2Bb',
      },
    },
    WebSocket: FakeSocket,
    setTimeout(callback, delay) {
      scheduled.set(++timerId, {
        callback,
        delay,
      })
      return timerId
    },
    clearTimeout(id) {
      scheduled.delete(id)
    },
  }, { './protocol': protocol })
  const socket = module.createRoomSocket({
    onEvent: (event) => events.push(event.type),
    onState: (state) => transitions.push(state),
    onSent: (id) => events.push(`sent:${id}`),
    onError: (error) => events.push(error),
  })
  return {
    socket,
    instances,
    scheduled,
    transitions,
    events,
  }
}

test('reconnect delays grow exponentially and cap at 10 seconds; stop cancels timers', () => {
  const fixture = harness()
  fixture.socket.start()
  const delays = []
  for (let index = 0; index < 8; index++) {
    fixture.instances.at(-1).close()
    const [id, timer] = [...fixture.scheduled].at(-1)
    delays.push(timer.delay)
    fixture.scheduled.delete(id)
    timer.callback()
  }
  assert.deepEqual(delays, [500, 1000, 2000, 4000, 8000, 10000, 10000, 10000])
  fixture.socket.stop()
  assert.equal(fixture.scheduled.size, 0)
})

test('queue waits for snapshot; transient events and already sent messages are never replayed', () => {
  const fixture = harness()
  fixture.socket.start()
  const current = fixture.instances[0]
  assert.equal(current.url, 'wss://example.test/ws?token=a%2Bb')
  fixture.socket.send({
    type: 'message.send',
    body: 'queued',
    client_id: 'client-1',
  })
  assert.equal(fixture.socket.send({
    type: 'typing',
    on: true,
  }), false)
  assert.equal(current.sent.length, 0)
  const snapshot = JSON.stringify({
    type: 'snapshot',
    me: 'alex',
    members: [],
    online: [],
    typing: [],
    messages: [],
    has_more: false,
  })
  current.onmessage({ data: snapshot })
  assert.equal(current.sent.length, 1)
  assert.deepEqual(fixture.events, ['snapshot', 'sent:client-1'])
  current.close()
  const [id, timer] = [...fixture.scheduled].at(-1)
  fixture.scheduled.delete(id)
  timer.callback()
  const next = fixture.instances.at(-1)
  next.onmessage({ data: snapshot })
  assert.equal(next.sent.length, 0)
  fixture.socket.stop()
  next.onmessage({ data: snapshot })
  assert.equal(fixture.events.filter((event) => event === 'snapshot').length, 2)
})

test('mention tokenizer preserves text and follows backend display-name/id rules', () => {
  const { mentionParts, memberColor } = load('presentation')
  const members = [{
    id: 'bot-w',
    display_name: 'Willow',
    kind: 'agent',
  }]
  const text = '<img onerror=alert(1)> @Willow你好 @bot-w @bot-w-extra'
  const parts = mentionParts(text, members)
  assert.equal(parts.map((part) => part.text).join(''), text)
  assert.deepEqual(Array.from(parts.filter((part) => part.mention), (part) => part.text), ['@Willow', '@bot-w'])
  assert.equal(memberColor(members[0]), memberColor({ ...members[0] }))
})
