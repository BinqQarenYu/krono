import 'dotenv/config';
import express, { Request, Response } from 'express';
import cors from 'cors';
import path from 'path';
import http from 'http';
import { WebSocketServer, WebSocket } from 'ws';
import { ROOT_DIR } from './src/server/dataStore.js';
import './src/server/botRuntimeState.js';
import { createCoreRouter } from './src/server/routes/coreRoutes.js';
import { createBotPaperRouter } from './src/server/routes/botPaperRoutes.js';
import { createLiveAndScalperRouter } from './src/server/routes/liveAndScalperRoutes.js';
import { createNeonRouter } from './src/server/routes/neonRoutes.js';
import { createKronosAndSwarmRouter } from './src/server/routes/kronosAndSwarmRoutes.js';

const PORT = parseInt(process.env.PORT || process.env.KRONOS_PORT || '3000', 10);
const HOST = process.env.KRONOS_HOST || '0.0.0.0';
const STATIC_DIR = path.join(ROOT_DIR, 'webui', 'static');

const app = express();
app.use(cors());
app.use(express.json({ limit: '5mb' }));
app.use('/static', express.static(STATIC_DIR));

// Domain Routers
app.use(createCoreRouter());
app.use(createBotPaperRouter());
app.use(createLiveAndScalperRouter());
app.use(createNeonRouter());
app.use(createKronosAndSwarmRouter());

// ============================================================================
// HTTP Server + Multiplexed Swarm WebSocket Telemetry Hub (/swarm on port 3000)
// ============================================================================

const httpServer = http.createServer(app);
const wsServer = new WebSocketServer({ server: httpServer, path: '/swarm' });

app.get('/api/telemetry/status', (req: Request, res: Response) => {
  const host = req.get('host') || `localhost:${PORT}`;
  res.json({
    success: true,
    running: true,
    clients_count: wsServer.clients.size,
    port: PORT,
    endpoint: `ws://${host}/swarm`,
  });
});

wsServer.on('connection', (socket: WebSocket) => {
  socket.send(
    JSON.stringify({
      type: 'heartbeat',
      timestamp_utc: new Date().toISOString(),
      bots: 8,
      workers: 48,
      status: 'ONLINE',
    })
  );
});

process.on('unhandledRejection', (reason) => {
  console.warn('[Server] Handled unhandledRejection:', reason instanceof Error ? reason.message : reason);
});

process.on('uncaughtException', (err) => {
  console.warn('[Server] Handled uncaughtException:', err instanceof Error ? err.message : err);
});

httpServer.listen(PORT, HOST, () => {
  console.log(`⚡ Kronos Quant Terminal running on http://${HOST}:${PORT}`);
  console.log(`🐝 Swarm Telemetry WebSocket multiplexed at ws://${HOST}:${PORT}/swarm`);
});
