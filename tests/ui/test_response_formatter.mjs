import assert from 'node:assert/strict';
import test from 'node:test';

import {
    extractResponseMediaArtifacts,
    parseFileRef,
    renderInlineFileChipHtml,
    renderMediaArtifactsStripHtml,
    renderProgressTimelineHtml,
    splitProgressUpdates,
} from '../../distr/gui/web/static/development/threads/transcript/response-formatter.js';
import {
    classifyToolKind,
    friendlyToolLabel,
    toolIconSvg,
} from '../../distr/gui/web/static/development/threads/transcript/tool-icons.js';
import { renderUnifiedExecutionRailHtml } from '../../distr/gui/web/static/development/threads/transcript/execution-rail.js';
import { renderSwarmDeckHtml } from '../../distr/gui/web/static/development/threads/transcript/swarm-deck.js';

const esc = (v) =>
    String(v ?? '').replace(/[&<>"']/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch]);

test('splitProgressUpdates de-mashes concatenated progress lines from the screenshot', () => {
    const mashed =
        "10% done. Checking the date and whether today's sync has already run.Cluster is healthy on 5433, and the newest dump is from the 29th.40% done. The sync exited cleanly; confirming the restore line.60% done. Restore line present, zero restore errors.80% done. All checks passed.100% done. Today's sync completed successfully, so your local RelightSA database is current.";
    const { progress, body } = splitProgressUpdates(mashed);
    assert.equal(progress.length, 4);
    assert.equal(progress[0].pct, 10);
    assert.ok(progress[0].text.includes('run. Cluster is healthy'), 'repairs missing space after period');
    assert.equal(progress[1].pct, 40);
    assert.equal(progress[2].pct, 60);
    assert.equal(progress[3].pct, 80);
    assert.equal(body, "Today's sync completed successfully, so your local RelightSA database is current.");

    const timelineHtml = renderProgressTimelineHtml(progress, { escapeHtml: esc });
    assert.ok(timelineHtml.includes('Progress log'));
    assert.ok(timelineHtml.includes('4 updates'));
});

test('parseFileRef & renderInlineFileChipHtml turn code/media paths into clickable chips', () => {
    const pyRef = parseFileRef('distr/core/workflow/swarm_runtime.py:42');
    assert.deepEqual(pyRef, {
        path: 'distr/core/workflow/swarm_runtime.py',
        line: 42,
        kind: 'file',
        basename: 'swarm_runtime.py',
    });
    const chipHtml = renderInlineFileChipHtml(pyRef, { escapeHtml: esc });
    assert.ok(chipHtml.includes('data-file-peek-path="distr/core/workflow/swarm_runtime.py"'));
    assert.ok(chipHtml.includes('data-file-peek-line="42"'));
    assert.ok(chipHtml.includes('swarm_runtime.py:42'));

    // Never misclassify domains like example.com
    assert.equal(parseFileRef('example.com'), null);

    const mp4Ref = parseFileRef('file:///tmp/render/intro.mp4');
    assert.equal(mp4Ref.kind, 'video');
    const videoChip = renderInlineFileChipHtml(mp4Ref, { escapeHtml: esc });
    assert.ok(videoChip.includes('data-media-preview-kind="video"'));
});

test('extractResponseMediaArtifacts detects images, videos, and audio for clickable media strip', () => {
    const reply = 'Generated hero via Nano Banana at `assets/hero.png` and rendered `tmp/intro_final.mp4` plus `tmp/voice.wav`.';
    const arts = extractResponseMediaArtifacts(reply, 9);
    assert.equal(arts.length, 3);
    assert.deepEqual(
        arts.map((a) => a.kind),
        ['image', 'video', 'audio']
    );
    const strip = renderMediaArtifactsStripHtml(arts, { escapeHtml: esc });
    assert.ok(strip.includes('/api/projects/9/files/media?path=assets%2Fhero.png'));
    assert.ok(strip.includes('Click to play video'));
    assert.ok(strip.includes('Click to play audio'));
});

test('tool-icons classifies Nano Banana, Cutroom video, terminal, and swarm accurately', () => {
    assert.equal(classifyToolKind({ tool_name: 'image-generator', summary: 'nano banana hero' }), 'nano_banana');
    assert.equal(classifyToolKind({ tool_name: 'cutroom_render' }), 'video');
    assert.equal(classifyToolKind({ tool_name: 'run_command' }, 'pytest tests/'), 'tests');
    assert.equal(classifyToolKind({ tool_name: 'run_command' }, 'ls -la'), 'commands');
    assert.equal(classifyToolKind({ tool_name: 'spawn_subagent' }), 'swarm');

    assert.ok(toolIconSvg('nano_banana').includes('<svg'));
    assert.equal(friendlyToolLabel('nano_banana', { running: true }), 'Generating image (Nano Banana)');
});

test('Unified Execution Rail embeds inline Swarm Deck and auto-collapses on done', () => {
    const runningHtml = renderUnifiedExecutionRailHtml({
        key: 'turn:1',
        title: 'Syncing database',
        status: 'running',
        steps: [
            { title: 'Check cluster', status: 'done' },
            { title: 'Restore dump', status: 'in_progress' },
        ],
        loopPass: 2,
        loopMax: 3,
        elapsedText: '14s',
        subagents: [
            { id: 'sub-1', role: 'Scout', status: 'running', current_tool: 'search_files', current_action: 'Scanning backups' },
        ],
        escapeHtml: esc,
    });
    assert.ok(runningHtml.includes('open'));
    assert.ok(runningHtml.includes('1/2 steps'));
    assert.ok(runningHtml.includes('Pass 2/3'));
    assert.ok(runningHtml.includes('data-swarm-deck'));
    assert.ok(runningHtml.includes('data-swarm-steer-toggle="sub-1"'));

    const doneHtml = renderUnifiedExecutionRailHtml({
        key: 'turn:1',
        title: 'Completed work',
        status: 'done',
        steps: [{ title: 'Check cluster', status: 'done' }],
        elapsedText: '14s',
        filesEditedCount: 3,
        escapeHtml: esc,
    });
    assert.ok(!doneHtml.includes(' open>'));
    assert.ok(doneHtml.includes('3 files edited'));
});

test('Swarm Deck renders Steer/Stop for active workers and folds when finished', () => {
    const html = renderSwarmDeckHtml(
        [
            { id: 'w1', role: 'Researcher', status: 'completed', output: 'Found 3 files' },
            { id: 'w2', role: 'Verifier', status: 'completed', output: 'All tests passed' },
        ],
        { escapeHtml: esc }
    );
    assert.ok(html.includes('Swarm · 2 workers finished'));
    assert.ok(!html.includes('data-swarm-stop'));
});
