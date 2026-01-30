from flask import Flask, render_template, request
import xml.etree.ElementTree as ET
import requests
from datetime import datetime


# Try to keep your graph feature, but degrade gracefully if graph.py is missing
try:
    from graph import build_graph_elements_from_pom, get_project_summary
    GRAPH_AVAILABLE = True
except Exception:
    GRAPH_AVAILABLE = False

app = Flask(__name__)

# ---------------------------
# Utility helpers
# ---------------------------

def text(elem):
    return elem.text.strip() if elem is not None and elem.text else ""

def localname(tag):
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag

def qualify_path(path):
    return "/".join(f"m:{p}" for p in path.split("/"))

def find(elem, path, ns):
    return elem.find(qualify_path(path), ns)

def findall(elem, path, ns):
    return elem.findall(qualify_path(path), ns)

def resolve_property(value, props, project_vars=None):
    if not value:
        return value
    value = value.strip()
    if value.startswith("${") and value.endswith("}"):
        key = value[2:-1]
        if project_vars and key in project_vars:
            return project_vars[key]
        return props.get(key, value)
    return value

def get_latest_version(group, artifact):
    """
    Query Maven Central for the latest version of a G:A.
    Returns None if not found or on errors.
    """
    if not group or not artifact:
        return None
    url = "https://search.maven.org/solrsearch/select"
    params = {
        "q": f'g:"{group}" AND a:"{artifact}"',
        "rows": 1,
        "wt": "json",
        "core": "gav"
    }
    try:
        r = requests.get(url, params=params, timeout=6)
        r.raise_for_status()
        data = r.json()
        docs = data.get("response", {}).get("docs", [])
        if docs:
            return docs[0].get("latestVersion") or docs[0].get("v")
    except Exception:
        return None
    return None

def fetch_pom(groupId, artifactId, version):
    """
    Fetch a POM from Maven Central (repo1) and return its ElementTree root.
    """
    try:
        base = "https://repo1.maven.org/maven2"
        path = f"{groupId.replace('.', '/')}/{artifactId}/{version}/{artifactId}-{version}.pom"
        url = f"{base}/{path}"
        r = requests.get(url, timeout=8)
        if r.status_code != 200:
            return None
        return ET.fromstring(r.text)
    except Exception:
        return None

def parse_dep_mgmt(root, ns, props=None, project_vars=None):
    """
    Parse <dependencyManagement> entries.
    Returns (entries, imports) where:
      - entries: list of (gid, aid, ver)
      - imports: list of (gid, aid, ver) for BOMs (type=pom, scope=import)
    """
    props = props or {}
    entries, imports = [], []
    for d in findall(root, "dependencyManagement/dependencies/dependency", ns):
        gid = resolve_property(text(find(d, "groupId", ns)), props, project_vars)
        aid = resolve_property(text(find(d, "artifactId", ns)), props, project_vars)
        ver = resolve_property(text(find(d, "version", ns)), props, project_vars)
        typ = text(find(d, "type", ns))
        scope = text(find(d, "scope", ns))
        if typ == "pom" and scope == "import":
            imports.append((gid, aid, ver))
        else:
            entries.append((gid, aid, ver))
    return entries, imports

def collect_bom_imports(imports, max_depth=2, seen=None):
    """
    Resolve dependencyManagement BOM imports recursively and collect their managed GAVs.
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
        pom_root = fetch_pom(gid, aid, ver)
        if pom_root is None:
            continue
        pns_uri = pom_root.tag.split("}")[0].strip("{") if "}" in pom_root.tag else ""
        pns = {"m": pns_uri} if pns_uri else {}
        bom_props = {}
        bom_props_el = find(pom_root, "properties", pns)
        if bom_props_el is not None:
            for child in list(bom_props_el):
                bom_props[localname(child.tag)] = text(child)
        entries, nested_imports = parse_dep_mgmt(pom_root, pns, props=bom_props, project_vars=None)
        collected.extend(entries)
        if nested_imports and max_depth > 0:
            collected.extend(collect_bom_imports(nested_imports, max_depth=max_depth - 1, seen=seen))
    return collected

# ---------------------------
# NEW: Helpers to separate custom vs Maven dependencies
# ---------------------------

def get_modules(root, ns):
    """Collect artifactIds of modules in a multi-module reactor."""
    modules = []
    for m in findall(root, "modules/module", ns):
        if m is not None and m.text:
            modules.append(m.text.strip())
    return set(modules)

def get_repositories(root, ns):
    """Collect repository URLs declared under <repositories>."""
    repos = []
    for r in findall(root, "repositories/repository", ns):
        url = text(find(r, "url", ns))
        if url:
            repos.append(url)
    return repos

def same_org_prefix(project_group, dep_group):
    """
    Heuristic: dependency group is considered 'org-internal'
    when it equals the project group or starts with '<projGroup>.'.
    """
    if not project_group or not dep_group:
        return False
    return dep_group == project_group or dep_group.startswith(project_group + ".")

def classify_dependency(dep, project_ctx):
    """
    Classify a dependency into:
      - 'central'          : found on Maven Central
      - 'internal-module'  : matches a <module> in the reactor
      - 'private/org'      : groupId shares the project's org prefix
      - 'non-central'      : not on Central but the project declares extra repos
      - 'unknown'          : fallback
    Returns (label, reason)
    """
    gid, aid, ver = dep
    latest = get_latest_version(gid, aid)  # check Maven Central
    if latest is not None:
        return ("central", f"Found on Maven Central (latest={latest})")

    # Not on central -> heuristic classification
    if aid in project_ctx.get("modules", set()):
        return ("internal-module", "Matches <modules> in this reactor")

    if same_org_prefix(project_ctx.get("groupId"), gid):
        return ("private/org", f"GroupId '{gid}' matches project/group org prefix")

    repos = project_ctx.get("repositories", [])
    if repos:
        return ("non-central", f"Not on Central; project declares extra repositories: {', '.join(repos)}")

    return ("unknown", "Not on Central and no matching internal heuristics")

# ---------------------------
# NEW: Build Maven Central link for an artifact
# ---------------------------

def build_maven_central_link(gid: str, aid: str, latest: str ) -> str:
    """
    If latest is known, return the direct artifact page for that version.
    Otherwise return a search link for G:A on Maven Central.
    """
    if gid is None:
        gid = ""
    if aid is None:
        aid = ""
    if latest:
        return f"https://central.sonatype.com/artifact/{gid}/{aid}/{latest}/jar"
    # Fallback: encoded search query
    q_gid = gid.replace('"', '%22')
    q_aid = aid.replace('"', '%22')
    return f'https://central.sonatype.com/search?q=g:%22{q_gid}%22%20AND%20a:%22{q_aid}%22'

# ---------------------------
# Upload & analyze POM at "/"
# ---------------------------

@app.route("/", methods=["GET", "POST"])
def upload_file():
    if request.method == "POST":
        file = request.files.get("file")
        if not file or not file.filename.endswith("pom.xml"):
            return render_template("upload.html", error="Please upload a valid pom.xml file")
        try:
            xml_content = file.read().decode("utf-8-sig", errors="replace")
            root = ET.fromstring(xml_content)
            ns_uri = root.tag.split("}")[0].strip("{") if "}" in root.tag else ""
            ns = {"m": ns_uri} if ns_uri else {}

            groupId = text(find(root, "groupId", ns)) or text(find(root, "parent/groupId", ns))
            artifactId = text(find(root, "artifactId", ns))
            version = text(find(root, "version", ns)) or text(find(root, "parent/version", ns))
            packaging = text(find(root, "packaging", ns)) or "jar"

            # NEW: gather modules and repositories
            modules = get_modules(root, ns)
            repositories = get_repositories(root, ns)

            parent_groupId = text(find(root, "parent/groupId", ns))
            parent_artifactId = text(find(root, "parent/artifactId", ns))
            parent_version = text(find(root, "parent/version", ns))
            parent_relativePath = text(find(root, "parent/relativePath", ns)) or "(default)"

            # Properties & project vars
            props = {}
            properties_elem = find(root, "properties", ns)
            if properties_elem is not None:
                for child in properties_elem:
                    props[localname(child.tag)] = text(child)

            project_vars = {
                "project.version": version,
                "project.groupId": groupId,
                "project.artifactId": artifactId
            }

            # Plugins
            plugins = []
            for plugin in findall(root, "build/plugins/plugin", ns):
                gid = text(find(plugin, "groupId", ns)) or "org.apache.maven.plugins"
                aid = text(find(plugin, "artifactId", ns))
                ver = resolve_property(text(find(plugin, "version", ns)), props, project_vars)
                plugins.append((gid, aid, ver))

            # Dependency management / BOMs
            dep_mgmt_list, project_import_boms = parse_dep_mgmt(root, ns, props=props, project_vars=project_vars)

            parent_dep_mgmt_list = []
            parent_bom_entries = []
            if parent_groupId and parent_artifactId and parent_version:
                parent_root = fetch_pom(parent_groupId, parent_artifactId, parent_version)
                if parent_root is not None:
                    pns_uri = parent_root.tag.split("}")[0].strip("{") if "}" in parent_root.tag else ""
                    pns = {"m": pns_uri} if pns_uri else {}
                    bom_props = {}
                    bom_props_el = find(parent_root, "properties", pns)
                    if bom_props_el is not None:
                        for child in bom_props_el:
                            bom_props[localname(child.tag)] = text(child)
                    parent_dep_mgmt_list, parent_import_boms = parse_dep_mgmt(parent_root, pns, props=bom_props, project_vars=None)
                    parent_bom_entries = collect_bom_imports(parent_import_boms, max_depth=2)

            # Dependencies
            main_deps, test_deps = [], []
            for d in findall(root, "dependencies/dependency", ns):
                gid = resolve_property(text(find(d, "groupId", ns)), props, project_vars)
                aid = resolve_property(text(find(d, "artifactId", ns)), props, project_vars)
                ver = resolve_property(text(find(d, "version", ns)), props, project_vars)
                scope = text(find(d, "scope", ns))
                entry = (gid, aid, ver)
                if scope == "test":
                    test_deps.append(entry)
                else:
                    main_deps.append(entry)

            # Version updates (Maven Central lookup) + direct link
            version_updates = []
            all_deps = dep_mgmt_list + main_deps + test_deps
            for gid, aid, ver in all_deps:
                latest = get_latest_version(gid, aid)
                link = build_maven_central_link(gid or "", aid or "", latest)

                version_updates.append({
                    "groupId": gid or "",
                    "artifactId": aid or "",
                    "current": ver or "",
                    "latest": latest or "",
                    "up_to_date": (latest is not None and ver is not None and latest == ver),
                    "link": link
                })

            # NEW: classify and separate dependencies
            project_ctx = {
                "groupId": groupId,
                "modules": modules,
                "repositories": repositories
            }

            classified = []
            for dep in all_deps:
                label, reason = classify_dependency(dep, project_ctx)
                classified.append({
                    "groupId": dep[0] or "",
                    "artifactId": dep[1] or "",
                    "version": dep[2] or "",
                    "class": label,
                    "reason": reason
                })

            # Split for UI
            maven_deps = [c for c in classified if c["class"] == "central"]
            custom_deps = [c for c in classified if c["class"] in ("internal-module", "private/org", "non-central", "unknown")]

            return render_template(
                "upload.html",
                filename=file.filename,
                groupId=groupId or "",
                artifactId=artifactId or "",
                version=version or "",
                packaging=packaging or "jar",
                parent_groupId=parent_groupId or "",
                parent_artifactId=parent_artifactId or "",
                parent_version=parent_version or "",
                parent_relativePath=parent_relativePath or "",
                properties=props,
                plugins=plugins,
                dep_mgmt=dep_mgmt_list,
                parent_dep_mgmt=parent_dep_mgmt_list,
                parent_bom_entries=parent_bom_entries,
                main_deps=main_deps,
                test_deps=test_deps,
                version_updates=version_updates,
                # NEW: expose to template
                modules=sorted(modules),
                repositories=repositories,
                maven_deps=maven_deps,
                custom_deps=custom_deps,
            )
        except ET.ParseError as e:
            return render_template("upload.html", error=f"XML parse error: {e}")
        except Exception as e:
            return render_template("upload.html", error=f"Unexpected error: {e}")

    # GET
    return render_template("upload.html", current_year=datetime.now().year,app_version="1.0.0")

# ---------------------------
# Graph route at "/graph"
# ---------------------------

@app.route("/graph", methods=["GET", "POST"])
def graph_view():
    """
    Upload a pom.xml and visualize as a graph with Cytoscape.js
    """
    if request.method == "POST":
        file = request.files.get("file")
        if not file or not file.filename.endswith("pom.xml"):
            return render_template("graph.html", error="Please upload a valid pom.xml file")

        try:
            if not GRAPH_AVAILABLE:
                return render_template("graph.html", error="Graph feature requires 'graph.py' with build_graph_elements_from_pom and get_project_summary.")
            xml_content = file.read().decode("utf-8-sig", errors="replace")
            elements, title = build_graph_elements_from_pom(xml_content)
            summary = get_project_summary(elements, default="Project")
            return render_template("graph.html",
                                   filename=file.filename,
                                   title=title,
                                   summary=summary,
                                   elements=elements)
        except ET.ParseError as e:
            return render_template("graph.html", error=f"XML parse error: {e}")
        except Exception as e:
            return render_template("graph.html", error=f"Unexpected error: {e}")

    # GET
    return render_template("graph.html")

if __name__ == "__main__":
    app.run(host="localhost", port=5000, debug=True)