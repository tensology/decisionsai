import pytest

from distr.core.planning import open_pencil_sync as sync
from distr.core.planning.build_handoff import freeze_design_page
from distr.core.planning.measured_scene import render


@pytest.fixture
def orders(monkeypatch):
    pages = []
    for state in ('populated', 'loading', 'failure', 'empty', 'denied'):
        for width in (390, 1280):
            guest = state == 'denied'
            field = dict(id='orders-search', binding='orders.search_query', width=320, height=44,
                         placeholder='Search by order # or reference')
            frame = dict(id='frame',width=width, height=800, children=[] if guest else [field])
            pages.append(dict(id=f'{state}-{width}', state=state, viewport=width, frames=[frame],
                              role='guest' if guest else 'customer', destination='/login' if guest else '/shop/orders'))
    doc = dict(renderer='measured-v1', route='/shop/orders', screen_id='orders', pages=pages)
    saved = dict(scene=dict(document=doc), revision=7, digest='abc', scene_path='planning/scenes/orders.pen',
                 layer_ids=['orders-search'])
    monkeypatch.setattr(sync,'workspace_scene_document',lambda workspace,sid:saved)
    return doc, dict(route='/shop/orders', screen_id='orders', scene_revision=7, scene_digest='abc')


def test_freeze_server_design(orders):
    _, page = orders
    result = freeze_design_page(4, dict(page, scene_path='wrong', frozen_intent={'wrong':True}))
    assert result['scene_path']=='planning/scenes/orders.pen'
    assert result['frozen_intent']['allowed_files']==['frontend/src/pages/shop/orders_list.jsx']
    assert 'Implement the full saved design' in result['description']


@pytest.mark.parametrize('bad', [dict(scene_revision=True),dict(scene_revision=6),dict(scene_digest='bad'),
                                 dict(route='/login'),dict(screen_id='other')])
def test_wrong_design(orders,bad):
    with pytest.raises(ValueError):
        freeze_design_page(4,dict(orders[1],**bad))


def test_broken_state_or_mismatched_field(orders):
    doc,page=orders
    doc['pages'][0]['frames'][0]['children'][0]['placeholder']='different'
    with pytest.raises(ValueError,match='conflicting'):
        freeze_design_page(4,page)
    doc['pages'].pop()
    with pytest.raises(ValueError,match='Missing'):
        freeze_design_page(4,page)


def test_render_never_executes_labels_or_external_assets(orders):
    frame=orders[0]['pages'][0]['frames'][0]
    field=frame['children'][0]
    field['placeholder']='<script>alert(1)</script>'
    assert '<script>' not in render(frame,svg=True)
    field['asset']='untrusted'
    frame['assets']={'untrusted':'https://example.invalid/a.png'}
    with pytest.raises(ValueError,match='invalid layer'):
        render(frame)


def test_visual_handoff_is_derived_from_nested_layers(orders):
    from copy import deepcopy
    doc, page = orders
    field = doc['pages'][0]['frames'][0]['children'][0]
    field['children'] = [dict(id='label', width=80, height=16, color='#000000'), dict(id='old')]
    base = dict(document=deepcopy(doc), revision=6)
    with pytest.raises(ValueError, match='no visual changes'):
        freeze_design_page(4, page, base=base)
    field['children'] = [dict(id='label', width=80, height=16, color='#005c91'), dict(id='new', width=10, height=10)]
    result = freeze_design_page(4, page, base=base)
    extra = result['frozen_intent']['extra']
    assert extra['base_revision'] == 6
    assert {c['layer']: c['operation'] for c in extra['changes']} == {
        'label': 'edit', 'old': 'remove', 'new': 'add'}
    assert '#005c91' in result['description']
    assert 'Search by order' not in result['description']
