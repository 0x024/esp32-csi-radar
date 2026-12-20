const http = require('http');
const fs = require('fs');
const path = require('path');
const { execSync, spawn } = require('child_process');

const SERIAL_PORT = process.env.SERIAL_PORT || '/dev/cu.usbserial-1440';
const BAUD_RATE = process.env.BAUD_RATE || '115200';
const HTTP_PORT = parseInt(process.env.PORT || '8765', 10);

const clients = new Set();
let lastStatus = 'Connecting to serial...';
let serialProc = null;

function broadcast(event, data) {
  const payload = `event: ${event}\ndata: ${typeof data === 'string' ? data : JSON.stringify(data)}\n\n`;
  for (const res of clients) {
    try {
      res.write(payload);
    } catch (_) {
      clients.delete(res);
    }
  }
}

function startSerialReader() {
  if (!fs.existsSync(SERIAL_PORT)) {
    lastStatus = `Waiting for ${SERIAL_PORT}...`;
    broadcast('status', { status: lastStatus });
    setTimeout(startSerialReader, 2000);
    return;
  }

  lastStatus = `Connected to ${SERIAL_PORT} @ ${BAUD_RATE}`;
  console.log(lastStatus);
  broadcast('status', { status: lastStatus });

  const pyReader = `
import os, sys, termios, select
port = sys.argv[1]
fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
attrs = termios.tcgetattr(fd)
attrs[0] = 0
attrs[1] = 0
attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
attrs[3] = 0
attrs[4] = termios.B115200
attrs[5] = termios.B115200
termios.tcsetattr(fd, termios.TCSANOW, attrs)
while True:
    r, _, _ = select.select([fd], [], [], 1.0)
    if r:
        data = os.read(fd, 4096)
        if not data:
            break
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
`;
  serialProc = spawn('python3', ['-u', '-c', pyReader, SERIAL_PORT]);
  let buf = '';

  serialProc.stdout.on('data', (chunk) => {
    buf += chunk.toString('utf8');
    let nl;
    while ((nl = buf.indexOf('\n')) !== -1) {
      const line = buf.slice(0, nl).trim();
      buf = buf.slice(nl + 1);
      if (!line) continue;

      if (line.startsWith('CSI,')) {
        const jsonStr = line.slice(4);
        broadcast('csi', jsonStr);
      } else if (line.startsWith('INFO,') || line.startsWith('WARN,') || line.startsWith('ERR,')) {
        lastStatus = line;
        console.log('[ESP32]', line);
        broadcast('status', { status: line });
      }
    }
  });

  serialProc.stderr.on('data', (d) => {
    console.error('[serial err]', d.toString());
  });

  serialProc.on('close', () => {
    lastStatus = 'Serial disconnected, retrying...';
    broadcast('status', { status: lastStatus });
    setTimeout(startSerialReader, 2000);
  });
}

const server = http.createServer((req, res) => {
  if (req.url === '/events') {
    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache',
      'Connection': 'keep-alive',
      'Access-Control-Allow-Origin': '*',
    });
    res.write(`event: status\ndata: ${JSON.stringify({ status: lastStatus })}\n\n`);
    clients.add(res);
    req.on('close', () => clients.delete(res));
    return;
  }

  if (req.url === '/' || req.url === '/index.html') {
    const htmlPath = path.join(__dirname, 'index.html');
    fs.readFile(htmlPath, (err, content) => {
      if (err) {
        res.writeHead(500);
        res.end('Error loading index.html');
        return;
      }
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      res.end(content);
    });
    return;
  }

  res.writeHead(404);
  res.end('Not found');
});

server.listen(HTTP_PORT, '127.0.0.1', () => {
  console.log(`ESP32-S3 Wi-Fi CSI Dashboard running at http://127.0.0.1:${HTTP_PORT}`);
  startSerialReader();
});

process.on('SIGINT', () => {
  if (serialProc) serialProc.kill();
  process.exit(0);
});
