// Observe only audio accepted by the player on the requested song page.
(() => {
  const tracks = new Map()
  const original = MediaSource.prototype.addSourceBuffer
  MediaSource.prototype.addSourceBuffer = function (type) {
    const source = original.call(this, type)
    if (!/^audio\/mp4/i.test(type)) return source
    const track = {source, parts: [], total: 0, mime: type}
    tracks.set(source, track)
    const append = source.appendBuffer
    source.appendBuffer = function (data) {
      const bytes = ArrayBuffer.isView(data)
        ? new Uint8Array(data.buffer, data.byteOffset, data.byteLength)
        : new Uint8Array(data)
      const copy = bytes.slice()
      const result = append.call(this, data)
      if (track.total + copy.length <= 128 * 1024 * 1024) {
        track.parts.push(copy)
        track.total += copy.length
      }
      return result
    }
    source.addEventListener('updateend', () => {
      const ranges = source.buffered
      if (ranges.length) track.end = ranges.end(ranges.length - 1)
    })
    return source
  }
  let active
  window.grabbitStatus = speed => {
    const media = Array.from(document.querySelectorAll('audio,video')).find(el => !el.paused && el.duration > 0)
    if (media) {
      media.muted = true
      if (media.playbackRate !== speed) media.playbackRate = speed
    }
    active = [...tracks.values()].sort((a,b) => (b.end || 0) - (a.end || 0))[0]
    return {seconds:active?.end || 0, total:active?.total || 0,
            duration:media?.duration || 0, time:media?.currentTime || 0, tracks:tracks.size, mime:active?.mime}
  }
  let file
  window.grabbitRead = async offset => {
    file ||= new Blob(active.parts)
    const chunk = new Uint8Array(await file.slice(offset, offset + 524288).arrayBuffer())
    let binary = ''
    for (let i=0; i<chunk.length; i+=32768)
      binary += String.fromCharCode(...chunk.subarray(i,i+32768))
    return btoa(binary)
  }
})()
