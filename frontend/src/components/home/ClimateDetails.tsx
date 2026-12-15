import { useTranslation } from 'react-i18next'

import { temperature, type ClimateView } from '../../lib/home'
import { Dialog } from '../ui'
import { climateLook } from './ClimateControl'
import { ClimateHistory } from './ClimateHistory'

interface Props {
  info: ClimateView
  onClose: () => void
  /** Where its history is asked: the page and the element. */
  history?: { pageId: number; elementId: string }
}

/**
 * A thermostat's details: the room's temperature and where it is read, the
 * target, and the modes and presets the device names, all read-only, with
 * its history. Nothing is offered that Home Assistant does not say it has.
 */
export function ClimateDetails({ info, onClose, history }: Props) {
  const { t } = useTranslation()
  const { colour, icon } = climateLook(info)
  const words = (group: 'modes' | 'actions', value: string) => t(`homePage.${group}.${value}`, { defaultValue: value.replace(/_/g, ' ') })
  const source = !info.sensor ? t('homePage.fromThermostat')
    : info.sensor.state === 'ok' ? t('homePage.fromSensor', { name: info.sensor.name })
    : t('homePage.sensorFallback', { name: info.sensor.name })

  return (
    <Dialog open onClose={onClose} title={info.name} size={history ? "md" : "sm"}>
      <div className="grid gap-5" data-climate-details>
        <div className="flex items-center gap-3">
          <span className="grid place-items-center w-12 h-12 rounded-full flex-none"
            style={colour ? { background: colour, color: '#1b1206', boxShadow: `0 0 28px -6px ${colour}` } : { background: 'color-mix(in srgb, var(--nd-text) 9%, transparent)' }}>
            {icon}
          </span>
          <div className="min-w-0 flex-1">
            <p className="text-sm text-muted truncate">{info.area || info.entity_id}</p>
            <p className="num text-2xl font-semibold leading-tight" data-reading>{temperature(info.reading)}</p>
            <p className={`text-[11.5px] ${info.sensor && info.sensor.state !== 'ok' ? 'text-warn' : 'text-faint'}`}>{source}</p>
          </div>
          {info.action && <span className="text-xs font-medium px-2.5 py-1 rounded-full glass" data-action>{words('actions', info.action)}</span>}
        </div>

        {history && <ClimateHistory pageId={history.pageId} elementId={history.elementId} />}

        <div className="grid gap-1.5">
          <span className="text-sm font-medium">{t('homePage.target')}</span>
          <div className="flex items-center justify-center gap-4">
            <span className={`num text-3xl font-semibold min-w-[6rem] text-center ${info.on ? '' : 'text-muted'}`} data-target aria-live="polite">
              {!info.on ? t('homePage.off') : info.settable ? temperature(info.target) : `${temperature(info.target_low)}–${temperature(info.target_high)}`}
            </span>
          </div>
          <p className="text-center text-[11.5px] text-faint">{t('homePage.bounds', { min: temperature(info.min), max: temperature(info.max) })}</p>
        </div>

        {info.modes.length > 0 && (
          <div className="grid gap-1.5">
            <span className="text-sm font-medium">{t('homePage.mode')}</span>
            <div className="flex flex-wrap gap-1.5" role="group" aria-label={t('homePage.mode')}>
              {info.modes.map((mode) => (
                <span key={mode} data-mode={mode} aria-current={info.mode === mode ? 'true' : undefined}
                  className={`h-8 px-3 inline-flex items-center rounded-full text-sm font-medium border ${info.mode === mode ? 'bg-[var(--nd-accent)] text-[var(--nd-on-accent)] border-transparent' : 'border-[var(--nd-border)] text-muted'}`}>
                  {words('modes', mode)}
                </span>
              ))}
            </div>
          </div>
        )}

        {info.presets.length > 0 && (
          <div className="grid gap-1.5">
            <span className="text-sm font-medium">{t('homePage.preset')}</span>
            <div className="flex flex-wrap gap-1.5" role="group" aria-label={t('homePage.preset')}>
              {info.presets.map((preset) => (
                <span key={preset} data-preset={preset} aria-current={info.preset === preset ? 'true' : undefined}
                  className={`h-8 px-3 inline-flex items-center rounded-full text-sm border ${info.preset === preset ? 'border-[var(--nd-accent)] text-accent font-medium' : 'border-[var(--nd-border)] text-muted'}`}>
                  {t(`homePage.presets.${preset}`, { defaultValue: preset.replace(/_/g, ' ') })}
                </span>
              ))}
            </div>
          </div>
        )}
      </div>
    </Dialog>
  )
}
