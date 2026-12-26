import { useRef, useState } from 'react'
import { parseParameter, readDeclaration } from '../parameters/api'
import { archiveSha256, json, RequestError, writeError } from './api'
import type { SessionAttempt, SessionEvent, SessionReview } from './api'
import type { Message, SourceContext } from './conversation'
import { activeProvider } from './providerAccess'
import { useResource } from './useResource'

interface Plan {
  session_id: string
  question_id: string
  message_id: number
  summary: string
  input_revision: number
  base_preview_id: string
  base_input_revision: number
  source_commit_id: string
  change: {
    parameter_id: 'thickness_mm' | 'hole_diameter_mm' | 'side_mm'
    operation: 'set' | 'increase' | 'decrease'
    unit: 'mm'
    current_value: number
    operand: number
    target_value: number
  }
}

interface Proposal { proposal_id: string; can_confirm: boolean; plan: Plan }
type DialogueAttempt = SessionAttempt & {
  parameter_proposal?: Proposal
  source_dialogue?: { confirmation_of?: string; proposal_id?: string }
}
type ProposalEvent = SessionEvent & { payload: { proposal_id?: string } }

// Require the original Send, its exact question and the server's typed plan.
// A legacy progress message or an unrelated edit can never supply a button.
export function proposalForMessage(session: SessionReview | undefined, message: Message,
  question: DialogueAttempt | undefined, events: ProposalEvent[]) {
  const proposal = question?.parameter_proposal
  const plan = proposal?.plan
  const dispatch = message.source_dispatch
  const target = message.source_context
  if (!session || !question || !proposal || !plan?.change || !target ||
      !/^[0-9a-f]{64}$/.test(proposal.proposal_id) || plan.session_id !== session.id ||
      question.session_id !== session.id || message.session_id !== session.id || message.id !== plan.message_id ||
      message.attachments.length || message.files?.length || dispatch?.status !== 'accepted' ||
      dispatch.decision !== 'provider_parameter' || dispatch.attempt_id !== plan.question_id ||
      dispatch.source_commit_id !== plan.source_commit_id || dispatch.base_preview_id !== plan.base_preview_id ||
      target.base_preview_id !== plan.base_preview_id || target.source_commit_id !== plan.source_commit_id ||
      !Number.isSafeInteger(plan.input_revision) || target.expected_input_revision + 1 !== plan.input_revision ||
      question.id !== plan.question_id || question.base_preview_id !== plan.base_preview_id ||
      question.input_revision !== plan.input_revision || question.state !== 'awaiting_input' || question.worker_job ||
      question.source_dialogue?.message_id !== message.id ||
      question.source_dialogue.clarification?.need !== 'source_washer_parameter') return
  const base = session.previews.find(p => p.id === plan.base_preview_id)
  const change = plan.change
  if (!base || base.session_id !== session.id || base.input_revision !== plan.base_input_revision ||
      !base.source_commit_id || base.source_commit_id !== plan.source_commit_id ||
      base.binding_status !== 'bound' || base.cad_identity?.part_id !== 'square-washer' ||
      change.unit !== 'mm' || !['thickness_mm', 'hole_diameter_mm', 'side_mm'].includes(change.parameter_id) ||
      (change.parameter_id === 'side_mm' && (base.parameters?.units !== 'mm' ||
        base.parameters.side_mm !== change.current_value)) ||
      !['set', 'increase', 'decrease'].includes(change.operation) ||
      ![change.current_value, change.operand, change.target_value].every(value => Number.isFinite(value) && value > 0)) return
  const summary = events.find(e => e.kind === 'progress' && e.attempt_id === plan.question_id &&
    e.session_id === session.id && e.payload.input_revision === plan.input_revision &&
    e.payload.stage === 'scripted_reply' && e.payload.proposal_id === proposal.proposal_id)?.payload.message
  if (!summary || summary !== plan.summary) return

  const build = Object.values(session.attempts).find((attempt: DialogueAttempt) =>
    attempt.source_dialogue?.confirmation_of === plan.question_id &&
    attempt.source_dialogue.proposal_id === proposal.proposal_id && attempt.source_dialogue.message_id === message.id &&
    attempt.session_id === session.id && attempt.input_revision === plan.input_revision + 1 &&
    attempt.base_preview_id === base.id && attempt.worker_job &&
    attempt.parameter_edit?.parameter_id === change.parameter_id && attempt.parameter_edit.value === change.target_value)
  const current = session.status.state === 'idle' && !session.status.worker_job &&
    session.status.current_attempt_id === plan.question_id && session.status.input_revision === plan.input_revision
  return { proposal, summary, build, current }
}

interface Receipt {
  status: string; session_id: string; proposal_id: string; question_id: string; submission_id: string
  attempt_id: string; input_revision: number; base_preview_id: string; source_commit_id: string
}

async function confirm(proposal: Proposal, submission: string, access: NonNullable<ReturnType<typeof activeProvider>>) {
  const { proposal_id, plan } = proposal
  const { session_id, question_id, input_revision, base_preview_id, source_commit_id } = plan
  const path = '/v1/sessions/' + encodeURIComponent(session_id) + '/attempts/' + encodeURIComponent(question_id)
  const receipt = await json<Receipt>(path + '/confirm-parameter', AbortSignal.timeout(10_000), {
    proposal_id, submission_id: submission, expected_input_revision: input_revision, base_preview_id, source_commit_id,
  }, { 'x-workbench-access': access.token, 'x-provider-version': access.version })
  if (receipt.status !== 'accepted' || receipt.session_id !== session_id || receipt.proposal_id !== proposal_id ||
      receipt.question_id !== question_id || receipt.submission_id !== submission ||
      !receipt.attempt_id || receipt.attempt_id === question_id || receipt.input_revision !== input_revision + 1 ||
      receipt.base_preview_id !== base_preview_id || receipt.source_commit_id !== source_commit_id) {
    throw new Error('未收到匹配的建议确认回执')
  }
}

function revealAction(button: HTMLButtonElement | null) {
  button?.scrollIntoView({ block: 'nearest' })
}

export function ParameterProposal({ bound, previewId, context, projectId, blocked, refresh }: {
  bound: NonNullable<ReturnType<typeof proposalForMessage>>
  previewId?: string; context: () => SourceContext | undefined; projectId?: string
  blocked: boolean; refresh: () => void
}) {
  const { proposal, summary, build, current } = bound
  const { plan } = proposal
  const submission = useRef<string | undefined>(undefined)
  const inFlight = useRef(false)
  const [state, setState] = useState<'ready' | 'sending' | 'accepted' | 'expired'>('ready')
  const [error, setError] = useState('')
  const pending = current && !build && proposal.can_confirm === true && state !== 'expired'
  // Verify exactly what the user sees, even when the event and attempt were
  // fetched separately. No numeric value travels back in a confirmation.
  const bytes = pending ? JSON.stringify(plan) : undefined
  const digest = useResource(bytes, async signal => {
    // Legacy washers have a measured side too. Only a declaration from this
    // exact source version can turn that measurement into an editable field.
    if (plan.change.parameter_id === 'side_mm') {
      const declaration = await readDeclaration(plan.base_preview_id, signal)
      const side = declaration.parameters.find(field => field.id === 'side_mm')
      if (declaration.profile !== 'cad-source-parameters/v1' || !side || side.unit !== 'mm' ||
          side.value !== plan.change.current_value ||
          'error' in parseParameter(String(plan.change.target_value), side)) {
        throw new Error('原版未声明可用的边长修改。')
      }
    }
    return archiveSha256(new TextEncoder().encode(bytes).buffer)
  })
  const verified = pending && digest.data === proposal.proposal_id
  const select = '请先打开修订 ' + plan.base_input_revision + ' 的原版预览。'

  // An unfinished draft still displays the previous archive. Check the same
  // source as Send, both when offering the action and when it is clicked.
  function selected() {
    const target = context()
    return previewId === plan.base_preview_id && target?.base_preview_id === plan.base_preview_id &&
      target.source_commit_id === plan.source_commit_id && target.clarification_of === plan.question_id &&
      target.expected_input_revision === plan.input_revision
  }

  async function apply() {
    if (!verified || blocked || inFlight.current || state !== 'ready') return
    const access = activeProvider()
    if (!access) return setError('请先解锁原模型设置，再确认这条建议。')
    if (!selected()) return setError(select)
    inFlight.current = true
    setState('sending')
    setError('')
    try {
      // An explicit retry uses this click's UUID. Refresh only reads the result.
      submission.current ??= crypto.randomUUID()
      await confirm(proposal, submission.current, access)
      setState('accepted')
    } catch (e) {
      if (e instanceof RequestError && ['provider_changed', 'proposal_consumed', 'proposal_stale',
        'revision_conflict', 'invalid_reference'].includes(e.code)) {
        setState('expired')
        setError(e.message)
      } else {
        setState('ready')
        setError(e instanceof RequestError && e.status && e.status < 500
          ? await writeError(e, projectId) : '未收到确认回执，请核对任务后重试。')
      }
    } finally {
      inFlight.current = false
      refresh()
    }
  }

  return <>
    <div className="conversation-reply">{summary}</div>
    {pending && (digest.error || (digest.data && !verified)) &&
      <small className="error-text" role="alert">无法核对这条建议，请刷新后再试。</small>}
    {verified && state === 'accepted' && <div className="conversation-reply">已确认，正在读取任务状态。</div>}
    {verified && state !== 'accepted' && (selected()
      ? <button type="button" className="sample-section-button" ref={revealAction}
          disabled={blocked || state === 'sending'} onClick={apply}>
          {state === 'sending' ? '正在确认…' : '确认并生成候选'}
        </button>
      : <div className="conversation-reply">{select}</div>)}
    {!build && current && !error && !pending && <div className="conversation-reply">建议已失效，请重新发送要求。</div>}
    {!build && current && error && <small className="error-text" role="alert">{error}</small>}
  </>
}
