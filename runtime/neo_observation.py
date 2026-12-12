"""Bounded read plans. Input contains data, never caller-supplied JavaScript."""
import json
from urllib.parse import urlsplit

BATCH = "observe_many"
WAIT = "wait_until"
NAMES = (BATCH, WAIT)
_SELECTOR = {"type":"string","minLength":1,"maxLength":256}
_ITEM = {"type":"object", "additionalProperties":False, "required":["page","url","selectors"],
         "properties":{"page":{"type":"integer","minimum":1},
                       "url":{"type":"string","maxLength":2048},
                       "selectors":{"type":"array","items":_SELECTOR,"minItems":1,"maxItems":32}}}


def schemas(receipt):
    for name in NAMES:
        wait = name == WAIT
        properties = {
            "inventory_receipt":receipt, "session":{"type":"string"},
            "pages":{"type":"array","minItems":1,"maxItems":1 if wait else 4,"items":_ITEM}}
        if wait:
            properties["timeoutMs"]={"type":"integer","minimum":100,"maximum":10000}
        yield {"name":name, "annotations":{"readOnlyHint":True},
               "description":("Wait for all CSS selectors to become visible on one existing tab. Check matched. "
                              if wait else "Read visible text and counts from 1-4 independent existing tabs in parallel. ") +
               "Use exact current HTTP(S) URLs and page IDs. Main document only. Reuse selectors after verifying the page. "
               "Results are observations, never proof of a save. No credentials, input values or scripts. "
               "Use diff for changes and snapshot after navigation. Supply inventory_receipt after a reset.",
               "inputSchema":{"type":"object","required":["pages"],"properties":properties,"additionalProperties":False}}


def compile_plan(name, args):
    wait = name == WAIT
    valid = {'pages','session'} | ({'timeoutMs'} if wait else set())
    if name not in NAMES or not isinstance(args,dict) or set(args)-valid:
        raise ValueError("Unsupported observation operation")
    pages=args.get('pages')
    if not isinstance(pages,list) or not 1 <= len(pages) <= (1 if wait else 4):
        raise ValueError("Select one wait target or up to four observation targets")
    timeout = args.get('timeoutMs',5000)
    if type(timeout) is not int or not 100<=timeout<=10000:
        raise ValueError("timeoutMs must be 100..10000")
    seen=set()
    for job in pages:
        if not isinstance(job,dict) or set(job)!={'page','url','selectors'}:
            raise ValueError("Use exact observation fields")
        page,url,selectors=job['page'],job['url'],job['selectors']
        if type(page) is not int or page in seen or not 1<=page<=2**53-1:
            raise ValueError("Use distinct current page IDs")
        seen.add(page)
        if not isinstance(url,str) or not url.startswith(('https://','http://')) or len(url)>2048:
            raise ValueError("Use the exact current HTTP(S) URL")
        parsed=urlsplit(url)
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError("Credential-bearing or invalid URL")
        if (not isinstance(selectors,list) or not 1<=len(selectors)<=32
                or any(not isinstance(s,str) or not s.strip() or len(s)>256 for s in selectors)):
            raise ValueError("Use 1..32 bounded non-empty selectors")
    payload=json.dumps({'pages':pages,'wait':timeout if wait else 0},ensure_ascii=True,separators=(',',':'))
    if len(payload)>24576:
        raise ValueError("Split the observation into smaller plans")
    result = {'code':'const plan='+payload+';\n'+_OBSERVE,'timeout':(timeout if wait else 0)+8000}
    if 'session' in args:
        result['session']=args['session']
    return result


# No user-provided code, event dispatch, network access or DOM modification.
# Reject partial results on navigation, alias drift, or output overflow.
_OBSERVE = r"""
const before = await browser.pages.list();
function identify(rows,j) {
  const matches=rows.filter(p=>p.pageId===j.page);
  const row=matches[0];
  if(matches.length!==1 || !row.targetId || row.url!==j.url) throw Error('Refresh tab inventory');
  return row.targetId;
}
const targets=plan.pages.map(j=>identify(before,j));
if(new Set(targets).size!==targets.length) throw Error('Duplicate physical target');
const values=await Promise.all(plan.pages.map(async (job,i)=>{
  const page=browser.page(job.page);
  const frame=async()=> (await page.cdp("Page.getFrameTree","{}")).frameTree.frame;
  const start=await frame();
  if(!start.loaderId || start.id!==targets[i]) throw Error("Target changed");
  const world=await page.cdp("Page.createIsolatedWorld", JSON.stringify({
    frameId:start.id, worldName:"neo-read-observation"}));
  const params=JSON.stringify({url:job.url,selectors:job.selectors,wait:plan.wait});
  const expression='(async ({url,selectors,wait})=>{' +
    'if (location.href!==url || window!==top) throw Error("Document changed");'+
    'function visible(el){return el.getClientRects().length>0 && el.checkVisibility({opacityProperty:true,visibilityProperty:true});}'+
    'function ready(){return selectors.every(s=>Array.from(document.querySelectorAll(s)).some(visible));}'+
    'const deadline=performance.now()+wait;let matched=false;if(wait)matched=await new Promise((resolve,reject)=>{'+
    'let done=false; function finish(value,err){if(done)return; done=true;observer.disconnect();clearInterval(poll);clearTimeout(timer);if(err)reject(err);else resolve(value);}'+
    'function sample(){if(done)return;if(performance.now()>=deadline)return finish(false);'+
    'try{const ok=ready();if(performance.now()>=deadline)finish(false);else if(ok)finish(true);}catch(e){finish(false,e);}}'+
    'const observer=new MutationObserver(()=>sample());const poll=setInterval(sample,60);'+
    'const timer=setTimeout(()=>finish(false),Math.max(0,deadline-performance.now()));observer.observe(document,{subtree:true,childList:true,attributes:true,characterData:true});'+
    'sample();});'+
    'if(location.href!==url)throw Error("Document changed");'+
    'if(wait)return {matched};'+
    'let budget=2048;return selectors.map(selector=>{'+
    'const all=Array.from(document.querySelectorAll(selector)).filter(visible);'+
    'const text=all.slice(0,100).map(el=>{const fields="input,textarea,select,[contenteditable]";if(budget===0 || el.closest(fields) || el.querySelector(fields))return "";'+
    'const s=(el.innerText||"").slice(0,budget);budget-=s.length;return s;});'+
    'return {count:all.length,text,truncated:budget===0 || all.length>100};});'+
    '})('+params+')';
  const reply=await page.cdp("Runtime.evaluate",JSON.stringify({
    contextId:world.executionContextId,expression,awaitPromise:true,returnByValue:true}));
  const end=await frame();
  if(reply.exceptionDetails || reply.result.value==null || start.id!==end.id || start.loaderId!==end.loaderId ||
     end.url.split('#')[0]!==job.url.split('#')[0]) throw Error("Document changed or observation failed");
  return {page:job.page, result:reply.result.value};
}));
const after=await browser.pages.list();
if(plan.pages.some((j,i)=>identify(after,j)!==targets[i]))throw Error("Physical target changed");
return plan.wait ? values[0].result : values;
"""
