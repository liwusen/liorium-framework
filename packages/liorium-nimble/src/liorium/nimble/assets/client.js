/* Nimble Window 浏览器运行时。由服务端按 token 注入到每个窗口页面。 */
(function () {
  "use strict";

  const token = decodeURIComponent(
    (location.pathname.match(/^\/n\/([^/]+)/) || [null, ""])[1] || ""
  );
  const storageKey = "nimble:last_seq:" + token;
  const pending = [];
  const PENDING_TTL = 15000;
  let handler = null;
  let ws = null;
  let lastSeq = 0;
  let closed = false;

  function loadSeq() {
    try {
      const raw = localStorage.getItem(storageKey);
      const value = raw === null ? 0 : parseInt(raw, 10);
      return Number.isFinite(value) && value >= 0 ? value : 0;
    } catch (_e) {
      return 0;
    }
  }

  function saveSeq(seq) {
    lastSeq = Math.max(lastSeq, seq);
    try {
      localStorage.setItem(storageKey, String(lastSeq));
    } catch (_e) {
      /* 隐私模式 / 存储禁用：不影响本次连接 */
    }
  }

  function markClosed() {
    closed = true;
    document.body.classList.add("nimble-closed");
    const button = document.getElementById("nimble-close");
    if (button) button.disabled = true;
    try {
      if (ws) ws.close();
    } catch (_e) {}
    ws = null;
  }

  function closeWindow(byAgent) {
    if (closed) return;
    const payload = { type: "close", by_agent: !!byAgent, reason: byAgent ? "closed_by_agent" : "closed_by_user" };
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(payload));
    } else {
      fetch(location.pathname.replace(/\/?$/, "/api/close"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: payload.reason }),
        keepalive: true,
      }).catch(() => {});
    }
    window.setTimeout(markClosed, 800);
  }

  function handleReserved(message) {
    if (!message || typeof message !== "object" || message.type !== "command") return false;
    if (message.command === "close-window") {
      closeWindow(true);
      return true;
    }
    return false;
  }

  function deliver(payload) {
    if (handleReserved(payload)) return;
    if (typeof handler === "function") {
      try {
        handler(payload);
      } catch (error) {
        console.warn("nimble messageHandler error", error);
      }
      return;
    }
    const now = Date.now();
    pending.push({ payload: payload, at: now });
    while (pending.length && now - pending[0].at > PENDING_TTL) pending.shift();
  }

  function flushPending() {
    const now = Date.now();
    while (pending.length && now - pending[0].at <= PENDING_TTL) {
      const item = pending.shift();
      if (typeof handler === "function") {
        try {
          handler(item.payload);
        } catch (error) {
          console.warn("nimble messageHandler error", error);
        }
      }
    }
    pending.length = 0;
  }

  function connect() {
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    const url =
      scheme + "://" + location.host + location.pathname.replace(/\/?$/, "/ws") +
      "?after=" + encodeURIComponent(String(lastSeq));
    try {
      ws = new WebSocket(url);
    } catch (error) {
      console.warn("nimble websocket failed", error);
      return;
    }
    ws.addEventListener("message", function (event) {
      let data;
      try {
        data = JSON.parse(event.data);
      } catch (_e) {
        return;
      }
      if (!data || typeof data !== "object") return;
      if (data.type === "message") {
        saveSeq(Number(data.seq) || 0);
        deliver(data.payload);
      } else if (data.type === "closed") {
        markClosed();
      } else if (data.type === "ack" || data.type === "error") {
        const item = data.request_id ? waiting.get(data.request_id) : null;
        if (item) {
          waiting.delete(data.request_id);
          window.clearTimeout(item.timer);
          if (data.type === "ack") item.resolve(data);
          else item.reject(new Error(data.error || "nimble sendMessage failed"));
        } else if (data.type === "error") {
          console.warn("nimble error", data.error);
        }
      }
    });
    ws.addEventListener("open", flushSends);
    ws.addEventListener("close", function () {
      ws = null;
      if (!closed) {
        failQueuedSends("nimble websocket disconnected");
        window.setTimeout(connect, 1500);
      }
    });
    ws.addEventListener("error", function () {
      /* close 事件会负责重连 */
    });
  }

  let nextRequestId = 1;
  const waiting = new Map();
  const pendingSends = [];

  function sendFrame(item) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    ws.send(
      JSON.stringify({
        type: "message",
        request_id: item.requestId,
        wake: item.wake,
        payload: item.payload,
      })
    );
    return true;
  }

  function flushSends() {
    while (pendingSends.length) {
      if (!sendFrame(pendingSends[0])) return;
      pendingSends.shift();
    }
  }

  function failQueuedSends(reason) {
    while (pendingSends.length) {
      const item = pendingSends.shift();
      const waiter = waiting.get(item.requestId);
      if (!waiter) continue;
      waiting.delete(item.requestId);
      window.clearTimeout(waiter.timer);
      waiter.reject(new Error(reason));
    }
  }

  function sendMessage(createEventTrigger, payload) {
    const requestId = "r" + nextRequestId++;
    return new Promise(function (resolve, reject) {
      if (closed) {
        reject(new Error("nimble window closed"));
        return;
      }
      const item = {
        requestId: requestId,
        wake: !!createEventTrigger,
        payload: payload,
      };
      const timer = window.setTimeout(function () {
        waiting.delete(requestId);
        const index = pendingSends.findIndex(function (entry) {
          return entry.requestId === requestId;
        });
        if (index >= 0) pendingSends.splice(index, 1);
        reject(new Error("nimble sendMessage timeout"));
      }, 30000);
      waiting.set(requestId, { resolve: resolve, reject: reject, timer: timer });
      if (!sendFrame(item)) pendingSends.push(item);
    });
  }

  const api = {
    callbackId: token,
    sendMessage: sendMessage,
    setMessageHandler: function (func) {
      handler = typeof func === "function" ? func : null;
      if (handler) flushPending();
    },
    resize: function (width, height) {
      const content = document.getElementById("nimble-content");
      if (!content) return;
      if (width) {
        content.style.width = String(width);
        content.style.maxWidth = "none";
      }
      if (height) {
        content.style.minHeight = String(height);
        content.style.height = String(height);
      }
    },
    setFullscreen: function (enabled) {
      if (enabled) {
        const target = document.documentElement;
        if (target.requestFullscreen) target.requestFullscreen().catch(() => {});
      } else if (document.fullscreenElement) {
        document.exitFullscreen().catch(() => {});
      }
    },
    getConfig: function () {
      const content = document.getElementById("nimble-content");
      const rect = content ? content.getBoundingClientRect() : { width: 0, height: 0, left: 0, top: 0 };
      return {
        callbackId: token,
        width: rect.width,
        height: rect.height,
        x: rect.left,
        y: rect.top,
        fullscreen: !!document.fullscreenElement,
      };
    },
    close: function () {
      closeWindow(false);
    },
  };

  window.nimble = api;
  lastSeq = loadSeq();
  // client.js 在 <head> 执行，此时 #nimble-close 还不存在：用事件委托。
  document.addEventListener("click", function (event) {
    const target = event.target;
    if (target && target.closest && target.closest("#nimble-close")) {
      event.preventDefault();
      closeWindow(false);
    }
  });
  connect();
})();
