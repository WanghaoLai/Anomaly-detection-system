import assert from 'node:assert/strict'
import test from 'node:test'

import { ALLOWED_ATTR, ALLOWED_TAGS } from '../src/utils/markdown.js'

test('chat markdown cannot load remote images', () => {
  assert.equal(ALLOWED_TAGS.includes('img'), false)
  assert.equal(ALLOWED_ATTR.includes('src'), false)
  assert.equal(ALLOWED_TAGS.includes('a'), true)
  assert.equal(ALLOWED_ATTR.includes('href'), true)
})
