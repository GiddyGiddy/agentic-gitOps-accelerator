#!/usr/bin/env python3
"""Generate docs/solution-architecture.svg, the architecture diagram shown in the README.

Standard library only. Run from anywhere:

    python docs/build_architecture_diagram.py

The layout is declared below as data (boxes, arrows, evidence chain), so a change to
the architecture is a small edit here followed by a rerun, not a hand edit of the SVG.
"""

import re
from pathlib import Path
from xml.sax.saxutils import escape

WIDTH, HEIGHT = 1760, 1290
OUTPUT = Path(__file__).with_name("solution-architecture.svg")
ICON_DIR = Path(__file__).with_name("icons")
ICON_SIZE = 40

PALETTE = {
    # kind: (fill, stroke, title colour)
    "impl": ("#e8f3fc", "#1769a8", "#0f2f4a"),
    "optional": ("#fff6e6", "#b27c26", "#5c3d08"),
    "external": ("#f1f5f9", "#64748b", "#1f2937"),
    "azure": ("#eef2ff", "#4f46e5", "#1e1b4b"),
    "data": ("#e6f6ec", "#2f855a", "#14532d"),
    "inactive": ("#f8fafc", "#94a3b8", "#475569"),
}
LINE, LINE_OPTIONAL = "#466a8a", "#b27c26"

out: list[str] = []
boxes: dict[str, tuple[int, int, int, int]] = {}


def add(markup: str) -> None:
    out.append(markup)


def icon(name: str, x: float, y: float, size: float, fill: str | None = None) -> None:
    """Inline an official icon from docs/icons, prefixing its ids so icons cannot collide.

    `fill` colours single-colour brand marks (their files carry no fill of their own).
    """
    source = (ICON_DIR / f"{name}.svg").read_text(encoding="utf-8")
    root = re.search(r"<svg\b[^>]*>", source).group(0)
    view_box = re.search(r'viewBox="([^"]+)"', root).group(1)
    namespaces = " ".join(re.findall(r'xmlns:\w+="[^"]+"', root))
    inner = source[source.index(root) + len(root):source.rindex("</svg>")]
    inner = re.sub(r"<!--.*?-->|<title>.*?</title>|<metadata\b.*?</metadata>|<sodipodi:namedview\b[^>]*/>", "", inner, flags=re.S)
    for identifier in set(re.findall(r'\bid="([^"]+)"', inner)):
        inner = inner.replace(f'id="{identifier}"', f'id="{name}-{identifier}"')
        inner = inner.replace(f"url(#{identifier})", f"url(#{name}-{identifier})")
        inner = inner.replace(f'href="#{identifier}"', f'href="#{name}-{identifier}"')
    if fill:
        inner = f'<g fill="{fill}">{inner}</g>'
    add(f'<svg x="{x:g}" y="{y:g}" width="{size:g}" height="{size:g}" viewBox="{view_box}" {namespaces}>{inner}</svg>')


def text(x, y, value, size=13, weight=400, fill="#334155", anchor="middle", extra="") -> None:
    add(f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{fill}" '
        f'text-anchor="{anchor}"{extra}>{escape(value)}</text>')


def group(x, y, w, h, label, fill="#f8fafc", stroke="#cbd5e1", icon_name=None) -> None:
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="14" fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>')
    if icon_name:
        icon(icon_name, x + 16, y + 6, 32)
    text(x + (58 if icon_name else 20), y + 28, label, size=13, weight=700, fill="#475569", anchor="start",
         extra=' letter-spacing="1.2"')


def box(key, x, y, w, h, title, lines=(), kind="impl", badge=None, dashed=False, icon_name=None, icon_fill=None) -> None:
    boxes[key] = (x, y, w, h)
    fill, stroke, title_colour = PALETTE[kind]
    dash = ' stroke-dasharray="7 5"' if dashed else ""
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="9" fill="{fill}" stroke="{stroke}" stroke-width="1.8"{dash}/>')
    centre = x + w / 2
    if icon_name:
        icon(icon_name, x + 14, y + h / 2 - ICON_SIZE / 2, ICON_SIZE, icon_fill)
        centre += (ICON_SIZE + 14) / 2
    text(centre, y + 28, title, size=15.5, weight=700, fill=title_colour)
    for index, line in enumerate(lines):
        text(centre, y + 52 + index * 20, line, size=12.5, fill="#475569")
    if badge:
        width = 14 + len(badge) * 6.6
        add(f'<rect x="{x + w - width - 8}" y="{y - 11}" width="{width}" height="20" rx="10" fill="#ffffff" '
            f'stroke="{stroke}" stroke-width="1.3"/>')
        text(x + w - width / 2 - 8, y + 3, badge, size=10.5, weight=700, fill=stroke, extra=' letter-spacing="0.6"')


def point(key, side, offset=0.5):
    x, y, w, h = boxes[key]
    return {"l": (x, y + h * offset), "r": (x + w, y + h * offset),
            "t": (x + w * offset, y), "b": (x + w * offset, y + h)}[side]


def path(points, optional=False, label=None, label_at=None, arrow=True, rotate=False) -> None:
    colour = LINE_OPTIONAL if optional else LINE
    d = "M" + " L".join(f"{px:g},{py:g}" for px, py in points)
    dash = ' stroke-dasharray="6 5"' if optional else ""
    marker = ' marker-end="url(#arrow-optional)"' if arrow and optional else (' marker-end="url(#arrow)"' if arrow else "")
    add(f'<path d="{d}" fill="none" stroke="{colour}" stroke-width="2"{dash}{marker} stroke-linejoin="round"/>')
    if label:
        lx, ly = label_at
        extra = f' transform="rotate(-90 {lx} {ly})"' if rotate else ""
        text(lx, ly, label, size=11, fill=colour, extra=extra)


def build() -> str:
    out.clear()
    boxes.clear()
    add(f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}" '
        'role="img" aria-labelledby="title description" font-family="Segoe UI, Arial, sans-serif">')
    add('<title id="title">GitOps agent control plane - solution architecture</title>')
    add('<desc id="description">GitHub and GitLab CI publish an image to Azure Container Registry and Harbor. An AKS control '
        'plane with an API and console, event worker, poller, query agent, traceability indexer, bundles and PostgreSQL '
        'verifies the evidence chain from Jira reference to merge request, commit, image digest, approved bundle, '
        'deployment and runtime observation. Argo CD is read only and syncs an idle runtime canary by manual action. Optional MCP read servers can replace direct client reads in the worker. '
        'Azure OpenAI classifies generic keywords and identifier kinds and comments on coded facts, labelled as commentary; it never sees identifier values. '
        'The query agent also explains unhealthy applications as incidents using Kubernetes event signals reduced to codes, and weighs rollout risk with a deterministic rubric that feeds an advisory pre-promotion check.</desc>')
    add('<defs>'
        f'<marker id="arrow" markerWidth="9" markerHeight="9" refX="8" refY="4.5" orient="auto" markerUnits="userSpaceOnUse">'
        f'<path d="M0 0 L9 4.5 L0 9 Z" fill="{LINE}"/></marker>'
        f'<marker id="arrow-optional" markerWidth="9" markerHeight="9" refX="8" refY="4.5" orient="auto" markerUnits="userSpaceOnUse">'
        f'<path d="M0 0 L9 4.5 L0 9 Z" fill="{LINE_OPTIONAL}"/></marker></defs>')
    add(f'<rect width="{WIDTH}" height="{HEIGHT}" fill="#ffffff"/>')
    text(WIDTH / 2, 46, "GitOps Agent Control Plane", size=28, weight=700, fill="#0f172a")
    text(WIDTH / 2, 74, "Solution architecture: delivery pipeline, control plane and the evidence chain it verifies "
         "(staging prototype)", size=14.5, fill="#64748b")

    # Source and delivery
    group(30, 100, 360, 750, "SOURCE AND DELIVERY")
    box("github", 60, 150, 300, 96, "GitHub", ["Source repository", "Actions: tests, image, digest evidence"], "external",
        icon_name="github", icon_fill="#181717")
    box("acr", 60, 290, 300, 84, "Azure Container Registry", ["Image tagged by commit SHA", "Pulled by AKS"], "azure", icon_name="azure-container-registry")
    box("gitlab", 60, 420, 300, 110, "GitLab (pull mirror)",
        ["MRs and approvals", "Jobs: publish_image, publish_chart,", "deploy_release_staging (manual)"], "external", icon_name="gitlab", icon_fill="#FC6D26")
    box("runner", 60, 580, 300, 90, "Publisher runner VM", ["Dedicated, started on demand", "Image copy ACR to Harbor by digest"],
        "optional", badge="ON DEMAND", icon_name="azure-virtual-machine")
    box("harbor", 60, 720, 300, 84, "Harbor", ["Image copy and chart OCI", "Digests verified at indexing"], "external", icon_name="harbor")
    path([point("github", "b"), point("acr", "t")], label="image and digest evidence", label_at=(292, 273))
    path([(60, 198), (44, 198), (44, 475), (60, 475)], label="pull mirror", label_at=(40, 340), rotate=True)
    path([(360, 332), (378, 332), (378, 625), (360, 625)], label="pull by digest", label_at=(374, 578), rotate=True)
    path([point("gitlab", "b"), point("runner", "t")], label="publish jobs", label_at=(262, 561))
    path([point("runner", "b"), point("harbor", "t")], label="copy by digest", label_at=(270, 711))

    # Control plane on AKS
    group(450, 100, 800, 830, "AZURE KUBERNETES SERVICE - gitops-staging (Helm, no cluster write access)",
          fill="#f3f8fd", stroke="#9cc3e6", icon_name="azure-kubernetes-service")
    box("worker", 480, 150, 340, 110, "Event worker", ["Inbox, audit ledger, LangGraph checkpoints", "Dispatch by event kind"])
    box("api", 860, 150, 360, 110, "FastAPI API and console",
        ["Webhooks, queries, bundles, rollback", "Entra sign-in, CSRF, verified approver"])
    box("poller", 480, 300, 180, 96, "GitLab poller", ["MRs, tags, jobs", "Instead of webhooks"], "optional", badge="OPTIONAL")
    box("routing", 680, 300, 240, 96, "Routing agent", ["MR diff against rules", "Advisory, not a merge gate"])
    box("query", 950, 300, 270, 96, "Query agent", ["Trace, triage, risk and pre-promotion check", "Model: keywords, never values"])
    box("indexer", 480, 450, 320, 120, "Traceability indexer",
        ["Verifies jobs, commits, Harbor digests", "MRs, approvals, change size and areas", "Deployment evidence and claims"],
        "data", badge="OPT-IN")
    box("bundles", 840, 450, 380, 120, "Release bundles and rollback",
        ["Approved snapshots with fingerprint", "Human approval in the console", "Draft rollback MR only"],
        "optional", badge="OPT-IN")
    box("preflight", 480, 620, 180, 96, "Preflight, promotion", ["Helm CLI, wave helper", "CI only, not wired"],
        "inactive", badge="NOT WIRED", dashed=True)
    box("mcp", 680, 620, 200, 96, "MCP read servers", ["Worker reads GitLab, Argo CD", "Only when MCP mode is on"],
        "optional", badge="OPTIONAL")
    box("reconcile", 900, 620, 320, 96, "Reconciliation agent",
        ["Deploy CSV against Argo CD state", "Revision and runtime image claims"])
    path([point("reconcile", "l", 0.5), point("mcp", "r", 0.5)], optional=True)
    box("postgres", 480, 780, 740, 110, "PostgreSQL", ["Inbox, audit ledger, checkpoints", "MRs and approvals, image and chart builds, "
        "bundles, deployments and claims", "Staging: in-cluster, test-only instance"], "data", icon_name="postgresql", icon_fill="#4169E1")
    path([point("worker", "b", 0.56), (670, 450)])  # dispatch to the indexer
    path([point("worker", "b", 0.9), (point("worker", "b", 0.9)[0], 285), (point("routing", "t")[0], 285), point("routing", "t")])
    path([point("api", "b", 0.3), point("query", "t", 0.3)])
    # state buses into PostgreSQL
    path([(480, 205), (466, 205), (466, 835), (480, 835)], label="events and evidence", label_at=(462, 742), rotate=True)
    path([(480, 510), (466, 510)], arrow=False)
    path([(1220, 375), (1236, 375), (1236, 835), (1220, 835)], label="queries and bundles", label_at=(1244, 600), rotate=True)
    path([(1220, 510), (1236, 510)], arrow=False)
    path([(1220, 668), (1236, 668)], arrow=False)
    # external reads
    path([(360, 455), (420, 455), (420, 348), (480, 348)], optional=True)
    path([(360, 762), (408, 762), (408, 545), (480, 545)], optional=True)

    # Operators, identity, observed environment
    group(1280, 100, 450, 830, "OPERATORS, IDENTITY AND OBSERVED ENVIRONMENT")
    box("operator", 1310, 150, 390, 84, "Release operator", ["Queries, reviews and approves bundles", "Reads evidence in the console"], "external", icon_name="azure-users")
    box("entra", 1310, 262, 390, 70, "Microsoft Entra ID", ["Sign-in and approver identity"], "azure", icon_name="microsoft-entra-id")
    box("openai", 1310, 360, 390, 84, "Azure OpenAI", ["Intent from keywords and identifier kinds", "Cited commentary on coded facts only"], "azure", icon_name="azure-openai")
    box("vault", 1310, 472, 390, 70, "Azure Key Vault", ["GitLab, Harbor and Argo CD secrets via CSI mount"], "azure", icon_name="azure-key-vault")
    box("argocd", 1310, 620, 390, 96, "Argo CD (read-only reader)",
        ["Application helix-staging", "Config revision and resource tree"], "external", icon_name="argo-cd")
    box("canary", 1310, 770, 390, 100, "Runtime canary (argocd-observed)",
        ["Idle pod, image pinned by digest", "Synced by manual action, not the control plane"], "external", icon_name="kubernetes-pod")
    path([(1310, 205), point("api", "r", 0.5)])
    path([(1220, 325), (1290, 325), (1290, 402), (1310, 402)], optional=True)
    path([point("reconcile", "r", 0.5), (1310, 668)], optional=True)
    path([point("argocd", "b"), point("canary", "t")], label="manual sync of one approved commit", label_at=(1610, 748))

    # Evidence chain
    add('<rect x="30" y="960" width="1700" height="236" rx="14" fill="#f0fdf4" stroke="#86c9a0" stroke-width="1.5"/>')
    text(50, 990, "EVIDENCE CHAIN JOINED BY THE QUERY AGENT (each link: verified, claimed, unknown or conflicting)",
         size=13, weight=700, fill="#166534", anchor="start", extra=' letter-spacing="1.2"')
    chain = [
        ("Jira reference", "Text match only", "optional"),
        ("Merge request", "GitLab API: merge and approval", "impl"),
        ("Source commit", "Full SHA on the project branch", "impl"),
        ("Image digest", "GitHub evidence and Harbor", "impl"),
        ("Approved bundle", "Fingerprint and console approval", "impl"),
        ("Deployment", "Evidence artifact and Argo revision", "impl"),
        ("Runtime", "Pod image digest, else unknown", "data"),
    ]
    chip_w, gap, start_x, chip_y = 205, 36, 62, 1020
    for index, (title, detail, kind) in enumerate(chain):
        x = start_x + index * (chip_w + gap)
        fill, stroke, colour = PALETTE[kind]
        add(f'<rect x="{x}" y="{chip_y}" width="{chip_w}" height="86" rx="10" fill="{fill}" stroke="{stroke}" stroke-width="1.8"/>')
        text(x + chip_w / 2, chip_y + 33, title, size=15.5, weight=700, fill=colour)
        text(x + chip_w / 2, chip_y + 58, detail, size=11.5, fill="#475569")
        if index:
            add(f'<path d="M{x - gap + 4},{chip_y + 43} L{x - 5},{chip_y + 43}" stroke="{LINE}" stroke-width="2" '
                'marker-end="url(#arrow)"/>')
    text(WIDTH / 2, 1146, "An overall verified answer needs every link required for the question to be verified. "
         "Missing data stays unknown; it is never reported as verified or as no.", size=13.5, weight=600, fill="#166534")
    text(WIDTH / 2, 1172, "Selectors are full SHAs, image digests, MR numbers, Jira IDs and environments. Tags and short SHAs never match alone.",
         size=12.5, fill="#475569")

    # Legend and safety note
    add('<rect x="30" y="1214" width="18" height="18" rx="4" fill="#e8f3fc" stroke="#1769a8" stroke-width="1.8"/>')
    text(56, 1228, "Implemented in code", size=12, anchor="start")
    add('<rect x="230" y="1214" width="18" height="18" rx="4" fill="#fff6e6" stroke="#b27c26" stroke-width="1.8"/>')
    text(256, 1228, "Optional, on demand or needs setup", size=12, anchor="start")
    add('<rect x="500" y="1214" width="18" height="18" rx="4" fill="#e6f6ec" stroke="#2f855a" stroke-width="1.8"/>')
    text(526, 1228, "Evidence and state", size=12, anchor="start")
    add(f'<path d="M690,1223 L730,1223" stroke="{LINE_OPTIONAL}" stroke-width="2" stroke-dasharray="6 5" marker-end="url(#arrow-optional)"/>')
    text(740, 1228, "Read-only observation", size=12, anchor="start")
    text(30, 1262, "Safety: no automatic promotion, merge or deploy. Bundle approval is a human act; rollback only drafts a GitLab "
         "merge request. This is not a signed attestation.", size=12.5, weight=600, fill="#9a3412", anchor="start")
    add("</svg>")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    OUTPUT.write_text(build(), encoding="utf-8")
    print(f"Wrote {OUTPUT}")
