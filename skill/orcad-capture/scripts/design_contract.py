# -*- coding: utf-8 -*-
"""Cross-page electrical contract & Multi-part bank completeness checker.

Built directly from RK3588 Brownfield reconnaissance findings:
  - 34 pages, 1,159 Off-Page connectors, 947 Globals, 1,054 Aliases
  - 26/34 pages mixing Off-Page + Global + Alias
  - 8 RefDes split across multiple placements/pages (e.g. U7 x7 across 4 pages)
  - 16.67% Altium-imported parts off the 10-unit grid

Zero external dependencies (stdlib only). Runs locally against Schema v2
``inspect_design`` JSON reports (``recon`` and optional ``page`` exports).
"""
from __future__ import annotations

import difflib
import re
from collections import defaultdict
from typing import Any, Mapping, Optional, Sequence


_NORM_RE = re.compile(r"[^A-Z0-9]+")


def _norm_net(name: str) -> str:
    return _NORM_RE.sub("", str(name or "").strip().upper())


def _is_power_or_ground(name: str) -> bool:
    u = str(name or "").strip().upper()
    return u in ("GND", "AGND", "DGND", "PGND", "EGND", "VSS") or u.startswith(
        ("VCC", "VDD", "AVDD", "DVDD", "VBUS", "VBAT", "GND_", "PGND")
    )


def find_net_typo_drifts(
    net_names: Sequence[str],
    *,
    similarity_threshold: float = 0.86,
    max_pairs: int = 50,
) -> list[dict[str, Any]]:
    """Detect probable cross-page net typos like ``VCC_3V3_S0`` vs ``VCC3V3_S0``."""
    unique = sorted({str(n).strip() for n in net_names if str(n).strip()})
    # Exact collision after stripping separators/case is the highest-signal drift.
    by_norm: dict[str, list[str]] = defaultdict(list)
    for n in unique:
        by_norm[_norm_net(n)].append(n)

    findings: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for norm_key, group in sorted(by_norm.items()):
        if norm_key and len(group) > 1:
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    pair = (group[i], group[j])
                    seen_pairs.add(pair)
                    findings.append(
                        {
                            "kind": "separator_or_case_drift",
                            "a": pair[0],
                            "b": pair[1],
                            "similarity": 1.0,
                        }
                    )
                    if len(findings) >= max_pairs:
                        return findings

    # Secondary fuzzy check for single-char typos on reasonably long names.
    # Ignore pure indexed rails/signals that differ only by numeric indices
    # (trailing OR embedded, e.g. PCIE_TX0/1, LED_LINKACT0_CPLD/1, GX2/3_TX_DIS).
    candidates = [n for n in unique if len(n) >= 6]
    for i in range(len(candidates)):
        a = candidates[i]
        a_masked = re.sub(r"\d+", "#", a.upper())
        for j in range(i + 1, len(candidates)):
            b = candidates[j]
            if (a, b) in seen_pairs:
                continue
            if a_masked == re.sub(r"\d+", "#", b.upper()):
                continue
            if abs(len(a) - len(b)) > 2:
                continue
            ratio = difflib.SequenceMatcher(None, _norm_net(a), _norm_net(b)).ratio()
            if similarity_threshold <= ratio < 1.0:
                findings.append(
                    {
                        "kind": "fuzzy_name_drift",
                        "a": a,
                        "b": b,
                        "similarity": round(ratio, 3),
                    }
                )
                if len(findings) >= max_pairs:
                    return findings
    return findings


def check_multipart_completeness(
    recon_data: Mapping[str, Any],
    *,
    expected_banks: Optional[Mapping[str, int]] = None,
) -> dict[str, Any]:
    """Audit Multi-part / same-RefDes-across-pages completeness.

    ``expected_banks`` optionally maps RefDes (e.g. ``{"U7": 7, "CON1": 4}``)
    to the exact expected placed unit count.
    """
    mp = recon_data.get("multipart") or {}
    pkg_counts: dict[str, int] = {}
    for entry in mp.get("packages_summary") or ():
        if isinstance(entry, Mapping) and entry.get("package"):
            pkg_counts[str(entry["package"])] = int(entry.get("parts_per_pkg") or 1)

    observed: dict[str, dict[str, Any]] = {}
    for sample in mp.get("same_refdes_multi_page_sample") or ():
        if not isinstance(sample, Mapping):
            continue
        ref = str(sample.get("ref") or "").strip()
        if not ref:
            continue
        sections = [str(s) for s in (sample.get("sections") or ()) if str(s)]
        pages = [
            {"schematic": str(p.get("schematic") or ""), "page": str(p.get("page") or "")}
            for p in (sample.get("pages") or ())
            if isinstance(p, Mapping)
        ]
        observed[ref] = {
            "ref": ref,
            "placement_count": int(sample.get("placement_count") or len(pages)),
            "sections": sections,
            "pages": pages,
            "unique_page_count": len({(p["schematic"], p["page"]) for p in pages}),
        }

    missing_banks: list[dict[str, Any]] = []
    duplicate_sections: list[dict[str, Any]] = []
    for ref, info in sorted(observed.items()):
        secs = info["sections"]
        if secs and len(secs) != len(set(secs)):
            seen: dict[str, int] = defaultdict(int)
            for s in secs:
                seen[s] += 1
            dups = sorted(k for k, v in seen.items() if v > 1)
            duplicate_sections.append({"ref": ref, "duplicate_sections": dups})

    if expected_banks:
        for ref, exp_count in sorted(expected_banks.items()):
            got = observed.get(ref)
            actual = got["placement_count"] if got else 0
            if actual != int(exp_count):
                missing_banks.append(
                    {
                        "ref": ref,
                        "expected_count": int(exp_count),
                        "actual_count": actual,
                        "missing_count": max(0, int(exp_count) - actual),
                    }
                )

    return {
        "ok": not missing_banks and not duplicate_sections,
        "observed_multi_placement_refs": len(observed),
        "package_section_defs": len(pkg_counts),
        "missing_banks": missing_banks,
        "duplicate_sections": duplicate_sections,
        "cross_page_refs": [observed[r] for r in sorted(observed)],
    }


def validate_interface_contract(
    contract: Mapping[str, Any],
    *,
    recon_data: Optional[Mapping[str, Any]] = None,
    page_reports: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Validate an ``interface_nets.json`` contract against Schema v2 reports.

    Expected ``contract`` schema::

        {
          "nets": [
            {"name": "VCC_3V3", "kind": "global", "pages": ["P10-PWR", "P07-CPLD"]},
            {"name": "PCIE_TX_P", "kind": "offpage", "pages": ["P02", "P32"]}
          ],
          "expected_banks": {"U7": 7, "CON1": 4}
        }
    """
    page_offpages: dict[str, set[str]] = defaultdict(set)
    page_globals: dict[str, set[str]] = defaultdict(set)
    page_aliases: dict[str, set[str]] = defaultdict(set)
    page_all_nets: dict[str, set[str]] = defaultdict(set)
    offpage_to_pages: dict[str, set[str]] = defaultdict(set)
    all_net_names: set[str] = set()

    for pr in page_reports:
        for p in pr.get("pages") or ():
            if isinstance(p, Mapping) and p.get("page"):
                page_all_nets.setdefault(str(p["page"]), set())
        for item in pr.get("offpages") or ():
            pg = str(item.get("page") or "")
            nm = str(item.get("name") or "").strip()
            if pg and nm:
                page_offpages[pg].add(nm)
                page_all_nets[pg].add(nm)
                offpage_to_pages[nm].add(pg)
                all_net_names.add(nm)
        for item in pr.get("globals") or ():
            pg = str(item.get("page") or "")
            nm = str(item.get("name") or "").strip()
            if pg and nm:
                page_globals[pg].add(nm)
                page_all_nets[pg].add(nm)
                all_net_names.add(nm)
        for item in pr.get("aliases") or ():
            pg = str(item.get("page") or "")
            nm = str(item.get("name") or "").strip()
            if pg and nm:
                page_aliases[pg].add(nm)
                page_all_nets[pg].add(nm)
                all_net_names.add(nm)
        for item in pr.get("nets") or ():
            pg = str(item.get("page") or "")
            nm = str(item.get("name") or "").strip()
            if pg and nm:
                page_all_nets[pg].add(nm)
                all_net_names.add(nm)

    # Also seed sample names from recon when page-level JSONs are partial.
    if recon_data:
        prim = recon_data.get("connectivity_primitives") or {}
        for key in ("offpage_sample", "global_sample", "alias_sample"):
            for nm in prim.get(key) or ():
                if str(nm).strip():
                    all_net_names.add(str(nm).strip())

    missing_contract_links: list[dict[str, Any]] = []
    for entry in contract.get("nets") or ():
        if not isinstance(entry, Mapping):
            continue
        net_name = str(entry.get("name") or "").strip()
        kind = str(entry.get("kind") or "offpage").strip().lower()
        req_pages = [str(p) for p in (entry.get("pages") or ()) if str(p)]
        if not net_name or not req_pages:
            continue
        for pg in req_pages:
            # Only flag missing on pages actually present in page_reports.
            if pg not in page_all_nets:
                continue
            bucket = (
                page_offpages[pg]
                if kind == "offpage"
                else (page_globals[pg] if kind in ("global", "power") else page_all_nets[pg])
            )
            if net_name not in bucket and net_name not in page_all_nets[pg]:
                missing_contract_links.append(
                    {"net": net_name, "kind": kind, "page": pg, "reason": "missing_on_page"}
                )

    orphan_offpages: list[dict[str, Any]] = []
    if len(page_reports) >= 2:
        for nm, pgs in sorted(offpage_to_pages.items()):
            if len(pgs) == 1:
                orphan_offpages.append({"net": nm, "page": next(iter(pgs))})

    typo_drifts = find_net_typo_drifts(sorted(all_net_names))
    multipart_audit = (
        check_multipart_completeness(
            recon_data,
            expected_banks=contract.get("expected_banks")
            if isinstance(contract.get("expected_banks"), Mapping)
            else None,
        )
        if recon_data is not None
        else {"ok": True, "missing_banks": [], "duplicate_sections": [], "cross_page_refs": []}
    )

    power_globals = sorted(n for n in all_net_names if _is_power_or_ground(n))
    ok = (
        not missing_contract_links
        and not orphan_offpages
        and bool(multipart_audit.get("ok", True))
    )
    return {
        "ok": ok,
        "pages_inspected": sorted(page_all_nets.keys()),
        "missing_contract_links": missing_contract_links,
        "orphan_offpages": orphan_offpages,
        "typo_drifts": typo_drifts,
        "power_rail_count": len(power_globals),
        "power_rails_sample": power_globals[:30],
        "multipart": multipart_audit,
    }
