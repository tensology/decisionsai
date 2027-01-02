"""Render measured Pencil layers without accepting markup or external asset URLs."""
from html import escape
import re


def value(raw, default=''):
    text = str(raw)
    return text if re.fullmatch(r'[\w #.,%()"-]+', text) and 'url(' not in text.lower() else default


def render(frame, *, svg=False):
    width, height = int(frame['width']), int(frame['height'])
    parts = [f'<div xmlns="http://www.w3.org/1999/xhtml" style="position:relative;width:{width}px;height:{height}px;overflow:hidden;background:white">']

    def draw(node, x=0, y=0):
        x += float(node.get('x', 0))
        y += float(node.get('y', 0))
        w, h = float(node['width']), float(node['height'])
        fill = value((node.get('fills') or [{}])[0].get('color', 'transparent'))
        font = value(node.get('fontFamily', 'Arial'))
        css = (f'position:absolute;box-sizing:border-box;left:{x}px;top:{y}px;width:{w}px;height:{h}px;'
               f'display:flex;align-items:center;white-space:pre;background:{fill};'
               f'font-family:{font};font-size:{float(node.get("fontSize",14))}px;'
               f'font-weight:{value(node.get("fontWeight",400))};color:{value(node.get("color","#222"))};'
               f'letter-spacing:{float(node.get("letterSpacing",0))}px;text-transform:{value(node.get("transform","none"))};'
               f'text-decoration:{value(node.get("decoration","none"))};border-radius:{float(node.get("radius",0))}px;')
        css += f'opacity:{float(node.get("opacity",1))};'
        if node.get("type") == "TEXT" and h > 1.8 * float(node.get("fontSize",14)):
            css += "white-space:normal;line-height:1.43;"
        for field, prop in (("gradient", "background-image"), ("shadow", "box-shadow")):
            style = value(node.get(field, ""))
            if style:
                css += f"{prop}:{style};"
        if node.get("blur"):
            css += f'backdrop-filter:blur({float(node["blur"])}px);'
        for edge, border in zip(('top','right','bottom','left'),node.get('borders',[])):
            css += f'border-{edge}:{value(border)};'
        if 'placeholder' in node:
            css += f'padding-left:{float(node.get("paddingLeft",13))}px;overflow:hidden;'
        asset = frame.get('assets',{}).get(node.get('asset'),'')
        if node.get('asset'):
            if not re.fullmatch(r'data:image/png;base64,[a-zA-Z0-9+/=]+',asset):
                raise ValueError('Missing or invalid layer image')
            css += f'background-image:url({asset});'
            if not node.get('repeat'):
                css += 'background-size:100% 100%;'
        label = escape(str(node.get('placeholder',node.get('characters',''))))
        parts.append(f'<div data-node-id="{escape(node["id"])}" style="{escape(css)}">{label}</div>')
        for child in node.get('children',[]):
            draw(child,x,y)

    for child in frame['children']:
        draw(child)
    body = ''.join(parts)+'</div>'
    if svg:
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}">'
                f'<foreignObject width="{width}" height="{height}">{body}</foreignObject></svg>')
    return '<!doctype html><meta charset="utf-8"><body style="margin:0">'+body+'</body>'
