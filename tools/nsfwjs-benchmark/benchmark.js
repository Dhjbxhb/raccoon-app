const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const now = () => performance.now();
const round = n => Math.round(n * 100) / 100;
const output = {};
const peers = [];
let worker, stream, timer;

// Synthetic moving shapes only. No device permissions or external signaling.
async function videoLoop() {
  const source = document.createElement('canvas');
  source.width = 640;
  source.height = 360;
  const ctx = source.getContext('2d');
  timer = setInterval(() => {
    ctx.fillStyle = '#17253c';
    ctx.fillRect(0, 0, 640, 360);
    for (let i = 0; i < 24; i++) {
      ctx.fillStyle = 'hsl(' + i * 15 + ',70%,50%)';
      ctx.fillRect((i * 103 + now() / 6) % 640, (i * 77) % 360, 64, 54);
    }
  }, 1000 / 30);
  stream = source.captureStream(30);
  const tx = new RTCPeerConnection({ iceServers: [] });
  const rx = new RTCPeerConnection({ iceServers: [] });
  peers.push(tx, rx);
  const video = document.querySelector('video');
  rx.ontrack = event => { video.srcObject = event.streams[0]; };
  tx.addTrack(stream.getVideoTracks()[0], stream);
  async function exchange(a, b, description) {
    await a.setLocalDescription(description);
    for (let i = 0; i < 100 && a.iceGatheringState !== 'complete'; i++) await sleep(30);
    await b.setRemoteDescription(a.localDescription);
  }
  await exchange(tx, rx, await tx.createOffer());
  await exchange(rx, tx, await rx.createAnswer());
  for (let i = 0; i < 100 && video.readyState < 2; i++) await sleep(50);
  if (video.readyState < 2) throw new Error('Local WebRTC loop did not start');
  return video;
}

function request(data) {
  return new Promise((resolve, reject) => {
    worker.onerror = e => reject(new Error(e.message));
    worker.onmessage = e => e.data.error ? reject(new Error(e.data.error)) : resolve(e.data);
    worker.postMessage(data);
  });
}

async function phase(name, video, scan) {
  const frames = () => video.getVideoPlaybackQuality().totalVideoFrames;
  const first = frames();
  const start = now();
  const samples = [];
  await fetch('/phase/' + name);
  for (let i = 0; i < 6; i++) {
    if (scan) samples.push(await scan());
    await sleep(Math.max(0, start + (i + 1) * 3000 - now()));
  }
  output[name] = { fps: round((frames() - first) * 1000 / (now() - start)), samples };
  await fetch('/phase/end');
}

async function run() {
  const video = await videoLoop();
  await sleep(1500);
  await phase('baseline', video);
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 224;
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const start = now();
  worker = new Worker(new URL('./worker.js', import.meta.url));
  output.model = await request({ backend: location.search === '?webgl' ? 'webgl' : 'cpu' });
  output.loadMs = round(now() - start);
  async function scan() {
    const before = now();
    ctx.drawImage(video, 0, 0, 224, 224);
    const result = await request(ctx.getImageData(0, 0, 224, 224));
    output.tensorBytes = result.numBytes;
    return { inferenceMs: round(result.ms), totalMs: round(now() - before), tensors: result.numTensors };
  }
  output.first = await scan();
  await phase('moderated', video, scan);
}

run().catch(e => { output.error = String(e); }).finally(async () => {
  clearInterval(timer);
  stream?.getTracks().forEach(t => t.stop());
  peers.forEach(peer => peer.close());
  worker?.terminate();
  document.querySelector('pre').textContent = JSON.stringify(output, null, 2);
  await fetch('/result', { method: 'POST', body: JSON.stringify(output) });
});
