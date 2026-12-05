import type { Member } from './protocol'

const palette = ['#2d77a3', '#9861bd', '#bf6550', '#26806c', '#a27627', '#b6507a']

export function memberColor(member: Member): string {
  if (member.color && /^#[\da-f]{6}$/i.test(member.color)) return member.color
  let hash = 0
  for (const char of member.id) hash = (hash * 31 + char.charCodeAt(0)) | 0
  return palette[(hash >>> 0) % palette.length]!
}

export function initials(name: string): string {
  return Array.from(name.trim()).slice(0, 2).join('').toLocaleUpperCase()
}

export function summary(body: string): string {
  return body.replace(/\s+/g, ' ').slice(0, 90) || '（空消息）'
}

export function mentionParts(body: string, members: Member[]) {
  const names = members.flatMap((member) => [
    {
      text: member.display_name,
      boundary: false,
    },
    {
      text: member.id,
      boundary: true,
    },
  ]).filter((name) => name.text)
    .sort((a, b) => b.text.length - a.text.length)
    .map((name) => name.text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
      + (name.boundary ? '(?![\\p{L}\\p{N}_-])' : ''))
  if (!names.length) return [{
    text: body,
    mention: false,
  }]
  // Match backend/chat.py: display names are literal prefixes; ids require a boundary.
  const expression = new RegExp(`@(?:${names.join('|')})`, 'giu')
  const parts: {
    text: string
    mention: boolean
  }[] = []
  let end = 0
  for (const match of body.matchAll(expression)) {
    const index = match.index!
    if (index > end) parts.push({
      text: body.slice(end, index),
      mention: false,
    })
    parts.push({
      text: match[0],
      mention: true,
    })
    end = index + match[0].length
  }
  if (end < body.length) parts.push({
    text: body.slice(end),
    mention: false,
  })
  return parts
}
