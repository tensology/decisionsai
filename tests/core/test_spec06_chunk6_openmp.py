"""Fresh-process probes: both wheels and a threaded subprocess must coexist."""
import json
import subprocess
import sys

import pytest


def test_test_bootstrap_overrides_inherited_cocoa_without_opening_ui(monkeypatch):
    import ast
    import os
    from pathlib import Path

    monkeypatch.setenv("QT_QPA_PLATFORM", "cocoa")
    bootstrap = ast.parse((Path(__file__).parents[1] / "conftest.py").read_text())
    statements = []
    for statement in bootstrap.body:
        if isinstance(statement, ast.Import) and statement.names[0].name == "multiprocessing":
            break
        statements.append(statement)
    exec(compile(ast.Module(body=statements, type_ignores=[]), "conftest-bootstrap", "exec"), {})
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS dyld/OpenMP regression")
@pytest.mark.parametrize("imports", [
    "import torch; import sklearn.utils._openmp_helpers",
    "import sklearn.utils._openmp_helpers; import torch",
])
def test_one_openmp_runtime_and_threaded_child(tmp_path, imports, monkeypatch):
    monkeypatch.setenv("KMP_DUPLICATE_LIB_OK", "FALSE")
    code = imports + '''
import ctypes, concurrent.futures, subprocess, json
dyld = ctypes.CDLL(None)
dyld._dyld_image_count.restype = ctypes.c_uint
dyld._dyld_get_image_name.restype = ctypes.c_char_p
images = [dyld._dyld_get_image_name(i).decode() for i in range(dyld._dyld_image_count())]
with concurrent.futures.ThreadPoolExecutor(1) as pool:
    rc = pool.submit(subprocess.call, ["/usr/bin/true"], cwd="/tmp").result()
print(json.dumps({"openmp": [p for p in images if "libomp" in p or "libiomp" in p], "rc": rc}))
'''
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    evidence = json.loads(result.stdout)
    assert evidence["rc"] == 0
    assert len(evidence["openmp"]) == 1
    assert "sklearn/.dylibs/libomp.dylib" in evidence["openmp"][0]
