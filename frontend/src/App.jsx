import { useEffect } from "react";
import OpsPage from "./OpsPage";
import ChatPage from "./ChatPage";

export default function App() {
  const path = window.location.pathname;
  const chatMatch = path.match(/^\/chat\/([^/]+)\/?$/);

  useEffect(() => {
    if (window.location.pathname === "/") {
      window.history.replaceState(null, "", "/ops");
    }
  }, []);

  if (chatMatch) {
    return <ChatPage token={decodeURIComponent(chatMatch[1])} />;
  }
  return <OpsPage />;
}
