const start = document.querySelector('#start-camera')
const stop = document.querySelector('#stop-camera')
const preview = document.querySelector('#preview')
const status = document.querySelector('#camera-status')
const available = window.isSecureContext && typeof navigator.mediaDevices?.getUserMedia === 'function'
let stream
let attempt = 0

function closeCamera(message = '') {
  attempt += 1
  if (stream) for (const track of stream.getTracks()) track.stop()
  stream = undefined
  preview.srcObject = null
  preview.hidden = true
  stop.hidden = true
  start.disabled = !available
  status.textContent = message
}

if (available) start.disabled = false
else status.textContent = '当前浏览器无法访问相机。请确认 HTTPS 证书可信，并用系统浏览器打开。'

start.addEventListener('click', async () => {
  const current = ++attempt
  start.disabled = true
  stop.hidden = false
  status.textContent = '正在等待相机权限……'
  try {
    const opened = await navigator.mediaDevices.getUserMedia({video: {facingMode: {ideal: 'environment'}}, audio: false})
    if (current !== attempt) {
      for (const track of opened.getTracks()) track.stop()
      return
    }
    stream = opened
    for (const track of stream.getVideoTracks()) track.addEventListener('ended', () => {
      if (current === attempt) closeCamera('相机已断开。可以重新检查。')
    }, {once: true})
    preview.srcObject = stream
    preview.hidden = false
    await preview.play()
    if (current === attempt) status.textContent = '相机预览正常。关闭预览后即可扫码交分。'
  } catch (error) {
    if (current !== attempt) return
    const messages = {
      NotAllowedError: '未获相机权限。请在浏览器网站设置中允许相机后重试。',
      NotFoundError: '未找到可用相机。仍可选图或手填。',
      NotReadableError: '无法打开相机。请先关闭占用相机的应用或网页，再重试。',
    }
    closeCamera(messages[error.name] ?? '无法预览相机。可用系统浏览器重试，或选图、手填。')
  }
})

stop.addEventListener('click', () => closeCamera('相机已关闭。'))
window.addEventListener('pagehide', () => closeCamera())
