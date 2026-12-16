/**
 * Tiles: the rows of a list as a compact grid of small tiles, each with its
 * label, value (and unit), a status dot and a truncated line of context. The
 * grid follows the card's width through container queries, so it stays useful
 * at two by two and fills out as the card grows.
 */
import { useTranslation } from 'react-i18next'

import { tLabel } from '../i18n/texts'
import { labelOf } from '../lib/customCard'
import { formatValue } from '../lib/format'
import { useDisguise } from '../lib/showcase'
import type { RenderProps } from './renderers'

type DotStatus = 'ok' | 'warn' | 'bad' | 'unknown' | 'accent'

/** A row's status, with anything unknown (including "off") drawn as the quiet grey dot. */
function tileStatus(value: unknown): DotStatus {
  if (value === 'ok' || value === 'warn' || value === 'bad' || value === 'accent') return value
  return 'unknown'
}

export function TilesCard({ data }: RenderProps) {
  const { t } = useTranslation()
  const disguise = useDisguise()
  const L = labelOf(data)
  const items = data?.items ?? []
  if (!items.length && !data?.error) {
    return (
      <div className="flex-1 flex items-center justify-center text-xs text-faint px-3 pb-3" data-testid="tiles-empty">
        {data?.meta?.empty ? L(String(data.meta.empty)) : t('card.nothing')}
      </div>
    )
  }
  const secondary = data?.secondary ?? []
  return (
    <div className="@container flex-1 min-h-0 min-w-0 flex flex-col">
      <ul
        className="scroll flex-1 min-h-0 min-w-0 overflow-y-auto grid content-start gap-1.5 p-1.5 grid-cols-2 @min-[300px]:grid-cols-3 @min-[420px]:grid-cols-4 @min-[560px]:grid-cols-5 @min-[720px]:grid-cols-6"
        data-testid="tiles-grid"
      >
        {items.map((item, index) => {
          const label = item.worded ? L(String(item.title ?? '')) : String(item.title ?? '')
          const status = tileStatus(item.status)
          const dot = item.emphasis ? 'accent' : status
          const subtitle = item.subtitle ? tLabel(String(item.subtitle)) : ''
          let value = ''
          let unit = ''
          if (typeof item.display === 'string') {
            value = disguise.free(L(item.display))
          } else if (item.value !== undefined && item.value !== null && item.value !== '') {
            const decimals = typeof item.decimals === 'number' ? item.decimals : undefined
            if (typeof item.value === 'number') {
              value = formatValue(item.value, '', decimals)
            } else {
              value = disguise.free(L(String(item.value)))
            }
            if (item.unit) unit = String(item.unit)
          }
          const full = [label, value && unit ? `${value} ${unit}` : value || unit, subtitle].filter(Boolean).join(' · ')
          return (
            <li
              key={String(item.id ?? index)}
              className="min-w-0 flex flex-col justify-center gap-0.5 rounded-lg border border-line bg-surface-hover px-2.5 py-2 overflow-hidden"
              data-testid="tile"
              data-status={status}
              title={full}
            >
              <div className="flex items-center gap-1.5 min-w-0">
                {/* An emphasised row (unread mail, a waiting job) is accented, not a fault. */}
                <span className="dot" data-status={dot} aria-hidden="true" />
                <span className="text-[11px] leading-tight text-muted truncate">{label}</span>
              </div>
              {(value || unit) && (
                <div className="num text-[15px] leading-tight font-semibold text-ink truncate">
                  {value}
                  {unit && <span className="text-[10px] text-muted font-medium ml-0.5">{unit}</span>}
                </div>
              )}
              {subtitle && <div className="text-[10px] leading-tight text-faint truncate">{subtitle}</div>}
            </li>
          )
        })}
      </ul>
      {secondary.length > 0 && (
        <div className="px-3 pb-2.5 pt-1 flex items-center gap-1.5 overflow-hidden border-t border-line min-w-0">
          {secondary.slice(0, 4).map((entry, index) => (
            <span key={index} className="chip min-w-0 overflow-hidden">
              <span className="truncate">{tLabel(entry.label)}</span>
              <b className="num shrink-0">{formatValue(entry.value, entry.unit)}</b>
            </span>
          ))}
        </div>
      )}
    </div>
  )
}
