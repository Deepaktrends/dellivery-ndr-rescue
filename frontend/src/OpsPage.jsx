import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";

const ALL_ACTIONS = ["reattempt", "address_update", "prepaid", "rto"];
const ALL_LANGUAGES = ["en", "hinglish", "hi", "ta"];
const PAGE_SIZE = 50;
const TERMINAL_STATUSES = new Set([
  "OPTED_OUT",
  "RESOLVED",
  "CLOSED_RTO",
  "CLOSED_ABUSIVE",
]);

function statusBadgeClass(status) {
  switch (status) {
    case "RESOLVED":
      return "badge b-green";
    case "CLOSED_RTO":
    case "OPTED_OUT":
    case "CLOSED_ABUSIVE":
      return "badge b-red";
    case "HUMAN_REQUESTED":
    case "HUMAN_CONTROLLED":
      return "badge b-amber";
    case "AWAITING_CONFIRMATION":
      return "badge b-purple";
    case "ACTIVE":
      return "badge b-blue";
    default:
      return "badge b-gray";
  }
}

function formatDuration(sec) {
  if (sec === null || sec === undefined) return "—";
  if (sec < 60) return `${Math.round(sec)}s`;
  const mins = Math.floor(sec / 60);
  const rem = Math.round(sec % 60);
  return `${mins}m ${rem}s`;
}

function formatInr(val) {
  if (val === null || val === undefined) return "—";
  return `₹${Number(val).toFixed(4)}`;
}

function formatTime(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleString("en-IN", {
      hour: "2-digit",
      minute: "2-digit",
      day: "2-digit",
      month: "short",
    });
  } catch {
    return iso;
  }
}

function formatDynamicValue(val) {
  if (val === null || val === undefined || val === "") return "—";
  if (typeof val === "boolean") return val ? "Yes" : "No";
  if (typeof val === "object") return JSON.stringify(val);
  return String(val);
}

function DynamicKeyValue({ data }) {
  const entries = Object.entries(data || {});
  if (entries.length === 0) {
    return <div style={{ color: "#64748b" }}>No details available.</div>;
  }
  return (
    <div className="kv-grid">
      {entries.map(([key, val]) => (
        <div key={key} style={{ display: "contents" }}>
          <div className="kv-key">{key.replace(/_/g, " ")}</div>
          <div className="kv-val">{formatDynamicValue(val)}</div>
        </div>
      ))}
    </div>
  );
}

export default function OpsPage() {
  const [metrics, setMetrics] = useState(null);
  const [ndrs, setNdrs] = useState([]);
  const [filterMeta, setFilterMeta] = useState({
    brands: [],
    reason_codes: [],
    statuses: [],
  });
  const [filters, setFilters] = useState({
    search: "",
    status: "",
    reason_code: "",
    brand: "",
    city: "",
  });
  const [offset, setOffset] = useState(0);

  const [selectedAwb, setSelectedAwb] = useState(null);
  const [detail, setDetail] = useState(null);
  const [tab, setTab] = useState("chat");
  const [replyText, setReplyText] = useState("");
  const [chatLink, setChatLink] = useState("");
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState(false);
  const [loadingList, setLoadingList] = useState(true);
  const [error, setError] = useState("");

  const [showBrands, setShowBrands] = useState(false);
  const [brandConfigs, setBrandConfigs] = useState([]);
  const [brandForm, setBrandForm] = useState({
    brand: "",
    tone: "friendly",
    allowed_actions: [...ALL_ACTIONS],
    languages: [...ALL_LANGUAGES],
  });

  const pollInFlightRef = useRef(false);
  const selectedAwbRef = useRef(selectedAwb);
  selectedAwbRef.current = selectedAwb;

  const loadMetrics = useCallback(async () => {
    const data = await api.getMetrics();
    setMetrics(data);
  }, []);

  const loadNdrs = useCallback(async () => {
    const data = await api.listNdrs({ ...filters, limit: PAGE_SIZE, offset });
    const rows = data.items || [];
    setNdrs(rows);
    if (data.filters) setFilterMeta(data.filters);

    // Keep the detail panel useful on first load and after filters change.
    const selectedStillVisible = rows.some((row) => row.awb === selectedAwbRef.current);
    if (!selectedStillVisible) {
      const nextAwb = rows[0]?.awb || null;
      selectedAwbRef.current = nextAwb;
      setSelectedAwb(nextAwb);
      if (!nextAwb) setDetail(null);
    }
  }, [filters, offset]);

  const loadDetail = useCallback(async (awb) => {
    if (!awb) return;
    const data = await api.getShipment(awb);
    if (selectedAwbRef.current === awb) {
      setDetail(data);
    }
  }, []);

  const refreshAll = useCallback(
    async ({ silent = false, force = false } = {}) => {
      if (pollInFlightRef.current && !force) return;
      pollInFlightRef.current = true;
      try {
        const tasks = [loadMetrics(), loadNdrs()];
        if (selectedAwb) tasks.push(loadDetail(selectedAwb));
        await Promise.all(tasks);
        if (!silent) setError("");
      } catch (err) {
        setError(err.message);
      } finally {
        pollInFlightRef.current = false;
        setLoadingList(false);
      }
    },
    [loadMetrics, loadNdrs, loadDetail, selectedAwb]
  );

  useEffect(() => {
    refreshAll({ force: true });
  }, [refreshAll]);

  // Safe 3-second polling: refreshes NDR table, metrics, and selected shipment detail;
  // pauses when tab is hidden and prevents overlapping requests.
  useEffect(() => {
    const tick = () => {
      if (document.hidden) return;
      refreshAll({ silent: true });
    };
    const id = setInterval(tick, 3000);
    const onVisibility = () => {
      if (!document.hidden) refreshAll({ silent: true });
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      clearInterval(id);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [refreshAll]);

  function updateFilter(key, value) {
    setOffset(0);
    setFilters((f) => ({ ...f, [key]: value }));
  }

  async function runAction(fn) {
    setBusy(true);
    setError("");
    try {
      await fn();
      await refreshAll({ force: true });
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleOpenAsCustomer() {
    if (!selectedAwb) return;
    // Open tab synchronously on click to prevent browser popup blocking
    const popup = window.open("", "_blank");
    if (popup) {
      try {
        popup.opener = null;
        popup.document.title = "Opening customer chat...";
        popup.document.body.innerHTML =
          "<p style='font-family:system-ui,sans-serif;padding:24px;color:#334155'>Starting simulated WhatsApp chat...</p>";
      } catch {
        // ignore
      }
    }

    setBusy(true);
    setError("");
    setCopied(false);
    try {
      const res = await api.startChat(selectedAwb);
      const url = `${window.location.origin}${res.chat_path}`;
      setChatLink(url);
      if (popup && !popup.closed) {
        popup.location.href = url;
      }
      await refreshAll({ force: true });
    } catch (err) {
      if (popup && !popup.closed) popup.close();
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleSendReply(e) {
    e.preventDefault();
    const convId = detail?.conversation?.id;
    if (!convId || !replyText.trim()) return;
    const text = replyText.trim();
    setReplyText("");
    setBusy(true);
    setError("");
    try {
      await api.opsReply(convId, text);
      await refreshAll({ force: true });
    } catch (err) {
      setReplyText(text);
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function openBrandsModal() {
    setShowBrands(true);
    setError("");
    try {
      const res = await api.listBrands();
      const list = res.brands || [];
      setBrandConfigs(list);
      const defaultBrand = list[0]?.brand || filterMeta.brands?.[0] || "";
      if (defaultBrand) selectBrandForEdit(defaultBrand, list);
    } catch (err) {
      setError(err.message);
    }
  }

  function selectBrandForEdit(name, existingList = brandConfigs) {
    const match = existingList.find((b) => b.brand === name);
    setBrandForm(
      match
        ? {
            brand: match.brand,
            tone: match.tone,
            allowed_actions: [...match.allowed_actions],
            languages: [...match.languages],
          }
        : {
            brand: name,
            tone: "friendly",
            allowed_actions: [...ALL_ACTIONS],
            languages: [...ALL_LANGUAGES],
          }
    );
  }

  async function handleSaveBrand(e) {
    e.preventDefault();
    if (!brandForm.brand.trim()) return;
    setBusy(true);
    setError("");
    try {
      await api.saveBrand(brandForm.brand.trim(), {
        tone: brandForm.tone,
        allowed_actions: brandForm.allowed_actions,
        languages: brandForm.languages,
      });
      const res = await api.listBrands();
      setBrandConfigs(res.brands || []);
      setShowBrands(false);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  const conv = detail?.conversation;
  const isTerminal = conv ? TERMINAL_STATUSES.has(conv.status) : false;
  const outcomeEntries = Object.entries(metrics?.outcome_breakdown || {});

  return (
    <div className="ops-shell">
      <header className="ops-header">
        <div>
          <h1>Dellivery NDR Rescue — Ops Console</h1>
          <div className="subtitle">
            Tenant: {metrics?.tenant_id || "—"} • Live AI recovery, Human Takeover &amp; audit trail
          </div>
        </div>
        <div className="header-actions">
          <button className="btn btn-dark" onClick={openBrandsModal}>
            Brand Configs
          </button>
          <button className="btn btn-dark" onClick={() => refreshAll({ force: true })}>
            Refresh
          </button>
        </div>
      </header>

      <section className="page-intro">
        <div>
          <div className="page-eyebrow"><span className="live-dot" /> OPERATIONS / DELIVERY RECOVERY</div>
          <h2>Delivery exception overview</h2>
          <p>Monitor at-risk shipments, recover failed deliveries and keep every customer interaction visible.</p>
        </div>
        <div className="sync-note"><span className="live-dot" /> Live sync <strong>every 3 seconds</strong></div>
      </section>

      <section className="metrics-grid">
        <div className="metric-card">
          <div className="metric-label">Total NDRs</div>
          <div className="metric-value">{metrics?.total_ndrs ?? "—"}</div>
        </div>
        <div className="metric-card">
          <div className="metric-label">Contacted</div>
          <div className="metric-value">{metrics?.contacted ?? "—"}</div>
        </div>
        <div className="metric-card">
          <div className="metric-label">Resolved</div>
          <div className="metric-value">{metrics?.resolved ?? "—"}</div>
        </div>
        <div className="metric-card">
  <div className="metric-label">Rescheduled</div>
  <div className="metric-value">
    {metrics?.rescheduled ?? "—"}
  </div>
</div>
        <div className="metric-card">
          <div className="metric-label">Rescued</div>
          <div className="metric-value">
            {metrics ? `${metrics.rescued} (${metrics.rescued_pct}%)` : "—"}
          </div>
        </div>
        <div className="metric-card">
          <div className="metric-label">Human Queue</div>
          <div className="metric-value">{metrics?.human_queue ?? "—"}</div>
        </div>
        <div className="metric-card">
          <div className="metric-label">Avg Resolve Time</div>
          <div className="metric-value">{formatDuration(metrics?.avg_time_to_resolve_sec)}</div>
        </div>
        <div className="metric-card">
          <div className="metric-label">AI Cost / Rescue</div>
          <div className="metric-value">{formatInr(metrics?.cost_per_rescue_inr)}</div>
          <div className="metric-sub">Total: {formatInr(metrics?.total_cost_inr)}</div>
        </div>
      </section>

      {outcomeEntries.length > 0 && (
        <div className="outcome-strip">
          <span>Outcomes:</span>
          {outcomeEntries.map(([k, v]) => (
            <span key={k} className="outcome-chip">
              {k}: <strong>{v}</strong>
            </span>
          ))}
        </div>
      )}

      <section className="filters-bar">
        <input
          type="search"
          placeholder="Search AWB, NDR ID, or Brand..."
          value={filters.search}
          onChange={(e) => updateFilter("search", e.target.value)}
        />
        <select
          value={filters.status}
          onChange={(e) => updateFilter("status", e.target.value)}
        >
          <option value="">All Statuses</option>
          {(filterMeta.statuses || []).map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
        <select
          value={filters.reason_code}
          onChange={(e) => updateFilter("reason_code", e.target.value)}
        >
          <option value="">All Reasons</option>
          {(filterMeta.reason_codes || []).map((r) => (
            <option key={r} value={r}>
              {r}
            </option>
          ))}
        </select>
        <select
          value={filters.brand}
          onChange={(e) => updateFilter("brand", e.target.value)}
        >
          <option value="">All Brands</option>
          {(filterMeta.brands || []).map((b) => (
            <option key={b} value={b}>
              {b}
            </option>
          ))}
        </select>
        <input
          type="text"
          placeholder="City filter..."
          style={{ width: 130 }}
          value={filters.city}
          onChange={(e) => updateFilter("city", e.target.value)}
        />
      </section>

      {error && <div className="error-banner">{error}</div>}

      <main className="ops-main">
        <div className="panel queue-panel">
          <div className="queue-head">
            <div>
              <h2>Delivery exception queue</h2>
              <p>Prioritised shipments requiring recovery</p>
            </div>
            <span className="queue-count">{metrics?.total_ndrs ?? 0} records</span>
          </div>
          <div className="panel-scroll">
            <table className="ndr-table">
              <thead>
                <tr>
                  <th>AWB</th>
                  <th>Brand / City</th>
                  <th>Reason / Attempt</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {loadingList ? (
                  <tr>
                    <td colSpan={4} className="empty-state">
                      Loading NDR events...
                    </td>
                  </tr>
                ) : ndrs.length === 0 ? (
                  <tr>
                    <td colSpan={4} className="empty-state">
                      No NDR events match your filters.
                    </td>
                  </tr>
                ) : (
                  ndrs.map((row) => (
                    <tr
                      key={`${row.ndr_id}-${row.awb}`}
                      className={selectedAwb === row.awb ? "selected" : ""}
                      onClick={() => {
                        setSelectedAwb(row.awb);
                        setChatLink("");
                        setCopied(false);
                        setTab("chat");
                      }}
                    >
                      <td>
                        <div className="mono">{row.awb}</div>
                        <div style={{ fontSize: 11, color: "#64748b" }}>
                          {row.payment_mode}
                          {row.cod_amount ? ` • ₹${row.cod_amount}` : ""}
                        </div>
                      </td>
                      <td>
                        <div>{row.brand || "—"}</div>
                        <div style={{ fontSize: 11, color: "#64748b" }}>{row.city || "—"}</div>
                      </td>
                      <td>
                        <div style={{ fontSize: 12 }}>{row.reason_code}</div>
                        <div style={{ fontSize: 11, color: "#64748b" }}>
                          Attempt #{row.attempt_no ?? "—"} • {row.preferred_language}
                        </div>
                      </td>
                      <td>
                        <span className={statusBadgeClass(row.status)}>{row.status}</span>
                        {row.outcome && (
                          <div style={{ fontSize: 11, color: "#64748b", marginTop: 2 }}>
                            {row.outcome}
                          </div>
                        )}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
          <div className="pager-bar">
            <span>
              Showing {ndrs.length} rows (offset {offset})
            </span>
            <div className="pager-actions">
              <button
                className="btn"
                style={{ padding: "4px 9px", fontSize: 12 }}
                disabled={offset === 0}
                onClick={() => setOffset((o) => Math.max(0, o - PAGE_SIZE))}
              >
                Prev
              </button>
              <button
                className="btn"
                style={{ padding: "4px 9px", fontSize: 12 }}
                disabled={ndrs.length < PAGE_SIZE}
                onClick={() => setOffset((o) => o + PAGE_SIZE)}
              >
                Next
              </button>
            </div>
          </div>
        </div>

        <div className="panel">
          {!detail ? (
            <div className="empty-state detail-empty">
              <div className="empty-art">↗</div>
              <h3>{ndrs.length ? "Select a shipment" : "No shipments in this view"}</h3>
              <p>{ndrs.length
                ? "Choose a row from the recovery queue to inspect its delivery history, conversation and next actions."
                : "No NDR events match the current filters. Try clearing a filter or searching another AWB."}</p>
            </div>
          ) : (
            <>
              <div className="detail-header">
                <div className="detail-title-row">
                  <div>
                    <div className="mono" style={{ fontSize: 15, fontWeight: 700 }}>
                      {detail.shipment.awb}
                    </div>
                    <div className="detail-meta">
                      <span>{detail.shipment.brand || "—"}</span>
                      <span>{detail.shipment.address?.city || "—"}</span>
                      <span>
                        {detail.shipment.payment_mode}
                        {detail.shipment.cod_amount ? ` ₹${detail.shipment.cod_amount}` : ""}
                      </span>
                      <span>{detail.ndr?.reason_code || "—"}</span>
                    </div>
                  </div>
                  <span className={statusBadgeClass(conv?.status || "UNCONTACTED")}>
                    {conv?.status || "UNCONTACTED"}
                  </span>
                </div>

                <div className="detail-actions">
                  <button
                    className="btn btn-primary"
                    disabled={busy}
                    onClick={handleOpenAsCustomer}
                  >
                    Open as Customer ↗
                  </button>
                  {conv && !isTerminal && conv.status !== "HUMAN_CONTROLLED" && (
                    <button
                      className="btn btn-warn"
                      disabled={busy}
                      onClick={() => runAction(() => api.takeover(conv.id))}
                    >
                      Take Over (Pause AI)
                    </button>
                  )}
                  {conv &&
                    (conv.status === "HUMAN_CONTROLLED" || conv.status === "HUMAN_REQUESTED") && (
                      <button
                        className="btn"
                        disabled={busy}
                        onClick={() => runAction(() => api.resumeAi(conv.id))}
                      >
                        Resume AI
                      </button>
                    )}
                  {conv && !isTerminal && (
                    <button
                      className="btn"
                      disabled={busy || conv.reminder_sent}
                      onClick={() => runAction(() => api.sendReminder(conv.id))}
                    >
                      {conv.reminder_sent ? "Reminder Sent (1/1)" : "Send Reminder (0/1)"}
                    </button>
                  )}
                </div>

                {chatLink && (
                  <div className="chat-link-box">
                    <a href={chatLink} target="_blank" rel="noreferrer">
                      {chatLink}
                    </a>
                    <button
                      className="btn"
                      style={{ padding: "3px 8px", fontSize: 11 }}
                      onClick={() => {
                        navigator.clipboard?.writeText(chatLink);
                        setCopied(true);
                      }}
                    >
                      {copied ? "Copied" : "Copy"}
                    </button>
                  </div>
                )}
              </div>

              <div className="tabs">
                <button
                  className={`tab-btn ${tab === "chat" ? "active" : ""}`}
                  onClick={() => setTab("chat")}
                >
                  Conversation ({detail.messages.length})
                </button>
                <button
                  className={`tab-btn ${tab === "timeline" ? "active" : ""}`}
                  onClick={() => setTab("timeline")}
                >
                  Timeline ({detail.timeline.length})
                </button>
                <button
                  className={`tab-btn ${tab === "tms" ? "active" : ""}`}
                  onClick={() => setTab("tms")}
                >
                  TMS Ops ({detail.tms_operations.length})
                </button>
                <button
                  className={`tab-btn ${tab === "info" ? "active" : ""}`}
                  onClick={() => setTab("info")}
                >
                  Shipment Info
                </button>
              </div>

              <div className="panel-scroll">
                {tab === "chat" && (
                  <div className="ops-msg-list">
                    {detail.messages.length === 0 ? (
                      <div className="empty-state">
                        No conversation yet. Click <strong>Open as Customer</strong> above to send
                        the opening WhatsApp message.
                      </div>
                    ) : (
                      detail.messages.map((m) => (
                        <div key={m.id} className={`ops-msg ${m.sender}`}>
                          <div className="ops-msg-head">
                            <span>{m.sender}</span>
                            <span>{formatTime(m.created_at)}</span>
                          </div>
                          <div>{m.text}</div>
                          {m.redacted_text && m.redacted_text !== m.text && (
                            <div style={{ fontSize: 11, color: "#64748b", marginTop: 4 }}>
                              <strong>Redacted log:</strong> {m.redacted_text}
                            </div>
                          )}
                          {(m.decision_trace || m.cost_inr !== null) && (
                            <div className="trace-line">
                              {m.decision_trace?.layer && (
                                <span className="trace-chip">{m.decision_trace.layer}</span>
                              )}
                              {m.decision_trace?.intent && (
                                <span className="trace-chip">
                                  intent: {m.decision_trace.intent}
                                </span>
                              )}
                              {m.decision_trace?.guardrail && (
                                <span className="trace-chip">
                                  guardrail: {m.decision_trace.guardrail}
                                </span>
                              )}
                              {m.decision_trace?.tms_status && (
                                <span className="trace-chip">
                                  tms: {m.decision_trace.tms_status}
                                </span>
                              )}
                              {m.prompt_tokens !== null && (
                                <span className="trace-chip">
                                  tok: {m.prompt_tokens}/{m.completion_tokens}
                                </span>
                              )}
                              {m.cost_inr !== null && (
                                <span className="trace-chip">{formatInr(m.cost_inr)}</span>
                              )}
                            </div>
                          )}
                        </div>
                      ))
                    )}
                  </div>
                )}

                {tab === "timeline" && (
                  <div className="ops-msg-list">
                    {detail.timeline.length === 0 ? (
                      <div className="empty-state">No timeline events recorded yet.</div>
                    ) : (
                      detail.timeline.map((ev) => (
                        <div key={ev.id} className="timeline-item">
                          <div style={{ display: "flex", justifyContent: "space-between" }}>
                            <strong className="mono">{ev.event_type}</strong>
                            <span style={{ color: "#64748b" }}>{formatTime(ev.created_at)}</span>
                          </div>
                          <div style={{ marginTop: 4 }}>{ev.summary}</div>
                        </div>
                      ))
                    )}
                  </div>
                )}

                {tab === "tms" && (
                  <div className="ops-msg-list">
                    {detail.tms_operations.length === 0 ? (
                      <div className="empty-state">No TMS write-back operations yet.</div>
                    ) : (
                      detail.tms_operations.map((op) => (
                        <div key={op.id} className="op-card">
                          <div style={{ display: "flex", justifyContent: "space-between" }}>
                            <strong>{op.action_type}</strong>
                            <span
                              className={
                                op.status === "CONFIRMED" ? "badge b-green" : "badge b-amber"
                              }
                            >
                              {op.status}
                            </span>
                          </div>
                          <div className="mono" style={{ marginTop: 4, color: "#475569" }}>
                            key: {op.idempotency_key} • attempts: {op.attempts}
                          </div>
                          {op.last_error && (
                            <div style={{ color: "#dc2626", marginTop: 4 }}>
                              error: {op.last_error}
                            </div>
                          )}
                          <pre>{JSON.stringify(op.payload, null, 2)}</pre>
                        </div>
                      ))
                    )}
                  </div>
                )}

                {tab === "info" && (
                  <div className="ops-msg-list">
                    <div className="info-section">
                      <h3>Shipment &amp; NDR</h3>
                      <DynamicKeyValue
                        data={{
                          awb: detail.shipment.awb,
                          brand: detail.shipment.brand,
                          payment_mode: detail.shipment.payment_mode,
                          cod_amount:
                            detail.shipment.cod_amount !== null
                              ? `₹${detail.shipment.cod_amount}`
                              : "—",
                          ndr_id: detail.ndr?.ndr_id,
                          reason_code: detail.ndr?.reason_code,
                          courier_remark: detail.ndr?.courier_remark,
                          attempt_no: detail.ndr?.attempt_no,
                          attempted_at: detail.ndr?.attempted_at,
                        }}
                      />
                    </div>

                    <div className="info-section">
                      <h3>Customer</h3>
                      <DynamicKeyValue data={detail.shipment.customer} />
                    </div>

                    <div className="info-section">
                      <h3>Delivery Address</h3>
                      <DynamicKeyValue data={detail.shipment.address} />
                    </div>

                    <div className="info-section">
                      <h3>Items ({(detail.shipment.items || []).length})</h3>
                      {!detail.shipment.items || detail.shipment.items.length === 0 ? (
                        <div style={{ color: "#64748b" }}>No item details recorded.</div>
                      ) : (
                        detail.shipment.items.map((item, idx) => (
                          <div key={idx} className="item-card">
                            {typeof item === "object" && item !== null ? (
                              <DynamicKeyValue data={item} />
                            ) : (
                              <div>{String(item)}</div>
                            )}
                          </div>
                        ))
                      )}
                    </div>
                  </div>
                )}
              </div>

              {tab === "chat" && conv && (
                <form className="ops-reply-box" onSubmit={handleSendReply}>
                  <input
                    type="text"
                    disabled={busy || isTerminal}
                    placeholder={
                      conv.status === "OPTED_OUT"
                        ? "Customer opted out (STOP) — messaging blocked"
                        : isTerminal
                          ? `Conversation closed (${conv.status}) — manual replies disabled`
                          : "Send manual operator reply (auto-pauses AI)..."
                    }
                    value={replyText}
                    onChange={(e) => setReplyText(e.target.value)}
                  />
                  <button
                    className="btn btn-primary"
                    type="submit"
                    disabled={busy || isTerminal || !replyText.trim()}
                  >
                    Reply
                  </button>
                </form>
              )}
            </>
          )}
        </div>
      </main>

      {showBrands && (
        <div className="modal-backdrop" onClick={() => setShowBrands(false)}>
          <div className="modal-card" onClick={(e) => e.stopPropagation()}>
            <h2>Brand Configuration</h2>
            <form onSubmit={handleSaveBrand}>
              <div className="form-field">
                <label>Brand</label>
                <select
                  value={brandForm.brand}
                  onChange={(e) => selectBrandForEdit(e.target.value)}
                >
                  <option value="">Select brand...</option>
                  {Array.from(
                    new Set([...(filterMeta.brands || []), ...brandConfigs.map((b) => b.brand)])
                  ).map((b) => (
                    <option key={b} value={b}>
                      {b}
                    </option>
                  ))}
                </select>
              </div>
              <div className="form-field">
                <label>Tone</label>
                <select
                  value={brandForm.tone}
                  onChange={(e) => setBrandForm((f) => ({ ...f, tone: e.target.value }))}
                >
                  <option value="friendly">friendly</option>
                  <option value="formal">formal</option>
                  <option value="concise">concise</option>
                </select>
              </div>
              <div className="form-field">
                <label>Allowed Actions (STOP / abuse / handoff are always enforced)</label>
                <div className="checkbox-row">
                  {ALL_ACTIONS.map((act) => (
                    <label key={act}>
                      <input
                        type="checkbox"
                        checked={brandForm.allowed_actions.includes(act)}
                        onChange={(e) =>
                          setBrandForm((f) => ({
                            ...f,
                            allowed_actions: e.target.checked
                              ? [...f.allowed_actions, act]
                              : f.allowed_actions.filter((x) => x !== act),
                          }))
                        }
                      />
                      {act}
                    </label>
                  ))}
                </div>
              </div>
              <div className="form-field">
                <label>Supported Languages</label>
                <div className="checkbox-row">
                  {ALL_LANGUAGES.map((lang) => (
                    <label key={lang}>
                      <input
                        type="checkbox"
                        checked={brandForm.languages.includes(lang)}
                        onChange={(e) =>
                          setBrandForm((f) => ({
                            ...f,
                            languages: e.target.checked
                              ? [...f.languages, lang]
                              : f.languages.filter((x) => x !== lang),
                          }))
                        }
                      />
                      {lang}
                    </label>
                  ))}
                </div>
              </div>
              <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 14 }}>
                <button type="button" className="btn" onClick={() => setShowBrands(false)}>
                  Cancel
                </button>
                <button
                  type="submit"
                  className="btn btn-primary"
                  disabled={busy || !brandForm.brand}
                >
                  Save Brand Config
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
