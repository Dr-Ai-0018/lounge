// Pass this function to a Playwright runner with a page; no application dependency is needed.
async (page) => {
  const assert = (condition, message) => {
    if (!condition) throw new Error(message)
  }
  const wait = async (predicate, message) => {
    for (let attempt = 0; attempt < 100; attempt++) {
      if (await predicate()) return
      await page.waitForTimeout(30)
    }
    throw new Error(message)
  }
  const members = [
    { id: 'alex', display_name: 'Alex', kind: 'human', color: null },
    { id: 'willow', display_name: 'Willow', kind: 'agent', color: '#9861bd' },
    { id: 'rowan', display_name: 'Rowan', kind: 'agent', color: '#26806c' },
    { id: 'sora', display_name: 'Sora', kind: 'agent', color: null },
    { id: 'guest', display_name: '访客', kind: 'human', color: null },
  ]
  const base = Date.now() - 120_000
  const message = (id, author, body, reply_to = null) => ({
    id,
    author,
    body,
    reply_to,
    created_at: new Date(base + id * 1000).toISOString(),
    meta: {},
  })
  const initial = Array.from({ length: 20 }, (_, index) => message(
    index + 21,
    ['willow', 'willow', 'rowan', 'alex'][index % 4],
    index === 0 ? '<img src=x onerror="window.xss=1">\n你好 @Willow' : `第 ${index + 21} 条消息\n一起把想法做成。`,
    index === 19 ? 4 : null,
  ))
  let snapshot = {
    type: 'snapshot',
    me: 'alex',
    members,
    online: ['alex'],
    typing: [],
    messages: initial,
    has_more: true,
  }
  let current
  let connections = 0
  let nextId = 100
  const received = []
  const urls = []
  const errors = []
  const failures = []
  page.on('pageerror', (error) => errors.push(error.message))
  page.on('console', (event) => {
    if (event.type() === 'error' || event.type() === 'warning') errors.push(event.text())
  })
  page.on('requestfailed', (request) => failures.push(request.url()))
  await page.routeWebSocket(/\/ws(?:\?|$)/, (ws) => {
    current = ws
    connections++
    urls.push(ws.url())
    ws.send(JSON.stringify(snapshot))
    ws.onMessage((raw) => {
      const event = JSON.parse(raw)
      received.push({ ...event, at: Date.now() })
      if (event.type !== 'message.send' || event.body === '[等待]') return
      setTimeout(() => {
        if (event.body === '[拒绝]') {
          ws.send(JSON.stringify({
            type: 'error',
            code: 'rejected',
            message: 'message is longer than 5 characters',
            client_id: event.client_id,
          }))
        } else {
          ws.send(JSON.stringify({
            type: 'message.created',
            message: { ...message(nextId++, 'alex', event.body, event.reply_to ?? null), created_at: new Date().toISOString() },
            client_id: event.client_id,
          }))
        }
      }, 120)
    })
  })
  const push = (event) => current.send(JSON.stringify(event))
  const input = page.locator('#message-input')
  const scroll = page.locator('.message-scroll')
  const sendCount = () => received.filter((event) => event.type === 'message.send').length
  await page.setViewportSize({ width: 1280, height: 860 })
  await page.goto('http://127.0.0.1:5173/?token=smoke-fixture')
  await page.locator('#message-40').waitFor()
  assert(urls[0].endsWith('/ws?token=smoke-fixture'), 'token passthrough')
  assert(await page.locator('#message-21 img').count() === 0, 'XSS must stay text')
  assert(await page.locator('#message-21 .mention').textContent() === '@Willow', 'mention highlight')
  assert(await page.locator('#message-22').evaluate((node) => node.classList.contains('grouped')), 'consecutive grouping')
  assert(await page.locator('#message-24').evaluate((node) => node.classList.contains('own')), 'own alignment')
  await page.locator('#message-40 .quote').click()
  await page.getByText('更早的消息，向上翻阅后可查看原文。').waitFor()
  await page.getByRole('button', { name: '关闭提示', exact: true }).click()

  // History insertion must keep the same message at the same visual offset.
  await scroll.evaluate((node) => { node.scrollTop = 20 })
  await wait(() => received.some((event) => event.type === 'history.before'), 'history request')
  const anchor = await scroll.evaluate((node) => {
    const row = [...node.querySelectorAll('[data-message-key]')]
      .find((item) => item.getBoundingClientRect().bottom > node.getBoundingClientRect().top)
    return { id: row.id, top: row.getBoundingClientRect().top }
  })
  push({ type: 'history', messages: Array.from({ length: 20 }, (_, index) => message(index + 1, 'rowan', `历史 ${index + 1}`)), has_more: false })
  await page.locator('#message-1').waitFor()
  const difference = await page.locator(`#${anchor.id}`).evaluate((node) => node.getBoundingClientRect().top) - anchor.top
  assert(Math.abs(difference) < 2, `history anchor moved ${difference}px`)
  push({ type: 'message.created', message: message(41, 'willow', '新消息到啦') })
  await page.getByRole('button', { name: '有新消息 ↓' }).waitFor()
  await page.getByRole('button', { name: '有新消息 ↓' }).click()
  assert(await scroll.evaluate((node) => node.scrollHeight - node.scrollTop - node.clientHeight < 3), 'bottom navigation')

  push({ type: 'typing', members: ['alex', 'willow', 'rowan', 'sora', 'guest'] })
  await page.getByText('Willow、Rowan、Sora等 4 人 正在输入…').waitFor()
  push({ type: 'presence', online: ['alex', 'guest'] })
  await wait(() => page.locator('.presence.online').count().then((count) => count === 2), 'presence updated')

  await input.fill('@')
  await page.locator('#mention-list').waitFor()
  await input.press('ArrowDown')
  await input.press('Tab')
  assert(await input.inputValue() === '@Willow ', 'keyboard mention completion')
  await input.fill('@')
  await input.press('Escape')
  assert(await page.locator('#mention-list').count() === 0, 'escape mention')
  await input.fill('第一行')
  await input.press('Shift+Enter')
  await input.press('x')
  assert((await input.inputValue()).includes('\n'), 'Shift+Enter newline')
  const beforeIme = sendCount()
  await input.dispatchEvent('compositionstart')
  await input.press('Enter')
  assert(sendCount() === beforeIme, 'IME Enter must not send')
  await input.dispatchEvent('compositionend')

  await page.locator('#message-41 .reply-action').click()
  await page.locator('.reply-preview').waitFor()
  await page.getByRole('button', { name: '取消回复' }).click()
  assert(await page.locator('.reply-preview').count() === 0, 'cancel reply')
  await page.locator('#message-41 .reply-action').click()
  await input.fill('收到 @Willow，谢谢')
  await input.press('Enter')
  await page.getByText('发送中', { exact: true }).waitFor()
  await wait(() => page.locator('[data-message-key^="pending-"]').count().then((count) => count === 0), 'optimistic reconciliation')
  assert(received.filter((event) => event.type === 'message.send').at(-1).reply_to === 41, 'reply_to payload')
  await page.locator('#message-100 .quote').click()
  await page.locator('#message-41.active').waitFor()

  await input.fill('[拒绝]')
  await input.press('Enter')
  await page.getByText('发送失败：消息过长，最多允许 5 个字符。').waitFor()
  const beforeRetry = sendCount()
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await wait(() => sendCount() === beforeRetry + 1, 'retry send')
  await page.getByText('发送失败：消息过长，最多允许 5 个字符。').waitFor()

  push({ type: 'message.delta', run_id: 1, author: 'willow', text: '流式' })
  push({ type: 'message.delta', run_id: 1, author: 'willow', text: '内容' })
  await page.locator('.draft').filter({ hasText: '流式内容' }).waitFor()
  push({ type: 'message.created', run_id: 1, message: { ...message(200, 'willow', '正式内容'), created_at: new Date().toISOString() } })
  await page.locator('#message-200').waitFor()
  assert(await page.locator('.draft').count() === 0, 'draft replaced')
  push({ type: 'message.delta', run_id: 2, author: 'rowan', text: '将被丢弃' })
  await page.locator('.draft').waitFor()
  push({ type: 'message.discarded', run_id: 2, author: 'rowan' })
  await wait(() => page.locator('.draft').count().then((count) => count === 0), 'draft discarded')
  const onEvents = received.filter((event) => event.type === 'typing' && event.on)
  assert(onEvents.every((event, index) => index === 0 || event.at - onEvents[index - 1].at >= 2950), 'typing throttle')
  assert(received.some((event) => event.type === 'typing' && !event.on), 'typing off')

  // Sent-but-unacknowledged messages fail visibly; only unsent messages are queued.
  await input.fill('[等待]')
  await input.press('Enter')
  await wait(() => received.some((event) => event.body === '[等待]'), 'unacknowledged sent')
  snapshot = { ...snapshot, messages: [message(300, 'rowan', '重新同步后的房间')], has_more: false }
  current.close({ code: 1011, reason: 'smoke reconnect' })
  await page.getByText('已断开 · 正在自动重连').waitFor()
  await input.fill('离线排队')
  await input.press('Enter')
  await wait(() => connections >= 2, 'reconnect')
  await page.locator('#message-300').waitFor()
  assert(await page.locator('#message-21').count() === 0, 'snapshot replaces state')
  await wait(() => received.some((event) => event.body === '离线排队'), 'queue flush after snapshot')
  assert(received.filter((event) => event.body === '[等待]').length === 1, 'never replay ambiguous send')
  await page.getByText('连接中断，未确认是否送达；请核对后重试。').waitFor()

  const layout = async () => page.evaluate(() => {
    const input = document.querySelector('.composer').getBoundingClientRect()
    return {
      overflow: document.documentElement.scrollWidth > innerWidth,
      bottom: input.bottom,
      height: innerHeight,
    }
  })
  assert(!(await layout()).overflow, 'desktop overflow')
  await page.setViewportSize({ width: 360, height: 740 })
  await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' })
  await input.fill(Array.from({ length: 12 }, (_, index) => `长文本 ${index}`).join('\n'))
  assert(await input.evaluate((node) => node.offsetHeight <= 144 && node.scrollHeight > node.clientHeight), 'six-line textarea cap')
  const mobile = await layout()
  assert(!mobile.overflow && mobile.bottom <= mobile.height, `mobile layout: ${JSON.stringify(mobile)}`)
  push({ type: 'message.delta', run_id: 'motion', author: 'willow', text: '低动效下也能阅读的草稿' })
  await page.locator('.stream-cursor').waitFor()
  assert(await page.locator('.stream-cursor').evaluate((node) => getComputedStyle(node).animationName === 'none'), 'reduced motion')
  await input.fill('@')
  await page.locator('#mention-list').waitFor()
  await input.press('Escape')
  await input.fill('')
  snapshot = { ...snapshot, messages: [], has_more: false }
  // Reload creates a fresh composer/store, without earlier failed optimistic sends.
  await page.reload()
  await page.getByText('还没有消息，打个招呼吧').waitFor()
  assert(errors.length === 0, `browser errors: ${errors.join('; ')}`)
  assert(failures.length === 0, `network failures: ${failures.join('; ')}`)
  // Leave a representative room ready for visual inspection by the runner.
  snapshot = { ...snapshot, messages: initial.slice(-6), typing: ['willow', 'rowan'] }
  await page.reload()
  await page.locator('#message-40').waitFor()
  await input.fill('@')
  await page.locator('#mention-list').waitFor()
  return {
    passed: ['snapshot', 'token', 'text-XSS', 'grouping', 'history anchor', 'new-message scroll', 'typing', 'presence', 'mention keys', 'IME', 'reply', 'optimistic ack', 'error/retry', 'draft lifecycle', 'reconnect/queue', 'empty state', 'desktop', '360px dark', 'reduced motion'],
    connections,
    historyAnchorDifference: difference,
    consoleErrors: errors,
    networkFailures: failures,
  }
}
