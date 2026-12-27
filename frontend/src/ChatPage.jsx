import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";

const TERMINAL_STATUSES = new Set([
  "OPTED_OUT",
  "RESOLVED",
  "CLOSED_RTO",
  "CLOSED_ABUSIVE",
]);

function formatClock(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleTimeString("en-IN", {
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "";
  }
}

export default function ChatPage({ token }) {
  const [chat, setChat] = useState(null);
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [optimisticMessage, setOptimisticMessage] = useState(null);
  const [error, setError] = useState("");
  const bottomRef = useRef(null);
  const lastCountRef = useRef(0);
  const pollInFlightRef = useRef(false);

  const loadChat = useCallback(
    async ({ force = false } = {}) => {
      if (pollInFlightRef.current && !force) return;
      pollInFlightRef.current = true;
      try {
        const data = await api.getChat(token);
        setChat(data);
        setOptimisticMessage((pending) => {
          if (!pending) return null;
          const saved = (data.messages || []).some(
            (message) =>
              message.sender === "customer" &&
              message.text === pending.text &&
              (!message.created_at || new Date(message.created_at).getTime() >= pending.createdAt - 5000)
          );
          return saved ? null : pending;
        });
        setError("");
      } catch (err) {
        setError(err.message);
      } finally {
        pollInFlightRef.current = false;
      }
    },
    [token]
  );

  // Safe 2-second polling: pauses on hidden tabs and prevents overlapping requests
  useEffect(() => {
    loadChat({ force: true });
    const id = setInterval(() => {
      if (document.hidden) return;
      loadChat();
    }, 2000);
    const onVisibility = () => {
      if (!document.hidden) loadChat();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      clearInterval(id);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [loadChat]);

  useEffect(() => {
    const count = chat?.messages?.length || 0;
    if (count > lastCountRef.current || optimisticMessage || sending) {
      bottomRef.current?.scrollIntoView({ behavior: "smooth" });
    }
    lastCountRef.current = count;
  }, [chat?.messages?.length, optimisticMessage, sending]);

  async function handleSend(e) {
    e.preventDefault();
    if (!text.trim() || sending) return;
    const msg = text.trim();
    const createdAt = Date.now();
    setText("");
    setSending(true);
    setError("");
    setOptimisticMessage({
      id: `local-${createdAt}`,
      text: msg,
      createdAt,
      created_at: new Date(createdAt).toISOString(),
      sender: "customer",
    });

    let postCompleted = false;
    try {
      await api.sendChatMessage(token, msg);
      postCompleted = true;
      const freshChat = await api.getChat(token);
      setChat(freshChat);
      setOptimisticMessage(null);
    } catch (err) {
      if (!postCompleted) {
        setText(msg);
        setOptimisticMessage(null);
        setError(err.message || "Message could not be sent. Please try again.");
      } else {
        // The server accepted the message; keep its bubble until polling syncs.
        setError("Message sent. Conversation refresh is taking longer than expected.");
      }
    } finally {
      setSending(false);
    }
  }

  const isClosed = chat ? TERMINAL_STATUSES.has(chat.status) : false;
  const isHumanPaused = chat?.status === "HUMAN_CONTROLLED" || chat?.status === "HUMAN_REQUESTED";
  const savedMessages = chat?.messages || [];
  const optimisticAlreadySaved = optimisticMessage && savedMessages.some(
    (message) =>
      message.sender === "customer" &&
      message.text === optimisticMessage.text &&
      (!message.created_at || new Date(message.created_at).getTime() >= optimisticMessage.createdAt - 5000)
  );
  const visibleMessages = optimisticMessage && !optimisticAlreadySaved
    ? [...savedMessages, optimisticMessage]
    : savedMessages;
  const showTyping =
    sending &&
    !isHumanPaused &&
    !isClosed &&
    optimisticMessage?.text.trim().toUpperCase() !== "STOP";

  return (
    <div className="chat-page">
      <div className="chat-frame">
        <header className="wa-header">
          <div>
            <div className="wa-title">{chat?.brand || "Dellivery"} Support</div>
            <div className="wa-sub">
              {chat ? `AWB ${chat.awb} • ${chat.status}` : "Connecting..."}
            </div>
          </div>
          <div style={{ fontSize: 11, color: "#a7f3d0" }}>Simulated WhatsApp</div>
        </header>

        {error && <div className="wa-banner error">{error}</div>}

        {chat?.status === "OPTED_OUT" && (
          <div className="wa-banner closed">
            You opted out (STOP). No further messages will be sent.
          </div>
        )}
        {chat?.status === "HUMAN_CONTROLLED" && (
          <div className="wa-banner">
            You are chatting with a support specialist (AI paused).
          </div>
        )}
        {chat?.status === "HUMAN_REQUESTED" && (
          <div className="wa-banner">
            Support team notified — waiting for an operator to reply.
          </div>
        )}
        {chat && isClosed && chat.status !== "OPTED_OUT" && (
          <div className="wa-banner closed">Conversation closed ({chat.status}).</div>
        )}

        <div className="wa-messages">
          {!chat && !error && <div className="empty-state">Loading conversation...</div>}
          {visibleMessages.map((m) => {
            const isOut = m.sender === "customer";
            const label =
              m.sender === "human_ops"
                ? "Support Specialist"
                : m.sender === "agent"
                  ? "Delivery Assistant"
                  : null;
            return (
              <div key={m.id} className={`wa-bubble ${isOut ? "out" : "in"}`}>
                {label && <div className="wa-sender">{label}</div>}
                <div>{m.text}</div>
                <div className="wa-time">
                  {formatClock(m.created_at)}

                </div>
              </div>
            );
          })}
          {showTyping && (
            <div className="wa-bubble in wa-typing" aria-live="polite" aria-label="Delivery assistant is typing">
              <div className="wa-sender">Delivery Assistant</div>
              <div className="wa-typing-row">
                <span />
                <span />
                <span />
                <small>Typing…</small>
              </div>
            </div>
          )}
          <div ref={bottomRef} />
        </div>

        <form className="wa-composer" onSubmit={handleSend}>
          <input
            type="text"
            disabled={!chat || sending || isClosed}
            placeholder={
              isClosed
                ? "Chat closed"
                : "Type a message (English, Hinglish, Hindi, Tamil, or STOP)..."
            }
            value={text}
            onChange={(e) => setText(e.target.value)}
          />
          <button
            className="wa-send"
            type="submit"
            disabled={!chat || sending || isClosed || !text.trim()}
          >
            {sending ? "..." : "Send"}
          </button>
        </form>
      </div>
    </div>
  );
}
