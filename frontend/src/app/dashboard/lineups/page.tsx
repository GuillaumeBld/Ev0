"use client"

// Tableau des compos : tous les matchs des 3 prochains jours avec l'état de leur compo
// (officielle, probable Bzzoiro, la tienne, aucune). Par défaut, les officielles sorties.
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import Link from "next/link"
import clsx from "clsx"
import {
  getFixtures,
  getLineupsStatus,
  type FixtureLineupStatus,
  type FixtureOut,
  type TeamLineupStatus,
} from "@/lib/api"
import { TeamBadge } from "@/components/TeamBadge"
import { LineupDisplay, type LineupData } from "@/components/lineups/LineupDisplay"
import { compName, dayKey, kickoffTime } from "@/components/calculator/MatchRail"

type Filter = "official" | "probable" | "manual" | "none" | "all"
type MatchState = "official" | "partial" | "manual" | "probable" | "none"

const REFRESH_MS = 120_000
/** Une officielle publiée depuis moins de 30 min est signalée « nouvelle ». */
const NEW_MS = 30 * 60_000
const isPlaceholder = (t: string) => /^[WL]\d+|TBD/i.test(t)

function stateOf(st: FixtureLineupStatus | undefined): MatchState {
  const types = [st?.home?.lineup_type, st?.away?.lineup_type]
  if (types.every((t) => t === "official")) return "official"
  if (types.some((t) => t === "official")) return "partial"
  if (types.some((t) => t === "probable_manual")) return "manual"
  if (types.some((t) => t)) return "probable"
  return "none"
}

function matches(filter: Filter, state: MatchState): boolean {
  if (filter === "all") return true
  if (filter === "official") return state === "official" || state === "partial"
  return state === filter
}

function dayTitle(key: string): string {
  const [y, m, d] = key.split("-").map(Number)
  const txt = new Date(y, m - 1, d).toLocaleDateString("fr-FR", { weekday: "long", day: "numeric", month: "long" })
  return txt.charAt(0).toUpperCase() + txt.slice(1)
}

function fold(t: string): string {
  return t.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase()
}

const PILL: Record<string, { label: string; cls: string }> = {
  official: { label: "Officielle", cls: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30" },
  probable_manual: { label: "La tienne", cls: "bg-orange-500/15 text-orange-300 border-orange-500/30" },
  bzzoiro: { label: "Probable · à confirmer", cls: "bg-sky-500/10 text-sky-300 border-sky-500/25" },
  probable_statshub: { label: "Probable", cls: "bg-sky-500/10 text-sky-300 border-sky-500/25" },
}

function StatusPill({ st }: { st: TeamLineupStatus | null | undefined }) {
  const p = st ? PILL[st.lineup_type] : null
  return (
    <span
      className={clsx(
        "inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-semibold border uppercase tracking-wide whitespace-nowrap",
        p ? p.cls : "border-ev-bd text-ev-t5",
      )}
    >
      {p ? p.label : "Aucune"}
    </span>
  )
}

type FullLineups = { home: LineupData | null; away: LineupData | null }

export default function LineupsBoardPage() {
  const [fixtures, setFixtures] = useState<FixtureOut[]>([])
  const [status, setStatus] = useState<Map<number, FixtureLineupStatus>>(new Map())
  const [error, setError] = useState<string | null>(null)
  const [loaded, setLoaded] = useState(false)
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null)
  const [filter, setFilter] = useState<Filter | null>(null)
  const [query, setQuery] = useState("")
  const [openId, setOpenId] = useState<number | null>(null)
  const [full, setFull] = useState<Record<number, FullLineups | "error">>({})
  const [now, setNow] = useState(() => Date.now())
  const openIdRef = useRef<number | null>(null)
  openIdRef.current = openId

  const fetchDetail = useCallback((id: number) => {
    fetch(`/api/v1/lineups/fixture/${id}`)
      .then((r) => (r.ok ? r.json() : Promise.reject()))
      .then((d) => setFull((cur) => ({ ...cur, [id]: { home: d.home, away: d.away } })))
      .catch(() => setFull((cur) => ({ ...cur, [id]: "error" })))
  }, [])

  const load = useCallback(() => {
    const today = dayKey(new Date().toISOString())
    const end = dayKey(new Date(Date.now() + 3 * 86_400_000).toISOString())
    Promise.all([
      getFixtures({ status: "scheduled", limit: 3000, from_date: today, to_date: end, clubs_only: true }),
      getFixtures({ status: "live", limit: 300, clubs_only: true }),
      getLineupsStatus(72),
    ])
      .then(([sched, live, st]) => {
        const seen = new Set<number>()
        const merged: FixtureOut[] = []
        for (const f of [...live.fixtures, ...sched.fixtures]) {
          if (seen.has(f.id) || isPlaceholder(f.home_team) || isPlaceholder(f.away_team)) continue
          seen.add(f.id)
          merged.push(f)
        }
        setFixtures(merged)
        setStatus(new Map(st.map((s) => [s.fixture_id, s])))
        setError(null)
        setUpdatedAt(new Date())
        setNow(Date.now())
        // Une officielle a pu sortir ou être corrigée depuis l'ouverture : on vide le cache
        // et on recharge tout de suite le match déplié (sinon il resterait vide).
        setFull({})
        if (openIdRef.current != null) fetchDetail(openIdRef.current)
      })
      .catch(() => setError("Compos indisponibles (erreur de chargement)."))
      .finally(() => setLoaded(true))
  }, [fetchDetail])

  useEffect(() => {
    load()
    const t = setInterval(load, REFRESH_MS)
    return () => clearInterval(t)
  }, [load])

  const rows = useMemo(() => {
    const limit = Date.now() + 72 * 3_600_000
    return fixtures
      .filter((f) => new Date(f.kickoff_utc).getTime() <= limit)
      .map((f) => {
        const st = status.get(f.id)
        return { f, st, state: stateOf(st) }
      })
      .sort((a, b) => a.f.kickoff_utc.localeCompare(b.f.kickoff_utc))
  }, [fixtures, status])

  const counts = useMemo(() => {
    const c: Record<Filter, number> = { official: 0, probable: 0, manual: 0, none: 0, all: rows.length }
    for (const r of rows) for (const k of ["official", "probable", "manual", "none"] as const) if (matches(k, r.state)) c[k]++
    return c
  }, [rows])

  // Par défaut : les officielles sorties s'il y en a, sinon tout.
  const activeFilter: Filter = filter ?? (counts.official > 0 ? "official" : "all")

  const shown = useMemo(() => {
    const q = fold(query.trim())
    return rows.filter(
      (r) =>
        matches(activeFilter, r.state) &&
        (!q ||
          fold(`${r.f.home_badge?.name_fr ?? r.f.home_team} ${r.f.away_badge?.name_fr ?? r.f.away_team} ${compName(r.f)}`).includes(q)),
    )
  }, [rows, activeFilter, query])

  const byDay = useMemo(() => {
    const m = new Map<string, typeof shown>()
    for (const r of shown) {
      const k = dayKey(r.f.kickoff_utc)
      m.set(k, [...(m.get(k) ?? []), r])
    }
    return Array.from(m.entries())
  }, [shown])

  const toggle = (id: number) => {
    const next = openId === id ? null : id
    setOpenId(next)
    if (next != null && !full[next]) fetchDetail(next)
  }

  const FILTERS: [Filter, string][] = [
    ["official", "Officielles"],
    ["probable", "Probables"],
    ["manual", "Les tiennes"],
    ["none", "Sans compo"],
    ["all", "Tous"],
  ]

  return (
    <div className="p-4 sm:p-6 space-y-5 max-w-5xl">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold text-white">Compos</h1>
          <p className="text-sm text-ev-t4 mt-1">
            Matchs des 3 prochains jours. Officielle = annoncée par le club ; Probable = prévision Bzzoiro ; La tienne =
            enregistrée dans le calculateur.
          </p>
        </div>
        <div className="text-xs text-ev-t5 font-mono">
          {updatedAt ? `Mis à jour à ${kickoffTime(updatedAt.toISOString())} · toutes les 2 min` : "Chargement…"}
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        {FILTERS.map(([k, label]) => (
          <button
            key={k}
            onClick={() => setFilter(k)}
            className={clsx(
              "px-3 py-1.5 rounded-lg text-sm border transition-colors",
              activeFilter === k
                ? k === "official"
                  ? "bg-emerald-500/15 border-emerald-500/40 text-emerald-200"
                  : "bg-ev-surface2 border-ev-bd text-white"
                : "border-ev-bd2 text-ev-t3 hover:text-white",
            )}
          >
            {label} <span className="font-mono text-xs opacity-70">{counts[k]}</span>
          </button>
        ))}
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Équipe ou compétition"
          className="ml-auto w-full sm:w-56 bg-ev-surface border border-ev-bd rounded-lg px-3 py-1.5 text-sm text-white placeholder:text-ev-t5"
        />
      </div>

      {error && <p className="text-sm text-ev-warn">{error}</p>}
      {loaded && !error && shown.length === 0 && (
        <p className="text-sm text-ev-t4">
          {activeFilter === "official" ? "Aucune compo officielle sortie pour l’instant." : "Aucun match."}
        </p>
      )}

      {byDay.map(([day, list]) => (
        <section key={day} className="space-y-2">
          <h2 className="text-xs font-semibold uppercase tracking-[0.14em] text-ev-t4">
            {dayTitle(day)} <span className="font-mono text-ev-t5">· {list.length}</span>
          </h2>
          <div className="bg-ev-surface border border-ev-bd rounded-xl divide-y divide-ev-bd2 overflow-hidden">
            {list.map(({ f, st, state }) => {
              const home = f.home_badge?.name_fr ?? f.home_team
              const away = f.away_badge?.name_fr ?? f.away_team
              const pubs = [st?.home, st?.away]
                .filter((x) => x?.lineup_type === "official" && x.published_at)
                .map((x) => new Date(x!.published_at!).getTime())
              const pub = pubs.length ? Math.max(...pubs) : null
              const isNew = pub != null && now - pub < NEW_MS
              const open = openId === f.id
              const detail = full[f.id]
              return (
                <div key={f.id} className={clsx(state === "official" && "bg-emerald-500/[0.04]")}>
                  <button
                    onClick={() => toggle(f.id)}
                    aria-expanded={open}
                    className="w-full text-left px-3 sm:px-4 py-3 grid grid-cols-[3.2rem_1fr] sm:grid-cols-[3.5rem_1fr_auto] gap-x-3 gap-y-1.5 items-center hover:bg-ev-surface2/60"
                  >
                    <span className="font-mono text-sm text-ev-t2">
                      {f.status === "live" ? <span className="text-ev-neg">Live</span> : kickoffTime(f.kickoff_utc)}
                    </span>
                    <span className="min-w-0">
                      <span className="flex items-center gap-1.5 text-sm text-white min-w-0">
                        <TeamBadge badge={f.home_badge} name={home} size={18} />
                        <span className="truncate">{home}</span>
                        <span className="text-ev-t5">–</span>
                        <TeamBadge badge={f.away_badge} name={away} size={18} />
                        <span className="truncate">{away}</span>
                      </span>
                      <span className="block text-[11px] text-ev-t5 truncate mt-0.5">{compName(f)}</span>
                    </span>
                    <span className="col-start-2 sm:col-start-3 flex items-center gap-1.5 flex-wrap sm:justify-end">
                      {isNew && (
                        <span className="px-1.5 py-0.5 rounded bg-emerald-400 text-[10px] font-bold text-black uppercase">
                          Nouvelle
                        </span>
                      )}
                      {pub != null && (
                        <span className="text-[11px] font-mono text-emerald-300/80">sortie {kickoffTime(new Date(pub).toISOString())}</span>
                      )}
                      <StatusPill st={st?.home} />
                      <StatusPill st={st?.away} />
                    </span>
                  </button>
                  {open && (
                    <div className="px-3 sm:px-4 pb-4 space-y-3">
                      {detail === "error" ? (
                        <p className="text-sm text-ev-warn">Compo indisponible (erreur de chargement).</p>
                      ) : !detail ? (
                        <p className="text-sm text-ev-t4">Chargement…</p>
                      ) : (
                        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                          {(["home", "away"] as const).map((side) => (
                            <div key={side} className="bg-ev-bg/40 border border-ev-bd2 rounded-lg p-3">
                              <p className="text-xs font-semibold text-ev-t3 mb-2">{side === "home" ? home : away}</p>
                              {detail[side] ? (
                                <LineupDisplay lineup={detail[side]!} />
                              ) : (
                                <p className="text-sm text-ev-t5">Aucune compo connue</p>
                              )}
                            </div>
                          ))}
                        </div>
                      )}
                      <Link href={`/dashboard/calculator?match=${f.id}`} className="inline-block text-sm text-sky-300 hover:underline">
                        Ouvrir dans le calculateur →
                      </Link>
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        </section>
      ))}
    </div>
  )
}
