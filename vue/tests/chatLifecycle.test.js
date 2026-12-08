import test from 'node:test'
import assert from 'node:assert/strict'

import {
  createAbortableStreamSlot,
  createExclusiveActionGate
} from '../src/utils/chatLifecycle.js'

test('exclusive send gate locks before asynchronous conversation creation', () => {
  const gate = createExclusiveActionGate()
  assert.equal(gate.acquire(), true)
  assert.equal(gate.acquire(), false)
  assert.equal(gate.isActive(), true)
  gate.release()
  assert.equal(gate.acquire(), true)
})

test('stream slot aborts only the selected active conversation', () => {
  const slot = createAbortableStreamSlot()
  const first = slot.start(1)
  slot.abort(2)
  assert.equal(first.signal.aborted, false)
  slot.abort(1)
  assert.equal(first.signal.aborted, true)
  assert.equal(slot.clear(first), true)
})

test('starting a replacement stream aborts the previous controller', () => {
  const slot = createAbortableStreamSlot()
  const first = slot.start(1)
  const second = slot.start(2)
  assert.equal(first.signal.aborted, true)
  assert.equal(second.signal.aborted, false)
  assert.equal(slot.clear(first), false)
  assert.equal(slot.clear(second), true)
})
