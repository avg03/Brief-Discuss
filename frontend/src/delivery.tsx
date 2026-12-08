import { useEffect, useState } from "react";
import type { Brief, SharedBrief } from "./api";
import { request } from "./api";
import { Badge, BriefContent, briefText, Icon, Notice } from "./components";

export function download(file: Blob, filename: string) {
  const url = URL.createObjectURL(file);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
export function Delivery({ brief, busy, pdf, exportBrief, previewPdf, copy }: {
  brief: Brief; busy: boolean; pdf: File | null;
  exportBrief: (kind: "pdf" | "text") => void;
  previewPdf: () => void; copy: (value: string) => void;
}) {
  const [pdfUrl, setPdfUrl] = useState("");
  useEffect(() => {
    if (!pdf) {
      setPdfUrl("");
      return;
    }
    const url = URL.createObjectURL(pdf);
    setPdfUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [pdf]);

  return <section className="card item-card stack elevated">
    <div className="actions spread">
      <div className="card-title"><span className="tile"><Icon name="file"/></span>
        <div><h2 id="brief-result-heading" tabIndex={-1}>Project brief</h2><p>Version {brief.version} · {brief.incomplete ? "Incomplete draft" : "Draft"}</p></div>
      </div>
      <button className="primary" disabled={busy} onClick={() => pdf ? download(pdf, pdf.name || "Project Brief.pdf") : exportBrief("pdf")}>Download PDF</button>
    </div>
    {pdfUrl ? <div className="pdf-viewer"><iframe title="Project brief PDF preview" src={pdfUrl}/></div> :
      <button disabled={busy} onClick={previewPdf}>Preview PDF</button>}
    <div className="actions">
      <button disabled={busy} onClick={() => copy(briefText(brief.content_markdown))}>Copy brief</button>
      <button disabled={busy} onClick={() => exportBrief("text")}>Download text</button>
    </div>
    <details className="disclosure"><summary>Read brief as text</summary><BriefContent markdown={brief.content_markdown}/></details>
  </section>;
}

export function ShareView({ id }: { id: string }) {
  const [brief, setBrief] = useState<SharedBrief | null>(null);
  const [error, setError] = useState("");
  const [token, setToken] = useState(() => location.hash.slice(1));
  useEffect(() => {
    const onHashChange = () => setToken(location.hash.slice(1));
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);
  useEffect(() => {
    let active = true;
    setBrief(null);
    setError("");
    if (!token) { setError("This link is missing its share token."); return; }
    request<SharedBrief>(`/api/shares/${encodeURIComponent(id)}`, { headers: { "X-Share-Token": token } }).then(
      value => { if (active) setBrief(value); },
      () => { if (active) setError("Could not open this brief. The link may have been revoked, or the API may be unavailable."); },
    );
    return () => { active = false; };
  }, [id, token]);
  return <main className="shared-page"><a className="brand" href="/"><span className="brand-mark"><Icon name="file"/></span>BriefReady</a>
    <p className="eyebrow">Shared brief · Read only</p><h1>Project brief</h1>
    <Notice message={error} error />
    {!error && !brief && <p role="status">Opening brief…</p>}
    {brief && <div className="card item-card"><div className="actions"><Badge value={brief.review_status}/>{brief.incomplete && <Badge value="incomplete"/>}<p className="muted">Version {brief.brief_version}</p></div><BriefContent markdown={brief.content_markdown}/></div>}
  </main>;
}
