async a=>{
 const secret=e=>e.matches('input[type=password i],[autocomplete*="password" i],[autocomplete*="cc-" i],[autocomplete*="one-time-code" i]');
 const sensitive=e=>secret(e)||!!e.closest('[autocomplete*="password" i],[autocomplete*="cc-" i],[autocomplete*="one-time-code" i]');
 const fail=error=>({ok:false,not_clicked:true,error});
 function resolve(ref){
   let root=document,e;
   if(typeof ref!=='string')return fail('INVALID_REF');
   for(const part of ref.split('>>>')){
     if(!root)return fail('ELEMENT_NOT_FOUND');
     let matches;
     try{matches=root.querySelectorAll(part.trim())}catch{return fail('INVALID_REF')}
     if(!matches.length)return fail('ELEMENT_NOT_FOUND');
     if(matches.length!==1)return fail('AMBIGUOUS_REF');
     e=matches[0];root=e.shadowRoot;
   }
   return {node:e};
 }
 const scoped=a.root_selector!=null&&['read','snapshot','scope'].includes(a.op);
 const selected=scoped?resolve(a.root_selector):{node:document};
 if(!selected.node)return selected;
 if(a.op==='scope')return selected.node;
 const fields=[], roots=[selected.node],frameIndexes=[];
 const icons=new Set();
 const native=new Set(['input','textarea','button','a','select']);
 function closeControl(e){
    if(icons.size>=12 || a.op==='sensitive' || !['div','span','img'].includes(e.localName))return false;
    const named=e.classList.contains('ant-modal-close')||
       ['aria-label','title','alt','data-tooltip'].some(k=>/^(close|닫기|창 닫기|close dialog)$/i.test(e.getAttribute(k)?.trim()||''));
    if(!named && !e.hasAttribute('tabindex'))return false;
    if(e.closest('a,button,[inert],[aria-hidden=true],[aria-disabled=true],[contenteditable],[role=button]')||sensitive(e))return false;
    if(!named && !(e.tabIndex>=0 && e.closest('dialog,[role=dialog],[aria-modal=true],.ant-modal,.modal')))return false;
    for(let p=e.parentElement;p;p=p.parentElement)if(icons.has(p))return false;
    const css=getComputedStyle(e);
    if(css.visibility!=='visible'||css.pointerEvents==='none'||!e.getClientRects().length||(!named&&css.cursor!=='pointer'))return false;
    icons.add(e);return true;
 }
 function visit(n){
    if(n.shadowRoot)roots.push(n.shadowRoot);
    if(scoped&&n.matches('iframe,frame')){
      for(let i=0;i<frames.length;i++)if(frames[i]===n.contentWindow)frameIndexes.push(i);
    }
    if(native.has(n.localName)){fields.push(n);return}
    if(!n.hasAttributes())return;
    if(n.matches('[contenteditable]:not([contenteditable="false" i]),[autocomplete],[role="button" i],[role="link" i],[role="textbox" i],[role="menuitem" i],[role="tab" i],[role="checkbox" i],[role="combobox" i]')||closeControl(n))fields.push(n);
 }
 if(['read','snapshot','sensitive'].includes(a.op)){
    if(scoped)visit(selected.node);
    for(const root of roots)for(const n of root.querySelectorAll('*'))visit(n);
 }
 const redact=s=>String(s??'').replace(/https?:\/\/[^\s/?#]*@/gi,'[masked]@').replace(/([?&#;](?:token|password|secret|code|key|api_key|access_token|refresh_token|[^=\s&#;]*%[\da-f]{2}[^=\s&#;]*)=)[^\s&#]+/gi,'$1[masked]');
 const text=n=>n?.isContentEditable&&n.childNodes.length===1&&n.firstChild.nodeName==="BR"?"":redact(n?.innerText??n?.textContent??'');
 // A single BR in a block is an empty line placeholder. Chrome can
 // mix bare text, nested blocks and explicit line breaks in one editor.
 function lines(node){
   const chunks=[]; let inline='';
   for(const child of node.childNodes){
     if(child.nodeType===3){inline+=child.data;continue}
     if(child.nodeType!==1||child.hidden||getComputedStyle(child).display==='none')continue;
     if(child.localName==='br'){inline+='\n';continue}
     if(child.matches('div,p,li,blockquote,pre,section,article')){
       if(inline){chunks.push(inline);inline=''}
       chunks.push(lines(child));
     }else inline+=lines(child);
   }
   if(inline)chunks.push(inline==='\n'?'':inline);
   return chunks.join('\n');
 }
 if(a.op==='sensitive')return {secret:fields.some(secret),frames:roots.reduce((n,r)=>n+r.querySelectorAll('iframe,frame').length,0)};
 function unique(node) {
   const root=node.getRootNode(), parts=[];
   for(let el=node;el;el=el.parentElement){
      const id=el.id?'#'+CSS.escape(el.id):'';
      if(id&&root.querySelectorAll(id).length===1){parts.unshift(id);break}
      const siblings=el.parentNode?.children;
      if(!siblings)throw Error('Detached');
      parts.unshift(CSS.escape(el.localName)+':nth-child('+([...siblings].indexOf(el)+1)+')');
   }
   return parts.join(' > ');
 }
 if(a.op==='read'||a.op==='snapshot'){
   const content=roots.map(r=>r instanceof Element?text(r):r.body?text(r.body):[...r.children].map(text).join(' ')).join('\n');
   return {...(scoped&&a.op==='snapshot'?{frameIndexes}:{}),text:content,elements:fields.map(e=>{
      let path=unique(e);
      for(let r=e.getRootNode();r.host;r=r.host.getRootNode())path=unique(r.host)+' >>> '+path;
      const role=icons.has(e)?'button':e.getAttribute('role')||e.localName;
      const label=sensitive(e)?'[masked]':redact(['aria-label','data-tooltip','title','alt'].map(k=>e.getAttribute(k)?.trim()).find(Boolean)||text(e).trim()||(icons.has(e)&&e.classList.contains('ant-modal-close')?'Close':role.trim())||e.localName).slice(0,512);
      const value=sensitive(e)?'[masked]':icons.has(e)?text(e).slice(0,512):redact(e.isContentEditable?lines(e):e.matches('button,a')?text(e):(e.value??text(e)));
      return {ref:redact(path),role:redact(role),label,value}
   })};
 }
 if(a.op==='image'){
   const imgs=[...document.querySelectorAll(a.images||'img')];
   const last=imgs.at(-1);if(!last)return {};
   await last.decode();return {width:last.complete?last.naturalWidth:0,count:imgs.length};
 }
 const scroll=el=>{
   el.scrollBy({left:a.delta_x,top:a.delta_y,behavior:'instant'});
   return {ok:true,scroll_x:el.scrollLeft,scroll_y:el.scrollTop,scroll_height:el.scrollHeight,client_height:el.clientHeight};
 };
 if(a.op==='act'&&a.kind==='scroll'&&['window','document'].includes(a.ref))
    return scroll(document.scrollingElement);
 const resolved=resolve(a.ref);
 if(!resolved.node)return resolved;
 const e=resolved.node;
 if(sensitive(e))return fail('SENSITIVE_ELEMENT');
 if(a.op==='uploadKind')return e.matches('input[type=file i]')?'input':e.matches('button,[role=button],label,a')?'button':null;
 if(e.matches('input[type=file i]'))return fail('SENSITIVE_ELEMENT');
 if(a.op!=='check' && e.closest(':disabled,[aria-disabled="true" i],[inert]'))return fail('ELEMENT_DISABLED');
 if(a.op==='act'&&a.kind==='scroll')return scroll(e);
 if(a.op==='point'||a.op==='confirm'){
    if(a.op==='point')e.scrollIntoView({block:'center',inline:'center',behavior:'instant'});
    const r=e.getBoundingClientRect(), style=getComputedStyle(e);
    if(style.visibility!=='visible'||style.display==='none'||style.pointerEvents==='none'||!e.isConnected)return fail('ELEMENT_HIDDEN');
    let l=Math.max(0,r.left),t=Math.max(0,r.top),right=Math.min(innerWidth,r.right),bottom=Math.min(innerHeight,r.bottom);
    for(let n=e.parentElement;n;n=n.parentElement){
      const s=getComputedStyle(n),b=n.getBoundingClientRect();
      if(s.overflowX!=='visible'){l=Math.max(l,b.left+n.clientLeft);right=Math.min(right,b.left+n.clientLeft+n.clientWidth)}
      if(s.overflowY!=='visible'){t=Math.max(t,b.top+n.clientTop);bottom=Math.min(bottom,b.top+n.clientTop+n.clientHeight)}
    }
    if(right<=l||bottom<=t)return fail('ELEMENT_HIDDEN');
    const root=e.getRootNode();
    const hitAt=(x,y)=>{
      const hit=root.elementFromPoint(x,y);
      return hit&&(e.contains(hit)||hit.closest('label')?.control===e);
    };
    const saved=globalThis.__neoPoint;
    const choices=[[.5,.5],[.25,.25],[.75,.25],[.25,.75],[.75,.75]];
    let x,y;
    if(a.op==='confirm'){
      if(saved?.node!==e||saved.box.some((v,i)=>v!==[l,t,right,bottom][i]))return fail('ELEMENT_CHANGED');
      ({x,y}=saved);
      if(!hitAt(x,y))return fail('ELEMENT_OBSCURED');
    }else{
      if(!choices.some(([u,v])=>hitAt(x=l+u*(right-l),y=t+v*(bottom-t))))return fail('ELEMENT_OBSCURED');
      globalThis.__neoPoint={node:e,x,y,box:[l,t,right,bottom]};
    }
    const link=e.closest('a[href]');
    return {ok:true,x,y,blank:link?.target.toLowerCase()==='_blank'?link.href:undefined};
 }
 if(a.op==='check'){
    const raw=e.isContentEditable?lines(e):(e.matches('button,a')?text(e):(e.value??text(e)));
    return {value:redact(raw),counter:a.counter?Number(text(document.querySelector(a.counter))):null};
 }
 // Background fills should never grant transient user activation or focus
 // the window. Use the isolated realm's setter for supported native form controls.
 if(a.kind==='fill' && (e instanceof HTMLTextAreaElement ||
    (e instanceof HTMLInputElement && ['text','search','tel','url','email','number','date','time','datetime-local','month','week','range','color'].includes(e.type)))){
   if(e.matches(':disabled')||e.readOnly||!e.getClientRects().length||
      (e.maxLength>=0&&a.value.length>e.maxLength))return {ok:false};
   const before=new InputEvent('beforeinput',{bubbles:true,cancelable:true,composed:true,inputType:'insertReplacementText',data:a.value});
   if(!e.dispatchEvent(before)||!e.isConnected||e.matches(':disabled')||e.readOnly)return {ok:false};
   if(sensitive(e)||e.matches('input[type=file i]'))return fail('SENSITIVE_ELEMENT');
   const proto=e instanceof HTMLTextAreaElement?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;
   Object.getOwnPropertyDescriptor(proto,'value').set.call(e,a.value);
   e.dispatchEvent(new InputEvent('input',{bubbles:true,composed:true,inputType:'insertReplacementText',data:a.value}));
   e.dispatchEvent(new Event('change',{bubbles:true,composed:true}));
   return {ok:true,filled:true};
 }
 if(a.kind==='click')e.click();
 else if(a.kind==='select'){
   if(!(e instanceof HTMLSelectElement))return fail('ELEMENT_NOT_SELECT');
   const options=Array.from(e.options).filter(o=>!o.disabled&&!o.closest('optgroup[disabled]'));
   let matches=options.filter(o=>o.value===a.value);
   if(!matches.length)matches=options.filter(o=>o.text.trim()===a.value);
   if(!matches.length)return fail('OPTION_NOT_FOUND');
   if(matches.length!==1)return fail('AMBIGUOUS_OPTION');
   const opt=matches[0],selected=opt.value;
   opt.selected=true;
   for(const k of ['input','change'])e.dispatchEvent(new Event(k,{bubbles:true}));
   return {ok:true,selected};
 }
 else {
   e.focus({preventScroll:true});
   const active=e.getRootNode().activeElement;
   if(!active||(active!==e&&!e.contains(active)))return fail('ELEMENT_NOT_FOCUSABLE');
   if(sensitive(active))return fail('SENSITIVE_ELEMENT');
   if(a.kind==='fill'){
     if(e.isContentEditable){const r=document.createRange();r.selectNodeContents(e);const s=getSelection();s.removeAllRanges();s.addRange(r)}
     else e.select()
   }
 }
 return {ok:true};
}
