const { createServer } = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { spawn } = require('node:child_process');

const edge = process.env.EDGE_PATH || 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe';
const files = new Map(fs.readdirSync('dist').filter(f => f.endsWith('.js'))
  .map(f => ['/' + f, fs.readFileSync(path.join('dist', f))]));
const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'raccoon-local-bench-'));
const metrics = {};
const useWebGL = process.argv.includes('--webgl');
let pending, phase, start, completed = false;
function cpu() {
  const ticks = os.cpus().map(c => c.times);
  return {
    idle: ticks.reduce((n, t) => n + t.idle, 0),
    total: ticks.flatMap(Object.values).reduce((n, t) => n + t, 0),
  };
}

const server = createServer((req, res) => {
  const url = req.url;
  if (url === '/' || url === '/?webgl') {
    res.setHeader('Content-Security-Policy', "default-src 'self'; worker-src 'self'; media-src 'self' blob:; connect-src 'self'");
    res.setHeader('Permissions-Policy', 'camera=(), microphone=()');
    res.setHeader('Content-Type', 'text/html');
    res.end('<!doctype html><video muted autoplay playsinline></video><pre>Testing</pre><img hidden src="/hold"><script src="/bench.js"></script>');
  } else if (files.has(url)) {
    res.setHeader('Content-Type', 'text/javascript');
    res.end(files.get(url));
  } else if (url === '/hold') {
    // Keep headless Edge open until real-time video sampling finishes.
    pending = res;
  } else if (url === '/phase/end' && start) {
    const end = cpu();
    metrics[phase] = +(100 * (1 - (end.idle - start.idle) / (end.total - start.total))).toFixed(1);
    start = null;
    res.end();
  } else if (url === '/phase/baseline' || url === '/phase/moderated') {
    phase = url.split('/').pop();
    start = cpu();
    res.end();
  } else if (url === '/result' && req.method === 'POST') {
    let data = '';
    req.on('data', chunk => { if (data.length < 32768) data += chunk; });
    req.on('end', () => {
      console.log('System CPU %', metrics);
      console.log(data);
      completed = !data.includes('"error"') && data.includes('"moderated"');
      res.end();
      pending?.end();
    });
  } else {
    res.writeHead(404).end();
  }
});

server.listen(0, '127.0.0.1', () => {
  const browser = spawn(edge, [
    '--headless', ...useWebGL ? [] : ['--disable-gpu'], '--no-first-run', '--disable-background-networking',
    '--disable-background-timer-throttling', '--user-data-dir=' + profile, '--dump-dom',
    'http://127.0.0.1:' + server.address().port + (useWebGL ? '/?webgl' : '/'),
  ], { windowsHide: true, stdio: 'ignore' });
  const timeout = setTimeout(() => { pending?.end(); browser.kill(); }, 90000);
  browser.on('exit', () => {
    clearTimeout(timeout);
    server.close();
    if (!completed) { console.error('Incomplete benchmark'); process.exitCode = 1; }
  });
});
