"""Render untrusted brief text through a constrained text-only PDF template."""

from dataclasses import dataclass
from html import unescape
from importlib import resources
import re
from unicodedata import normalize
from urllib.parse import quote

from briefready.brief import client_brief_markdown, strip_attribution
from briefready.models import BriefVersionRecord

_WORKFLOW_NOTE = re.compile(
    r"(?:draft for review|(?:draft|validation|review) status:\s*"
    r"(?:unvalidated|validated|unreviewed|stale|out of date|generated draft)|"
    r"items marked to be confirmed remain open for discussion)\.?", re.I,
)
_EMPTY_FIELD = re.compile(r"(?:to be confirmed|not listed at the client's request|not provided|tbd)\.?", re.I)
_PLACEHOLDER_SUFFIX = re.compile(r":\s*to be confirmed\.?$", re.I)


@dataclass(frozen=True)
class PrintLine:
    kind: str
    text: str
    label: str = ""


def _plain(value: str) -> str:
    # Generated briefs escape Markdown punctuation. Jinja escapes the resulting
    # plain text again at the final HTML boundary, including owner-entered HTML.
    decoded = unescape(value).replace("—", "-").replace("–", "-").replace("‑", "-")
    return re.sub(r"\\([\\`*_{}\[\]()#+\-.!|])", r"\1", decoded).strip()


def printable_lines(markdown: str) -> list[PrintLine]:
    lines: list[PrintLine] = []
    before_sections = True
    current_section = ""
    for raw in markdown.splitlines():
        value = raw.strip()
        if not value:
            continue
        if value.startswith("# "):
            lines.append(PrintLine("title", _plain(value[2:])))
        elif value.startswith("## "):
            before_sections = False
            current_section = _plain(value[3:])
            lines.append(PrintLine("heading", _plain(value.lstrip("# "))))
        elif value.startswith("### "):
            before_sections = False
            lines.append(PrintLine("subheading", _plain(value[4:])))
        elif before_sections and re.match(r"^(Client|Contact|Prepared for|Date): ", value):
            label, _, text = value.partition(": ")
            lines.append(PrintLine("meta", _plain(text), label))
        elif current_section == "Project Contacts" and ": " in value and not value.startswith("- "):
            label, _, text = value.partition(": ")
            lines.append(PrintLine("contact", _plain(text), _plain(label)))
        elif value.startswith("- [ ] "):
            lines.append(PrintLine("item", "[ ] " + _plain(value[6:])))
        elif value.startswith("- "):
            lines.append(PrintLine("item", _plain(value[2:])))
        elif lines and lines[-1].kind == "title":
            lines.append(PrintLine("subtitle", _plain(value)))
        else:
            lines.append(PrintLine("paragraph", _plain(value)))
    return lines


def _pdf_lines(markdown: str) -> list[PrintLine]:
    lines = []
    for line in printable_lines(client_brief_markdown(markdown)):
        if line.kind in {"subtitle", "paragraph", "item"}:
            text = strip_attribution(line.text)
            if _WORKFLOW_NOTE.fullmatch(text):
                continue
            if line.kind == "item" and _PLACEHOLDER_SUFFIX.search(text):
                continue
            line = PrintLine(line.kind, text, line.label)
        if line.kind in {"meta", "contact", "item"} and _EMPTY_FIELD.fullmatch(line.text):
            continue
        lines.append(line)
    lines = [
        line for index, line in enumerate(lines)
        if line.kind not in {"heading", "subheading"} or (
            index + 1 < len(lines) and lines[index + 1].kind not in {"title", "heading"}
            and (line.kind != "subheading" or lines[index + 1].kind != "subheading")
        )
    ]
    if not lines or lines[0].kind != "title":
        return [PrintLine("title", "Project Brief"), *lines]
    if re.fullmatch(r"(?:(?:unvalidated|validated|stale) )?(?:project )?brief(?: draft)?",
                    lines[0].text, re.I):
        if len(lines) > 1 and lines[1].kind == "subtitle" and lines[1].text:
            return [PrintLine("title", lines[1].text), *lines[2:]]
        lines[0] = PrintLine("title", "Project Brief")
    return lines


def pdf_content_disposition(markdown: str, *, version: int | None = None) -> str:
    title = _pdf_lines(markdown)[0].text
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', " ", title)
    stem = " ".join(stem.split())[:100].strip(" .")
    name = f"{stem} - Project Brief" if stem and stem != "Project Brief" else "Project Brief"
    name += f" - v{version}.pdf" if version is not None else ".pdf"
    ascii_name = normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").strip(" .-")
    ascii_name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', " ", ascii_name)
    return f"""attachment; filename="{ascii_name}"; filename*=UTF-8''{quote(name, safe="")}"""


def render_brief_html(brief: BriefVersionRecord) -> str:
    from jinja2 import Environment, StrictUndefined, select_autoescape

    template_text = resources.files("briefready.templates").joinpath("brief.html").read_text(encoding="utf-8")
    environment = Environment(autoescape=select_autoescape(["html"]), undefined=StrictUndefined)
    lines = _pdf_lines(brief.content_markdown)
    return environment.from_string(template_text).render(lines=lines, title=lines[0].text)


def plain_brief_text(markdown: str) -> str:
    return "\n".join((f"- {line.text}" if line.kind == "item" else
                      f"{line.label}: {line.text}" if line.kind in {"meta", "contact"} else line.text)
                     for line in printable_lines(client_brief_markdown(markdown))) + "\n"


def render_brief_pdf(brief: BriefVersionRecord) -> bytes:
    from briefready.pdf_runtime import pdf_runtime

    with pdf_runtime():
        from weasyprint import HTML  # Keep native dependencies out of other API routes.

        def no_resources(url: str, *args, **kwargs):
            raise ValueError("External PDF resources are disabled")

        return HTML(string=render_brief_html(brief), url_fetcher=no_resources).write_pdf()
