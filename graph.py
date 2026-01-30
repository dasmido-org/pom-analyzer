# graph.py
import xml.etree.ElementTree as ET
import requests

# ---------------------------
# XML helpers
# ---------------------------

def _text(elem):
    return elem.text.strip() if elem is not None and elem.text else ""

def _localname(tag):
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag

def _qualify_path(path):
    return "/".join(f"m:{p}" for p in path.split("/"))

def _find(elem, path, ns):
    return elem.find(_qualify_path(path), ns)

def _findall(elem, path, ns):
    return elem.findall(_qualify_path(path), ns)

def _resolve_prop(value, props, project_vars=None):
    if not value:
        return value
    v = value.strip()
    if v.startswith("${") and v.endswith("}"):
        key = v[2:-1]
        if project_vars and key in project_vars:
            return project_vars[key]
        return props.get(key, v)
    return v

# ---------------------------
# Remote POM fetching (for BOM imports / parent)
# ---------------------------

_MAVEN_BASE = "https://repo1.maven.org/maven2"
_CENTRAL_CACHE = {"gav": {}, "ga": {}}

def _fetch_pom(groupId, artifactId, version):
    """Download and parse a POM from Maven Central."""
    try:
        path = f"{groupId.replace('.', '/')}/{artifactId}/{version}/{artifactId}-{version}.pom"
        url = f"{_MAVEN_BASE}/{path}"
        r = requests.get(url, timeout=8)
        if r.status_code != 200:
            return None
        return ET.fromstring(r.text)
    except Exception:
        return None

def _exists_on_maven_central_gav(groupId, artifactId, version):
    """
    Check if a specific GAV exists on Maven Central by probing its POM.
    Prefer HEAD; fall back to GET if HEAD is not allowed.
    """
    if not (groupId and artifactId and version):
        return False
    key = f"{groupId}:{artifactId}:{version}"
    if key in _CENTRAL_CACHE["gav"]:
        return _CENTRAL_CACHE["gav"][key]
    try:
        path = f"{groupId.replace('.', '/')}/{artifactId}/{version}/{artifactId}-{version}.pom"
        url = f"{_MAVEN_BASE}/{path}"
        r = requests.head(url, timeout=6)
        ok = (r.status_code == 200)
        if r.status_code in (403, 405):  # some CDNs disallow HEAD
            r = requests.get(url, timeout=6)
            ok = (r.status_code == 200)
    except Exception:
        ok = False
    _CENTRAL_CACHE["gav"][key] = ok
    return ok

def _exists_on_maven_central_ga(groupId, artifactId):
    """
    Check if artifact (GA) is published on Maven Central by verifying maven-metadata.xml.
    Useful when version is managed and not explicitly present in dependency.
    """
    if not (groupId and artifactId):
        return False
    key = f"{groupId}:{artifactId}"
    if key in _CENTRAL_CACHE["ga"]:
        return _CENTRAL_CACHE["ga"][key]
    try:
        path = f"{groupId.replace('.', '/')}/{artifactId}/maven-metadata.xml"
        url = f"{_MAVEN_BASE}/{path}"
        r = requests.get(url, timeout=6)
        ok = (r.status_code == 200)
    except Exception:
        ok = False
    _CENTRAL_CACHE["ga"][key] = ok
    return ok

# ---------------------------
# DependencyManagement parsing (supports imported BOMs)
# ---------------------------

def _parse_dep_mgmt(root, ns, props=None, project_vars=None):
    """
    Returns:
      entries: list of (gid, aid, ver)
      imports: list of (gid, aid, ver) where type=pom & scope=import
    """
    props = props or {}
    entries, imports = [], []
    for d in _findall(root, "dependencyManagement/dependencies/dependency", ns):
        gid = _resolve_prop(_text(_find(d, "groupId", ns)), props, project_vars)
        aid = _resolve_prop(_text(_find(d, "artifactId", ns)), props, project_vars)
        ver = _resolve_prop(_text(_find(d, "version", ns)), props, project_vars)
        typ = _text(_find(d, "type", ns))
        scope = _text(_find(d, "scope", ns))
        if typ == "pom" and scope == "import":
            imports.append((gid, aid, ver))
        else:
            entries.append((gid, aid, ver))
    return entries, imports

def _collect_bom_imports(imports, max_depth=2, seen=None):
    """
    Recursively collect dependencyManagement entries from imported BOMs.
    Returns a flat list of (gid, aid, ver).
    """
    if max_depth < 0 or not imports:
        return []
    seen = seen or set()
    collected = []
    for gid, aid, ver in imports:
        if not (gid and aid and ver):
            continue
        key = f"{gid}:{aid}:{ver}"
        if key in seen:
            continue
        seen.add(key)
        pom_root = _fetch_pom(gid, aid, ver)
        if pom_root is None:
            continue

        pns_uri = pom_root.tag.split("}")[0].strip("{") if "}" in pom_root.tag else ""
        pns = {"m": pns_uri} if pns_uri else {}

        # properties defined inside the BOM
        bom_props = {}
        props_el = _find(pom_root, "properties", pns)
        if props_el is not None:
            for child in list(props_el):
                bom_props[_localname(child.tag)] = _text(child)

        entries, nested_imports = _parse_dep_mgmt(pom_root, pns, props=bom_props, project_vars=None)
        collected.extend(entries)

        if nested_imports and max_depth > 0:
            collected.extend(_collect_bom_imports(nested_imports, max_depth=max_depth - 1, seen=seen))
    return collected

# ---------------------------
# Public: Build graph elements for Cytoscape.js
# ---------------------------

def build_graph_elements_from_pom(xml_content):
    """
    Parse a pom.xml string and return Cytoscape elements (nodes/edges) plus a title.
    Adds classification of dependencies:
      - origin="central" if dependency (GAV or GA) exists on Maven Central
      - origin="custom" otherwise
    """
    root = ET.fromstring(xml_content)
    ns_uri = root.tag.split("}")[0].strip("{") if "}" in root.tag else ""
    ns = {"m": ns_uri} if ns_uri else {}

    # Project
    groupId = _text(_find(root, "groupId", ns)) or _text(_find(root, "parent/groupId", ns))
    artifactId = _text(_find(root, "artifactId", ns))
    version = _text(_find(root, "version", ns)) or _text(_find(root, "parent/version", ns))
    packaging = _text(_find(root, "packaging", ns)) or "jar"
    project_id = f"{groupId}:{artifactId}"
    project_label = f"{groupId}:{artifactId}:{version or ''}"

    # Parent
    p_gid = _text(_find(root, "parent/groupId", ns))
    p_aid = _text(_find(root, "parent/artifactId", ns))
    p_ver = _text(_find(root, "parent/version", ns))
    parent_id = f"parent|{p_gid}:{p_aid}:{p_ver}" if p_gid and p_aid and p_ver else None

    # Properties for resolving ${...}
    props = {}
    props_el = _find(root, "properties", ns)
    if props_el is not None:
        for child in list(props_el):
            props[_localname(child.tag)] = _text(child)

    project_vars = {
        "project.version": version,
        "project.groupId": groupId,
        "project.artifactId": artifactId,
    }

    # Dependencies
    deps = []
    for d in _findall(root, "dependencies/dependency", ns):
        gid = _resolve_prop(_text(_find(d, "groupId", ns)), props, project_vars)
        aid = _resolve_prop(_text(_find(d, "artifactId", ns)), props, project_vars)
        ver = _resolve_prop(_text(_find(d, "version", ns)), props, project_vars)
        scope = _text(_find(d, "scope", ns)) or "compile"
        if gid and aid:
            deps.append({"gid": gid, "aid": aid, "ver": ver, "scope": scope})

    # DependencyManagement (project)
    dep_mgmt, pm_imports = _parse_dep_mgmt(root, ns, props=props, project_vars=project_vars)

    # Parent DependencyManagement + imported BOMs
    parent_dep_mgmt = []
    parent_bom_entries = []
    if p_gid and p_aid and p_ver:
        parent_root = _fetch_pom(p_gid, p_aid, p_ver)
        if parent_root is not None:
            pns_uri = parent_root.tag.split("}")[0].strip("{") if "}" in parent_root.tag else ""
            pns = {"m": pns_uri} if pns_uri else {}

            bom_props = {}
            bom_props_el = _find(parent_root, "properties", pns)
            if bom_props_el is not None:
                for child in list(bom_props_el):
                    bom_props[_localname(child.tag)] = _text(child)

            parent_dep_mgmt, parent_import_boms = _parse_dep_mgmt(parent_root, pns, props=bom_props, project_vars=None)
            parent_bom_entries = _collect_bom_imports(parent_import_boms, max_depth=2)

    # Build quick lookups for version resolution
    mgmt_index = {(g, a): (g, a, v) for (g, a, v) in dep_mgmt}
    parent_mgmt_index = {(g, a): (g, a, v) for (g, a, v) in parent_dep_mgmt}
    parent_bom_index = {(g, a): (g, a, v) for (g, a, v) in parent_bom_entries}

    def _resolve_effective_version(gid, aid, declared_ver):
        """Resolve effective version using declared version or from mgmt indices."""
        if declared_ver:
            return declared_ver
        for idx in (mgmt_index, parent_mgmt_index, parent_bom_index):
            if (gid, aid) in idx:
                return idx[(gid, aid)][2]  # version
        return None

    # ------------- Build Cytoscape elements -------------
    elements = []

    # Project node
    elements.append({
        "data": {"id": project_id, "label": project_label, "type": "project", "packaging": packaging}
    })

    # Parent node + edge
    if parent_id:
        elements.append({
            "data": {"id": parent_id, "label": f"{p_gid}:{p_aid}:{p_ver}", "type": "parent"}
        })
        elements.append({
            "data": {"id": f"{project_id}=>{parent_id}", "source": project_id, "target": parent_id, "label": "parent"}
        })

    # Dependency nodes + edges from project (+ origin classification)
    seen_nodes = set(el.get("data", {}).get("id") for el in elements if "data" in el)
    for dep in deps:
        gid, aid, ver = dep["gid"], dep["aid"], dep["ver"]
        eff_ver = _resolve_effective_version(gid, aid, ver)

        # Determine origin (central vs custom)
        # Prefer GAV check; fall back to GA if version is unresolved.
        is_central = False
        if eff_ver:
            is_central = _exists_on_maven_central_gav(gid, aid, eff_ver)
        else:
            # If artifact family exists on central, we treat it as central.
            is_central = _exists_on_maven_central_ga(gid, aid)

        origin = "central" if is_central else "custom"

        dep_node_id = f"dep|{gid}:{aid}"  # merge by GA
        if dep_node_id not in seen_nodes:
            elements.append({
                "data": {
                    "id": dep_node_id,
                    "label": f"{gid}:{aid}:{eff_ver or ver or ''}",
                    "type": "dependency",
                    "origin": origin
                }
            })
            seen_nodes.add(dep_node_id)
        else:
            # If node already existed (from another edge), try to retain 'central' if any edge says central
            for el in elements:
                if el.get("data", {}).get("id") == dep_node_id and el.get("data", {}).get("type") == "dependency":
                    # Upgrade to central if any detection says central
                    if el["data"].get("origin") != "central" and origin == "central":
                        el["data"]["origin"] = "central"
                    # Ensure best label carries resolved version if available
                    if eff_ver and el["data"].get("label", "").endswith(":"):
                        el["data"]["label"] = f"{gid}:{aid}:{eff_ver}"

        elements.append({
            "data": {
                "id": f"{project_id}=>{dep_node_id}|{dep['scope']}",
                "source": project_id,
                "target": dep_node_id,
                "label": dep["scope"]
            }
        })

    # Project-level dependencyManagement nodes + edges
    for (gid, aid, ver) in dep_mgmt:
        mgmt_id = f"mgmt|{gid}:{aid}"
        if not any(el.get("data", {}).get("id") == mgmt_id for el in elements):
            elements.append({
                "data": {"id": mgmt_id, "label": f"{gid}:{aid}:{ver or ''} (mgmt)", "type": "depMgmt"}
            })
        elements.append({
            "data": {"id": f"{project_id}=>{mgmt_id}", "source": project_id, "target": mgmt_id, "label": "manages"}
        })

    # Link dependencies to their managed entries (project-level)
    mgmt_index_simple = {(g, a): (g, a, v) for (g, a, v) in dep_mgmt}
    for dep in deps:
        key = (dep["gid"], dep["aid"])
        if key in mgmt_index_simple:
            mgmt_id = f"mgmt|{key[0]}:{key[1]}"
            dep_node_id = f"dep|{dep['gid']}:{dep['aid']}"
            elements.append({
                "data": {"id": f"{dep_node_id}=>{mgmt_id}", "source": dep_node_id, "target": mgmt_id, "label": "managed-by"}
            })

    # Parent-level dependencyManagement nodes + edges
    if parent_id:
        for (gid, aid, ver) in parent_dep_mgmt:
            pm_id = f"parentmgmt|{gid}:{aid}"
            if not any(el.get("data", {}).get("id") == pm_id for el in elements):
                elements.append({
                    "data": {"id": pm_id, "label": f"{gid}:{aid}:{ver or ''} (parent mgmt)", "type": "parentDepMgmt"}
                })
            elements.append({
                "data": {"id": f"{parent_id}=>{pm_id}", "source": parent_id, "target": pm_id, "label": "manages"}
            })

    # Imported BOM entries from Parent
    if parent_id:
        for (gid, aid, ver) in parent_bom_entries:
            bom_id = f"parentbom|{gid}:{aid}"
            if not any(el.get("data", {}).get("id") == bom_id for el in elements):
                elements.append({
                    "data": {"id": bom_id, "label": f"{gid}:{aid}:{ver or ''} (BOM)", "type": "parentBOM"}
                })
            elements.append({
                "data": {"id": f"{parent_id}=>{bom_id}", "source": parent_id, "target": bom_id, "label": "import"}
            })

    title = f"{project_label}"
    return elements, title

def get_project_summary(elements, default="Project"):
    """
    Return a short title/summary from elements (project node label).
    """
    for el in elements:
        data = el.get("data", {})
        if data.get("type") == "project":
            return data.get("label", default)
    return default
