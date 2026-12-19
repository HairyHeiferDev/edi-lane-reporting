"use strict";
const A=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const enc=encodeURIComponent;

async function api(path,opt){
  const r=await fetch("/api"+path,Object.assign({headers:{"Content-Type":"application/json","X-Requested-With":"XMLHttpRequest"},credentials:"same-origin"},opt));
  const j=await r.json().catch(()=>({}));
  if(r.status===401&&!path.startsWith("/auth/")) showAuth();
  if(!r.ok) throw j;
  return j;
}
function errMsg(e){
  if(e instanceof TypeError) return "Could not reach the server. Check your connection.";
  const d=e&&e.detail;
  if(typeof d==="string") return d;
  if(d&&d.errors) return Object.values(d.errors)[0];
  return "Something went wrong. Try again.";
}
const fmt=iso=>{
  const d=new Date(iso+"T00:00:00"),o={month:"short",day:"numeric"};
  if(d.getFullYear()!==new Date().getFullYear()) o.year="numeric";
  return d.toLocaleDateString("en-CA",o);
};
let flashTimer;
function flash(text,bad){
  const f=A("flash");f.textContent=text;f.className="flash"+(bad?" bad":"");
  clearTimeout(flashTimer);flashTimer=setTimeout(()=>{f.textContent="";},6000);
}


let S=[],hist={},openRef=null,cfg={registration:true,reset:true};
async function load(){
  try{const d=await api("/shipments?limit=500");S=d.shipments;render();}
  catch(e){A("rows").innerHTML='<tr><td colspan="6" class="empty">'+esc(errMsg(e))+"</td></tr>";}
}
async function loadHistory(ref){
  try{const d=await api("/shipments/"+enc(ref));hist[ref]=d.history;}catch(e){hist[ref]=null;}
  if(openRef===ref) render();
}
const LABEL={created:"Booked",pick:"Marked picked up",done:"Marked delivered",pod:"Recorded POD",cancel:"Cancelled",eta:"ETA revised"};
const labelFor=a=>LABEL[a]||(a.startsWith("edi_")?"EDI 214 status "+a.slice(4).toUpperCase():a);
function history(ref){
  const h=hist[ref];
  if(h===undefined) return "<p class=\"note\">Loading history...</p>";
  if(!h||!h.length) return "<p class=\"note\">No history recorded.</p>";
  return '<ul class="hist">'+h.map(x=>"<li><b>"+esc(labelFor(x.action))+"</b> by "+esc(x.actor)+", "+esc(new Date(x.at).toLocaleString("en-CA"))+(x.detail?" ("+esc(x.detail)+")":"")+"</li>").join("")+"</ul>";
}
function acts(s){
  const b=(a,t)=>'<button class="go" type="button" data-a="'+a+'" data-r="'+esc(s.ref)+'">'+t+"</button>";
  let h="";
  if(s.status==="Booked") h+=b("pick","Mark picked up")+b("cancel","Cancel shipment");
  else if(s.status!=="Delivered"&&s.status!=="Cancelled") h+=b("done","Mark delivered");
  else if(s.status==="Delivered"&&!s.pod) h+=b("pod","Record POD");
  return h;
}
function render(){
  const body=A("rows");
  if(!S.length) body.innerHTML='<tr><td colspan="6" class="empty">No tracked shipments yet. Add one below, then post EDI statuses against it.</td></tr>';
  else body.innerHTML=S.map(s=>{
    let h='<tr class="row" tabindex="0" data-r="'+esc(s.ref)+'"><td><b>'+esc(s.ref)+"</b></td><td>"+esc(s.service)+"</td><td>"+esc(s.origin)+" to "+esc(s.destination)+"</td><td>"+fmt(s.eta)+"</td><td>"+esc(s.status)+"</td><td>"+(s.pod?"Yes":"No")+"</td></tr>";
    if(openRef===s.ref) h+='<tr class="detail"><td colspan="6"><dl><dt>Customer</dt><dd>'+esc(s.customer)+"</dd><dt>Pickup</dt><dd>"+fmt(s.pickup)+'</dd></dl><div class="acts">'+acts(s)+"</div><h3>History</h3>"+history(s.ref)+"</td></tr>";
    return h;
  }).join("");
  A("count").textContent=S.length+" tracked shipment(s)";
}
function toggle(tr){
  if(!tr)return;
  const r=tr.dataset.r;
  openRef=openRef===r?null:r;
  render();
  if(openRef) loadHistory(r);
}
async function act(ref,a){
  try{
    if(a==="cancel"&&!confirm("Cancel "+ref+"? This cannot be undone.")) return;
    await api("/shipments/"+enc(ref)+"/action",{method:"POST",body:JSON.stringify({action:a})});
    flash("Updated "+ref+".");
  }catch(e){flash(errMsg(e),true);}
  await load();
  if(openRef===ref) loadHistory(ref);
}
A("rows").addEventListener("click",e=>{
  const b=e.target.closest("button[data-a]");
  if(b){act(b.dataset.r,b.dataset.a);return;}
  toggle(e.target.closest("tr.row"));
});
A("rows").addEventListener("keydown",e=>{
  if((e.key==="Enter"||e.key===" ")&&e.target.matches("tr.row")){e.preventDefault();toggle(e.target);}
});
A("reset").addEventListener("click",async()=>{
  if(!confirm("Replace all tracked shipments, EDI messages and history with the sample data?")) return;
  try{await api("/reset",{method:"POST"});openRef=null;hist={};flash("Sample data restored.");}catch(e){flash(errMsg(e),true);}
  load();loadReport();loadReview();
});

const F={reference:"f-ref",customer:"f-c",origin:"f-o",destination:"f-d",pickup:"f-p",eta:"f-e"},E={reference:"e-ref",customer:"e-c",origin:"e-o",destination:"e-d",pickup:"e-p",eta:"e-e"};
A("save").addEventListener("click",async()=>{
  const v=id=>A(id).value.trim(),out=A("saved");
  const body={reference:v("f-ref"),service:A("f-svc").value,customer:v("f-c"),origin:v("f-o"),destination:v("f-d"),pickup:v("f-p"),eta:v("f-e")};
  Object.values(E).forEach(id=>A(id).textContent="");
  try{
    await api("/shipments",{method:"POST",body:JSON.stringify(body)});
    out.textContent="Added "+body.reference+". It now appears in the table above.";
    Object.values(F).forEach(id=>A(id).value="");
    load();
  }catch(e){
    const errs=(e.detail&&e.detail.errors)||{};
    Object.keys(errs).forEach(k=>{if(E[k])A(E[k]).textContent=errs[k];});
    out.textContent=Object.keys(errs).length?"Fix the highlighted fields and try again.":errMsg(e);
  }
});

let mode="login";
function setMode(m){
  mode=m;A("tab-login").setAttribute("aria-pressed",m==="login");A("tab-reg").setAttribute("aria-pressed",m==="register");
  A("au-go").textContent=m==="login"?"Sign in":"Create account";
  A("au-pass").autocomplete=m==="login"?"current-password":"new-password";
  A("au-hint").hidden=m==="login";A("au-err").textContent="";
}
function showAuth(){A("app").hidden=true;A("who").hidden=true;A("auth").hidden=false;A("tab-reg").hidden=!cfg.registration;}
function showApp(u){
  A("auth").hidden=true;A("app").hidden=false;A("who").hidden=false;
  A("who-name").textContent=u.username+(u.role==="admin"?" (admin)":"");
  A("reset").hidden=u.role!=="admin"||!cfg.reset;load();loadReport();loadReview();
}
async function boot(){
  try{cfg=await api("/config");}catch(e){}
  try{showApp(await api("/auth/me"));}catch(e){showAuth();}
}
A("auth").addEventListener("submit",async e=>{
  e.preventDefault();
  const body={username:A("au-user").value,password:A("au-pass").value};
  try{
    const u=await api(mode==="login"?"/auth/login":"/auth/register",{method:"POST",body:JSON.stringify(body)});
    A("au-pass").value="";A("au-err").textContent="";showApp(u);
  }catch(x){A("au-err").textContent=errMsg(x);}
});
A("tab-login").addEventListener("click",()=>setMode("login"));
A("tab-reg").addEventListener("click",()=>setMode("register"));
function signedOut(){S=[];hist={};openRef=null;showAuth();}
A("signout").addEventListener("click",async()=>{try{await api("/auth/logout",{method:"POST"});}catch(e){}signedOut();});
A("signout-all").addEventListener("click",async()=>{try{await api("/auth/logout-all",{method:"POST"});}catch(e){}signedOut();});
A("pw-form").addEventListener("submit",async e=>{
  e.preventDefault();A("pw-err").textContent="";
  try{
    await api("/auth/password",{method:"POST",body:JSON.stringify({current_password:A("pw-cur").value,new_password:A("pw-new").value})});
    A("pw-cur").value="";A("pw-new").value="";flash("Password changed. Other devices were signed out.");
  }catch(x){A("pw-err").textContent=errMsg(x);}
});

// ---- lane performance report ----
const repState={group:"lane"};
function repParams(){
  const p=new URLSearchParams({group_by:repState.group});
  if(A("rep-from").value) p.set("date_from",A("rep-from").value);
  if(A("rep-to").value) p.set("date_to",A("rep-to").value);
  return p;
}
const pct=v=>v===null||v===undefined?"-":v+"%";
const num=v=>v===null||v===undefined?"-":v;
async function loadReport(){
  try{
    const d=await api("/reports/lane-performance?"+repParams());
    const t=d.summary;
    A("rep-stats").innerHTML=
      "<div><b>"+esc(pct(t.on_time_rate))+"</b><span>on time overall</span></div>"+
      "<div><b>"+esc(t.delivered)+"</b><span>delivered</span></div>"+
      "<div><b>"+esc(t.late)+"</b><span>late</span></div>"+
      "<div><b>"+esc(num(t.avg_days_late))+"</b><span>avg days late</span></div>"+
      "<div><b>"+esc(pct(t.pod_rate))+"</b><span>POD received</span></div>";
    A("rep-head").textContent=d.group_label;
    A("rep-rows").innerHTML=d.rows.length?d.rows.map(r=>
      '<tr class="row" tabindex="0" data-k="'+esc(r.group_key)+'"><td><b>'+esc(r.group_key)+"</b></td><td>"+esc(r.delivered)+
      "</td><td>"+esc(pct(r.on_time_rate))+" ("+esc(r.on_time)+")</td><td>"+esc(r.late)+"</td><td>"+esc(num(r.avg_transit_days))+
      "</td><td>"+esc(num(r.avg_days_late))+"</td><td>"+esc(pct(r.pod_rate))+"</td></tr>").join("")
      :'<tr><td colspan="7" class="empty">No delivered shipments in this period. Widen the dates or import history below.</td></tr>';
    const tr=d.trend,max=Math.max(1,...tr.map(x=>x.delivered));
    let g="";
    tr.forEach((x,i)=>{const w=Math.round(x.delivered/max*260),ow=Math.round((x.on_time_rate||0)/100*w);
      g+='<text x="0" y="'+(i*24+16)+'">'+esc(x.week_of)+'</text><rect x="110" y="'+(i*24+4)+'" width="'+Math.max(w,2)+'" height="14" fill="var(--chip)"/><rect x="110" y="'+(i*24+4)+'" width="'+Math.max(ow,2)+'" height="14" fill="var(--accent)"/><text x="'+(118+w)+'" y="'+(i*24+16)+'">'+esc(pct(x.on_time_rate))+" of "+esc(x.delivered)+"</text>";});
    A("rep-trend").innerHTML=tr.length?'<h3>Weekly trend (on-time share of deliveries)</h3><svg class="chart wide" viewBox="0 0 560 '+(tr.length*24+8)+'" role="img" aria-label="Weekly on-time trend">'+g+"</svg>":"";
    A("rep-csv").href="/api/reports/lane-performance.csv?"+repParams();
    const fp=repParams();fp.delete("group_by");
    A("rep-pbi").href="/api/reports/powerbi.csv?"+fp;
  }catch(e){A("rep-rows").innerHTML='<tr><td colspan="7" class="empty">'+esc(errMsg(e))+"</td></tr>";}
}
async function drill(key){
  try{
    const p=repParams();p.set("key",key);
    const d=await api("/reports/drilldown?"+p);
    A("rep-drill").innerHTML="<h3>"+esc(key)+": "+esc(d.total)+" delivered shipment(s)"+(d.truncated?" (showing first "+esc(d.shipments.length)+")":"")+"</h3>"+
      '<div class="scroll"><table><thead><tr><th>Reference</th><th>Customer</th><th>Promised</th><th>Delivered</th><th>Result</th><th>POD</th></tr></thead><tbody>'+
      d.shipments.map(x=>"<tr><td><b>"+esc(x.ref)+"</b></td><td>"+esc(x.customer)+"</td><td>"+esc(fmt(x.promised))+"</td><td>"+esc(fmt(x.delivered))+
        '</td><td>'+(x.on_time?'<span class="tag t-ok">On time</span>':'<span class="tag t-late">Late '+esc(x.days_vs_promise)+' d</span>')+
        "</td><td>"+(x.pod?"Yes":"No")+"</td></tr>").join("")+"</tbody></table></div>";
  }catch(e){flash(errMsg(e),true);}
}
A("rep-group").addEventListener("change",e=>{repState.group=e.target.value;A("rep-drill").innerHTML="";loadReport();});
A("rep-go").addEventListener("click",loadReport);
A("rep-rows").addEventListener("click",e=>{const tr=e.target.closest("tr.row");if(tr)drill(tr.dataset.k);});
A("rep-rows").addEventListener("keydown",e=>{
  if((e.key==="Enter"||e.key===" ")&&e.target.matches("tr.row")){e.preventDefault();drill(e.target.dataset.k);}
});
A("imp-file").addEventListener("change",async e=>{
  const f=e.target.files[0];if(f)A("imp-text").value=await f.text();
});
A("imp-go").addEventListener("click",async()=>{
  const out=A("imp-out");
  try{
    const d=await api("/reports/import",{method:"POST",headers:{"Content-Type":"text/csv","X-Requested-With":"XMLHttpRequest"},body:A("imp-text").value});
    out.innerHTML="Imported <b>"+esc(d.imported)+"</b> of "+esc(d.rows_total)+" row(s); rejected <b>"+esc(d.rejected)+"</b>."+
      (d.errors.length?'<ul class="hist">'+d.errors.map(x=>"<li>Line "+esc(x.line)+(x.reference?" ("+esc(x.reference)+")":"")+": "+esc(x.errors.join(" "))+"</li>").join("")+"</ul>":"")+
      (d.errors_truncated?"<p>More errors not shown.</p>":"");
    loadReport();
  }catch(e){out.textContent=errMsg(e);}
});

// ---- EDI 214 feed ----
A("edi-sample").addEventListener("click",async()=>{
  try{
    const d=await api("/edi/sample?ref="+enc(A("edi-ref").value.trim())+"&code="+enc(A("edi-code").value));
    A("edi-text").value=d.message;A("edi-out").textContent="Sample loaded: "+d.label+". Post it, then post it again to see the duplicate ignored.";
  }catch(e){A("edi-out").textContent=errMsg(e);}
});
A("edi-post").addEventListener("click",async()=>{
  const out=A("edi-out");
  try{
    const d=await api("/edi/214",{method:"POST",headers:{"Content-Type":"text/plain","X-Requested-With":"XMLHttpRequest"},body:A("edi-text").value});
    out.innerHTML="Accepted <b>"+esc(d.summary.accepted)+"</b>, duplicates ignored <b>"+esc(d.summary.duplicate)+
      "</b>, rejected to review <b>"+esc(d.summary.rejected)+"</b>."+
      '<ul class="hist">'+d.results.map(r=>"<li>"+esc(r.ref||"message")+" "+esc(r.code||"")+": <b>"+esc(r.outcome)+"</b> "+
        esc(r.detail||(r.errors||[]).join(" "))+"</li>").join("")+"</ul>";
    load();loadReview();
  }catch(e){out.textContent=errMsg(e);}
});
async function loadReview(){
  try{
    const d=await api("/edi/review");
    A("edi-review").innerHTML=d.review.length?d.review.map(x=>
      '<div class="review"><b>#'+esc(x.id)+"</b> "+esc(x.ref||"unreadable message")+" from "+esc(x.sender||"unknown sender")+
      " - "+esc(x.errors.join(" "))+
      (x.message_id?' <button class="chip" type="button" data-review="retry" data-id="'+esc(x.id)+'">Retry</button>'
                   :' <span class="note">Sender must correct and re-send.</span>')+
      ' <button class="chip" type="button" data-review="discard" data-id="'+esc(x.id)+'">Discard</button></div>').join("")
      :'<p class="note">Nothing waiting. Rejected EDI messages will appear here.</p>';
  }catch(e){A("edi-review").innerHTML='<p class="note">'+esc(errMsg(e))+"</p>";}
}
A("edi-review").addEventListener("click",async e=>{
  const b=e.target.closest("button[data-review]");if(!b)return;
  try{
    const d=await api("/edi/review/"+enc(b.dataset.id),{method:"POST",body:JSON.stringify({action:b.dataset.review})});
    flash(d.ok?"Review item "+d.status+".":"Still cannot be applied; it stays in the queue.",!d.ok);
  }catch(x){flash(errMsg(x),true);}
  load();loadReview();
});

boot();
