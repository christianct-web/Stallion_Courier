import { clearSession, getSession } from "@/services/auth";

/** Sits in the page's own header, so it never covers a button. */
export function SignOut() {
  const user = getSession()?.user;
  return (
    <div style={{
      marginLeft: "auto", paddingLeft: 12, flexShrink: 0, display: "flex", alignItems: "center", gap: 9,
      font: "12px Inter, system-ui, sans-serif", color: "#B8C0CE",
    }}>
      {user && <span className="stallion-user">{user.name} · {user.role}</span>}
      <button onClick={() => { clearSession(); window.location.reload(); }} style={{
        border: "1px solid #2E3748", borderRadius: 3, padding: "6px 10px", cursor: "pointer",
        background: "transparent", color: "#fff", fontSize: 12, whiteSpace: "nowrap",
      }}>Sign out</button>
    </div>
  );
}
