/** 仅把未参与输入法组合、且未带修饰键的 Enter 解释为发送。 */
export const shouldSendMessageOnEnter = (event) => (
  event?.key === 'Enter' &&
  event.isComposing !== true &&
  event.keyCode !== 229 &&
  !event.ctrlKey &&
  !event.metaKey &&
  !event.altKey &&
  !event.shiftKey
)
