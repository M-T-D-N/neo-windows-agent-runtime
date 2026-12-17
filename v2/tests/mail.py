"""Standalone loopback regression for minimized mail-style web applications."""
import browser as b

original = b.page


def page(path):
    if path != "/mail":
        return original(path)
    return """<!doctype html><meta charset=utf-8>
    <div id=send class="T-I aoO" role=button tabindex=0 aria-label="Send" data-tooltip=secondary>Send</div>
    <div id=body role=textbox contenteditable=true data-tooltip="Mail body">one<div>two</div><div><br></div><div>four</div></div>
    <div id=disabled aria-disabled=true role=button></div><input type=password id=secret aria-label="secret-label">
    <input id=result><input id=keys><input id=route>
    <div role=menuitem title=test></div><div role=link></div><div role=checkbox></div><div role=tab></div><div role=combobox></div>
    <div tabindex=0 id=delegate role=combobox><input id=inner></div><div id=noFocus></div>
    <script>
    delegate.onfocus=()=>inner.focus();
    inner.onkeydown=e=>{if(e.isTrusted)inner.value=e.code};
    let historyLog=[],count=0,sp=0,ctrl=0;
    for (const type of ['mousedown','mouseup','click']) send.addEventListener(type,e=>{
        historyLog.push([type,e.isTrusted]);
        if(type==='click'){
            if(historyLog.length===3 && historyLog.every(x=>x[1]) &&
               historyLog.map(x=>x[0]).join()==='mousedown,mouseup,click')count++;
            result.value=String(count);historyLog=[];
        }
    });
    document.getElementById('body').addEventListener('keydown',e=>{
       if(e.ctrlKey && e.code==='Enter' && e.isTrusted){ctrl++;e.preventDefault();keys.value=ctrl+'/'+sp}
    });
    send.onkeydown=e=>{if(e.code==='Space'&&e.key===' '&&e.isTrusted){sp++;e.preventDefault();keys.value=ctrl+'/'+sp}};
    onhashchange=()=>{
        if(location.hash==='#inbox?compose=new')history.replaceState(null,'','#inbox?compose=draft-123');
        route.value=location.hash;
    };
    </script>""".encode()


def run(c):
    t=c.new('/mail#inbox')
    l=t['lease_id']
    pid=b.live()[0]['pid']
    h=b.wait(lambda:b.browser_hwnd(pid))
    assert b.u.IsIconic(h)
    with b.Observe(pid) as obs:
        initial=b.u.GetForegroundWindow()
        assert b.owner(initial)!=pid
        tree=b.content(c.call('snapshot',lease_id=l))
        items=tree['elements']
        roles={x['role'] for x in items}
        assert set('button link textbox menuitem tab checkbox combobox'.split())<=roles
        labels={x['ref']:x['label'] for x in items}
        assert all(labels.values()) and labels['#send']=='Send' and labels['#body']=='Mail body'
        assert labels['#secret']=='[masked]' and 'secret-label' not in str(tree)
        errors={}
        for ref,why in [('#absent','ELEMENT_NOT_FOUND'),('div','AMBIGUOUS_REF'),('#disabled','ELEMENT_DISABLED'),('#secret','SENSITIVE_ELEMENT')]:
            r=c.raw('act',kind='click',ref=ref,lease_id=l)
            assert r['error']['data']['code']==why,r
            errors[ref]=why
        b.stage('controls',roles=sorted(roles),labels=len(labels),errors=errors)
        def act(kind,ref,**kwargs):
            return b.content(c.call('act',kind=kind,ref=ref,lease_id=l,**kwargs))['value']
        assert act('press','#body',value='Home')=='one\ntwo\n\nfour'
        for v in ('한글\n二行目\n\nlast','1\n\n\n4','x\n',''):
            assert b.fill(c,l,v,'#body')==v
        b.stage('multiline',mixed=True,fills=4)
        for key in ('Home','End','PageUp','PageDown','ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Escape','Delete'):
            act('press','#delegate',value=key)
            assert b.item_value(c,l,'#inner')==key
        assert c.raw('act',kind='press',ref='#noFocus',value='Home',lease_id=l)['error']['data']['code']=='ELEMENT_NOT_FOCUSABLE'
        b.stage('focus',delegated_keys=10,nonfocus_rejected=True)
        for i in range(1,101):
            act('click','#send')
            assert b.item_value(c,l,'#result')==str(i),i
            act('press','#body',value='Control+Enter')
            act('press','#send',value='Space')
            assert b.item_value(c,l,'#keys')==f'{i}/{i}',i
            assert b.u.IsIconic(h) and b.u.GetForegroundWindow()==initial and not obs.changes,obs.events
        times=[]
        for frag in ['#inbox?compose=new','#inbox']*5:
            start=b.clock()
            r=c.call('navigate',action='goto',url=b.site+'/mail'+frag,lease_id=l)
            expected=frag.replace('compose=new','compose=draft-123')
            b.wait(lambda:b.item_value(c,l,'#route')==expected)
            times.append(b.ms(start))
            assert r['navigated'] and r['same_document'] and times[-1]<500,(r,times)
        assert b.u.IsIconic(h) and not obs.changes and b.u.GetForegroundWindow()==initial
    assert not obs.changes
    b.stage('mail',trusted_clicks=i,ctrl_enter=i,space=i,hash_ms=times,foreground_changes=obs.changes)
    b.physical_close(c,l)


if __name__=='__main__':
    b.run=run
    b.page=page
    b.main()
