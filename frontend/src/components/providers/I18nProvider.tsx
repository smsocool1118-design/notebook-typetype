'use client'

import React, { useEffect, useState } from 'react'
import i18n from '@/lib/i18n'
import { LanguageLoadingOverlay } from '@/components/common/LanguageLoadingOverlay'
import { normalizeLanguageCode } from '@/lib/locales'

const RTL_LANGUAGES = new Set(['ar-SA', 'fa-IR', 'he-IL'])

function applyDocumentLanguage(language: string) {
  const normalized = normalizeLanguageCode(language)
  const root = document.documentElement
  root.lang = normalized
  root.dir = RTL_LANGUAGES.has(normalized) ? 'rtl' : 'ltr'
}

export function I18nProvider({ children }: { children: React.ReactNode }) {
  const [mounted, setMounted] = useState(false)

  useEffect(() => {
    applyDocumentLanguage(i18n.language)
    i18n.on('languageChanged', applyDocumentLanguage)
    setMounted(true)
    return () => {
      i18n.off('languageChanged', applyDocumentLanguage)
    }
  }, [])

  // Avoid hydration mismatch by waiting for mount
  if (!mounted) {
    return <div style={{ visibility: 'hidden' }}>{children}</div>
  }

  return (
    <>
      <LanguageLoadingOverlay />
      {children}
    </>
  )
}
