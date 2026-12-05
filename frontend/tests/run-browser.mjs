import { readFile, mkdir } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'

// Use an existing Playwright installation; this runner never installs packages.
const modulePath = process.env.LOUNGE_PLAYWRIGHT_MODULE || 'playwright'
const { chromium } = await import(modulePath)
const source = await readFile(new URL('./browser-smoke.js', import.meta.url), 'utf8')
const smoke = new Function(`return (${source})`)()
const artifacts = new URL('../.verification/', import.meta.url)
await mkdir(artifacts, { recursive: true })
const browser = await chromium.launch({ headless: true })
const page = await browser.newPage()
try {
  const result = await smoke(page)
  await page.screenshot({ path: fileURLToPath(new URL('mobile-dark.png', artifacts)) })
  await page.setViewportSize({ width: 1280, height: 860 })
  await page.emulateMedia({ colorScheme: 'light', reducedMotion: 'no-preference' })
  await page.locator('#message-input').press('Escape')
  await page.locator('#message-input').fill('')
  await page.screenshot({ path: fileURLToPath(new URL('desktop.png', artifacts)) })
  console.log(JSON.stringify(result, null, 2))
} catch (error) {
  await page.screenshot({ path: fileURLToPath(new URL('failure.png', artifacts)) })
  console.log(await page.evaluate(() => ({
    viewport: [innerWidth, innerHeight],
    scrollWidth: document.documentElement.scrollWidth,
    overflow: [...document.querySelectorAll('*')]
      .filter((node) => node.getBoundingClientRect().right > innerWidth + 1)
      .map((node) => ({
        tag: node.tagName,
        class: node.className,
        right: node.getBoundingClientRect().right,
      })),
  })))
  throw error
} finally {
  await browser.close()
}
