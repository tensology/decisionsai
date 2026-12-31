"""Compare/final-render finishes are bounded, cancellable and cache-busted."""
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / 'distr/gui/web/static/development'


def test_compare_finish_node_regression():
    result = subprocess.run(
        ['node', '--test', str(ROOT / 'tests/js/compare_finish.test.mjs')],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_compare_finish_wiring_and_cache_busts():
    conv = (STATIC / 'planning/conversation.js').read_text()
    index = (STATIC / 'planning/index.js').read_text()
    fidelity = (STATIC / 'planning/fidelity-compare.js').read_text()
    stencil = (STATIC / 'planning/stencil-comparison.js').read_text()

    assert "import { mountStencilComparison } from './stencil-comparison.js?v=20270113-compare1';" in conv
    assert "import { inspectPair, withTimeout } from './fidelity-compare.js?v=20270113-compare1';" in conv
    assert "import { createPlanConversation } from './conversation.js?v=20270114-deterministic1';" in index
    assert "import('./planning/index.js?v=20270114-deterministic1')" in (STATIC / 'app.js').read_text()

    # Compare only waits while a probe is actually allowed to run; a finished
    # timeout/failure clears the loading flag in finally and ignores stale results.
    assert 'session.probedStencilLoading?.[screenKey] || (allowProbe && !probed)' in conv
    assert 'delete session.probedStencilLoading[screenKey];' in conv
    assert 'const stale = () => controller.signal.aborted || session.stencilTokens[screenKey] !== token;' in conv
    assert 'cancelStencilProbes(session, screenKey);' in conv
    assert 'cancelStencilProbes(session);' in conv
    assert "if (err?.name !== 'AbortError') host.toast?." in conv
    assert "if (err?.name !== 'AbortError') {" in conv
    assert "root.querySelector('.plan-fidelity[open]')?.close();" in conv
    assert 'inspectPair(preview, (signal) => api(url, { signal })' in conv

    assert 'export function withTimeout(task, ms, signal)' in fidelity
    assert 'Saved comparison unavailable.' in fidelity
    assert 'Comparison unavailable · Image missing or mismatched dimensions' in fidelity
    assert 'export function loadCaptureImage(image, url' in stencil
    assert 'Capture unavailable.' in stencil
