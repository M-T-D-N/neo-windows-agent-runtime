async a=>{
 const secret=e=>e.matches('input[type=password i],[autocomplete*="password" i],[autocomplete*="cc-" i],[autocomplete*="one-time-code" i]');
 const fields=[], roots=[document];
 for(const root of roots) for(const n of root.querySelectorAll('*')){
    if(n.shadowRoot)roots.push(n.shadowRoot);
    if(n.matches('input,textarea,button,a,select,[contenteditable]:not([contenteditable="false" i]),[autocomplete]'))fields.push(n);
 }
 const redact=s=>String(s??'').replace(/https?:\/\/[^\s/?#]*@/gi,'[masked]@').replace(/([?&#;](?:token|password|secret|code|key|api_key|access_token|refresh_token|[^=\s&#;]*%[\da-f]{2}[^=\s&#;]*)=)[^\s&#]+/gi,'$1[masked]');
 const text=n=>n?.isContentEditable&&n.childNodes.length===1&&n.firstChild.nodeName==="BR"?"":redact(n?.innerText??n?.textContent??'');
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
   const content=roots.map(r=>r.body?text(r.body):[...r.children].map(text).join(' ')).join('\n');
   return {text:content,elements:fields.map(e=>{
      let path=unique(e);
      for(let r=e.getRootNode();r.host;r=r.host.getRootNode())path=unique(r.host)+' >>> '+path;
      return {ref:redact(path),role:redact(e.getAttribute('role')||e.localName),value:secret(e)?'[masked]':redact((e.matches('button,a')?text(e):(e.value??text(e))))}
   })};
 }
 if(a.op==='image'){
   const imgs=[...document.querySelectorAll(a.images||'img')];
   const last=imgs.at(-1);if(!last)return {};
   await last.decode();return {width:last.complete?last.naturalWidth:0,count:imgs.length};
 }
 let root=document,e;
 for(const part of a.ref.split('>>>')){const matches=root.querySelectorAll(part.trim());if(matches.length!==1)return {not_clicked:true};e=matches[0];root=e.shadowRoot}
 if(a.op==='uploadKind')return e.matches('input[type=file i]')?'input':e.matches('button,[role=button],label,a')?'button':null;
 if(secret(e)||e.matches('input[type=file i]')||(a.kind==='click'&&e.matches(':disabled,[aria-disabled="true" i]')))return {not_clicked:true};
 if(a.op==='check'){
    const raw=e.isContentEditable&&[...e.childNodes].every(n=>n.nodeType===1&&n.matches('p,div'))&&e.children.length?
      [...e.children].map(n=>n.textContent).join('\n'):(e.matches('button,a')?text(e):(e.value??text(e)));
    return {value:redact(raw),counter:a.counter?Number(text(document.querySelector(a.counter))):null};
 }
 // Background fills should never grant transient user activation or focus
 // the window. Use the isolated realm's setter only for plain text controls.
 if(a.kind==='fill' && (e instanceof HTMLTextAreaElement ||
    (e instanceof HTMLInputElement && ['text','search','tel','url','email'].includes(e.type)))){
   if(e.matches(':disabled')||e.readOnly||!e.getClientRects().length||
      (e.maxLength>=0&&a.value.length>e.maxLength))return {ok:false};
   const before=new InputEvent('beforeinput',{bubbles:true,cancelable:true,composed:true,inputType:'insertReplacementText',data:a.value});
   if(!e.dispatchEvent(before)||!e.isConnected||e.matches(':disabled')||e.readOnly)return {ok:false};
   e.value=a.value;
   e.dispatchEvent(new InputEvent('input',{bubbles:true,composed:true,inputType:'insertReplacementText',data:a.value}));
   return {ok:true,filled:true};
 }
 if(a.kind==='click')e.click();
 else if(a.kind==='select'){e.value=a.value;for(const k of ['input','change'])e.dispatchEvent(new Event(k,{bubbles:true}))}
 else {
   e.focus({preventScroll:true});
   if(a.kind==='fill'){
     if(e.isContentEditable){const r=document.createRange();r.selectNodeContents(e);const s=getSelection();s.removeAllRanges();s.addRange(r)}
     else e.select()
   }
 }
 return {ok:true};
}
