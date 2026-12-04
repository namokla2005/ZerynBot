"""Run the deployable Worker under Node's real Web Request/Response APIs."""
import ast
import json
import re
import shutil
import subprocess
from pathlib import Path


def test_public_edge_node_contract():
    node = shutil.which("node")
    assert node, "Node.js is required for the public-edge routing contract"
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, "--test", "infrastructure/public-edge/worker.test.mjs"],
        cwd=root, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_worker_csp_matches_flask_public_security_policy():
    root = Path(__file__).resolve().parents[1]
    factory = ast.parse((root / "dashboard/app_factory.py").read_text(encoding="utf-8"))
    policies = [
        ast.literal_eval(node.value)
        for node in ast.walk(factory)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "csp" for target in node.targets)
    ]
    assert len(policies) == 1, "Review Flask CSP before changing edge policy"
    worker = (root / "infrastructure/public-edge/worker.mjs").read_text(encoding="utf-8")
    match = re.search(r'const CSP = ("[^\n]+");', worker)
    assert match, "Expected an explicit CSP in the Worker"
    assert json.loads(match.group(1)) == policies[0]
