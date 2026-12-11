"""Markdown knowledge-base reader/writer.

Two input shapes are supported and always produce the same node dict:

* an entry with YAML frontmatter (deterministic — this is what ``infra_upsert``
  writes), and
* a legacy free-form entry (our own registry today): id/kind from the folder and
  filename, then regex heuristics for IPs, ports, systemd units, VMIDs, the
  management method and the known-pitfall bullet.

Writes are atomic and never truncate the runbook prose: the frontmatter block is
merged in place and the body below it is preserved byte for byte.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Optional

FOLDERS = {"servers": "server", "services": "service", "projects": "project"}
KIND_PREFIX = {"server": "srv", "service": "svc", "project": "proj", "vm": "vm", "lxc": "lxc", "container": "ct", "agent": "agent", "inference": "svc"}
KIND_STRATUM = {
    "server": 1,
    "network": 1,
    "vm": 2,
    "lxc": 2,
    # A container is a workload, not compute: it belongs beside the services it
    # backs, drawn with its own silhouette.
    "container": 3,
    "service": 3,
    "inference": 3,
    "project": 3,
    "agent": 4,
    "model_endpoint": 4,
    "cron": 4,
}

# Visual kinds: the registry's `kind` decides the silhouette, so a Docker workload
# should not look like a bare systemd service and a model server should not look
# like either. These are inferred from what the entry says about itself.
_CONTAINER_MANAGERS = re.compile(r"\b(?:docker|docker-compose|compose|podman|containerd|k3s|k8s|kubernetes)\b", re.I)
_INFERENCE_MARKERS = re.compile(
    r"(?:llama[-_ ]?server|llama\.cpp|llama-cpp|llamafile|vllm|ollama|sglang|tensorrt|trt[-_ ]?llm"
    r"|text-generation-inference|\btgi\b|koboldcpp|localai|lmstudio|lm\s?studio|mlx-lm|exllama|vllm-openai)",
    re.I,
)
# A control plane for models is not itself a model server.
_INFERENCE_CONTROL_WORDS = re.compile(r"(?:dashboard|control|proxy|metrics|shim|router|monitor|playbook)", re.I)


# A probe that speaks the OpenAI-compatible model API means the entry IS a model
# server, whatever its label says: "flash-8 (Dipa's fedora box)" is llama.cpp on
# Dipa's box, and drawing it as a generic service buries half the inference fleet
# in the service terrace.
_INFERENCE_PROBE_RE = re.compile(r"/v1/(?:models|completions|chat/completions|embeddings)\b", re.I)


def _runtime_kind(
    kind: str,
    managed: Optional[str],
    label: str,
    unit: Optional[str],
    node_id: str,
    probe: Optional[str] = None,
) -> str:
    """Return the kind used for drawing: container / inference / unchanged."""
    if kind not in {"service", "container", "model_endpoint"}:
        return kind
    haystack = " ".join(str(part) for part in (label, unit, node_id) if part)
    control_plane = bool(_INFERENCE_CONTROL_WORDS.search(str(label or "")))
    if _INFERENCE_MARKERS.search(haystack) and not control_plane:
        return "inference"
    if probe and _INFERENCE_PROBE_RE.search(str(probe)) and not control_plane:
        return "inference"
    if _CONTAINER_MANAGERS.search(str(managed or "")):
        return "container"
    return kind

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.S)
_PRIVATE_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})\b"
)
_TAILNET_IP_RE = re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[0-1]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")
_UNIT_RE = re.compile(r"\b([A-Za-z0-9@._-]+\.service)\b")
_VMID_RE = re.compile(r"\b(?:VM|LXC|CT|guest)\s*#?\s*(\d{3,4})\b", re.I)
# Deliberately strict: a bare ":8000" in prose is usually a timestamp ("12:02")
# or a heading, so ports only come from an address, a tcp suffix or a label.
_PORT_RES = (
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}:(\d{2,5})\b"),
    re.compile(r"\blocalhost:(\d{2,5})\b", re.I),
    re.compile(r"\b[A-Za-z0-9][A-Za-z0-9.-]*\.(?:local|lan|dev|com|net|org|io|edu):(\d{2,5})\b", re.I),
    re.compile(r"\b(\d{2,5})/tcp\b", re.I),
    re.compile(r"\bport\s*(?:number)?\s*[:=]?\s*(\d{2,5})\b", re.I),
    re.compile(r"\blistens?\s+on\s+(?:port\s+)?(\d{2,5})\b", re.I),
    re.compile(r"^\s*[-*]?\s*(?:\*\*)?ports?(?:\*\*)?\s*:\s*\**\s*(\d{2,5})\b", re.I),
    re.compile(r"^\s*\|\s*(?:port|listen)\s*\|\s*(\d{2,5})\b", re.I),
)
_MANAGED_RES = (
    (re.compile(r"systemctl\s+--user|systemd\s*-{0,2}\s*user", re.I), "systemd-user"),
    (re.compile(r"\bsystemctl\b|\bsystemd\b", re.I), "systemd-system"),
    (re.compile(r"docker[ -]?compose|podman[ -]?compose", re.I), "docker-compose"),
    (re.compile(r"llama-dashboard\s+Control|llama-ctl", re.I), "llama-control"),
    (re.compile(r"\b(?:qm|pct|pvesh)\b", re.I), "proxmox"),
)
_REMOVED_RE = re.compile(r"\b(REMOVED|DECOMMISSIONED|DEPRECATED|RETIRED|GONE|SUPERSEDED|MERGED\s+INTO)\b", re.I)
_PITFALL_HEADING_RE = re.compile(r"^#{2,6}\s*(pitfalls?|gotchas?|caveats?|important|warnings?|do not|don't)\b", re.I)
_BOLD_RULE_RE = re.compile(r"^\s*(?:[-*]\s*)?\*\*(never|do not|don't|always|must)\b.*?\*\*", re.I)


def _first_ip(body: str, skip: Optional[set[str]] = None) -> Optional[str]:
    """First usable private IPv4 in the entry head (title/table), else anywhere in the body.

    Network/broadcast addresses (``x.x.x.0`` / ``x.x.x.255``) are skipped: registry
    prose names subnets far more often than it names a host by such an address.
    ``skip`` drops addresses explicitly owned by another registry entry — prose
    mentions peers/targets/relays constantly (2026-11-23: inference-27b carried a
    k2-primary sentence's IP; 2026-12-01: an adopt_live entry inherited the DOWN
    mirror-target's address because it simply appeared first in the runbook).
    """
    head = "\n".join(body.splitlines()[:30])
    for candidate in (head, body):
        for match in _PRIVATE_IP_RE.finditer(candidate):
            ip = match.group(0)
            if ip.rsplit(".", 1)[-1] in {"0", "255"}:
                continue
            if skip and ip in skip:
                continue
            return ip
    return None


def _clean_label(text: str) -> str:
    cleaned = re.sub(r"`([^`]*)`", r"\1", text)
    cleaned = re.sub(r"\s*[—–]\s*", " — ", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip(" *#")


def _now_est() -> str:
    try:
        from zoneinfo import ZoneInfo

        return _dt.datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M %Z")
    except Exception:  # pragma: no cover
        return _dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def _parse_scalar(val: str) -> Any:
    val = val.strip()
    if not val or val in {"~", "null", "None"}:
        return None
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in inner.split(",") if part.strip()]
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if val.lower() in {"true", "yes", "on"}:
        return True
    if val.lower() in {"false", "no", "off"}:
        return False
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    return val


def load_yaml(text: str) -> dict[str, Any]:
    """Parse frontmatter with the same YAML policy Hermes uses (ruamel, safe)."""
    if not text.strip():
        return {}
    try:
        from ruamel.yaml import YAML

        yaml = YAML(typ="safe", pure=True)
        data = yaml.load(text)
        return data if isinstance(data, dict) else {}
    except Exception:
        pass
    try:  # pragma: no cover - second opinion for odd documents
        import yaml as _pyyaml

        data = _pyyaml.safe_load(text)
        return data if isinstance(data, dict) else {}
    except Exception:
        pass
    out: dict[str, Any] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or ":" not in s:
            continue
        k, _, v = s.partition(":")
        key = k.strip()
        if key:
            out[key] = _parse_scalar(v)
    return out


def dump_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(dump_scalar(item) for item in value) + "]"
    text = str(value)
    if text == "" or re.search(r"^[\s\-?:,\[\]{}#&*!|>'\"%@`]|:\s|\s#", text) or text.lower() in {
        "yes", "no", "on", "off", "true", "false", "null", "~",
    }:
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


FRONTMATTER_ORDER = (
    "id", "kind", "label", "parent_id", "host_ip", "tailnet_ip", "vmid", "ports",
    "managed_by", "systemd_unit", "project_path", "probe", "recovery_cmd",
    "auto_heal_policy", "depends_on", "status", "aliases", "credentials", "pitfalls",
    "verified_at",
)


def render_frontmatter(meta: dict[str, Any]) -> str:
    keys = [k for k in FRONTMATTER_ORDER if meta.get(k) not in (None, "", [])]
    keys += [k for k in meta if k not in FRONTMATTER_ORDER and meta.get(k) not in (None, "", [])]
    lines = ["---"]
    for key in keys:
        lines.append(f"{key}: {dump_scalar(meta[key])}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def split_frontmatter(text: str) -> tuple[dict[str, Any], str, str]:
    """Return ``(frontmatter_dict, raw_frontmatter, body)``."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, "", text
    raw = match.group(0)
    body = text[len(raw):]
    return load_yaml(match.group(1)), raw, body


def slug_for(kind: str, stem: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")
    prefix = KIND_PREFIX.get(kind, "node")
    return cleaned if cleaned.startswith(f"{prefix}-") else f"{prefix}-{cleaned}"


def file_for(root: Path, kind: str, node_id: str) -> Path:
    folder = {
        "server": "servers",
        "vm": "servers",
        "lxc": "servers",
        "service": "services",
        "container": "services",
        "inference": "services",
        "project": "projects",
    }.get(kind, "services")
    stem = node_id
    for prefix in KIND_PREFIX.values():
        if stem.startswith(f"{prefix}-"):
            stem = stem[len(prefix) + 1:]
            break
    return root / folder / f"{stem}.md"


# A node id becomes a path component, so it is validated against the same shape
# the registry uses everywhere else before any write touches the filesystem.
NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def validate_node_id(node_id: str) -> str:
    """Return *node_id* if it is a safe path component, else raise ``ValueError``."""
    text = str(node_id or "").strip()
    if not NODE_ID_RE.fullmatch(text) or ".." in text:
        raise ValueError(
            f"invalid node_id {node_id!r}: use 1-64 characters of [a-z0-9._-], "
            "starting with a letter or digit"
        )
    return text


def entry_path(root: Path, kind: str, node_id: str) -> Path:
    """Resolve the entry file for *node_id* and prove it stays inside *root*.

    Every write goes through here: a node id is caller-supplied, and a value
    like ``../../etc/passwd`` would otherwise land outside the registry.
    """
    root = Path(root).resolve()
    path = file_for(root, kind, validate_node_id(node_id)).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        raise ValueError(f"refusing to write outside the registry: {node_id!r}") from None
    return path


def _clean_pitfall(text: str) -> str:
    cleaned = re.sub(r"^\s*(?:[-*+]|\d+\.)\s+", "", text.strip())
    cleaned = cleaned.replace("**", "").replace("__", "")
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def extract_pitfalls(body: str, limit: int = 400) -> str:
    collected: list[str] = []
    in_section = False
    for line in body.splitlines():
        if _PITFALL_HEADING_RE.match(line.strip()):
            in_section = True
            continue
        if in_section and line.startswith("#"):
            in_section = False
        stripped = line.strip()
        if in_section and stripped.startswith(("-", "*")) and len(collected) < 6:
            collected.append(_clean_pitfall(stripped))
        elif _BOLD_RULE_RE.match(stripped) and len(collected) < 6:
            collected.append(_clean_pitfall(stripped))
        if sum(len(c) for c in collected) > limit:
            break
    return "; ".join(item for item in collected if item)[:limit]


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _infer_recovery(meta: dict[str, Any], body: str) -> tuple[Optional[str], str]:
    """Return ``(recovery_cmd, auto_heal_policy)`` derived from registry metadata."""
    explicit = str(meta.get("recovery_cmd") or "").strip() or None
    policy = str(meta.get("auto_heal_policy") or "inherit").strip().lower()
    if policy not in {"inherit", "auto", "playbook_only", "notify_only", "off"}:
        policy = "inherit"
    if explicit:
        return explicit, policy
    managed = str(meta.get("managed_by") or "").strip().lower()
    unit = str(meta.get("systemd_unit") or "").strip()
    if managed in {"systemd-user", "systemd"} and unit:
        return f"systemctl --user restart {unit}", policy
    if managed in {"systemd-system", "system"} and unit:
        return f"systemctl restart {unit}", policy
    if managed == "docker-compose" and re.search(r"compose", body, re.I):
        return None, policy  # needs a compose dir; agent handles it
    if managed == "llama-control":
        return None, "playbook_only" if policy == "inherit" else policy
    return None, policy


_OWNED_IP_CACHE: dict[str, tuple[Any, dict[str, str]]] = {}


def _explicitly_owned_ips(root: Path, node_id: str) -> dict[str, str]:
    """ip -> owning node_id for every IP declared in some entry's frontmatter.

    Powers the prose-IP guard in ``parse_entry``: an IP another node explicitly
    declares is never this entry's address just because it appears first in this
    runbook's text. Cached per registry root, keyed by (file count, newest
    mtime) so a write invalidates it without a full rescan every parse.
    """
    root = Path(root)
    try:
        files = [p for sub in FOLDERS for p in (root / sub).glob("*.md")]
        sig = (len(files), max((p.stat().st_mtime for p in files), default=0.0))
    except OSError:
        return {}
    cached = _OWNED_IP_CACHE.get(str(root))
    if cached and cached[0] == sig:
        return cached[1]
    owners: dict[str, str] = {}
    for entry in files:
        try:
            meta, _raw, _body = split_frontmatter(entry.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        owner = str(meta.get("id") or "").strip()
        if owner == node_id:
            continue
        for key in ("host_ip", "tailnet_ip"):
            value = str(meta.get(key) or "").strip()
            if value:
                owners.setdefault(value, owner)
    _OWNED_IP_CACHE[str(root)] = (sig, owners)
    return owners


def parse_entry(path: Path, root: Path, kind_hint: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Parse one Markdown entry into the normalized doc-node shape (or None)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    folder = path.parent.name.lower()
    kind = kind_hint or FOLDERS.get(folder) or "service"
    meta, _raw, body = split_frontmatter(text)

    stem = path.stem
    node_id = str(meta.get("id") or "").strip() or slug_for(kind, stem)
    label = str(meta.get("label") or meta.get("title") or "").strip()
    if not label:
        heading = re.search(r"^#\s+(.+)$", body, re.M)
        label = heading.group(1).strip() if heading else stem.replace("-", " ").title()
    label = _clean_label(label) or node_id

    head = "\n".join(body.splitlines()[:15])
    status = str(meta.get("status") or "").strip().lower()
    if not status:
        # Only the title (or an explicit status line) retires an entry. Prose
        # that mentions "removed" — a decommissioned front-end, an old route —
        # must not turn a live service into a removed one.
        title = re.search(r"^#\s+(.+)$", body, re.M)
        title_text = title.group(1) if title else ""
        first_para = next(
            (line.strip() for line in body.splitlines() if line.strip() and not line.lstrip().startswith("#")),
            "",
        )
        retired = bool(_REMOVED_RE.search(title_text)) or bool(
            re.match(
                r"^\**\s*(?:status|state)\s*\**\s*:?\s*\**\s*(?:removed|decommissioned|retired|relocated|superseded|inactive)\b",
                first_para,
                re.I,
            )
        )
        status = "removed" if retired else "active"

    base_kind = str(meta.get("kind") or kind)
    is_project = base_kind == "project"

    # A server that declares tailnet_ip and NO host_ip is tailnet-only (a box with no
    # LAN presence): the body's first IP must not be mistaken for its address — it is
    # usually a peer/relay mentioned in prose (2026-11-23: inference-27b's auto row
    # carried 10.0.0.143:8080 from a k2-primary sentence). Explicit meta wins.
    ip_match = meta.get("host_ip")
    if not ip_match and not (is_project or meta.get("tailnet_ip")):
        owned = _explicitly_owned_ips(root, node_id)
        ip_match = _first_ip(body, skip={ip for ip, owner in owned.items() if owner != node_id})
    tailnet_hit = None if is_project else _TAILNET_IP_RE.search(body)
    tailnet_match = meta.get("tailnet_ip") or (tailnet_hit.group(0) if tailnet_hit else None)

    ports: list[str] = []
    declared = meta.get("ports") or []
    if isinstance(declared, (list, tuple)):
        ports = [str(p) for p in declared]
    elif isinstance(declared, str):
        ports = re.findall(r"\d{2,5}", declared)
    if not ports and not is_project:
        for pattern in _PORT_RES:
            for match in pattern.finditer(body):
                value = match.group(1)
                if value not in ports:
                    ports.append(value)
            if len(ports) >= 6:
                break
    ports = sorted({p for p in ports if p.isdigit() and 1 <= int(p) <= 65535}, key=int)[:8]

    # Server and project docs mention many other hosts' units and IDs; only a
    # service/container entry (or an explicit frontmatter field) may claim one.
    unit = meta.get("systemd_unit")
    if not unit and not is_project and kind != "server":
        units = _UNIT_RE.findall(body)
        if units:
            unit = max(set(units), key=units.count)

    vmid = meta.get("vmid")
    if vmid in (None, ""):
        vmid_match = _VMID_RE.search(body) if kind in {"vm", "lxc", "container"} else None
        vmid = int(vmid_match.group(1)) if vmid_match else None
    else:
        try:
            vmid = int(vmid)
        except (TypeError, ValueError):
            vmid = None

    managed = str(meta.get("managed_by") or "").strip().lower() or None
    if not managed and not is_project and (unit or kind != "server"):
        for pattern, label_managed in _MANAGED_RES:
            if pattern.search(body):
                managed = label_managed
                break

    pitfalls = str(meta.get("pitfalls") or "").strip()
    if not pitfalls:
        pitfalls = extract_pitfalls(body)

    recovery_cmd, heal_policy = _infer_recovery({**meta, "systemd_unit": unit, "managed_by": managed}, body)

    aliases = meta.get("aliases") or []
    if isinstance(aliases, str):
        aliases = [a.strip() for a in aliases.split(",") if a.strip()]
    depends_on = meta.get("depends_on") or []
    if isinstance(depends_on, str):
        depends_on = [d.strip() for d in depends_on.split(",") if d.strip()]
    credentials = meta.get("credentials") or []
    if isinstance(credentials, str):
        credentials = [c.strip() for c in credentials.split(",") if c.strip()]

    guest_vmids: list[int] = []
    if kind == "server":
        for line in body.splitlines():
            stripped = line.strip()
            if stripped.startswith(("-", "*")) and not stripped.lstrip("-* ").startswith("~~"):
                for gm in re.finditer(r"`?(?:VM|LXC|CT)\s*(\d{2,4})`?", stripped, re.I):
                    gid = int(gm.group(1))
                    if gid not in guest_vmids:
                        guest_vmids.append(gid)

    probe = str(meta.get("probe") or "").strip() or None
    probe_explicit = bool(probe)
    if not probe and ip_match and ports and status != "removed":
        tcp_ports = [
            p
            for p in ports
            if not re.search(rf"(?:\budp\s*\**{re.escape(p)}\b|\b{re.escape(p)}/udp\b)", body, re.I)
        ]
        if tcp_ports:
            probe = f"tcp://{ip_match}:{tcp_ports[0]}"

    try:
        stat = path.stat()
        mtime, digest = stat.st_mtime, hashlib.sha256(text.encode("utf-8")).hexdigest()
    except OSError:
        mtime, digest = None, None

    resolved_kind = str(meta.get("kind") or kind)
    # A vmid is the one thing a guest has and a hypervisor does not. Entries filed
    # under servers/ that carry one (or that are a Proxmox guest with a parent
    # host) are VMs: drawing them on the HARDWARE terrace claims they are metal.
    parent_id = str(meta.get("parent_id") or "").strip() or None
    if resolved_kind == "server" and (vmid or (parent_id and str(managed).lower() == "proxmox")):
        resolved_kind = "vm"
    resolved_kind = _runtime_kind(resolved_kind, managed, label, unit, node_id, probe)
    node = {
        "id": node_id,
        "kind": resolved_kind,
        "stratum": int(meta.get("stratum") or KIND_STRATUM.get(resolved_kind, 3)),
        "label": label,
        "parent_id": parent_id,
        "host_ip": str(ip_match).strip() if ip_match else None,
        "tailnet_ip": str(tailnet_match).strip() if tailnet_match else None,
        "vmid": vmid,
        "ports": ports,
        "managed_by": managed,
        "systemd_unit": unit,
        "project_path": str(meta.get("project_path") or "").strip() or None,
        "registry_path": str(path.relative_to(root)),
        "registry_mtime": mtime,
        "registry_hash": digest,
        "pitfalls_summary": pitfalls or None,
        "recovery_cmd": recovery_cmd,
        "auto_heal_policy": heal_policy,
        "probe": probe,
        "probe_inferred": bool(probe) and not probe_explicit,
        "depends_on": [str(d) for d in depends_on],
        "aliases": [str(a) for a in aliases],
        "credentials": [str(c) for c in credentials],
        "guest_vmids": guest_vmids,
        "doc_status": status,
        "drift_status": "doc_only" if kind == "project" else "stale",
        "health_status": "unknown",
        "doc_state": {
            "id": node_id,
            "kind": kind,
            "label": label,
            "status": status,
            "host_ip": str(ip_match).strip() if ip_match else None,
            "tailnet_ip": str(tailnet_match).strip() if tailnet_match else None,
            "vmid": vmid,
            "ports": ports,
            "managed_by": managed,
            "systemd_unit": unit,
            "recovery_cmd": recovery_cmd,
            "auto_heal_policy": heal_policy,
            "probe": probe,
            "probe_inferred": bool(probe) and not probe_explicit,
            "credentials": [str(c) for c in credentials],
            "frontmatter": bool(_raw),
        },
    }
    return node


def _decommissioned_in_index(root: Path) -> set[str]:
    """Relative entry paths listed under a Decommissioned/Retired section of INDEX.md."""
    text = read_index_text(root)
    if not text:
        return set()
    active_refs: set[str] = set()
    retired_refs: set[str] = set()
    in_retired = False
    for line in text.splitlines():
        if line.startswith("#"):
            in_retired = bool(re.search(r"\b(decommissioned|superseded|retired|removed|down\s+services)\b", line, re.I))
            continue
        for match in re.finditer(r"\b((?:servers|services|projects)/[A-Za-z0-9._-]+\.md)\b", line):
            if in_retired:
                retired_refs.add(match.group(1))
            else:
                active_refs.add(match.group(1))
    return retired_refs - active_refs


def parse_registry(root: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(nodes, edges)`` parsed from every entry under ``root``."""
    root = Path(root)
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    if not root.exists():
        return nodes, edges
    retired_paths = _decommissioned_in_index(root)
    for folder, kind in FOLDERS.items():
        directory = root / folder
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.md")):
            node = parse_entry(path, root, kind_hint=kind)
            if not node:
                continue
            if (
                node.get("registry_path") in retired_paths
                and not (node.get("doc_state") or {}).get("frontmatter")
                and node.get("doc_status") == "active"
            ):
                node["doc_status"] = "removed"
                node["doc_state"]["status"] = "removed"
                node["probe"] = None
                node["doc_state"]["probe"] = None
            nodes.append(node)
            if node.get("parent_id"):
                edges.append(
                    {"source_id": node["parent_id"], "target_id": node["id"], "relation": "hosts", "origin": "doc"}
                )
            for dep in node.get("depends_on") or []:
                edges.append({"source_id": node["id"], "target_id": dep, "relation": "depends_on", "origin": "doc"})
    return nodes, edges


def read_entry_text(root: Path, registry_path: str) -> str:
    root = Path(root)
    path = (root / registry_path).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError:
        raise ValueError(f"refusing to read outside the registry: {registry_path}")
    return path.read_text(encoding="utf-8", errors="replace")


def read_index_text(root: Path) -> str:
    root = Path(root)
    path = root / "INDEX.md"
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def prepend_change_log(root: Path, heading: str, bullets: list[str]) -> None:
    """Insert one entry at the top of ``change-log.md`` (below the H1 when present).

    The change-log file was retired 2026-11-12 in favour of the activity ledger;
    this stays for registries that still carry one but never (re)creates it.
    """
    root = Path(root)
    path = root / "change-log.md"
    entry = f"\n## {heading}\n" + "\n".join(f"- {line}" for line in bullets) + "\n"
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines(keepends=True)
    insert_at = 0
    for index, line in enumerate(lines):
        if line.startswith("# "):
            insert_at = index + 1
            break
    head = "".join(lines[:insert_at])
    tail = "".join(lines[insert_at:])
    _atomic_write(path, head + entry + tail)


def update_index(root: Path, node: dict[str, Any]) -> None:
    """Best-effort INDEX.md row; updates 3-column atlas rows in place and never mangles prose tables."""
    root = Path(root)
    path = root / "INDEX.md"
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8", errors="replace")
    # Decommission hook (2026-11-23, dream proposal 11-23 [Plugin fix], approved by
    # Hamza): the hand-authored "Active …" prose tables at the TOP of INDEX.md were
    # never synced, so a tombstoned node kept advertising as LIVE up top (Wazuh row
    # survived LXC 218's destruction; the 27B auto-row carried a dead address).
    # When this node's status is removed/retired, drop every prose row that carries
    # its entry path — a row is a prose row when it has >=5 pipes (the auto-table
    # rows this function owns have exactly 4) and does not start with a link cell.
    if str(node.get("status") or "").lower() in {"removed", "decommissioned", "retired"}:
        rel = str(node.get("registry_path") or "")
        if rel:
            before = text
            # 2026-11-24 dream proposal [Plugin fix]: also purge this node's OWN
            # 3-column auto-table row. The prose-row filter below only touches the
            # >=5-column tables at the top, so removed nodes kept advertising a
            # live-looking address in the bottom tables (android VM/template rows
            # and the n8n `10.0.0.216:4000` row survived their tombstones).
            auto_row_re = re.compile(
                rf"[ \t]*\|\s*\[[^\]]+\]\({re.escape(rel)}\)\s*\|[^|]+\|[^|]+\|[ \t]*\r?\n")
            text = auto_row_re.sub("", text)
            kept = []
            for line in text.splitlines(keepends=True):
                s = line.strip()
                if (
                    s.startswith("|")
                    and rel in s
                    and s.count("|") >= 5
                    and not s.lstrip("| ").startswith("[")
                    and not s.startswith("|--")
                ):
                    continue
                kept.append(line)
            text = "".join(kept)
            # A removed node never gets a fresh row inserted either.
            if text != before:
                _atomic_write(path, text)
        return
    section_title = {"server": "Servers", "service": "Services", "project": "Projects"}.get(node["kind"], "Services")
    detail = node.get("host_ip") or ""
    if not detail and node.get("tailnet_ip"):
        detail = str(node["tailnet_ip"])
    if node.get("ports"):
        detail = f"{detail}:{node['ports'][0]}" if detail else f"port {node['ports'][0]}"
    row = f"| [`{node['label']}`]({node['registry_path']}) | {detail or '—'} | {node.get('managed_by') or '—'} |\n"
    row_re = re.compile(rf"\|\s*\[[^\]]+\]\({re.escape(str(node['registry_path']))}\)\s*\|[^|]+\|[^|]+\|")
    match = row_re.search(text)
    if match:
        prefix = "\n" if match.start() > 0 and text[match.start() - 1] not in "\n" else ""
        updated = row_re.sub(prefix + row.rstrip("\n"), text, count=1)
        if updated != text:
            _atomic_write(path, updated)
        return
    link = f"]({node['registry_path']})"
    if link in text:
        # Only an existing ROW (the link) suppresses insertion; a bare mention of
        # the node id in prose elsewhere in INDEX.md must not (fix 2026-11-23:
        # huitzilopochtli row never landed because its id appeared in the Devbot
        # row's prose — dream proposal 2026-11-20 [Plugin fix], approved).
        return
    lines = text.splitlines(keepends=True)
    header_index = None
    heading_re = re.compile(rf"^#+\s*{section_title}\b", re.I)
    for index, line in enumerate(lines):
        if heading_re.match(line):
            header_index = index
            break
    if header_index is None:
        body = text if text.endswith("\n") else text + "\n"
        _atomic_write(path, body + f"\n## {section_title}\n\n| Entry | Address | Managed by |\n|---|---|---|\n" + row)
        return
    insert_at = len(lines)
    for index in range(header_index + 1, len(lines)):
        if lines[index].startswith("#"):
            insert_at = index
            break
    block = lines[header_index:insert_at]
    if not any(line.strip().startswith("|") for line in block):
        block = block + ["\n", "| Entry | Address | Managed by |\n", "|---|---|---|\n"]
    if block and not block[-1].endswith("\n"):
        # Never glue a new row onto a line that lost its newline (glued pairs are
        # unmatchable by the anchored row_re, corrupting future refreshes).
        block[-1] += "\n"
    block.append(row)
    _atomic_write(path, "".join(lines[:header_index] + block + lines[insert_at:]))


def update_index_prose_row(root: Path, registry_path: str, new_row: str) -> str:
    """Sanctioned edit path for a node's HAND-AUTHORED prose row in INDEX.md.

    ``update_index`` owns the 3-column auto-table rows; the prose tables at the
    TOP of INDEX.md (>=5 pipes) were unreachable for agents — the write gate
    refuses patching INDEX.md and ``update_index`` only PURGES prose rows of
    removed nodes. This replaces exactly the one prose row carrying
    ``registry_path``. Dream proposal 2026-12-09 [Plugin fix], approved 2026-12-11.

    Returns a status string: ``"replaced"`` | ``"no prose row"`` |
    ``"ambiguous (N rows ...)"`` | ``"invalid row"`` (the new text must be a
    >=5-pipe table row, start with ``|`` and carry the entry path, so the row
    stays discoverable and owned).
    """
    root = Path(root)
    rel = str(registry_path or "").strip()
    row = str(new_row or "").strip()
    if not rel:
        return "invalid row"
    if not row.startswith("|") or row.count("|") < 5 or rel not in row:
        return "invalid row"
    text = read_index_text(root)
    if not text:
        return "no prose row"
    lines = text.splitlines(keepends=True)
    matches: list[int] = []
    for index, line in enumerate(lines):
        s = line.strip()
        if (
            s.startswith("|")
            and s.count("|") >= 5
            and rel in s
            and not s.lstrip("| ").startswith("[")
            and not s.startswith("|--")
        ):
            matches.append(index)
    if not matches:
        return "no prose row"
    if len(matches) > 1:
        return f"ambiguous ({len(matches)} prose rows carry the path — none touched)"
    lines[matches[0]] = row + "\n"
    _atomic_write(root / "INDEX.md", "".join(lines))
    return "replaced"


def _archive_body(root: Path, path: Path, old_body: str) -> str:
    """Save the pre-rewrite body beside the entry; return its registry-relative path.

    A ``replace_body`` rewrite is the one operation that can destroy a runbook, so
    the previous text lands in ``<entry>.bak-<timestamp>`` before the write. The
    archive is deliberately outside ``servers/``/``services/``/``projects/`` so it
    is not itself a registry entry (and not subject to the write gate).
    """
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    archive_dir = root / ".rewrites"
    archive_dir.mkdir(parents=True, exist_ok=True)
    rel_entry = path.relative_to(root).as_posix().replace("/", "_")
    archive = archive_dir / f"{rel_entry}.bak-{stamp}"
    _atomic_write(archive, old_body)
    return archive.relative_to(root).as_posix()


def upsert_entry(
    root: Path,
    node: dict[str, Any],
    reason: str,
    session_id: str = "",
    body_append: str = "",
    create_body: str = "",
    replace_body: bool = False,
    index_row: str = "",
) -> dict[str, Any]:
    """Create/merge one registry entry, refresh INDEX.md; history lands in the activity ledger.

    ``body_append`` extends the runbook. ``replace_body`` (explicit opt-in) swaps the
    body wholesale — the only way to shorten or restructure a runbook, which the
    default append-only rule refuses. A replace always archives the previous body
    beside the entry first, so a bad rewrite is recoverable without git.
    ``index_row`` (optional) additionally replaces this node's hand-authored prose
    row in INDEX.md via ``update_index_prose_row``; the disposition lands in the
    returned dict under ``index_row``.
    """
    root = Path(root)
    raw_kind = str(node.get("kind") or "service")
    canonical_kind = {
        "server": "server",
        "vm": "server",
        "lxc": "server",
        "service": "service",
        "container": "service",
        "inference": "service",
        "project": "project",
    }.get(raw_kind, "service")
    node_id = str(node.get("id") or "").strip()
    if not node_id:
        raise ValueError("node_id is required")
    # Validated + confined before anything reads or writes: the id is caller
    # supplied and becomes a path component.
    explicit_rel = str(node.get("registry_path") or "").strip()
    path: Optional[Path] = None
    if explicit_rel:
        cand = (root / explicit_rel).resolve()
        try:
            cand.relative_to(Path(root).resolve())
            path = cand
        except ValueError:
            raise ValueError(f"refusing to write outside the registry: {explicit_rel}")
    if path is None:
        # The folder is chosen by the canonical kind (server/service/project);
        # the finer `kind` below is refined from the file once the path is known.
        path = entry_path(root, canonical_kind, node_id)
    root = Path(root).resolve()
    existed = path.exists()
    old_text = path.read_text(encoding="utf-8", errors="replace") if existed else ""
    _meta, _raw, old_body = split_frontmatter(old_text)

    folder_kind = FOLDERS.get(path.parent.name.lower())
    kind = (
        raw_kind
        if raw_kind in {"server", "service", "project"}
        else (str(_meta.get("kind") or "") if str(_meta.get("kind") or "") in {"server", "service", "project"} else (folder_kind or canonical_kind))
    )

    meta: dict[str, Any] = {}
    if existed:
        meta.update(_meta)
    meta.update(
        {
            "id": node_id,
            "kind": kind,
            "label": node.get("label") or meta.get("label") or node_id,
            "status": node.get("status") or meta.get("status") or "active",
        }
    )
    for source_key, target_key in (
        ("parent_id", "parent_id"),
        ("host_ip", "host_ip"),
        ("tailnet_ip", "tailnet_ip"),
        ("vmid", "vmid"),
        ("ports", "ports"),
        ("managed_by", "managed_by"),
        ("systemd_unit", "systemd_unit"),
        ("project_path", "project_path"),
        ("probe", "probe"),
        ("recovery_cmd", "recovery_cmd"),
        ("auto_heal_policy", "auto_heal_policy"),
        ("depends_on", "depends_on"),
        ("credentials", "credentials"),
        ("pitfalls", "pitfalls"),
    ):
        value = node.get(source_key)
        if value not in (None, "", [], "inherit"):
            meta[target_key] = value
    meta["verified_at"] = _dt.date.today().isoformat()

    body = old_body
    archived: Optional[str] = None
    if replace_body:
        # A structural rewrite: take the new text verbatim (the caller already
        # passed it as body_append), but only after the old body is on disk.
        if existed and old_body.strip():
            archived = _archive_body(root, path, old_body)
        body = ""
        if body_append.strip():
            body = "\n" + body_append.strip() + "\n"
        elif not existed:
            label = meta.get("label") or node_id
            body = f"\n# {label}\n\n{create_body.strip()}\n"
        if existed and not body.strip():
            raise RuntimeError(
                "replace_body was set but no new body was supplied — pass the full replacement "
                "text in markdown_body, or omit replace_body to append"
            )
    else:
        if body_append.strip():
            body = body.rstrip("\n") + "\n\n" + body_append.strip() + "\n"
        if not existed:
            label = meta.get("label") or node_id
            body = body or f"\n# {label}\n\n{create_body.strip()}\n"
        if existed and len(body.splitlines()) < len(old_body.splitlines()):
            raise RuntimeError(
                "refusing to write: the new body is shorter than the existing runbook "
                "(pass replace_body=true with the full replacement text to rewrite it)"
            )

    text = render_frontmatter(meta) + (body if body.startswith("\n") else "\n" + body.lstrip("\n"))
    _atomic_write(path, text)

    parsed = parse_entry(path, root, kind_hint=kind) or {
        "id": node_id,
        "kind": kind,
        "label": meta.get("label"),
        "registry_path": str(path.relative_to(root)),
    }
    update_index(root, parsed)
    index_row_status: Optional[str] = None
    if str(index_row or "").strip():
        index_row_status = update_index_prose_row(
            root, str(parsed.get("registry_path") or ""), index_row
        )
    action = "Rewrote entry" if replace_body else ("Created entry" if not existed else "Updated entry")
    bullets = [
        f"**Node:** `{node_id}` (`{parsed.get('registry_path')}`)",
        f"**Change:** {action} — {reason.strip() or 'no reason recorded'}",
    ]
    if archived:
        bullets.append(f"**Previous body archived:** `{archived}`")
    if index_row_status == "replaced":
        bullets.append("**INDEX prose row:** replaced via the sanctioned `index_row` path")
    elif index_row_status:
        bullets.append(f"**INDEX prose row:** NOT replaced — {index_row_status}")
    details = []
    for key in ("host_ip", "tailnet_ip", "vmid", "ports", "managed_by", "systemd_unit", "status"):
        if meta.get(key) not in (None, "", []):
            details.append(f"{key}={meta[key]}")
    if details:
        bullets.append("**Fields:** " + ", ".join(details))
    if session_id:
        bullets.append(f"**Source:** session `{session_id}` (infra-atlas)")
    else:
        bullets.append("**Source:** infra-atlas")
    prepend_change_log(root, f"{_now_est()} — [infra-atlas] {action}: {node_id}", bullets)

    result = {**parsed, "created": not existed, "archived_body": archived}
    if index_row_status is not None:
        result["index_row"] = index_row_status
    return result


def mark_removed(root: Path, node: dict[str, Any], reason: str, session_id: str = "") -> dict[str, Any]:
    return upsert_entry(root, {**node, "status": "removed"}, reason, session_id=session_id)


def bootstrap_annotate(root: Path, dry_run: bool = False) -> dict[str, Any]:
    """Add frontmatter to legacy entries without touching their prose."""
    root = Path(root)
    annotated: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    if not root.exists():
        return {"annotated": [], "skipped": [], "errors": [f"registry path does not exist: {root}"]}
    retired_paths = _decommissioned_in_index(root)
    for folder, kind in FOLDERS.items():
        directory = root / folder
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.md")):
            text = path.read_text(encoding="utf-8", errors="replace")
            meta, raw, body = split_frontmatter(text)
            if raw and meta.get("id"):
                skipped.append(str(path.relative_to(root)))
                continue
            try:
                node = parse_entry(path, root, kind_hint=kind)
                if not node:
                    continue
                rel = str(path.relative_to(root))
                if rel in retired_paths and node.get("doc_status") == "active":
                    node["doc_status"] = "removed"
                    node["probe"] = None
                if dry_run:
                    annotated.append(rel)
                    continue
                front = {
                    "id": node["id"],
                    "kind": node["kind"],
                    "label": node["label"],
                    "status": node["doc_status"],
                }
                for key in ("parent_id", "host_ip", "tailnet_ip", "vmid", "ports", "managed_by",
                            "systemd_unit", "project_path", "probe", "recovery_cmd", "pitfalls_summary"):
                    if node.get(key):
                        front["pitfalls" if key == "pitfalls_summary" else key] = node[key]
                front["verified_at"] = _dt.date.today().isoformat()
                new_text = render_frontmatter(front) + (body if body.startswith("\n") else "\n" + body.lstrip("\n"))
                _atomic_write(path, new_text)
                annotated.append(str(path.relative_to(root)))
            except Exception as exc:  # one bad file must not abort the sweep
                errors.append(f"{path.name}: {exc}")
    return {"annotated": annotated, "skipped": skipped, "errors": errors}
