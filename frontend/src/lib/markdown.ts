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

export function renderMarkdown(body: string, members: Member[]): string {
  return md.render(body, { members } satisfies RenderEnv)
}
