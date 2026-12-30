import { useEffect, useMemo, useState } from 'react'
import { copy } from '../app/copy'
import { investigationApi } from '../data/api'
import { entityDossierHref, navigateHash, parseJsonSafe, weakLinksHref } from './routes'
import type { EntityLinkItem, GraphExploreResponse, GraphNode, SearchHit } from './types'

interface Props {
  nodeType?: string
  nodeId?: string
  maxHops?: number
}

const NODE_COLORS: Record<string, string> = {
  organism: '#2563eb',
  company: '#0d9488',
  person: '#d97706',
  contract: '#7c3aed',
  subsidy: '#db2777',
  boe_event: '#4b5563',
  territory: '#0284c7',
}

interface PositionedNode extends GraphNode {
  x: number
  y: number
}

function layoutGraph(nodes: GraphNode[]): Map<string, PositionedNode> {
  const width = 820
  const height = 520
  const cx = width / 2
  const cy = height / 2
  const positioned = new Map<string, PositionedNode>()

  const byHop = new Map<number, GraphNode[]>()
  for (const n of nodes) {
    const hop = n.hop ?? 0
    byHop.set(hop, [...(byHop.get(hop) ?? []), n])
  }

  for (const [hop, list] of byHop) {
    if (hop === 0) {
      for (const n of list) {
        positioned.set(`${n.type}:${n.id}`, { ...n, x: cx, y: cy })
      }
      continue
    }
    const radius = hop === 1 ? 125 : hop === 2 ? 205 : 240
    const offsetAngle = hop * 0.45
    list.forEach((n, idx) => {
      const angle = offsetAngle + (idx * 2 * Math.PI) / list.length
      positioned.set(`${n.type}:${n.id}`, {
        ...n,
        x: cx + Math.cos(angle) * radius * 1.35,
        y: cy + Math.sin(angle) * radius * 0.92,
      })
    })
  }
  return positioned
}

export function WeakLinksView({ nodeType, nodeId, maxHops: routeHops }: Props) {
  const [localRoot, setLocalRoot] = useState<{ type: string; id: string }>({ type: '', id: '' })
  const selectedType = nodeType || localRoot.type
  const selectedId = nodeId || localRoot.id

  const [localHops, setLocalHops] = useState<number>(2)
  const maxHops = routeHops ?? localHops
  const [includeInferred, setIncludeInferred] = useState(true)

  const [searchQuery, setSearchQuery] = useState('')
  const [searchState, setSearchState] = useState<{ key: string; items: SearchHit[] }>()

  const trimmedQuery = searchQuery.trim()
  const searchKey = trimmedQuery.length >= 2 ? trimmedQuery : undefined

  const graphKey = selectedType && selectedId ? `${selectedType}|${selectedId}|${maxHops}|${includeInferred}` : undefined
  const [graphState, setGraphState] = useState<{
    key: string
    data?: GraphExploreResponse
    failed?: boolean
    selectedEdgeId?: string
    selectedNodeKey?: string
  }>()

  useEffect(() => {
    if (!searchKey) return
    let cancelled = false
    const timer = window.setTimeout(() => {
      investigationApi
        .search({ q: searchKey, limit: 10 })
        .then((res) => {
          if (!cancelled) {
            setSearchState({
              key: searchKey,
              items: res.items.filter((h) => h.entity_kind !== 'alert'),
            })
          }
        })
        .catch(() => {
          if (!cancelled) setSearchState({ key: searchKey, items: [] })
        })
    }, 220)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [searchKey])

  useEffect(() => {
    if (!graphKey || !selectedType || !selectedId) return
    let cancelled = false

    investigationApi
      .exploreLinks({
        node_type: selectedType,
        node_id: selectedId,
        max_hops: maxHops,
        include_inferred: includeInferred,
        limit: 120,
      })
      .then((res) => {
        if (!cancelled) {
          setGraphState({
            key: graphKey,
            data: res,
            selectedEdgeId: res.edges[0]?.id,
          })
        }
      })
      .catch(() => {
        if (!cancelled) setGraphState({ key: graphKey, failed: true })
      })

    return () => {
      cancelled = true
    }
  }, [graphKey, selectedType, selectedId, maxHops, includeInferred])

  const searchHits = searchKey && searchState?.key === searchKey ? searchState.items : []
  const loading = Boolean(graphKey && graphState?.key !== graphKey)
  const failed = Boolean(graphKey && graphState?.key === graphKey && graphState.failed)
  const graph = graphKey && graphState?.key === graphKey ? graphState.data : undefined
  const selectedEdgeId = graphKey && graphState?.key === graphKey ? graphState.selectedEdgeId : undefined
  const selectedNodeKey = graphKey && graphState?.key === graphKey ? graphState.selectedNodeKey : undefined

  const setSelectedEdgeId = (edgeId: string) =>
    setGraphState((prev) => (prev && prev.key === graphKey ? { ...prev, selectedEdgeId: edgeId } : prev))
  const setSelectedNodeKey = (nodeKey: string) =>
    setGraphState((prev) => (prev && prev.key === graphKey ? { ...prev, selectedNodeKey: nodeKey } : prev))

  const positions = useMemo(() => layoutGraph(graph?.nodes ?? []), [graph?.nodes])
  const nodeLabelMap = useMemo(() => {
    const m = new Map<string, string>()
    for (const n of graph?.nodes ?? []) m.set(`${n.type}:${n.id}`, n.label)
    return m
  }, [graph?.nodes])

  const selectedEdge: EntityLinkItem | undefined = graph?.edges.find((e) => e.id === selectedEdgeId)
  const selectedNode: GraphNode | undefined = graph?.nodes.find(
    (n) => `${n.type}:${n.id}` === selectedNodeKey,
  )

  const directCount = (graph?.edges ?? []).filter((e) => e.link_kind === 'direct').length
  const weakCount = (graph?.edges ?? []).filter((e) => e.link_kind === 'inferred_weak').length

  const selectRoot = (type: string, id: string) => {
    setLocalRoot({ type, id })
    setSearchQuery('')
    navigateHash(weakLinksHref(type, id, maxHops))
  }

  return (
    <div className="inv-view">
      <header className="inv-header">
        <div>
          <h1>{copy.investigation.links.title}</h1>
          <p>{copy.investigation.links.subtitle}</p>
        </div>
        {graph && graph.nodes.length > 0 && (
          <div className="inv-detail-badges">
            <span className="inv-total-pill">{copy.investigation.links.nodesCount(graph.nodes.length)}</span>
            <span className="chip">{copy.investigation.links.edgesCount(directCount, weakCount)}</span>
          </div>
        )}
      </header>

      <div className="inv-filter-bar inv-links-controls">
        <div className="inv-links-picker">
          <div className="inv-explorer-search">
            <svg className="search-icon" viewBox="0 0 24 24" width="15" height="15" aria-hidden="true">
              <circle cx="10.5" cy="10.5" r="6" fill="none" stroke="currentColor" strokeWidth="2" />
              <path d="m15 15 5 5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
            </svg>
            <input
              type="search"
              aria-label={copy.investigation.links.nodeSearchLabel}
              placeholder={copy.investigation.links.nodeSearchPlaceholder}
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          </div>
          {searchHits.length > 0 && (
            <ul className="inv-picker-dropdown">
              {searchHits.map((hit) => (
                <li key={`${hit.entity_kind}:${hit.entity_id}`}>
                  <button
                    type="button"
                    onClick={() => selectRoot(hit.entity_kind, hit.entity_id)}
                  >
                    <span className="inv-hit-kind">
                      {copy.investigation.entityKinds[hit.entity_kind] ?? hit.entity_kind}
                    </span>
                    <strong>{hit.title}</strong>
                    {hit.subtitle && <small>{hit.subtitle}</small>}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>

        <label className="inv-filter-field">
          <span>{copy.investigation.links.maxHops}</span>
          <select
            value={maxHops}
            onChange={(e) => {
              const nextHops = Number(e.target.value)
              setLocalHops(nextHops)
              if (selectedType && selectedId) navigateHash(weakLinksHref(selectedType, selectedId, nextHops))
            }}
          >
            {[1, 2, 3].map((n) => (
              <option key={n} value={n}>
                {copy.investigation.links.hopsOption(n)}
              </option>
            ))}
          </select>
        </label>

        <label className="inv-inline-check">
          <input
            type="checkbox"
            checked={includeInferred}
            onChange={(e) => setIncludeInferred(e.target.checked)}
          />
          <span>{copy.investigation.links.includeInferred}</span>
        </label>

        {selectedType && selectedId && (
          <a href={entityDossierHref(selectedType, selectedId)} className="inv-secondary-btn">
            {copy.investigation.links.openRootDossier}
          </a>
        )}
      </div>

      <div className="inv-graph-legend">
        <span>
          <svg width="26" height="8" aria-hidden="true">
            <line x1="0" y1="4" x2="26" y2="4" className="inv-edge-line is-direct" />
          </svg>
          {copy.investigation.links.legendDirect}
        </span>
        <span>
          <svg width="26" height="8" aria-hidden="true">
            <line x1="0" y1="4" x2="26" y2="4" className="inv-edge-line is-inferred_weak" />
          </svg>
          {copy.investigation.links.legendWeak}
        </span>
      </div>

      {!selectedType || !selectedId ? (
        <div className="inv-empty-card">
          <p>{copy.investigation.links.emptyPrompt}</p>
        </div>
      ) : failed ? (
        <div className="inv-empty-card">
          <p>{copy.investigation.unavailableApi}</p>
        </div>
      ) : loading ? (
        <p className="inv-muted-msg">{copy.investigation.loading}</p>
      ) : !graph || graph.nodes.length === 0 ? (
        <div className="inv-empty-card">
          <p>{copy.investigation.links.emptyGraph}</p>
        </div>
      ) : (
        <>
          <div className="inv-graph-layout">
            <div className="inv-graph-canvas">
              <svg viewBox="0 0 820 520" role="img" aria-label={copy.investigation.links.title}>
                <g>
                  {graph.edges.map((edge) => {
                    const src = positions.get(`${edge.src_type}:${edge.src_id}`)
                    const dst = positions.get(`${edge.dst_type}:${edge.dst_id}`)
                    if (!src || !dst) return null
                    const isSelected = edge.id === selectedEdgeId
                    return (
                      <g key={edge.id}>
                        <line
                          x1={src.x}
                          y1={src.y}
                          x2={dst.x}
                          y2={dst.y}
                          className={`inv-edge-line is-${edge.link_kind}${isSelected ? ' is-selected' : ''}`}
                        />
                        <line
                          x1={src.x}
                          y1={src.y}
                          x2={dst.x}
                          y2={dst.y}
                          className="inv-edge-hit"
                          onClick={() => setSelectedEdgeId(edge.id)}
                        >
                          <title>{`${edge.relation_code} (${Math.round(edge.confidence * 100)} %)`}</title>
                        </line>
                      </g>
                    )
                  })}
                </g>
                <g>
                  {graph.nodes.map((node) => {
                    const key = `${node.type}:${node.id}`
                    const pos = positions.get(key)
                    if (!pos) return null
                    const isRoot = node.hop === 0
                    const isSelected = key === selectedNodeKey
                    const radius = isRoot ? 14 : 9
                    const color = NODE_COLORS[node.type] ?? '#64748b'
                    const shortLabel =
                      node.label.length > 22 ? `${node.label.slice(0, 21)}…` : node.label
                    return (
                      <g
                        key={key}
                        transform={`translate(${pos.x}, ${pos.y})`}
                        className={`inv-graph-node${isRoot ? ' is-root' : ''}${isSelected ? ' is-selected' : ''}`}
                        onClick={() => setSelectedNodeKey(key)}
                      >
                        <circle r={radius} fill={color} />
                        <text y={radius + 13} textAnchor="middle" className="inv-node-label">
                          {shortLabel}
                        </text>
                        <title>{`${copy.investigation.entityKinds[node.type] ?? node.type}: ${node.label}`}</title>
                      </g>
                    )
                  })}
                </g>
              </svg>
            </div>

            <aside className="inv-card inv-graph-inspector">
              <h2>{copy.investigation.links.inspectorTitle}</h2>
              {selectedNode && (
                <div className="inv-inspector-node">
                  <span className="inv-hit-kind">
                    {copy.investigation.entityKinds[selectedNode.type] ?? selectedNode.type}
                  </span>
                  <strong>{selectedNode.label}</strong>
                  {selectedNode.subtitle && <span className="inv-cell-sub">{selectedNode.subtitle}</span>}
                  <div className="inv-evidence-links">
                    <a href={entityDossierHref(selectedNode.type, selectedNode.id)} className="text-button">
                      {copy.investigation.alerts.openDossier} →
                    </a>
                    {(selectedNode.type !== selectedType || selectedNode.id !== selectedId) && (
                      <button
                        type="button"
                        className="text-button"
                        onClick={() => selectRoot(selectedNode.type, selectedNode.id)}
                      >
                        Centrar aquí
                      </button>
                    )}
                  </div>
                </div>
              )}

              {!selectedEdge ? (
                <p className="inv-muted-msg">{copy.investigation.links.selectEdgeHint}</p>
              ) : (
                <div className="inv-inspector-edge">
                  <div className="inv-detail-badges">
                    <span className={`inv-badge is-${selectedEdge.link_kind === 'direct' ? 'status-confirmed' : 'sev-medium'}`}>
                      {selectedEdge.link_kind === 'direct'
                        ? copy.investigation.links.legendDirect
                        : copy.investigation.links.legendWeak}
                    </span>
                    <span className="chip">{Math.round(selectedEdge.confidence * 100)} %</span>
                    <span className="chip">{copy.investigation.dossier.hops(selectedEdge.hop_count)}</span>
                  </div>
                  <p className="inv-edge-relation">{selectedEdge.relation_code}</p>
                  <p className="inv-cell-sub">
                    <a href={entityDossierHref(selectedEdge.src_type, selectedEdge.src_id)}>
                      {nodeLabelMap.get(`${selectedEdge.src_type}:${selectedEdge.src_id}`) ?? selectedEdge.src_id}
                    </a>
                    {' → '}
                    <a href={entityDossierHref(selectedEdge.dst_type, selectedEdge.dst_id)}>
                      {nodeLabelMap.get(`${selectedEdge.dst_type}:${selectedEdge.dst_id}`) ?? selectedEdge.dst_id}
                    </a>
                  </p>
                  <pre className="inv-clauses-pre">
                    {JSON.stringify(
                      selectedEdge.evidence ?? parseJsonSafe(selectedEdge.evidence_json, {}),
                      null,
                      2,
                    )}
                  </pre>
                </div>
              )}
            </aside>
          </div>

          <section className="inv-card">
            <h2>
              {copy.investigation.links.pathsHeading} ({graph.edges.length})
            </h2>
            {graph.edges.length === 0 ? (
              <p className="inv-muted-msg">{copy.investigation.links.emptyGraph}</p>
            ) : (
              <div className="inv-table-wrap">
                <table className="inv-table">
                  <thead>
                    <tr>
                      <th>Tipo</th>
                      <th>Relación</th>
                      <th>Origen</th>
                      <th>Destino</th>
                      <th className="is-number">{copy.investigation.dossier.confidence}</th>
                      <th className="is-number">Saltos</th>
                    </tr>
                  </thead>
                  <tbody>
                    {graph.edges.map((edge) => (
                      <tr
                        key={edge.id}
                        className={edge.id === selectedEdgeId ? 'is-selected-row' : undefined}
                        onClick={() => setSelectedEdgeId(edge.id)}
                      >
                        <td>
                          <span className={`inv-badge is-${edge.link_kind === 'direct' ? 'status-confirmed' : 'sev-medium'}`}>
                            {edge.link_kind === 'direct' ? 'Directo' : 'Débil'}
                          </span>
                        </td>
                        <td>
                          <code>{edge.relation_code}</code>
                        </td>
                        <td>
                          <a href={entityDossierHref(edge.src_type, edge.src_id)} className="inv-entity-link">
                            {nodeLabelMap.get(`${edge.src_type}:${edge.src_id}`) ?? edge.src_id}
                          </a>
                        </td>
                        <td>
                          <a href={entityDossierHref(edge.dst_type, edge.dst_id)} className="inv-entity-link">
                            {nodeLabelMap.get(`${edge.dst_type}:${edge.dst_id}`) ?? edge.dst_id}
                          </a>
                        </td>
                        <td className="is-number">{Math.round(edge.confidence * 100)} %</td>
                        <td className="is-number">{edge.hop_count}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </>
      )}
    </div>
  )
}
