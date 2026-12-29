// Validate native .pen imports independently of the Decisions writer.
import {readFileSync, writeFileSync, mkdtempSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import assert from 'node:assert/strict';
import {parsePenFile} from '../plugins/open-pencil-cli/node_modules/@open-pencil/pen/dist/index.js';

function check(path) {
    const data = readFileSync(path, 'utf8');
    const graph = parsePenFile(data);
    const doc = JSON.parse(data);
    const nodes = [];
    const visit = node => {
        const actual = graph.nodes.get(node.id);
        assert.ok(actual,node.id);
        assert.equal(actual.type,node.reusable?'COMPONENT':node.type.toUpperCase());
        assert.deepEqual(actual.childIds,(node.children || []).map(c=>c.id));
        for (const field of ['x','y','width','height']) {
            assert.ok(Math.abs(actual[field]-node[field])<0.01, node.id+' '+field+' '+actual[field]+' '+node[field]);
        }
        if (node.type === 'text') assert.equal(actual.text,node.content);
        nodes.push(node);
        for(const c of node.children || []) visit(c);
    };
    doc.children.forEach(visit);
    assert.ok(nodes.length > 2 && new Set(nodes.map(n=>n.id)).size===nodes.length);
    return {nodes, doc};
}
const results=[];
for (const {path,edit} of JSON.parse(readFileSync(0,'utf8'))) {
    const {nodes,doc} = check(path);
    const changes = [];
    if(edit) {
        const card = nodes.find(n=>n.name==='Card');
        const text = nodes.find(n=>n.type==='text' && n.content==='Search');
        const input = nodes.find(n=>n.name.startsWith('Input /'));
        for (const [node,property,value] of [[text,'content','Find'],[card,'x',card.x+4],[input,'width',input.width-6]]) {
            changes.push({id:node.id,property,before:node[property],after:value});
            node[property]=value;
        }
        const dir=mkdtempSync(join(tmpdir(),'pen-check-'));
        try {
            const target=join(dir,'edited.pen');
            writeFileSync(target,JSON.stringify(doc));
            assert.deepEqual(check(target).doc,doc);
        } finally { rmSync(dir,{recursive:true,force:true}); }
    }
    results.push({path,count:nodes.length,changes});
}
console.log(JSON.stringify(results));
