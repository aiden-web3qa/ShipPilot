<script setup lang="ts">
import {can} from './identity'
import { computed, ref } from 'vue'
import { bytes, commands, materialLabels, save, scenes, type Action, type Appeal, type Material, type Profile, type Scenario } from './appeal'
import { moment, supervisors, type Actor } from './shift'

const props = defineProps<{ record: Appeal, actor: Actor, busy: boolean, profile: Profile }>()
const emit = defineEmits<{ act: [key: Action, scenario?: Scenario], download: [file: Material], edit: [] }>()
const mine = computed(() => props.record.requester === props.actor)
const authorized = computed(() => ['APPROVED', 'SUBMITTED'].includes(props.record.status) && mine.value)
const scenario = ref<Scenario>('NORMAL')
const confirm = ref('')
const checked = ref(false)
function ack() {
  const receipt = props.record.receipt
  if (!receipt || receipt.fingerprint !== props.record.receiver_fingerprint || !receipt.signature) return
  save(new Blob([JSON.stringify(receipt, null, 2)], { type: 'application/json' }), 'receipt-' + receipt.id + '.json')
}
</script>

<template>
  <article class="delivery">
    <div>
      <h2>{{ profile.label }}</h2>
      <p v-if="profile.allowed">规则 {{ profile.version }} · {{ profile.mode === 'ZIP' ? '签名材料包' : '逐张提交 PNG' }}</p>
      <p v-else class="bad">{{ profile.reason }}</p>
      <p v-if="record.previous">上次撤回确认号 <code data-testid="appeal-previous">{{ record.previous }}</code></p>
      <div class="roles">
        <div>申请人<strong>{{ record.requester ? supervisors[record.requester]||record.requester : '待申请' }}</strong></div>
        <div>批准人<strong>{{ record.approver ? supervisors[record.approver]||record.approver : '待批准' }}</strong></div>
      </div>
      <p v-if="record.expires_at">批准有效期至 {{ moment(record.expires_at) }}</p>
      <div class="step" v-if="record.status === 'PREVIEW'">
        <p v-if="!record.deliver.length">请核对上方缺口，当前版本只能内部预览。</p>
        <div class="buttons">
          <button class="solid" v-if="can('appeal')" data-testid="appeal-request" :disabled="busy || !profile.allowed || !!record.issues.length || !record.deliver.length"
            @click="emit('act', 'REQUEST')">申请复核</button>
          <button :disabled="busy" @click="emit('edit')">返回预览</button>
        </div>
      </div>
      <div class="step" v-else-if="record.status === 'PENDING'">
        <p v-if="mine">请另一位主管登录，独立核对关键帧、遮罩和提交清单。</p>
        <template v-else>
          <button @click="emit('edit')" :disabled="busy">查看证据首页</button>
          <label class="check"><input type="checkbox" data-testid="appeal-reviewed" v-model="checked" :disabled="busy">已核对本版画面、遮罩、平台与清单</label>
        </template>
        <div class="buttons">
          <button v-if="can('approve')" data-testid="appeal-approve" class="solid" :disabled="busy || mine || !checked" @click="emit('act', 'APPROVE')">批准本版</button>
          <button v-if="can('approve')" data-testid="appeal-reject" :disabled="busy || mine" @click="emit('act', 'REJECT')">退回修改</button>
        </div>
      </div>
      <div class="step" v-else-if="record.status === 'APPROVED'">
        <p v-if="!mine">只有申请人可领取文件并模拟提交，请联系 {{ supervisors[record.requester!]||record.requester }}。</p>
        <template v-else>
          <label>模拟结果
            <select :disabled="busy" data-testid="appeal-scenario" v-model="scenario">
              <option v-for="(label, key) in scenes" :key="key" :value="key">{{ label }}</option>
            </select>
          </label>
          <p>下载文件不会生成回执。本次提交只发送至本机模拟接收端。</p>
        </template>
        <button class="solid" v-if="can('appeal')" data-testid="appeal-submit" :disabled="busy || !mine"
          @click="emit('act', 'SUBMIT', scenario)">模拟提交</button>
      </div>
      <div v-else-if="record.status === 'UNCERTAIN'" class="step">
        <p class="bad">接收方可能已收件，请由申请人查回原回执，避免重复提交。</p>
        <button class="solid" v-if="can('appeal')" data-testid="appeal-reconcile" :disabled="busy || !mine" @click="emit('act', 'RECONCILE')">核对回执</button>
      </div>
      <div v-else-if="record.status === 'CORRECTION'" class="step">
        <p class="bad">已停用原授权。通知模拟接收方撤回旧版后，须重新生成并审批补正材料。</p>
        <button v-if="can('appeal')" data-testid="appeal-correct" class="solid" :disabled="busy" @click="emit('act', 'CORRECT')">确认撤回并补正</button>
      </div>
      <div v-else-if="!record.preview" class="step">
        <button :disabled="busy" @click="emit('edit')">去生成申诉材料</button>
      </div>
      <div v-if="record.receipt" class="ack" data-testid="appeal-ack">
        <h3>{{ record.status === 'CORRECTION' ? '原签收记录' : '模拟签收回执' }}</h3>
        <code>{{ record.receipt.id }}</code>
        <p>{{ moment(record.receipt.received_at) }} · {{ record.receipt.recipient }} · {{ record.receipt.items.length }} 件</p>
        <p>本机签收仅表示收件，不代表裁决结果。</p>
        <button data-testid="appeal-receipt" :disabled="busy || record.receipt.fingerprint !== record.receiver_fingerprint" @click="ack">保存回执</button>
      </div>
      <div v-if="can('appeal')&&['PENDING', 'APPROVED', 'SUBMITTED'].includes(record.status)" class="revoke">
        <button v-if="!confirm" :disabled="busy" data-testid="appeal-revoke" @click="confirm = 'REVOKE'">{{ commands.REVOKE }}</button>
        <div v-else class="warning" @keydown.esc="confirm = ''">
          确认撤销当前授权？旧下载凭证将失效，已下载文件无法远程收回。{{ record.receipt ? '已签收的材料还需补正。' : '' }}
          <div class="buttons">
            <button data-testid="appeal-keep" :disabled="busy" @click="confirm = ''">取消</button>
            <button data-testid="appeal-confirm" class="bad" :disabled="busy" @click="emit('act', 'REVOKE')">确认撤销</button>
          </div>
        </div>
      </div>
    </div>
    <div class="files">
      <h3>{{ record.preview ? '提交清单' : '材料记录' }} · {{ record.deliver.length }} 件</h3>
      <p v-if="!record.deliver.length">尚无可提交的材料。</p>
      <div class="file" v-for="(item, i) in record.deliver" :key="item.name">
        <div class="buttons">
          <strong>{{ item.name }}</strong> <span>{{ bytes(item.bytes) }}</span>
          <button :data-testid="'appeal-download-' + i" :disabled="busy || !authorized" @click="$emit('download', item)">授权下载</button>
        </div>
        <code>{{ item.sha256 }}</code>
      </div>
      <details v-if="record.files.length" data-testid="appeal-manifest">
        <summary>脱敏派生件与 SHA-256 · {{ record.files.length }} 项</summary>
        <p v-if="record.platform === 'IMAGES'">逐图提交只传上方清单中的图片。其他派生件仅供内部查看。</p>
        <div v-for="item in record.files" :key="item.name" class="file">
          {{ materialLabels[item.name] || item.name }} · {{ item.name }} · {{ bytes(item.bytes) }}
          <code>{{ item.sha256 }}</code>
        </div>
      </details>
      <details>
        <summary>验签公钥指纹</summary>
        <p>请分别保存下列指纹，以便离线核验。</p>
        材料包 <code data-testid="appeal-sender">{{ record.fingerprint }}</code>
        回执 <code data-testid="appeal-receiver">{{ record.receiver_fingerprint }}</code>
      </details>
    </div>
  </article>
</template>

<style scoped>
.delivery{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr);gap:24px}
.roles{display:grid;grid-template-columns:1fr 1fr;gap:10px;background:#eff5f4;padding:12px 18px;color:var(--sub);font-size:14px;border-radius:8px;margin-top:16px}
.roles strong{display:block;color:#203746;font-size:16px}
.step,.step>.buttons,.step>button,.check,.ack,.ack button{margin-top:12px}
.step label.check{align-items:flex-start}
.step input{flex-shrink:0}
.ack{padding:15px;background:#eff5f4;border-radius:8px}
.revoke{margin-top:16px}
.files{border-left:1px solid var(--edge);padding-left:24px}
.file{padding:12px 0;font-size:14px}
.file .buttons>strong{flex:1 0 100%}
.file .buttons>span{flex:1}
code{display:block;font-size:13px;color:#435963;margin-top:6px}
summary{font-weight:600}
@media(max-width:780px){.delivery{grid-template-columns:minmax(0,1fr)}.files{padding:16px 0 0;border-left:none;border-top:1px solid var(--edge)}}
</style>
