use super::*;

#[derive(Clone)]
pub(crate) struct Parent {
    pub(super) session: String,
    frame: String,
    child: String,
}
struct Child {
    index: u64,
    id: String,
    name: String,
    url: String,
    oopif: bool,
    provisional: bool,
}
impl Page {
    pub(crate) fn frame_id(&self) -> &str {
        self.parents.last().map_or(&self.id, |p| &p.child)
    }
    pub(crate) fn subtree<'a>(&self, tree: &'a Value) -> Result<&'a Value> {
        let mut stack = vec![&tree["frameTree"]];
        while let Some(t) = stack.pop() {
            if t["frame"]["id"] == self.frame_id() {
                return Ok(t);
            }
            if let Some(children) = t["childFrames"].as_array() {
                stack.extend(children);
            }
        }
        bail!("DOCUMENT_CHANGED")
    }
}

impl Live {
    // Use the actual owner in the isolated parent realm. Frame IDs and target
    // IDs differ for local descendants. Never select by a global iframe index.
    async fn owner_info(&self, parent: &Parent, point: Option<(f64, f64)>) -> Result<Value> {
        let sid = &parent.session;
        let owner = self
            .link
            .send(sid, "DOM.getFrameOwner", json!({"frameId":parent.child}))
            .await?;
        let world = self
            .link
            .send(
                sid,
                "Page.createIsolatedWorld",
                json!({"frameId":parent.frame,"worldName":"neo-v2-isolated"}),
            )
            .await?;
        let node=self.link.send(sid,"DOM.resolveNode",json!({"backendNodeId":owner["backendNodeId"],"executionContextId":world["executionContextId"]})).await?;
        let obj = req(&node["object"], "objectId")?;
        let js = r#"function(point){
            if(this.ownerDocument!==document||!this.isConnected)return null;
            if(!point){
                for(let i=0;i<frames.length;i++)if(frames[i]===this.contentWindow)return {index:i,name:this.name||'',loading:!!this.src && this.src!=='about:blank'};
                return null;
            }
            const r=this.getBoundingClientRect(),s=getComputedStyle(this);
            if(!this.offsetWidth||!this.offsetHeight)return null;
            const x=r.left+(this.clientLeft+parseFloat(s.paddingLeft)+point[0])*r.width/this.offsetWidth;
            const y=r.top+(this.clientTop+parseFloat(s.paddingTop)+point[1])*r.height/this.offsetHeight;
            if(this.getRootNode().elementFromPoint(x,y)!==this)return null;
            return {x,y};
        }"#;
        let result=self.link.send(sid,"Runtime.callFunctionOn",json!({"objectId":obj,"functionDeclaration":js,"arguments":[{"value":point}],"returnByValue":true})).await;
        self.link
            .send(sid, "Runtime.releaseObject", json!({"objectId":obj}))
            .await?;
        Ok(result?["result"]["value"].clone())
    }
    async fn children(&self, p: &Page) -> Result<Vec<Child>> {
        let tree = self
            .link
            .send(&p.session, "Page.getFrameTree", json!({}))
            .await?;
        let mut items = BTreeMap::new();
        if let Some(children) = p.subtree(&tree)?["childFrames"].as_array() {
            for child in children {
                let f = &child["frame"];
                items.insert(
                    req(f, "id")?.to_owned(),
                    (
                        req(f, "url")?.to_owned(),
                        false,
                        f["name"].as_str().unwrap_or_default().to_owned(),
                    ),
                );
            }
        }
        for q in self
            .link
            .tree
            .borrow()
            .values()
            .filter(|q| q.kind == "iframe" && q.parent == p.session && !q.session.is_empty())
        {
            items.insert(q.id.clone(), (q.url.clone(), true, String::new()));
        }
        let mut out = Vec::new();
        for (id, (url, oopif, frame_name)) in items {
            let owner = Parent {
                session: p.session.clone(),
                frame: p.frame_id().into(),
                child: id.clone(),
            };
            let info = self.owner_info(&owner, None).await?;
            if let Some(index) = info["index"].as_u64() {
                out.push(Child {
                    index,
                    id,
                    provisional: (url.is_empty() || url == "about:blank")
                        && info["loading"] == true,
                    url,
                    oopif,
                    name: if frame_name.is_empty() {
                        req(&info, "name")?.to_owned()
                    } else {
                        frame_name
                    },
                });
            }
        }
        out.sort_by_key(|c| c.index);
        Ok(out)
    }
    pub(crate) async fn frame_summary(&self, p: &Page) -> Result<Value> {
        Ok(Value::Array(self.children(p).await?.iter().map(|c|json!({
            "index":c.index,"name":c.name.chars().filter(|c|!c.is_control()).take(180).collect::<String>(),
            "url":clean(&c.url),"oopif":c.oopif
        })).collect()))
    }
    pub(crate) async fn frame(&self, root: &Page, a: &Value) -> Result<Page> {
        let mut p = root.clone();
        let Some(path) = a.get("frame_path") else {
            return Ok(p);
        };
        for step in path.as_array().context("INVALID_FRAME_PATH")? {
            ensure!(
                step.is_u64() || step.as_str().is_some_and(|s| !s.is_empty()),
                "INVALID_FRAME_PATH"
            );
            let end = Instant::now() + Duration::from_millis(1500);
            let child = loop {
                let mut matches = self.children(&p).await?.into_iter().filter(|c| {
                    step.as_u64() == Some(c.index)
                        || step == &c.name
                        || step == &c.url
                        || step == &clean(&c.url)
                });
                if let Some(found) = matches.next() {
                    ensure!(matches.next().is_none(), "AMBIGUOUS_FRAME");
                    // Do not bind the initial blank document while a framed
                    // resource is loading and may acquire its own session.
                    if !found.provisional || Instant::now() >= end {
                        break found;
                    }
                }
                ensure!(Instant::now() < end, "FRAME_NOT_FOUND");
                sleep(Duration::from_millis(30)).await;
            };
            let parent = Parent {
                session: p.session.clone(),
                frame: p.frame_id().into(),
                child: child.id.clone(),
            };
            if child.oopif {
                let mut q = self.link.ready(&child.id).await?;
                ensure!(q.parent == p.session, "FRAME_DETACHED");
                q.parents = p.parents;
                p = q;
            }
            p.url = clean(&child.url);
            p.parents.push(parent);
        }
        Ok(p)
    }
    // Validate occlusion all the way to the tab. CDP routes input in the
    // viewport of the receiving session, which may itself be an OOPIF.
    pub(super) async fn pointer_coordinates(
        &self,
        p: &Page,
        point: &Value,
    ) -> Result<((f64, f64), (f64, f64))> {
        let xy = |v: &Value| {
            anyhow::Ok((
                v["x"].as_f64().context("ELEMENT_OBSCURED")?,
                v["y"].as_f64().context("ELEMENT_OBSCURED")?,
            ))
        };
        let mut pos = xy(point)?;
        let mut local = pos;
        for parent in p.parents.iter().rev() {
            pos = xy(&self.owner_info(parent, Some(pos)).await?)?;
            if parent.session == p.session {
                local = pos;
            }
        }
        Ok((local, pos))
    }
}
