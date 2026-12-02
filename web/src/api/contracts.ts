import type { ImPerson, OrgStatus } from '../lib/imLink'
import type { QuoteFilterState } from '../lib/quoteFilter'
import type { BondRow, QaResult } from '../lib/types'
import type { Resp } from './fields'

export interface CommandReviewContext {
  owner_id:string; command_id:string; account_uid:string; workbench_id:string; peer_id:string
  account_epoch:number; content_hash:string; binding_version:number|null; context_id:string|null
  original_context_id:string|null; owner_control:number; dispatch_version:number
  group_control:number; group_policy:number; receiver_fence_id:string|null; receiver_fence_version:number
  member_control:number; retired:boolean; state:string
}
export interface UnknownCommand {
  cmd_id:string; peer_id:string; text:string; created_at:number; expected_result_hash:string; conflict:boolean
  account_uid:string; workbench_id:string; retired:boolean; status:string
  review_context:CommandReviewContext; reconcile_status:string|null
}
export interface SessionResetStatus {
  reset_id: string
  scope: { workbench_id: string; account_uid: string }
  binding_version: number
  account_epoch: number
  /** superseded:绑定或工作区已变化,本次清空作废,不会再投递或确认 */
  state: 'requested' | 'waiting_native' | 'local_applied' | 'complete' | 'blocked' | 'superseded'
  code?: string | null
  snapshot_hash?: string
  snapshot?: {
    account_epoch: number
    published_source_highwater: number
    snapshot_at: number
    unresolved_history: unknown[]
    peers: Record<string, {
      source_watermark: number
      receiver_fence_version: number
      receiver_fence_id: string
      min_control_version: number
    }>
  } | null
  created_at: number
  updated_at: number
}
/** 分析重试用尽后阻塞线程水位的那一批;from 不含、through 含。 */
export interface AnalysisDeadLetter {
  analysis_id: string; from_revision: number; through_revision: number; attempts: number; failure?: string | null
}
export type ThreadAnalysisState = 'IDLE' | 'RUNNING' | 'RETRY' | 'COMMITTED' | 'CANCELLED' | 'FAILED_REVIEW' | 'SKIPPED'
export interface NegotiationThread {
  thread_id: string; peer_uid: string; account_uid?: string; workbench_id?: string
  ingest_revision?: number; analyzed_revision?: number; analysis_pending?: boolean
  analysis_state?: ThreadAnalysisState; analysis_attempts?: number
  analysis_dead_letter?: AnalysisDeadLetter | null
}
export interface NegotiationSnapshot { engine: string; revision: number; threads: NegotiationThread[]; send_allowed: boolean }
export interface AnalysisSkipResult { thread_id: string; analysis_id: string; analyzed_revision: number; state: 'SKIPPED' }
export type QuarantineState = 'QUARANTINED' | 'WAITING_TARGET' | 'REPLAYED' | 'DISCARDED'
export interface QuarantinedInbound {
  quarantine_id: string; state: QuarantineState; reason: string; attempts: number
  peer_uid?: string | null; account_uid?: string | null; workbench_id?: string | null; target_event_id?: string | null
  text_preview?: string; preview_truncated?: boolean; envelope_hash?: string; created_at: number; updated_at: number
}
export interface QuarantineResolution { quarantine_id: string; state: 'REPLAYED' | 'DISCARDED' }
export interface FilterSpec extends QuoteFilterState { channel: string; broker: string; groups: string[] }

/** 批量操作的选择口径:枚举 或 谓词,二选一 */
export type Selection =
  | { windcodes: string[]; filter?: FilterSpec }
  | { rowIds: string[]; filter: FilterSpec }
  | { selectAll: true; groups?: string[]; filter: FilterSpec; except?: string[] }
export interface RfqPolicy {
  strict_match?:boolean
  pricing_basis?: 'absolute' | 'bp'
  valuation_snapshot?: {snapshot_id:string; valuation_date:string|null; yield_pct:string; provider:string; source?:'innodealing'|'reference'}
  valuation_warnings?: string[]
  code: string; name: string; our_side: 'BUY' | 'SELL'; volume_wan: string
  opening_yield_pct: string; limit_yield_pct: string; step_bp: string
}
export interface CounterpartyCapacity {
  active: number; limit: number; available: number
  unit: 'distinct_counterparties'; paused_counts: boolean
}
export interface RfqPreview {
  batch_id: string; version: number; status: string
  items: (RfqPolicy & { peer_id: string; text: string })[]
  commands_preview: {peer_id: string; text: string}[]
}
export interface RfqSubmission {
  batch_id: string
  commands: {command_id: string; cmd_id?: string; status: 'queued' | 'pending' | 'unknown' | 'sent' | 'failed' | 'cancelled' | 'expired'; reason?:string; peer_id: string; text: string; session_ids?: string[]}[]
}
export interface BulkResult { count?: number; scope?: string; [k: string]: unknown }
export type CollectorClaimState = 'claim_pending' | 'claimed' | 'conflict'
export interface CollectorAccount {
  account_uid: string; account_nick: string; updated_at?: number | null; stale?: boolean
  occupancy?: 'free' | 'self' | 'other'; occupied_by?: string | null
  claim_state?: CollectorClaimState; claim?: { state: 'occupied' | 'legacy' | 'free' }
  select_blocked?: 'claim_upgrade_required'
  capabilities?: string[]; contacts_path?: string; available?: boolean; state?: string
}
export interface CollectorWorkbench {
  workbench_id: string; name?: string; updated_at?: number | null; stale?: boolean; accounts: CollectorAccount[]
}
export interface CollectorSelection { context_id?: string; workbench_id: string; account_uid: string; version: number; claim_state?: CollectorClaimState }
export interface CollectorCatalog {
  workbenches: CollectorWorkbench[]; selected: CollectorSelection | null; note?: string; refresh_error?: string; contract?: string; offline_seconds?: number
  directory_pending?: boolean
}
export interface CollectorContacts extends OrgStatus {
  source: string; workbench_id: string; account_uid: string; contacts: import('../lib/imLink').ImPerson[]
  org: import('../lib/imLink').ImOrg; updated_at?: number | null; stale?: boolean; source_path?: string
  friends_updated_at?: number | null; refresh_requested?: boolean
}
export interface CollectorSelectionResult {
  binding: CollectorSelection & { owner_user_id: string; transport: string }; contacts: CollectorContacts
  connected: boolean; note?: string; reset?: boolean; send_ready?: boolean
  claim_state?: CollectorClaimState
}
export interface NativeHistoryMedia {
  sha256?: string; name: string; size: number; mime: string; state: 'ready' | 'pending' | 'unavailable'; download_ready: boolean
}
export interface NativeHistoryMessage {
  id: number; native_id: string; peer_id: string; direction: 'in' | 'out'; occurred_at: number
  text: string; type: 'text' | 'image' | 'file'; session_kind: 'private' | 'group'; media: NativeHistoryMedia[]; historical: true
}
export interface NativeHistoryPage {
  workbench_id: string; account_uid: string; binding_version: number; items: NativeHistoryMessage[]
  has_more: boolean; next_cursor: number | null; retention_days: number
}
export interface TransferFile {
  id: number; name: string; extension: string; kind: string; lane: string
  source_created_at: number; received_at: number | null; state: string
  upload_state: string | null; receive_state: string | null
}
export interface TransferFilePage {
  items: TransferFile[]; next_before: number | null; workbench_id: string; account_uid: string
  scope: 'retained_authenticated_files'
}
export interface MqConfig {
  client_cert_file?: string; client_key_file?: string; ca_file?: string
  reset?: boolean
  can_manage: boolean
  configured: boolean; applied: boolean; backend: 'file_gateway'; base_url: string; credentials_set: boolean
  account_uid: string | null; workbench_id: string | null; revision: string; note: string
}
export interface MqConfigInput {
  client_cert_file?: string; client_key_file?: string; ca_file?: string
  base_url: string; expected_revision?: string
}
export interface MqConnectionTest {
  passed: boolean; connected: boolean; saved: false; steps: {name: string; ok: boolean; detail: string}[]
}
export type UpgradeJobState = 'queued' | 'downloading' | 'verifying' | 'installing' | 'succeeded' | 'failed' | 'unknown' | 'empty'
export interface UpgradeJobDetail {
  phase: string; rollback: 'not_needed' | 'running' | 'restored' | 'failed' | 'unknown'
  health?: 'ready' | 'unverified' | 'failed'; previous_build?: string; code?: string
}
export interface UpgradeJob {
  id: string; state: UpgradeJobState; message: string; target_build?: string
  created_at: number; updated_at: number; detail?: UpgradeJobDetail
  can_recover?: boolean; recovery?: { attempts?: number; state?: string; code?: string; original_code?: string }
}
export interface UpgradeDiagnostics {
  job: Omit<UpgradeJob, 'message'> & {
    message?: string; code?: string; package_sha256?: string; result?: Record<string, unknown>
  }
  events: { id: number; job_id: string; at: number; phase: string; code: string;
    message: string; details: Record<string, unknown> }[]
}
export interface UpgradeSyncStatus {
  enabled: boolean; can_upgrade: boolean; current_build: string; retention_days: number
  job: UpgradeJob | null; hint?: string
  can_operate: boolean; can_read_diagnostics: boolean; config_error?: string
  blockers?: { code: string; job_id?: string; record?: string }[]
  retention?: { days: number; last_run?: number; removed?: number; blocked?: number; hint?: string }
  schedule?: { enabled: boolean; time: string; timezone: string; last_day: string; log_queue: string; code?: string }
  log_delivery?: { state: string; at?: number; code?: string }
}

export interface DifyFlowState {
  can_manage: boolean
  stage:'analysis'|'reply';available:boolean;base_url:string;app_key_set:boolean;configured:boolean;revision:string;dsl_version:string
}
export interface QaWorkflowState {
  can_manage: boolean
  available: boolean; enabled: boolean; configured: boolean; app_key_set: boolean
  base_url: string; tool_base_url: string; revision: string; tool_path: string; hint: string
}
export interface QaWorkflowInput {
  enabled: boolean; base_url: string; tool_base_url: string; app_key: string; expected_revision: string
}
export interface QaCandidate { code: string; name: string; current_day: boolean }
export interface QaWorkflowAnswer extends QaResult {
  workflow_enabled?: boolean; action?: string; candidates: QaCandidate[]
  requires_selection?: boolean; as_of?: string; notice?: string; session_id?: string
}
export interface QaSession { id: string; title: string; created_at: number; updated_at: number }
export interface QaStoredMessage {
  id: string; role: 'user' | 'ai'; text: string; state: 'pending' | 'complete' | 'failed'
  created_at: number; result?: QaWorkflowAnswer; request_id?: string
}
export interface QaSessionDetail { session: QaSession; messages: QaStoredMessage[] }
export interface QaRequestScope { session_id: string; request_id: string }

/** Innodealing 共享行情源状态(/api/im/quote)。 */
export interface QuoteSourceState {
  account?: string; revision?: string; password_set?: boolean; sid_set?: boolean; cookie_set?: boolean; device_id_set?: boolean
  configured?: boolean; reader_configured?: boolean
  can_manage: boolean
  collector_state?: string; collector_active?: boolean; note?: string; code?: string
  stats?: { quotes_received?:number; quotes_written?:number; trades_written?:number; decode_errors?:number; last_quote_at?:number|null }
  database?: {ok:boolean;note:string}|null
  reader?: {ok:boolean;note:string;last_poll_at:number|null}
}
export interface QuoteSourceProbe {ok:boolean;wss_open:boolean;note:string;database?:{ok:boolean;note:string};saved?:boolean}
export interface ImContactsPayload extends OrgStatus {
  workbench_id?: string; account_uid?: string; source?: string; name?: string; account_id?: string
  contacts?: ImPerson[]; friends_updated_at?: number | null; org?: unknown
  [key: string]: unknown
}
export interface ImLinkTest { passed: boolean; steps: { name: string; ok: boolean; detail: string }[] }
export interface QtSourceState {
  revision:string; mode:'fix'; shared:boolean; enabled:boolean; configured:boolean; mapped:boolean
  can_manage:boolean
  host:string; port:number; username:string; password_set:boolean; sender_comp_id:string; target_comp_id:string
  transport:'tls'|'tcp'; plaintext_confirmed:boolean; server_name:string; ca_file:string; client_cert_file:string; client_key_file:string
  heartbeat_seconds:number; connect_timeout_seconds:number; encoding:string; sending_timezone:string; timezone:string
  qt_account_ids:string[]; mapped_account_count:number; collector_active:boolean; collector_state:string; code:string; note:string
  fix_session_connected:boolean; stats:{quotes_received:number;quotes_written:number;duplicate_quotes:number;rejected_quotes:number;reconnects:number;last_error_code?:string|null}
}
export type QtSourceInput = Pick<QtSourceState,'host'|'port'|'username'|'sender_comp_id'|'target_comp_id'|'transport'|'plaintext_confirmed'|'server_name'|'ca_file'|'client_cert_file'|'client_key_file'|'heartbeat_seconds'|'connect_timeout_seconds'|'encoding'|'sending_timezone'|'timezone'|'qt_account_ids'> & {password:string;expected_revision:string}
export type BondsResp = Resp<BondRow[]> & { total: number; hasMore: boolean; nextBefore: number; nextUni?: number | string; source?: string; emptyReason?: string | null; qtColumns?: import('../lib/types').QtColumn[]; privateCombined?: boolean; quoteConfigRevision?: string; sourceNotice?: string; qtStatus?: {configured:boolean; state?:string; mapped?:boolean} }
