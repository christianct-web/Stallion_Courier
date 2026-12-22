import type { ReadOutcome } from "@/services/stallionApi";

/** What a partial read missed. Paper styling, for the upload and review pages. */
export function ReadProblems({ outcome }: { outcome: ReadOutcome }) {
  return (
    <div style={{
      padding: "10px 14px", marginBottom: 14, background: "#FEF3DC", border: "1px solid #D4A020",
      borderRadius: 3, fontFamily: "'Fraunces', serif", fontSize: 13, color: "#2C2820", lineHeight: 1.45,
    }}>
      <strong>Read in part. Check these against the documents:</strong>
      <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
        {outcome.problems.map(p => (
          <li key={p.label}>{p.label}{p.detail ? `: ${p.detail}` : ""}</li>
        ))}
      </ul>
    </div>
  );
}
