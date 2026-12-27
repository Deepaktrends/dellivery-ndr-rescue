const API_BASE = (import.meta.env.VITE_API_BASE_URL || "").replace(/\/$/, "");

async function request(path, options = {}) {
  const res = await fetch(`${API_BASE}${path}`, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });

  let data = null;
  const text = await res.text();
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { detail: text };
    }
  }

  if (!res.ok) {
    throw new Error(data?.detail || `Request failed (${res.status})`);
  }
  return data;
}

export const api = {
  listNdrs: (params = {}) => {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== "" && v !== null && v !== undefined) qs.set(k, String(v));
    });
    return request(`/api/ops/ndrs?${qs.toString()}`);
  },
  getShipment: (awb) => request(`/api/ops/shipments/${encodeURIComponent(awb)}`),
  startChat: (awb) =>
    request(`/api/ops/shipments/${encodeURIComponent(awb)}/start`, { method: "POST" }),
  takeover: (conversationId) =>
    request(`/api/ops/conversations/${encodeURIComponent(conversationId)}/takeover`, {
      method: "POST",
    }),
  opsReply: (conversationId, text) =>
    request(`/api/ops/conversations/${encodeURIComponent(conversationId)}/reply`, {
      method: "POST",
      body: JSON.stringify({ text }),
    }),
  resumeAi: (conversationId) =>
    request(`/api/ops/conversations/${encodeURIComponent(conversationId)}/resume`, {
      method: "POST",
    }),
  sendReminder: (conversationId) =>
    request(`/api/ops/conversations/${encodeURIComponent(conversationId)}/remind`, {
      method: "POST",
    }),
  getMetrics: () => request("/api/ops/metrics"),
  listBrands: () => request("/api/ops/brands"),
  saveBrand: (brand, body) =>
    request(`/api/ops/brands/${encodeURIComponent(brand)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  getChat: (token) => request(`/api/chat/${encodeURIComponent(token)}`),
  sendChatMessage: (token, text) =>
    request(`/api/chat/${encodeURIComponent(token)}/messages`, {
      method: "POST",
      body: JSON.stringify({ text }),
    }),
};
