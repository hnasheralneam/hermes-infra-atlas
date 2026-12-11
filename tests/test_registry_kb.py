"""Knowledge-base parsing, frontmatter merging and the change-log protocol."""

from __future__ import annotations

import _harness as H


def test_legacy_entry_is_parsed_without_frontmatter(plugin_home, legacy_registry):
    H.load_plugin()
    kb = H.submodule("registry_kb")
    nodes, _edges = kb.parse_registry(legacy_registry)
    by_id = {node["id"]: node for node in nodes}

    litellm = by_id["svc-litellm"]
    assert litellm["host_ip"] == "10.0.0.212"
    assert "4000" in litellm["ports"]
    assert litellm["systemd_unit"] == "litellm.service"
    assert litellm["managed_by"] == "systemd-user"
    # inferred, so it must not count as an explicit uptime watch
    assert litellm["probe"] and litellm["probe_inferred"] is True
    assert litellm["recovery_cmd"] == "systemctl --user restart litellm.service"
    assert litellm["doc_status"] == "active"
    assert "Do NOT point clients" in (litellm["pitfalls_summary"] or "")

    athena = by_id["srv-athena"]
    assert athena["host_ip"] == "10.0.0.50"
    assert athena["tailnet_ip"] == "100.64.0.50"
    # a server doc never claims another host's unit
    assert athena["systemd_unit"] is None

    # "REMOVED" in the title retires the entry
    assert by_id["svc-gone"]["doc_status"] == "removed"


def test_server_entry_with_a_vmid_is_parsed_as_a_vm(plugin_home, registry):
    """A vmid is the one thing a guest has and a hypervisor does not."""
    H.load_plugin()
    kb = H.submodule("registry_kb")
    (registry / "servers" / "guest.md").write_text(
        "---\n"
        "id: srv-guest\n"
        "kind: server\n"
        "label: guest (VM 207)\n"
        "parent_id: srv-host\n"
        "host_ip: 10.0.0.40\n"
        "vmid: 207\n"
        "managed_by: proxmox\n"
        "status: active\n"
        "---\n\nGuest box.\n",
        encoding="utf-8",
    )
    (registry / "servers" / "metal.md").write_text(
        "---\n"
        "id: srv-metal\n"
        "kind: server\n"
        "label: metal host\n"
        "host_ip: 10.0.0.41\n"
        "managed_by: proxmox\n"
        "status: active\n"
        "---\n\nHypervisor.\n",
        encoding="utf-8",
    )
    (registry / "servers" / "guest-by-parent.md").write_text(
        "---\n"
        "id: srv-guest-2\n"
        "kind: server\n"
        "label: guest without vmid\n"
        "parent_id: srv-metal\n"
        "host_ip: 10.0.0.42\n"
        "managed_by: proxmox\n"
        "status: active\n"
        "---\n\nGuest on the hypervisor.\n",
        encoding="utf-8",
    )
    nodes, _ = kb.parse_registry(registry)
    by_id = {node["id"]: node for node in nodes}

    assert by_id["srv-guest"]["kind"] == "vm"
    assert by_id["srv-guest"]["stratum"] == 2
    assert by_id["srv-guest-2"]["kind"] == "vm"
    # a bare hypervisor stays hardware
    assert by_id["srv-metal"]["kind"] == "server"
    assert by_id["srv-metal"]["stratum"] == 1


def test_removed_in_prose_does_not_retire_a_live_service(plugin_home, registry):
    H.load_plugin()
    kb = H.submodule("registry_kb")
    (registry / "services" / "kept.md").write_text(
        "# Kept Service\n\nMoved here after the old front end was REMOVED in 2026-10.\nHost 10.9.9.9 port 9000.\n",
        encoding="utf-8",
    )
    nodes, _ = kb.parse_registry(registry)
    assert nodes[0]["doc_status"] == "active"


def test_upsert_preserves_prose_and_writes_changelog(plugin_home, legacy_registry):
    H.load_plugin()
    kb = H.submodule("registry_kb")
    path = legacy_registry / "services" / "litellm.md"
    before = path.read_text(encoding="utf-8")

    kb.upsert_entry(
        legacy_registry,
        {
            "id": "svc-litellm",
            "kind": "service",
            "label": "LiteLLM Gateway",
            "host_ip": "10.0.0.212",
            "ports": ["4000"],
            "managed_by": "systemd-system",
            "systemd_unit": "litellm.service",
            "probe": "http://10.0.0.212:4000/health/liveliness",
            "pitfalls": "Dial 212 directly.",
        },
        "moved off the old front end",
        session_id="test-session",
    )

    after = path.read_text(encoding="utf-8")
    assert after.startswith("---\n")
    assert "id: svc-litellm" in after
    assert "probe: http://10.0.0.212:4000/health/liveliness" in after
    # every prose line survives the merge
    for line in before.splitlines():
        if line.strip():
            assert line in after, f"lost prose line: {line!r}"

    changelog = (legacy_registry / "change-log.md").read_text(encoding="utf-8")
    assert "svc-litellm" in changelog
    assert "moved off the old front end" in changelog
    assert changelog.index("svc-litellm") > changelog.index("# Infrastructure change log")

    index = (legacy_registry / "INDEX.md").read_text(encoding="utf-8")
    assert "services/litellm.md" in index


def test_upsert_creates_new_entry_and_second_write_is_stable(plugin_home, registry):
    H.load_plugin()
    kb = H.submodule("registry_kb")
    first = kb.upsert_entry(
        registry,
        {"id": "svc-wazuh", "kind": "service", "label": "Wazuh", "host_ip": "10.0.0.218", "ports": ["443"]},
        "adopted from live discovery",
    )
    assert first["created"] is True
    path = registry / "services" / "wazuh.md"
    assert path.exists()

    second = kb.upsert_entry(
        registry,
        {"id": "svc-wazuh", "kind": "service", "ports": ["443", "55000"], "recovery_cmd": "docker compose up -d"},
        "added the second port",
    )
    assert second["created"] is False
    text = path.read_text(encoding="utf-8")
    assert "ports: [443, 55000]" in text
    assert "recovery_cmd: docker compose up -d" in text


def test_bootstrap_annotate_is_idempotent(plugin_home, legacy_registry):
    H.load_plugin()
    kb = H.submodule("registry_kb")
    dry = kb.bootstrap_annotate(legacy_registry, dry_run=True)
    assert len(dry["annotated"]) == 3
    path = legacy_registry / "services" / "litellm.md"
    assert not path.read_text(encoding="utf-8").startswith("---")

    real = kb.bootstrap_annotate(legacy_registry)
    assert len(real["annotated"]) == 3
    assert path.read_text(encoding="utf-8").startswith("---\n")
    assert "Runs on `10.0.0.212`" in path.read_text(encoding="utf-8")

    again = kb.bootstrap_annotate(legacy_registry)
    assert again["annotated"] == []
    assert len(again["skipped"]) == 3


def test_udp_ports_and_index_decommissioned_entries(plugin_home, registry):
    H.load_plugin()
    kb = H.submodule("registry_kb")
    (registry / "services" / "stk.md").write_text(
        "# Supertuxkart Server\n\n| Field | Value |\n|---|---|\n| **Network** | 192.168.100.83 |\n| **Port** | UDP **2759** |\n",
        encoding="utf-8",
    )
    (registry / "services" / "old-relay.md").write_text(
        "# Old Relay\n\nHost 10.0.0.143 port 8090.\n",
        encoding="utf-8",
    )
    (registry / "INDEX.md").write_text(
        "# Index\n\n## Decommissioned / Superseded / Down Services\n\n| Service | File |\n|---|---|\n| Old Relay | `services/old-relay.md` |\n",
        encoding="utf-8",
    )
    nodes, _ = kb.parse_registry(registry)
    by_id = {n["id"]: n for n in nodes}
    assert by_id["svc-stk"]["probe"] is None
    assert by_id["svc-old-relay"]["doc_status"] == "removed"
    assert by_id["svc-old-relay"]["probe"] is None


def test_docker_workloads_and_model_servers_get_their_own_kind(plugin_home, registry):
    """Silhouette follows what the entry says it is: container, inference, or service."""
    H.load_plugin()
    kb = H.submodule("registry_kb")
    cases = {
        "ctfd": ("kind: service\nmanaged_by: docker-compose\nhost_ip: 10.0.0.59\n", "container"),
        "forgejo": ("kind: service\nmanaged_by: docker\nhost_ip: 10.0.0.132\n", "container"),
        "llama-server": ("kind: service\nmanaged_by: llama-control\nsystemd_unit: llama-dashboard.service\n", "inference"),
        "vllm": ("kind: service\nmanaged_by: llama-control\n", "inference"),
        "ollama": ("kind: service\nsystemd_unit: ollama.service\n", "inference"),
        "llama-dashboard": ("kind: service\nmanaged_by: systemd-user\nsystemd_unit: llama-dashboard.service\n", "service"),
        "caddy-vllm-proxy": ("kind: service\nmanaged_by: systemd-user\n", "service"),
        "vllm-metrics-shim": ("kind: service\nmanaged_by: systemd-user\n", "service"),
        "plain-api": ("kind: service\nmanaged_by: systemd-user\n", "service"),
    }
    for name, (front, expected) in cases.items():
        (registry / "services" / f"{name}.md").write_text(
            f"---\nid: svc-{name}\nlabel: {name}\n{front}status: active\n---\n\nBody.\n",
            encoding="utf-8",
        )
    nodes, _ = kb.parse_registry(registry)
    by_id = {node["id"]: node for node in nodes}

    assert by_id["svc-ctfd"]["kind"] == "container"
    assert by_id["svc-ctfd"]["stratum"] == 3
    assert by_id["svc-forgejo"]["kind"] == "container"
    assert by_id["svc-llama-server"]["kind"] == "inference"
    assert by_id["svc-vllm"]["kind"] == "inference"
    assert by_id["svc-ollama"]["kind"] == "inference"
    # the control plane for the models is still an ordinary service
    assert by_id["svc-llama-dashboard"]["kind"] == "service"
    assert by_id["svc-caddy-vllm-proxy"]["kind"] == "service"
    assert by_id["svc-vllm-metrics-shim"]["kind"] == "service"
    assert by_id["svc-plain-api"]["kind"] == "service"

    for name in ("svc-llama-server", "svc-vllm", "svc-ollama"):
        assert by_id[name]["stratum"] == 3


def test_body_first_ip_owned_by_another_node_is_never_inherited(plugin_home, registry):
    """Regression (2026-12-01): an adopt without host_ip inherited 10.0.0.193
    from prose ('cyberfield (10.0.0.193)') although servers/cyberfield.md
    explicitly declares that address. A body-derived IP that another entry
    owns must not become this entry's address; a unique body IP still may."""
    (registry / "servers" / "target.md").write_text(
        "---\nid: srv-target\nkind: server\nlabel: target\nhost_ip: 10.9.9.9\nstatus: active\n---\n\nTarget box.\n",
        encoding="utf-8",
    )
    (registry / "services" / "runner.md").write_text(
        "---\nid: svc-runner\nkind: service\nlabel: runner\nstatus: active\n---\n\n"
        "Keeps the target (10.9.9.9) in sync; runs on 10.9.9.8.\n",
        encoding="utf-8",
    )
    H.load_plugin()
    kb = H.submodule("registry_kb")
    nodes, _ = kb.parse_registry(registry)
    by_id = {node["id"]: node for node in nodes}
    assert by_id["svc-runner"]["host_ip"] == "10.9.9.8"
    assert by_id["srv-target"]["host_ip"] == "10.9.9.9"

    # and the pure case: prose mentions ONLY the foreign IP -> no address at all
    (registry / "services" / "runner.md").write_text(
        "---\nid: svc-runner\nkind: service\nlabel: runner\nstatus: active\n---\n\n"
        "Keeps the target (10.9.9.9) in sync.\n",
        encoding="utf-8",
    )
    nodes, _ = kb.parse_registry(registry)
    by_id = {node["id"]: node for node in nodes}
    assert by_id["svc-runner"]["host_ip"] is None


def test_index_prose_row_replacement_via_upsert(plugin_home, registry):
    """Dream proposal 2026-12-09 [Plugin fix], approved 2026-12-11: ``index_row``
    is the sanctioned write path for a node's hand-authored INDEX.md prose row."""
    H.load_plugin()
    kb = H.submodule("registry_kb")
    (registry / "INDEX.md").write_text(
        "# Infrastructure index\n\n"
        "## Active Services\n\n"
        "| Service | Details | Notes |\n|---|---|---|\n"
        "| Old X | `services/x.md` | serves the thing | keep warm | legacy note |\n\n"
        "## Services\n\n| Entry | Address | Managed by |\n|---|---|---|\n\n"
        "## Projects\n",
        encoding="utf-8",
    )
    # entry_path derives the file name from the node id (svc-x -> services/x.md)
    result = kb.upsert_entry(
        registry,
        {"id": "svc-x", "kind": "service", "label": "X", "host_ip": "10.0.0.9", "ports": [8080]},
        "test: prose-row path",
        index_row="| X (updated) | `services/x.md` | port 9090 | managed by docker | note2 |",
    )
    assert result["index_row"] == "replaced"
    idx = (registry / "INDEX.md").read_text()
    assert "X (updated)" in idx
    assert "Old X" not in idx
    # the 3-column auto row stays owned by update_index, untouched by the prose path
    assert "[`X`](services/x.md)" in idx


def test_index_prose_row_no_row_is_noop(plugin_home, registry):
    H.load_plugin()
    kb = H.submodule("registry_kb")
    before = (registry / "INDEX.md").read_text()
    result = kb.upsert_entry(
        registry,
        {"id": "svc-y", "kind": "service", "label": "Y"},
        "test: no prose row",
        index_row="| Y | `services/y.md` | extra | col | more |",
    )
    assert result["index_row"] == "no prose row"
    # the replacement row was NOT applied (update_index's own auto-row insert is
    # expected and irrelevant here)
    assert "| Y | `services/y.md` | extra | col | more |" not in (registry / "INDEX.md").read_text()


def test_index_prose_row_ambiguous_is_noop(plugin_home, registry):
    H.load_plugin()
    kb = H.submodule("registry_kb")
    (registry / "INDEX.md").write_text(
        "# Index\n\n"
        "| A | `services/svc-z.md` | one | x | y |\n"
        "| B | `services/svc-z.md` | two | x | y |\n",
        encoding="utf-8",
    )
    status = kb.update_index_prose_row(
        registry, "services/svc-z.md", "| C | `services/svc-z.md` | three | x | y |"
    )
    assert status.startswith("ambiguous")
    assert "| C |" not in (registry / "INDEX.md").read_text()


def test_index_prose_row_invalid_shapes(plugin_home, registry):
    H.load_plugin()
    kb = H.submodule("registry_kb")
    (registry / "INDEX.md").write_text(
        "# Index\n\n| A | `services/svc-w.md` | one | x | y |\n", encoding="utf-8"
    )
    assert kb.update_index_prose_row(registry, "services/svc-w.md",
        "X | `services/svc-w.md` | a | b | c |") == "invalid row"          # no leading pipe
    assert kb.update_index_prose_row(registry, "services/svc-w.md",
        "| X | `services/svc-w.md` |") == "invalid row"                    # <5 pipes
    assert kb.update_index_prose_row(registry, "services/svc-w.md",
        "| X | `services/other.md` | a | b | c |") == "invalid row"        # path missing
    assert "| X |" not in (registry / "INDEX.md").read_text()
