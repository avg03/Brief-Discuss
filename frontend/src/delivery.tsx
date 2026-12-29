import { useEffect, useState } from "react";
import type { Access, Brief, BriefVersion, SharedBrief } from "./api";
import { projectApi, request } from "./api";
import { Badge, BrandIdentity, BriefContent, briefText, Icon, Notice } from "./components";

export function download(file: Blob, filename: string) {
  const url = URL.createObjectURL(file);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
export function Delivery({ brief, busy, pdf, exportBrief, previewPdf, copy, openScope }: {
  brief: Brief; busy: boolean; pdf: File | null;
  exportBrief: (kind: "pdf" | "text") => void;
  previewPdf: () => void; copy: (value: string) => void;
  openScope?: { count: number; review: () => void };
}) {
  const [pdfUrl, setPdfUrl] = useState("");
  const finalized = brief.validation_status === "validated" && brief.review_status === "finalized_draft";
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
        <div><h2 id="brief-result-heading" tabIndex={-1}>Project brief</h2><p>Version {brief.version} · {finalized
          ? (brief.incomplete ? "Finalized with open items" : "Finalized") : brief.incomplete ? "Incomplete draft" : "Draft"}</p></div>
      </div>
      <div className="actions">
        {openScope && <button type="button" onClick={openScope.review}>
          Review {openScope.count} open scope {openScope.count === 1 ? "item" : "items"}
        </button>}
        <button className="primary" disabled={busy} onClick={() => exportBrief("pdf")}>Download PDF</button>
      </div>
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

type VersionPage = { versions: BriefVersion[]; next_before: number | null };
type VersionDetail = BriefVersion & { content_markdown: string };
const auditLabels = { validated: "Verified snapshot", unverified: "No verified audit", mismatch: "Audit mismatch" };
function versionLabel(version: BriefVersion) {
  const review = version.review_status === "finalized_draft" ? "Finalized" :
    version.review_status === "reviewed_draft" ? "Reviewed draft" : "Draft";
  return [version.historical ? "Historical" : "Latest", review, auditLabels[version.audit_status],
    ...(version.incomplete ? ["Open items"] : [])].join(" · ");
}

export function BriefHistory({ access, projectVersion }: { access: Access; projectVersion: number }) {
  const [open, setOpen] = useState(false);
  const [before, setBefore] = useState<number | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [page, setPage] = useState<VersionPage | null>(null);
  const [detail, setDetail] = useState<VersionDetail | null>(null);
  const [listError, setListError] = useState("");
  const [detailError, setDetailError] = useState("");
  const [downloading, setDownloading] = useState(false);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setPage(null); setListError("");
    const path = before === null ? "/brief/versions" : `/brief/versions?before=${before}`;
    projectApi(access)<VersionPage>(path, { signal: controller.signal }).then(
      result => { if (!controller.signal.aborted) setPage(result); },
      error => { if (!controller.signal.aborted) setListError(error.message); },
    );
    return () => controller.abort();
  }, [access, before, open, projectVersion]);

  useEffect(() => {
    if (!open || selected === null) return;
    const controller = new AbortController();
    setDetail(null); setDetailError("");
    projectApi(access)<VersionDetail>(`/brief/versions/${selected}`, { signal: controller.signal }).then(
      result => { if (!controller.signal.aborted) setDetail(result); },
      error => { if (!controller.signal.aborted) setDetailError(error.message); },
    );
    return () => controller.abort();
  }, [access, open, projectVersion, selected]);

  async function exportVersion(version: BriefVersion, kind: "text" | "pdf") {
    setDownloading(true); setDetailError("");
    try {
      const mode = version.audit_status === "validated" && version.review_status === "finalized_draft" ? "?mode=final" : "";
      const file = await projectApi(access)<File>(`/brief/versions/${version.version}/${kind}${mode}`, { file: true });
      download(file, file.name || `BriefReady-v${version.version}.${kind === "text" ? "txt" : "pdf"}`);
    } catch (error) {
      setDetailError(error instanceof Error ? error.message : "Could not download this version.");
    } finally {
      setDownloading(false);
    }
  }

  return <details className="disclosure stack compact" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Brief version history</summary>
    {open && <div className="stack compact">
      <Notice message={listError} error/>
      {!page && !listError && <p role="status">Loading versions…</p>}
      {page?.versions.length === 0 && <p className="muted">No versions on this page.</p>}
      {page && <ul className="stack compact">{page.versions.map(version => <li className="actions" key={version.version}>
        <button type="button" aria-pressed={selected === version.version} onClick={() => setSelected(version.version)}>
          Open version {version.version}
        </button>
        <span>{versionLabel(version)}</span>
        <time className="muted small" dateTime={version.created_at}>{new Date(version.created_at).toLocaleDateString()}</time>
      </li>)}</ul>}
      <div className="actions">
        {before !== null && <button type="button" onClick={() => setBefore(null)}>Latest versions</button>}
        {page?.next_before != null && <button type="button" onClick={() => setBefore(page.next_before)}>Older versions</button>}
      </div>
      <Notice message={detailError} error/>
      {selected !== null && !detail && !detailError && <p role="status">Opening version {selected}…</p>}
      {detail && <section className="stack compact" aria-label={`Brief version ${detail.version}`}>
        <h2>Version {detail.version}</h2>
        <p>{versionLabel(detail)}</p>
        <div className="actions">
          <button type="button" disabled={downloading} onClick={() => void exportVersion(detail, "text")}>Download version text</button>
          <button type="button" disabled={downloading} onClick={() => void exportVersion(detail, "pdf")}>Download version PDF</button>
        </div>
        <BriefContent markdown={detail.content_markdown}/>
      </section>}
    </div>}
  </details>;
}

export function ShareView({ id, logout }: { id: string; logout: () => void }) {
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
  return <main className="shared-page"><header className="actions spread">
    <BrandIdentity href="/"/>
    <button className="quiet" type="button" onClick={logout}>Sign out</button>
  </header>
    <p className="eyebrow">Shared brief · Read only</p><h1>Project brief</h1>
    <Notice message={error} error />
    {!error && !brief && <p role="status">Opening brief…</p>}
    {brief && <div className="card item-card"><div className="actions"><Badge value={brief.review_status}/>{brief.incomplete && <Badge value="incomplete"/>}<p className="muted">Version {brief.brief_version}</p></div><BriefContent markdown={brief.content_markdown}/></div>}
  </main>;
}
