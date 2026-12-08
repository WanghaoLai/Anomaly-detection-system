import assert from 'node:assert/strict'
import test from 'node:test'

import { shouldSendMessageOnEnter } from '../src/utils/chatKeyboard.js'

const keyboardEvent = (overrides = {}) => ({
  key: 'Enter',
  keyCode: 13,
  isComposing: false,
  ctrlKey: false,
  metaKey: false,
  altKey: false,
  shiftKey: false,
  ...overrides
})

test('plain Enter sends a message', () => {
  assert.equal(shouldSendMessageOnEnter(keyboardEvent()), true)
})

test('IME composition Enter never sends a partial message', () => {
  assert.equal(
    shouldSendMessageOnEnter(keyboardEvent({ isComposing: true })),
    false
  )
  // Safari 等浏览器在部分 composition 边界只保留 keyCode 229。
  assert.equal(
    shouldSendMessageOnEnter(keyboardEvent({ keyCode: 229 })),
    false
  )
})

test('modified Enter remains available for a newline', () => {
  for (const modifier of ['ctrlKey', 'metaKey', 'altKey', 'shiftKey']) {
    assert.equal(
      shouldSendMessageOnEnter(keyboardEvent({ [modifier]: true })),
      false,
      modifier
    )
  }
})

test('other keys never send', () => {
  assert.equal(shouldSendMessageOnEnter(keyboardEvent({ key: 'a' })), false)
})
