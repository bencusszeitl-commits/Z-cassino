'use strict';

const http = require('node:http');
const net = require('node:net');
const path = require('node:path');
const fs = require('node:fs');
const { spawn } = require('node:child_process');

const root = __dirname;
const host = process.env.HOST || '0.0.0.0';
const port = Number.parseInt(process.env.PORT || '8000', 10);
const backendHost = '127.0.0.1';
const backendPort = Number.parseInt(process.env.BACKEND_PORT || '8001', 10);
const pythonCommand = process.env.PYTHON || 'python';
const staticFiles = new Map([
    ['/', 'index.html'],
    ['/index.html', 'index.html'],
    ['/app.js', 'app.js'],
    ['/style.css', 'style.css']
]);
const staticJs = new Set([
    'auth.js',
    'SFX.js',
    'VFX.js',
    'rulet.js',
    'balckJack.js',
    'poker.js'
]);
const mimeTypes = {
    '.css': 'text/css; charset=utf-8',
    '.html': 'text/html; charset=utf-8',
    '.ico': 'image/x-icon',
    '.jpeg': 'image/jpeg',
    '.jpg': 'image/jpeg',
    '.js': 'application/javascript; charset=utf-8',
    '.json': 'application/json; charset=utf-8',
    '.png': 'image/png',
    '.svg': 'image/svg+xml',
    '.webp': 'image/webp'
};

let stopping = false;
let backendProcess;

function securityHeaders(response) {
    response.setHeader('X-Content-Type-Options', 'nosniff');
    response.setHeader('X-Frame-Options', 'DENY');
    response.setHeader('Referrer-Policy', 'strict-origin-when-cross-origin');
    response.setHeader(
        'Content-Security-Policy',
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; " +
        "connect-src 'self' ws: wss:; img-src 'self' data:; object-src 'none'; " +
        "base-uri 'self'; frame-ancestors 'none'"
    );
}

function resolveStaticPath(urlPath) {
    const mappedFile = staticFiles.get(urlPath);
    if (mappedFile) return path.join(root, mappedFile);

    if (urlPath.startsWith('/JS/')) {
        const name = urlPath.slice('/JS/'.length);
        if (name && !name.includes('/') && staticJs.has(name)) {
            return path.join(root, 'JS', name);
        }
        return null;
    }

    for (const directory of ['assets', 'images']) {
        const prefix = `/${directory}/`;
        if (!urlPath.startsWith(prefix)) continue;

        const assetRoot = path.join(root, directory);
        const candidate = path.resolve(assetRoot, urlPath.slice(prefix.length));
        if (candidate !== assetRoot && candidate.startsWith(`${assetRoot}${path.sep}`)) {
            return candidate;
        }
        return null;
    }

    return null;
}

function serveStatic(request, response) {
    const urlPath = new URL(request.url, 'http://localhost').pathname;
    const filePath = resolveStaticPath(urlPath);
    if (!filePath) {
        response.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
        response.end('Az oldal nem található.');
        return;
    }

    fs.stat(filePath, (statError, stats) => {
        if (statError || !stats.isFile()) {
            response.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
            response.end('Az oldal nem található.');
            return;
        }

        response.writeHead(200, {
            'Cache-Control': 'no-cache',
            'Content-Length': stats.size,
            'Content-Type': mimeTypes[path.extname(filePath).toLowerCase()] || 'application/octet-stream'
        });
        if (request.method === 'HEAD') {
            response.end();
            return;
        }

        const stream = fs.createReadStream(filePath);
        stream.on('error', (error) => {
            console.error(`Static file read failed: ${error.message}`);
            if (!response.headersSent) response.writeHead(500);
            response.destroy();
        });
        stream.pipe(response);
    });
}

function proxyHttp(request, response) {
    const headers = { ...request.headers, host: request.headers.host };
    const forwardedProto = request.headers['x-forwarded-proto'];
    if (forwardedProto) headers['x-forwarded-proto'] = forwardedProto;
    headers['x-forwarded-host'] = request.headers.host || '';

    const upstream = http.request({
        host: backendHost,
        port: backendPort,
        method: request.method,
        path: request.url,
        headers
    }, (upstreamResponse) => {
        securityHeaders(response);
        response.writeHead(upstreamResponse.statusCode || 502, upstreamResponse.headers);
        upstreamResponse.pipe(response);
    });

    upstream.on('error', (error) => {
        console.error(`Backend HTTP proxy error: ${error.message}`);
        if (!response.headersSent) {
            response.writeHead(502, { 'Content-Type': 'application/json; charset=utf-8' });
            response.end(JSON.stringify({ error: 'A játékszerver jelenleg nem érhető el.' }));
        } else {
            response.destroy();
        }
    });

    request.pipe(upstream);
}

const server = http.createServer((request, response) => {
    securityHeaders(response);

    if (request.url === '/healthz') {
        response.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
        response.end(JSON.stringify({
            status: 'ok',
            backend: backendProcess && backendProcess.exitCode === null ? 'running' : 'stopped'
        }));
        return;
    }

    if (request.url === '/api' || request.url.startsWith('/api/')) {
        proxyHttp(request, response);
        return;
    }

    const requestPath = new URL(request.url, 'http://localhost').pathname;
    if (requestPath === '/admin' || requestPath === '/admin.html' || requestPath === '/admin.js') {
        if (request.method !== 'GET' && request.method !== 'HEAD') {
            response.writeHead(405, { Allow: 'GET, HEAD' });
            response.end();
            return;
        }
        proxyHttp(request, response);
        return;
    }

    if (request.method !== 'GET' && request.method !== 'HEAD') {
        response.writeHead(405, { Allow: 'GET, HEAD' });
        response.end();
        return;
    }

    serveStatic(request, response);
});

server.on('upgrade', (request, clientSocket, head) => {
    if (!request.url.startsWith('/api/')) {
        clientSocket.destroy();
        return;
    }

    const backendSocket = net.createConnection({ host: backendHost, port: backendPort });
    let handshakeSent = false;

    backendSocket.once('connect', () => {
        handshakeSent = true;
        const lines = [`GET ${request.url} HTTP/${request.httpVersion}`];
        for (let index = 0; index < request.rawHeaders.length; index += 2) {
            lines.push(`${request.rawHeaders[index]}: ${request.rawHeaders[index + 1]}`);
        }
        lines.push('', '');
        backendSocket.write(lines.join('\r\n'));
        if (head.length) backendSocket.write(head);
        clientSocket.pipe(backendSocket);
        backendSocket.pipe(clientSocket);
    });

    backendSocket.on('error', (error) => {
        console.error(`Backend WebSocket proxy error: ${error.message}`);
        if (!handshakeSent && !clientSocket.destroyed) {
            clientSocket.end(
                'HTTP/1.1 502 Bad Gateway\r\n' +
                'Content-Type: text/plain; charset=utf-8\r\n' +
                'Connection: close\r\n\r\n' +
                'A játékszerver jelenleg nem érhető el.'
            );
        } else {
            clientSocket.destroy();
        }
    });

    clientSocket.on('error', () => backendSocket.destroy());
    clientSocket.on('close', () => backendSocket.destroy());
});

function stop(signal) {
    if (stopping) return;
    stopping = true;
    console.log(`Stopping Z Casino (${signal}).`);
    server.close(() => {
        if (backendProcess && backendProcess.exitCode === null) {
            backendProcess.kill();
        }
    });
    if (backendProcess && backendProcess.exitCode === null) {
        backendProcess.kill();
    }
}

process.on('SIGINT', () => stop('SIGINT'));
process.on('SIGTERM', () => stop('SIGTERM'));

backendProcess = spawn(
    pythonCommand,
    [path.join(root, 'server.py'), '--host', backendHost, '--port', String(backendPort)],
    {
        cwd: root,
        env: process.env,
        stdio: ['ignore', 'inherit', 'inherit'],
        windowsHide: true
    }
);

backendProcess.on('error', (error) => {
    console.error(`Could not start Python backend (${pythonCommand}): ${error.message}`);
    process.exitCode = 1;
    server.close();
});

backendProcess.on('exit', (code, signal) => {
    if (stopping) return;
    console.error(`Python backend exited unexpectedly (code=${code}, signal=${signal}).`);
    process.exitCode = 1;
    server.close();
});

function waitForBackend(attemptsRemaining) {
    if (stopping || process.exitCode) return;
    const probe = http.get({
        host: backendHost,
        port: backendPort,
        path: '/api/auth/me',
        timeout: 1000
    }, (response) => {
        response.resume();
        if (response.statusCode === 200) {
            server.listen(port, host, () => {
                console.log(`Z Casino is available at http://localhost:${port}`);
                console.log(`Python backend is private at http://${backendHost}:${backendPort}`);
            });
            return;
        }
        retryOrFail(attemptsRemaining, `Backend health request returned ${response.statusCode}.`);
    });

    probe.on('timeout', () => probe.destroy(new Error('Backend health request timed out.')));
    probe.on('error', (error) => retryOrFail(attemptsRemaining, error.message));
}

function retryOrFail(attemptsRemaining, reason) {
    if (stopping || process.exitCode) return;
    if (attemptsRemaining <= 0) {
        console.error(`Python backend did not become ready: ${reason}`);
        process.exitCode = 1;
        stop('backend startup failure');
        return;
    }
    setTimeout(() => waitForBackend(attemptsRemaining - 1), 250);
}

waitForBackend(80);
