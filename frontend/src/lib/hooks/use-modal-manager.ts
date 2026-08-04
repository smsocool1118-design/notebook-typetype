'use client'

import { useRouter, useSearchParams, usePathname } from 'next/navigation'

export type ModalType = 'source' | 'note' | 'insight'

export function useModalManager() {
  const router = useRouter()
  const searchParams = useSearchParams()
  const pathname = usePathname()

  // Read current modal state from URL params
  const modalType = searchParams?.get('modal') as ModalType | null
  const modalId = searchParams?.get('id')
  // Optional passage to scroll to / highlight when the modal opens (used by
  // retrieval citations to deep-link into the cited source text).
  const modalHighlight = searchParams?.get('highlight') || null

  interface OpenModalOptions {
    /** Text snippet to locate and highlight inside the opened content. */
    highlight?: string | null
  }

  /**
   * Open a modal by updating URL params without navigation
   * @param type - Type of modal to open (source, note, insight)
   * @param id - ID of the content to display
   * @param options - Optional deep-link hints (e.g. a passage to highlight)
   */
  const openModal = (type: ModalType, id: string, options?: OpenModalOptions) => {
    const params = new URLSearchParams(searchParams?.toString() || '')
    params.set('modal', type)
    params.set('id', id)
    if (options?.highlight) {
      // Keep the URL bounded; the highlighter only needs a locating prefix.
      params.set('highlight', options.highlight.slice(0, 160))
    } else {
      params.delete('highlight')
    }
    // Use scroll: false to prevent page from scrolling when modal state changes
    router.push(`${pathname}?${params.toString()}`, { scroll: false })
  }

  /**
   * Close the currently open modal by removing modal params from URL
   */
  const closeModal = () => {
    const params = new URLSearchParams(searchParams?.toString() || '')
    params.delete('modal')
    params.delete('id')
    params.delete('highlight')
    router.push(`${pathname}?${params.toString()}`, { scroll: false })
  }

  return {
    modalType,
    modalId,
    modalHighlight,
    openModal,
    closeModal,
    isOpen: !!modalType && !!modalId
  }
}
