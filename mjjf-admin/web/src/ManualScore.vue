<script setup lang="ts">
import { ref } from 'vue'

const props = defineProps<{
  table: number; officialRevision: number; mode: 'sichuan' | 'doubles' | 'mcr'; busy: boolean; handLimit: number;
  roster: {code: string; name: string}[];
  score: {hands?: number[][]; handNumbers?: number[]; paperTotals?: number[]; penalties_cents?: (number | null)[][];
    team_hands?: number[][]; players: {raw_score: number; penalty_cents: number; points_penalty_cents?: number; forfeit?: boolean}[]} | null;
}>()
const emit = defineEmits<{submit: [payload: Record<string, unknown>]; cancel: []}>()

const seats = ['东', '南', '西', '北']
const sides = ['东西队', '南北队']
const score = props.score
const startingHands = props.mode === 'doubles' ? score?.team_hands : score?.hands
const columns = props.mode === 'doubles' ? 2 : 4
const blankHand = () => Array.from({length: columns}, () => '')
const handRows = ref(startingHands?.length ? startingHands.map(row => row.map(String)) : [blankHand()])
const handNumbers = ref(score?.handNumbers ? [...score.handNumbers] : [1])
const paperTotals = ref(seats.map((_seat, index) => String(score?.paperTotals?.[index] ?? '')))
const penalties = ref(Array.from({length: 3}, (_unused, index) => seats.map((_seat, seatIndex) => {
  const value = score?.penalties_cents?.[index]?.[seatIndex]
  return value == null ? '' : String(value / 100)
})))
const totals = ref(seats.map((_seat, index) => String(score?.players[index]?.raw_score ?? '')))
const mcrPenalties = ref(seats.map((_seat, index) => String((score?.players[index]?.penalty_cents ?? 0) / 100)))
const scorePenalties = ref(sides.map((_side, index) => String((score?.players[index]?.penalty_cents ?? 0) / 100)))
const pointPenalties = ref(sides.map((_side, index) => String((score?.players[index]?.points_penalty_cents ?? 0) / 100)))
const manualReason = ref('')
const confirmed = ref(false)
const error = ref('')

function addHand() {
  handRows.value.push(blankHand())
  handNumbers.value.push(Math.min(props.handLimit, (Number(handNumbers.value.at(-1)) || handNumbers.value.length) + 1))
}

function integers(row: string[]) {
  if (!row.every(value => /^[-+]?\d+$/.test(String(value).trim()) && Number.isSafeInteger(Number(value)))) {
    throw new Error('请填写完整的整数成绩。')
  }
  return row.map(Number)
}

function send() {
  error.value = ''
  if (!confirmed.value || !manualReason.value) return
  try {
    const common = {confirmed: true, penaltiesReviewed: true, accept_correction: true, manual_reason: manualReason.value}
    if (props.mode === 'mcr') {
      emit('submit', {...common, totals: integers(totals.value), penalties: integers(mcrPenalties.value)})
    } else if (props.mode === 'doubles') {
      emit('submit', {...common, team_hands: handRows.value.map(integers), score_penalties: scorePenalties.value,
        point_penalties: pointPenalties.value})
    } else {
      const hands = handRows.value.map(integers)
      const cumulative = hands.map((_row, index) => seats.map((_seat, seatIndex) =>
        hands.slice(0, index + 1).reduce((sum, hand) => sum + hand[seatIndex], 0)))
      emit('submit', {...common, hands, handNumbers: handNumbers.value.map(Number), cumulative,
        paperTotals: integers(paperTotals.value), penalties: penalties.value.map(row => row.map(value => value === '' ? null : value))})
    }
  } catch (failure) { error.value = failure instanceof Error ? failure.message : '无法读取成绩。' }
}
</script>

<template>
  <form class="stack" aria-label="后台补录成绩" @submit.prevent="send">
    <h3>第 {{ table }} 桌 · {{ officialRevision ? `以正式 v${officialRevision} 为底稿更正` : '补录成绩' }}</h3>
    <p class="muted">{{ roster.map((player, index) => `${seats[index]}：${player.code} ${player.name}`).join(' / ') }}</p>
    <p v-if="score?.players.some(player => player.forfeit)" class="message">当前正式成绩含判负。采纳此正常成绩会取代原判负；若要调整判负，请退出此表并使用判负入口。</p>
    <p v-if="error" class="message error" role="alert">{{ error }}</p>
    <fieldset v-if="mode === 'mcr'"><legend>原始比赛分和裁判扣分</legend>
      <div class="actions" v-for="(seat, index) in seats" :key="seat">
        <label>原始比赛分 {{ seat }}<input v-model="totals[index]" inputmode="numeric" required /></label>
        <label>裁判扣分 {{ seat }}<input v-model="mcrPenalties[index]" inputmode="numeric" required /></label>
      </div>
    </fieldset>
    <template v-else>
      <fieldset><legend>逐副副分</legend>
        <div v-for="(row, index) in handRows" :key="index" class="actions">
          <label v-if="mode === 'sichuan'">第 {{ index + 1 }} 行副号<input v-model.number="handNumbers[index]" type="number" min="1" :max="handLimit" required /></label>
          <label v-for="(seat, column) in mode === 'doubles' ? sides : seats" :key="seat">第 {{ index + 1 }} 行 {{ seat }}<input v-model="row[column]" inputmode="numeric" required /></label>
          <button v-if="index === handRows.length - 1 && index > 0" type="button" class="quiet" @click="handRows.pop(); handNumbers.pop()">删末行</button>
        </div>
        <button type="button" class="quiet" :disabled="handRows.length >= handLimit" @click="addHand">增加一副</button>
      </fieldset>
      <fieldset v-if="mode === 'sichuan'"><legend>纸表总副分及判罚（无扣罚留空）</legend>
        <div v-for="(seat, index) in seats" :key="seat" class="actions">
          <label>纸表总副分 {{ seat }}<input v-model="paperTotals[index]" inputmode="numeric" required /></label>
          <label v-for="(row, penaltyIndex) in penalties" :key="penaltyIndex">扣罚 {{ penaltyIndex + 1 }} {{ seat }}<input v-model="row[index]" inputmode="decimal" /></label>
        </div>
      </fieldset>
      <fieldset v-else><legend>两队扣罚（没有填 0）</legend>
        <div v-for="(side, index) in sides" :key="side" class="actions">
          <label>副分扣罚 {{ side }}<input v-model="scorePenalties[index]" inputmode="decimal" required /></label>
          <label>盘分扣罚 {{ side }}<input v-model="pointPenalties[index]" inputmode="decimal" required /></label>
        </div>
      </fieldset>
    </template>
    <label>补录或更正原因<input v-model.trim="manualReason" maxlength="250" required /></label>
    <label class="inline"><input v-model="confirmed" type="checkbox" required /> 已核对桌号、座位、成绩和裁判扣罚</label>
    <div class="actions"><button :disabled="busy">提交补录待审核</button>
      <button type="button" class="quiet" :disabled="busy" @click="emit('cancel')">取消补录</button></div>
  </form>
</template>
