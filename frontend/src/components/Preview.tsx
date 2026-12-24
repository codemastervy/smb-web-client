import { useEffect, useState } from 'react'
import { api, Entry } from '../lib/api'
import { bytes, previewKind } from '../lib/format'
import { Modal } from './Modal'

const TEXT_LIMIT = 512 * 1024

export function Preview({ serverId, entry, onClose, onPrevious, onNext }: {
  serverId: string; entry: Entry; onClose: () => void
  onPrevious?: () => void; onNext?: () => void
}) {
  const kind = previewKind(entry.name)
  const url = api.downloadUrl(serverId, entry.path, true)
  const [text, setText] = useState<string | null>(null)

  useEffect(() => {
    setText(null)
    if (kind !== 'text') return
    let cancelled = false
    // Ask for the first part only: a multi-gigabyte log must not be pulled
    // into the tab, or off the file server.
    const range = entry.size ? { Range: `bytes=0-${TEXT_LIMIT - 1}` } : undefined
    fetch(url, { credentials: 'same-origin', headers: range })
      .then((r) => { if (!r.ok) throw new Error(String(r.status)); return r.text() })
      .then((t) => { if (!cancelled) setText(t) })
      .catch(() => { if (!cancelled) setText('Could not read this file.') })
    return () => { cancelled = true }
  }, [url, kind, entry.size])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      // Left and right already mean "seek" in a player.
      if (e.target instanceof HTMLMediaElement) return
      if (e.key === 'ArrowLeft') onPrevious?.()
      if (e.key === 'ArrowRight') onNext?.()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onPrevious, onNext])

  return (
    <Modal title={entry.name} subtitle={bytes(entry.size)} onClose={onClose}
           actions={<>
             <button className="btn" onClick={onPrevious} disabled={!onPrevious} aria-label="Previous file">←</button>
             <button className="btn" onClick={onNext} disabled={!onNext} aria-label="Next file">→</button>
             <a className="btn" href={api.downloadUrl(serverId, entry.path)}>Download</a>
             <button className="btn primary" onClick={onClose}>Close</button>
           </>}>
      <div style={{ display: 'grid', placeItems: 'center', minHeight: 130 }}>
        {kind === 'image' && (
          <img src={url} alt={entry.name}
               style={{ maxWidth: '100%', maxHeight: '58vh', borderRadius: 12 }} />
        )}
        {kind === 'video' && (
          <video src={url} controls playsInline
                 style={{ maxWidth: '100%', maxHeight: '58vh', borderRadius: 12 }} />
        )}
        {kind === 'audio' && <audio src={url} controls style={{ width: '100%' }} />}
        {kind === 'pdf' && (
          <iframe src={url} title={entry.name}
                  style={{ width: '100%', height: '58vh', border: 0, borderRadius: 12 }} />
        )}
        {kind === 'text' && (
          <pre className="mono" style={{
            width: '100%', maxHeight: '58vh', overflow: 'auto', margin: 0,
            background: 'rgba(0,0,0,.25)', padding: 12, borderRadius: 12,
            whiteSpace: 'pre-wrap', wordBreak: 'break-word',
          }}>{text ?? 'Loading…'}</pre>
        )}
        {kind === 'text' && text !== null && (entry.size ?? 0) > TEXT_LIMIT && (
          <div className="hint" style={{ marginTop: 8 }}>
            Showing the first {bytes(TEXT_LIMIT, 0)}. Download the file to see all of it.
          </div>
        )}
        {!kind && (
          <div className="hint" style={{ textAlign: 'center' }}>
            No in-browser preview for this file type.<br />Download it instead.
          </div>
        )}
      </div>
    </Modal>
  )
}
