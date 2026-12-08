import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

import { APP_VERSION } from '../src/utils/version.js'

test('frontend and backend publish the same application version', async () => {
  const frontendPackage = JSON.parse(await readFile(
    new URL('../package.json', import.meta.url),
    'utf8'
  ))
  const backendProject = await readFile(
    new URL('../../pyproject.toml', import.meta.url),
    'utf8'
  )

  assert.equal(APP_VERSION, 'V1.0')
  assert.equal(frontendPackage.version, '1.0.0')
  assert.match(backendProject, /^version = "1\.0\.0"$/m)
})
