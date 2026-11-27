const path = require("path");
const http = require("http");
const express = require("express");
const { Server } = require("socket.io");
const PROMPTS = require("./prompts");

const PORT = process.env.PORT || 3000;
const TIERS = [
  { name: "Surface", points: 10 },
  { name: "Shallows", points: 20 },
  { name: "Reef", points: 35 },
  { name: "Twilight Zone", points: 55 },
  { name: "Midnight Zone", points: 75 },
  { name: "Hadal Trench", points: 100 },
];
const METERS_PER_POINT = 10;
const REVEAL_SECONDS = 15;

// ---------- answer matching ----------
function normalize(s) {
  return String(s)
    .toLowerCase()
    .normalize("NFD").replace(/[̀-ͯ]/g, "")
    .replace(/\+\+/g, "pp").replace(/#/g, " sharp")
    .replace(/['’`]/g, "")
    .replace(/[^a-z0-9]+/g, " ")
    .trim()
    .replace(/^(the|a|an) /, "");
}
const squash = (s) => s.replace(/ /g, "");
const singular = (s) => (s.length > 3 && s.endsWith("s") ? s.slice(0, -1) : s);

function levenshtein(a, b) {
  if (Math.abs(a.length - b.length) > 2) return 99;
  const dp = Array.from({ length: b.length + 1 }, (_, i) => i);
  for (let i = 1; i <= a.length; i++) {
    let prev = dp[0];
    dp[0] = i;
    for (let j = 1; j <= b.length; j++) {
      const tmp = dp[j];
      dp[j] = Math.min(dp[j] + 1, dp[j - 1] + 1, prev + (a[i - 1] === b[j - 1] ? 0 : 1));
      prev = tmp;
    }
  }
  return dp[b.length];
}

const INDEX = PROMPTS.map((p) => {
  const exact = new Map();
  const keys = [];
  p.a.forEach((entry, idx) => {
    for (const alias of entry.split("|")) {
      const k = squash(singular(normalize(alias)));
      if (!exact.has(k)) exact.set(k, idx);
      keys.push([k, idx]);
    }
  });
  return { exact, keys, display: p.a.map((e) => e.split("|")[0]) };
});

function matchAnswer(promptIdx, raw) {
  const k = squash(singular(normalize(raw)));
  if (!k) return -1;
  const ix = INDEX[promptIdx];
  if (ix.exact.has(k)) return ix.exact.get(k);
  if (k.length < 5) return -1;
  const maxDist = k.length >= 9 ? 2 : 1;
  let best = -1, bestD = 99;
  for (const [key, idx] of ix.keys) {
    if (key.length < 5) continue;
    const d = levenshtein(k, key);
    if (d <= maxDist && d < bestD) { best = idx; bestD = d; }
  }
  return best;
}

// Base rarity from where the answer sits in the list (top = common).
function baseTier(promptIdx, idx) {
  const p = idx / Math.max(1, PROMPTS[promptIdx].a.length - 1);
  const cuts = [0.1, 0.25, 0.45, 0.65, 0.85];
  let t = 0;
  while (t < cuts.length && p >= cuts[t]) t++;
  return t;
}

// ---------- rooms ----------
const rooms = new Map();
const app = express();
app.use(express.static(path.join(__dirname, "public")));
const server = http.createServer(app);
const io = new Server(server);

function makeCode() {
  const L = "ABCDEFGHJKLMNPQRSTUVWXYZ";
  let c;
  do c = Array.from({ length: 4 }, () => L[Math.floor(Math.random() * L.length)]).join("");
  while (rooms.has(c));
  return c;
}

function shuffle(a) {
  for (let i = a.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [a[i], a[j]] = [a[j], a[i]];
  }
  return a;
}

function publicState(room) {
  const players = [...room.players.values()].map((p) => ({
    id: p.id, name: p.name, score: p.score, connected: p.connected,
    answered: room.answers.has(p.id),
  }));
  return {
    code: room.code,
    hostId: room.hostId,
    phase: room.phase,
    settings: room.settings,
    round: room.round,
    totalRounds: room.prompts.length || room.settings.rounds,
    prompt: room.phase === "question" || room.phase === "reveal" ? PROMPTS[room.prompts[room.round]].q : null,
    deadline: room.deadline,
    now: Date.now(),
    reveal: room.phase === "reveal" ? room.reveal : null,
    players,
    tiers: TIERS,
    metersPerPoint: METERS_PER_POINT,
  };
}

const broadcast = (room) => io.to(room.code).emit("state", publicState(room));

function startQuestion(room) {
  clearTimeout(room.timer);
  room.phase = "question";
  room.answers = new Map();
  room.deadline = Date.now() + room.settings.seconds * 1000;
  room.timer = setTimeout(() => endQuestion(room), room.settings.seconds * 1000 + 300);
  broadcast(room);
}

function endQuestion(room) {
  if (room.phase !== "question") return;
  clearTimeout(room.timer);
  const pIdx = room.prompts[room.round];
  const counts = new Map();
  for (const a of room.answers.values()) counts.set(a.idx, (counts.get(a.idx) || 0) + 1);

  const results = [...room.players.values()].map((p) => {
    const a = room.answers.get(p.id);
    if (!a) return { id: p.id, name: p.name, answer: null, tier: null, points: 0, sharedWith: 0 };
    const shared = counts.get(a.idx) - 1;
    const tier = Math.max(0, baseTier(pIdx, a.idx) - shared);
    const points = TIERS[tier].points;
    p.score += points;
    return { id: p.id, name: p.name, answer: INDEX[pIdx].display[a.idx], typed: a.raw, tier, points, sharedWith: shared };
  });
  results.sort((x, y) => y.points - x.points);

  const used = new Set(room.answers.size ? [...room.answers.values()].map((a) => a.idx) : []);
  const disp = INDEX[pIdx].display;
  const deepest = [];
  for (let i = disp.length - 1; i >= 0 && deepest.length < 4; i--) if (!used.has(i)) deepest.push(disp[i]);
  const commonest = disp.slice(0, 3);

  room.phase = "reveal";
  room.reveal = { results, deepest, commonest };
  room.deadline = Date.now() + REVEAL_SECONDS * 1000;
  room.timer = setTimeout(() => nextRound(room), REVEAL_SECONDS * 1000);
  broadcast(room);
}

function nextRound(room) {
  if (room.phase !== "reveal") return;
  clearTimeout(room.timer);
  room.round++;
  if (room.round >= room.prompts.length) {
    room.phase = "final";
    room.deadline = null;
    broadcast(room);
  } else startQuestion(room);
}

function pickHost(room) {
  const next = [...room.players.values()].find((p) => p.connected);
  if (next) room.hostId = next.id;
}

io.on("connection", (socket) => {
  let room = null;
  let playerId = null;

  socket.on("join", ({ code, name, clientId }, cb) => {
    name = String(name || "").trim().slice(0, 16);
    clientId = String(clientId || "").slice(0, 64);
    if (!name || !clientId) return cb({ error: "Enter a name." });
    if (code) {
      room = rooms.get(String(code).toUpperCase().trim());
      if (!room) return cb({ error: "Room not found. Check the code." });
    } else {
      const newCode = makeCode();
      room = {
        code: newCode, hostId: clientId, phase: "lobby", players: new Map(),
        settings: { rounds: 7, seconds: 25 }, round: 0, prompts: [], answers: new Map(),
        timer: null, deadline: null, reveal: null,
      };
      rooms.set(newCode, room);
    }
    clearTimeout(room.cleanup);
    let p = room.players.get(clientId);
    if (!p) {
      if (room.players.size >= 20) return cb({ error: "Room is full (20 players)." });
      p = { id: clientId, name, score: 0, connected: true };
      room.players.set(clientId, p);
    }
    p.name = name;
    p.connected = true;
    p.socketId = socket.id;
    playerId = clientId;
    if (!room.players.get(room.hostId)?.connected) room.hostId = clientId;
    socket.join(room.code);
    cb({ ok: true, code: room.code, you: clientId });
    broadcast(room);
  });

  const isHost = () => room && room.hostId === playerId;

  socket.on("settings", (s) => {
    if (!isHost() || room.phase !== "lobby") return;
    const rounds = Number(s.rounds), seconds = Number(s.seconds);
    if ([5, 7, 10].includes(rounds)) room.settings.rounds = rounds;
    if ([15, 20, 25, 30, 45].includes(seconds)) room.settings.seconds = seconds;
    broadcast(room);
  });

  socket.on("start", () => {
    if (!isHost() || (room.phase !== "lobby" && room.phase !== "final")) return;
    for (const p of room.players.values()) p.score = 0;
    room.prompts = shuffle(PROMPTS.map((_, i) => i)).slice(0, room.settings.rounds);
    room.round = 0;
    startQuestion(room);
  });

  socket.on("toLobby", () => {
    if (!isHost() || room.phase !== "final") return;
    room.phase = "lobby";
    room.prompts = [];
    broadcast(room);
  });

  socket.on("next", () => { if (isHost()) nextRound(room); });

  socket.on("answer", (raw, cb) => {
    if (!room || room.phase !== "question" || typeof cb !== "function") return;
    if (room.answers.has(playerId)) return cb({ error: "Already locked in." });
    raw = String(raw || "").slice(0, 60);
    const idx = matchAnswer(room.prompts[room.round], raw);
    if (idx < 0) return cb({ invalid: true });
    room.answers.set(playerId, { idx, raw });
    cb({ ok: true, matched: INDEX[room.prompts[room.round]].display[idx] });
    const active = [...room.players.values()].filter((p) => p.connected);
    if (active.every((p) => room.answers.has(p.id))) endQuestion(room);
    else broadcast(room);
  });

  socket.on("disconnect", () => {
    if (!room) return;
    const p = room.players.get(playerId);
    if (p && p.socketId === socket.id) p.connected = false;
    if (room.phase === "lobby" && p && !p.connected) room.players.delete(playerId);
    if (room.hostId === playerId) pickHost(room);
    if (![...room.players.values()].some((x) => x.connected)) {
      const r = room;
      r.cleanup = setTimeout(() => { clearTimeout(r.timer); rooms.delete(r.code); }, 10 * 60 * 1000);
    } else if (room.phase === "question") {
      const active = [...room.players.values()].filter((x) => x.connected);
      if (active.every((x) => room.answers.has(x.id))) endQuestion(room);
      else broadcast(room);
    } else broadcast(room);
  });
});

if (require.main === module) {
  server.listen(PORT, () => console.log(`Trench Trivia running on http://localhost:${PORT}`));
}
module.exports = { matchAnswer, baseTier, server };
