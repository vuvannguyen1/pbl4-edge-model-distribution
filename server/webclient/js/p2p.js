// P2P qua WebRTC DataChannel, giữa các trình duyệt và client Python (client/webrtc.py), cùng LAN
// hoặc khác mạng.
//
// Trình duyệt không mở cổng được như client Python, nên:
// - Signaling: server chuyển tiếp offer/answer/candidate (POST /api/signal, long-poll GET
//   /api/signal/<id>). Long-poll chạy suốt khi trang mở, nên server cũng biết máy này còn online để
//   giao làm peer.
// - Tìm đường (ICE): trong LAN hai máy nối bằng IP nội bộ; khác mạng thì nhờ STUN/TURN mà server
//   cấu hình (GET /api/ice/<id>). Candidate gửi ngay khi tìm ra (trickle), nên máy trong LAN không
//   phải chờ STUN trả lời.
// - Dữ liệu: miếng model đi thẳng giữa hai máy (hoặc qua TURN), người nhận vẫn kiểm SHA-256 từng
//   miếng như miếng từ server; peer lỗi thì lấy lại miếng từ server.
//
// Giao thức trên DataChannel "chunks":
//   người xin  -> {op:"get", req, variant, index, offset, size}
//   người gửi  -> {op:"chunk", req, size} rồi các khối nhị phân đủ `size` byte, hoặc {op:"error", req, message}
// Người gửi xử lý tuần tự từng yêu cầu nên các khối của hai miếng không bị xen nhau.

const CONNECT_TIMEOUT_MS = 15000; // client Python tìm đường xong mới trả lời, có thể mất vài giây
const IDLE_TIMEOUT_MS = 20000; // đang chờ miếng mà không nhận được byte nào: coi như đứt
const ICE_CACHE_MS = 10 * 60 * 1000; // tài khoản TURN tạm có hạn 1 giờ
const PIECE_BYTES = 64 * 1024;
const BUFFER_HIGH = 1024 * 1024;
const POLL_WAIT_S = 20;
const RETRY_MS = 2000;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const randomId = () => Math.random().toString(36).slice(2, 12);

const PRIVATE_IP = /^(10\.|127\.|169\.254\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.|f[cd]|fe80:)/i;

// Đường đi thật của kết nối: "lan", "internet" (thẳng, xuyên NAT) hoặc "relay" (qua TURN)
async function routeOf(pc) {
  const stats = new Map();
  (await pc.getStats()).forEach((s) => stats.set(s.id, s));
  const all = [...stats.values()];
  const transport = all.find((s) => s.type === "transport" && s.selectedCandidatePairId);
  const pair = transport
    ? stats.get(transport.selectedCandidatePairId)
    : all.find((s) => s.type === "candidate-pair" && s.nominated && s.state === "succeeded");
  const ends = [stats.get(pair?.localCandidateId), stats.get(pair?.remoteCandidateId)];
  if (!ends[0] || !ends[1]) return null;
  if (ends.some((c) => c.candidateType === "relay")) return "relay";
  if (ends.some((c) => c.candidateType === "srflx")) return "internet";
  const ip = ends[1].address || ends[1].ip || ""; // trình duyệt có thể giấu IP nội bộ (mDNS)
  return !ip || ip.endsWith(".local") || PRIVATE_IP.test(ip) ? "lan" : "internet";
}

// Kiểu NAT của một máy, suy từ các ICE candidate nó tìm được (dòng "candidate:..."). Hỏi hai STUN
// server từ cùng một cổng mà ra hai cổng công khai khác nhau là NAT đối xứng: máy kia không biết phải
// gửi vào cổng nào nên không nối thẳng được, trừ khi NAT của máy kia rất thoáng.
export function natOf(lines) {
  const ports = new Map(); // địa chỉ gốc (foundation) -> các cổng công khai
  const families = new Set();
  for (const line of lines) {
    const part = line.replace(/^a?=?candidate:/, "").split(" ");
    if (part[7] !== "srflx") continue;
    families.add(part[4].includes(":") ? "IPv6" : "IPv4");
    ports.set(part[0], (ports.get(part[0]) || new Set()).add(part[5]));
  }
  if (!ports.size) return { type: "blocked", text: "không có địa chỉ công khai (mạng chặn UDP hoặc STUN)" };
  const symmetric = [...ports.values()].some((set) => set.size > 1);
  const via = [...families].sort().join(" + ");
  return symmetric
    ? { type: "symmetric", text: `NAT đối xứng, đổi cổng theo nơi đến (${via})` }
    : { type: "cone", text: `NAT giữ nguyên cổng (${via})` };
}

function withTimeout(promise, ms, message) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), ms);
    }),
  ]).finally(() => clearTimeout(timer));
}

export class P2P {
  // getBytes(variantId) -> Promise<Uint8Array|null>: byte model trong kho của máy này
  // getName() -> tên người dùng đặt cho máy, gửi kèm offer để máy kia biết đang gửi cho ai
  // onUnregistered() -> Promise: server không còn biết máy này (vừa khởi động lại), đăng ký lại
  constructor({ deviceId, getName, getBytes, onChange, onUnregistered }) {
    this.deviceId = deviceId;
    this.getName = getName;
    this.getBytes = getBytes;
    this.onChange = onChange || (() => {});
    this.onUnregistered = onUnregistered || (async () => {});
    this.running = false;
    this.waiters = new Map(); // session -> resolve(answer)
    this.serving = new Map(); // session -> {peer, pc, channel}
    this.ice = new Map(); // session -> {peer, pc, queue}: queue giữ candidate đến sớm, null khi đã sẵn sàng
    this.iceServers = null; // {at, servers} lấy từ server
    this.served = 0; // số miếng đã gửi cho máy khác
    this.peers = new Set(); // các máy từng tải từ máy này
    this.receiver = null; // tên máy nhận gần nhất
    this.variant = null; // model vừa gửi
  }

  // ------------------------------------------------------------ signaling

  start() {
    if (this.running) return;
    this.running = true;
    this.loop();
  }

  stop() {
    this.running = false;
  }

  // Đóng trang: báo server ngay để máy khác không được giao miếng từ máy này nữa
  goodbye() {
    this.running = false;
    try {
      fetch("/api/signal", {
        method: "POST",
        keepalive: true,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ from_device: this.deviceId, to_device: this.deviceId, type: "bye", session: "offline" }),
      });
    } catch {
      // trang đang đóng
    }
  }

  async loop() {
    while (this.running) {
      try {
        const resp = await fetch(`/api/signal/${encodeURIComponent(this.deviceId)}?wait=${POLL_WAIT_S}`, { cache: "no-store" });
        if (resp.status === 404) {
          // server khởi động lại thì quên mọi thiết bị: đăng ký lại để tiếp tục làm peer
          await this.onUnregistered();
          throw new Error("chưa đăng ký");
        }
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const { messages } = await resp.json();
        for (const msg of messages) this.handle(msg).catch(() => {});
      } catch {
        await sleep(RETRY_MS); // server tắt hoặc chưa đăng ký: thử lại sau
      }
    }
  }

  async send(message) {
    const resp = await fetch("/api/signal", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ from_device: this.deviceId, ...message }),
    });
    if (!resp.ok) throw new Error(`Signaling lỗi HTTP ${resp.status}`);
    return resp.json();
  }

  async handle(msg) {
    if (msg.type === "offer") await this.answerOffer(msg);
    else if (msg.type === "answer") this.waiters.get(msg.session)?.(msg.data);
    else if (msg.type === "candidate") await this.addCandidate(msg);
    else if (msg.type === "bye") this.closeServing(msg.session);
  }

  // ------------------------------------------------------------ ICE (tìm đường giữa hai máy)

  async getIceServers() {
    if (this.iceServers && performance.now() - this.iceServers.at < ICE_CACHE_MS) return this.iceServers.servers;
    try {
      const resp = await fetch(`/api/ice/${encodeURIComponent(this.deviceId)}`, { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      this.iceServers = { at: performance.now(), servers: (await resp.json()).ice_servers };
      return this.iceServers.servers;
    } catch {
      return []; // vẫn nối được máy cùng LAN
    }
  }

  // Ghi phiên trước khi chờ bất cứ gì: candidate của máy kia có thể đến ngay sau offer.
  // `described`: Promise xong khi offer/answer của máy này đã gửi; candidate gửi sau nó, vì máy kia
  // bỏ qua candidate của phiên chưa biết.
  async openConnection(session, peerId, described) {
    const entry = { peer: peerId, pc: null, queue: [], local: [], remote: [] };
    this.ice.set(session, entry);
    const pc = new RTCPeerConnection({ iceServers: await this.getIceServers() });
    entry.pc = pc;
    let sending = described; // gửi lần lượt: "đã hết" (null) mà đến trước thì máy kia bỏ các candidate sau
    pc.onicecandidate = ({ candidate }) => {
      if (candidate?.candidate) entry.local.push(candidate.candidate);
      // candidate null: đã hết, để máy kia sớm biết nếu không có đường nào
      const data = { candidate: candidate ? candidate.toJSON() : null };
      sending = sending.then(() => this.send({ to_device: peerId, type: "candidate", session, data })).catch(() => {});
    };
    return pc;
  }

  async addCandidate(msg) {
    const entry = this.ice.get(msg.session);
    if (!entry || entry.peer !== msg.from_device) return;
    if (msg.data?.candidate?.candidate) entry.remote.push(msg.data.candidate.candidate);
    if (entry.queue) entry.queue.push(msg.data?.candidate || null);
    else await entry.pc.addIceCandidate(msg.data?.candidate || null);
  }

  async setRemote(session, sdp) {
    const entry = this.ice.get(session);
    entry.remote.push(...sdp.sdp.split(/\r?\n/).filter((line) => line.startsWith("a=candidate:"))); // client Python
    await entry.pc.setRemoteDescription(sdp);
    const early = entry.queue;
    entry.queue = null;
    for (const candidate of early) await entry.pc.addIceCandidate(candidate).catch(() => {});
  }

  // ------------------------------------------------------------ máy gửi (đã có model)

  async answerOffer(msg) {
    let markSent;
    const pc = await this.openConnection(msg.session, msg.from_device, new Promise((resolve) => (markSent = resolve)));
    const peerName = msg.data.name || msg.from_device;
    this.serving.set(msg.session, { peer: peerName, pc, channel: null });
    pc.ondatachannel = (event) => this.serveChannel(msg.session, peerName, event.channel);
    pc.onconnectionstatechange = () => {
      // "disconnected" không tính: qua Internet rớt vài gói là gặp, thường tự nối lại
      if (["failed", "closed"].includes(pc.connectionState)) this.closeServing(msg.session);
    };
    await this.setRemote(msg.session, msg.data.sdp);
    await pc.setLocalDescription(await pc.createAnswer());
    await this.send({ to_device: msg.from_device, type: "answer", session: msg.session, data: { sdp: pc.localDescription.toJSON() } });
    markSent();
  }

  serveChannel(session, peer, channel) {
    channel.binaryType = "arraybuffer";
    channel.bufferedAmountLowThreshold = BUFFER_HIGH / 4;
    const entry = this.serving.get(session);
    if (entry) entry.channel = channel;
    let queue = Promise.resolve();
    channel.onmessage = (event) => {
      const req = JSON.parse(event.data);
      if (req.op === "get") queue = queue.then(() => this.sendChunk(channel, peer, req)).catch(() => {});
    };
    channel.onopen = () => {
      this.peers.add(peer);
      this.onChange(this.status());
    };
    channel.onclose = () => this.closeServing(session);
  }

  async sendChunk(channel, peer, req) {
    const bytes = await this.getBytes(req.variant);
    if (!bytes || req.offset + req.size > bytes.length) {
      channel.send(JSON.stringify({ op: "error", req: req.req, message: "Máy này không còn model đó" }));
      return;
    }
    channel.send(JSON.stringify({ op: "chunk", req: req.req, size: req.size }));
    for (let pos = 0; pos < req.size; pos += PIECE_BYTES) {
      if (channel.bufferedAmount > BUFFER_HIGH) {
        await new Promise((resolve) => channel.addEventListener("bufferedamountlow", resolve, { once: true }));
      }
      const start = req.offset + pos;
      channel.send(bytes.subarray(start, start + Math.min(PIECE_BYTES, req.size - pos)));
    }
    this.served += 1;
    this.receiver = peer;
    this.variant = req.variant;
    this.onChange(this.status());
  }

  closeServing(session) {
    const entry = this.serving.get(session);
    if (!entry) return;
    this.serving.delete(session);
    this.ice.delete(session);
    try {
      entry.pc.close();
    } catch {
      // đã đóng
    }
    this.onChange(this.status());
  }

  status() {
    return {
      connected: this.serving.size,
      peers: this.peers.size,
      served: this.served,
      receiver: this.receiver,
      variant: this.variant,
    };
  }

  // Vì sao không nối được: NAT của từng bên, để biết nên đổi mạng máy nào
  diagnose(session) {
    const entry = this.ice.get(session);
    if (!entry) return "";
    return ` Máy này: ${natOf(entry.local).text}. Máy kia: ${natOf(entry.remote).text}.`;
  }

  // ------------------------------------------------------------ máy nhận (đang tải model)

  // Mở DataChannel tới `peerId`; ném lỗi nếu không nối được
  async connect(peerId) {
    const session = randomId();
    let markSent;
    const pc = await this.openConnection(session, peerId, new Promise((resolve) => (markSent = resolve)));
    const channel = pc.createDataChannel("chunks", { ordered: true });
    channel.binaryType = "arraybuffer";
    const opened = new Promise((resolve, reject) => {
      channel.onopen = resolve;
      channel.onerror = () => reject(new Error("DataChannel lỗi"));
      pc.onconnectionstatechange = () => {
        if (pc.connectionState === "failed") reject(new Error(`không có đường trực tiếp tới ${peerId} (NAT chặn và server chưa có TURN?)`));
      };
    });
    opened.catch(() => {}); // có thể hỏng trước khi có ai chờ
    const answered = new Promise((resolve) => this.waiters.set(session, resolve));
    let opening = false;
    try {
      await pc.setLocalDescription(await pc.createOffer());
      const sent = await this.send({ to_device: peerId, type: "offer", session, data: { sdp: pc.localDescription.toJSON(), name: this.getName() } });
      if (!sent.delivered) throw new Error(`${peerId} không còn online`);
      markSent();
      const answer = await withTimeout(answered, CONNECT_TIMEOUT_MS, `${peerId} không trả lời`);
      await this.setRemote(session, answer.sdp);
      opening = true;
      await withTimeout(opened, CONNECT_TIMEOUT_MS, `không nối được tới ${peerId} (mạng chặn kết nối trực tiếp?)`);
    } catch (err) {
      if (opening) err.message += `.${this.diagnose(session)}`;
      this.ice.delete(session);
      pc.close();
      throw err;
    } finally {
      this.waiters.delete(session);
    }
    return new PeerLink(peerId, session, pc, channel, this, await routeOf(pc).catch(() => null));
  }
}

class PeerLink {
  constructor(peerId, session, pc, channel, p2p, route) {
    this.peerId = peerId;
    this.session = session;
    this.pc = pc;
    this.channel = channel;
    this.p2p = p2p;
    this.route = route; // "lan" | "internet" | "relay" | null (không rõ)
    this.error = null; // đã hỏng thì các miếng sau chuyển ngay sang server, không chờ tiếp
    this.lastData = 0;
    this.nextReq = 1;
    this.pending = new Map(); // req -> {resolve, reject, size}
    this.current = null; // miếng đang nhận: {req, buf, got}
    channel.onmessage = (event) => this.onMessage(event.data);
    channel.onclose = () => this.failAll(new Error(`${peerId} đã ngắt kết nối`));
    pc.onconnectionstatechange = () => {
      if (pc.connectionState === "failed") this.failAll(new Error(`mất kết nối tới ${peerId}`));
    };
  }

  onMessage(data) {
    this.lastData = performance.now();
    if (typeof data === "string") {
      const msg = JSON.parse(data);
      const waiter = this.pending.get(msg.req);
      if (!waiter) return;
      if (msg.op === "error") {
        this.pending.delete(msg.req);
        waiter.reject(new Error(msg.message));
      } else if (msg.op === "chunk") {
        this.current = { req: msg.req, buf: new Uint8Array(msg.size), got: 0 };
      }
      return;
    }
    const cur = this.current;
    if (!cur) return;
    const piece = new Uint8Array(data);
    cur.buf.set(piece, cur.got);
    cur.got += piece.length;
    if (cur.got >= cur.buf.length) {
      this.current = null;
      const waiter = this.pending.get(cur.req);
      this.pending.delete(cur.req);
      waiter?.resolve(cur.buf);
    }
  }

  async get(variant, item) {
    if (this.error) throw this.error;
    if (!this.pending.size) this.lastData = performance.now();
    const req = this.nextReq++;
    this.channel.send(JSON.stringify({ op: "get", req, variant, index: item.index, offset: item.offset, size: item.size_bytes }));
    const result = new Promise((resolve, reject) => this.pending.set(req, { resolve, reject }));
    // Máy gửi trả từng miếng một, nên miếng xếp sau chờ lâu là bình thường trên mạng chậm. Chỉ coi
    // là đứt khi cả kênh không còn byte nào chạy.
    const watchdog = setInterval(() => {
      if (performance.now() - this.lastData > IDLE_TIMEOUT_MS) this.failAll(new Error(`${this.peerId} ngừng gửi dữ liệu`));
    }, 1000);
    return result.finally(() => clearInterval(watchdog));
  }

  failAll(err) {
    this.error = this.error || err;
    for (const waiter of this.pending.values()) waiter.reject(err);
    this.pending.clear();
  }

  close() {
    this.p2p.send({ to_device: this.peerId, type: "bye", session: this.session }).catch(() => {});
    this.p2p.ice.delete(this.session);
    this.failAll(new Error("đã đóng"));
    try {
      this.pc.close();
    } catch {
      // đã đóng
    }
  }
}
