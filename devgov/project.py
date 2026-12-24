"""Initialize a project's own scope from packaged canonical governance defaults."""
from importlib import resources
import json
from pathlib import Path
import shutil
import tempfile

from .core import Registry, canonical, read_json, require


def initialize_project(root, project_id, goal, criterion, argv):
    root = Path(root).resolve()
    for value in (project_id, goal, criterion):
        require(isinstance(value, str) and value.strip(), "project ID, goal and acceptance criterion are required")
    require(isinstance(argv, list) and argv and all(isinstance(x, str) and x for x in argv), "check argv must be a nonempty string array")
    require(not (root / "governance").exists(), "project governance already exists; initialization never overwrites it")
    ignore_path = root / ".gitignore"
    require(not ignore_path.is_symlink(), "initialization cannot edit a symlinked .gitignore")
    packaged = Path(str(resources.files("devgov").joinpath("templates/governance")))
    source = packaged if packaged.is_dir() else Path(__file__).resolve().parents[1] / "governance"
    require(source.is_dir(), "canonical governance templates are unavailable; reinstall XDG")
    root.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".xdg-init-", dir=root))
    try:
        governance = temporary / "governance"
        governance.mkdir()
        framework = read_json(source / "framework.json")
        # Discovery examples from XDG development are not this project's choices
        # or qualifications. Operators explicitly configure their own catalog.
        catalog = framework["model_catalog"]
        catalog.update({"status": "unconfigured", "as_of": None, "models": [], "sources": {}})
        catalog["resident_products"]["examples"] = []
        (governance / "framework.json").write_bytes(canonical(framework) + b"\n")
        (governance / "records").mkdir()
        # Export only records explicitly designated as reusable. A new local
        # decision or grant stays local unless its author opts it in deliberately.
        for path in sorted((source / "records").glob("*.json")):
            record = read_json(path)
            if record.get("bootstrap") is True:
                shutil.copy2(path, governance / "records" / path.name)
        project = {
            "schema_version": 1, "id": project_id, "status": "configured",
            "components": {
                "application": ["*"],
                "runtime": ["src/*", "app/*", "lib/*"],
                "verification": ["tests/*", ".github/*"],
                "governance": ["governance/*"],
                "documentation": ["README*.md", "AGENTS*.md", "CONTRIBUTING*.md", "docs/*"],
                "packaging": ["pyproject.toml", "package.json", "LICENSE", "NOTICE"],
                "node_core": []
            },
            "protected_paths": ["governance/*", "tests/*", ".github/*", "AGENTS*.md", "LICENSE", "NOTICE"],
            "budgets": read_json(source / "project.json")["budgets"]
        }
        project["checks"] = {"CHK-PROJECT": {"layer": "acceptance", "argv": argv,
                             "timeout_s": 60, "covers": ["REQ-PROJECT"]}}
        project["stages"] = {name: {"budget_s": 70, "checks": ["CHK-PROJECT"]}
                             for name in ("local", "pr", "release")}
        record = {"id": "REQ-PROJECT", "kind": "requirement", "status": "active",
                  "scope": ["application"], "depends_on": ["POL-001", "POL-002"],
                  "data": {"goal": goal, "acceptance": criterion}}
        target = {"schema_version": 1, "status": "configured",
                  "targets": {"product": {"title": goal, "required_ids": ["OBL-PROJECT"],
                                            "optional_ids": [], "audit_ids": ["AUD-PROJECT"]}},
                  "obligations": [{"id": "OBL-PROJECT", "title": goal, "owner": "worker",
                      "layer": "L3A", "priority": 100, "depends_on": [], "record_ids": ["REQ-PROJECT"],
                      "criteria": [{"id": "AC-PROJECT", "statement": criterion, "verification": "independent_hybrid"}]}],
                  "audits": [{"id": "AUD-PROJECT", "scope": "Independently verify the declared goal, real use, missing capabilities and residual findings: " + criterion}]}
        for name, value in (("project.json", project), ("continuity.json", target),
                            ("records/REQ-PROJECT.json", record)):
            (governance / name).write_bytes(canonical(value) + b"\n")
        Registry(temporary)
        require(not (root / "governance").exists(), "concurrent initialization detected")
        governance.rename(root / "governance")
        original = ignore_path.read_bytes() if ignore_path.exists() else b""
        lines = original.decode("utf-8").splitlines()
        additions = [v for v in (".evidence/", "__pycache__/", "*.py[cod]") if v not in lines]
        if additions:
            # New files are LF on every host. Preserve the existing user's bytes
            # (including mixed line endings); only append the missing entries.
            eol = b"\r\n" if b"\r\n" in original else b"\n"
            separator = eol if original and not original.endswith((b"\n", b"\r")) else b""
            with ignore_path.open("ab") as stream:
                stream.write(separator + eol.join(v.encode("ascii") for v in additions) + eol)
    finally:
        shutil.rmtree(temporary)
    return {"status": "initialized", "project_id": project_id, "root": str(root),
            "snapshot": Registry(root).snapshot, "target_id": "product",
            "agent_entry": "Run xdg context --path PATH and xdg plan --stage local before editing. "
                           "After committing, run xdg verify --stage local and retain report_path.",
            "note": "Initialization grants no approval and installs no hooks or CI. Use xdg-pre-push explicitly for a local "
                    "guard; require independent verification at the actual publication boundary."}
