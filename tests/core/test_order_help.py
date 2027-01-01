import pytest

from distr.core.planning.order_help import FIELDS, FILES, ROUTE, STATES, freeze_help


@pytest.fixture
def saved():
    pages = []
    for state in STATES:
        guest = state == 'denied'
        for w in (1280, 390):
            nodes = [] if guest else [dict(id='help-back', action='/shop/orders', width=90, height=44)]
            if state == 'populated':
                nodes.extend(dict(id=k,binding='order.selected.'+k,width=100,height=24) for k in FIELDS)
            pages.append(dict(state=state,viewport=w,role='guest' if guest else 'customer',
                              destination='/login' if guest else ROUTE,frames=[dict(width=w,height=780,children=nodes)]))
    doc = dict(screen_id='order-help',route=ROUTE,parent='orders',renderer='measured-v1',pages=pages)
    return dict(scene=dict(document=doc),revision=2,digest='abc',scene_path='planning/scenes/order-help.pen',
                layer_ids=['help-back'])


def test_order_help_scope(saved):
    intent=freeze_help(saved,{},['Match design'])
    assert intent['allowed_files']==FILES
    assert intent['entry_links'][0]['route']==ROUTE
    assert intent['exit_links'][0]['route']=='/shop/orders'
    assert not intent['missing_decisions']


@pytest.mark.parametrize('fault',['asset','access','back','incomplete','duplicate','extra','parent'])
def test_invalid_help_handoff(saved,fault):
    doc=saved['scene']['document']
    pages=doc['pages']
    nodes=pages[0]['frames'][0]['children']
    if fault=='asset':
        nodes[0]['asset']='missing'
    if fault=='access':
        pages[-1]['role']='customer'
    if fault=='back':
        nodes[0]['action']='/elsewhere'
    if fault=='incomplete':
        pages.pop()
    if fault=='duplicate':
        pages.append(pages[0])
    if fault=='extra':
        nodes[1]['binding']='order.selected.billing_address'
    if fault=='parent':
        doc['parent']='home'
    with pytest.raises(ValueError):
        freeze_help(saved,{},[])
