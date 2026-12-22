// Persistent warm validation worker for DecisionsAI Planning.
// Uses the exact canonical browser wireframe.js and mermaid.min.js implementations,
// kept warm in memory across requests to eliminate cold Node startup and bundle parse overhead.
import { readFile } from 'node:fs/promises';
import readline from 'node:readline';
import vm from 'node:vm';

const WIREFRAME_URL = new URL('../../gui/web/static/development/planning/wireframe.js', import.meta.url);
const MERMAID_URL = new URL('../../gui/web/static/vendor/mermaid/mermaid.min.js', import.meta.url);

let wireModPromise = null;
let mermaidCtxPromise = null;

function getWireframeModule() {
    if (!wireModPromise) {
        wireModPromise = (async () => {
            const rendererSource = await readFile(WIREFRAME_URL, 'utf8');
            return await import(`data:text/javascript;base64,${Buffer.from(rendererSource).toString('base64')}`);
        })().catch((err) => {
            wireModPromise = null;
            throw err;
        });
    }
    return wireModPromise;
}

function getMermaidContext() {
    if (!mermaidCtxPromise) {
        mermaidCtxPromise = (async () => {
            const context = vm.createContext({ setTimeout, clearTimeout });
            const mermaidSource = await readFile(MERMAID_URL, 'utf8');
            vm.runInContext(mermaidSource, context);
            context.mermaid.initialize({ startOnLoad: false, securityLevel: 'strict' });
            return context;
        })().catch((err) => {
            mermaidCtxPromise = null;
            throw err;
        });
    }
    return mermaidCtxPromise;
}

async function handleWire(req) {
    const { parseWireframe, renderWireframe } = await getWireframeModule();
    const ast = parseWireframe(req.source);
    let diagnostics = ast.diagnostics;
    if (req.page_id !== undefined && !ast.screens.some(screen => screen.id === req.page_id || screen.attrs.id === req.page_id)) {
        diagnostics.push({ severity: 'error', line: 1, message: 'Selected page no longer exists in this wireframe.' });
    }
    if (!diagnostics.some(item => item.severity === 'error')) {
        diagnostics = ast.screens.flatMap(screen => renderWireframe(req.source, '', screen.id).diagnostics);
    }
    const references = [];
    function collect(node) {
        for (const attribute of ['bind', 'binding', 'requirement', 'asset']) {
            if (node.attrs[attribute]) references.push({ attribute, value: node.attrs[attribute], line: node.line });
        }
        node.children.forEach(collect);
    }
    ast.screens.forEach(collect);
    return { diagnostics, references };
}

async function handleMermaid(req) {
    const context = await getMermaidContext();
    try {
        const parsed = await context.mermaid.parse(req.source);
        return { valid: true, diagram_type: parsed.diagramType };
    } catch (error) {
        return { valid: false, error: String(error?.message || error || 'Invalid syntax.').slice(0, 1000) };
    }
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on('line', async (line) => {
    if (!line.trim()) return;
    let id = null;
    try {
        if (line.length > 750000) throw new Error('Validation input exceeds limit.');
        const req = JSON.parse(line);
        id = req.id ?? null;
        let result;
        if (req.kind === 'wire') {
            result = await handleWire(req);
        } else if (req.kind === 'mermaid') {
            result = await handleMermaid(req);
        } else {
            throw new Error(`Unsupported validation kind: ${req.kind}`);
        }
        process.stdout.write(JSON.stringify({ id, ok: true, result }) + '\n');
    } catch (err) {
        process.stdout.write(JSON.stringify({ id, ok: false, error: String(err?.message || err) }) + '\n');
    }
});
