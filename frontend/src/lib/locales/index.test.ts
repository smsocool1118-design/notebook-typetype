import { describe, it, expect } from 'vitest'
import fs from 'fs'
import path from 'path'
import { resources } from './index'
import { enUS } from './en-US'

const getKeys = (obj: Record<string, unknown>, prefix = ''): string[] => {
  return Object.keys(obj).reduce((res: string[], el) => {
    const val = obj[el]
    if (typeof val === 'object' && val !== null && !Array.isArray(val)) {
      return [...res, ...getKeys(val as Record<string, unknown>, prefix + el + '.')]
    }
    return [...res, prefix + el]
  }, [])
}

const getStrings = (obj: Record<string, unknown>, prefix = ''): Record<string, string> => {
  return Object.entries(obj).reduce<Record<string, string>>((result, [key, value]) => {
    const fullKey = prefix ? `${prefix}.${key}` : key
    if (typeof value === 'string') {
      result[fullKey] = value
    } else if (typeof value === 'object' && value !== null && !Array.isArray(value)) {
      Object.assign(result, getStrings(value as Record<string, unknown>, fullKey))
    }
    return result
  }, {})
}

const placeholders = (value: string) =>
  [...value.matchAll(/\{\{?[^{}]+\}\}?|%[sdif]/g)].map(match => match[0]).sort()

describe('Locale Parity', () => {
  const enKeys = getKeys(enUS)

  const locales = Object.entries(resources).filter(([code]) => code !== 'en-US')

  it.each(locales.map(([code, resource]) => [code, resource] as const))(
    '%s should have the same keys as en-US',
    (code, resource) => {
      const localeKeys = getKeys(resource.translation as Record<string, unknown>)

      const missing = enKeys.filter(key => !localeKeys.includes(key))
      const extra = localeKeys.filter(key => !enKeys.includes(key))

      expect(missing, `Missing keys in ${code}: ${missing.join(', ')}`).toEqual([])
      expect(extra, `Extra keys in ${code}: ${extra.join(', ')}`).toEqual([])
    },
  )

  it.each(locales.map(([code, resource]) => [code, resource] as const))(
    '%s should preserve interpolation placeholders',
    (code, resource) => {
      const english = getStrings(enUS)
      const translated = getStrings(resource.translation as Record<string, unknown>)
      const mismatches = Object.keys(english).filter(
        key => JSON.stringify(placeholders(english[key])) !== JSON.stringify(placeholders(translated[key])),
      )
      expect(mismatches, `Placeholder mismatches in ${code}: ${mismatches.join(', ')}`).toEqual([])
    },
  )

  it('non-baseline locale source files should not inherit en-US', () => {
    const allowedAliases = new Set(['en-SG', 'zh-SG'])
    const inherited = Object.keys(resources).filter(code => {
      if (code === 'en-US' || allowedAliases.has(code)) return false
      const source = fs.readFileSync(path.join(__dirname, code, 'index.ts'), 'utf-8')
      return source.includes('...enUS') || source.includes("from '../en-US'")
    })
    expect(inherited, `Locales still inheriting en-US: ${inherited.join(', ')}`).toEqual([])
  })
})

describe('Unused Key Detection', () => {
  it(
    'all en-US leaf keys should be referenced in source files',
    () => {
      const srcDir = path.resolve(__dirname, '../../..')
      const localesDir = path.resolve(__dirname)

      const files = fs.readdirSync(srcDir, { recursive: true }) as string[]
      const sourceFiles = files.filter(f => {
        const full = path.join(srcDir, f)
        if (full.startsWith(localesDir)) return false
        if (f.endsWith('.test.ts') || f.endsWith('.test.tsx')) return false
        return f.endsWith('.ts') || f.endsWith('.tsx')
      })

      // Normalize optional chaining (t?.common?.key → t.common.key)
      // so that keys like "common.errorDetails" match "common?.errorDetails"
      const corpus = sourceFiles
        .map(f => fs.readFileSync(path.join(srcDir, f), 'utf-8'))
        .join('\n')
        .replace(/\?\./g, '.')

      const leafKeys = getKeys(enUS)
      // These diagnostics are intentionally reserved for the connection
      // overlay's expandable troubleshooting panel.
      const reservedDiagnostics = new Set([
        'common.diagnosticInfo',
        'common.built',
        'common.frontendUrl',
        'common.checkConsoleLogs',
      ])
      const unused = leafKeys.filter(
        key => !corpus.includes(key) && !reservedDiagnostics.has(key),
      )

      expect(
        unused,
        `Found ${unused.length} unused i18n key(s):\n${unused.join('\n')}`,
      ).toEqual([])
    },
    30_000,
  )
})
