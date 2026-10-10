import test from 'node:test'
import assert from 'node:assert/strict'

import { loadAuthenticatedUser } from '../src/utils/authStorage.js'


const memoryStorage = (initial = {}) => {
  const values = new Map(Object.entries(initial))
  return {
    getItem: key => values.get(key) ?? null,
    removeItem: key => values.delete(key),
    has: key => values.has(key),
  }
}

test('valid authenticated user is returned intact', () => {
  const user = { id: 7, username: 'alice', role: '用户' }
  const storage = memoryStorage({ 'system-user': JSON.stringify(user) })

  assert.deepEqual(loadAuthenticatedUser(storage), user)
  assert.equal(storage.has('system-user'), true)
})

test('malformed authenticated user is cleared without throwing', () => {
  const storage = memoryStorage({ 'system-user': '{broken', token: 'legacy' })

  assert.deepEqual(loadAuthenticatedUser(storage), {})
  assert.equal(storage.has('system-user'), false)
  assert.equal(storage.has('token'), false)
})

test('structurally invalid authenticated user is cleared', () => {
  const storage = memoryStorage({
    'system-user': JSON.stringify({ id: 7, username: 'alice', role: 'root' }),
  })

  assert.deepEqual(loadAuthenticatedUser(storage), {})
  assert.equal(storage.has('system-user'), false)
})
