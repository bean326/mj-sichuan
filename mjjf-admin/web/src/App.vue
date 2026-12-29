<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import QRCode from 'qrcode'
import ManualScore from './ManualScore.vue'

type Player = { code: string; name: string; team_code?: string; team_name?: string }
type Scoring = { key: string; label: string; points_label: string; score_label: string; teams: boolean; ocr: boolean; max_hands: number }
type Tournament = { id: string; name: string; ruleset: string; status: string; round_count: number; hands_per_round: number | null;
  role: 'owner' | 'reviewer'; planned_start_at: string | null; planned_end_at: string | null; started_at: string | null }
type EventPage = 'overview' | 'players' | 'rounds' | 'review' | 'ranking' | 'permissions'
type WorkspacePage = EventPage | 'dashboard' | 'events' | 'create' | 'history' | 'archive' | 'accounts'
type SessionInfo = {authenticated: boolean; username: string | null; is_admin: boolean; csrf_token: string; public_origin: string | null}
type ManagedAccount = {username: string; is_admin: boolean}
type Table = { table: number; players: Player[]; official_revision: number; pending: number; resolved_reason: string | null }
type Round = { number: number; state: string; seat_revision: number; accepts_upload: boolean; tables: Table[]; snapshot: { version: number; invalidated: boolean } | null }
type Competition = Tournament & { players: Player[]; rounds: Round[]; scoring: Scoring }
type Entry = { id: number; round_number: number; table_number: number; kind: string; state: string; created_at: string }
type EntryPage = { submissions: Entry[]; before: number | null }
type Ranked = Player & { rank: number; points_cents: number; adjusted_cents: number; games: number }
type ResultPlayer = Player & { seat: string; penalty_cents: number; raw_score: number; points_cents: number;
  members?: string[]; points_penalty_cents?: number; forfeit?: boolean }
type McrHand = { type: 'self' | 'draw' | 'discard'; winner: number; payer: number; fan: number; flowers: number;
  main: string; fans: string[]; adjustment: number }
type Score = { players: ResultPlayer[]; mcr_hands?: McrHand[]; hands?: number[][]; handNumbers?: number[]; cumulative?: number[][];
  team_hands?: number[][]; decision_reason?: string; paperTotals?: number[]; penalties_cents?: (number | null)[][] }
type Review = Entry & { score: Score; official_score: Score | null; official_revision: number; manual_reason: string | null }
type Snapshot = { round_ranking: Ranked[]; cumulative_ranking: Ranked[]; version?: number; published_at?: string; invalidated?: boolean }
type Ranking = {preview: Snapshot; published: Snapshot | null; versions: {version: number; invalidated: boolean; created_at: string}[]}
type ArchiveItem = { id: string; name: string; imported_at: string }
type Archive = ArchiveItem & { ranking: Ranked[]; tables: { round: number; table: number;
  revisions: { version: number; legacy_saved_at: string; score: { players: {code: string; name: string; total: number; net: number}[] } }[] }[] }
type Notice = Pick<Entry, 'id' | 'round_number' | 'table_number' | 'kind'> & { event_id: string; event_name: string }

const authenticated = ref(false)
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const success = ref('')
const username = ref('')
const accountName = ref('')
const systemAdmin = ref(false)
const accounts = ref<ManagedAccount[]>([])
const newUsername = ref('')
const newPassword = ref('')
const resetUsername = ref('')
const resetPassword = ref('')
const confirmResetPassword = ref('')
const password = ref('')
const page = ref<WorkspacePage>('dashboard')
const lastEventId = ref('')
const eventSearch = ref('')
const eventStatus = ref('')
const eventDate = ref('')
const today = ref(beijingLocal(new Date()).slice(0, 10))
const title = ref('')
const plannedStart = ref('')
const plannedEnd = ref('')
const scheduleStart = ref('')
const scheduleEnd = ref('')
const plannedRounds = ref(2)
const plannedHands = ref<number | ''>('')
const legacyHands = ref<number | ''>('')
const rulesets = ref<Scoring[]>([])
type Project = 'sichuan' | 'guobiao'
const project = ref<Project>('sichuan')
const projectName = computed(() => project.value === 'guobiao' ? '国标' : '川麻')
const eventsUrl = computed(() => '/api/admin/events?project=' + project.value)
const ruleset = ref('sichuan_singles_v1')
const events = ref<Tournament[]>([])
const activeEvents = computed(() => events.value.filter(event => event.status !== 'finished'))
const finishedEvents = computed(() => events.value.filter(event => event.status === 'finished'))
const handLimit = computed(() => rulesets.value.find(format => format.key === ruleset.value)?.max_hands)
const archives = ref<ArchiveItem[]>([])
const archive = ref<Archive | null>(null)
const current = ref<Competition | null>(null)
const reviewers = ref<string[]>([])
const reviewerName = ref('')
const roundNo = ref(1)
const rosterText = ref('')
const rosterPreview = ref<Player[] | null>(null)
const seats = ref('')
const byes = ref('')
const seed = ref(1)
const reason = ref('')
const rulingTable = ref<number | null>(null)
const rulingSides = ref([false, false])
const rulingReason = ref('')
const manual = ref<{table: Table; round: number; seats: number; requestId: string; official_revision: number; score: Score | null} | null>(null)
const reopenReason = ref('')
const entries = ref<Entry[]>([])
const entryBefore = ref<number | null>(null)
const nextEntryBefore = ref<number | null>(null)
const selected = ref<Review | null>(null)
const ranking = ref<Ranking | null>(null)
const historicalRanking = ref<Snapshot | null>(null)
const displayCumulative = ref(true)
const link = ref('')
const qr = ref('')
const linkedRound = ref<number | null>(null)
const publicOrigin = ref(location.origin)
const notices = ref<Notice[]>([])
const unread = ref<Record<string, number>>({})
const pending = ref<Record<string, {count: number; round: number}>>({})
const desktop = ref('Notification' in window && Notification.permission === 'granted')
let csrf = ''
let after = 0
let sessionRevision = 0
let polling = false
let timer: number | undefined
const noticeHighWater = new Map<string, number>()
let noticeScope = new Set<string>()
let lastRoundRefresh = 0

const activeRound = computed(() => current.value?.rounds.find(item => item.number === roundNo.value))
const roundState = computed(() => activeRound.value?.state || 'draft')
const isOwner = computed(() => current.value?.role === 'owner')
const eventMenu: {id: EventPage; label: string; ownerOnly?: boolean}[] = [
  {id: 'overview', label: '赛事概览'}, {id: 'players', label: '选手与排座'},
  {id: 'rounds', label: '轮次与扫码', ownerOnly: true}, {id: 'review', label: '成绩审核'},
  {id: 'ranking', label: '排名与导出'}, {id: 'permissions', label: '协管授权', ownerOnly: true},
]
const visibleEventMenu = computed(() => eventMenu.filter(item => !item.ownerOnly || isOwner.value))
const inEvent = computed(() => eventMenu.some(item => item.id === page.value))
const activeSorted = computed(() => [...activeEvents.value].sort((left, right) =>
  (left.planned_start_at ?? '\uffff').localeCompare(right.planned_start_at ?? '\uffff')))
const todaysEvents = computed(() => activeSorted.value.filter(event => localTime(event.planned_start_at).startsWith(today.value)))
const lastEvent = computed(() => events.value.find(event => event.id === lastEventId.value))
const pendingEvents = computed(() => events.value.filter(event => pending.value[event.id]))
const pendingTotal = computed(() => Object.values(pending.value).reduce((total, item) => total + item.count, 0))
const filteredEvents = computed(() => (page.value === 'history' ? finishedEvents.value : activeSorted.value)
  .filter(event => matchesName(event.name) && (!eventStatus.value || event.status === eventStatus.value) &&
    (!eventDate.value || localTime(event.planned_start_at).startsWith(eventDate.value))))
const filteredArchives = computed(() => archives.value.filter(item => !eventDate.value && matchesName(item.name)))
const openingBlocked = computed(() => {
  const event = current.value
  if (!event) return ''
  if (event.status === 'draft' && event.hands_per_round == null) return '请先确定每局计划副数。'
  if (!event.players.length) return '请先录入或导入选手名单并保存。'
  if (!activeRound.value?.tables.length) return '请先生成或手工录入并保存排座。'
  if (event.rounds.some(round => round.state === 'open')) return '还有一局正在交分，请先锁榜。'
  const lockedEarlier = event.rounds.filter(round => round.number < roundNo.value && round.state === 'locked').length
  if (lockedEarlier !== roundNo.value - 1) return '请按顺序完成前面的局次。'
  if (!publicOrigin.value) return '仅本机模式不能扫码交分，请使用现场 Wi-Fi HTTPS 地址启动。'
  return ''
})
const tableProgress = computed(() => {
  const tables = activeRound.value?.tables ?? []
  return {total: tables.length, official: tables.filter(table => table.official_revision).length,
    resolved: tables.filter(table => table.resolved_reason).length,
    pending: tables.filter(table => table.pending).length,
    missing: tables.filter(table => !table.official_revision && !table.resolved_reason && !table.pending).length}
})
const eventBase = computed(() => `/api/admin/events/${current.value?.id ?? ''}`)
const roundBase = computed(() => `${eventBase.value}/rounds/${roundNo.value}`)
const currentRanking = computed(() => {
  if (!ranking.value) return []
  const snapshot = historicalRanking.value ?? (ranking.value.published && !ranking.value.published.invalidated ? ranking.value.published : ranking.value.preview)
  return displayCumulative.value ? snapshot.cumulative_ranking : snapshot.round_ranking
})
const stateText: Record<string, string> = {draft: '未开放', open: '收集中', locked: '已锁榜', running: '进行中', finished: '已结束',
  pending: '待审核', approved: '已入账', rejected: '已退回', superseded: '已被替换'}

function beijingLocal(date: Date) { return new Date(date.getTime() + 8 * 3600_000).toISOString().slice(0, 16) }

function localTime(value: string | null) {
  if (!value) return ''
  const date = new Date(`${value.replace(' ', 'T')}Z`)
  return Number.isFinite(date.getTime()) ? beijingLocal(date) : ''
}

function displayTime(value: string | null) { return localTime(value).replace('T', ' ') || '未设置' }

function matchesName(name: string) { return name.toLocaleLowerCase().includes(eventSearch.value.trim().toLocaleLowerCase()) }

function rulesetName(key: string) { return rulesets.value.find(item => item.key === key)?.label || key }

function navigate(target: WorkspacePage) {
  if (target === 'events' || target === 'history') {
    eventSearch.value = ''
    eventStatus.value = ''
    eventDate.value = ''
  }
  page.value = target
  window.scrollTo(0, 0)
}

function lastKey() { return `mjjf-last-event:${accountName.value}:${project.value}` }

function rememberEvent(eventId: string) {
  lastEventId.value = eventId
  try { localStorage.setItem(lastKey(), eventId) } catch { return }
}

function setAccount(name: string) {
  accountName.value = name
  let initial: Project = 'sichuan'
  try { if (localStorage.getItem('mjjf-project:' + name) === 'guobiao') initial = 'guobiao' } catch {}
  setProject(initial)
}

function setProject(value: Project) {
  project.value = value
  ruleset.value = value === 'guobiao' ? 'mcr_singles_4210_v1' : 'sichuan_singles_v1'
  plannedHands.value = value === 'guobiao' ? 16 : ''
  try {
    lastEventId.value = localStorage.getItem(lastKey()) || ''
    localStorage.setItem('mjjf-project:' + accountName.value, value)
  } catch { lastEventId.value = '' }
}

async function changeProject(value: Project) {
  if (project.value === value || busy.value) return
  await action(async () => {
    sessionRevision++
    after = 0
    noticeScope.clear()
    noticeHighWater.clear()
    notices.value = []
    unread.value = {}
    pending.value = {}
    events.value = []
    archives.value = []
    rulesets.value = []
    current.value = null
    archive.value = null
    selected.value = null
    manual.value = null
    ranking.value = null
    historicalRanking.value = null
    title.value = plannedStart.value = plannedEnd.value = ''
    plannedRounds.value = 2
    clearLink()
    resetEntries()
    setProject(value)
    navigate('dashboard')
    await Promise.all([loadEvents(), loadRulesets(), loadArchives()])
  })
  void poll()
}

function setScheduleDraft(event: Tournament) {
  scheduleStart.value = localTime(event.planned_start_at)
  scheduleEnd.value = localTime(event.planned_end_at)
}
const points = (value: number) => value / 100
const noticeText = (notice: Notice) => `${notice.event_name} · 第 ${notice.round_number} 轮 · ${notice.table_number} 桌 · ${notice.kind === 'correction' ? '更正申请' : '新交分'}`

async function request<Result>(path: string, method = 'GET', body?: unknown): Promise<Result> {
  const revision = sessionRevision
  const headers: Record<string, string> = {}
  if (method !== 'GET') headers['X-CSRF-Token'] = csrf
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const reading = method === 'GET' ? new AbortController() : null
  const deadline = reading ? window.setTimeout(() => reading.abort(), 8000) : undefined
  try {
    const response = await fetch(path, {method, headers, signal: reading?.signal,
      body: body === undefined ? undefined : JSON.stringify(body)})
    if (response.status === 204) return undefined as Result
    const result = await response.json().catch(failure => {
      if (response.ok) throw failure
      return {}
    })
    if (!response.ok) {
      if (response.status === 401 && path.startsWith('/api/admin/') && revision === sessionRevision) clearSession()
      throw new Error(result.error || '请求失败，请检查网络后重试。')
    }
    return result as Result
  } catch (failure) {
    if (reading?.signal.aborted) throw new Error('读取超时，请检查网络后重试。')
    throw failure
  } finally {
    window.clearTimeout(deadline)
  }
}

async function action(work: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  success.value = ''
  try { await work() }
  catch (failure) { error.value = failure instanceof Error ? failure.message : '操作失败。' }
  finally { busy.value = false }
}

async function loadEvents() {
  events.value = (await request<{events: Tournament[]}>(eventsUrl.value)).events
}

async function loadArchives() {
  if (project.value === 'guobiao') { archives.value = []; return }
  archives.value = (await request<{archives: ArchiveItem[]}>('/api/admin/archives')).archives
}

async function loadRulesets() {
  rulesets.value = (await request<{rulesets: Scoring[]}>('/api/admin/rulesets?project=' + project.value)).rulesets
}

async function initialize() {
  try {
    const result = await request<SessionInfo>('/api/session')
    csrf = result.csrf_token
    publicOrigin.value = result.public_origin ?? location.origin
    authenticated.value = result.authenticated
    if (result.authenticated) {
      setAccount(result.username ?? '')
      systemAdmin.value = result.is_admin
      await Promise.all([loadEvents(), loadRulesets(), loadArchives()])
      void poll()
    }
  } catch (failure) { error.value = failure instanceof Error ? failure.message : '无法连接后台。' }
  finally { loading.value = false }
}

async function signIn() {
  await action(async () => {
    if (!csrf) await initialize()
    const result = await request<Pick<SessionInfo, 'csrf_token' | 'username' | 'is_admin'>>('/api/session/login', 'POST', {username: username.value, password: password.value})
    clearSession()
    csrf = result.csrf_token
    password.value = ''
    setAccount(result.username ?? '')
    systemAdmin.value = result.is_admin
    authenticated.value = true
    await Promise.all([loadEvents(), loadRulesets(), loadArchives()])
  })
  void poll()
}

async function signOut() {
  await action(async () => {
    const result = await request<{csrf_token: string}>('/api/session/logout', 'POST')
    csrf = result.csrf_token
    clearSession()
  })
}

function clearSession() {
  sessionRevision += 1
  after = 0
  noticeHighWater.clear()
  noticeScope.clear()
  lastRoundRefresh = 0
  authenticated.value = false
  accountName.value = ''
  systemAdmin.value = false
  accounts.value = []
  newUsername.value = ''
  newPassword.value = ''
  cancelPasswordReset()
  lastEventId.value = ''
  navigate('dashboard')
  noticeConnection.value = false
  events.value = []
  current.value = null
  reviewers.value = []
  reviewerName.value = ''
  archive.value = null
  archives.value = []
  notices.value = []
  unread.value = {}
  pending.value = {}
  resetEntries()
  selected.value = null
  manual.value = null
  historicalRanking.value = null
  clearLink()
}

function clearLink() { link.value = ''; qr.value = ''; linkedRound.value = null }

function resetEntries() { entries.value = []; entryBefore.value = null; nextEntryBefore.value = null }

async function loadAccounts() {
  accounts.value = (await request<{accounts: ManagedAccount[]}>('/api/admin/accounts')).accounts
}

function showAccounts() {
  void action(async () => {
    await loadAccounts()
    navigate('accounts')
  })
}

async function addAccount() {
  await action(async () => {
    if (!systemAdmin.value) return
    const created = await request<{username: string}>('/api/admin/accounts', 'POST', {username: newUsername.value, password: newPassword.value})
    newUsername.value = ''
    newPassword.value = ''
    await loadAccounts()
    success.value = `已创建工作人员账号 ${created.username}。如需协管某项赛事，请在该赛事单独授权。`
  })
}

function cancelPasswordReset() {
  resetUsername.value = ''
  resetPassword.value = ''
  confirmResetPassword.value = ''
}

function beginPasswordReset(name: string) {
  cancelPasswordReset()
  resetUsername.value = name
}

async function savePasswordReset() {
  await action(async () => {
    if (!systemAdmin.value || !resetUsername.value) return
    if (resetPassword.value !== confirmResetPassword.value) throw new Error('两次输入的密码不一致。')
    const account = resetUsername.value
    await request(`/api/admin/accounts/${encodeURIComponent(account)}/reset-password`, 'POST', {password: resetPassword.value})
    cancelPasswordReset()
    success.value = `已重置 ${account} 的密码，旧登录已失效。`
  })
}

async function selectEvent(eventId: string, requestedRound?: number, target: EventPage = 'overview') {
  archive.value = null
  if (current.value?.id !== eventId) {
    clearLink()
    rosterPreview.value = null
    rosterText.value = ''
    legacyHands.value = ''
    reviewers.value = []
    reviewerName.value = ''
  }
  current.value = await request<Competition>(`/api/admin/events/${eventId}/competition`)
  setScheduleDraft(current.value)
  rememberEvent(eventId)
  navigate(target)
  if (isOwner.value) await loadReviewers(eventId)
  const preferred = current.value.rounds.find(item => item.state === 'open') ||
    current.value.rounds.find(item => item.state === 'draft') || current.value.rounds.at(-1)
  await selectRound(requestedRound ?? preferred?.number ?? 1)
}

async function loadReviewers(eventId: string) {
  const result = await request<{reviewers: string[]}>(`/api/admin/events/${eventId}/reviewers`)
  if (current.value?.id === eventId) reviewers.value = result.reviewers
}

async function changeReviewer(account: string, grant: boolean) {
  await action(async () => {
    const eventId = current.value?.id
    if (!eventId || !isOwner.value) return
    await request(`/api/admin/events/${eventId}/reviewers/${encodeURIComponent(account)}`, grant ? 'PUT' : 'DELETE')
    await loadReviewers(eventId)
    if (grant) reviewerName.value = ''
    success.value = grant ? '已授予协管审核权限。' : '已撤销协管审核权限。'
  })
}

async function selectArchive(archiveId: string) {
  await action(async () => {
    archive.value = await request<Archive>(`/api/admin/archives/${archiveId}`)
    current.value = null
    clearLink()
    navigate('archive')
  })
}

async function selectRound(number: number) {
  roundNo.value = number
  rulingTable.value = null
  manual.value = null
  reopenReason.value = ''
  selected.value = null
  ranking.value = null
  historicalRanking.value = null
  resetEntries()
  reason.value = ''
  const tables = activeRound.value?.tables || []
  seats.value = tables.map(table => [table.table, ...table.players.map(player => player.code)].join(',')).join('\n')
  const assigned = new Set(tables.flatMap(table => table.players.map(player => player.code)))
  byes.value = tables.length ? current.value?.players.filter(player => !assigned.has(player.code)).map(player => player.code).join(',') ?? '' : ''
  await refreshRound()
}

async function refreshRound() {
  if (!activeRound.value || activeRound.value.state === 'draft') return
  const path = roundBase.value
  const before = entryBefore.value
  const [records, standings] = await Promise.all([loadEntries(path, before),
    request<Ranking>(`${path}/ranking`)])
  if (roundBase.value !== path) return
  if (entryBefore.value === before) applyEntries(records, before)
  ranking.value = standings
}

function loadEntries(path: string, before: number | null) {
  return request<EntryPage>(`${path}/submissions${before === null ? '' : `?before=${before}`}`)
}

function applyEntries(records: EntryPage, before: number | null) {
  entries.value = records.submissions
  nextEntryBefore.value = records.before
  entryBefore.value = before
}

async function changeEntryPage(before: number | null) {
  await action(async () => {
    const path = roundBase.value
    const records = await loadEntries(path, before)
    if (roundBase.value === path) applyEntries(records, before)
  })
}

async function refreshCompetition() {
  if (!current.value) return
  const eventId = current.value.id
  const updated = await request<Competition>(`${eventBase.value}/competition`)
  if (current.value?.id !== eventId) return
  current.value = updated
  lastRoundRefresh = Date.now()
  await refreshRound()
}

async function newEvent() {
  await action(async () => {
    const created = await request<Tournament>(eventsUrl.value, 'POST', {name: title.value, round_count: plannedRounds.value,
      ruleset: ruleset.value, hands_per_round: plannedHands.value,
      planned_start_at: plannedStart.value || null, planned_end_at: plannedEnd.value || null})
    title.value = ''
    plannedHands.value = project.value === 'guobiao' ? 16 : ''
    plannedStart.value = ''
    plannedEnd.value = ''
    await loadEvents()
    await selectEvent(created.id)
  })
}

async function saveSchedule() {
  await action(async () => {
    await request(`${eventBase.value}/schedule`, 'PATCH', {planned_start_at: scheduleStart.value || null,
      planned_end_at: scheduleEnd.value || null})
    await Promise.all([refreshCompetition(), loadEvents()])
    success.value = '赛事计划时间已保存。'
  })
}

async function saveLegacyPlan() {
  await action(async () => {
    await request(`${eventBase.value}/plan`, 'PATCH', {hands_per_round: legacyHands.value})
    legacyHands.value = ''
    await refreshCompetition()
    success.value = '每局计划副数已保存。'
  })
}

async function readRosterFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (file && file.size <= 400 * 1024) { rosterText.value = await file.text(); rosterPreview.value = null }
  else if (file) error.value = '名单文件不能超过 400 KiB。'
  input.value = ''
}

async function previewRoster() {
  await action(async () => { rosterPreview.value = (await request<{players: Player[]}>(`${eventBase.value}/roster/preview`, 'POST',
    {csv: rosterText.value})).players })
}

async function saveRoster() {
  await action(async () => {
    if (!rosterPreview.value) return
    await request(`${eventBase.value}/roster`, 'PUT', {players: rosterPreview.value})
    rosterPreview.value = null
    await refreshCompetition()
    success.value = '名单已保存。'
  })
}

async function saveSeats(automatic: boolean) {
  await action(async () => {
    const tables = seats.value.split(/\r?\n/).filter(line => line.trim()).map(line => {
      const [table, ...codes] = line.trim().split(/[,，\s]+/)
      return {table: Number(table), codes}
    })
    const rest = byes.value.trim().split(/[,，\s]+/).filter(Boolean)
    await request(`${roundBase.value}/seats`, 'PUT', automatic ? {seed: seed.value, byes: rest} : {tables, byes: rest})
    await refreshCompetition()
    await selectRound(roundNo.value)
    success.value = '草稿排座已保存。'
  })
}

async function deleteSeats() {
  if (!confirm('删除本轮草稿排座？')) return
  await action(async () => { await request(`${roundBase.value}/seats`, 'DELETE'); await refreshCompetition(); await selectRound(roundNo.value) })
}

async function issueLink(mode: 'open' | 'rotate' | 'pause' | 'reopen' | 'restore') {
  await action(async () => {
    if (mode === 'pause') {
      if (!confirm('暂停后，旧二维码立即失效。已提交成绩不变，后台仍可审核和补录。继续？')) return
      await request(`${roundBase.value}/pause`, 'POST')
      clearLink()
      await refreshCompetition()
      success.value = '已暂停扫码交分，后台审核和补录不受影响。'
      return
    }
    if (mode === 'reopen') {
      if (!confirm('重开后本轮及随后受影响的榜单须重新确认。继续？')) return
      await request(`${roundBase.value}/reopen`, 'POST', {reason: reopenReason.value, allow_upload: false})
      clearLink()
      reopenReason.value = ''
      await refreshCompetition()
      await loadEvents()
      success.value = '已重开本轮供后台补录；未开放扫码。'
      return
    }
    if (mode === 'open' && openingBlocked.value) throw new Error(openingBlocked.value)
    if (!publicOrigin.value) throw new Error('仅本机模式不能发放可供手机扫码的二维码。')
    const origin = new URL(publicOrigin.value)
    if (!['https:', 'http:'].includes(origin.protocol) || origin.username || origin.password || origin.pathname !== '/' || origin.search || origin.hash) {
      throw new Error('请填写选手访问的完整站点地址，不含路径或参数。')
    }
    if (mode === 'rotate' && !confirm('重生成后，选手必须扫描新二维码。继续？')) return
    const result = mode === 'restore'
      ? await request<{token: string; round: number}>(`${roundBase.value}/upload-link`)
      : await request<{token: string; round: number}>(`${roundBase.value}/${mode}`, 'POST')
    const tool = current.value?.ruleset === 'mcr_singles_4210_v1' ? 'guobiao' : 'submit'
    const href = `${origin.origin}/${tool}/#${result.token}`
    qr.value = await QRCode.toDataURL(href, {scale: 7, margin: 4})
    link.value = href
    linkedRound.value = result.round
    if (mode === 'restore') return
    reason.value = ''
    await refreshCompetition()
    await loadEvents()
  })
}

async function lock() {
  if (!confirm('确认本轮榜单？锁榜后本轮交分入口将关闭。')) return
  await action(async () => {
    const snapshot = await request<Snapshot>(`${roundBase.value}/lock`, 'POST')
    if (linkedRound.value === roundNo.value) clearLink()
    await refreshCompetition()
    await loadEvents()
    success.value = `第 ${roundNo.value} 轮榜单 v${snapshot.version} 已确认。`
  })
}

async function resolveTable(table: number) {
  const explanation = prompt('请输入取消此桌且不计分的裁决原因。')
  if (!explanation) return
  await action(async () => {
    await request(`${roundBase.value}/tables/${table}/resolve`, 'POST', {reason: explanation})
    await refreshCompetition()
  })
}

async function restoreTable(table: number) {
  const explanation = prompt(`撤销第 ${table} 桌的无成绩裁决后，该桌将重新计入应交桌次。请输入撤销原因。`)
  if (!explanation?.trim()) return
  await action(async () => {
    await request(`${roundBase.value}/tables/${table}/restore`, 'POST', {reason: explanation})
    await refreshCompetition()
    success.value = `第 ${table} 桌已恢复为应交桌次。若选手已打开交分页，请刷新后重新选桌。`
  })
}

function openRuling(table: Table) {
  manual.value = null
  rulingTable.value = table.table
  rulingSides.value = [false, false]
  rulingReason.value = ''
}

async function openManual(table: Table) {
  await action(async () => {
    const round = activeRound.value
    if (!round || round.state !== 'open') return
    const source = await request<{official_revision: number; score: Score | null}>(`${roundBase.value}/tables/${table.table}/manual-score`)
    manual.value = {table, round: round.number, seats: round.seat_revision, requestId: crypto.randomUUID(), ...source}
    rulingTable.value = null
  })
}

async function submitManual(payload: Record<string, unknown>) {
  await action(async () => {
    const draft = manual.value
    if (!draft) return
    const result = await request<{receipt: number; new: boolean}>(`${eventBase.value}/submissions`, 'POST', {
      ...payload, request_id: draft.requestId, round: draft.round, table: draft.table.table, seat_revision: draft.seats,
      expected_revision: draft.official_revision, players: draft.table.players.map(player => ({code: player.code})),
    })
    manual.value = null
    await refreshCompetition()
    await openReview(result.receipt)
    success.value = result.new ? '补录已提交，尚未入账。' : '与已有提交相同，未创建新版本。'
  })
}

async function chooseRanking(version: string) {
  await action(async () => {
    historicalRanking.value = version ? await request<Snapshot>(`${roundBase.value}/ranking?version=${version}`) : null
  })
}

async function submitRuling() {
  await action(async () => {
    const round = activeRound.value
    const table = round?.tables.find(item => item.table === rulingTable.value)
    if (!round || !table || !rulingSides.value.some(Boolean)) return
    if (!confirm('此操作将为本轮该桌提交判负，仍需在审核队列中采纳。继续？')) return
    const result = await request<{receipt: number}>(`${eventBase.value}/submissions`, 'POST', {
      request_id: crypto.randomUUID(), round: round.number, table: table.table, seat_revision: round.seat_revision,
      players: table.players.map(player => ({code: player.code})), confirmed: true, penaltiesReviewed: true,
      team_hands: [], score_penalties: [0, 0], point_penalties: [0, 0], forfeits: rulingSides.value,
      decision_reason: rulingReason.value, accept_correction: true,
    })
    rulingTable.value = null
    await refreshCompetition()
    await openReview(result.receipt)
  })
}

async function openReview(id: number) {
  selected.value = await request<Review>(`${eventBase.value}/submissions/${id}`)
  reason.value = ''
  if (page.value !== 'review') navigate('review')
  requestAnimationFrame(() => document.getElementById('review-panel')?.focus())
}

async function review(mode: string) {
  await action(async () => {
    if (!selected.value) return
    const record = selected.value
    const result = await request<Review>(`${eventBase.value}/submissions/${record.id}/review`, 'POST',
      {action: mode, reason: reason.value, expected_revision: record.official_revision})
    selected.value = result
    await refreshCompetition()
    success.value = mode === 'approve' ? `已采纳为正式成绩 v${result.official_revision}。` : '提交已退回。'
  })
}

async function readNotice(notice: Notice) {
  await action(async () => {
    await selectEvent(notice.event_id, notice.round_number, 'review')
    await openReview(notice.id)
    await request(`/api/admin/events/${notice.event_id}/notices/read`, 'POST', {through_id: notice.id})
    notices.value = notices.value.filter(item => item.event_id !== notice.event_id || item.id > notice.id)
  })
  void poll()
}

const noticeConnection = ref(false)
async function poll() {
  if (!authenticated.value || polling || busy.value) return
  const revision = sessionRevision
  polling = true
  try {
    const result = await request<{notices: Notice[]; cursor: number; unread: Record<string, number>;
      read_through: Record<string, number>; event_ids: string[]; pending: Record<string, {count: number; round: number}>}>(`/api/admin/notices?after=${after}&project=${project.value}`)
    if (!authenticated.value || revision !== sessionRevision || busy.value) return
    const scope = new Set(result.event_ids)
    if (scope.size !== events.value.length || events.value.some(event => !scope.has(event.id))) {
      const refreshed = await request<{events: Tournament[]}>(eventsUrl.value)
      if (!authenticated.value || revision !== sessionRevision || busy.value) return
      if (refreshed.events.length !== scope.size || refreshed.events.some(event => !scope.has(event.id))) return
      events.value = refreshed.events
    }
    if (current.value && !scope.has(current.value.id)) {
      current.value = null
      selected.value = null
      manual.value = null
      historicalRanking.value = null
      ranking.value = null
      resetEntries()
      clearLink()
      navigate('dashboard')
      error.value = '你已无法访问这场赛事。'
    }
    const isUnread = (item: Notice) => scope.has(item.event_id) && item.id > (result.read_through[item.event_id] ?? 0)
    notices.value = notices.value.filter(isUnread)
    for (const id of noticeHighWater.keys()) if (!scope.has(id)) noticeHighWater.delete(id)
    const added = after ? new Set(result.event_ids.filter(id => !noticeScope.has(id))) : new Set<string>()
    after = added.size ? 0 : result.cursor
    unread.value = result.unread
    pending.value = result.pending
    today.value = beijingLocal(new Date()).slice(0, 10)
    noticeConnection.value = true
    const incoming = result.notices.filter(item => {
      if (added.has(item.event_id) || !isUnread(item) || item.id <= (noticeHighWater.get(item.event_id) ?? 0)) return false
      noticeHighWater.set(item.event_id, item.id)
      return true
    }).reverse()
    noticeScope = scope
    if (incoming.length) {
      notices.value = [...incoming, ...notices.value].slice(0, 12)
      if (desktop.value && 'Notification' in window && Notification.permission === 'granted') {
        const latest = incoming[0]
        try {
          const popup = new Notification(incoming.length === 1 ? '三少麻将计分系统 · 新成绩提交' : `三少麻将计分系统 · ${incoming.length} 条新提交`,
            {body: noticeText(latest), tag: 'mjjf-notices'})
          popup.onclick = () => {
            if (authenticated.value && revision === sessionRevision) { window.focus(); void readNotice(latest) }
            popup.close()
          }
        } catch { desktop.value = false }
      }
    }
    if (!busy.value && current.value && (incoming.some(item => item.event_id === current.value?.id) ||
      (current.value.status !== 'finished' && Date.now() - lastRoundRefresh >= 6000))) await refreshCompetition()
  } catch { if (revision === sessionRevision) noticeConnection.value = false }
  finally { polling = false }
}

async function enableDesktop() {
  if (!('Notification' in window)) { error.value = '当前浏览器不支持系统通知，站内提醒仍会显示。'; return }
  desktop.value = await Notification.requestPermission() === 'granted'
  if (!desktop.value) error.value = '未获系统通知权限，站内提醒仍会显示。'
}

onMounted(() => {
  void initialize()
  timer = window.setInterval(poll, 2000)
  window.addEventListener('focus', poll)
  window.addEventListener('online', poll)
  document.addEventListener('visibilitychange', poll)
})
onUnmounted(() => {
  window.clearInterval(timer)
  window.removeEventListener('focus', poll)
  window.removeEventListener('online', poll)
  document.removeEventListener('visibilitychange', poll)
})
</script>

<template>
  <header class="top"><div><span class="brand">雀</span><strong>三少麻将计分系统</strong> <small>赛事管理</small></div>
    <div v-if="authenticated" class="actions"><span class="muted">{{ noticeConnection ? '交分提醒在线' : '正在连接提醒' }}</span>
      <button type="button" class="quiet" @click="enableDesktop">{{ desktop ? '系统通知已启用' : '启用系统通知' }}</button>
      <span class="account">当前账号：<strong>{{ accountName }}</strong> <small>{{ systemAdmin ? '系统管理员' : '工作人员' }}</small></span>
      <button type="button" class="quiet" :disabled="busy" @click="signOut">退出</button></div></header>
  <main :class="{ workspace: authenticated }">
    <p v-if="loading" role="status">正在加载赛事后台……</p>
    <template v-else>
      <nav v-if="authenticated" class="sidebar" aria-label="后台导航">
        <div class="projects" role="group" aria-label="切换项目">
          <button type="button" :disabled="busy" :aria-pressed="project === 'sichuan'" @click="changeProject('sichuan')">川麻</button>
          <button type="button" :disabled="busy" :aria-pressed="project === 'guobiao'" @click="changeProject('guobiao')">国标</button>
        </div>
        <button class="nav-item" type="button" :aria-current="page === 'dashboard' ? 'page' : undefined" :disabled="busy" @click="navigate('dashboard')">工作台 <span v-if="pendingTotal" class="badge">{{ pendingTotal }}</span></button>
        <details open><summary>赛事管理</summary>
          <ul class="nav-branch"><li><button class="nav-item" type="button" :aria-current="page === 'events' ? 'page' : undefined" :disabled="busy" @click="navigate('events')">我的赛事</button></li>
            <li><button class="nav-item" type="button" :aria-current="page === 'create' ? 'page' : undefined" :disabled="busy" @click="navigate('create')">创建赛事</button></li>
            <li><button class="nav-item" type="button" :aria-current="page === 'history' || page === 'archive' ? 'page' : undefined" :disabled="busy" @click="navigate('history')">历史赛事</button></li></ul>
        </details>
        <details v-if="systemAdmin" open><summary>系统管理</summary>
          <ul class="nav-branch"><li><button class="nav-item" type="button" :aria-current="page === 'accounts' ? 'page' : undefined" :disabled="busy" @click="showAccounts">账号管理</button></li></ul>
        </details>
        <details v-if="current" :key="current.id" open><summary>当前赛事</summary>
          <p class="nav-event">{{ current.name }} · {{ isOwner ? '负责人' : '协管' }}</p>
          <ul class="nav-branch"><li v-for="item in visibleEventMenu" :key="item.id"><button class="nav-item" type="button"
            :aria-current="page === item.id ? 'page' : undefined" :disabled="busy" @click="navigate(item.id)">{{ item.label }}
            <span v-if="item.id === 'review' && pending[current.id]" class="badge">{{ pending[current.id].count }}</span></button></li></ul>
        </details>
      </nav>
      <div class="content">
        <p v-if="error" role="alert" class="message error">{{ error }}</p>
        <p v-if="success" role="status" class="message success">{{ success }}</p>
        <form v-if="!authenticated" class="card stack login" @submit.prevent="signIn"><h1>管理员登录</h1>
          <label>账号<input v-model.trim="username" autocomplete="username" required /></label>
          <label>密码<input v-model="password" type="password" autocomplete="current-password" required /></label>
          <button :disabled="busy">登录</button>
          <details><summary>忘记密码？</summary><p class="muted">工作人员请联系系统管理员在后台重置。系统管理员请在安装软件的电脑运行本机恢复，或在云服务器终端重置；网页不提供免登录重置。</p></details></form>
        <template v-else-if="page === 'accounts' && systemAdmin">
          <section class="card stack"><h1>账号管理</h1><p class="muted">这里创建的是工作人员账号，不会自动获得其他赛事的访问权。需要担任协管时，在对应赛事的「协管授权」里添加此账号。</p>
            <form class="stack" @submit.prevent="addAccount"><div class="field-grid">
              <label>新账号<input v-model.trim="newUsername" pattern="[a-z0-9_.\-]{3,40}" maxlength="40" autocomplete="off" required /></label>
              <label>初始密码（6–12 个字符）<input v-model="newPassword" type="password" autocomplete="new-password" minlength="6" maxlength="12" required /></label>
              </div><div class="actions"><button :disabled="busy">创建工作人员账号</button></div></form>
          </section>
          <section class="card stack"><h2>已有账号</h2><div class="scroll"><table><thead><tr><th>账号</th><th>系统身份</th><th>操作</th></tr></thead>
            <tbody><tr v-for="account in accounts" :key="account.username"><td>{{ account.username }}</td><td>{{ account.is_admin ? '系统管理员' : '工作人员' }}</td>
              <td v-if="account.is_admin" class="muted">仅可在本机或服务器终端恢复</td>
              <td v-else><button type="button" class="quiet" :disabled="busy" @click="beginPasswordReset(account.username)">重置 {{ account.username }} 密码</button></td></tr></tbody></table></div>
            <form v-if="resetUsername" class="stack" @submit.prevent="savePasswordReset"><h3>重置 {{ resetUsername }} 的密码</h3>
              <p class="muted">新密码请私下交给本人。重置后原密码和旧登录失效，赛事权限及成绩不变。</p><div class="field-grid">
                <label>新密码（6–12 个字符）<input v-model="resetPassword" type="password" autocomplete="new-password" minlength="6" maxlength="12" required /></label>
                <label>确认新密码<input v-model="confirmResetPassword" type="password" autocomplete="new-password" minlength="6" maxlength="12" required /></label>
              </div><div class="actions"><button :disabled="busy">确认重置密码</button><button type="button" class="quiet" :disabled="busy" @click="cancelPasswordReset">取消</button></div></form>
          </section>
        </template>
        <template v-else-if="page === 'dashboard'">
          <section class="hero"><div><small>{{ projectName }}赛事管理</small><h1>工作台</h1><p class="muted">{{ today }} · 北京时间</p></div>
            <button v-if="lastEvent" type="button" class="quiet" :disabled="busy" @click="action(() => selectEvent(lastEvent!.id))">继续处理：{{ lastEvent.name }}</button>
            <button v-else type="button" class="quiet" @click="navigate('events')">查看我的赛事</button></section>
          <section class="card stack"><h2>待审核成绩 <span v-if="pendingTotal" class="badge">{{ pendingTotal }}</span></h2>
            <p v-if="!pendingEvents.length" class="muted">{{ noticeConnection ? '目前没有待审核成绩。' : '正在读取待审核成绩……' }}</p>
            <div v-for="event in pendingEvents" :key="event.id" class="queue-row"><div><strong>{{ event.name }}</strong><p class="muted">{{ pending[event.id].count }} 条待审核</p></div>
              <button type="button" class="quiet" :disabled="busy" @click="action(() => selectEvent(event.id, pending[event.id].round, 'review'))">去审核</button></div>
          </section>
          <section class="card stack"><h2>今天的赛事</h2><p v-if="!todaysEvents.length" class="muted">今天没有安排未结束的赛事。</p>
            <div v-for="event in todaysEvents" :key="event.id" class="queue-row"><div><strong>{{ event.name }}</strong><p class="muted">{{ displayTime(event.planned_start_at) }} · {{ stateText[event.status] }}</p></div>
              <button type="button" class="quiet" :disabled="busy" @click="action(() => selectEvent(event.id))">打开赛事</button></div>
          </section>
        </template>
        <section v-else-if="page === 'events' || page === 'history'" class="card stack" :aria-label="page === 'history' ? '历史赛事' : '我的赛事'">
          <div class="section-title"><h1>{{ page === 'history' ? '历史赛事' : '我的赛事' }}</h1>
            <button v-if="page === 'events'" type="button" @click="navigate('create')">新建赛事</button></div>
          <div class="field-grid"><label>搜索赛事<input v-model="eventSearch" type="search" placeholder="输入赛事名称" /></label>
            <label v-if="page === 'events'">赛事状态<select v-model="eventStatus"><option value="">全部状态</option><option value="draft">未开放</option><option value="running">进行中</option></select></label>
            <label>计划开赛日期<input v-model="eventDate" type="date" /></label></div>
          <p v-if="!filteredEvents.length && (page !== 'history' || !filteredArchives.length)" class="muted">没有符合条件的赛事。</p>
          <div v-if="filteredEvents.length || (page === 'history' && filteredArchives.length)" class="scroll"><table><thead><tr><th>赛事名称</th><th>赛制</th><th>计划开赛（北京时间）</th><th>状态</th><th>我的身份</th></tr></thead><tbody>
            <tr v-for="event in filteredEvents" :key="event.id"><td><button type="button" class="link-button" :disabled="busy" @click="action(() => selectEvent(event.id))">{{ event.name }}<span v-if="unread[event.id]" class="badge" aria-label="未读提醒">{{ unread[event.id] }}</span></button></td>
              <td>{{ rulesetName(event.ruleset) }}</td><td>{{ displayTime(event.planned_start_at) }}</td><td>{{ stateText[event.status] }}</td><td>{{ event.role === 'reviewer' ? '协管' : '负责人' }}</td></tr>
            <template v-if="page === 'history'"><tr v-for="item in filteredArchives" :key="item.id"><td><button type="button" class="link-button" :disabled="busy" @click="selectArchive(item.id)">{{ item.name }}</button></td><td>旧版档案</td><td>未设置</td><td>只读</td><td>负责人</td></tr></template>
          </tbody></table></div>
        </section>
        <section v-else-if="page === 'create'" class="card stack"><h1>创建赛事</h1>
          <p class="muted">{{ project === 'guobiao' ? '国标单打按 4、2、1、0 计标准分。' : '川麻单打按 4、3、2、1 计局分，双打按 2V2 规则计分。' }}创建后导入选手和排座。</p>
          <form class="stack" @submit.prevent="newEvent"><div class="field-grid">
            <label>赛事名称<input v-model.trim="title" maxlength="80" required /></label>
            <label>比赛类型<select v-model="ruleset" required @change="plannedHands = ''"><option v-for="format in rulesets" :key="format.key" :value="format.key">{{ format.label }}</option></select></label>
            <label>计划局数<input v-model.number="plannedRounds" type="number" min="1" max="100" required /></label>
            <label>每局计划副数<input v-model.number="plannedHands" type="number" min="1" :max="handLimit" required /></label>
            <label>计划开赛时间（北京时间）<input v-model="plannedStart" type="datetime-local" required /></label>
            <label>计划结束时间（可选）<input v-model="plannedEnd" type="datetime-local" :min="plannedStart || undefined" /></label>
          </div><div class="actions"><button :disabled="busy || !rulesets.length">保存赛事</button><button type="button" class="quiet" @click="navigate('events')">返回赛事列表</button></div></form>
        </section>
        <section v-else-if="page === 'archive' && archive" class="card stack"><h1>{{ archive.name }}</h1><p class="muted">旧版历史档案 · 只读 · 导入于 {{ archive.imported_at }}（UTC）</p>
          <div class="scroll"><table><thead><tr><th>名次</th><th>选手</th><th>局分</th><th>扣后副分</th><th>场次</th></tr></thead>
            <tbody><tr v-for="player in archive.ranking" :key="player.code"><td>{{ player.rank }}</td><td>{{ player.code }} {{ player.name }}</td>
              <td>{{ points(player.points_cents) }}</td><td>{{ points(player.adjusted_cents) }}</td><td>{{ player.games }}</td></tr></tbody></table></div>
          <details v-for="table in archive.tables" :key="`${table.round}-${table.table}`"><summary>第 {{ table.round }} 轮 · {{ table.table }} 桌 · {{ table.revisions.length }} 个版本</summary>
            <div v-for="version in table.revisions" :key="version.version"><p>v{{ version.version }} · 原录入时间 {{ version.legacy_saved_at }}</p>
              <ul><li v-for="(player, seatIndex) in version.score.players" :key="seatIndex">{{ player.code }} {{ player.name || (player.code ? '' : '待关联选手') }} · 副分 {{ player.total }} · 局分 {{ player.net }}</li></ul></div></details>
        </section>
        <template v-else-if="current && inEvent">
          <section class="hero"><div><small>{{ current.scoring.label }} · {{ stateText[current.status] }} · 本赛事：{{ isOwner ? '负责人' : '协管' }}</small><h1>{{ current.name }}</h1>
            <p>{{ current.players.length }} 位选手 · {{ current.round_count }} 局 · {{ current.hands_per_round ? `每局计划 ${current.hands_per_round} 副` : '未设置每局计划副数（旧赛事）' }}</p></div>
            <label>当前轮次<select :value="roundNo" :disabled="busy" @change="action(() => selectRound(Number(($event.target as HTMLSelectElement).value)))">
              <option v-for="number in current.round_count" :key="number" :value="number">第 {{ number }} 轮</option></select></label></section>
          <section v-if="page === 'overview'" class="card stack"><h2>赛事概览</h2>
            <dl class="field-grid details-grid"><div><dt>计划开赛（北京时间）</dt><dd>{{ displayTime(current.planned_start_at) }}</dd></div>
              <div><dt>计划结束（北京时间）</dt><dd>{{ displayTime(current.planned_end_at) }}</dd></div>
              <div><dt>实际开赛（北京时间）</dt><dd>{{ displayTime(current.started_at) }}</dd></div></dl>
            <details v-if="isOwner"><summary>修改计划时间</summary><form class="stack" @submit.prevent="saveSchedule"><div class="field-grid">
              <label>计划开赛时间（北京时间）<input v-model="scheduleStart" type="datetime-local" /></label>
              <label>计划结束时间（可选）<input v-model="scheduleEnd" type="datetime-local" :min="scheduleStart || undefined" /></label>
              </div><div class="actions"><button :disabled="busy">保存计划时间</button></div></form></details>
          </section>
          <section v-if="page === 'overview'" class="card stack"><h2>第 {{ roundNo }} 轮 · {{ roundState === 'draft' ? '开赛检查' : '交分进度' }}</h2>
            <ul v-if="roundState === 'draft'" class="checklist"><li>选手名单 <strong>{{ current.players.length ? `已录入 ${current.players.length} 人` : '待录入' }}</strong></li>
              <li>本轮座位 <strong>{{ activeRound?.tables.length ? `已保存 ${activeRound.tables.length} 桌` : '待安排' }}</strong></li>
              <li>交分二维码 <strong>待生成</strong></li></ul>
            <div v-else class="field-grid"><div v-for="metric in [{label: '应交', count: tableProgress.total}, {label: '未交', count: tableProgress.missing}, {label: '待审核', count: tableProgress.pending}, {label: '已入账', count: tableProgress.official}, {label: '已裁决', count: tableProgress.resolved}]" :key="metric.label" class="metric"><strong>{{ metric.count }}</strong><span>{{ metric.label }}桌</span></div></div>
            <p v-if="roundState !== 'draft'" class="muted">交分二维码：{{ activeRound?.accepts_upload ? '已生成，可扫码交分' : roundState === 'locked' ? '本轮已锁榜' : '扫码交分已关闭' }}</p>
            <div class="actions"><button v-if="roundState === 'draft'" type="button" class="quiet" @click="navigate('players')">查看选手与排座</button>
              <button v-if="isOwner" type="button" class="quiet" @click="navigate('rounds')">前往轮次与扫码</button>
              <button v-if="roundState !== 'draft'" type="button" class="quiet" @click="navigate('review')">前往成绩审核</button></div>
          </section>
          <form v-if="page === 'overview' && isOwner && current.status === 'draft' && current.hands_per_round == null" class="card actions" @submit.prevent="saveLegacyPlan">
            <label>补填每局计划副数<input v-model.number="legacyHands" type="number" min="1" :max="current.scoring.max_hands" required /></label>
            <button :disabled="busy">保存计划</button></form>
          <section v-if="page === 'permissions' && isOwner" class="card stack"><h2>协管授权 · {{ reviewers.length }} 人</h2>
            <p class="muted">协管用自己的账号登录，可审核、查看和导出本赛事成绩，不能发码、修改赛程或锁榜。</p>
            <form class="actions" @submit.prevent="changeReviewer(reviewerName, true)">
              <label>协管账号<input v-model.trim="reviewerName" maxlength="40" required /></label>
              <button :disabled="busy || !reviewerName">授权协管</button></form>
            <ul v-if="reviewers.length" class="roster"><li v-for="account in reviewers" :key="account">{{ account }}
              <button type="button" class="quiet" :disabled="busy" @click="changeReviewer(account, false)">撤销 {{ account }} 的协管权限</button></li></ul>
          </section>
          <section v-if="page === 'players'" class="card stack"><h2>选手名单 · {{ current.players.length }} 人</h2>
            <p v-if="current.rounds.length" class="muted">已有排座。若需改名单，须先删除所有未生效草稿排座；已开赛名单保持不变。</p>
            <div v-else-if="isOwner" class="stack"><label>粘贴名单（每行 {{ current.scoring.teams ? '编号,姓名,队伍编号,队名' : '编号,姓名' }}）<textarea v-model="rosterText" rows="5" :placeholder="current.scoring.teams ? '001,张三,A,一队' : '001,张三'" @input="rosterPreview = null"></textarea></label>
              <label>或导入 UTF-8 CSV 文件 <input type="file" accept=".csv,text/csv" @change="readRosterFile" /></label>
              <div class="actions"><button type="button" class="quiet" :disabled="busy || !rosterText.trim()" @click="previewRoster">预览名单</button>
                <button v-if="rosterPreview" type="button" :disabled="busy" @click="saveRoster">确认保存 {{ rosterPreview.length }} 人</button></div></div>
            <ul v-if="(rosterPreview || current.players).length" class="roster"><li v-for="player in rosterPreview || current.players" :key="player.code">{{ player.code }} · {{ player.name }}<span v-if="player.team_code"> · {{ player.team_code }} {{ player.team_name }}</span></li></ul>
          </section>
          <section v-if="page === 'players' || (page === 'rounds' && isOwner)" class="card stack"><div class="section-title"><h2>第 {{ roundNo }} 轮 · {{ page === 'players' ? '座位安排' : stateText[roundState] }}</h2>
            <span v-if="activeRound">排座 v{{ activeRound.seat_revision }}</span></div>
            <p v-if="roundState !== 'draft'" class="muted" aria-label="本轮交分进度">应交 {{ tableProgress.total }} 桌 · 已入账 {{ tableProgress.official }} 桌 · 已裁决 {{ tableProgress.resolved }} 桌 · 待审核 {{ tableProgress.pending }} 桌 · 未交 {{ tableProgress.missing }} 桌</p>
            <p v-if="page === 'players' && !activeRound?.tables.length && (!isOwner || !current.players.length)" class="muted">本轮尚未保存座位。</p>
            <template v-if="page === 'players' && isOwner && roundState === 'draft' && current.players.length"><label>手工排座（桌号,东,南,西,北，填选手编号）<textarea v-model="seats" rows="4" placeholder="1,001,002,003,004"></textarea></label>
              <p v-if="current.scoring.teams" class="muted">每桌两队，搭档分别坐东西或南北；轮空时登记两名队员。</p>
              <label>明确轮空的编号（用逗号分隔，不计分）<input v-model="byes" /></label>
              <div class="actions"><button type="button" :disabled="busy || !seats.trim()" @click="saveSeats(false)">保存手工排座</button>
                <label class="inline">抽签种子 <input v-model.number="seed" type="number" min="0" max="2147483647" /></label>
                <button type="button" class="quiet" :disabled="busy || !current.players.length" @click="saveSeats(true)">按种子抽签</button>
                <button v-if="activeRound" type="button" class="quiet" :disabled="busy" @click="deleteSeats">删除草稿排座</button></div></template>
            <div v-if="activeRound?.tables.length" class="scroll"><table><thead><tr><th>桌号</th><th>东 / 南 / 西 / 北</th><th>交分状态</th><th></th></tr></thead>
              <tbody><tr v-for="table in activeRound.tables" :key="table.table"><td>{{ table.table }}</td>
                <td>{{ table.players.map(player => `${player.code} ${player.name}${player.team_code ? `（${player.team_code}）` : ''}`).join(' / ') }}</td>
                <td>{{ table.resolved_reason || (table.official_revision ? `正式 v${table.official_revision}` : '未入账') }}<span v-if="table.pending"> · {{ table.pending }} 待审核</span></td>
                <td><button v-if="isOwner && roundState === 'open' && !table.official_revision && !table.pending && !table.resolved_reason" type="button" class="quiet" :disabled="busy" @click="resolveTable(table.table)">无成绩裁决</button>
                  <button v-if="isOwner && roundState === 'open' && table.resolved_reason" type="button" class="quiet" :disabled="busy" @click="restoreTable(table.table)">撤销 {{ table.table }} 桌无成绩裁决</button>
                  <button v-if="isOwner && roundState === 'open' && !table.resolved_reason" type="button" class="quiet" :disabled="busy" @click="openManual(table)">{{ table.official_revision ? '更正' : '补录' }} {{ table.table }} 桌成绩</button>
                  <button v-if="isOwner && current.scoring.teams && roundState === 'open' && !table.resolved_reason" type="button" class="quiet" :disabled="busy" @click="openRuling(table)">录入 {{ table.table }} 桌判负</button></td></tr></tbody></table></div>
            <ManualScore v-if="isOwner && manual && roundState === 'open'" :key="manual.requestId" :table="manual.table.table"
              :roster="manual.table.players" :score="manual.score" :official-revision="manual.official_revision" :busy="busy"
              :hand-limit="current.hands_per_round ?? current.scoring.max_hands"
              :mode="current.scoring.teams ? 'doubles' : current.scoring.ocr ? 'sichuan' : 'mcr'" @submit="submitManual" @cancel="manual = null" />
            <form v-if="isOwner && rulingTable && current.scoring.teams && roundState === 'open'" class="stack" @submit.prevent="submitRuling">
              <h3>第 {{ rulingTable }} 桌 · 裁判判负</h3>
              <label><input v-model="rulingSides[0]" type="checkbox" /> 东西队判负</label>
              <label><input v-model="rulingSides[1]" type="checkbox" /> 南北队判负</label>
              <label>裁决原因<input v-model.trim="rulingReason" minlength="2" maxlength="250" required /></label>
              <div class="actions"><button :disabled="busy || !rulingSides.some(Boolean)">提交判负待审核</button><button type="button" class="quiet" @click="rulingTable = null">取消</button></div>
            </form>
            <div v-if="page === 'rounds' && isOwner && roundState === 'draft'" class="stack">
              <p v-if="openingBlocked" class="muted">{{ openingBlocked }}</p>
              <button type="button" :disabled="busy || !!openingBlocked" @click="issueLink('open')">{{ current.status === 'draft' && roundNo === 1 ? '正式开赛并生成二维码' : '开放本轮并生成二维码' }}</button>
            </div>
            <template v-if="page === 'rounds' && isOwner && activeRound">
              <div class="actions">
                <button v-if="roundState === 'open' && activeRound.accepts_upload" class="quiet" :disabled="busy" @click="issueLink('restore')">显示当前二维码</button>
                <button v-if="roundState === 'open' && activeRound.accepts_upload" class="quiet" :disabled="busy" @click="issueLink('pause')">暂停扫码交分</button>
                <button v-if="roundState === 'open'" class="quiet" :disabled="busy" @click="issueLink('rotate')">{{ activeRound.accepts_upload ? '重生成二维码' : '另行开放扫码并生成二维码' }}</button>
                <button v-if="roundState === 'open' || activeRound.snapshot?.invalidated" :disabled="busy" @click="lock">{{ roundState === 'open' ? '确认排名并锁榜' : '重新确认本轮榜单' }}</button></div>
              <div v-if="roundState === 'open' && activeRound.accepts_upload && link && linkedRound === roundNo" class="qr"><img :src="qr" alt="选手交分二维码" width="224" height="224" />
                <div class="stack"><strong>第 {{ roundNo }} 轮交分入口</strong><a :href="link" target="_blank" rel="noreferrer">打开选手交分页</a>
                  <input :value="link" readonly aria-label="交分链接" @focus="($event.target as HTMLInputElement).select()" /></div></div>
              <p v-if="roundState === 'open' && !activeRound.accepts_upload" class="muted">本轮仅可后台审核和补录，旧扫码链接仍然关闭。</p>
              <details v-if="roundState === 'locked'"><summary>已锁榜成绩有误？</summary><label>重开原因<input v-model="reopenReason" maxlength="250" /></label>
                <button type="button" class="quiet" :disabled="busy || !reopenReason.trim()" @click="issueLink('reopen')">重开本轮（仅后台补录）</button></details>
            </template>
          </section>
          <section v-if="page === 'review'" class="card stack"><h2>审核队列</h2>
            <div v-if="entryBefore !== null || nextEntryBefore !== null" class="actions">
              <button v-if="entryBefore !== null" type="button" class="quiet" :disabled="busy" @click="changeEntryPage(null)">返回最新提交</button>
              <button v-if="nextEntryBefore !== null" type="button" class="quiet" :disabled="busy" @click="changeEntryPage(nextEntryBefore)">查看更早的提交</button>
            </div>
            <p v-if="!entries.length" class="muted">{{ roundState === 'draft' ? '本轮尚未开放。' : '还没有交分。' }}</p>
            <div v-else class="scroll"><table><thead><tr><th>桌次</th><th>类型</th><th>状态</th><th></th></tr></thead><tbody>
              <tr v-for="entry in entries" :key="entry.id"><td>{{ entry.table_number }} 桌 · #{{ entry.id }}</td>
                <td>{{ entry.kind === 'correction' ? '更正申请' : '新交分' }}</td><td>{{ stateText[entry.state] }}</td>
                <td><button type="button" class="quiet" :disabled="busy" @click="action(() => openReview(entry.id))">查看 #{{ entry.id }}</button></td></tr>
            </tbody></table></div></section>
          <section v-if="page === 'review' && selected" id="review-panel" class="card stack review" tabindex="-1"><div class="section-title"><h2>第 {{ selected.round_number }} 轮 · {{ selected.table_number }} 桌 · #{{ selected.id }}</h2><span>{{ stateText[selected.state] }}</span></div>
            <div class="scroll"><table><thead><tr><th>座位</th><th>{{ current.scoring.teams ? '队伍' : '选手' }}</th><th>原始分</th><th>扣罚</th><th>{{ current.scoring.points_label }}</th><th v-if="selected.official_score">已有正式原始分 / 扣罚 / {{ current.scoring.points_label }}</th></tr></thead>
              <tbody><tr v-for="(player, index) in selected.score.players" :key="player.code"><td>{{ player.seat }}</td><td>{{ player.code }} {{ player.name }}</td>
                <td>{{ player.raw_score }}</td><td>{{ points(player.penalty_cents) }}<span v-if="player.points_penalty_cents"> · 扣盘分 {{ points(player.points_penalty_cents) }}</span></td><td>{{ points(player.points_cents) }}<span v-if="player.forfeit"> · 判负</span></td>
                <td v-if="selected.official_score">{{ selected.official_score.players[index].raw_score }} / {{ points(selected.official_score.players[index].penalty_cents) }} / {{ points(selected.official_score.players[index].points_cents) }}<span v-if="selected.official_score.players[index].forfeit"> · 判负</span></td></tr></tbody></table></div>
            <p v-if="selected.score.decision_reason">裁决：{{ selected.score.decision_reason }}</p>
            <p v-if="selected.manual_reason">后台补录原因：{{ selected.manual_reason }}</p>
            <details v-if="selected.score.mcr_hands"><summary>国标逐盘记录（{{ selected.score.mcr_hands.length }} 盘）</summary>
              <div class="scroll"><table><thead><tr><th>盘</th><th>和牌者</th><th>方式</th><th>主番</th><th>不含花</th><th>花牌</th><th>合计</th></tr></thead>
                <tbody><tr v-for="(hand, i) in selected.score.mcr_hands" :key="i"><td>{{ i + 1 }}</td>
                  <td v-if="hand.type === 'draw'" colspan="6">荒牌</td>
                  <template v-else><td>{{ selected.score.players[hand.winner]?.name }}</td>
                    <td>{{ hand.type === 'self' ? '自摸' : selected.score.players[hand.payer]?.name + '点炮' }}</td>
                    <td><details v-if="hand.main"><summary>{{ hand.main }}</summary>{{ hand.fans.join('、') }}<span v-if="hand.adjustment"> · 手调 {{ hand.adjustment }}</span></details><span v-else>手填</span></td>
                    <td>{{ hand.fan }}</td><td>{{ hand.flowers }}</td><td>{{ hand.fan + hand.flowers }}</td></template>
                </tr></tbody></table></div></details>
            <details v-if="selected.score.hands"><summary>逐副成绩及纸表累计</summary><div class="scroll"><table><thead><tr><th>副</th><th>东</th><th>南</th><th>西</th><th>北</th></tr></thead>
              <tbody><tr v-for="(hand, index) in selected.score.hands" :key="index"><td>{{ selected.score.handNumbers?.[index] }}</td>
                <td v-for="(value, seat) in hand" :key="seat">{{ value }}（{{ selected.score.cumulative?.[index]?.[seat] }}）</td></tr></tbody></table></div></details>
            <details v-if="selected.score.team_hands?.length"><summary>两队逐副成绩</summary><div class="scroll"><table><thead><tr><th>副</th><th>东西队</th><th>南北队</th></tr></thead>
              <tbody><tr v-for="(hand, index) in selected.score.team_hands" :key="index"><td>{{ index + 1 }}</td>
                <td v-for="(value, seat) in hand" :key="seat">{{ value }}</td></tr></tbody></table></div></details>
            <template v-if="selected.state === 'pending'"><label>审核原因（退回和替换必填）<input v-model="reason" maxlength="250" /></label>
              <div class="actions"><button type="button" :disabled="busy || (!!selected.official_revision && !reason.trim())" @click="review('approve')">{{ selected.official_revision ? '采纳并替换正式成绩' : '采纳为正式成绩' }}</button>
                <button type="button" class="quiet" :disabled="busy || !reason.trim()" @click="review('reject')">退回提交</button></div></template>
          </section>
          <section v-if="page === 'ranking' && !ranking" class="card stack"><h2>榜单</h2><p class="muted">本轮尚无榜单。</p></section>
          <section v-if="page === 'ranking' && ranking" class="card stack"><div class="section-title"><h2>榜单</h2><span v-if="historicalRanking">版本 v{{ historicalRanking.version }}{{ historicalRanking.invalidated ? ' · 已失效，只读存档' : ' · 已确认' }}</span>
              <span v-else-if="ranking.published && !ranking.published.invalidated">已确认 v{{ ranking.published.version }}</span>
              <span v-else>{{ ranking.published?.invalidated ? '旧榜已失效 · 待重确认' : '正式成绩预览 · 未锁榜' }}</span></div>
            <label v-if="ranking.versions.length">查看榜单版本<select :disabled="busy" :value="historicalRanking?.version ?? ''" @change="chooseRanking(($event.target as HTMLSelectElement).value)">
              <option value="">当前榜单 / 预览</option><option v-for="snapshot in ranking.versions" :key="snapshot.version" :value="snapshot.version">v{{ snapshot.version }}{{ snapshot.invalidated ? ' · 已失效' : '' }} · {{ snapshot.created_at }}（UTC）</option></select></label>
            <div class="actions"><button type="button" class="quiet" :aria-pressed="!displayCumulative" @click="displayCumulative = false">本轮</button>
              <button type="button" class="quiet" :aria-pressed="displayCumulative" @click="displayCumulative = true">累计</button>
              <a v-if="historicalRanking" :href="`${roundBase}/ranking.csv?version=${historicalRanking.version}`">下载所选版本 CSV</a>
              <a v-else-if="ranking.published && !ranking.published.invalidated" :href="`${roundBase}/ranking.csv`">下载榜单 CSV</a></div>
            <div class="scroll"><table><thead><tr><th>名次</th><th>{{ current.scoring.teams ? '队伍' : '选手' }}</th><th>{{ current.scoring.points_label }}</th><th>{{ current.scoring.score_label }}</th><th>场次</th></tr></thead>
              <tbody><tr v-for="player in currentRanking" :key="player.code"><td>{{ player.rank }}</td><td>{{ player.code }} {{ player.name }}</td>
                <td>{{ points(player.points_cents) }}</td><td>{{ points(player.adjusted_cents) }}</td><td>{{ player.games }}</td></tr></tbody></table></div>
          </section>
        </template>
      </div>
    </template>
  </main>
  <aside v-if="authenticated && notices.length" class="toasts" aria-label="交分提醒" aria-live="polite">
    <section v-for="notice in notices.slice(0, 5)" :key="notice.id" class="toast"><p>{{ noticeText(notice) }}</p>
      <div class="actions"><button type="button" :disabled="busy" @click="readNotice(notice)">打开审核</button>
        <button type="button" class="quiet" @click="notices = notices.filter(item => item.id !== notice.id)">隐藏</button></div></section>
  </aside>
</template>
