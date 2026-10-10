/** 同步互斥门：在第一次 await 之前锁定，避免双击同时创建两个会话。 */
export const createExclusiveActionGate = () => {
  let active = false
  return {
    acquire () {
      if (active) return false
      active = true
      return true
    },
    release () {
      active = false
    },
    isActive () {
      return active
    }
  }
}

/** 管理唯一活动流，并允许按会话或组件生命周期中止。 */
export const createAbortableStreamSlot = () => {
  let current = null
  let conversationId = null
  return {
    start (id) {
      if (current) current.abort()
      current = new AbortController()
      conversationId = id
      return current
    },
    abort (id = null) {
      if (current && (id === null || conversationId === id)) current.abort()
    },
    clear (controller) {
      if (current !== controller) return false
      current = null
      conversationId = null
      return true
    }
  }
}
