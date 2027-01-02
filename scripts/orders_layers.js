// Extract visible layout in CSS pixels. Only individual logos and icons are raster assets.
async screenshot => {
    const bitmap = new Image();
    bitmap.src = 'data:image/png;base64,' + screenshot;
    await bitmap.decode();
    const layers = [], assets = {};
    const crop = rect => {
        const canvas = document.createElement('canvas');
        canvas.width = Math.ceil(rect.width);
        canvas.height = Math.ceil(rect.height);
        canvas.getContext('2d').drawImage(bitmap,-Math.floor(rect.x),-Math.floor(rect.y));
        return canvas.toDataURL();
    };
    const add = (el,r,name,props) => {
        const a = el.closest('a,button,[role=button]');
        const id = props.id || (el.matches('h1') ? 'orders-heading' :
            a?.getAttribute('aria-label')?.startsWith('Download PDF') && props.type==='IMAGE' ? 'orders-download' :
            el.matches('input') && /^search (products|for products)$/i.test(props.placeholder || '') ? 'global-search' : 'layer-'+layers.length);
        const fixed = el.closest('nav,header,div.fixed');
        const floating = fixed && getComputedStyle(fixed).position==='fixed';
        layers.push({id,name,x:r.x,y:r.y,width:r.width,height:r.height,
            type:'RECTANGLE', ...props, ...(floating ? {fixed:true}:{}),
            ...(a ? {action:a.getAttribute('href') || a.getAttribute('aria-label') || a.title || 'button'} : {})});
    };
    const walk = el => {
        const s=getComputedStyle(el), r=el.getBoundingClientRect();
        if (s.display==='none'||s.visibility==='hidden'||s.opacity==='0'||el.matches('script,style,noscript,template,.sr-only')) return;
        if (r.width && r.height && (r.right<=0||r.left>=innerWidth)) return;
        if (el.matches('img,svg') && r.width && r.height) {
            if (r.width>1280 || r.height>840) throw Error('Unexpected image size');
            const key='asset-'+layers.length;
            // Avoid baking a label, menu or badge covering a photo into its bitmap.
            if (el.matches('img') && el.naturalWidth && !el.src.startsWith('blob:')) {
                const canvas=document.createElement('canvas');
                canvas.width=Math.ceil(r.width); canvas.height=Math.ceil(r.height);
                const scale=(s.objectFit==='cover'?Math.max:Math.min)(r.width/el.naturalWidth,r.height/el.naturalHeight);
                const w=s.objectFit==='fill'?r.width:scale*el.naturalWidth;
                const h=s.objectFit==='fill'?r.height:scale*el.naturalHeight;
                canvas.getContext('2d').drawImage(el,(r.width-w)/2,(r.height-h)/2,w,h);
                try {assets[key]=canvas.toDataURL();} catch {assets[key]=crop(r);}
            } else assets[key]=crop(r);
            add(el,r,el.getAttribute('alt')||el.getAttribute('data-testid')||'Icon',{type:'IMAGE',asset:key});
            return;
        }
        const font = {fontSize:parseFloat(s.fontSize),fontFamily:s.fontFamily,fontWeight:s.fontWeight,
            color:s.color,letterSpacing:parseFloat(s.letterSpacing)||0,decoration:s.textDecorationLine};
        if(el.matches('.MuiFormControl-root') && el.querySelector('#orders-search')){
            const input=el.querySelector('input');
            add(el,r,'Search orders',{id:'orders-search',type:'COMPONENT',componentKind:'searchbox',
                placeholder:input.placeholder || 'Search orders',binding:'orders.search_query',ariaLabel:'Search orders',
                fontSize:16,fontFamily:getComputedStyle(input).fontFamily,letterSpacing:parseFloat(getComputedStyle(input).letterSpacing)||0,
                color:'#9e9e9e',radius:4,
                borders:Array(4).fill('1px solid #bdbdbd')});
            return;
        }
        const borders=['Top','Right','Bottom','Left'].map(side=>s['border'+side]);
        if(r.width && r.height && (s.backgroundColor!=='rgba(0, 0, 0, 0)'||borders.some(b=>!b.startsWith('0px'))||s.backgroundImage.startsWith('linear-gradient(')||s.boxShadow!=='none'||el.matches('footer'))){
            add(el,r,el.tagName.toLowerCase(),{borders,radius:parseFloat(s.borderRadius)||0,
                ...(s.backgroundImage.startsWith('linear-gradient(')?{gradient:s.backgroundImage}:{}),
                ...(s.boxShadow!=='none'?{shadow:s.boxShadow}:{}),
                ...(s.backdropFilter.startsWith('blur(')?{blur:parseFloat(s.backdropFilter.slice(5))}:{}),
                fills:[{type:'SOLID',color:el.matches('footer')?'#101010':s.backgroundColor}]});
        }
        if(el.matches('input') && el.placeholder && r.width){
            add(el,r,el.placeholder,{...font,type:'COMPONENT',componentKind:'searchbox',placeholder:el.placeholder,
                color:'#999',paddingLeft:(parseFloat(s.paddingLeft)||0)+(parseFloat(s.borderLeftWidth)||0)});
        }
        for (const child of el.childNodes){
            if(child.nodeType===1) walk(child);
            if(child.nodeType!==3||!child.textContent.trim()) continue;
            const range=document.createRange();
            range.selectNodeContents(child);
            const rects=[...range.getClientRects()].filter(b=>b.width&&b.height);
            if(rects.length>1 && rects.at(-1).top>rects[0].top+2){
                // Record browser line breaks and alignment, including centred and right-aligned copy.
                let line, text='';
                const flush=()=>{
                    if(text.trim())add(el,line,text.trim(),{...font,type:'TEXT',characters:text.trim(),opacity:parseFloat(s.opacity),transform:s.textTransform});
                };
                for(let i=0;i<child.length;i++){
                    range.setStart(child,i);range.setEnd(child,i+1);
                    const b=range.getBoundingClientRect();
                    if(!b.width)continue;
                    if(!line||Math.abs(b.top-line.top)>2){
                        flush(); text=''; line={x:b.x,y:b.y,top:b.top,width:b.width,height:b.height};
                    }
                    line.width=b.right-line.x;
                    text+=child.data[i];
                }
                flush();continue;
            }
            const box=range.getBoundingClientRect();
            if(!box.width||!box.height)continue;
            const characters=child.textContent.trim().replace(/\s+/g,' ');
            add(el,box,characters,{...font,type:'TEXT',characters,opacity:parseFloat(s.opacity),transform:s.textTransform,
                ...(characters==='ORD-101'?{binding:'orders[].reference'}:{})});
        }
    };
    walk(document.body);
    const footer=layers.find(n=>n.name==='footer');
    if(footer){
        const response=await fetch('/img/bg-footer-black.png');
        if(!response.ok) throw Error('Missing footer texture');
        const blob=await response.blob();
        const reader=new FileReader();
        assets.footer=await new Promise((resolve,reject)=>{
            reader.onload=()=>resolve(reader.result);
            reader.onerror=reject;
            reader.readAsDataURL(blob);
        });
        footer.asset='footer';
        footer.repeat=true;
    }
    layers.sort((a,b)=>Number(!!a.fixed)-Number(!!b.fixed));
    return {layers,assets,height:bitmap.height};
}
