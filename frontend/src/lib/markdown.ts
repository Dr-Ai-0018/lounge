import MarkdownIt from 'markdown-it'
import type { Member } from './protocol'
import { mentionParts } from './presentation'

// Chat markdown: no raw HTML, no images (remote images would leak that you read a message),
// markdown-it's link validation rejects javascript:/vbscript:/file:/data: URLs.
const md = new MarkdownIt({
  html: false,
  linkify: true,
  breaks: true,
  typographer: false,
})
md.disable(['image', 'heading', 'lheading', 'hr'])
md.linkify.set({ fuzzyEmail: false })

const escape = md.utils.escapeHtml

md.renderer.rules.link_open = (tokens, index, options, _env, self) => {
  const token = tokens[index]!
  token.attrSet('target', '_blank')
  token.attrSet('rel', 'noopener noreferrer nofollow')
  return self.renderToken(tokens, index, options)
}

md.renderer.rules.text = (tokens, index, _options, env: RenderEnv) => {
  const content = tokens[index]!.content
  if (!env.members?.length || !content.includes('@')) return escape(content)
  return mentionParts(content, env.members)
    .map((part) => part.mention ? `<span class="mention">${escape(part.text)}</span>` : escape(part.text))
    .join('')
}

md.renderer.rules.fence = (tokens, index) => {
  const token = tokens[index]!
  const language = token.info.trim().split(/\s+/)[0] ?? ''
  const label = language ? `<span class="code-lang">${escape(language)}</span>` : '<span class="code-lang"></span>'
  return `<div class="code-block"><div class="code-head">${label}<button type="button" class="code-copy">复制</button></div>`
    + `<pre><code>${escape(token.content)}</code></pre></div>\n`
}
md.renderer.rules.code_block = md.renderer.rules.fence

interface RenderEnv {
  members?: Member[]
}

/**
 * Trim the unfinished tail of a reply that is still streaming, so markup that will change
 * meaning once it is closed (a lone `**`, an open backtick, a list marker being typed) does
 * not flash as literal characters first.
 */
export function tidyPartial(text: string): string {
  let out = text.replace(/(^|\n)[ \t]*(?:[-*+]|\d+[.)])?[ \t]*$/, '$1')
  const fence = /^```/gm
  const fences = out.match(fence)?.length ?? 0
  // Inside a code block everything is literal, except a closing fence still arriving.
  if (fences % 2 === 1) return out.replace(/\n`{1,3}$/, '\n')
  out = out.replace(/(?<!`)`{1,2}$/, '')
  // Blank out code (fenced blocks, then inline spans) and escapes with same-length filler, so
  // markers inside them are not counted and indices still line up with `out`.
  const blank = (match: string) => ' '.repeat(match.length)
  let masked = out.replace(/```[\s\S]*?```/g, blank).replace(/\\./g, blank)
  const ticks = [...masked.matchAll(/`/g)]
  if (ticks.length % 2 === 1) {
    out = out.slice(0, ticks.at(-1)!.index)
    masked = masked.slice(0, out.length)
  }
  masked = masked.replace(/`[^`\n]*`/g, blank)
  const bold = [...masked.matchAll(/\*\*/g)]
  if (bold.length % 2 === 1) out = out.slice(0, bold.at(-1)!.index)
  return out.replace(/(?<![*\\])\*$/, '')
}

export function renderMarkdown(body: string, members: Member[], partial = false): string {
  return md.render(partial ? tidyPartial(body) : body, { members } satisfies RenderEnv)
}
