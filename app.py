from flask import Flask, render_template, request
import xml.etree.ElementTree as ET
import requests
from datetime import datetime


############################################################
# REQUIRED: Sonatype requires a User-Agent header (403 fix)
############################################################
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; PomAnalyzer/1.0; +https://localhost)"
}

############################################################
# Helper Functions
############################################################

def text(elem):
    return elem.text.strip() if elem is not None and elem.text else ""

def localname(tag):
    return tag.split("}", 1)[1] if "}" in tag else tag

def qualify(path):
    """Prefix XML path with namespace alias m:"""
    return "/".join(f"m:{p}" for p in path.split("/"))

def find(elem, path, ns):
    return elem.find(qualify(path), ns)

def findall(elem, path, ns):
    return elem.findall(qualify(path), ns)

def resolve_prop(value, props, project_vars):
    """Resolve ${property} and ${project.xxx}"""
    if not value:
        return value
    value = value.strip()
    if value.startswith("${") and value.endswith("}"):
        key = value[2:-1]
        if key in project_vars:
            return project_vars[key]
        return props.get(key, value)
    return value


############################################################
# Maven Central API calls
############################################################

def get_latest_version(group, artifact):
    """Return latest version from Maven Central."""
    try:
        url = "https://search.maven.org/solrsearch/select"
        r = requests.get(url,
                         params={"q": f'g:"{group}" AND a:"{artifact}"',
                                 "rows": 1, "wt": "json", "core": "gav"},
                         headers=HEADERS, timeout=6)
        r.raise_for_status()
        docs = r.json().get("response", {}).get("docs", [])
        if docs:
            return docs[0].get("latestVersion") or docs[0].get("v")
    except:
        return None
    return None


def build_maven_central_link(group, artifact, version):
    """Return artifact page or search link."""
    if version:
        return f"https://central.sonatype.com/artifact/{group}/{artifact}/{version}/jar"
    return f'https://central.sonatype.com/search?q=g:"{group}" AND a:"{artifact}"'


############################################################
# Fetch POM from Maven Central
############################################################

def fetch_pom(group, artifact, version):
    try:
        base = "https://repo1.maven.org/maven2"
        path = f"{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.pom"
        url = f"{base}/{path}"
        r = requests.get(url, headers=HEADERS, timeout=6)
        if r.status_code != 200:
            return None
        return ET.fromstring(r.text)
    except:
        return None


############################################################
# Collect modules & repos
############################################################

def get_modules(root, ns):
    return {text(m) for m in findall(root, "modules/module", ns)}

def get_repositories(root, ns):
    urls = []
    for r in findall(root, "repositories/repository", ns):
        url = text(find(r, "url", ns))
        if url:
            urls.append(url)
    return urls


############################################################
# Classification
############################################################

def same_org_prefix(project_group, dep_group):
    if not project_group or not dep_group:
        return False
    return dep_group == project_group or dep_group.startswith(project_group + ".")

def classify_dependency(dep, ctx):
    gid, aid, ver = dep
    latest = get_latest_version(gid, aid)

    if latest:
        return "central", f"Found on Maven Central (latest={latest})"

    if aid in ctx["modules"]:
        return "internal-module", "Matches a local <module>"

    if same_org_prefix(ctx["groupId"], gid):
        return "private/org", "Same groupId prefix as project"

    if ctx["repositories"]:
        return "non-central", f"Project defines custom repositories"

    return "unknown", "Not found on Maven Central"


############################################################
# Flask Application
############################################################

app = Flask(__name__)


@app.route("/", methods=["GET", "POST"])
def upload():
    if request.method == "POST":
        file = request.files.get("file")

        if not file or not file.filename.endswith("pom.xml"):
            return render_template("upload.html",
                                   error="Please upload a valid pom.xml file")

        try:
            xml = file.read().decode("utf-8-sig")
            root = ET.fromstring(xml)

            ns_uri = root.tag.split("}")[0].strip("{") if "}" in root.tag else ""
            ns = {"m": ns_uri} if ns_uri else {}

            # Basic identifiers
            groupId = text(find(root, "groupId", ns)) or text(find(root, "parent/groupId", ns))
            artifactId = text(find(root, "artifactId", ns))
            version = text(find(root, "version", ns)) or text(find(root, "parent/version", ns))
            packaging = text(find(root, "packaging", ns)) or "jar"

            # Modules / repos
            modules = get_modules(root, ns)
            repos = get_repositories(root, ns)

            # Parent POM
            parent_groupId = text(find(root, "parent/groupId", ns))
            parent_artifactId = text(find(root, "parent/artifactId", ns))
            parent_version = text(find(root, "parent/version", ns))
            parent_relativePath = text(find(root, "parent/relativePath", ns)) or "(default)"

            # Properties
            props = {}
            props_el = find(root, "properties", ns)
            if props_el:
                for c in props_el:
                    props[localname(c.tag)] = text(c)

            project_vars = {
                "project.version": version,
                "project.groupId": groupId,
                "project.artifactId": artifactId
            }

            # Plugins
            plugins = []
            for p in findall(root, "build/plugins/plugin", ns):
                gid = text(find(p, "groupId", ns)) or "org.apache.maven.plugins"
                aid = text(find(p, "artifactId", ns))
                ver = resolve_prop(text(find(p, "version", ns)), props, project_vars)
                plugins.append((gid, aid, ver))

            # Dependencies
            main_deps = []
            test_deps = []

            for d in findall(root, "dependencies/dependency", ns):
                gid = resolve_prop(text(find(d, "groupId", ns)), props, project_vars)
                aid = resolve_prop(text(find(d, "artifactId", ns)), props, project_vars)
                ver = resolve_prop(text(find(d, "version", ns)), props, project_vars)
                scope = text(find(d, "scope", ns))

                dep = (gid, aid, ver)
                if scope == "test":
                    test_deps.append(dep)
                else:
                    main_deps.append(dep)

            all_deps = main_deps + test_deps

            ######################################################
            # Smart Update Checker SEPARATED
            ######################################################

            ctx = {"groupId": groupId, "modules": modules, "repositories": repos}

            version_updates_central = []
            version_updates_custom = []

            for gid, aid, ver in all_deps:
                dep = (gid, aid, ver)
                cls, reason = classify_dependency(dep, ctx)

                if cls == "central":
                    latest = get_latest_version(gid, aid)
                    version_updates_central.append({
                        "groupId": gid,
                        "artifactId": aid,
                        "current": ver,
                        "latest": latest,
                        "up_to_date": (latest == ver),
                        "link": build_maven_central_link(gid, aid, latest),
                        "class": cls,
                        "reason": reason
                    })
                else:
                    version_updates_custom.append({
                        "groupId": gid,
                        "artifactId": aid,
                        "current": ver,
                        "class": cls,
                        "reason": reason,
                        "latest": "",
                        "up_to_date": False,
                        "link": None
                    })

            return render_template(
                "upload.html",
                filename=file.filename,
                groupId=groupId,
                artifactId=artifactId,
                version=version,
                packaging=packaging,
                parent_groupId=parent_groupId,
                parent_artifactId=parent_artifactId,
                parent_version=parent_version,
                parent_relativePath=parent_relativePath,
                properties=props,
                plugins=plugins,
                main_deps=main_deps,
                test_deps=test_deps,
                version_updates_central=version_updates_central,
                version_updates_custom=version_updates_custom,
            )

        except ET.ParseError:
            return render_template("upload.html",
                                   error="Invalid XML: Could not parse pom.xml.")
        except Exception as e:
            return render_template("upload.html", error=str(e))

    return render_template("upload.html",
                           current_year=datetime.now().year)


############################################################
# Run Server
############################################################

if __name__ == "__main__":
    app.run(host="localhost", port=5000, debug=True)