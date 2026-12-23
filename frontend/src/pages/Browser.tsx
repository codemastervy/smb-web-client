import { Icon } from '../components/Icon'
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  api, ApiError, Clipboard, downloadZip, Entry, FailureInfo, Listing,
  Preferences, Properties, Server, uploadFile,
} from '../lib/api'
import {
  fromDrop, fromInput, neighbour, nextSelection, parentOf, PendingFile,
} from '../lib/files'
import { bytes, fileDate, iconFor, previewKind } from '../lib/format'
import { ContextMenu, MenuItem, useLongPress } from '../components/ContextMenu'
import { Modal } from '../components/Modal'
import { Preview } from '../components/Preview'
import { useToast } from '../components/Toast'

interface Props {
  server: Server
  prefs: Preferences
  clipboard: Clipboard | null
  onClipboard: (clipboard: Clipboard | null) => void
  onFailure: (failure: FailureInfo, serverId: string) => void
  onMenu: () => void
  onOpenTransfers: () => void
  refreshTransfers: () => void
}

interface Upload { id: number; name: string; progress: number }

export function Browser({ server, prefs, clipboard, onClipboard, onFailure,
                          onMenu, onOpenTransfers,
                          refreshTransfers }: Props) {
  const [path, setPath] = useState('/')
  const [listing, setListing] = useState<Listing | null>(null)
  const [loading, setLoading] = useState(false)

  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [view, setView] = useState(prefs.defaultViewMode)
  const [sortField, setSortField] = useState(prefs.defaultSortField)
  const [ascending, setAscending] = useState(prefs.defaultSortDirection === 'ascending')
  const [showHidden, setShowHidden] = useState(prefs.showHiddenFiles)
  const [recursive, setRecursive] = useState(prefs.recursiveSearch)

  const [query, setQuery] = useState('')
  const [searching, setSearching] = useState(false)

  const [menu, setMenu] = useState<{ x: number; y: number; entry: Entry | null } | null>(null)
  const [renaming, setRenaming] = useState<Entry | null>(null)
  const [newFolder, setNewFolder] = useState(false)
  const [preview, setPreview] = useState<Entry | null>(null)
  const [confirmDelete, setConfirmDelete] = useState<string[] | null>(null)
  const [properties, setProperties] = useState<Entry | null>(null)
  const [usage, setUsage] = useState<{ total: number; free: number } | null>(null)
  const [dragging, setDragging] = useState(false)
  const [uploads, setUploads] = useState<Upload[]>([])

  const fileInput = useRef<HTMLInputElement>(null)
  const folderInput = useRef<HTMLInputElement>(null)
  const anchor = useRef<string | null>(null)
  const uploadAbort = useRef<AbortController | null>(null)
  // Only the newest request may fill the list. A slow answer for the folder
  // you just left would otherwise replace the one you are looking at.
  const latest = useRef(0)
  const toast = useToast()

  // Everything that changes folder goes through here. Leaving a selection
  // behind would let Delete act on files that are no longer on screen.
  const go = useCallback((target: string) => {
    setPath(target); setQuery(''); setSelected(new Set()); anchor.current = null
  }, [])
  useEffect(() => {
    setView(prefs.defaultViewMode)
    setSortField(prefs.defaultSortField)
    setAscending(prefs.defaultSortDirection === 'ascending')
    setShowHidden(prefs.showHiddenFiles)
    setRecursive(prefs.recursiveSearch)
  }, [prefs])

  const handle = useCallback((e: unknown) => {
    if (e instanceof ApiError && e.failure) {
      onFailure(e.failure, server.id)
      return true
    }
    toast(e instanceof Error ? e.message : 'Something went wrong', 'error')
    return false
  }, [onFailure, server.id, toast])

  const load = useCallback(async () => {
    const mine = ++latest.current
    setLoading(true)
    try {
      const result = await api.list(server.id, path, showHidden)
      if (mine !== latest.current) return
      setListing(result)
      setSearching(false)
    } catch (e) {
      if (mine !== latest.current) return
      setListing(null)
      handle(e)
    } finally { if (mine === latest.current) setLoading(false) }
  }, [server.id, path, showHidden, handle])

  useEffect(() => { void load() }, [load])

  // Free space is a nicety: a server that will not say is not a failure.
  const loadUsage = useCallback(() => {
    api.usage(server.id).then(setUsage).catch(() => setUsage(null))
  }, [server.id])
  useEffect(loadUsage, [loadUsage])

  // Debounced search, so typing does not fire a tree walk per keystroke.
  useEffect(() => {
    if (!query.trim()) { if (searching) void load(); return }
    const timer = window.setTimeout(async () => {
      const mine = ++latest.current
      setLoading(true); setSearching(true)
      try {
        const result = await api.search(server.id, path, query, recursive, showHidden)
        if (mine === latest.current) { setListing(result); setSelected(new Set()) }
      } catch (e) {
        if (mine === latest.current) handle(e)
      } finally { if (mine === latest.current) setLoading(false) }
    }, 340)
    return () => window.clearTimeout(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [query, recursive, server.id, path, showHidden])

  const entries = useMemo(() => {
    const list = [...(listing?.entries ?? [])]
    const dir = ascending ? 1 : -1
    list.sort((a, b) => {
      // Directories always lead, whatever the sort — same rule as the native app.
      if (a.isDir !== b.isDir) return a.isDir ? -1 : 1
      switch (sortField) {
        case 'size': return dir * ((a.size ?? 0) - (b.size ?? 0))
        case 'dateModified': return dir * (a.modified - b.modified)
        case 'type': {
          const ax = a.name.split('.').pop() ?? ''
          const bx = b.name.split('.').pop() ?? ''
          return ax === bx
            ? a.name.localeCompare(b.name, undefined, { numeric: true })
            : dir * ax.localeCompare(bx)
        }
        default:
          return dir * a.name.localeCompare(b.name, undefined, { numeric: true })
      }
    })
    return list
  }, [listing, sortField, ascending])

  function select(p: string, keys: { toggle: boolean; range: boolean }) {
    setSelected((cur) => nextSelection(entries, cur, anchor.current, p, keys))
    if (!keys.range) anchor.current = p
  }

  function open(entry: Entry) {
    if (entry.isDir) { go(entry.path); return }
    if (previewKind(entry.name)) { setPreview(entry); return }
    window.location.href = api.downloadUrl(server.id, entry.path)
  }

  /** One plain file downloads as itself; anything else as a .zip. */
  function download(paths: string[]) {
    const only = paths.length === 1 ? entries.find((e) => e.path === paths[0]) : undefined
    if (only && !only.isDir) window.location.href = api.downloadUrl(server.id, only.path)
    else downloadZip(server.id, paths)
    refreshTransfers()
  }

  function hold(mode: 'copy' | 'cut', paths: string[]) {
    if (!paths.length) return
    onClipboard({ mode, serverId: server.id, paths })
    toast(mode === 'copy' ? 'Ready to paste' : 'Ready to move')
  }

  // ------------------------------------------------------------ operations

  async function doDelete(paths: string[]) {
    try {
      const r = await api.remove(server.id, paths)
      if (r.failed.length) toast(`${r.failed.length} item(s) failed: ${r.failed[0].error}`, 'error')
      if (r.deleted.length) toast(`Deleted ${r.deleted.length} item(s)`, 'ok')
      setSelected(new Set()); void load(); loadUsage()
    } catch (e) { handle(e) }
  }

  async function paste() {
    if (!clipboard) return
    // Shows in the Transfers panel, where a long copy can be cancelled.
    window.setTimeout(refreshTransfers, 400)
    try {
      const r = clipboard.mode === 'copy'
        ? await api.copy(clipboard.serverId, clipboard.paths, path, server.id)
        : await api.move(clipboard.serverId, clipboard.paths, path, server.id)
      const failed = r.failed ?? []
      if (failed.length) toast(`${failed.length} item(s) failed: ${failed[0].error}`, 'error')
      else toast(clipboard.mode === 'copy' ? 'Copied' : 'Moved', 'ok')
      if (clipboard.mode === 'cut') onClipboard(null)
    } catch (e) {
      if (e instanceof ApiError && e.failure?.kind === 'cancelled') toast('Cancelled')
      else handle(e)
    }
    void load(); refreshTransfers(); loadUsage()
  }

  async function handleFiles(files: PendingFile[]) {
    if (!files.length) return
    onOpenTransfers()
    const abort = uploadAbort.current ?? new AbortController()
    uploadAbort.current = abort
    const queue = files.map((f) => ({ ...f, id: Date.now() + Math.random() }))
    setUploads((u) => [...u, ...queue.map((q) => ({ id: q.id, name: q.file.name, progress: 0 }))])
    const done = (id: number) => setUploads((u) => u.filter((x) => x.id !== id))

    let failures = 0
    for (const { id, file, relative } of queue) {
      if (!abort.signal.aborted) {
        try {
          await uploadFile(server.id, path, file, (fraction) => {
            setUploads((u) => u.map((x) => x.id === id ? { ...x, progress: fraction } : x))
          }, abort.signal, relative)
        } catch (e) {
          // One dialog is enough, however many files hit the same problem.
          if (!abort.signal.aborted && failures++ === 0) handle(e)
        }
      }
      done(id)
    }
    if (abort.signal.aborted) toast('Upload cancelled')
    else if (failures) toast(`${failures} of ${queue.length} file(s) did not upload`, 'error')
    if (uploadAbort.current === abort) uploadAbort.current = null
    void load(); refreshTransfers(); loadUsage()
  }

  function onDrop(e: React.DragEvent) {
    e.preventDefault()
    setDragging(false)
    // The entries must be taken now; the list is emptied once this returns.
    const dropped = Array.from(e.dataTransfer.items)
      .map((i) => i.webkitGetAsEntry()).filter((x) => x !== null)
    const work = dropped.length ? fromDrop(dropped)
      : Promise.resolve(fromInput(e.dataTransfer.files))
    work.then(handleFiles).catch(() => toast('Could not read what was dropped', 'error'))
  }

  // ------------------------------------------------------------ keyboard

  const busy = !!(menu || renaming || newFolder || preview || confirmDelete || properties)
  function onKey(e: KeyboardEvent) {
    const target = e.target as HTMLElement
    // Not while typing, and not behind a dialog (ours or the app's).
    if (busy || target.closest('input, textarea, select')
        || document.querySelector('.overlay, .failure-screen')) return
    const chosen = [...selected]
    const command = e.ctrlKey || e.metaKey
    const one = chosen.length === 1 ? entries.find((x) => x.path === chosen[0]) : undefined

    if (command && !e.shiftKey && !e.altKey) {
      // Copying text the user highlighted stays a text copy.
      if (e.key === 'c' && !window.getSelection()?.toString()) { if (chosen.length) hold('copy', chosen); else return }
      else if (e.key === 'x' && chosen.length) hold('cut', chosen)
      else if (e.key === 'v' && clipboard) void paste()
      else if (e.key === 'a') setSelected(new Set(entries.map((x) => x.path)))
      else return
    } else if (e.key === 'Delete' && chosen.length) setConfirmDelete(chosen)
    else if (e.key === 'F2' && one) setRenaming(one)
    else if (e.key === 'Enter' && one && !target.closest('button, a')) open(one)
    else if (e.key === 'Backspace' && path !== '/') go(parentOf(path))
    else if (e.key === 'Escape' && chosen.length) setSelected(new Set())
    else return
    e.preventDefault()
  }
  const keyHandler = useRef(onKey)
  useEffect(() => { keyHandler.current = onKey })
  useEffect(() => {
    const listener = (e: KeyboardEvent) => keyHandler.current(e)
    document.addEventListener('keydown', listener)
    return () => document.removeEventListener('keydown', listener)
  }, [])

  // ------------------------------------------------------------ menu

  function menuItems(entry: Entry | null): MenuItem[] {
    if (!entry) {
      return [
        { label: 'New folder', icon: 'folder-plus', onSelect: () => setNewFolder(true) },
        { label: 'Upload files', icon: 'upload', onSelect: () => fileInput.current?.click() },
        { label: 'Upload a folder', icon: 'folder', onSelect: () => folderInput.current?.click() },
        {
          label: clipboard ? `Paste ${clipboard.paths.length} item(s)` : 'Paste',
          icon: 'clipboard', disabled: !clipboard, separatorBefore: true,
          onSelect: () => void paste(),
        },
        { label: 'Refresh', icon: 'refresh', onSelect: () => void load() },
      ]
    }

    const targets = selected.has(entry.path) ? [...selected] : [entry.path]
    const many = targets.length > 1
    const items: MenuItem[] = []

    if (entry.isDir) {
      items.push({ label: 'Open', icon: 'folder-open', onSelect: () => open(entry) },
        { label: many ? `Download ${targets.length} as .zip` : 'Download as .zip',
          icon: 'download', onSelect: () => download(targets) })
    } else {
      items.push({
        label: many ? `Download ${targets.length} as .zip` : 'Download', icon: 'download',
        onSelect: () => download(targets),
      })
      if (previewKind(entry.name)) {
        items.push({ label: 'Preview', icon: 'eye', onSelect: () => setPreview(entry) })
      }
    }

    items.push(
      { label: 'Rename', icon: 'pencil', separatorBefore: true, disabled: many,
        onSelect: () => setRenaming(entry) },
      { label: `Copy${many ? ` (${targets.length})` : ''}`, icon: 'copy',
        onSelect: () => hold('copy', targets) },
      { label: `Cut${many ? ` (${targets.length})` : ''}`, icon: 'scissors',
        onSelect: () => hold('cut', targets) },
      { label: 'Properties', icon: 'file-text', disabled: many,
        onSelect: () => setProperties(entry) },
      { label: `Delete${many ? ` (${targets.length})` : ''}`, icon: 'trash',
        danger: true, separatorBefore: true,
        onSelect: () => setConfirmDelete(targets) },
    )
    return items
  }

  function beside(step: 1 | -1) {
    const found = preview && neighbour(entries, preview.path, step,
      (e) => !e.isDir && previewKind(e.name) !== null)
    return found ? () => setPreview(found) : undefined
  }

  const crumbs = path.split('/').filter(Boolean)

  return (
    <>
      <header className="topbar">
        <button className="btn ghost icon menu-btn" onClick={onMenu} aria-label="Open menu"><Icon name="menu" /></button>
        <div className="crumbs">
          <button className="crumb" onClick={() => go('/')}>{server.shareName || server.name}</button>
          {crumbs.map((part, i) => {
            const target = '/' + crumbs.slice(0, i + 1).join('/')
            const last = i === crumbs.length - 1
            return (
              <span key={target} className="row" style={{ gap: 2 }}>
                <span className="crumb-sep">/</span>
                <button className={`crumb ${last ? 'current' : ''}`}
                        onClick={() => go(target)}>{part}</button>
              </span>
            )
          })}
        </div>
        <span className="spacer" />
        {usage && (
          <span className="hint" title={`${bytes(usage.total)} in total`}>
            {bytes(usage.free)} free
          </span>
        )}
        <button className={`btn sm ${view === 'list' ? 'primary' : ''}`}
                onClick={() => setView('list')} aria-label="List view"><Icon name="list" /></button>
        <button className={`btn sm ${view === 'grid' ? 'primary' : ''}`}
                onClick={() => setView('grid')} aria-label="Grid view"><Icon name="grid" /></button>
      </header>

      <div className={`content ${dragging ? 'dropping' : ''}`}
           onDragOver={(e) => {
             if (!e.dataTransfer.types.includes('Files')) return
             e.preventDefault(); setDragging(true)
           }}
           onDragLeave={(e) => {
             if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragging(false)
           }}
           onDrop={onDrop}
           onContextMenu={(e) => {
             if ((e.target as HTMLElement).closest('.file-row, .file-tile')) return
             e.preventDefault()
             setMenu({ x: e.clientX, y: e.clientY, entry: null })
           }}>

        <div className="row wrap" style={{ marginBottom: 13 }}>
          <input className="input" style={{ flex: '1 1 180px', minWidth: 150 }}
                 placeholder={recursive ? 'Search subfolders…' : 'Search this folder…'}
                 value={query} onChange={(e) => setQuery(e.target.value)} />
          <button className={`btn sm ${recursive ? 'primary' : ''}`}
                  onClick={() => setRecursive((r) => !r)}
                  title="Search subfolders"><Icon name="subfolders" /></button>
          <select className="select" style={{ width: 'auto' }} value={sortField}
                  onChange={(e) => setSortField(e.target.value as typeof sortField)}>
            <option value="name">Name</option>
            <option value="dateModified">Date</option>
            <option value="size">Size</option>
            <option value="type">Type</option>
          </select>
          <button className="btn sm" onClick={() => setAscending((a) => !a)}>
            {ascending ? '↑' : '↓'}
          </button>
          <button className="btn sm" onClick={() => setShowHidden((h) => !h)}
                  title="Toggle hidden files">{showHidden ? <Icon name="eye" /> : <Icon name="eye-off" />}</button>
          <button className="btn sm" onClick={() => setNewFolder(true)}>New folder</button>
          <button className="btn sm primary" onClick={() => fileInput.current?.click()}>Upload</button>
          <input ref={fileInput} type="file" multiple hidden
                 onChange={(e) => { void handleFiles(fromInput(e.target.files ?? [])); e.target.value = '' }} />
          <input ref={folderInput} type="file" hidden {...{ webkitdirectory: '' }}
                 onChange={(e) => { void handleFiles(fromInput(e.target.files ?? [])); e.target.value = '' }} />
        </div>

        {uploads.length > 0 && (
          <div className="notice accent row">
            <span className="truncate">
              Uploading {uploads[0].name} ({Math.round(uploads[0].progress * 100)}%)
              {uploads.length > 1 && `, ${uploads.length - 1} more waiting`}
            </span>
            <span className="spacer" />
            <button className="btn sm" onClick={() => uploadAbort.current?.abort()}>Cancel</button>
          </div>
        )}

        {selected.size > 0 && (
          <div className="selection-bar">
            <strong>{selected.size} selected</strong>
            <span className="spacer" />
            <button className="btn sm" onClick={() => download([...selected])}>Download</button>
            <button className="btn sm" onClick={() => hold('copy', [...selected])}>Copy</button>
            <button className="btn sm" onClick={() => hold('cut', [...selected])}>Cut</button>
            {clipboard && <button className="btn sm" onClick={() => void paste()}>Paste here</button>}
            <button className="btn sm danger" onClick={() => setConfirmDelete([...selected])}>Delete</button>
            <button className="btn sm ghost" onClick={() => setSelected(new Set())}>Clear</button>
          </div>
        )}

        {searching && listing?.truncated && (
          <div className="notice warn">
            Showing the first {listing.entries.length} matches — narrow the search.
          </div>
        )}

        {searching && !!listing?.skippedFolders && (
          <div className="notice warn">
            {listing.skippedFolders} folder(s) could not be opened and were not searched.
          </div>
        )}

        {loading ? (
          <div className="empty"><span className="spin" /></div>
        ) : entries.length === 0 ? (
          <div className="empty">
            <span className="glyph">{searching ? <Icon name="search" size={30} /> : <Icon name="folder-open" size={30} />}</span>
            {searching ? 'Nothing matched that search.' : 'This folder is empty.'}
          </div>
        ) : view === 'list' ? (
          <div className="glass file-list">
            {entries.map((entry) => (
              <Row key={entry.path} entry={entry} selected={selected.has(entry.path)}
                   onOpen={() => open(entry)}
                   onSelect={(keys) => select(entry.path, keys)}
                   onMenu={(x, y) => setMenu({ x, y, entry })} />
            ))}
          </div>
        ) : (
          <div className="file-grid">
            {entries.map((entry) => (
              <Tile key={entry.path} entry={entry} selected={selected.has(entry.path)}
                    onOpen={() => open(entry)}
                    onSelect={(keys) => select(entry.path, keys)}
                    onMenu={(x, y) => setMenu({ x, y, entry })} />
            ))}
          </div>
        )}
      </div>

      {menu && (
        <ContextMenu x={menu.x} y={menu.y} items={menuItems(menu.entry)}
                     onClose={() => setMenu(null)} />
      )}

      {newFolder && (
        <NamePrompt title="New folder" label="Folder name" initial="New folder"
                    confirm="Create" onClose={() => setNewFolder(false)}
                    onSubmit={async (name) => {
                      try { await api.mkdir(server.id, path, name); toast('Folder created', 'ok'); void load() }
                      catch (e) { handle(e) }
                      setNewFolder(false)
                    }} />
      )}

      {renaming && (
        <NamePrompt title="Rename" label="New name" initial={renaming.name}
                    confirm="Rename" onClose={() => setRenaming(null)}
                    onSubmit={async (name) => {
                      try { await api.rename(server.id, renaming.path, name); toast('Renamed', 'ok'); void load() }
                      catch (e) { handle(e) }
                      setRenaming(null)
                    }} />
      )}

      {confirmDelete && (
        <Modal title={`Delete ${confirmDelete.length} item${confirmDelete.length === 1 ? '' : 's'}?`}
               subtitle="This removes them from the server. It cannot be undone."
               onClose={() => setConfirmDelete(null)}
               actions={<>
                 <button className="btn" onClick={() => setConfirmDelete(null)}>Cancel</button>
                 <button className="btn danger" onClick={() => { void doDelete(confirmDelete); setConfirmDelete(null) }}>Delete</button>
               </>}>
          <ul className="mono" style={{ margin: 0, paddingLeft: 18, maxHeight: 200, overflow: 'auto' }}>
            {confirmDelete.slice(0, 20).map((p) => <li key={p}>{p}</li>)}
            {confirmDelete.length > 20 && <li>…and {confirmDelete.length - 20} more</li>}
          </ul>
        </Modal>
      )}

      {preview && (
        <Preview serverId={server.id} entry={preview} onClose={() => setPreview(null)}
                 onPrevious={beside(-1)} onNext={beside(1)} />
      )}

      {properties && (
        <PropertiesDialog server={server} entry={properties}
                          onClose={() => setProperties(null)} />
      )}
    </>
  )
}

// ------------------------------------------------------------------ pieces

function Row({ entry, selected, onOpen, onSelect, onMenu }: {
  entry: Entry; selected: boolean
  onOpen: () => void; onSelect: (keys: { toggle: boolean; range: boolean }) => void
  onMenu: (x: number, y: number) => void
}) {
  const press = useLongPress(onMenu)
  return (
    <div className={`file-row ${selected ? 'selected' : ''}`} {...press}
         onClick={(e) => onSelect({ toggle: e.metaKey || e.ctrlKey, range: e.shiftKey })}
         onDoubleClick={onOpen}>
      <Icon name={iconFor(entry)} size={17} />
      <span className="name">
        <button onClick={(e) => { e.stopPropagation(); onOpen() }}>{entry.name}</button>
        {entry.readOnly && <span className="badge">read-only</span>}
        {entry.isLink && <span className="badge">link</span>}
      </span>
      <span className="size">{entry.isDir ? '—' : bytes(entry.size)}</span>
      <span className="date">{fileDate(entry.modified)}</span>
      <button className="btn ghost icon"
              onClick={(e) => { e.stopPropagation(); onMenu(e.clientX, e.clientY) }}
              aria-label={`Actions for ${entry.name}`}>⋯</button>
    </div>
  )
}

function Tile({ entry, selected, onOpen, onSelect, onMenu }: {
  entry: Entry; selected: boolean
  onOpen: () => void; onSelect: (keys: { toggle: boolean; range: boolean }) => void
  onMenu: (x: number, y: number) => void
}) {
  const press = useLongPress(onMenu)
  return (
    <div className={`file-tile ${selected ? 'selected' : ''}`} {...press}
         onClick={(e) => onSelect({ toggle: e.metaKey || e.ctrlKey, range: e.shiftKey })}
         onDoubleClick={onOpen}>
      <div className="glyph"><Icon name={iconFor(entry)} size={30} /></div>
      <div className="label">{entry.name}</div>
    </div>
  )
}

function PropertiesDialog({ server, entry, onClose }: {
  server: Server; entry: Entry; onClose: () => void
}) {
  const [info, setInfo] = useState<Properties | null>(null)
  const [error, setError] = useState<string | null>(null)
  useEffect(() => {
    let gone = false
    api.properties(server.id, entry.path)
      .then((p) => { if (!gone) setInfo(p) })
      .catch((e) => { if (!gone) setError(e instanceof Error ? e.message : 'Could not read this item') })
    return () => { gone = true }
  }, [server.id, entry.path])

  const rows: Array<[string, string]> = [['Location', `${server.name}${parentOf(entry.path)}`]]
  if (info) {
    rows.push(['Size', `${info.partial ? 'at least ' : ''}${bytes(info.size)}`])
    if (info.isDir) rows.push(['Contains', `${info.files} file(s), ${info.folders} folder(s)`])
    rows.push(['Modified', new Date(info.modified * 1000).toLocaleString()],
      ['Created', new Date(info.created * 1000).toLocaleString()])
  }
  return (
    <Modal title={entry.name} onClose={onClose}
           actions={<button className="btn primary" onClick={onClose}>Close</button>}>
      <dl className="properties">
        {rows.map(([label, value]) => (
          <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
        ))}
      </dl>
      {error ? <div className="notice danger">{error}</div>
        : !info && <div className="hint"><span className="spin" /> Adding it up…</div>}
    </Modal>
  )
}

function NamePrompt({ title, label, initial, confirm, onClose, onSubmit }: {
  title: string; label: string; initial: string; confirm: string
  onClose: () => void; onSubmit: (name: string) => void
}) {
  const [value, setValue] = useState(initial)
  return (
    <Modal title={title} onClose={onClose}
           actions={<>
             <button className="btn" onClick={onClose}>Cancel</button>
             <button className="btn primary" disabled={!value.trim()}
                     onClick={() => onSubmit(value.trim())}>{confirm}</button>
           </>}>
      <div className="field">
        <label htmlFor="np">{label}</label>
        <input id="np" className="input" value={value} autoFocus
               onChange={(e) => setValue(e.target.value)}
               onKeyDown={(e) => { if (e.key === 'Enter' && value.trim()) onSubmit(value.trim()) }} />
      </div>
    </Modal>
  )
}
