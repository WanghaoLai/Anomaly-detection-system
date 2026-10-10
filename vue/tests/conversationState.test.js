import assert from 'node:assert/strict'
import test from 'node:test'

import {
  createConversationRequestGate,
  failStreamMessage,
  patchStreamMessage
} from '../src/utils/conversationState.js'

test('late conversation response cannot overwrite the latest selection', () => {
  const gate = createConversationRequestGate()
  const first = gate.begin(1)
  const second = gate.begin(2)

  assert.equal(gate.isCurrent(first, 2), false)
  assert.equal(gate.isCurrent(second, 2), true)
})

test('switching conversation invalidates an older history request', () => {
  const gate = createConversationRequestGate()
  const historyRequest = gate.begin(1)
  gate.invalidate()

  assert.equal(gate.isCurrent(historyRequest, 1), false)
})

test('stream patches only its attached placeholder message', () => {
  const original = [{ role: 'assistant', streamId: 'stream-1', content: '' }]
  const replacement = [{ role: 'assistant', content: 'another conversation' }]

  assert.equal(patchStreamMessage(original, 'stream-1', { content: 'partial' }), true)
  assert.equal(original[0].content, 'partial')
  assert.equal(patchStreamMessage(replacement, 'stream-1', { content: 'leak' }), false)
  assert.equal(replacement[0].content, 'another conversation')
})

test('failed stream replaces its placeholder with a visible error', () => {
  const messages = [{ role: 'assistant', streamId: 'stream-1', content: '' }]

  assert.equal(failStreamMessage(messages, 'stream-1', '模型服务不可用'), true)
  assert.equal(messages[0].content, '模型服务不可用')
  assert.equal(messages[0].failed, true)
  assert.equal(failStreamMessage(messages, 'another-stream', '不能污染'), false)
  assert.equal(messages[0].content, '模型服务不可用')
})
