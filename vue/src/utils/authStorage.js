const EMPTY_USER = Object.freeze({})

export const loadAuthenticatedUser = (storage = globalThis.localStorage) => {
  const raw = storage?.getItem('system-user')
  if (!raw) return EMPTY_USER
  try {
    const user = JSON.parse(raw)
    const valid = (
      user
      && typeof user === 'object'
      && Number.isInteger(user.id)
      && user.id > 0
      && typeof user.username === 'string'
      && user.username.length > 0
      && ['管理员', '用户'].includes(user.role)
    )
    if (valid) return user
  } catch {
    // 下方统一清理损坏或旧版本不兼容的数据。
  }
  storage?.removeItem('system-user')
  storage?.removeItem('token')
  return EMPTY_USER
}
