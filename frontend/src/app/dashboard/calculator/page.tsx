'use client'

import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useRouter, useSearchParams } from 'next/navigation'
import {
  getFixtureLineups,
  getFixturePlayerOdds,
  getFixtures,
  getPenTakers,
  priceMatch,
  saveProbableLineup,
  setPenTakers,
  type FixtureOut,
  type FixtureTeamLineup,
  type MatchPriceResponse,
} from '@/lib/api'
import { MatchRail, compName, dayKey, kickoffTime } from '@/components/calculator/MatchRail'
import { TeamOddsTable, type TeamMode } from '@/components/calculator/TeamOddsTable'
import { fmtXg, indexBookOdds, type BookOddsByPlayer } from '@/components/calculator/format'
import s from '@/components/calculator/calculateur.module.css'

type Side = 'home' | 'away'
type PerSide<T> = Record<Side, T>

/** Minimum de titulaires reconnus pour que le moteur applique une compo (team_xg.MIN_LINEUP_STARTERS). */
const MIN_STARTERS = 5

const isPlaceholder = (t: string) => /^[WL]\d+|TBD/i.test(t)

/** Clé stable d'une liste de titulaires (l'ordre des clics ne compte pas). */
const keyOf = (ids: number[]) => [...ids].sort((a, b) => a - b).join(',')

/** Poste fin du moteur → ligne de la compo enregistrée (mêmes familles que team_xg._famille). */
function familleDePoste(pos: string | null): string {
  if (pos === 'GK') return 'GK'
  if (pos && ['CB', 'FB', 'WB', 'DF'].includes(pos)) return 'DEF'
  if (pos && ['CF_lone', 'CF_pair', 'SS', 'FW', 'winger'].includes(pos)) return 'FWD'
  return 'MID'
}

/** Âge des cotes du marché, comme l'ancien bandeau de fraîcheur (« il y a 12 min », « il y a 2h05 »). */
function fmtAge(iso: string): string {
  const mins = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 60000))
  if (mins < 60) return `il y a ${mins} min`
  const h = Math.floor(mins / 60)
  const rem = mins % 60
  return rem > 0 ? `il y a ${h}h${String(rem).padStart(2, '0')}` : `il y a ${h}h`
}

/** Nom court d'une compo pour la bascule. */
function compoLabel(type: string): string {
  if (type === 'official') return 'Officielle'
  if (type === 'probable_manual') return 'La tienne'
  if (type === 'bzzoiro') return 'Probable Bzzoiro'
  return 'Dernière connue'
}

/** Ordre des boutons de la bascule. */
const ORDRE_BASCULE = ['official', 'bzzoiro', 'probable_manual']
/** Priorité du site pour la compo retenue (lineup_resolver.PRIORITY). */
const PRIORITE = ['official', 'probable_manual', 'bzzoiro']

/** Toutes les compos d'une équipe (retenue + autres), sans le champ alternatives. */
function toutesLesCompos(main: FixtureTeamLineup | null | undefined): FixtureTeamLineup[] {
  if (!main) return []
  return [{ ...main, alternatives: [] }, ...(main.alternatives ?? [])]
}

/** Pas et plancher de l'ajustement manuel du xG. */
const XG_STEP = 0.1
const XG_MIN = 0.1

/** Lit un xG saisi (virgule ou point) ; null si invalide ou sous le plancher. */
function parseXg(raw: string): number | null {
  const n = Number(raw.trim().replace(',', '.'))
  if (!raw.trim() || !Number.isFinite(n) || n < XG_MIN || n > 10) return null
  return Math.round(n * 100) / 100
}

/** Champ xG éditable : la valeur est appliquée à la validation (Entrée) ou en quittant le champ. */
function XgInput({
  value,
  onCommit,
  label,
  className,
}: {
  value: number | null
  onCommit: (n: number) => void
  label: string
  className: string
}) {
  const [draft, setDraft] = useState(value != null ? fmtXg(value) : '')
  useEffect(() => setDraft(value != null ? fmtXg(value) : ''), [value])
  const commit = () => {
    const n = parseXg(draft)
    if (n == null) setDraft(value != null ? fmtXg(value) : '')
    else if (n !== value) onCommit(n)
  }
  return (
    <input
      className={className}
      inputMode="decimal"
      placeholder="xG"
      aria-label={label}
      value={draft}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => {
        if (e.key === 'Enter') (e.target as HTMLInputElement).blur()
      }}
    />
  )
}

/** Signalement API sans le préfixe technique « team=X: ». */
const cleanWarning = (w: string) => w.replace(/^team=[^:]*:\s*/, '')

function lineupNote(
  lineup: FixtureTeamLineup | null | undefined,
  lineupFailed: boolean,
  checked: number,
  warnings: string[],
  officialOut = false,
): string {
  const parts: string[] = []
  if (lineupFailed) parts.push('Compo indisponible (erreur de chargement) : coche les titulaires.')
  else if (!lineup?.starter_ids?.length) parts.push('Pas de compo connue : coche les titulaires.')
  else if (lineup.lineup_type === 'official') parts.push('Compo officielle.')
  else if (lineup.lineup_type === 'probable_manual')
    parts.push(
      officialOut
        ? 'Ta compo enregistrée (l’officielle est sortie : les recos du site restent calculées sur l’officielle).'
        : 'Ta compo enregistrée — remplacée automatiquement par l’officielle à l’annonce.',
    )
  else if (lineup.lineup_type === 'last_known') parts.push('Dernière compo officielle connue.')
  else
    parts.push(
      officialOut
        ? 'Compo probable Bzzoiro d’avant l’annonce (les recos du site restent calculées sur l’officielle).'
        : 'Compo probable Bzzoiro — à confirmer à l’annonce officielle.',
    )
  parts.push('Gardien non coté.')
  if (checked < MIN_STARTERS) parts.push(`Coche au moins ${MIN_STARTERS} titulaires pour recalculer.`)
  return [...parts, ...warnings.map(cleanWarning)].join(' ')
}

function CalculatorInner() {
  const searchParams = useSearchParams()
  const router = useRouter()
  const matchParam = searchParams.get('match')

  // ── Bande gauche ──
  const [fixtures, setFixtures] = useState<FixtureOut[]>([])
  const [fixturesError, setFixturesError] = useState(false)
  const [day, setDay] = useState<string | null>(null)
  const [query, setQuery] = useState('')
  const [open, setOpen] = useState<Record<string, boolean>>({})
  const [selectedId, setSelectedId] = useState<number | null>(matchParam ? Number(matchParam) || null : null)

  // ── Match choisi ──
  const [ready, setReady] = useState(false)
  const [pens, setPens] = useState<PerSide<number | null>>({ home: null, away: null })
  const [lineups, setLineups] = useState<PerSide<FixtureTeamLineup | null>>({ home: null, away: null })
  const [lineupFailed, setLineupFailed] = useState(false)
  const [mode, setMode] = useState<PerSide<TeamMode>>({ home: 'squad', away: 'squad' })
  const [starters, setStarters] = useState<PerSide<number[]>>({ home: [], away: [] })
  // Titulaires tels qu'enregistrés / chargés : sert à savoir s'il reste des changements à enregistrer.
  // Compo affichée, par type (official | bzzoiro | probable_manual) ; null = compo retenue par le site.
  const [choice, setChoice] = useState<PerSide<string | null>>({ home: null, away: null })
  const [savedStarters, setSavedStarters] = useState<PerSide<string>>({ home: '', away: '' })
  const [saving, setSaving] = useState<PerSide<'idle' | 'saving' | 'error'>>({ home: 'idle', away: 'idle' })
  const [bookOdds, setBookOdds] = useState<BookOddsByPlayer>(new Map())
  const [bookError, setBookError] = useState(false)
  const [pricing, setPricing] = useState<MatchPriceResponse | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // xG ajusté à la main (null = xG du marché) et cotes du marché trop anciennes (503 du calcul).
  const [xgOv, setXgOv] = useState<PerSide<number | null>>({ home: null, away: null })
  const [staleSince, setStaleSince] = useState<string | null>(null)
  // Pas de xG tiré du marché pour ce match (503) : on passe en saisie manuelle des xG.
  const [marketDown, setMarketDown] = useState(false)
  const [manualDraft, setManualDraft] = useState<PerSide<string>>({ home: '', away: '' })
  const reqSeq = useRef(0)
  const selectedIdRef = useRef(selectedId)
  selectedIdRef.current = selectedId

  // Lien direct (?match=) depuis une autre page alors que le calculateur est ouvert.
  useEffect(() => {
    const id = matchParam ? Number(matchParam) || null : null
    if (id != null) setSelectedId(id)
  }, [matchParam])

  // Matchs à venir et en cours (compétitions de clubs : une sélection n'a ni effectif ni stats).
  useEffect(() => {
    Promise.all([
      // 14 jours à partir d'aujourd'hui. Toutes les compétitions de clubs de l'Atlas sont au
      // calendrier : environ 70 matchs par jour, 1 000 sur la fenêtre.
      getFixtures({
        status: 'scheduled',
        limit: 3000,
        from_date: dayKey(new Date().toISOString()),
        to_date: dayKey(new Date(Date.now() + 13 * 86_400_000).toISOString()),
        clubs_only: true,
      }),
      getFixtures({ status: 'live', limit: 300, clubs_only: true }),
    ])
      .then(([sched, live]) => {
        const seen = new Set<number>()
        const merged: FixtureOut[] = []
        for (const f of [...live.fixtures, ...sched.fixtures]) {
          if (seen.has(f.id) || isPlaceholder(f.home_team) || isPlaceholder(f.away_team)) continue
          seen.add(f.id)
          merged.push(f)
        }
        setFixtures(merged)
        const sel = merged.find((f) => f.id === selectedIdRef.current)
        const today = dayKey(new Date().toISOString())
        const days = Array.from(new Set(merged.map((f) => dayKey(f.kickoff_utc)))).sort()
        const d = sel ? dayKey(sel.kickoff_utc) : days.find((k) => k >= today) ?? days[0] ?? null
        setDay(d)
        const first = sel ?? merged
          .filter((f) => dayKey(f.kickoff_utc) === d)
          .sort(
            (a, b) =>
              (a.competition_rank ?? Number.MAX_SAFE_INTEGER) - (b.competition_rank ?? Number.MAX_SAFE_INTEGER) ||
              compName(a).localeCompare(compName(b), 'fr'),
          )[0]
        if (first) setOpen({ [compName(first)]: true })
      })
      .catch(() => setFixturesError(true))
  }, [])
  // Nouveau match : compo, tireurs de penalty enregistrés et cotes books, en parallèle.
  useEffect(() => {
    // Invalide tout calcul encore en vol pour l'ancien match : sa réponse sera ignorée.
    reqSeq.current++
    setLoading(false)
    setReady(false)
    setPricing(null)
    setError(null)
    setBookOdds(new Map())
    setBookError(false)
    setLineups({ home: null, away: null })
    setLineupFailed(false)
    setMode({ home: 'squad', away: 'squad' })
    setStarters({ home: [], away: [] })
    setSavedStarters({ home: '', away: '' })
    setChoice({ home: null, away: null })
    setSaving({ home: 'idle', away: 'idle' })
    setPens({ home: null, away: null })
    setXgOv({ home: null, away: null })
    setStaleSince(null)
    setMarketDown(false)
    setManualDraft({ home: '', away: '' })
    if (selectedId == null) return
    let cancelled = false
    Promise.allSettled([getFixtureLineups(selectedId), getPenTakers(selectedId), getFixturePlayerOdds(selectedId)]).then(
      ([lu, pt, bo]) => {
        if (cancelled) return
        if (lu.status === 'fulfilled') {
          const ids = { home: lu.value.home?.starter_ids ?? [], away: lu.value.away?.starter_ids ?? [] }
          setLineups({ home: lu.value.home, away: lu.value.away })
          setStarters(ids)
          setSavedStarters({ home: keyOf(ids.home), away: keyOf(ids.away) })
          // Compo connue (Bzzoiro, officielle ou enregistrée) : on l'affiche d'emblée.
          setMode({
            home: ids.home.length >= MIN_STARTERS ? 'xi' : 'squad',
            away: ids.away.length >= MIN_STARTERS ? 'xi' : 'squad',
          })
        } else setLineupFailed(true)
        if (pt.status === 'fulfilled') setPens({ home: pt.value.home_pen_taker_id, away: pt.value.away_pen_taker_id })
        if (bo.status === 'fulfilled') setBookOdds(indexBookOdds(bo.value))
        else setBookError(true)
        setReady(true)
      },
    )
    return () => {
      cancelled = true
    }
  }, [selectedId])

  // Rafraîchissement des compos autour du coup d'envoi (3 h avant → 45 min après), toutes les
  // 2 min : l'officielle sort environ 1 h avant et Bzzoiro la corrige parfois jusqu'au coup
  // d'envoi. Une page ouverte avant l'annonce restait sinon sur la probable.
  // Une équipe dont tu as modifié les titulaires sans enregistrer n'est jamais écrasée.
  const etatCompos = useRef({ choice, starters, savedStarters })
  etatCompos.current = { choice, starters, savedStarters }
  const kickoffRef = useRef<string | null>(null)
  kickoffRef.current = fixtures.find((f) => f.id === selectedId)?.kickoff_utc ?? null
  useEffect(() => {
    if (!ready || selectedId == null) return
    const id = selectedId
    const t = setInterval(() => {
      const ko = kickoffRef.current ? new Date(kickoffRef.current).getTime() : null
      if (ko == null) return
      const reste = ko - Date.now()
      if (reste > 3 * 3_600_000 || reste < -45 * 60_000) return
      getFixtureLineups(id)
        .then((lu) => {
          if (selectedIdRef.current !== id) return
          const { choice: ch, starters: st, savedStarters: sv } = etatCompos.current
          const nouvelles: PerSide<FixtureTeamLineup | null> = { home: lu.home, away: lu.away }
          const majStarters = { ...st }
          const majSaved = { ...sv }
          const majMode: Partial<PerSide<TeamMode>> = {}
          for (const side of ['home', 'away'] as Side[]) {
            if (keyOf(st[side]) !== sv[side]) continue // modifiée à la main : on n'y touche pas
            const cible = ch[side]
              ? toutesLesCompos(nouvelles[side]).find((c) => c.lineup_type === ch[side])
              : nouvelles[side]
            const ids = cible?.starter_ids ?? []
            if (ids.length < MIN_STARTERS || keyOf(ids) === sv[side]) continue
            majStarters[side] = ids
            majSaved[side] = keyOf(ids)
            majMode[side] = 'xi'
          }
          setLineups(nouvelles)
          setLineupFailed(false)
          setStarters(majStarters)
          setSavedStarters(majSaved)
          if (Object.keys(majMode).length) setMode((cur) => ({ ...cur, ...majMode }))
        })
        .catch(() => {})
    }, 120_000)
    return () => clearInterval(t)
  }, [ready, selectedId])

  // Calcul : à chaque changement de mode ou de titulaires (légère temporisation entre deux clics).
  // Le seuil compte les mêmes titulaires que le compteur « N / 10 » : ceux présents dans l'effectif.
  // Les identifiants inconnus restent envoyés pour que l'API les signale.
  const inSquad = (side: Side) => {
    const squad = side === 'home' ? pricing?.home_players : pricing?.away_players
    const ids = new Set((squad ?? []).map((p) => p.player_id))
    return starters[side].filter((id) => ids.has(id)).length
  }
  const homeIds = mode.home === 'xi' && inSquad('home') >= MIN_STARTERS ? starters.home : null
  const awayIds = mode.away === 'xi' && inSquad('away') >= MIN_STARTERS ? starters.away : null
  const homeKey = homeIds?.join(',') ?? ''
  const awayKey = awayIds?.join(',') ?? ''
  useEffect(() => {
    if (!ready || selectedId == null) return
    const seq = ++reqSeq.current
    const t = setTimeout(() => {
      setLoading(true)
      priceMatch({
        fixture_id: selectedId,
        home_xg_override: xgOv.home,
        away_xg_override: xgOv.away,
        home_pen_taker_override: pens.home,
        away_pen_taker_override: pens.away,
        home_starter_ids: homeKey ? homeKey.split(',').map(Number) : null,
        away_starter_ids: awayKey ? awayKey.split(',').map(Number) : null,
      })
        .then((res) => {
          if (seq !== reqSeq.current || res.fixture_id !== selectedId) return
          setPricing(res)
          setError(null)
          // Calcul sur xG saisis à la main : on garde l'état « marché indisponible » affiché.
          if (xgOv.home == null && xgOv.away == null) {
            setStaleSince(null)
            setMarketDown(false)
          }
        })
        .catch((e: any) => {
          if (seq !== reqSeq.current) return
          const detail = e?.response?.data?.detail
          if (e?.response?.status === 503) {
            // 503 = pas de cotes du marché assez récentes pour en tirer le xG
            // (MarketXgService.MAX_SNAPSHOT_AGE) : on propose la saisie manuelle des xG.
            setPricing(null)
            setMarketDown(true)
            setError(null)
            setStaleSince(detail?.last_scraped_at ?? null)
            return
          }
          setError(
            typeof detail === 'string'
              ? detail
              : detail?.message ?? 'Erreur lors du calcul des cotes',
          )
        })
        .finally(() => {
          if (seq === reqSeq.current) setLoading(false)
        })
    }, 250)
    return () => clearTimeout(t)
  }, [ready, selectedId, pens.home, pens.away, homeKey, awayKey, xgOv.home, xgOv.away])

  // Tireur de penalty : un par équipe ; re-cliquer le tireur choisi revient à la détection automatique.
  const choosePen = (side: Side) => (playerId: number) => {
    if (selectedId == null) return
    const next = { ...pens, [side]: pens[side] === playerId ? null : playerId }
    setPens(next)
    setPenTakers(selectedId, next.home, next.away).catch(() =>
      setError('Tireur de penalty non enregistré (erreur) : appliqué à ce calcul seulement.'),
    )
  }

  const bumpXg = (side: Side, delta: number) => {
    if (!pricing) return
    const base = xgOv[side] ?? (side === 'home' ? pricing.home_match_xg : pricing.away_match_xg)
    const next = Math.max(XG_MIN, Math.round((base + delta) * 100) / 100)
    setXgOv((cur) => ({ ...cur, [side]: next }))
  }
  const adjusted = xgOv.home != null || xgOv.away != null

  const pick = useCallback(
    (f: FixtureOut) => {
      router.replace(`?match=${f.id}`, { scroll: false })
      setSelectedId(f.id)
    },
    [router],
  )

  const toggleStarter = (side: Side) => (playerId: number) =>
    setStarters((cur) => ({
      ...cur,
      [side]: cur[side].includes(playerId) ? cur[side].filter((id) => id !== playerId) : [...cur[side], playerId],
    }))

  const fixture = useMemo(() => fixtures.find((f) => f.id === selectedId) ?? null, [fixtures, selectedId])

  // Bascule entre les compos du match (officielle, probable Bzzoiro, la tienne).
  const switchCompo = (side: Side, type: string) => {
    const lu = toutesLesCompos(lineups[side]).find((c) => c.lineup_type === type)
    if (!lu?.starter_ids?.length) return
    const ids = lu.starter_ids
    setChoice((cur) => ({ ...cur, [side]: type }))
    setStarters((cur) => ({ ...cur, [side]: ids }))
    setSavedStarters((cur) => ({ ...cur, [side]: keyOf(ids) }))
    setSaving((cur) => ({ ...cur, [side]: 'idle' }))
    setMode((cur) => ({ ...cur, [side]: 'xi' }))
  }

  // Enregistre les titulaires cochés comme compo probable de l'équipe (retrouvée au retour sur le match).
  const saveLineup = (side: Side) => {
    if (selectedId == null || !pricing) return
    const squad = side === 'home' ? pricing.home_players : pricing.away_players
    const chosen = new Set(starters[side])
    const players = squad
      .filter((p) => chosen.has(p.player_id))
      .map((p) => ({
        player_name: p.player_name,
        position: familleDePoste(p.position),
        is_starter: true,
        player_api_id: p.player_id,
      }))
    const team = side === 'home' ? pricing.home_team : pricing.away_team
    setSaving((cur) => ({ ...cur, [side]: 'saving' }))
    saveProbableLineup({ fixture_id: selectedId, team, players })
      .then(() => {
        if (selectedIdRef.current !== selectedId) return
        setSavedStarters((cur) => ({ ...cur, [side]: keyOf(players.map((p) => p.player_api_id)) }))
        const mine: FixtureTeamLineup = {
          lineup_id: null,
          lineup_type: 'probable_manual',
          team,
          starter_ids: players.map((p) => p.player_api_id),
        }
        setLineups((cur) => {
          // Ta compo remplace l'ancienne ; la compo retenue suit la priorité du site
          // (officielle > la tienne > probable Bzzoiro), les autres restent en bascule.
          const compos = [...toutesLesCompos(cur[side]).filter((c) => c.lineup_type !== 'probable_manual'), mine]
          compos.sort((x, y) => PRIORITE.indexOf(x.lineup_type) - PRIORITE.indexOf(y.lineup_type))
          const [retenue, ...autres] = compos
          return { ...cur, [side]: { ...retenue, alternatives: autres } }
        })
        setChoice((cur) => ({ ...cur, [side]: 'probable_manual' }))
        setSaving((cur) => ({ ...cur, [side]: 'idle' }))
      })
      .catch(() => setSaving((cur) => ({ ...cur, [side]: 'error' })))
  }

  const homeName = pricing ? pricing.home_badge?.name_fr ?? pricing.home_team : fixture?.home_badge?.name_fr ?? fixture?.home_team
  const awayName = pricing ? pricing.away_badge?.name_fr ?? pricing.away_team : fixture?.away_badge?.name_fr ?? fixture?.away_team
  const competition = pricing?.competition_name ?? fixture?.competition_name ?? null
  const kickoff = fixture
    ? `${new Date(fixture.kickoff_utc).toLocaleDateString('fr-FR', { weekday: 'long', day: 'numeric', month: 'long' })} · ${kickoffTime(fixture.kickoff_utc)}`
    : null
  const scrapedAt = pricing?.last_scraped_at ? kickoffTime(pricing.last_scraped_at) : null

  const sides: Side[] = ['home', 'away']

  return (
    <div className={s.ev}>
      <div className={s.wrap}>
        <MatchRail
          fixtures={fixtures}
          day={day}
          onDay={setDay}
          query={query}
          onQuery={setQuery}
          open={open}
          onToggle={(c) => setOpen((o) => ({ ...o, [c]: !o[c] }))}
          selectedId={selectedId}
          onPick={pick}
        />

        <div className={s.main}>
          {fixturesError && (
            <div className={s.faint} style={{ fontSize: 13 }}>
              Liste des matchs indisponible (erreur de chargement).
            </div>
          )}
          {selectedId == null ? (
            <div className={s.faint} style={{ fontSize: 14 }}>
              Choisis un match dans la liste.
            </div>
          ) : (
            <>
              <div>
                <div className={s.faint} style={{ fontSize: 13 }}>
                  {[competition, kickoff].filter(Boolean).join(' · ')}
                </div>
                <div style={{ fontSize: 24, fontWeight: 700, marginTop: 4 }}>
                  {homeName && awayName ? `${homeName} – ${awayName}` : 'Chargement…'}
                </div>
                {pricing && (
                  <div className={s.faint} style={{ fontSize: 14, marginTop: 6 }}>
                    xG du match :{' '}
                    {sides.map((side, i) => (
                      <span key={side}>
                        {i > 0 && ' · '}
                        {side === 'home' ? homeName : awayName}{' '}
                        <button className={s.xgBtn} onClick={() => bumpXg(side, -XG_STEP)} aria-label={`Baisser le xG de ${side === 'home' ? homeName : awayName}`}>
                          −
                        </button>
                        <XgInput
                          className={s.xgInput}
                          label={`xG de ${side === 'home' ? homeName : awayName}`}
                          value={xgOv[side] ?? (side === 'home' ? pricing.home_match_xg : pricing.away_match_xg)}
                          onCommit={(n) => setXgOv((cur) => ({ ...cur, [side]: n }))}
                        />
                        <button className={s.xgBtn} onClick={() => bumpXg(side, XG_STEP)} aria-label={`Monter le xG de ${side === 'home' ? homeName : awayName}`}>
                          +
                        </button>
                      </span>
                    ))}
                    {marketDown ? (
                      ' — xG saisis à la main (pas de cotes du marché récentes)'
                    ) : adjusted ? (
                      <>
                        {' — ajusté à la main · '}
                        <button className={s.linkBtn} onClick={() => setXgOv({ home: null, away: null })}>
                          Revenir au marché
                        </button>
                      </>
                    ) : (
                      scrapedAt && ` — cotes du marché à ${scrapedAt}`
                    )}
                  </div>
                )}
                {marketDown && (
                  <div style={{ fontSize: 13, marginTop: 6, color: '#ffc98a' }}>
                    {staleSince
                      ? `Cotes du marché anciennes (${fmtAge(staleSince)})`
                      : 'Pas de cotes du marché pour ce match'}
                    {' : '}renseigne les xG des deux équipes pour calculer.
                  </div>
                )}
                {marketDown && !pricing && (
                  <form
                    style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 12, marginTop: 12, fontSize: 14 }}
                    onSubmit={(e) => {
                      e.preventDefault()
                      const h = parseXg(manualDraft.home)
                      const a = parseXg(manualDraft.away)
                      if (h != null && a != null) setXgOv({ home: h, away: a })
                    }}
                  >
                    {sides.map((side) => (
                      <label key={side} style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                        <span>{side === 'home' ? homeName : awayName}</span>
                        <input
                          className={s.xgInput}
                          inputMode="decimal"
                          placeholder="xG"
                          aria-label={`xG de ${side === 'home' ? homeName : awayName}`}
                          value={manualDraft[side]}
                          onChange={(e) => setManualDraft((cur) => ({ ...cur, [side]: e.target.value }))}
                        />
                      </label>
                    ))}
                    <button
                      type="submit"
                      className={s.saveBtn}
                      disabled={parseXg(manualDraft.home) == null || parseXg(manualDraft.away) == null || loading}
                    >
                      {loading ? 'Calcul…' : 'Calculer'}
                    </button>
                  </form>
                )}
                {error && (
                  <div style={{ fontSize: 13, marginTop: 6, color: '#ffc98a' }}>{error}</div>
                )}
                {bookError && (
                  <div style={{ fontSize: 13, marginTop: 6, color: '#ffc98a' }}>
                    Cotes Betclic, Unibet et PMU indisponibles (erreur de chargement).
                  </div>
                )}
              </div>

              {pricing && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 24, opacity: loading ? 0.6 : 1, transition: 'opacity .15s' }}>
                  {sides.map((side) => {
                    const squad = side === 'home' ? pricing.home_players : pricing.away_players
                    const squadIds = new Set(squad.map((p) => p.player_id))
                    const checked = starters[side].filter((id) => squadIds.has(id)).length
                    const main = lineups[side]
                    const compos = toutesLesCompos(main)
                    const active = compos.find((c) => c.lineup_type === choice[side]) ?? main
                    const officialOut = compos.some((c) => c.lineup_type === 'official')
                    const proposees = compos
                      .filter((c) => ORDRE_BASCULE.includes(c.lineup_type) && (c.starter_ids?.length ?? 0) >= MIN_STARTERS)
                      .sort((x, y) => ORDRE_BASCULE.indexOf(x.lineup_type) - ORDRE_BASCULE.indexOf(y.lineup_type))
                    const switcher =
                      proposees.length >= 2
                        ? {
                            options: proposees.map((c) => ({ value: c.lineup_type, label: compoLabel(c.lineup_type) })),
                            value: active?.lineup_type ?? '',
                            onChange: (v: string) => switchCompo(side, v),
                          }
                        : null
                    return (
                      <TeamOddsTable
                        key={side}
                        name={(side === 'home' ? homeName : awayName) ?? ''}
                        badge={side === 'home' ? pricing.home_badge : pricing.away_badge}
                        xg={side === 'home' ? pricing.home_match_xg : pricing.away_match_xg}
                        mode={mode[side]}
                        onMode={(m) => setMode((cur) => ({ ...cur, [side]: m }))}
                        squad={squad}
                        lineup={side === 'home' ? pricing.home_lineup_players : pricing.away_lineup_players}
                        starterIds={starters[side]}
                        onToggleStarter={toggleStarter(side)}
                        saveState={
                          // Officielle : elle prime sur tout, une compo enregistrée ne la remplacerait pas.
                          active?.lineup_type === 'official'
                            ? null
                            : saving[side] === 'saving'
                              ? 'saving'
                              : saving[side] === 'error'
                                ? 'error'
                                : keyOf(starters[side]) !== savedStarters[side]
                                  ? 'dirty'
                                  : active?.lineup_type === 'probable_manual'
                                    ? 'saved'
                                    : null
                        }
                        switcher={switcher}
                        onSave={checked >= MIN_STARTERS ? () => saveLineup(side) : undefined}
                        note={lineupNote(
                          active,
                          lineupFailed,
                          checked,
                          (side === 'home' ? pricing.home_lineup_warnings : pricing.away_lineup_warnings) ?? [],
                          officialOut,
                        )}
                        bookOdds={bookOdds}
                        penTakerId={pens[side]}
                        onPenTaker={choosePen(side)}
                      />
                    )
                  })}
                </div>
              )}

              <div className={s.faint} style={{ fontSize: 12, lineHeight: 1.6 }}>
                Alpha = calcul actuel (saison), Beta = saison + carrière. Cotes Betclic, Unibet et PMU telles que
                récupérées ; — = cote non proposée. En vert : cote book au-dessus des deux cotes Ev0 de plus de 5 %.
                Mode Compo : l’xG de l’équipe est réparti entre les titulaires cochés.
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  )
}

export default function CalculatorPage() {
  return (
    <Suspense>
      <CalculatorInner />
    </Suspense>
  )
}
