/** 为异步会话请求签发只允许最后一次提交的令牌。 */
export const createConversationRequestGate = () => {
  let sequence = 0
  return {
    begin (conversationId) {
      sequence += 1
      return { conversationId, sequence }
    },
    invalidate () {
      sequence += 1
    },
    isCurrent (token, currentConversationId) {
      return Boolean(
        token &&
        token.sequence === sequence &&
        token.conversationId === currentConversationId
      )
    }
  }
}

/** 只更新仍附着在当前消息列表中的流式占位消息。 */
export const patchStreamMessage = (messages, streamId, patch) => {
  const target = messages.find(message => message.streamId === streamId)
  if (!target) return false
  Object.assign(target, patch)
  return true
}

/** 将仍存在的流式占位消息收敛为可见失败态。 */
export const failStreamMessage = (messages, streamId, error) => {
  const content = String(error || '发送消息失败')
  return patchStreamMessage(messages, streamId, {
    content,
    failed: true
  })
}
