import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { COVER_STYLES, type CoverState, type CoverStyle, type HomeCover } from '../../lib/home'
import { Dialog } from '../ui'
import { Marquee } from './Marquee'
import { SensorTools } from './SensorControl'

type Said = CoverState | undefined
type Known = CoverState & { missing: false }

const known = (said: Said): Known | null => (said && !said.missing ? said : null)

/** How a cover stands, in the page's words: where, moving, offline, or gone from Home Assistant. */
export function coverWords(said: Said, aim: number | undefined, t: (key: string, options?: Record<string, unknown>) => string): { text: string; quiet: boolean; missing: boolean; moving: boolean; position: number | null } {
  if (!said) return { text: '…', quiet: true, missing: false, moving: false, position: null }
  if (said.missing) return { text: t('homePage.sensors.missing'), quiet: true, missing: true, moving: false, position: null }
  if (said.unavailable || said.position === null || said.position === undefined) return { text: t('homePage.offline'), quiet: true, missing: false, moving: false, position: null }
  const position = aim ?? said.position
  if (aim === undefined && said.moving) return { text: t(said.moving === 'up' ? 'homePage.covers.opening' : 'homePage.covers.closing', { pct: position }), quiet: false, missing: false, moving: true, position }
  const text = position === 0 ? t('homePage.covers.closed') : position === 100 ? t('homePage.covers.open') : `${position} %`
  return { text, quiet: false, missing: false, moving: false, position }
}

/** A small shutter: the share of the window it covers, for the icon of a pill and the dot of a chip. */
export function ShutterIcon({ position }: { position: number | null }) {
  const down = Math.round((1 - (position ?? 0) / 100) * 11.6)
  return (
    <svg width="15" height="15" viewBox="0 0 16 16" aria-hidden>
      <rect x="1.5" y="1.5" width="13" height="13" rx="1.5" fill="none" stroke="currentColor" strokeWidth="1.4" />
      <rect x="2.2" y="2.2" width="11.6" height={down} fill="currentColor" opacity=".55" />
    </svg>
  )
}

interface Props {
  element: HomeCover
  said: Said
  arranging: boolean
  wide: boolean
  width: number | null
  onDetails: () => void
  onStyle: (style: CoverStyle) => void
  onRemove: () => void
  haName: string
  onLabel: (label: string) => void
}

/**
 * A shutter or blind in one of the styles of its board of sketches, showing
 * where it stands and nothing to press but its read-only details.
 */
export function CoverControl({ element, said, arranging, wide, width, onDetails, onStyle, onRemove, haName, onLabel }: Props) {
  const { t } = useTranslation()
  const info = known(said)
  const words = coverWords(said, undefined, t)
  const name = element.label || info?.name || element.name
  const state = `cover ${words.moving ? 'is-moving' : ''} ${words.quiet && !words.missing ? 'is-offline' : ''} ${words.missing ? 'is-missing' : ''}`
  const main = {
    onClick: () => {
      if (!arranging) onDetails()
    },
    onContextMenu: (event: React.MouseEvent<HTMLElement>) => {
      if (arranging) return
      event.preventDefault()
      onDetails()
    },
    tabIndex: arranging ? -1 : 0,
    role: 'button',
    'aria-label': `${name}: ${words.text}`,
    'data-main': '',
  }
  const sized = wide ? { width: '100%' } : width !== null ? { width } : undefined
  const bar = words.position ?? 0
  let face: ReactNode
  if (element.style === 'pill' || element.style === 'tilt') {
    face = (
      <div className={element.style === 'tilt' ? 'grid gap-1' : ''} style={element.style === 'tilt' ? sized : undefined}>
        <div className={`sensor-pill ${state} cursor-pointer`} style={element.style === 'tilt' ? undefined : sized} {...main}>
          <span className="sensor-icon cover-icon"><ShutterIcon position={words.position} /></span>
          <Marquee text={name} className="flex-1 font-medium" />
          <span className="sensor-state num" data-state>{words.text}</span>
          {!words.quiet && <span className="cover-bar" aria-hidden><i style={{ width: `${bar}%` }} /></span>}
        </div>
        {element.style === 'tilt' && <Slats element={element} info={info} />}
      </div>
    )
  } else if (element.style === 'chip') {
    face = (
      <span className={`sensor-chip ${state} cursor-pointer`} style={sized} {...main}>
        <span className="cover-mini" aria-hidden><i style={{ height: `${100 - bar}%` }} /></span>
        <Marquee text={name} />
        <span className="num text-muted" data-state>{words.text}</span>
      </span>
    )
  } else if (element.style === 'tile') {
    face = (
      <div className={`sensor-tile reading ${state} cursor-pointer`} {...main}>
        <Marquee text={name} className="text-[11.5px] text-muted" />
        <span className="num text-[24px] font-semibold mt-1 leading-tight" data-state>{words.position === 0 && !words.moving ? t('homePage.covers.closedWord') : words.position === 100 && !words.moving ? t('homePage.covers.openWord') : words.quiet || words.moving ? words.text : `${words.position} %`}</span>
      </div>
    )
  } else if (element.style === 'window') {
    face = (
      <div className={`sensor-draw cover-window ${state} cursor-pointer`} {...main}>
        <WindowShutter position={words.position} moving={words.moving ? info?.moving ?? null : null} />
        <Marquee text={name} className="text-[12px] mt-1" />
        <div className="sensor-state text-[11px] num" data-state>{words.text}</div>
      </div>
    )
  } else {
    face = (
      <div className={`sensor-draw cover-slider ${state} cursor-pointer`}>
        <div className="cover-track" {...main}>
          <span className="cover-track-down" style={{ height: `${100 - bar}%` }} />
          <span className="cover-track-handle" style={{ top: `calc(${100 - bar}% - 3px)` }} />
        </div>
        <Marquee text={name} className="text-[12px] mt-1" />
        <div className="sensor-state text-[11px] num" data-state>{words.text}</div>
      </div>
    )
  }
  return (
    <div className={`relative ${wide && (element.style === 'pill' || element.style === 'tilt') ? 'w-full' : 'w-fit'}`} data-cover={element.entity_id} data-style={element.style}
      data-position={words.position ?? undefined}>
      {face}
      {arranging && (
        <SensorTools styles={COVER_STYLES} current={element.style} group="coverStyles" onStyle={(style) => onStyle(style as CoverStyle)} onRemove={onRemove}
          removeLabel={t('homePage.covers.remove')} width={width} wide={wide} rename={{ label: element.label ?? '', fallback: haName, onLabel }} />
      )}
    </div>
  )
}

/** A window with its shutter let down, slats as lines; an arrow beside it while it moves. */
export function WindowShutter({ position, moving }: { position: number | null; moving: 'up' | 'down' | null }) {
  const top = 16
  const bottom = 96
  const down = (1 - (position ?? 0) / 100) * (bottom - top)
  const slats: number[] = []
  for (let y = top + 6; y < top + down; y += 6) slats.push(y)
  return (
    <svg width="110" height="108" viewBox="0 0 110 108" aria-hidden data-down={Math.round(down)}>
      <rect x="18" y="8" width="74" height="94" rx="3" fill="none" stroke="color-mix(in srgb, var(--nd-text) 30%, transparent)" strokeWidth="2" />
      <rect x="18" y="8" width="74" height="9" rx="2" fill="color-mix(in srgb, var(--nd-text) 22%, transparent)" />
      <rect x="24" y={top} width="62" height={bottom - top} fill="rgba(125, 211, 252, 0.16)" />
      <line x1="55" y1={top} x2="55" y2={bottom} stroke="color-mix(in srgb, var(--nd-text) 35%, transparent)" />
      <rect x="24" y={top} width="62" height={down} fill="rgba(203, 213, 225, 0.85)" />
      {slats.map((y) => <line key={y} x1="24" x2="86" y1={y} y2={y} stroke="rgba(15, 23, 42, 0.55)" strokeWidth="1" />)}
      <rect x="24" y={top + down - 3} width="62" height="3" fill="rgb(148, 163, 184)" />
      {moving && <text x="96" y={top + down + 4} style={{ fill: 'rgb(167, 139, 250)', fontSize: 13 }}>{moving === 'up' ? '▲' : '▼'}</text>}
    </svg>
  )
}

/** The slats of a blind under its pill: their angle, shown read-only. */
function Slats({ element, info }: { element: HomeCover; info: Known | null }) {
  const { t } = useTranslation()
  if (!info?.tiltable) return <span className="text-[11px] text-faint pl-3" data-no-slats>{t('homePage.covers.noSlats')}</span>
  const shown = info.tilt ?? 0
  return (
    <div className="flex items-center gap-2.5 text-[12px] text-muted pl-3" data-slats aria-label={t('homePage.covers.slatsOf', { name: element.label || info.name })}>
      {t('homePage.covers.slats')}
      <svg width="84" height="20" viewBox="0 0 84 20" aria-hidden>
        {[0, 1, 2, 3, 4, 5].map((index) => {
          // Closed slats stand upright, open ones lie flat: 0 is closed, 100 open, as in Home Assistant.
          const turn = 90 - shown * 0.9
          const cx = 8 + index * 14
          const dx = Math.cos((turn * Math.PI) / 180) * 5
          const dy = Math.sin((turn * Math.PI) / 180) * 5
          return <line key={index} x1={cx - dx} y1={10 - dy} x2={cx + dx} y2={10 + dy} stroke="rgba(203, 213, 225, 0.85)" strokeWidth="3" strokeLinecap="round" />
        })}
      </svg>
      <span className="num text-[var(--nd-text)] w-10 text-right" data-tilt>{shown} %</span>
    </div>
  )
}

interface DetailsProps {
  name: string
  said: Said
  onClose: () => void
}

/** A cover's details: where it stands and, where it has them, its slats, read-only. */
export function CoverDetails({ name, said, onClose }: DetailsProps) {
  const { t } = useTranslation()
  const info = known(said)
  const words = coverWords(said, undefined, t)
  return (
    <Dialog open onClose={onClose} title={name} size="sm">
      <div className="grid gap-5" data-cover-details>
        <div className="flex items-baseline gap-2.5">
          <span className="num text-3xl font-semibold" data-position>{words.position === null ? '–' : `${words.position} %`}</span>
          <span className={`text-sm ${words.moving ? 'cover-moving-text' : 'text-muted'}`}>
            {words.quiet ? words.text : words.moving ? t(info?.moving === 'up' ? 'homePage.covers.openingWord' : 'homePage.covers.closingWord')
              : words.position === 0 ? t('homePage.covers.closed') : t('homePage.covers.open')}
          </span>
        </div>
        {info?.tiltable && (
          <div className="flex items-center justify-between text-sm">
            <span className="font-medium">{t('homePage.covers.slats')}</span>
            <span className="num" data-tilt>{info.tilt ?? 0} %</span>
          </div>
        )}
        {info && !info.tiltable && <p className="text-[11.5px] text-faint">{t('homePage.covers.noSlatsHere')}</p>}
      </div>
    </Dialog>
  )
}
