async a=>{
 const secret='input[type="password" i],[autocomplete*="password" i],[autocomplete*="cc-" i],[autocomplete*="one-time-code" i]';
 const redact=x=>String(x??'').replace(/https?:\/\/[^\s/?#]*@/gi,'[masked]@').replace(/([?&#;](?:token|password|secret|code|key|api_key|access_token|refresh_token|[^=\s&#;]*%[\da-f]{2}[^=\s&#;]*)=)[^\s&#]+/gi,'$1[masked]');
 function all(root,path){
   if(path===':scope'&&root.nodeType===1)return [root];
   if(!path.includes('>>>'))return root.querySelectorAll(path);
   let roots=[root];
   for(const [i,part] of path.split('>>>').entries()){
      const nodes=roots.flatMap(r=>[...(i?r.shadowRoot?.querySelectorAll(part.trim())??[]:r.querySelectorAll(part.trim()))]);
      roots=nodes;
   }
   return roots;
 }
 function one(root,path){
   const r=all(root,path);
   if(r.length>1)throw Error('ambiguous');
   return r[0];
 }
 const sensitive=n=>n.closest(secret)||(n.childElementCount&&n.querySelector(secret));
 function value(n,check=true){
   if(!n)return null;
   if(check&&sensitive(n))return '[masked]';
   const text=n.matches('input,select,textarea')?n.value:(a.op==='extract'&&!n.childElementCount?n.textContent:(n.innerText??n.textContent));
   return /[?&#;@]/.test(text)?redact(text):text;
 }
 if(a.op==='extract'){
   if(a.require_nonempty===true && !all(document,a.selector).length){
     const found=await new Promise((resolve,reject)=>{
       let timer;
       const observer=new MutationObserver(()=>{
         try{if(all(document,a.selector).length)finish(true)}
         catch(e){observer.disconnect();clearTimeout(timer);reject(e)}
       });
       const finish=ok=>{observer.disconnect();clearTimeout(timer);resolve(ok)};
       observer.observe(document,{subtree:true,childList:true,attributes:true});
       timer=setTimeout(()=>finish(false),a.timeout_ms);
     });
     if(!found)return {empty_timeout:true};
   }
   const entries=Object.entries(a.fields);
   const checkSecret=Boolean(document.querySelector(secret))||a.selector.includes('>>>')||entries.some(([,path])=>path.includes('>>>'));
   const rows=[];
   let total=0;
   for(const row of all(document,a.selector)){
      const item=Object.create(null);
      for(const [key,path] of entries){
         const matches=all(row,path);
         if(a.match==='one'&&matches.length>1)return {ambiguous:true};
         item[key]=a.match==='all'?Array.from(matches,n=>value(n,checkSecret)):value(matches[0],checkSecret);
      }
      const encoded=JSON.stringify(item);
      if(a.contains&&!encoded.includes(a.contains))continue;
      total+=encoded.length;
      if(total>a.limit)return null;
      rows.push(encoded);
   }
   const encoded="["+rows.join(",")+"]";
   return new TextEncoder().encode(encoded).length<=a.limit?encoded:null;
 }
 if(a.op==='file'){
   const input=one(document,a.selector);
   return input?.matches('input[type=file i]')?input:null;
 }
 if(a.op==='assert')return !!one(document,a.selector);
 if(a.op==='receipt'&&!a.wait)return value(one(document,a.selector));
 return new Promise((resolve,reject)=>{
    let timer,debounce,done=false,observed;
    const finish=(v,err)=>{if(done)return;done=true;clearTimeout(timer);clearTimeout(debounce);observer.disconnect();resize.disconnect();if(err)reject(err);else resolve(v)};
    const observe=root=>{
      observer.observe(root,{childList:true,subtree:true,attributes:true,characterData:true});
      if(a.selector?.includes('>>>'))for(const n of root.querySelectorAll('*'))if(n.shadowRoot)observe(n.shadowRoot);
    };
    const check=async()=>{
       try{
          if(a.op==='dom_stable'){
             clearTimeout(debounce);
             debounce=setTimeout(()=>finish(true),a.quiet_ms);return;
          }
          if(a.selector.includes('>>>'))observe(document);
          const n=one(document,a.selector);
          if(!n)return;
          if(a.op==='receipt'){
             const v=value(n);
             if(v===null||v==='[masked]')return;
             const b=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(v));
             const sha=[...new Uint8Array(b)].map(x=>x.toString(16).padStart(2,'0')).join('');
             if(sha===a.expected&&value(n)===v)finish(v);
             return;
          }
          if(observed!==n){resize.disconnect();resize.observe(n);observed=n}
          if(n.checkVisibility({opacityProperty:true,visibilityProperty:true})&&n.getClientRects().length)finish(true);
       }catch(e){finish(false,e)}
    };
    const observer=new MutationObserver(check),resize=new ResizeObserver(check);
    timer=setTimeout(()=>finish(false),a.timeout_ms??15000);
    observe(document);check();
 });
}
