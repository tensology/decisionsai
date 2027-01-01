"""Compare the worker's compiled page geometry with the saved design before publishing local evidence."""
import json
from copy import deepcopy
from playwright.sync_api import sync_playwright
from distr.core.planning.measured_scene import render
import math
from pathlib import Path
import shutil
from statistics import median
import sys

from distr.core.planning.build_handoff import retrieve_linked_revision


def compare(selected, built):
    def regions(frame):
        # Action, visible text and component identity are independent of DOM traversal order.
        result = {}
        for node in frame['children']:
            key = (node.get('action'),node.get('type'),node.get('characters') or node.get('placeholder') or node.get('name'))
            if node.get('type') == 'RECTANGLE' and not key[0]:
                continue
            result.setdefault(key,[]).append(node)
        return result

    a,b = regions(selected),regions(built)
    if a.keys()!=b.keys():
        raise ValueError(f'Missing or changed content: {a.keys() ^ b.keys()}')
    scores,errors = [],[]
    for key in a:
        for u,v in zip(a[key],b[key],strict=True):
            if u.get('type') == 'TEXT' and u.get('color') != v.get('color'):
                raise ValueError(f'Text colour mismatch for {key}: {u.get("color")} vs {v.get("color")}')
            dx,dy = u['x']-v['x'],u['y']-v['y']
            errors.append(math.hypot(dx,dy))
            overlap = max(0,min(dx+u['width'],v['width'])-max(dx,0))*max(0,min(dy+u['height'],v['height'])-max(dy,0))
            scores.append(overlap/(u['width']*u['height']+v['width']*v['height']-overlap))
    ratio = sum(x>=.85 for x in scores)/len(scores)
    if ratio<.9 or median(errors)>8:
        raise ValueError('Fidelity below threshold')
    return dict(regions=len(scores),passing=ratio,median_error=median(errors),worst_overlap=min(scores))


def publish(root, evidence):
    ticket=json.loads((evidence/'ticket.json').read_text())
    ref=ticket['plan_handoff']
    saved=retrieve_linked_revision(root,ticket_context_notes=ticket)
    screen=ref['screen_id']
    if screen not in {'orders','order-help'} or ref['route'] != {'orders':'/shop/orders','order-help':'/shop/orders/:id/help'}[screen]:
        raise ValueError('Wrong ticket')
    dest=Path.home()/'.decisions'/'evidence'/'scene-comparison'/str(int(ref['workspace_id']))/screen/saved['scene_digest']
    results={}
    sources = [('built',evidence/'built')]
    if screen == 'orders':
        sources.insert(0,('original',evidence))
    captures = [json.loads((folder/(screen+'.pen')).read_text()) for _, folder in sources]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        tab = browser.new_page()
        for page in saved['scene']['document']['pages']:
            key=f"{page['state']}-{int(page['viewport'])}"
            for doc in captures:
                if doc['document']['route'] != ref['route']:
                    raise ValueError('Capture route mismatch')
                variant=next(p for p in doc['document']['pages'] if p['id']==page['id'])
                if any(variant[k]!=page[k] for k in ('role','destination','state','viewport')):
                    raise ValueError('Capture identity mismatch')
            frame = deepcopy(page['frames'][0])
            tab.set_viewport_size(dict(width=page['viewport'],height=frame['height']))
            tab.set_content(render(frame))
            boxes = tab.locator('[data-node-id]').evaluate_all("""els=>els.map(el=>{
                const {x,y,width,height}=el.getBoundingClientRect();
                return {x,y,width,height,color:getComputedStyle(el).color};
            })""")
            for node,box in zip(frame['children'],boxes,strict=True):
                node.update(box)
            candidate=variant['frames'][0]
            if screen == 'order-help':
                # Both shells link to the same in-page product request. The proposal
                # was drawn on Orders before the Help route existed.
                from order_help_pilot import PARENT, PATH
                for surface, path in ((frame,PARENT), (candidate,PATH)):
                    for layer in surface['children']:
                        if layer.get('action') == path+'#product-request':
                            layer['action'] = '#product-request'
            results[key]=compare(frame,candidate)
            if screen=='orders' and page['state'] != 'denied':
                target = next(n['placeholder'] for n in frame['children'] if n.get('binding')=='orders.search_query')
                if variant.get('input_placeholder') != target:
                    raise ValueError('Rendered search input does not match the selected placeholder')
        browser.close()
    for kind,source in sources:
        (dest/kind).mkdir(parents=True,exist_ok=True,mode=0o700)
        for key in results:
            shutil.copyfile(source/(key+'.png'),dest/kind/(key+'.png'))
    report=dict(ticket=ticket['ticket'],thread=ticket['thread'],revision=saved['scene_revision'],
                digest=saved['scene_digest'],results=results)
    (dest/'results.json').write_text(json.dumps(report,indent=2))
    print(dest,results)


if __name__=='__main__':
    publish(*map(Path,sys.argv[1:]))
