import { Activity, Palette, Trash2 } from 'lucide-react'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'

import { COVERS_STYLES, sceneHolds, type CoverState, type CoversStyle, type HomeCovers } from '../../lib/home'
import { coverWords } from './CoverControl'
import { Rename } from './Rename'

interface Props {
  element: HomeCovers
  covers: Record<string, CoverState>
  arranging: boolean
  wide: boolean
  width: number | null
  /** The details of one cover of the card. */
  onDetails: (entity: string) => void
  onStyle: (style: CoversStyle) => void
  onSensors: () => void
  onRemove: () => void
  onTitle: (title: string) => void
}

/**
 * F: covers of a group, each with where it stands and its details at a tap;
 * G: positions of the card's own, lit where the covers all stand. Read-only.
 */
export function CoversCard({ element, covers, arranging, wide, width, onDetails, onStyle, onSensors, onRemove, onTitle }: Props) {
  const { t } = useTranslation()
  const [choosing, setChoosing] = useState(false)
  const states = element.sensors.map((sensor) => covers[sensor.entity_id])
  const size = wide ? undefined : width !== null ? { width } : undefined
  const title = element.title || (element.style === 'scenes' ? t('homePage.covers.allCovers') : t('homePage.covers.group'))
  return (
    <div className={`relative ${wide ? 'w-full' : 'w-fit'}`} data-covers={element.id} data-style={element.style}>
      <div className="stat-card" style={size}>
        <div className="flex items-center gap-2">
          <b className="text-[13px] font-semibold truncate">{title}</b>
        </div>
        {element.style === 'group' ? (
          <ul className="grid gap-1.5 mt-2.5">
            {element.sensors.map((sensor) => {
              const said = covers[sensor.entity_id]
              const words = coverWords(said, undefined, t)
              const name = said && !said.missing && said.name ? said.name : sensor.name
              return (
                <li key={sensor.entity_id}>
                  <button type="button" className={`w-full flex items-center gap-2 text-[12.5px] text-left rounded-lg px-1 -mx-1 hover:bg-[var(--nd-surface-hover)] ${words.quiet ? 'text-muted' : ''}`}
                    onClick={() => !arranging && onDetails(sensor.entity_id)} data-member={sensor.entity_id} disabled={arranging}>
                    <span className="truncate flex-1 min-w-0">{name}</span>
                    {!words.quiet && <span className="cover-track-row" aria-hidden><i style={{ width: `${words.position ?? 0}%` }} /></span>}
                    <small className={`num text-[11px] whitespace-nowrap min-w-10 text-right ${words.missing ? 'text-bad' : words.moving ? 'cover-moving-text' : 'text-muted'}`}>
                      {words.quiet || words.moving ? words.text : `${words.position} %`}
                    </small>
                  </button>
                </li>
              )
            })}
          </ul>
        ) : (
          <div className="grid grid-cols-3 gap-2 mt-2.5">
            {(element.scenes ?? []).map((scene, index) => {
              const on = sceneHolds(scene, states)
              return (
                <div key={index} className={`cover-scene ${on ? 'is-on' : ''}`} data-scene={index} data-on={on ? '' : undefined}>
                  <span className="truncate block">{scene.name}</span>
                  <b className="num block text-[16px] mt-0.5">{scene.position} %</b>
                </div>
              )
            })}
          </div>
        )}
      </div>
      {arranging && (
        <>
          {!wide && <span className="home-grip" data-resize aria-hidden title={t('homePage.dragWidth')} />}
          <span className="home-tools" data-element-tool>
            <button type="button" className="btn btn-icon h-6 w-6 rounded-full glass-strong" onClick={() => setChoosing((open) => !open)} aria-label={t('homePage.chooseStyle')}
              title={t('homePage.chooseStyle')} aria-haspopup="menu" aria-expanded={choosing}>
              <Palette size={12} />
            </button>
            <button type="button" className="btn btn-icon h-6 w-6 rounded-full glass-strong" onClick={onSensors} aria-label={t('homePage.stats.chooseSensors')} title={t('homePage.stats.chooseSensors')}>
              <Activity size={12} />
            </button>
            <Rename label={element.title} fallback={element.style === 'scenes' ? t('homePage.covers.allCovers') : t('homePage.covers.group')} onLabel={onTitle} />
            <button type="button" className="btn btn-icon btn-danger h-6 w-6 rounded-full glass-strong" onClick={onRemove} aria-label={t('homePage.sensors.removeCard')} title={t('homePage.sensors.removeCard')}>
              <Trash2 size={12} />
            </button>
          </span>
          {choosing && (
            <div className="absolute left-0 top-full mt-2 z-30 glass-strong rounded-xl p-1.5 shadow-2xl grid gap-1 w-64" role="menu" aria-label={t('homePage.chooseStyle')} data-element-tool>
              {COVERS_STYLES.map((style) => (
                <button key={style} type="button" role="menuitemradio" aria-checked={element.style === style}
                  className={`text-left text-[13px] px-2.5 py-1.5 rounded-lg ${element.style === style ? 'bg-[var(--nd-accent-soft)] text-accent font-medium' : 'hover:bg-[var(--nd-surface-hover)]'}`}
                  onClick={() => {
                    setChoosing(false)
                    onStyle(style)
                  }}>
                  {t(`homePage.covers.cardStyles.${style}`)}
                </button>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  )
}
