(function(){
  "use strict";
  // Base-path aware: works served at /admin OR behind a proxy prefix (/<prefix>/admin).
  var _ai = location.pathname.indexOf("/admin");
  var API = _ai >= 0 ? location.pathname.slice(0, _ai + 6) : "/admin";   // ".../admin"
  var ROOT = API.replace(/\/admin$/, "");                                // proxy prefix ("" if none) — used by the Metrics tab
  var $ = function(s,r){return (r||document).querySelector(s);};
  var elTabs = $("#tabs"), elSections = $("#sections"), elStatus = $("#status");
  var btnSave = $("#btn-save"), btnReset = $("#btn-reset");
  var esc = function(s){return String(s==null?"":s).replace(/[&<>"]/g,function(c){return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c];});};
  // Inline markdown for captured prompts/answers (they are authored in markdown): escape first,
  // then render **bold**, *italic*, `code` so the Activity feed doesn't show raw ** and ` markers.
  var mdI = function(s){
    return esc(s)
      .replace(/(^|\s)#{1,6}\s+/g,'$1')                 // strip ATX heading markers (### Title)
      .replace(/\*\*([^*]+)\*\*/g,'<b>$1</b>')
      .replace(/(^|[\s(])\*([^*\s][^*]*?)\*(?=[\s).,;:!?]|$)/g,'$1<i>$2</i>')
      .replace(/`([^`]+)`/g,'<code class="mdc">$1</code>');
  };
  // Strip control characters so a corrupted header value (e.g. an encrypted X-Selected-App
  // that decoded to control bytes) can never render as mangled/cut-off text.
  var cc = function(s){ return String(s==null?"":s).replace(/[\u0000-\u001f\u007f-\u009f]/g,"").trim(); };
  // Safe DOM id from an arbitrary config key/group (used to wire aria-labelledby / tabs).
  var sid = function(s){return String(s==null?"":s).replace(/[^\w-]/g,"_");};
  var params = [];       // from server
  var pending = {};       // key -> new value (dirty)

  function setStatus(msg, cls){ elStatus.textContent = msg||""; elStatus.className = cls||""; }
  function markDirty(){ var n=Object.keys(pending).length; btnSave.disabled = n===0;
    if(n) setStatus(n+" unsaved change"+(n>1?"s":""), "dirty"); else setStatus("", ""); }

  function ctlFor(p){
    var v = (p.key in pending) ? pending[p.key] : p.value;
    // Associate every control with its parameter name (+ description) so assistive tech
    // announces a meaningful accessible name, and expose the current state textually.
    var lab = ' aria-labelledby="lbl-'+sid(p.key)+' desc-'+sid(p.key)+'"';
    if(p.type==="bool"){
      var on = !!v;
      return '<label class="switch"><input type="checkbox" data-key="'+esc(p.key)+'"'+(on?" checked":"")+lab+'>'
        +'<span class="track" aria-hidden="true"><span class="knob"></span></span><span class="state">'+(on?"On":"Off")+'</span></label>';
    }
    if(p.type==="select"){
      var opts=(p.options||[]).map(function(o){return '<option value="'+esc(o)+'"'+(String(o)===String(v)?" selected":"")+'>'+esc(o)+'</option>';}).join("");
      return '<div class="ctl"><select data-key="'+esc(p.key)+'"'+lab+'>'+opts+'</select></div>';
    }
    if(p.type==="int"||p.type==="float"){
      var step = p.type==="float" ? (p.step||0.1) : 1;
      var mn = ("min" in p)?' min="'+p.min+'"':"", mx=("max" in p)?' max="'+p.max+'"':"";
      return '<div class="ctl"><input type="number" data-key="'+esc(p.key)+'" value="'+esc(v)+'" step="'+step+'"'+mn+mx+lab+'></div>';
    }
    return '<div class="ctl"><input type="text" data-key="'+esc(p.key)+'" value="'+esc(v)+'"'+lab+'></div>';
  }

  function cardFor(p){
    var ovr = p.overridden ? '<span class="ovr">overridden</span>' : '';
    return '<div class="card"><div class="top"><span class="lbl" id="lbl-'+sid(p.key)+'">'+esc(p.label)+ovr+'</span>'
      +'<span class="key mono">'+esc(p.key)+'</span></div>'
      +'<div class="desc" id="desc-'+sid(p.key)+'">'+esc(p.description)+'</div>'
      + ctlFor(p)
      +'<div class="def">default: <span class="mono">'+esc(p.default)+'</span></div></div>';
  }

  function tabBtn(label, key, active){
    return '<button class="admin-tab'+(active?" active":"")+'" data-tab="'+esc(key)+'" role="tab"'
      +' id="tab-'+sid(key)+'" aria-controls="panel-'+sid(key)+'" aria-selected="'+(active?"true":"false")+'"'
      +' tabindex="'+(active?"0":"-1")+'">'+esc(label)+'</button>';
  }

  function render(){
    var groups = [];
    params.forEach(function(p){ if(groups.indexOf(p.group)<0) groups.push(p.group); });
    var SH=function(t){ return '<div class="side-group" role="presentation">'+esc(t)+'</div>'; };
    elTabs.innerHTML = SH("Settings")
      + groups.map(function(g,i){ return tabBtn(g,g,i===0); }).join("")
      + SH("Monitor")
      + tabBtn("Health","__health__",false)
      + tabBtn("Metrics","__metrics__",false)
      + tabBtn("Activity","__activity__",false)
      + tabBtn("History","__history__",false)
      + tabBtn("Security","__secscope__",false)
      + SH("Build")
      + tabBtn("Skills","__workflows__",false)
      + tabBtn("Calendar","__seasons__",false)
      + tabBtn("Guide","__guide__",false)
      + tabBtn("API","__api__",false)
      + tabBtn("Docs","__docs__",false)
      + SH("Operations")
      + tabBtn("Deploy","__deploy__",false)
      + tabBtn("Audit","__audit__",false)
      + tabBtn("Storage","__storage__",false)
      + tabBtn("Backups","__backups__",false)
      + tabBtn("Logs","__logs__",false);
    elSections.innerHTML = groups.map(function(g,i){
      var cards = params.filter(function(p){return p.group===g;}).map(cardFor).join("");
      return '<section class="admin-section'+(i===0?" active":"")+'" data-tab="'+esc(g)+'" role="tabpanel"'
        +' id="panel-'+sid(g)+'" aria-labelledby="tab-'+sid(g)+'" tabindex="0"><div class="cards">'+cards+'</div></section>';
    }).join("") + healthSectionHTML() + metricsSectionHTML() + activitySectionHTML() + historySectionHTML() + workflowsSectionHTML() + seasonsSectionHTML() + guideSectionHTML() + apiSectionHTML() + docsSectionHTML() + auditSectionHTML() + storageSectionHTML() + backupsSectionHTML() + logsSectionHTML() + securitySectionHTML() + deploySectionHTML();
    // tab switching — WAI-ARIA tabs: roving tabindex, arrow/Home/End keys, aria-selected.
    // (only the .admin-tab buttons are tabs; the .side-group dividers are skipped)
    var tabEls = Array.prototype.slice.call(elTabs.querySelectorAll(".admin-tab"));
    function selectTab(btn){
      tabEls.forEach(function(b){
        var on = b===btn;
        b.classList.toggle("active", on);
        b.setAttribute("aria-selected", on?"true":"false");
        b.tabIndex = on?0:-1;
      });
      Array.prototype.forEach.call(elSections.children, function(s){
        s.classList.toggle("active", s.getAttribute("data-tab")===btn.getAttribute("data-tab"));
      });
      var pt=document.getElementById("page-title"); if(pt) pt.textContent = (btn.textContent||"").trim() || "Configuration";
      // Lazy-load the guide iframe the first time its tab opens (keeps the admin load light).
      if(btn.getAttribute("data-tab")==="__guide__"){ var gf=document.getElementById("guide-frame"); if(gf && !gf.getAttribute("src")) gf.setAttribute("src", API + "/guide"); }
    }
    // The header "Workflow authoring guide" link opens the in-admin Guide tab (no new page).
    var navG = document.getElementById("nav-guide");
    if(navG) navG.addEventListener("click", function(e){ e.preventDefault(); var b=elTabs.querySelector('[data-tab="__guide__"]'); if(b){ b.focus(); selectTab(b); } });
    tabEls.forEach(function(btn, idx){
      btn.addEventListener("click", function(){ selectTab(btn); });
      btn.addEventListener("keydown", function(e){
        var i=null;
        if(e.key==="ArrowRight"||e.key==="ArrowDown") i=(idx+1)%tabEls.length;
        else if(e.key==="ArrowLeft"||e.key==="ArrowUp") i=(idx-1+tabEls.length)%tabEls.length;
        else if(e.key==="Home") i=0;
        else if(e.key==="End") i=tabEls.length-1;
        if(i!==null){ e.preventDefault(); tabEls[i].focus(); selectTab(tabEls[i]); }
      });
    });
    // input wiring
    Array.prototype.forEach.call(elSections.querySelectorAll("[data-key]"), function(inp){
      var handler = function(){
        var key = inp.getAttribute("data-key");
        var spec = params.filter(function(p){return p.key===key;})[0];
        var val;
        if(inp.type==="checkbox"){ val = inp.checked; var st=inp.parentNode.querySelector(".state"); if(st) st.textContent = val?"On":"Off"; }
        else if(spec.type==="int") val = parseInt(inp.value,10);
        else if(spec.type==="float") val = parseFloat(inp.value);
        else val = inp.value;
        // dirty if differs from current server value
        if(String(val)===String(spec.value)) delete pending[key]; else pending[key]=val;
        markDirty();
      };
      inp.addEventListener(inp.type==="checkbox"?"change":"input", handler);
      if(inp.tagName==="SELECT") inp.addEventListener("change", handler);
    });
    initBackups();
    initHealth();
    initMetrics();
    initActivity();
    initWorkflows();
    initSeasons();
    initApi();
    initDocs();
    initAudit();
    initStorage();
    initHistory();
    initLogs();
    initSecurity();
    initDeploy();
  }

  // ── Backups tab (full console: repo · stats · schedule · manual · snapshots) ──
  function badge(txt, color, bg){ return '<span style="font-size:11px;font-weight:600;color:'+color+';background:'+bg+';border-radius:999px;padding:2px 9px">'+esc(txt)+'</span>'; }
  function fmtDur(ms){ if(ms==null) return "—"; return ms>=1000?(ms/1000).toFixed(1)+"s":ms+"ms"; }
  function stateBadge(s){
    if(s==="SUCCESS") return badge("SUCCESS","var(--good)","var(--good-wash)");
    if(s==="IN_PROGRESS") return badge("IN_PROGRESS","var(--amber)","var(--amber-wash)");
    if(s==="FAILED"||s==="PARTIAL") return badge(s,"#b91c1c","#fdeaea");
    return badge(s||"?","var(--ink-2)","#f3f4f6");
  }

  function backupsSectionHTML(){
    return '<section class="admin-section" data-tab="__backups__" role="tabpanel" id="panel-__backups__" aria-labelledby="tab-__backups__" tabindex="0">'
      // repo + stats
      +'<div class="cards" style="margin-bottom:14px">'
      +'<div class="card"><div class="top"><span class="lbl">Repository</span><span id="bk-repo-verify"></span></div>'
      +'<div class="def" style="margin-top:8px">name: <span class="mono" id="bk-repo-name">—</span></div>'
      +'<div class="def">indices: <span class="mono" id="bk-repo-indices">—</span></div></div>'
      +'<div class="card"><div class="top"><span class="lbl">Stats</span></div>'
      +'<div class="def" style="margin-top:8px">snapshots: <b id="bk-stat-total">—</b> &nbsp; last success: <span class="mono" id="bk-stat-last">—</span></div>'
      +'<div class="def" id="bk-stat-states"></div></div></div>'
      // schedule
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Schedule <span id="bk-sch-enabled"></span></span>'
      +'<button id="bk-sch-toggle" class="btn" style="padding:5px 11px">—</button></div>'
      +'<div class="desc">Daily Snapshot-Management policy. Uses standard 5-field cron (min hour dom mon dow).</div>'
      +'<div class="form-row" style="display:flex;gap:12px;flex-wrap:wrap;align-items:flex-end">'
      +'<label style="flex:1;min-width:180px">cron<br><input type="text" id="bk-sch-cron" placeholder="0 2 * * *" style="width:100%;font:inherit;font-size:14px;padding:9px 11px;border:1px solid var(--line);border-radius:9px" class="mono"></label>'
      +'<label style="width:150px">retention (days)<br><input type="number" id="bk-sch-ret" min="1" max="365" style="width:100%;font:inherit;font-size:14px;padding:9px 11px;border:1px solid var(--line);border-radius:9px"></label>'
      +'<button id="bk-sch-save" class="btn primary">Save schedule</button><span id="bk-sch-status" role="status" aria-live="polite" style="font-size:13px"></span></div>'
      +'<div class="def" id="bk-sch-runs" style="margin-top:10px"></div></div>'
      // manual
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Take a snapshot now</span></div>'
      +'<div class="desc">Trigger a snapshot immediately — do this before a major push. Scheduled snapshots keep running regardless.</div>'
      +'<div style="display:flex;gap:9px;align-items:center;flex-wrap:wrap">'
      +'<input type="text" id="bk-label" aria-label="Snapshot label (optional)" placeholder="label (optional, e.g. pre-v1.5-deploy)" style="flex:1;min-width:220px;font:inherit;font-size:14px;padding:9px 11px;border:1px solid var(--line);border-radius:9px">'
      +'<button id="bk-take" class="btn primary">Take snapshot now</button><span id="bk-status" role="status" aria-live="polite" style="font-size:13px"></span></div></div>'
      // snapshots table
      +'<div class="card"><div class="top"><span class="lbl">Recent snapshots</span>'
      +'<button id="bk-refresh" class="btn" style="padding:5px 11px">Refresh</button></div>'
      +'<div id="bk-list" class="desc" style="margin-top:10px">loading…</div></div></section>';
  }

  function renderOverview(d){
    // repo + stats
    var rv = document.getElementById("bk-repo-verify");
    if(rv) rv.innerHTML = d.repository && d.repository.verified ? badge("verified","var(--good)","var(--good-wash)") : badge("unverified","#b91c1c","#fdeaea");
    document.getElementById("bk-repo-name").textContent = (d.repository&&d.repository.name)||"—";
    document.getElementById("bk-repo-indices").textContent = d.indices||"—";
    var st = d.stats||{};
    document.getElementById("bk-stat-total").textContent = st.total!=null?st.total:"—";
    document.getElementById("bk-stat-last").textContent = st.last_success||"—";
    document.getElementById("bk-stat-states").innerHTML = Object.keys(st.by_state||{}).map(function(k){return k+": "+st.by_state[k];}).join(" · ");
    // schedule
    var sch = d.schedule||{};
    var en = document.getElementById("bk-sch-enabled");
    en.innerHTML = !sch.exists ? badge("not set up","var(--ink-2)","#f3f4f6") : (sch.enabled?badge("enabled","var(--good)","var(--good-wash)"):badge("disabled","var(--amber)","var(--amber-wash)"));
    document.getElementById("bk-sch-cron").value = sch.cron||"0 2 * * *";
    document.getElementById("bk-sch-ret").value = sch.retention_days!=null?sch.retention_days:14;
    var tg = document.getElementById("bk-sch-toggle");
    tg.textContent = sch.exists ? (sch.enabled?"Disable":"Enable") : "—";
    tg.disabled = !sch.exists; tg.dataset.next = sch.enabled?"false":"true";
    document.getElementById("bk-sch-save").textContent = sch.exists?"Save schedule":"Set up schedule";
    var runs = "";
    if(sch.last_execution){ runs += "last run: "+stateBadge(sch.last_execution.status)+" <span class='mono'>"+esc(sch.last_execution.time||"")+"</span>"; }
    if(sch.next_execution){ runs += (runs?" &nbsp; ":"")+"next: <span class='mono'>"+esc(sch.next_execution)+"</span>"; }
    document.getElementById("bk-sch-runs").innerHTML = runs;
    // snapshots table
    var el = document.getElementById("bk-list");
    if(d.error){ el.innerHTML = '<span style="color:#b91c1c">'+esc(d.error)+'</span>'; return; }
    var snaps = d.snapshots||[];
    if(!snaps.length){ el.innerHTML = "No snapshots yet."; return; }
    var rows = snaps.map(function(s){
      return '<tr style="border-top:1px solid var(--line)">'
        +'<td style="padding:8px 6px" class="mono">'+esc(s.snapshot)+'</td>'
        +'<td style="padding:8px 6px">'+stateBadge(s.state)+'</td>'
        +'<td style="padding:8px 6px">'+esc(s.trigger||"")+(s.label?' · '+esc(s.label):"")+'</td>'
        +'<td style="padding:8px 6px;white-space:nowrap">'+esc(s.start_time||"—")+'</td>'
        +'<td style="padding:8px 6px" class="mono">'+fmtDur(s.duration_ms)+'</td></tr>';
    }).join("");
    el.innerHTML = '<div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse;font-size:13px">'
      +'<thead><tr style="text-align:left;color:var(--ink-2);font-size:11.5px;text-transform:uppercase;letter-spacing:.04em">'
      +'<th scope="col" style="padding:0 6px 6px">Snapshot</th><th scope="col" style="padding:0 6px 6px">State</th><th scope="col" style="padding:0 6px 6px">Trigger</th>'
      +'<th scope="col" style="padding:0 6px 6px">Started</th><th scope="col" style="padding:0 6px 6px">Duration</th></tr></thead><tbody>'+rows+'</tbody></table></div>';
  }

  function loadBackups(){
    var el = document.getElementById("bk-list"); if(el) el.textContent = "loading…";
    fetch(API+"/backup",{cache:"no-store"}).then(function(r){return r.json();}).then(renderOverview)
      .catch(function(e){ if(el) el.innerHTML='<span style="color:#b91c1c">Failed: '+esc(e.message)+'</span>'; });
  }

  function post(url, body, statusEl, okMsg){
    if(statusEl){ statusEl.textContent="working…"; statusEl.style.color="var(--ink-2)"; }
    return fetch(url,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body||{})})
      .then(function(r){ return r.json().then(function(d){ return {ok:r.ok,d:d}; }); })
      .then(function(res){
        if(!res.ok){ if(statusEl){statusEl.textContent=res.d.detail||"failed";statusEl.style.color="#b91c1c";} }
        else if(statusEl){ statusEl.textContent=okMsg||"done ✓"; statusEl.style.color="var(--good)"; setTimeout(function(){statusEl.textContent="";},3000); }
        return res;
      });
  }

  function initBackups(){
    var take = document.getElementById("bk-take"); if(!take) return;
    take.addEventListener("click", function(){
      var label=(document.getElementById("bk-label").value||"").trim();
      take.disabled=true;
      post(API+"/backup",{label:label},document.getElementById("bk-status"),"snapshot started ✓")
        .then(function(res){ if(res.ok) setTimeout(loadBackups,1500); }).finally(function(){ take.disabled=false; });
    });
    document.getElementById("bk-sch-save").addEventListener("click", function(){
      var cron=(document.getElementById("bk-sch-cron").value||"").trim();
      var ret=parseInt(document.getElementById("bk-sch-ret").value,10);
      post(API+"/backup/schedule",{cron:cron,retention_days:ret,enabled:true},document.getElementById("bk-sch-status"),"schedule saved ✓")
        .then(function(res){ if(res.ok) renderOverview(res.d.snapshots!=null?res.d:{schedule:res.d}); loadBackups(); });
    });
    document.getElementById("bk-sch-toggle").addEventListener("click", function(){
      var next=this.dataset.next==="true";
      post(API+"/backup/schedule/toggle",{enabled:next},document.getElementById("bk-sch-status"),next?"enabled ✓":"disabled ✓")
        .then(function(){ loadBackups(); });
    });
    document.getElementById("bk-refresh").addEventListener("click", loadBackups);
    loadBackups();
  }

  // ── Deploy tab (console-triggered pull-deploy: running commit vs origin, deploy now) ──
  function deploySectionHTML(){
    return '<section class="admin-section" data-tab="__deploy__" role="tabpanel" id="panel-__deploy__" aria-labelledby="tab-__deploy__" tabindex="0">'
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Running version <span id="dp-state"></span></span>'
      +'<button id="dp-refresh" class="btn" style="padding:5px 11px">Refresh</button></div>'
      +'<div class="def" style="margin-top:8px">branch: <span class="mono" id="dp-branch">—</span></div>'
      +'<div class="def">running: <span class="mono" id="dp-local">—</span> <span id="dp-subject" style="color:var(--ink-2)"></span></div>'
      +'<div class="def">origin tip: <span class="mono" id="dp-remote">—</span></div>'
      +'<div class="def">build stamp: <span class="mono" id="dp-build">—</span> &nbsp; last deploy: <span class="mono" id="dp-last">—</span></div></div>'
      +'<div class="card"><div class="top"><span class="lbl">Deploy now</span></div>'
      +'<div class="desc">Pulls <span class="mono">origin/<span id="dp-branch2">main</span></span> and restarts the agent (a pre-deploy snapshot is taken first). The console disconnects briefly during the restart, then reconnects on the new build.</div>'
      +'<div style="display:flex;gap:9px;align-items:center;flex-wrap:wrap">'
      +'<button id="dp-deploy" class="btn primary">Deploy latest</button>'
      +'<span id="dp-status" role="status" aria-live="polite" style="font-size:13px"></span></div></div></section>';
  }

  function renderDeploy(d){
    if(!d) return;
    var st=document.getElementById("dp-state");
    if(st){
      if(d.deploying) st.innerHTML=badge("deploying…","var(--amber)","var(--amber-wash)");
      else if(!d.remote_reachable) st.innerHTML=badge("origin unreachable","#b91c1c","#fdeaea");
      else if(d.up_to_date) st.innerHTML=badge("up to date","var(--good)","var(--good-wash)");
      else st.innerHTML=badge("update available","var(--amber)","var(--amber-wash)");
    }
    var set=function(id,v){ var el=document.getElementById(id); if(el) el.textContent=v; };
    set("dp-branch", d.branch||"—");
    var b2=document.getElementById("dp-branch2"); if(b2) b2.textContent=d.branch||"main";
    set("dp-local", d.local_short||"—");
    set("dp-subject", d.subject?("· "+d.subject):"");
    set("dp-remote", (d.remote_short||"—")+(d.up_to_date?"  (same)":(d.remote_reachable?"  (newer)":"")));
    set("dp-build", d.build_commit||"—");
    set("dp-last", d.last_deploy||"—");
    var btn=document.getElementById("dp-deploy");
    if(btn){ btn.disabled=!!d.deploying; btn.textContent=d.deploying?"Deploying…":(d.up_to_date?"Redeploy":"Deploy latest"); }
  }

  function loadDeploy(){
    return fetch(API+"/deploy",{cache:"no-store"}).then(function(r){return r.json();})
      .then(function(d){ renderDeploy(d); return d; })
      .catch(function(){ var st=document.getElementById("dp-status"); if(st){ st.textContent="restarting…"; st.style.color="var(--ink-2)"; } return null; });
  }

  var _dpPoll=null;
  function pollDeploy(prevLocal){
    if(_dpPoll) clearInterval(_dpPoll);
    var tries=0;
    _dpPoll=setInterval(function(){
      tries++;
      loadDeploy().then(function(d){
        if(d && !d.deploying){
          var st=document.getElementById("dp-status");
          if(st){
            if(d.local && d.local!==prevLocal){ st.textContent="deployed ✓ now on "+d.local_short; }
            else { st.textContent="deploy finished ✓"; }
            st.style.color="var(--good)";
            setTimeout(function(){ if(st) st.textContent=""; },6000);
          }
          clearInterval(_dpPoll); _dpPoll=null;
        }
      });
      if(tries>60){ clearInterval(_dpPoll); _dpPoll=null; }   // ~3 min safety cap
    },3000);
  }

  function initDeploy(){
    var btn=document.getElementById("dp-deploy"); if(!btn) return;
    var rf=document.getElementById("dp-refresh"); if(rf) rf.addEventListener("click", loadDeploy);
    btn.addEventListener("click", function(){
      if(!window.confirm("Deploy origin/main and restart the agent now? The console will briefly disconnect during the restart.")) return;
      var st=document.getElementById("dp-status");
      loadDeploy().then(function(cur){
        var prev=(cur&&cur.local)||"";
        btn.disabled=true;
        var sb=document.getElementById("dp-state"); if(sb) sb.innerHTML=badge("deploying…","var(--amber)","var(--amber-wash)");
        post(API+"/deploy",{},st,"deploy started — restarting ✓").then(function(res){
          if(res.ok){ pollDeploy(prev); } else { btn.disabled=false; }
        });
      });
    });
    loadDeploy();
  }

  // ── Storage & Durability tab (data stores · sinks · retention · durability) ──
  function storageSectionHTML(){
    return '<section class="admin-section" data-tab="__storage__" role="tabpanel" id="panel-__storage__" aria-labelledby="tab-__storage__" tabindex="0">'
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Durability</span><span id="st-dura-badge"></span></div>'
      +'<div class="desc">Always-preserved streams live on a durable store and in the snapshot set — they survive restarts with ~no loss.</div>'
      +'<div id="st-dura" class="cards" style="margin-top:8px"></div></div>'
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Data stores</span>'
      +'<button id="st-refresh" class="btn" style="padding:5px 11px">Refresh</button></div>'
      +'<div id="st-stores" class="desc" style="margin-top:10px">loading…</div></div>'
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Sinks</span></div>'
      +'<div id="st-sinks" class="desc" style="margin-top:10px"></div></div>'
      +'<div class="card"><div class="top"><span class="lbl">Retention</span></div>'
      +'<div id="st-ret" class="desc" style="margin-top:10px"></div></div></section>';
  }
  function _okBadge(up){ return up?badge("UP","var(--good)","var(--good-wash)"):badge("DOWN","#b91c1c","#fdeaea"); }
  function _tile(label,val){ return '<div class="card" style="min-width:150px"><div style="font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--ink-2)">'+esc(label)+'</div><div style="font-size:17px;font-weight:700;margin-top:4px">'+val+'</div></div>'; }
  function _tbl(headers, rows){
    return '<div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse;font-size:13px">'
      +'<thead><tr style="text-align:left;color:var(--ink-2);font-size:11.5px;text-transform:uppercase;letter-spacing:.04em">'
      + headers.map(function(h){return '<th scope="col" style="padding:0 6px 6px">'+esc(h)+'</th>';}).join("")
      +'</tr></thead><tbody>'+rows+'</tbody></table></div>';
  }
  function renderStorage(d){
    var du=d.durability||{}; var up=String(du.backend_status||"").toUpperCase()==="UP";
    var db=document.getElementById("st-dura-badge"); if(db) db.innerHTML=_okBadge(up);
    var age=du.last_snapshot_age_hours, ageTxt=age==null?"—":(age<1?"<1h ago":Math.round(age)+"h ago");
    document.getElementById("st-dura").innerHTML =
        _tile("Backend",'<span class="mono">'+esc(du.backend||"—")+'</span>')
      + _tile("Store status",_okBadge(up))
      + _tile("Snapshot repo",'<span class="mono">'+esc(du.snapshot_repo||"—")+'</span>')
      + _tile("Last snapshot",esc(ageTxt))
      + _tile("Active sessions",esc(du.sessions_active==null?"—":du.sessions_active));
    document.getElementById("st-stores").innerHTML=_tbl(["Index","Role","Backend","Status","Snapshot"],
      (d.data_stores||[]).map(function(s){
        return '<tr style="border-top:1px solid var(--line)"><td style="padding:8px 6px" class="mono">'+esc(s.name)+'</td>'
          +'<td style="padding:8px 6px">'+esc(s.role)+'</td><td style="padding:8px 6px" class="mono">'+esc(s.backend)+'</td>'
          +'<td style="padding:8px 6px">'+_okBadge(String(s.status||"").toUpperCase()==="UP")+'</td>'
          +'<td style="padding:8px 6px">'+(s.snapshotted?badge("snapshotted","var(--good)","var(--good-wash)"):badge("not in snapshot","var(--amber)","var(--amber-wash)"))+'</td></tr>';
      }).join(""));
    document.getElementById("st-sinks").innerHTML=_tbl(["Stream","Primary sink","Secondary","Writes"],
      (d.sinks||[]).map(function(s){
        return '<tr style="border-top:1px solid var(--line)"><td style="padding:8px 6px"><b>'+esc(s.stream)+'</b></td>'
          +'<td style="padding:8px 6px" class="mono">'+esc(s.primary)+'</td>'
          +'<td style="padding:8px 6px;color:var(--ink-2)" class="mono">'+esc(s.secondary)+'</td>'
          +'<td style="padding:8px 6px">'+esc(s.writes)+'</td></tr>';
      }).join(""));
    document.getElementById("st-ret").innerHTML=_tbl(["Stream","Policy"],
      (d.retention||[]).map(function(s){
        var k=s.kind, col=k==="indefinite"?["var(--good)","var(--good-wash)"]:(k==="ttl"?["var(--amber)","var(--amber-wash)"]:["var(--ink-2)","#f3f4f6"]);
        return '<tr style="border-top:1px solid var(--line)"><td style="padding:8px 6px"><b>'+esc(s.stream)+'</b></td>'
          +'<td style="padding:8px 6px">'+badge(s.policy,col[0],col[1])+'</td></tr>';
      }).join(""));
  }
  function loadStorage(){ var el=document.getElementById("st-stores"); if(el) el.textContent="loading…";
    fetch(API+"/storage",{cache:"no-store"}).then(function(r){return r.json();}).then(renderStorage)
      .catch(function(e){ if(el) el.innerHTML='<span style="color:#b91c1c">Failed: '+esc(e.message)+'</span>'; }); }
  function initStorage(){ var b=document.getElementById("st-refresh"); if(!b) return; b.addEventListener("click",loadStorage); loadStorage(); }

  // ── History tab (durable conversation archive: category filter + drill-down transcript) ──
  var _hiData=[], _hiCat="", _hiQ="";
  var _CATCOL={Baseline:["#6d28d9","#efe9ff"],Access:["#1d4ed8","#e8effd"],"Data call":["#0f766e","#e3f5f2"],Reporting:["#b45309","var(--amber-wash)"],General:["var(--ink-2)","#f3f4f6"]};
  function catBadge(c){ var col=_CATCOL[c]||_CATCOL.General; return badge(c,col[0],col[1]); }
  function historySectionHTML(){
    return '<section class="admin-section" data-tab="__history__" role="tabpanel" id="panel-__history__" aria-labelledby="tab-__history__" tabindex="0">'
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Conversation history</span>'
      +'<button id="hi-refresh" class="btn" style="padding:5px 11px">Refresh</button></div>'
      +'<div class="desc">Durable archive — preserved indefinitely, independent of the live-session TTL.</div>'
      +'<div id="hi-cats" style="margin-top:10px;display:flex;gap:7px;flex-wrap:wrap"></div>'
      +'<input id="hi-search" type="text" placeholder="Filter by text…" aria-label="Filter conversations" style="margin-top:10px;width:100%;max-width:360px;font:inherit;font-size:14px;padding:9px 11px;border:1px solid var(--line);border-radius:9px"></div>'
      +'<div style="display:flex;gap:14px;flex-wrap:wrap;align-items:flex-start">'
      +'<div class="card" style="flex:1;min-width:300px"><div class="top"><span class="lbl">Conversations <span id="hi-count" style="color:var(--ink-2);font-weight:500"></span></span></div>'
      +'<div id="hi-list" style="margin-top:6px">loading…</div></div>'
      +'<div class="card" style="flex:1.25;min-width:320px"><div class="top"><span class="lbl">Transcript</span><span id="hi-meta" style="color:var(--ink-2);font-size:12px"></span></div>'
      +'<div id="hi-detail" class="desc" style="margin-top:10px">Select a conversation to view its transcript.</div></div></div></section>';
  }
  function renderHistory(){
    var cats={}; _hiData.forEach(function(it){ var c=it.category||"General"; cats[c]=(cats[c]||0)+1; });
    var pills='<button class="btn hi-pill'+(_hiCat===""?" primary":"")+'" data-cat="" style="padding:4px 11px;font-size:12.5px">All ('+_hiData.length+')</button>';
    Object.keys(cats).sort().forEach(function(c){ pills+='<button class="btn hi-pill'+(_hiCat===c?" primary":"")+'" data-cat="'+esc(c)+'" style="padding:4px 11px;font-size:12.5px">'+esc(c)+' ('+cats[c]+')</button>'; });
    var pc=document.getElementById("hi-cats"); if(pc){ pc.innerHTML=pills; Array.prototype.forEach.call(pc.querySelectorAll(".hi-pill"),function(b){ b.addEventListener("click",function(){ _hiCat=b.getAttribute("data-cat"); renderHistory(); }); }); }
    var q=_hiQ.toLowerCase();
    var items=_hiData.filter(function(it){
      if(_hiCat && (it.category||"General")!==_hiCat) return false;
      if(q){ var t=((it.last_question||"")+" "+(it.session_id||"")).toLowerCase(); if(t.indexOf(q)<0) return false; }
      return true;
    });
    var cnt=document.getElementById("hi-count"); if(cnt) cnt.textContent="· "+items.length;
    var el=document.getElementById("hi-list"); if(!el) return;
    if(!items.length){ el.innerHTML='<span style="color:var(--ink-2)">No conversations.</span>'; return; }
    el.innerHTML=items.map(function(it){
      var title=it.last_question||"(no question)"; if(title.length>72) title=title.slice(0,72)+"…";
      var when=String(it.updated_at||"").replace("T"," ").slice(0,16);
      return '<button class="hi-row" data-key="'+esc(it.key)+'" style="display:block;width:100%;text-align:left;border:0;border-top:1px solid var(--line);background:none;cursor:pointer;padding:9px 6px;font:inherit">'
        +'<div style="display:flex;gap:8px;align-items:center;justify-content:space-between">'
        +'<span style="font-weight:600;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(title)+'</span>'+catBadge(it.category||"General")+'</div>'
        +'<div class="def" style="margin-top:3px;font-size:11.5px">'+(it.archived?badge("archived","var(--ink-2)","#f3f4f6"):badge("live","var(--good)","var(--good-wash)"))+' &nbsp;'+esc(it.message_count||0)+' turns &nbsp; <span class="mono">'+esc(when)+'</span></div></button>';
    }).join("");
    Array.prototype.forEach.call(el.querySelectorAll(".hi-row"),function(b){ b.addEventListener("click",function(){ Array.prototype.forEach.call(el.querySelectorAll(".hi-row"),function(x){x.style.background=x===b?"var(--good-wash)":"none";}); loadHistoryDetail(b.getAttribute("data-key")); }); });
  }
  function loadHistoryDetail(key){
    var el=document.getElementById("hi-detail"); if(!el) return; el.textContent="loading…";
    fetch(API+"/history/detail?key="+encodeURIComponent(key),{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){
      var meta=document.getElementById("hi-meta"); var msgs=d.messages||[];
      if(meta) meta.textContent=(d.session_id||"")+" · "+msgs.length+" messages";
      if(!msgs.length){ el.innerHTML="Empty."; return; }
      el.innerHTML=msgs.map(function(m){
        var role=m.role||""; if(role==="tool") return "";
        var isU=role==="user", who=isU?"You":(role==="assistant"?"Agent":esc(role));
        return '<div style="margin:0 0 11px"><div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:'+(isU?"#6d28d9":"var(--ink-2)")+'">'+who+'</div>'
          +'<div style="margin-top:2px;white-space:pre-wrap;word-break:break-word">'+mdI(m.content||"")+'</div></div>';
      }).join("");
    }).catch(function(e){ el.innerHTML='<span style="color:#b91c1c">Failed: '+esc(e.message)+'</span>'; });
  }
  function loadHistory(){ var el=document.getElementById("hi-list"); if(el) el.textContent="loading…";
    fetch(API+"/history",{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){ _hiData=(d&&d.conversations)||[]; renderHistory(); })
      .catch(function(e){ if(el) el.innerHTML='<span style="color:#b91c1c">Failed: '+esc(e.message)+'</span>'; }); }
  function initHistory(){ var b=document.getElementById("hi-refresh"); if(!b) return; b.addEventListener("click",loadHistory);
    var s=document.getElementById("hi-search"); if(s) s.addEventListener("input",function(){ _hiQ=s.value||""; renderHistory(); });
    loadHistory(); }

  function ms(v){ if(v==null) return "—"; return v>=1000?(v/1000).toFixed(2)+"s":Math.round(v)+"ms"; }
  function num(v){ return v==null?"—":Number(v).toLocaleString("en-US"); }
  function tile(label, val, foot){
    return '<div class="card"><div class="def" style="margin:0">'+esc(label)+'</div>'
      +'<div class="big" style="margin-top:4px">'+esc(val)+'</div>'
      +(foot?'<div class="def">'+esc(foot)+'</div>':'')+'</div>';
  }

  // ── Metrics tab (live system dashboard: inference device, CPU/GPU/mem, charts, ticker) ──
  function gaugeCard(label,id,keyRight){
    return '<div class="card"><div class="top"><span class="lbl">'+label+'</span><span class="big" id="'+id+'-val">—</span></div>'
      +'<div class="gauge"><div class="bar"><div class="fill" id="'+id+'-fill"></div></div></div>'
      +'<div class="def" id="'+id+'-sub" style="margin-top:8px">—</div></div>';
  }
  function chartCard(label,id,unit){
    return '<div class="card"><div class="top"><span class="lbl">'+label+'</span><span class="big" style="font-size:18px" id="'+id+'-cur">—</span></div>'
      +'<canvas class="chart" id="'+id+'"></canvas></div>';
  }
  function metricsSectionHTML(){
    return '<section class="admin-section" data-tab="__metrics__" role="tabpanel" id="panel-__metrics__" aria-labelledby="tab-__metrics__" tabindex="0">'
      +'<div class="ticker-wrap" aria-hidden="true"><div id="mx-ticker" class="ticker-track">loading…</div></div>'
      +'<div class="admin-header" style="margin-bottom:10px"><span class="lbl" id="mx-device">Checking inference device…</span>'
      +'<span class="btns"><label class="switch" style="gap:6px"><input type="checkbox" id="mx-auto" checked aria-label="Auto-refresh metrics">'
      +'<span class="track" aria-hidden="true"><span class="knob"></span></span><span class="state" style="font-size:12px">live</span></label>'
      +'<button id="mx-refresh" class="btn" style="padding:5px 11px">Refresh</button></span></div>'
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Performance health</span><span id="mx-verdict" class="badge-dev">assessing…</span></div>'
      +'<div id="mx-kpis" class="cards" style="margin-top:12px"></div></div>'
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Harness vs inference</span><span id="mx-hvi-badge" class="badge-dev">—</span></div>'
      +'<div id="mx-hvi" class="cards" style="margin-top:12px"></div></div>'
      +'<div class="cards" style="margin-bottom:14px">'+gaugeCard("CPU","mx-cpu")+gaugeCard("Memory","mx-mem")
      +'<div class="card"><div class="top"><span class="lbl">GPU <span class="key mono" id="mx-gpu-name"></span></span><span class="big" id="mx-gpu-val">—</span></div>'
      +'<div class="gauge"><div class="bar"><div class="fill" id="mx-gpu-fill"></div></div></div>'
      +'<div class="def" id="mx-gpu-sub" style="margin-top:8px">—</div></div></div>'
      +'<div class="cards" style="margin-bottom:14px">'+chartCard("CPU load %","mx-c-cpu")+chartCard("GPU utilisation %","mx-c-gpu")+chartCard("Tokens / sec","mx-c-tok")+'</div>'
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Runtime</span></div>'
      +'<div id="mx-runtime" class="def" role="status" aria-live="polite" style="margin-top:8px">loading…</div></div>'
      +'<div id="mx-cards" class="cards"></div></section>';
  }

  // Rolling time-series + last token counter for the derived tokens/sec.
  var mxSeries={cpu:[],gpu:[],tok:[]}, mxLast={tok:null,ts:null}, mxTimer=null;
  function pushSeries(a,v){ a.push(v); if(a.length>60) a.shift(); }

  function drawChart(id, data, opts){
    var cv=document.getElementById(id); if(!cv) return; opts=opts||{};
    var dpr=Math.min(2,window.devicePixelRatio||1), w=cv.clientWidth||300, h=cv.clientHeight||84;
    cv.width=w*dpr; cv.height=h*dpr; var g=cv.getContext("2d"); g.setTransform(dpr,0,0,dpr,0,0); g.clearRect(0,0,w,h);
    var pad=4, n=data.length, col=opts.color||"#7c3aed";
    var max=opts.max!=null?opts.max:Math.max.apply(null,data.concat([1])); if(max<=0)max=1;
    g.strokeStyle="rgba(17,24,39,.06)"; g.lineWidth=1;
    g.beginPath(); g.moveTo(pad,pad+(h-2*pad)*0.5); g.lineTo(w-pad,pad+(h-2*pad)*0.5); g.stroke();
    if(n<2) return;
    var X=function(i){return pad+(w-2*pad)*(i/(n-1));}, Y=function(v){return pad+(h-2*pad)*(1-Math.max(0,Math.min(max,v))/max);};
    g.beginPath(); g.moveTo(X(0),h-pad); for(var i=0;i<n;i++) g.lineTo(X(i),Y(data[i])); g.lineTo(X(n-1),h-pad); g.closePath();
    var grad=g.createLinearGradient(0,pad,0,h); grad.addColorStop(0,col+"33"); grad.addColorStop(1,col+"05"); g.fillStyle=grad; g.fill();
    g.beginPath(); for(i=0;i<n;i++){ i?g.lineTo(X(i),Y(data[i])):g.moveTo(X(i),Y(data[i])); } g.strokeStyle=col; g.lineWidth=1.8; g.stroke();
    g.beginPath(); g.arc(X(n-1),Y(data[n-1]),2.6,0,7); g.fillStyle=col; g.fill();
  }
  function setGauge(id, pct, big, sub){
    var f=document.getElementById(id+"-fill"); if(!f) return;
    var p=Math.max(0,Math.min(100,pct||0));
    f.style.width=p+"%"; f.className="fill"+(p>=90?" crit":p>=70?" warn":"");
    var v=document.getElementById(id+"-val"); if(v) v.textContent=big;
    var s=document.getElementById(id+"-sub"); if(s) s.textContent=sub;
  }
  function tkItem(k,v){ return '<span class="tk">'+esc(k)+' <b>'+esc(v)+'</b></span>'; }
  function buildTicker(sys, info){
    var c=sys.cpu||{}, m=sys.mem||{}, gp=(sys.gpu||[])[0]||{}, inf=sys.inference||{};
    var r=info.runtime||{}, met=info.metrics||{}, llm=met.llm||{}, turn=met.turn||{};
    var dev=(inf.models||[]).length? (inf.models[0].device+" "+(inf.models[0].gpu_percent)+"%") : "—";
    var items=[["Inference",dev],["CPU",(c.percent!=null?c.percent+"%":"—")],["Load",(c.load&&c.load[0]!=null?c.load[0].toFixed(2):"—")],
      ["Mem",(m.percent!=null?m.percent+"%":"—")],["GPU",(gp.util!=null?gp.util+"%":"—")],["GPU °C",(gp.temp!=null?Math.round(gp.temp)+"°":"—")],
      ["GPU W",(gp.power!=null?gp.power.toFixed(1):"—")],["Model",(r.llm||{}).model||"?"],["Turns",num(turn.count)],
      ["LLM avg",ms(llm.avg_ms)],["Tokens",num((((llm.tokens||{}).input)||0)+(((llm.tokens||{}).output)||0))],["Sessions",num(r.sessions)]];
    var chunk=items.map(function(kv){return tkItem(kv[0],kv[1]);}).join(""); return chunk+chunk;
  }
  function renderDevice(inf){
    var el=document.getElementById("mx-device"); if(!el) return;
    var mods=(inf&&inf.models)||[];
    if(!inf||!inf.available||!mods.length){ el.innerHTML='<span class="badge-dev cpu">No model loaded</span>'; return; }
    el.innerHTML = mods.map(function(mo){
      var cls=mo.device==="GPU"?"gpu":(mo.device==="CPU"?"cpu":"split");
      var icon=mo.device==="GPU"?"⚡":(mo.device==="CPU"?"⚠":"◑");
      return '<span class="badge-dev '+cls+'" style="margin-right:8px">'+icon+' '+esc(mo.name)+' — '+esc(mo.device)+' '+mo.gpu_percent+'%</span>';
    }).join("");
  }
  function renderMetrics(info, sys){
    info=info||{}; sys=sys||{};
    var r=info.runtime||{}, m=info.metrics||{}, llm=m.llm||{}, turn=m.turn||{}, tools=m.tools||{}, mcp=m.mcp||{}, http=m.http||{};
    // device badge + ticker
    renderDevice(sys.inference);
    var tk=document.getElementById("mx-ticker"); if(tk) tk.innerHTML=buildTicker(sys, info);
    // gauges
    var c=sys.cpu||{}, mem=sys.mem||{}, gp=(sys.gpu||[])[0]||{};
    setGauge("mx-cpu", c.percent, (c.percent!=null?c.percent+"%":"—"), (c.cores||"?")+" cores · load "+((c.load&&c.load.length)?c.load.map(function(x){return x.toFixed(2);}).join(" "):"—"));
    setGauge("mx-mem", mem.percent, (mem.percent!=null?mem.percent+"%":"—"), num(mem.used_mb)+" / "+num(mem.total_mb)+" MB"+(mem.swap_total_mb?(" · swap "+num(mem.swap_used_mb)+"/"+num(mem.swap_total_mb)):""));
    var gname=document.getElementById("mx-gpu-name"); if(gname) gname.textContent=gp.name||"—";
    // GB10 unified memory → nvidia-smi mem is N/A; show system RAM as the GPU's (unified) memory.
    var gmem = gp.mem_total_mb ? (num(gp.mem_used_mb)+" / "+num(gp.mem_total_mb)+" MB") : (num(mem.used_mb)+" / "+num(mem.total_mb)+" MB (unified)");
    setGauge("mx-gpu", gp.util, (gp.util!=null?gp.util+"%":"—"), (gp.temp!=null?Math.round(gp.temp)+"°C":"—")+" · "+(gp.power!=null?gp.power.toFixed(1)+"W":"—")+" · "+gmem);
    // charts
    pushSeries(mxSeries.cpu, c.percent||0); pushSeries(mxSeries.gpu, gp.util||0);
    var tok=(((llm.tokens||{}).input)||0)+(((llm.tokens||{}).output)||0), now=sys.ts||Date.now();
    if(mxLast.tok!=null && now>mxLast.ts){ var tps=(tok-mxLast.tok)/((now-mxLast.ts)/1000); pushSeries(mxSeries.tok, tps>0?tps:0); }
    mxLast.tok=tok; mxLast.ts=now;
    drawChart("mx-c-cpu", mxSeries.cpu, {max:100,color:"#7c3aed"}); drawChart("mx-c-gpu", mxSeries.gpu, {max:100,color:"#16a34a"}); drawChart("mx-c-tok", mxSeries.tok, {color:"#2563eb"});
    var cc=document.getElementById("mx-c-cpu-cur"); if(cc) cc.textContent=(c.percent!=null?c.percent+"%":"—");
    var gc=document.getElementById("mx-c-gpu-cur"); if(gc) gc.textContent=(gp.util!=null?gp.util+"%":"—");
    var tc=document.getElementById("mx-c-tok-cur"); if(tc){ var last=mxSeries.tok[mxSeries.tok.length-1]; tc.textContent=(last!=null?last.toFixed(1):"—"); }
    // runtime line + tiles
    var up=r.uptime_seconds||0, uph=up>=3600?(up/3600).toFixed(1)+"h":Math.round(up/60)+"m";
    var rt=document.getElementById("mx-runtime"); if(rt) rt.innerHTML=
      "model <b class=mono>"+esc((r.llm||{}).model||"?")+"</b> · tools <b>"+num(r.tools_loaded)+"</b> · sessions <b>"+num(r.sessions)+"</b> · uptime <b>"+esc(uph)+"</b> · store <b>"+esc(r.store_backend||"?")+"</b>";
    var mc=document.getElementById("mx-cards"); if(mc) mc.innerHTML=
      tile("Turns", num(turn.count), "avg "+ms(turn.avg_ms)+(turn.avg_tools!=null?" · "+Number(turn.avg_tools).toFixed(1)+" tools/turn":""))
     +tile("LLM calls", num(llm.calls), "avg "+ms(llm.avg_ms)+" / call")
     +tile("LLM tokens", num(tok), num((llm.tokens||{}).input)+" in · "+num((llm.tokens||{}).output)+" out")
     +tile("Tool execs", num(tools.executions), "avg "+ms(tools.avg_ms))
     +tile("MCP requests", num(mcp.requests), "avg "+ms(mcp.avg_ms))
     +tile("HTTP requests", num(http.requests), "avg "+ms(http.avg_ms));
  }
  // Performance assessment — grade recent turns against thresholds tuned for a 14B model
  // on the GB10 (num_ctx 8192). 'lower is better' unless better==='hi'.
  function grade(v, good, warn, better){
    if(v==null) return "warn";
    if(better==="hi") return v>=good?"good":(v>=warn?"warn":"bad");
    return v<=good?"good":(v<=warn?"warn":"bad");
  }
  function assessPerf(turns, sys){
    turns=turns||[];
    var done=turns.filter(function(t){return t.total_ms!=null;}), n=done.length;
    function sum(f){ return done.reduce(function(a,t){return a+(f(t)||0);},0); }
    var outTok=sum(function(t){return t.tokens_out;}), llms=sum(function(t){return t.llm_ms;}),
        tot=sum(function(t){return t.total_ms;}), inTok=sum(function(t){return t.tokens_in;}),
        toolms=sum(function(t){return t.tools_ms;});
    var errN=turns.filter(function(t){return t.errors&&t.errors.length;}).length;
    var dev=(sys.inference&&sys.inference.models&&sys.inference.models[0])||null;
    var k=[];
    if(dev && dev.device!=="GPU") k.push(["Inference", dev.device+" "+dev.gpu_percent+"%", dev.device==="CPU"?"bad":"warn", "model not fully on GPU"]);
    // Total-token throughput (prompt+gen ÷ LLM time) is the clearest health signal: a healthy
    // GPU runs in the hundreds of tok/s; a CPU fallback / degraded box collapses to tens.
    var tps=llms>0?(inTok+outTok)/(llms/1000):null;
    k.push(["Token throughput", tps!=null?Math.round(tps)+" tok/s":"—", grade(tps,80,30,"hi"), "prompt+gen ÷ LLM time"]);
    var avgTot=n?tot/n:null;   k.push(["Avg turn latency", avgTot!=null?ms(avgTot):"—", grade(avgTot,6000,15000), n+" turns"]);
    var avgLlm=n?llms/n:null;  k.push(["LLM latency", avgLlm!=null?ms(avgLlm):"—", grade(avgLlm,5000,12000), "per turn"]);
    var avgIn=n?inTok/n:null, load=avgIn!=null?100*avgIn/8192:null;
    k.push(["Prompt load", load!=null?Math.round(load)+"%":"—", grade(load,50,85), "avg "+num(Math.round(avgIn||0))+" / 8192 ctx"]);
    var toolPct=tot>0?100*toolms/tot:null; k.push(["Tool overhead", toolPct!=null?Math.round(toolPct)+"%":"—", grade(toolPct,40,70), "tools ÷ total"]);
    var errPct=turns.length?100*errN/turns.length:0; k.push(["Error rate", Math.round(errPct)+"%", grade(errPct,0.5,10), errN+" / "+turns.length+" turns"]);
    var st=k.map(function(x){return x[2];});
    var verdict = st.indexOf("bad")>=0 ? ["Needs attention","bad"] : (st.indexOf("warn")>=0 ? ["Degraded","warn"] : ["Optimal","ok"]);
    return {kpis:k, verdict:verdict, n:n};
  }
  function renderPerf(turns, sys){
    var a=assessPerf(turns, sys||{});
    var vb=document.getElementById("mx-verdict");
    if(vb){ vb.className="badge-dev "+a.verdict[1]; vb.textContent=(a.verdict[1]==="ok"?"✓ ":a.verdict[1]==="warn"?"◑ ":"⚠ ")+a.verdict[0]+(a.n?" · "+a.n+" turns":" · no data yet"); }
    var el=document.getElementById("mx-kpis"); if(!el) return;
    el.innerHTML=a.kpis.map(function(x){
      return '<div class="card"><div class="def" style="margin:0">'+esc(x[0])+' <span class="dot dot-'+x[2]+'"></span></div>'
        +'<div class="big" style="font-size:20px;margin-top:2px">'+esc(x[1])+'</div><div class="def">'+esc(x[3])+'</div></div>';
    }).join("");
  }
  function renderHvi(h){
    h=h||{};
    var by=h.by_source||{}, perf=h.inference_perf||{}, shp=h.shaping||{};
    var badge=document.getElementById("mx-hvi-badge");
    if(badge){ var pct=h.harness_pct||0; badge.className="badge-dev "+(pct>=50?"ok":pct>=25?"warn":"cpu");
      badge.textContent=(h.total?pct+"% answered without the GPU":"no turns yet"); }
    var el=document.getElementById("mx-hvi"); if(!el) return;
    var srcList=Object.keys(by).sort(function(a,b){return by[b]-by[a];})
      .map(function(k){return k+" "+by[k];}).join(" · ")||"—";
    el.innerHTML=
       tile("Harness", num(h.harness), (h.total?Math.round(100*h.harness/h.total):0)+"% · deterministic, no GPU")
      +tile("Inference", num(h.inference), (perf.avg_tokens_per_sec||0)+" tok/s · "+ms(perf.avg_llm_ms)+" avg")
      +tile("By source", srcList, "how turns were answered")
      +tile("Shaping", (shp.grounded_pct||0)+"% grounded", (shp.skill_pinned_pct||0)+"% skill-pinned");
  }
  function loadMetrics(){
    return Promise.all([
      fetch(ROOT+"/actuator/info",{cache:"no-store"}).then(function(r){return r.json();}).catch(function(){return {};}),
      fetch(API+"/system",{cache:"no-store"}).then(function(r){return r.json();}).catch(function(){return {};}),
      fetch(API+"/turns?limit=40",{cache:"no-store"}).then(function(r){return r.json();}).catch(function(){return {turns:[]};}),
      fetch(API+"/inference?limit=200",{cache:"no-store"}).then(function(r){return r.json();}).catch(function(){return {};})
    ]).then(function(res){ renderMetrics(res[0], res[1]); renderPerf((res[2]||{}).turns||[], res[1]); renderHvi(res[3]); })
      .catch(function(e){ var rt=document.getElementById("mx-runtime"); if(rt) rt.innerHTML='<span style="color:#b91c1c">Failed: '+esc(e.message)+'</span>'; });
  }
  function metricsActive(){ var s=document.querySelector('[data-tab="__metrics__"]'); return s&&s.classList.contains("active"); }
  function initMetrics(){
    var b=document.getElementById("mx-refresh"); if(!b) return;
    b.addEventListener("click",loadMetrics);
    if(mxTimer){clearInterval(mxTimer);}
    mxTimer=setInterval(function(){ var a=document.getElementById("mx-auto"); if(a&&a.checked&&metricsActive()) loadMetrics(); }, 2500);
    loadMetrics();
  }

  // ── Activity tab (live chat turns: prompt, answer, metrics, errors) ──
  // Source lanes a turn can be answered by (matches turn.answered_by). "Model" == inference.
  var AC_SRC = [ {k:"",label:"All"}, {k:"flow",label:"Flow"}, {k:"ecosystem",label:"Ecosystem"}, {k:"inference",label:"Model"} ];
  function activitySectionHTML(){
    var seg=AC_SRC.map(function(s,i){
      return '<button class="seg-btn'+(i===0?' active':'')+'" data-src="'+s.k+'" role="tab" aria-selected="'+(i===0)+'">'
        +esc(s.label)+' <span class="seg-n" data-srcn="'+s.k+'"></span></button>';
    }).join("");
    return '<section class="admin-section" data-tab="__activity__" role="tabpanel" id="panel-__activity__" aria-labelledby="tab-__activity__" tabindex="0">'
      +'<div class="card ac-card">'
      +'<div class="ac-head"><span class="lbl">Live activity <span id="ac-count" class="key"></span></span>'
      +'<span class="btns"><label class="switch" style="gap:6px"><input type="checkbox" id="ac-auto" checked aria-label="Auto-refresh activity">'
      +'<span class="track" aria-hidden="true"><span class="knob"></span></span><span class="state" style="font-size:12px">live</span></label>'
      +'<button id="ac-refresh" class="btn" style="padding:7px 13px">Refresh</button></span></div>'
      +'<div class="ac-filters">'
      +'<div class="ac-search"><svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><circle cx="7" cy="7" r="5" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M11 11l3.5 3.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>'
      +'<input type="text" id="ac-q" placeholder="Search prompts, answers, users, tools…" aria-label="Search activity" autocomplete="off">'
      +'<button id="ac-q-clear" class="ac-q-clear" aria-label="Clear search" hidden>&times;</button></div>'
      +'<div class="seg" id="ac-src" role="tablist" aria-label="Filter by source">'+seg+'</div>'
      +'<label class="chip-toggle"><input type="checkbox" id="ac-erronly" aria-label="Errors only"><span>Errors only</span></label>'
      +'</div>'
      +'<div id="ac-empty-note" class="ac-empty" hidden></div>'
      +'<div id="ac-list">loading…</div></div></section>';
  }
  function srcBadge(t){
    var s=t.answered_by||''; if(!s) return '';
    var harness=(s!=='inference'), col=harness?'#16a34a':'#7c3aed';
    var extra=(!harness && t.tok_per_s)?(' · '+Number(t.tok_per_s).toFixed(0)+' tok/s'):'';
    var label=(harness?'⚙ '+s:'⚡ inference')+extra;
    return '<span class="pill" style="background:'+col+'1a;color:'+col+';border-color:'+col+'55;margin-right:6px">'+esc(label)+'</span>';
  }
  // Turn completion status → plain language + a status colour. "stop" is the normal
  // finish; others come from cancellation, errors, or the raw LLM finish_reason.
  var OUTCOME={ stop:["Completed","ok"], complete:["Completed","ok"], cancelled:["Cancelled","warn"],
    canceled:["Cancelled","warn"], error:["Error","err"], length:["Truncated (token cap)","warn"],
    tool_calls:["Tool call","ok"], content_filter:["Filtered","warn"] };
  function outcomeChip(o){
    if(!o) return "";
    var m=OUTCOME[String(o).toLowerCase()]||[String(o),"neutral"];
    return '<span class="stat stat-'+m[1]+'"><span class="stat-dot"></span>'+esc(m[0])+'</span>';
  }
  function turnRow(t){
    var err=(t.errors&&t.errors.length)?t.errors:[];
    var toks=(t.tokens_in!=null||t.tokens_out!=null)?(num(t.tokens_in)+"→"+num(t.tokens_out)+" tok"):"";
    var tools=(t.tools&&t.tools.length)?t.tools.map(function(x){return '<span class="pill">'+esc(x)+'</span>';}).join(" "):'<span class="def">no tools</span>';
    var who=(t.user_name||t.user_id)?("👤 "+esc(cc(t.user_name||t.user_id))+(t.client_ip?(" @"+esc(cc(t.client_ip))):"")):"";
    var app=cc(t.app), role=cc(t.role);
    var ctx=(app?("📱 "+esc(app)):"")+(role?((app?" · ":"")+"🎭 "+esc(role)):"");
    var meta=[t.ts?'<span class="mono">'+esc(cc(t.ts))+'</span>':'', who, ctx,
      t.total_ms!=null?'<span class="mono">'+ms(t.total_ms)+'</span> total':'',
      t.llm_ms!=null?"llm "+ms(t.llm_ms):'', t.tools_ms!=null?"tools "+ms(t.tools_ms):'',
      toks].filter(Boolean).join('<span class="meta-sep">·</span>');
    return '<div class="turn'+(err.length?' err':'')+'" data-rid="'+esc(t.request_id||"")+'" style="cursor:pointer" title="Click to visualize this request’s trace">'
      +'<div class="q">'+srcBadge(t)+(t.question?mdI(t.question):'<span class="def">(no prompt captured)</span>')
      +'<span class="pill trace-pill">⧉ trace</span></div>'
      +(t.answer?'<div class="a">↳ '+mdI(t.answer)+(t.blocks?' <span class="pill">'+t.blocks+' card'+(t.blocks>1?'s':'')+'</span>':'')+'</div>':'')
      +err.map(function(e){return '<div class="errline">⚠ '+esc(e)+'</div>';}).join('')
      +(tools!=='<span class="def">no tools</span>'?'<div class="meta tools-row">'+tools+'</div>':'')
      +'<div class="meta meta-foot">'+outcomeChip(t.outcome)+'<span class="meta-info">'+meta+'</span></div></div>';
  }
  var _acTurns=[], _acSrc="";
  function _turnText(t){
    return [t.question,t.answer,t.user_name,t.user_id,t.app,t.role,t.skill,t.outcome,
      (t.tools||[]).join(" "),(t.errors||[]).join(" ")].map(function(x){return cc(x);}).join(" ").toLowerCase();
  }
  function renderTurns(){
    var el=document.getElementById("ac-list"); if(!el) return;
    var errOnly=(document.getElementById("ac-erronly")||{}).checked;
    var q=((document.getElementById("ac-q")||{}).value||"").trim().toLowerCase();
    // Live per-lane counts (computed over the error-filtered set so they reflect what's shown).
    var base=_acTurns.filter(function(t){ return errOnly ? (t.errors&&t.errors.length) : true; });
    AC_SRC.forEach(function(s){ var n=s.k?base.filter(function(t){return (t.answered_by||"")===s.k;}).length:base.length;
      var b=document.querySelector('[data-srcn="'+s.k+'"]'); if(b) b.textContent=n; });
    var rows=base.filter(function(t){
      if(_acSrc && (t.answered_by||"")!==_acSrc) return false;
      if(q && _turnText(t).indexOf(q)<0) return false;
      return true;
    });
    var cnt=document.getElementById("ac-count"); if(cnt) cnt.textContent="("+rows.length+")";
    var note=document.getElementById("ac-empty-note");
    if(!_acTurns.length){ el.innerHTML='<div class="ac-empty">No chat turns captured yet.</div>'; if(note) note.hidden=true; return; }
    if(!rows.length){
      el.innerHTML='';
      if(note){ note.hidden=false; note.innerHTML='No turns match these filters. <button id="ac-clear-all" class="linklike">Clear filters</button>'; }
      return;
    }
    if(note) note.hidden=true;
    el.innerHTML=rows.map(turnRow).join("");
  }
  function loadTurns(){
    var el=document.getElementById("ac-list"); if(!el) return;
    fetch(API+"/turns?limit=60",{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){
      _acTurns=d.turns||[]; renderTurns();
    }).catch(function(e){ el.innerHTML='<span style="color:#b91c1c">Failed: '+esc(e.message)+'</span>'; });
  }
  var _acTimer=null;
  function activityActive(){ var s=document.querySelector('[data-tab="__activity__"]'); return s&&s.classList.contains("active"); }
  function _acResetFilters(){
    _acSrc=""; var q=document.getElementById("ac-q"); if(q) q.value="";
    var e=document.getElementById("ac-erronly"); if(e) e.checked=false;
    var qc=document.getElementById("ac-q-clear"); if(qc) qc.hidden=true;
    document.querySelectorAll("#ac-src .seg-btn").forEach(function(x){ var on=!x.getAttribute("data-src");
      x.classList.toggle("active",on); x.setAttribute("aria-selected",on); });
    renderTurns();
  }
  function initActivity(){
    var b=document.getElementById("ac-refresh"); if(!b) return;
    b.addEventListener("click",loadTurns);
    document.getElementById("ac-erronly").addEventListener("change",renderTurns);
    // Search — filter in place, no refetch.
    var q=document.getElementById("ac-q"), qc=document.getElementById("ac-q-clear");
    if(q) q.addEventListener("input",function(){ if(qc) qc.hidden=!q.value; renderTurns(); });
    if(qc) qc.addEventListener("click",function(){ q.value=""; qc.hidden=true; renderTurns(); q.focus(); });
    // Source lanes — segmented control.
    var seg=document.getElementById("ac-src");
    if(seg) seg.addEventListener("click",function(e){ var btn=e.target.closest?e.target.closest(".seg-btn"):null; if(!btn) return;
      _acSrc=btn.getAttribute("data-src")||"";
      seg.querySelectorAll(".seg-btn").forEach(function(x){ var on=(x===btn); x.classList.toggle("active",on); x.setAttribute("aria-selected",on); });
      renderTurns();
    });
    if(_acTimer){clearInterval(_acTimer);}
    _acTimer=setInterval(function(){ var a=document.getElementById("ac-auto"); if(a&&a.checked&&activityActive()) loadTurns(); }, 3000);
    // Click a turn → open its live/replay workflow visualization (ignore clicks on the clear-filters link).
    var list=document.getElementById("ac-list");
    if(list) list.addEventListener("click", function(e){
      var row=e.target.closest ? e.target.closest(".turn") : null;
      if(row && row.getAttribute("data-rid")) openWorkflow(row.getAttribute("data-rid"));
    });
    var note=document.getElementById("ac-empty-note");
    if(note) note.addEventListener("click",function(e){ if(e.target&&e.target.id==="ac-clear-all") _acResetFilters(); });
    loadTurns();
  }

  // ── Request workflow visualization (live + replay) ──────────────────────────
  var _wfTimer=null, _wfRid=null;
  var WF_STYLE={
    prompt:["#475569","▶"], route:["#16a34a","⑃"], retrieval:["#2563eb","⌕"],
    llm:["#7c3aed","✦"], tool:["#d97706","⚙"], answer:["#0f766e","✓"]
  };
  function wfColor(s){ if(s.kind==="route"&&s.answered_by==="inference") return "#7c3aed"; return (WF_STYLE[s.kind]||["#64748b","•"])[0]; }
  function wfIcon(s){ return (WF_STYLE[s.kind]||["#64748b","•"])[1]; }
  function ensureWfModal(){
    var m=document.getElementById("wf-modal"); if(m) return m;
    m=document.createElement("div"); m.id="wf-modal";
    m.style.cssText="position:fixed;inset:0;background:rgba(15,23,42,.55);z-index:9999;display:none;align-items:flex-start;justify-content:center;padding:5vh 16px;overflow:auto";
    m.innerHTML='<div style="background:var(--bg,#fff);max-width:760px;width:100%;border-radius:14px;box-shadow:0 20px 60px rgba(0,0,0,.3);padding:18px 20px">'
      +'<div style="display:flex;justify-content:space-between;align-items:center;gap:12px">'
      +'<div style="font-weight:600;font-size:15px" id="wf-title">Request trace</div>'
      +'<div><span id="wf-live" class="badge-dev" style="margin-right:8px"></span>'
      +'<button id="wf-close" class="btn" style="padding:4px 10px">Close</button></div></div>'
      +'<div id="wf-head" class="def" style="margin:8px 0 4px"></div>'
      +'<div id="wf-body" style="margin-top:10px"></div></div>';
    document.body.appendChild(m);
    m.addEventListener("click", function(e){ if(e.target===m) closeWorkflow(); });
    m.querySelector("#wf-close").addEventListener("click", closeWorkflow);
    return m;
  }
  function closeWorkflow(){ if(_wfTimer){clearInterval(_wfTimer);_wfTimer=null;} var m=document.getElementById("wf-modal"); if(m) m.style.display="none"; _wfRid=null; }
  function openWorkflow(rid){
    _wfRid=rid; var m=ensureWfModal(); m.style.display="flex";
    document.getElementById("wf-body").innerHTML='<div class="def">loading…</div>';
    fetchWorkflow();
    if(_wfTimer) clearInterval(_wfTimer);
    _wfTimer=setInterval(function(){ if(_wfRid) fetchWorkflow(); }, 1200);  // live poll until done
  }
  function fetchWorkflow(){
    var rid=_wfRid; if(!rid) return;
    fetch(API+"/turn/"+encodeURIComponent(rid),{cache:"no-store"}).then(function(r){return r.json();})
      .then(function(d){ if(rid===_wfRid) renderWorkflow(d); if(d && d.done && _wfTimer){clearInterval(_wfTimer);_wfTimer=null;} })
      .catch(function(e){ var b=document.getElementById("wf-body"); if(b) b.innerHTML='<span style="color:#b91c1c">Failed: '+esc(e.message)+'</span>'; });
  }
  function renderWorkflow(d){
    d=d||{}; var steps=d.steps||[];
    var live=document.getElementById("wf-live");
    if(live){ live.className="badge-dev "+(d.done?"ok":"warn"); live.textContent=d.done?"● replay":"● live"; }
    var ab=d.answered_by||"?", harness=(ab!=="inference");
    document.getElementById("wf-title").textContent=(harness?"⚙ harness":"⚡ inference")+" · "+ab;
    var head=[]; if(d.total_ms!=null) head.push("total "+ms(d.total_ms));
    if(d.llm_ms!=null&&d.llm_ms>0) head.push("llm "+ms(d.llm_ms));
    if(d.tools_ms!=null&&d.tools_ms>0) head.push("tools "+ms(d.tools_ms));
    if(d.tok_per_s) head.push(Number(d.tok_per_s).toFixed(0)+" tok/s");
    if(d.tokens_in!=null) head.push(num(d.tokens_in)+"→"+num(d.tokens_out)+" tok");
    if(d.grounded) head.push("grounded"); if(d.skill) head.push("skill:"+esc(d.skill));
    document.getElementById("wf-head").innerHTML='<b style="color:var(--fg,#111)">'+esc(d.question||"(no prompt)")+'</b><br>'+head.join(' <span style="opacity:.4">·</span> ');
    var maxms=Math.max.apply(null,steps.map(function(s){return s.ms||0;}).concat([1]));
    var body=steps.map(function(s,i){
      var col=wfColor(s), w=s.ms?Math.max(3,Math.round(100*s.ms/maxms)):0;
      var bar=s.ms!=null?'<div style="height:5px;border-radius:3px;background:'+col+';width:'+w+'%;margin-top:5px"></div>':'';
      var right=s.ms!=null?('<span class="mono" style="color:'+col+'">'+ms(s.ms)+'</span>'):'';
      var conn=i<steps.length-1?'<div style="width:2px;height:12px;background:'+col+'44;margin:2px 0 2px 13px"></div>':'';
      return '<div style="display:flex;gap:10px;align-items:flex-start">'
        +'<div style="width:26px;height:26px;border-radius:50%;flex:0 0 auto;background:'+col+'1a;color:'+col+';display:flex;align-items:center;justify-content:center;font-size:14px">'+wfIcon(s)+'</div>'
        +'<div style="flex:1;min-width:0"><div style="display:flex;justify-content:space-between;gap:8px">'
        +'<span style="font-weight:600;font-size:13.5px">'+esc(s.label||s.kind)+'</span>'+right+'</div>'
        +'<div class="def" style="margin:1px 0 0">'+esc(s.detail||"")
        +(s.tokens_in!=null?' <span class="pill">'+num(s.tokens_in)+'→'+num(s.tokens_out)+' tok</span>':'')+'</div>'+bar+'</div></div>'+conn;
    }).join("");
    document.getElementById("wf-body").innerHTML=body||'<div class="def">No steps captured.</div>';
  }

  // ══ Workflows tab — author/edit the node-graph workflows the chat engine runs ══════
  // (distinct from the per-request "Request workflow" replay above; this builds the flows.)
  var WF_TYPE_COLOR = { ask:"#6d28d9", fetch:"#2563eb", filter:"#0d9488", branch:"#b45309",
    confirm:"#7c3aed", mutate:"#dc2626", say:"#16a34a" };
  var _wfNodeTypes = [], _wfSelId = null, _wfListCache = [], _wfValTimer = null, _wfView = "diagram";

  function workflowsSectionHTML(){
    return '<section class="admin-section" data-tab="__workflows__" role="tabpanel" id="panel-__workflows__" aria-labelledby="tab-__workflows__" tabindex="0">'
      +'<div class="wfe-wrap">'
      // ── left: workflow list ──
      +'<div class="card wfe-list-card"><div class="top"><span class="lbl">Skills <span id="wfe-count" class="key"></span></span>'
      +'<span class="btns"><button id="wfe-new" class="btn" style="padding:5px 11px">+ New</button>'
      +'<button id="wfe-refresh" class="btn" style="padding:5px 11px">Refresh</button></span></div>'
      +'<div id="wfe-list" style="margin-top:10px">loading…</div>'
      +'<div class="def" style="margin-top:12px;line-height:1.6"><b>Skills</b> are multi-step node graphs (fetch &rarr; mutate) the agent runs end-to-end &mdash; distinct from <b>Workflows</b> (the guided create-flows &mdash; application/role/menu &mdash; defined in <span class="mono">flows.py</span>; see the <b>Guide</b> tab). Authored as <b>data, not code</b>: the same JSON the agent loads from <span class="mono">services/workflows/*.json</span>. Save here and it validates, persists (survives deploys), and the engine picks it up on the next turn.</div>'
      +'</div>'
      // ── right: editor ──
      +'<div class="card wfe-edit-card"><div class="top">'
      +'<span class="lbl" id="wfe-title">Select a skill</span>'
      +'<span class="btns"><span class="wfe-toggle" role="tablist">'
      +'<button id="wfe-v-diagram" class="wfe-vbtn active" data-v="diagram">Diagram</button>'
      +'<button id="wfe-v-json" class="wfe-vbtn" data-v="json">JSON</button></span></span></div>'
      +'<div id="wfe-diagram" class="wfe-diagram">Pick a skill on the left, or <b>+ New</b> to author one.</div>'
      +'<div id="wfe-json-wrap" hidden>'
      +'<textarea id="wfe-json" class="wfe-json mono" spellcheck="false" aria-label="Skill JSON"></textarea>'
      +'<details class="wfe-ref"><summary>Node types</summary><div id="wfe-ref"></div></details>'
      +'</div>'
      +'<div class="wfe-actions"><span id="wfe-status" class="def"></span><span style="flex:1"></span>'
      +'<button id="wfe-delete" class="btn" style="color:#b91c1c">Delete</button>'
      +'<button id="wfe-revert" class="btn">Revert</button>'
      +'<button id="wfe-save" class="btn primary" disabled>Save &amp; register</button></div>'
      +'</div></div></section>';
  }

  function wfBadge(w){
    if(w.overridden) return '<span class="pill" style="background:var(--amber-wash);color:var(--amber);border-color:#f3ddc0">edited</span>';
    if(w.custom) return '<span class="pill" style="background:var(--good-wash);color:var(--good);border-color:#b6e3c4">custom</span>';
    return '<span class="pill" style="opacity:.7">repo</span>';
  }
  function renderWfList(){
    var el=document.getElementById("wfe-list"); if(!el) return;
    var cnt=document.getElementById("wfe-count"); if(cnt) cnt.textContent="("+_wfListCache.length+")";
    if(!_wfListCache.length){ el.innerHTML='<div class="def">No skills registered.</div>'; return; }
    el.innerHTML=_wfListCache.map(function(w){
      var on=(w.id===_wfSelId);
      return '<div class="wfe-item'+(on?" sel":"")+'" data-id="'+esc(w.id)+'" tabindex="0" role="button">'
        +'<div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline">'
        +'<span style="font-weight:600;font-size:13.5px">'+esc(w.title||w.id)+'</span>'+wfBadge(w)+'</div>'
        +'<div class="def" style="margin-top:2px"><span class="mono">'+esc(w.id)+'</span> · '+(w.node_count||0)+' nodes</div>'
        +'<div class="def" style="margin-top:1px">trigger <span class="mono">'+esc(w.trigger||"")+'</span></div></div>';
    }).join("");
  }
  function loadWorkflows(){
    var el=document.getElementById("wfe-list"); if(!el) return;
    fetch(API+"/workflows",{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){
      _wfListCache=d.workflows||[]; _wfNodeTypes=d.node_types||[];
      renderWfList(); renderWfRef();
      if(_wfSelId){ var still=_wfListCache.filter(function(w){return w.id===_wfSelId;})[0];
        if(still) selectWf(still); }
      // Auto-select the first skill on open so the editor shows a live diagram, not an empty canvas.
      else if(_wfListCache.length){ selectWf(_wfListCache[0]); }
    }).catch(function(e){ el.innerHTML='<span style="color:#b91c1c">Failed: '+esc(e.message)+'</span>'; });
  }
  function renderWfRef(){
    var el=document.getElementById("wfe-ref"); if(!el||!_wfNodeTypes.length) return;
    el.innerHTML=_wfNodeTypes.map(function(n){
      return '<div style="margin:6px 0"><span class="pill" style="background:'+(WF_TYPE_COLOR[n.type]||"#64748b")+'1a;color:'+(WF_TYPE_COLOR[n.type]||"#64748b")+';border-color:'+(WF_TYPE_COLOR[n.type]||"#64748b")+'55">'+esc(n.type)+'</span> '
        +'<span class="def" style="color:var(--ink)">'+esc(n.purpose)+'</span>'
        +'<div class="def mono" style="margin-top:1px">'+esc((n.fields||[]).join(", "))+'</div></div>';
    }).join("");
  }

  function setWfStatus(msg,cls){ var s=document.getElementById("wfe-status"); if(s){ s.textContent=msg||""; s.className="def "+(cls||""); s.style.color=(cls==="err")?"#b91c1c":(cls==="ok")?"var(--good)":""; } }
  function wfEditor(){ return document.getElementById("wfe-json"); }
  function currentSpec(){ try{ return JSON.parse(wfEditor().value); }catch(e){ return null; } }

  function selectWf(w){
    _wfSelId=w.id;
    document.getElementById("wfe-title").innerHTML=esc(w.title||w.id)+' '+wfBadge(w);
    var spec={id:w.id,title:w.title,trigger:w.trigger,start:w.start,nodes:w.nodes};
    wfEditor().value=JSON.stringify(spec,null,2);
    document.getElementById("wfe-delete").style.display=w.custom?"":"none";
    document.getElementById("wfe-save").disabled=true;
    setWfStatus(w.repo && !w.custom ? "Repo-shipped — saving creates a live override" : "", "");
    renderWfList();
    renderWfDiagram(spec);
  }

  function newWf(){
    _wfSelId=null;
    document.getElementById("wfe-title").textContent="New skill";
    var tmpl={ id:"my_skill", title:"My skill", trigger:"\\bmy trigger\\b", start:"ask_1",
      nodes:[ {id:"ask_1",type:"ask",field:"name",prompt:"What is your **name**?",next:"say_1"},
              {id:"say_1",type:"say",text:"✅ Thanks, $name."} ] };
    wfEditor().value=JSON.stringify(tmpl,null,2);
    document.getElementById("wfe-delete").style.display="none";
    document.getElementById("wfe-save").disabled=false;
    setWfView("json"); setWfStatus("Edit the template, then Save & register.","");
    renderWfDiagram(tmpl); renderWfList();
  }

  function validateWf(){
    var raw=wfEditor().value, spec;
    try{ spec=JSON.parse(raw); }catch(e){ setWfStatus("JSON error: "+e.message,"err"); return; }
    fetch(API+"/workflows/validate",{method:"POST",headers:{"Content-Type":"application/json"},body:raw})
      .then(function(r){return r.json();}).then(function(d){
        if(d.ok){ setWfStatus("Valid ✓","ok"); document.getElementById("wfe-save").disabled=false; renderWfDiagram(spec); }
        else { setWfStatus(d.error||"invalid","err"); document.getElementById("wfe-save").disabled=true; }
      }).catch(function(e){ setWfStatus("validate failed: "+e.message,"err"); });
  }
  function saveWf(){
    var spec=currentSpec();
    if(!spec||!spec.id){ setWfStatus("spec needs an id","err"); return; }
    setWfStatus("saving…","");
    fetch(API+"/workflows/"+encodeURIComponent(spec.id),{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify(spec)})
      .then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});})
      .then(function(res){
        if(!res.ok){ setWfStatus(res.d.detail||"save failed","err"); return; }
        setWfStatus("Saved & registered ✓","ok"); _wfSelId=res.d.id;
        loadWorkflows();
      }).catch(function(e){ setWfStatus("save failed: "+e.message,"err"); });
  }
  function deleteWf(){
    if(!_wfSelId) return;
    if(!window.confirm("Delete skill “"+_wfSelId+"”? This removes the admin-authored copy.")) return;
    fetch(API+"/workflows/"+encodeURIComponent(_wfSelId),{method:"DELETE"})
      .then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});})
      .then(function(res){
        if(!res.ok){ setWfStatus(res.d.detail||"delete failed","err"); return; }
        _wfSelId=null; wfEditor().value=""; document.getElementById("wfe-diagram").innerHTML="Deleted.";
        loadWorkflows();
      }).catch(function(e){ setWfStatus("delete failed: "+e.message,"err"); });
  }
  function setWfView(v){
    _wfView=v;
    document.getElementById("wfe-diagram").hidden=(v!=="diagram");
    document.getElementById("wfe-json-wrap").hidden=(v!=="json");
    ["diagram","json"].forEach(function(k){ var b=document.getElementById("wfe-v-"+k); if(b) b.classList.toggle("active",k===v); });
    if(v==="diagram"){ var s=currentSpec(); if(s) renderWfDiagram(s); }
  }

  // ── flow diagram: a clean layered SVG generated from the spec ──
  function nodeDetail(n){
    if(n.type==="ask") return String(n.prompt||"").replace(/\*\*/g,"").replace(/[*_`]/g,"").slice(0,42);
    if(n.type==="fetch") return "→ "+(n.tool||"?")+(n.as_key?(" ⇒ "+n.as_key):"");
    if(n.type==="filter") return (n.source||"?")+" ⇒ "+(n.as_key||"?");
    if(n.type==="branch") return "on "+(n.field||"?");
    if(n.type==="confirm") return "confirm · cancel · change";
    if(n.type==="mutate") return "⚡ "+(n.tool||"?");
    if(n.type==="say") return String(n.text||"").replace(/[*_`]/g,"").slice(0,44);
    return "";
  }
  function renderWfDiagram(spec){
    var host=document.getElementById("wfe-diagram"); if(!host) return;
    var nodes=(spec&&spec.nodes)||[];
    if(!nodes.length){ host.innerHTML='<div class="def">No nodes.</div>'; return; }
    var byId={}; nodes.forEach(function(n){ byId[n.id]=n; });
    // edges: next + branch cases/default
    function edgesOf(n){ var es=[];
      if(n.next && byId[n.next]) es.push({to:n.next});
      if(n.type==="branch"){ var c=n.cases||{}; Object.keys(c).forEach(function(k){ if(byId[c[k]]) es.push({to:c[k],label:k}); });
        if(n.default && byId[n.default]) es.push({to:n.default,label:"else"}); }
      return es;
    }
    // BFS depth from start
    var depth={}, q=[spec.start], seen={}; depth[spec.start]=0; seen[spec.start]=1;
    while(q.length){ var id=q.shift(); edgesOf(byId[id]||{}).forEach(function(e){
      if(!(e.to in seen)){ seen[e.to]=1; depth[e.to]=(depth[id]||0)+1; q.push(e.to); } }); }
    // any unreached nodes → append at the bottom
    nodes.forEach(function(n){ if(!(n.id in depth)) depth[n.id]=Math.max.apply(null,Object.keys(depth).map(function(k){return depth[k];}).concat([0]))+1; });
    // rows
    var rows={}; nodes.forEach(function(n){ (rows[depth[n.id]]=rows[depth[n.id]]||[]).push(n); });
    var W=140, H=48, GAPX=34, GAPY=44, PADX=24, PADY=20;
    var maxCols=Math.max.apply(null,Object.keys(rows).map(function(k){return rows[k].length;}));
    var svgW=Math.max(560, PADX*2 + maxCols*W + (maxCols-1)*GAPX);
    var depths=Object.keys(rows).map(Number).sort(function(a,b){return a-b;});
    var svgH=PADY*2 + depths.length*H + (depths.length-1)*GAPY;
    var pos={};
    depths.forEach(function(d,ri){
      var row=rows[d], n=row.length, rowW=n*W+(n-1)*GAPX, x0=(svgW-rowW)/2, y=PADY+ri*(H+GAPY);
      row.forEach(function(nd,ci){ pos[nd.id]={x:x0+ci*(W+GAPX), y:y}; });
    });
    var parts=['<svg viewBox="0 0 '+svgW+' '+svgH+'" width="'+svgW+'" xmlns="http://www.w3.org/2000/svg" font-family="IBM Plex Sans,system-ui,sans-serif">'];
    parts.push('<defs><marker id="wfarrow" markerWidth="9" markerHeight="9" refX="7" refY="3" orient="auto"><path d="M0,0 L7,3 L0,6 Z" fill="#94a3b8"/></marker></defs>');
    // edges first (under nodes)
    nodes.forEach(function(n){ var a=pos[n.id]; if(!a) return;
      edgesOf(n).forEach(function(e){ var b=pos[e.to]; if(!b) return;
        var x1=a.x+W/2, y1=a.y+H, x2=b.x+W/2, y2=b.y, my=(y1+y2)/2;
        parts.push('<path d="M'+x1+','+y1+' C'+x1+','+my+' '+x2+','+my+' '+x2+','+(y2-2)+'" fill="none" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#wfarrow)"/>');
        if(e.label){ parts.push('<rect x="'+((x1+x2)/2-13)+'" y="'+(my-9)+'" width="26" height="16" rx="8" fill="#fff" stroke="#e5e7eb"/>'
          +'<text x="'+((x1+x2)/2)+'" y="'+(my+2.5)+'" text-anchor="middle" font-size="10" font-weight="600" fill="#b45309">'+esc(e.label)+'</text>'); }
      });
    });
    // nodes
    nodes.forEach(function(n){ var p=pos[n.id]; if(!p) return; var col=WF_TYPE_COLOR[n.type]||"#64748b";
      var isStart=(n.id===spec.start);
      parts.push('<g>'
        +'<rect x="'+p.x+'" y="'+p.y+'" width="'+W+'" height="'+H+'" rx="9" fill="#fff" stroke="'+(isStart?col:"#e5e7eb")+'" stroke-width="'+(isStart?2:1)+'"/>'
        +'<rect x="'+p.x+'" y="'+p.y+'" width="4" height="'+H+'" rx="2" fill="'+col+'"/>'
        +'<text x="'+(p.x+12)+'" y="'+(p.y+18)+'" font-size="11.5" font-weight="700" fill="#111827">'+esc(n.id.slice(0,20))+'</text>'
        +'<text x="'+(p.x+12)+'" y="'+(p.y+31)+'" font-size="9" font-weight="600" fill="'+col+'" letter-spacing=".04em">'+esc(n.type.toUpperCase())+'</text>'
        +'<text x="'+(p.x+12)+'" y="'+(p.y+42)+'" font-size="9.5" fill="#6b7280">'+esc(nodeDetail(n))+'</text>'
        +'</g>');
    });
    parts.push('</svg>');
    host.innerHTML=parts.join("");
  }

  function initWorkflows(){
    var refresh=document.getElementById("wfe-refresh"); if(!refresh) return;
    refresh.addEventListener("click",loadWorkflows);
    document.getElementById("wfe-new").addEventListener("click",newWf);
    document.getElementById("wfe-save").addEventListener("click",saveWf);
    document.getElementById("wfe-delete").addEventListener("click",deleteWf);
    document.getElementById("wfe-revert").addEventListener("click",function(){ loadWorkflows(); setWfStatus("reverted","" ); });
    document.getElementById("wfe-v-diagram").addEventListener("click",function(){ setWfView("diagram"); });
    document.getElementById("wfe-v-json").addEventListener("click",function(){ setWfView("json"); });
    var ta=document.getElementById("wfe-json");
    ta.addEventListener("input",function(){
      document.getElementById("wfe-save").disabled=true;
      if(_wfValTimer) clearTimeout(_wfValTimer);
      _wfValTimer=setTimeout(validateWf,400);
    });
    var list=document.getElementById("wfe-list");
    list.addEventListener("click",function(e){ var it=e.target.closest?e.target.closest(".wfe-item"):null;
      if(it){ var w=_wfListCache.filter(function(x){return x.id===it.getAttribute("data-id");})[0]; if(w) selectWf(w); } });
    list.addEventListener("keydown",function(e){ if(e.key!=="Enter"&&e.key!==" ")return; var it=e.target.closest?e.target.closest(".wfe-item"):null;
      if(it){ e.preventDefault(); var w=_wfListCache.filter(function(x){return x.id===it.getAttribute("data-id");})[0]; if(w) selectWf(w); } });
    loadWorkflows();
  }

  function archSvg(){ return `<style>
#dc-arch{overflow-x:auto}
#dc-arch svg{display:block;width:100%;height:auto;min-width:760px;max-width:1000px;margin:0 auto}
#dc-arch .band{fill:var(--bg);stroke:var(--line)}
#dc-arch .node{fill:var(--panel);stroke:var(--line)}
#dc-arch .harness{fill:var(--good-wash);stroke:var(--good)}
#dc-arch .inference{fill:var(--accent-wash);stroke:var(--accent)}
#dc-arch .tool{fill:var(--amber-wash);stroke:var(--amber)}
#dc-arch .t{fill:var(--ink);font-size:12.5px}
#dc-arch .t.m{fill:var(--ink);opacity:.62}
#dc-arch .h{fill:var(--ink);font-size:14px;font-weight:600}
#dc-arch .cap{fill:var(--good);font-weight:600;font-size:12.5px}
#dc-arch .cei{fill:var(--accent);font-weight:600;font-size:12.5px}
#dc-arch .cet{fill:var(--amber);font-weight:600;font-size:12.5px}
#dc-arch .lbl{fill:var(--ink);opacity:.55;font-size:10.5px;letter-spacing:.13em;font-weight:600}
#dc-arch .mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;fill:var(--ink);opacity:.62;font-size:11px}
#dc-arch .flow{stroke:var(--accent);stroke-width:2;fill:none}
#dc-arch .flowlbl{fill:var(--accent);font-family:ui-monospace,monospace;font-size:11px;font-weight:500}
#dc-arch .wire{stroke:var(--line);stroke-width:1.5;fill:none}
#dc-arch .dash{stroke:var(--ink);opacity:.5;stroke-width:1.4;fill:none;stroke-dasharray:4 4}
#dc-arch .resp{stroke:#0e9aa7;stroke-width:2;fill:none;stroke-dasharray:7 5}
#dc-arch .resplbl{fill:#0e9aa7;font-family:ui-monospace,monospace;font-size:11px}
#dc-arch .mk-f{fill:var(--accent)} #dc-arch .mk-w{fill:var(--line)} #dc-arch .mk-d{fill:var(--ink)} #dc-arch .mk-r{fill:#0e9aa7}
</style><svg viewBox="0 0 1016 1176" role="img" aria-label="Layered architecture of the GC Agent: the GC360 shell widget calls Apache over HTTPS, Apache routes /api to the Spring Cloud Gateway on port 19010, the gateway forwards /reply to the FastAPI agent on port 17024. The agent's ChatService tries the harness first (flows, ecosystem_qa, meta, skills, suggestions — no GPU) and escalates the long tail to inference (Ollama qwen2.5:14b on the GB10 GPU with nomic-embed and grounding). Both call the Tool Registry of 1176 MCP tools, which reaches the MCP service on 19170, which fans out to the gc-mw Tomcat modules (formulation 19070, administration 19030, reporting 19060, support 19040, smart hub 19050, authentication 19020, gateway 19010, mcp 19170) and finally to Oracle DEV_COMPASS. A dashed return channel on the right carries the response back up the same path and streams the answer to the widget over SSE. A telemetry tap feeds the observability plane and the workflow timeline.">
      <defs>
        <marker id="af" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path class="mk-f" d="M0,0 L10,5 L0,10 z"/>
        </marker>
        <marker id="aw" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
          <path class="mk-w" d="M0,0 L10,5 L0,10 z"/>
        </marker>
        <marker id="ad" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path class="mk-d" d="M0,0 L10,5 L0,10 z"/>
        </marker>
        <marker id="ar" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path class="mk-r" d="M0,0 L10,5 L0,10 z"/>
        </marker>
      </defs>

      <!-- ===== RESPONSE — return channel up the right gutter, back to the widget ===== -->
      <path class="resp" d="M 940 1112 H 986 V 84 H 924" marker-end="url(#ar)"/>
      <text class="resplbl" x="1004" y="600" transform="rotate(-90 1004 600)" text-anchor="middle">response — results back · answer streams (SSE)</text>

      <!-- ============ CLIENT ============ -->
      <rect class="band" x="20" y="22" width="920" height="94" rx="12"/>
      <text class="lbl" x="38" y="44">CLIENT</text>
      <rect class="node" x="38" y="52" width="418" height="54" rx="9"/>
      <text class="h" x="56" y="76">GC360 Shell</text>
      <text class="mono" x="56" y="95">single-spa host · React micro-frontends</text>
      <rect class="node" x="474" y="52" width="448" height="54" rx="9"/>
      <text class="h" x="492" y="76">GC Agent Widget</text>
      <text class="mono" x="492" y="95">SELECTED_APPLICATION_CODE → X-Selected-App</text>

      <!-- flow client -> edge -->
      <line class="flow" x1="480" y1="116" x2="480" y2="140" marker-end="url(#af)"/>
      <text class="flowlbl" x="490" y="132">HTTPS</text>

      <!-- ============ EDGE ============ -->
      <rect class="band" x="20" y="140" width="920" height="64" rx="12"/>
      <text class="lbl" x="38" y="160">EDGE</text>
      <rect class="node" x="38" y="150" width="884" height="44" rx="9"/>
      <text class="h" x="56" y="178">Apache <tspan class="mono" dx="6">gc.conf</tspan></text>
      <text class="mono" x="922" y="178" text-anchor="end">/api → gateway   ·   /gc-agent → agent (ops only)   ·   /ws → gateway</text>

      <line class="flow" x1="480" y1="204" x2="480" y2="228" marker-end="url(#af)"/>
      <text class="flowlbl" x="490" y="220">/api</text>

      <!-- ============ GATEWAY ============ -->
      <rect class="band" x="20" y="228" width="920" height="64" rx="12"/>
      <text class="lbl" x="38" y="248">GATEWAY</text>
      <rect class="node" x="38" y="238" width="884" height="44" rx="9"/>
      <text class="h" x="56" y="266">Spring Cloud Gateway MVC</text>
      <text class="mono" x="922" y="266" text-anchor="end">:19010 · DB-driven routes · agent = /reply</text>

      <line class="flow" x1="480" y1="292" x2="480" y2="316" marker-end="url(#af)"/>
      <text class="flowlbl" x="490" y="308">/reply · SSE</text>

      <!-- ============ AGENT ============ -->
      <rect class="band" x="20" y="316" width="920" height="486" rx="12"/>
      <text class="lbl" x="38" y="340">AGENT</text>
      <text class="mono" x="922" y="340" text-anchor="end">FastAPI · uvicorn (UDS) · :17024 · Ollama on GB10</text>

      <!-- ChatService -->
      <rect class="node" x="38" y="350" width="884" height="40" rx="9"/>
      <text class="h" x="480" y="375" text-anchor="middle">ChatService<tspan class="t m" dx="8">— every turn tries the harness first, then the model</tspan></text>

      <!-- split arrows -->
      <line class="wire" x1="250" y1="390" x2="250" y2="414" marker-end="url(#aw)"/>
      <line class="wire" x1="710" y1="390" x2="710" y2="414" marker-end="url(#aw)"/>

      <!-- HARNESS -->
      <rect class="harness" x="38" y="414" width="424" height="170" rx="10"/>
      <text class="cap" x="56" y="437">① HARNESS<tspan class="t m" dx="6" font-weight="400">— deterministic · no GPU</tspan></text>
      <text class="t" x="56" y="462">flows.py<tspan class="t m" dx="4">— guided writes (data call, onboarding)</tspan></text>
      <text class="t" x="56" y="486">ecosystem_qa<tspan class="t m" dx="4">— apps · roles · access · my access</tspan></text>
      <text class="t" x="56" y="510">meta<tspan class="t m" dx="4">— skill &amp; tool introspection</tspan></text>
      <text class="t" x="56" y="534">skills<tspan class="t m" dx="4">— pin + shape the model’s tool call</tspan></text>
      <text class="t" x="56" y="558">suggestions · balloon_store<tspan class="t m" dx="4">— per-app chips</tspan></text>

      <!-- INFERENCE -->
      <rect class="inference" x="498" y="414" width="424" height="170" rx="10"/>
      <text class="cei" x="516" y="437">② INFERENCE<tspan class="t m" dx="6" font-weight="400">— Ollama on the GB10 GPU</tspan></text>
      <text class="t" x="516" y="462">qwen2.5:14b<tspan class="t m" dx="4">— 100% GPU</tspan></text>
      <text class="t" x="516" y="486">nomic-embed-text<tspan class="t m" dx="4">— RAG retrieval</tspan></text>
      <text class="t" x="516" y="510">grounding digest<tspan class="t m" dx="4">— 26 licensed apps + current</tspan></text>
      <text class="t" x="516" y="534">strict grounding<tspan class="t m" dx="4">— air-gapped to GC360</tspan></text>
      <text class="t" x="516" y="558">tool-RAG<tspan class="t m" dx="4">— top-k of 1,176 tools</tspan></text>

      <!-- escalate -->
      <line class="dash" x1="462" y1="470" x2="498" y2="470" marker-end="url(#ad)"/>
      <text class="mono" x="480" y="463" text-anchor="middle" font-size="10">escalates</text>

      <!-- into tool registry -->
      <line class="wire" x1="250" y1="584" x2="250" y2="602" marker-end="url(#aw)"/>
      <line class="wire" x1="710" y1="584" x2="710" y2="602" marker-end="url(#aw)"/>

      <!-- Tool Registry -->
      <rect class="tool" x="38" y="602" width="884" height="42" rx="9"/>
      <text class="cet" x="56" y="628">Tool Registry<tspan class="t m" dx="8" font-weight="400">1,176 MCP tools · name→id resolvers · license + caller scoping</tspan></text>

      <!-- observability + state rail (main flow passes through the centre gap) -->
      <rect class="node" x="38" y="658" width="416" height="132" rx="10"/>
      <text class="lbl" x="56" y="680">OBSERVABILITY</text>
      <text class="t" x="56" y="702">TurnMetrics<tspan class="t m" dx="4">— harness vs inference · tok/s</tspan></text>
      <text class="t" x="56" y="724">/admin/inference<tspan class="t m" dx="4">— the three levers</tspan></text>
      <text class="t" x="56" y="746">workflow timeline<tspan class="t m" dx="4">— click a request · live/replay</tspan></text>
      <text class="t" x="56" y="768">/admin<tspan class="t m" dx="4">— Config · Metrics · Activity · Logs</tspan></text>

      <rect class="node" x="506" y="658" width="416" height="132" rx="10"/>
      <text class="lbl" x="524" y="680">STATE</text>
      <text class="t" x="524" y="702">OpenSearch KV<tspan class="t m" dx="4">— sessions</tspan></text>
      <text class="t" x="524" y="724">custom skills<tspan class="mono" dx="6">gcskill:</tspan></text>
      <text class="t" x="524" y="746">balloon overrides<tspan class="mono" dx="6">gcballoon:</tspan></text>
      <text class="t" x="524" y="768">flat-file fallbacks<tspan class="t m" dx="4">— gitignored</tspan></text>

      <!-- telemetry tap -->
      <path class="dash" d="M 300 644 L 300 651 L 246 651 L 246 658" marker-end="url(#ad)"/>
      <text class="mono" x="196" y="650" font-size="10">every turn</text>

      <!-- main flow through centre gap to MCP -->
      <line class="flow" x1="480" y1="644" x2="480" y2="820" marker-end="url(#af)"/>
      <text class="flowlbl" x="490" y="736">MCP / HTTP</text>

      <!-- ============ MCP ============ -->
      <rect class="band" x="20" y="820" width="920" height="64" rx="12"/>
      <text class="lbl" x="38" y="840">TOOL BRIDGE</text>
      <rect class="tool" x="38" y="830" width="884" height="44" rx="9"/>
      <text class="cet" x="56" y="858">MCP Service<tspan class="t m" dx="8" font-weight="400">Tomcat</tspan></text>
      <text class="mono" x="922" y="858" text-anchor="end">:19170 · /mcp-service/mcp</text>

      <line class="flow" x1="480" y1="884" x2="480" y2="908" marker-end="url(#af)"/>
      <text class="flowlbl" x="490" y="900">localhost:&lt;port&gt;</text>

      <!-- ============ MIDDLEWARE ============ -->
      <rect class="band" x="20" y="908" width="920" height="152" rx="12"/>
      <text class="lbl" x="38" y="930">MIDDLEWARE — gc-mw.service · one Tomcat, an appBase per application</text>

      <!-- module chips: 4 x 2 -->
      <!-- row 1 -->
      <rect class="node" x="38" y="944" width="212" height="46" rx="8"/>
      <text class="t" x="52" y="967">Formulation</text><text class="mono" x="236" y="967" text-anchor="end">:19070</text>
      <text class="mono" x="52" y="983">/api/formulation</text>
      <rect class="node" x="262" y="944" width="212" height="46" rx="8"/>
      <text class="t" x="276" y="967">Administration</text><text class="mono" x="460" y="967" text-anchor="end">:19030</text>
      <text class="mono" x="276" y="983">/api/admin</text>
      <rect class="node" x="486" y="944" width="212" height="46" rx="8"/>
      <text class="t" x="500" y="967">Reporting</text><text class="mono" x="684" y="967" text-anchor="end">:19060</text>
      <text class="mono" x="500" y="983">reports-manager</text>
      <rect class="node" x="710" y="944" width="212" height="46" rx="8"/>
      <text class="t" x="724" y="967">Support</text><text class="mono" x="908" y="967" text-anchor="end">:19040</text>
      <text class="mono" x="724" y="983">support-manager</text>
      <!-- row 2 -->
      <rect class="node" x="38" y="1000" width="212" height="46" rx="8"/>
      <text class="t" x="52" y="1023">Smart Hub</text><text class="mono" x="236" y="1023" text-anchor="end">:19050</text>
      <text class="mono" x="52" y="1039">smarthub</text>
      <rect class="node" x="262" y="1000" width="212" height="46" rx="8"/>
      <text class="t" x="276" y="1023">Authentication</text><text class="mono" x="460" y="1023" text-anchor="end">:19020</text>
      <text class="mono" x="276" y="1039">auth</text>
      <rect class="node" x="486" y="1000" width="212" height="46" rx="8"/>
      <text class="t" x="500" y="1023">Gateway</text><text class="mono" x="684" y="1023" text-anchor="end">:19010</text>
      <text class="mono" x="500" y="1039">routes</text>
      <rect class="tool" x="710" y="1000" width="212" height="46" rx="8"/>
      <text class="t" x="724" y="1023">MCP</text><text class="mono" x="908" y="1023" text-anchor="end">:19170</text>
      <text class="mono" x="724" y="1039">tool bridge</text>

      <line class="flow" x1="480" y1="1060" x2="480" y2="1084" marker-end="url(#af)"/>
      <text class="flowlbl" x="490" y="1076">JDBC</text>

      <!-- ============ DATA ============ -->
      <rect class="band" x="20" y="1084" width="920" height="64" rx="12"/>
      <text class="lbl" x="38" y="1104">DATA</text>
      <rect class="node" x="38" y="1094" width="884" height="44" rx="9"/>
      <text class="h" x="56" y="1122">Oracle<tspan class="t m" dx="8" font-weight="400">DEV_COMPASS</tspan></text>
      <text class="mono" x="922" y="1122" text-anchor="end">compass-dev-dbase · JNDI datasources</text>
    </svg>`; }
  // ── Guide tab — the Workflow authoring guide, embedded inline so navigation stays in the admin ──
  function guideSectionHTML(){
    return '<section class="admin-section" data-tab="__guide__" role="tabpanel" id="panel-__guide__" aria-labelledby="tab-__guide__" tabindex="0">'
      +'<div class="guide-wrap"><iframe id="guide-frame" title="Guided Workflow Template" loading="lazy"></iframe></div>'
      +'</section>';
  }

  // ── Docs tab (live capability + architecture reference) ──
  // ── API tab (live, Swagger-like reference of the agent's tool surface, grouped by module) ──
  var _apiData=null, _apiQuery="", _apiRW="all", _apiInit=false;
  // ── Security tab (control modes + C7 risk + C9 capability scoping) ───────────────
  var _rsData=null, _rskData=null, _modes=null, _rsInit=false, _rsTimer=null;
  function securitySectionHTML(){
    return '<section class="admin-section" data-tab="__secscope__" role="tabpanel" id="panel-__secscope__" aria-labelledby="tab-__secscope__" tabindex="0">'
      +'<div class="card" style="margin-bottom:14px"><div class="top">'
      +'<span class="lbl">Security posture</span>'
      +'<span class="btns"><button id="rs-reset" class="btn" style="padding:5px 11px">Reset counters</button>'
      +'<button id="rs-refresh" class="btn" style="padding:5px 11px">Refresh</button></span></div>'
      +'<div class="def" style="margin-top:4px">The agent is the capability-level authorization point for its own tool path, deciding on the caller’s <b>real</b> MW roles (F1). '
      +'All controls are shadow-first — toggle each in Settings → Security controls. Live counters since last restart; the durable record is the '
      +'<span class="mono">role_scope</span> / <span class="mono">exec-authz</span> / <span class="mono">risk</span> log stream.</div>'
      +'<div id="sec-modes" style="margin-top:10px;display:flex;flex-wrap:wrap"></div>'
      +'<div id="rs-status" role="status" aria-live="polite" class="def" style="min-height:14px"></div></div>'
      +'<div id="sec-risk">loading…</div>'
      +'<div id="rs-body"></div></section>';
  }
  function rsBar(n,max){ var pct=max>0?Math.round(100*n/max):0; return '<div style="height:6px;background:var(--line);border-radius:4px;overflow:hidden"><div style="height:100%;width:'+pct+'%;background:var(--amber)"></div></div>'; }
  function _secBadge(label,val){
    var v=String(val), enforce=(v==="strict"||v==="true"||v==="True"), disabled=(v==="off"||v==="false"||v==="False");
    var col=enforce?"var(--amber)":disabled?"var(--ink-2)":"var(--good)", bg=enforce?"var(--amber-wash)":disabled?"#f3f4f6":"var(--good-wash)";
    var disp=(v==="true"||v==="True")?"on":(v==="false"||v==="False")?"off":v;
    return '<span style="display:inline-flex;gap:7px;align-items:center;background:'+bg+';border-radius:999px;padding:4px 12px;margin:3px"><span class="def" style="font-size:11px">'+esc(label)+'</span><span class="mono" style="color:'+col+';font-weight:600">'+esc(disp)+'</span></span>';
  }
  function renderSecModes(){
    var el=document.getElementById("sec-modes"); if(!el||!_modes) return;
    function v(k){ for(var i=0;i<_modes.length;i++){ if(_modes[i].key===k) return _modes[i].value; } return "?"; }
    el.innerHTML = _secBadge("C9 capability", v("AGENT_ROLE_SCOPE_MODE"))
      + _secBadge("C3 execute-authz", v("AGENT_EXEC_AUTHZ_MODE"))
      + _secBadge("F1 identity", v("AGENT_IDENTITY_SHADOW"))
      + _secBadge("C7 risk", v("AGENT_RISK_ENGINE"))
      + _secBadge("read-only", v("CHATBOT_READ_ONLY"));
  }
  function renderSecRisk(){
    var d=_rskData, el=document.getElementById("sec-risk"); if(!d||!el) return;
    var totals=d.totals||{}, tkeys=Object.keys(totals).sort(function(a,b){return totals[b]-totals[a];});
    var sigRows=tkeys.length?tkeys.map(function(k){ return '<div style="display:flex;justify-content:space-between;padding:2px 0"><span class="mono def" style="font-size:12px">'+esc(k)+'</span><span class="mono" style="font-weight:600">'+totals[k]+'</span></div>'; }).join(""):'<div class="def">No risk signals yet.</div>';
    var callers=(d.active_callers||[]).map(function(c){ var col=c.level==="high"?"#ef4444":c.level==="elevated"?"var(--amber)":"var(--ink-2)";
      return '<div class="hz-row"><div class="hz-main"><span class="mono hz-name">'+esc(c.caller)+'</span></div><div class="hz-end"><span class="mono" style="color:'+col+';font-weight:600;text-transform:capitalize">'+esc(c.level)+'</span><span class="mono def" style="font-size:11px">'+c.score+'</span></div></div>'; }).join("")||'<div class="def">No active risk.</div>';
    var recent=(d.recent||[]).map(function(r){ var col=r.level==="high"?"#ef4444":"var(--amber)";
      return '<div class="hz-row"><div class="hz-main"><span class="mono hz-name" style="color:'+col+';text-transform:capitalize">'+esc(r.level)+'</span><span class="mono def" style="font-size:11px;opacity:.7">'+esc(r.trigger)+(r.detail?" · "+esc(r.detail):"")+'</span></div><div class="hz-end"><span class="mono">'+r.score+'</span></div></div>'; }).join("")||'<div class="def">No elevated/high crossings.</div>';
    el.innerHTML='<div class="cards" style="margin-bottom:14px">'
      +'<div class="card"><div class="lbl">Risk signals (C7)</div><div style="margin-top:6px">'+sigRows+'</div><div class="def" style="margin-top:6px">rolling '+Math.round((d.window_s||600)/60)+'-min window</div></div>'
      +'<div class="card"><div class="lbl">Callers by risk</div><div style="margin-top:6px">'+callers+'</div></div>'
      +'<div class="card"><div class="lbl">Recent crossings</div><div style="margin-top:6px">'+recent+'</div></div></div>';
  }
  function renderRoleScope(){
    var d=_rsData, body=document.getElementById("rs-body"); if(!d||!body) return;
    var tiers=d.by_tier||{};
    var tierRows=Object.keys(tiers).map(function(k){ var t=tiers[k];
      var avg=t.evals?Math.round(t.would_deny/t.evals):0, off=t.evals?Math.round(t.offered/t.evals):0;
      return '<div class="hz-row"><div class="hz-main"><span class="hz-name" style="text-transform:capitalize">'+esc(k)+'</span></div>'
        +'<div class="hz-meta"><span class="mono">'+t.evals+' evals</span><span class="hz-sep">·</span><span class="mono">~'+avg+' withheld / '+off+' offered</span></div>'
        +'<div class="hz-end"><span class="mono" style="color:var(--amber);font-weight:600">'+t.would_deny+'</span></div></div>';
    }).join("") || '<div class="def">No evaluations yet.</div>';
    var maxTool=(d.top_tools&&d.top_tools[0])?d.top_tools[0][1]:0;
    var toolRows=(d.top_tools||[]).map(function(p){
      return '<div style="display:flex;align-items:center;gap:10px;padding:3px 0">'
        +'<span class="mono" style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(p[0])+'</span>'
        +'<span style="width:120px">'+rsBar(p[1],maxTool)+'</span>'
        +'<span class="mono" style="width:40px;text-align:right">'+p[1]+'</span></div>';
    }).join("") || '<div class="def">—</div>';
    var modRows=(d.top_modules||[]).map(function(p){ return '<span class="mono" style="display:inline-block;background:var(--amber-wash);border-radius:999px;padding:2px 10px;margin:2px">'+esc(p[0]||"?")+' '+p[1]+'</span>'; }).join("") || '<span class="def">—</span>';
    var recent=(d.recent||[]).map(function(r){
      return '<div class="hz-row"><div class="hz-main"><span class="hz-name" style="text-transform:capitalize">'+esc(r.role_tier)+'</span>'
        +'<span class="mono def" style="font-size:11px;opacity:.6">'+esc((r.sample||[]).slice(0,6).join(", "))+(r.would_deny>6?" …":"")+'</span></div>'
        +'<div class="hz-end"><span class="mono" style="color:var(--amber);font-weight:600">'+r.would_deny+'</span><span class="mono def" style="font-size:11px">/'+r.offered+'</span></div></div>';
    }).join("") || '<div class="def">No denials recorded yet.</div>';
    body.innerHTML =
      '<div class="lbl" style="margin:2px 0 8px">Capability scoping (C9) — '+d.evals+' evals · '+d.evals_with_denies+' with ≥1 withhold</div>'
      +'<div class="cards" style="margin-bottom:14px">'
      +'<div class="card"><div class="lbl">By role tier</div><div style="margin-top:6px">'+tierRows+'</div></div>'
      +'<div class="card"><div class="lbl">Modules withheld</div><div style="margin-top:6px">'+modRows+'</div></div>'
      +'</div>'
      +'<div class="card" style="margin-bottom:14px"><div class="lbl">Most-withheld tools</div><div style="margin-top:8px">'+toolRows+'</div></div>'
      +'<div class="card"><div class="lbl">Recent would-withhold events</div><div style="margin-top:6px">'+recent+'</div></div>';
  }
  function loadSecurity(){
    var mcfg=fetch(API+"/config",{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){ _modes=d.params||[]; renderSecModes(); }).catch(function(){});
    var mrsk=fetch(API+"/risk",{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){ _rskData=d; renderSecRisk(); }).catch(function(){});
    var msc=fetch(API+"/role-scope",{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){ _rsData=d; renderRoleScope(); }).catch(function(e){ var b=document.getElementById("rs-body"); if(b) b.innerHTML='<div class="card"><span style="color:#ef4444">Failed: '+esc(e.message)+'</span></div>'; });
    return Promise.all([mcfg,mrsk,msc]);
  }
  function rsSetStatus(m,c){ var el=document.getElementById("rs-status"); if(el){ el.textContent=m||""; el.style.color=c||"var(--ink-2)"; } }
  function securityActive(){ var s=document.getElementById("panel-__secscope__"); return s&&s.classList.contains("active"); }
  function initSecurity(){
    if(!_rsInit){
      document.addEventListener("click",function(e){
        if(e.target&&e.target.id==="rs-refresh"){ rsSetStatus(""); loadSecurity(); }
        if(e.target&&e.target.id==="rs-reset"&&window.confirm("Clear the live capability + risk counters?")){
          Promise.all([fetch(API+"/role-scope/reset",{method:"POST"}),fetch(API+"/risk/reset",{method:"POST"})]).then(function(){ loadSecurity(); rsSetStatus("counters cleared","var(--good)"); });
        }
      });
      _rsTimer=setInterval(function(){ if(securityActive()) loadSecurity(); }, 15000);
      _rsInit=true;
    }
    loadSecurity();
  }

  // ── Health tab (platform liveliness + tiers, with allow-listed restart) ──────────
  var _healthData=null, _healthInit=false, _healthTimer=null, _healthBusy="";
  function healthSectionHTML(){
    return '<section class="admin-section" data-tab="__health__" role="tabpanel" id="panel-__health__" aria-labelledby="tab-__health__" tabindex="0">'
      +'<div class="card" style="margin-bottom:14px"><div class="top">'
      +'<span class="lbl">Platform health <span id="hz-count" class="key"></span></span>'
      +'<span class="btns"><span id="hz-gen" class="def" style="font-size:11px;opacity:.55"></span>'
      +'<button id="hz-refresh" class="btn" style="padding:5px 11px">Refresh</button></span></div>'
      +'<div class="def" style="margin-top:4px">Liveliness of every GC service, by architecture tier. A service is '
      +'<span style="color:var(--good)">up</span> when its port answers (even an auth-guarded <span class="mono">401</span> counts); '
      +'<span style="color:#ef4444">down</span> means the connection was refused. '
      +'<span id="hz-restart-note"></span></div>'
      +'<div id="hz-status" role="status" aria-live="polite" class="def" style="min-height:14px"></div></div>'
      +'<div id="hz-body">loading…</div></section>';
  }
  function hzDot(st){
    var c = st==="UP"?"dot-good":(st==="DEGRADED"?"dot-warn":"dot-bad");
    return '<span class="dot '+c+'" aria-hidden="true"></span>';
  }
  function hzStatusLabel(st){
    var m={UP:["Up","var(--good)"],DEGRADED:["Degraded","var(--amber)"],DOWN:["Down","#ef4444"]};
    var v=m[st]||["Unknown","var(--ink-2)"];
    return '<span style="color:'+v[1]+';font-weight:600;font-size:12px">'+esc(v[0])+'</span>';
  }
  function hzServiceRow(s){
    var where = s.port ? esc((s.scheme||"http")+"://…:"+s.port) : esc(s.probe_url||"in-process");
    var meta = [];
    if(s.http!=null) meta.push('<span class="mono">HTTP '+esc(s.http)+'</span>');
    if(s.latency_ms!=null) meta.push('<span class="mono">'+esc(s.latency_ms)+' ms</span>');
    if(s.error) meta.push('<span style="color:#ef4444">'+esc(s.error)+'</span>');
    var restartBtn = s.restartable
      ? '<button class="btn hz-restart" data-svc="'+esc(s.key)+'" data-name="'+esc(s.name)+'"'
        +(s.restart_note?' data-note="'+esc(s.restart_note)+'"':'')
        +' style="padding:5px 11px;font-size:12px"'+(_healthBusy===s.key?' disabled':'')+'>'
        +(_healthBusy===s.key?'Restarting…':'Restart')+'</button>'
      : '';
    return '<div class="hz-row">'
      + '<div class="hz-main">'+hzDot(s.status)
      + '<span class="hz-name">'+esc(s.name)+'</span>'
      + '<span class="mono def" style="font-size:11px;opacity:.6">'+where+'</span></div>'
      + '<div class="hz-meta">'+meta.join('<span class="hz-sep">·</span>')+'</div>'
      + '<div class="hz-end">'+hzStatusLabel(s.status)+restartBtn+'</div>'
      + '</div>';
  }
  function hzTierCard(t){
    var up=t.services.filter(function(s){return s.status==="UP";}).length;
    return '<details class="api-module" open><summary class="api-mhead">'
      + '<span class="api-mname">'+esc(t.tier)+'</span>'
      + '<span class="api-mmeta">'+up+'/'+t.services.length+' up</span></summary>'
      + '<div class="api-mlist" style="padding:2px 0">'+ t.services.map(hzServiceRow).join("") +'</div></details>';
  }
  function renderHealth(){
    var d=_healthData; if(!d) return;
    var body=document.getElementById("hz-body"); if(!body) return;
    var cnt=document.getElementById("hz-count");
    if(cnt) cnt.textContent="("+d.up+" up"+(d.degraded?" · "+d.degraded+" degraded":"")+(d.down?" · "+d.down+" down":"")+" of "+d.total+")";
    var gen=document.getElementById("hz-gen"); if(gen) gen.textContent=d.generated_at?("checked "+d.generated_at):"";
    var rn=document.getElementById("hz-restart-note");
    if(rn) rn.innerHTML = d.restart_enabled
      ? 'Restart bounces the shared middleware (all modules together).'
      : '<span style="color:var(--amber)">Restart is disabled</span> (liveliness only).';
    body.innerHTML = (d.tiers||[]).map(hzTierCard).join("") || '<div class="card"><div class="def">No services.</div></div>';
  }
  function loadHealth(){
    var body=document.getElementById("hz-body");
    if(body && !_healthData) body.innerHTML='<div class="card"><div class="def">probing services…</div></div>';
    return fetch(API+"/services",{cache:"no-store"}).then(function(r){return r.json();})
      .then(function(d){ _healthData=d; renderHealth(); })
      .catch(function(e){ if(body) body.innerHTML='<div class="card"><span style="color:#ef4444">Failed: '+esc(e.message)+'</span></div>'; });
  }
  function hzSetStatus(msg,color){ var el=document.getElementById("hz-status"); if(el){ el.textContent=msg||""; el.style.color=color||"var(--ink-2)"; } }
  function hzRestart(key,name,note){
    var msg="Restart "+name+"?";
    if(note) msg+="\n\n"+note;
    if(!window.confirm(msg)) return;
    _healthBusy=key; renderHealth();
    hzSetStatus("Restarting "+name+"…","var(--amber)");
    fetch(API+"/services/restart",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({service:key})})
      .then(function(r){ return r.json().then(function(j){ return {ok:r.ok,j:j}; }); })
      .then(function(res){
        _healthBusy="";
        if(!res.ok){ hzSetStatus("Restart failed: "+esc((res.j&&res.j.detail)||"error"),"#ef4444"); renderHealth(); return; }
        hzSetStatus((res.j.detail||name+" restarted")+" — re-probing in a few seconds…","var(--good)");
        // Give the service time to come back, then re-probe (a couple of times for slow starts).
        setTimeout(loadHealth, 6000);
        setTimeout(loadHealth, 20000);
      })
      .catch(function(e){ _healthBusy=""; hzSetStatus("Restart failed: "+esc(e.message),"#ef4444"); renderHealth(); });
  }
  function healthActive(){ var s=document.getElementById("panel-__health__"); return s&&s.classList.contains("active"); }
  function initHealth(){
    if(!_healthInit){
      document.addEventListener("click",function(e){
        if(e.target&&e.target.id==="hz-refresh"){ hzSetStatus(""); loadHealth(); }
        var b=e.target&&e.target.closest?e.target.closest(".hz-restart"):null;
        if(b){ hzRestart(b.getAttribute("data-svc"), b.getAttribute("data-name"), b.getAttribute("data-note")); }
      });
      // Auto-refresh while the Health tab is the one on screen (cheap; localhost probes).
      _healthTimer=setInterval(function(){ if(healthActive()&&!_healthBusy) loadHealth(); }, 20000);
      _healthInit=true;
    }
    loadHealth();
  }

  // ── Calendar tab (data-driven budget-cycle calendar for the widget's workflow hints) ──
  // Each entry is plain data (name · app · months · enabled · hints[]). During an active window the
  // widget leads its suggestion balloons with that entry's hints; each hint's `send` MUST be a
  // phrasing the flow trigger recognises so a tap opens the REAL guided flow.
  var _seasonsFederal = [];
  function seasonsSectionHTML(){
    return '<section class="admin-section" data-tab="__seasons__" role="tabpanel" id="panel-__seasons__" aria-labelledby="tab-__seasons__" tabindex="0">'
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Budget-cycle calendar <span id="sn-active" class="key"></span></span>'
      +'<span class="btns">'
      +'<button id="sn-reload" class="btn" style="padding:5px 11px">Reload</button>'
      +'<button id="sn-federal" class="btn" style="padding:5px 11px">Load federal seed</button>'
      +'<button id="sn-reset" class="btn" style="padding:5px 11px">Reset to seed</button>'
      +'<button id="sn-save" class="btn primary">Save</button></span></div>'
      +'<div class="desc" style="margin-top:4px">During an entry’s active months the widget leads its suggestion balloons with that entry’s workflow hints. '
      +'Each hint’s <span class="mono">send</span> must be a phrasing the flow trigger recognises (e.g. <span class="mono">generate a formulation baseline</span>) so a tap opens the real guided flow. '
      +'Turn the whole feature on/off under <b>Calendar hints</b> in Settings.</div>'
      +'<div class="def" style="margin-top:6px">A calendar entry = <span class="mono">{"name","app"(code or null=any),"months"("3-10"/"11-2"/"3,4,5"),"enabled",hints:[{"label","send"}]}</span></div>'
      +'<textarea id="sn-json" spellcheck="false" style="width:100%;min-height:340px;margin-top:10px;font-family:var(--mono,monospace);font-size:13px;line-height:1.5;padding:12px;border:1px solid var(--line);border-radius:10px;background:var(--bg,#fff);color:var(--fg,#111);resize:vertical">loading…</textarea>'
      +'<div style="display:flex;gap:10px;align-items:center;margin-top:8px"><span id="sn-status" role="status" aria-live="polite" style="font-size:13px"></span></div></div>'
      +'<div class="card"><div class="top"><span class="lbl">Federal-calendar seed</span></div>'
      +'<div class="desc">The built-in default (read-only). “Load federal seed” copies it into the editor above; “Reset to seed” discards all overrides and reverts to it.</div>'
      +'<pre id="sn-seed" class="mono" style="margin-top:10px;max-height:220px;overflow:auto;font-size:12px;background:var(--wash,#f6f7f9);padding:12px;border-radius:9px">loading…</pre></div></section>';
  }
  function _snSetStatus(msg,ok){ var s=document.getElementById("sn-status"); if(s){ s.textContent=msg||""; s.style.color=ok===false?"#b91c1c":(ok?"var(--good)":"var(--ink-2)"); } }
  function renderSeasons(d){
    d=d||{};
    _seasonsFederal=d.federal_calendar||[];
    var ta=document.getElementById("sn-json"); if(ta) ta.value=JSON.stringify(d.seasons||[],null,2);
    var seed=document.getElementById("sn-seed"); if(seed) seed.textContent=JSON.stringify(_seasonsFederal,null,2);
    var act=document.getElementById("sn-active");
    if(act) act.textContent=d.active?("active now: "+d.active):"none active now";
    _snSetStatus("");
  }
  function loadSeasons(){
    fetch(API+"/seasons",{cache:"no-store"}).then(function(r){return r.json();}).then(renderSeasons)
      .catch(function(e){ var ta=document.getElementById("sn-json"); if(ta) ta.value=""; _snSetStatus("Load failed: "+e.message,false); });
  }
  function saveSeasons(){
    var ta=document.getElementById("sn-json"); if(!ta) return;
    var parsed;
    try { parsed=JSON.parse(ta.value); }
    catch(e){ _snSetStatus("Invalid JSON: "+e.message,false); return; }
    if(!Array.isArray(parsed)){ _snSetStatus("Expected a JSON array of calendar entries.",false); return; }
    _snSetStatus("saving…");
    fetch(API+"/seasons",{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({seasons:parsed})})
      .then(function(r){return r.json();}).then(function(d){
        var n=(d.seasons||[]).length;
        var ta2=document.getElementById("sn-json"); if(ta2) ta2.value=JSON.stringify(d.seasons||[],null,2);
        _snSetStatus("Saved "+n+" calendar entr"+(n===1?"y":"ies")+".",true);
      }).catch(function(e){ _snSetStatus("Save failed: "+e.message,false); });
  }
  function initSeasons(){
    var r=document.getElementById("sn-reload"); if(r) r.addEventListener("click",loadSeasons);
    var s=document.getElementById("sn-save"); if(s) s.addEventListener("click",saveSeasons);
    var f=document.getElementById("sn-federal"); if(f) f.addEventListener("click",function(){
      var ta=document.getElementById("sn-json"); if(ta){ ta.value=JSON.stringify(_seasonsFederal,null,2); _snSetStatus("Federal seed loaded into editor — press Save to apply."); }
    });
    var rs=document.getElementById("sn-reset"); if(rs) rs.addEventListener("click",function(){
      if(!confirm("Discard all calendar overrides and revert to the built-in federal calendar?")) return;
      _snSetStatus("resetting…");
      fetch(API+"/seasons",{method:"DELETE"}).then(function(r){return r.json();}).then(function(d){
        var ta=document.getElementById("sn-json"); if(ta) ta.value=JSON.stringify(d.seasons||[],null,2);
        _snSetStatus("Reset to federal seed.",true);
      }).catch(function(e){ _snSetStatus("Reset failed: "+e.message,false); });
    });
    loadSeasons();
  }

  function apiSectionHTML(){
    return '<section class="admin-section" data-tab="__api__" role="tabpanel" id="panel-__api__" aria-labelledby="tab-__api__" tabindex="0">'
      +'<div class="card" style="margin-bottom:14px"><div class="top">'
      +'<span class="lbl">API reference <span id="api-count" class="key"></span></span>'
      +'<span class="btns"><span id="api-gen" class="def" style="font-size:11px;opacity:.55"></span>'
      +'<button id="api-refresh" class="btn" style="padding:5px 11px">Refresh</button></span></div>'
      +'<div class="def" style="margin-top:4px">Every tool the agent can call, grouped by the application module that owns it. '
      +'<span style="color:var(--good)">Reads</span> are safe lookups; <span style="color:var(--amber)">writes</span> change data.</div>'
      +'<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:12px;align-items:center">'
      +'<input id="api-q" type="search" placeholder="Search tools, descriptions, parameters…" autocomplete="off" '
      +'style="flex:1;min-width:220px;padding:9px 12px;border:1px solid var(--line);border-radius:9px;background:var(--panel);color:inherit;font-size:13px">'
      +'<div class="btns" role="group" aria-label="Filter by type">'
      +'<button type="button" class="btn api-rw active" data-rw="all" style="padding:6px 12px">All</button>'
      +'<button type="button" class="btn api-rw" data-rw="read" style="padding:6px 12px">Reads</button>'
      +'<button type="button" class="btn api-rw" data-rw="write" style="padding:6px 12px">Writes</button>'
      +'</div></div></div>'
      +'<div id="api-body">loading…</div></section>';
  }
  function apiMethodBadge(m){
    m=(m||"").toUpperCase();
    var map={GET:["#0369a1","#e0f2fe"],POST:["#15803d","#dcfce7"],PUT:["#b45309","var(--amber-wash)"],DELETE:["#b91c1c","#fdeaea"],PATCH:["#7c3aed","#f3e8ff"]};
    var c=map[m]||["#475569","#eef2f7"];
    return '<span class="api-meth" style="color:'+c[0]+';background:'+c[1]+'">'+esc(m||"—")+'</span>';
  }
  function apiRiskPill(r){
    r=(r||"MEDIUM").toUpperCase();
    if(r==="LOW"||r==="MEDIUM") return '';
    var c=r==="CRITICAL"?["#b91c1c","#fdeaea"]:["#b45309","var(--amber-wash)"];
    return '<span class="pill" style="color:'+c[0]+';background:'+c[1]+';border-color:'+c[0]+'44">'+esc(r.charAt(0)+r.slice(1).toLowerCase())+' risk</span>';
  }
  function apiToolRow(t){
    var rw = t.mutation
      ? '<span class="pill" style="background:var(--amber-wash);color:var(--amber);border-color:#f3ddc0">write</span>'
      : '<span class="pill" style="background:var(--good-wash);color:var(--good);border-color:#b6e3c4">read</span>';
    var confirm = t.confirm ? '<span class="pill" style="background:#fdeaea;color:#b91c1c;border-color:#f3c0c0">confirm</span>' : '';
    var params = t.params||[];
    var pc = params.length ? params.length+' param'+(params.length>1?'s':'') : 'no params';
    var ptable = params.length
      ? '<table class="api-params"><thead><tr><th>Parameter</th><th>Type</th><th>Req</th><th>Description</th></tr></thead><tbody>'
        + params.map(function(p){
            var en = (p.enum && p.enum.length) ? '<div class="def" style="font-size:11px;opacity:.7;margin-top:2px">'+p.enum.slice(0,8).map(esc).join(" · ")+(p.enum.length>8?' …':'')+'</div>' : '';
            return '<tr><td class="mono">'+esc(p.name)+'</td><td class="mono" style="opacity:.7">'+esc(p.type)+'</td>'
              +'<td>'+(p.required?'<span style="color:#b91c1c;font-weight:700">yes</span>':'<span style="opacity:.4">—</span>')+'</td>'
              +'<td>'+esc(p.description||'—')+en+'</td></tr>';
          }).join("")
        + '</tbody></table>'
      : '<div class="def" style="padding:6px 2px">This tool takes no parameters.</div>';
    return '<details class="api-tool"><summary>'
      + apiMethodBadge(t.method)
      + '<span class="mono api-tname">'+esc(t.name)+'</span>'
      + '<span class="api-flags">'+rw+apiRiskPill(t.risk)+confirm+'</span>'
      + '<span class="api-desc def">'+esc(t.description||'')+'</span>'
      + '<span class="api-pc def">'+pc+'</span>'
      + '</summary><div class="api-tbody">'+ptable+'</div></details>';
  }
  function apiModuleCard(m, open){
    return '<details class="api-module"'+(open?' open':'')+'><summary class="api-mhead">'
      + '<span class="api-mname">'+esc(m.application)+'</span>'
      + '<span class="mono def" style="font-size:11px">'+esc(m.serviceCode)+'</span>'
      + '<span class="api-mmeta">'+m.count+' tools · <b style="color:var(--good)">'+m.reads+'</b> read · <b style="color:var(--amber)">'+m.writes+'</b> write</span>'
      + '</summary><div class="api-mlist">'+ m.tools.map(apiToolRow).join("") +'</div></details>';
  }
  function apiMatch(t,q){
    if(!q) return true; q=q.toLowerCase();
    if(t.name.toLowerCase().indexOf(q)>=0) return true;
    if((t.description||"").toLowerCase().indexOf(q)>=0) return true;
    return (t.params||[]).some(function(p){return (p.name||"").toLowerCase().indexOf(q)>=0;});
  }
  function renderApi(){
    var d=_apiData; if(!d) return;
    var body=document.getElementById("api-body"); if(!body) return;
    var cnt=document.getElementById("api-count"); if(cnt) cnt.textContent="("+d.total+" tools · "+((d.modules||[]).length)+" modules)";
    var gen=document.getElementById("api-gen"); if(gen) gen.textContent=d.generated_at?("loaded "+d.generated_at):"";
    function filt(list){ return (list||[]).filter(function(t){
      if(_apiRW==="read" && t.mutation) return false;
      if(_apiRW==="write" && !t.mutation) return false;
      return apiMatch(t,_apiQuery); }); }
    var anyOpen=!!(_apiQuery||_apiRW!=="all"), html="";
    (d.modules||[]).forEach(function(m){
      var tools=filt(m.tools); if(!tools.length) return;
      html += apiModuleCard({application:m.application,serviceCode:m.serviceCode,count:tools.length,
        reads:tools.filter(function(x){return !x.mutation;}).length,
        writes:tools.filter(function(x){return x.mutation;}).length, tools:tools}, anyOpen);
    });
    var ung=filt(d.ungrouped||[]);
    if(ung.length) html += apiModuleCard({application:"Unmapped tools",serviceCode:"no module resolved",count:ung.length,
      reads:ung.filter(function(x){return !x.mutation;}).length, writes:ung.filter(function(x){return x.mutation;}).length, tools:ung}, anyOpen);
    if(!d.grouped && !(d.modules||[]).length && (d.ungrouped||[]).length)
      html = '<div class="card" style="margin-bottom:12px"><div class="def">Module grouping warms after one authenticated chat turn — showing all tools together until then.</div></div>' + html;
    body.innerHTML = html || '<div class="card"><div class="def">No tools match your filter.</div></div>';
  }
  function loadApi(){
    var body=document.getElementById("api-body"); if(body) body.innerHTML='<div class="card"><div class="def">loading…</div></div>';
    fetch(API+"/api-catalog",{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){ _apiData=d; renderApi(); })
      .catch(function(e){ if(body) body.innerHTML='<div class="card"><span style="color:#b91c1c">Failed: '+esc(e.message)+'</span></div>'; });
  }
  function initApi(){
    if(!_apiInit){
      document.addEventListener("input",function(e){ if(e.target&&e.target.id==="api-q"){ _apiQuery=(e.target.value||"").trim(); renderApi(); } });
      document.addEventListener("click",function(e){
        var b=e.target&&e.target.closest?e.target.closest(".api-rw"):null;
        if(b){ _apiRW=b.getAttribute("data-rw");
          Array.prototype.forEach.call(document.querySelectorAll(".api-rw"),function(x){x.classList.toggle("active",x===b);});
          renderApi(); }
        if(e.target&&e.target.id==="api-refresh") loadApi();
      });
      _apiInit=true;
    }
    loadApi();
  }

  function docsSectionHTML(){
    return '<section class="admin-section" data-tab="__docs__" role="tabpanel" id="panel-__docs__" aria-labelledby="tab-__docs__" tabindex="0">'
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Architecture</span>'
      +'<span class="btns"><a id="dc-diagram" href="#" target="_blank" rel="noopener" class="btn" style="padding:5px 11px">Open full diagram ↗</a></span></div>'
      +'<div id="dc-arch" class="def" style="margin-top:10px">loading…</div></div>'
      +'<div class="card" style="margin-bottom:14px"><div class="top"><span class="lbl">Capabilities <span id="dc-count" class="key"></span></span>'
      +'<button id="dc-refresh" class="btn" style="padding:5px 11px">Refresh</button></div>'
      +'<div id="dc-skills" style="margin-top:10px">loading…</div></div>'
      +'<div class="cards" style="margin-bottom:14px">'
      +'<div class="card"><div class="lbl">Questions it answers directly</div><div id="dc-intents" class="def" style="margin-top:8px"></div></div>'
      +'<div class="card"><div class="lbl">Guided flows</div><div id="dc-flows" class="def" style="margin-top:8px"></div></div>'
      +'</div></section>';
  }
  function pill(txt, cls){ return '<span class="pill'+(cls?" "+cls:"")+'">'+esc(txt)+'</span>'; }
  function renderDocs(d){
    d=d||{};
    var da=document.getElementById("dc-diagram"); if(da && d.diagram_url) da.href=d.diagram_url;
    // architecture — layered flow, each layer an arrow into the next
    var arch=document.getElementById("dc-arch"); if(arch) arch.innerHTML=archSvg();
    // capabilities — one row per skill
    var sk=document.getElementById("dc-skills"), sc=document.getElementById("dc-count");
    var skills=d.skills||[]; if(sc) sc.textContent="("+skills.length+")";
    if(sk) sk.innerHTML='<div class="cards">'+ (skills.map(function(s){
      return '<div class="card">'
        +'<div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">'
        +'<b style="font-size:14px;text-transform:capitalize">'+esc(s.summary)+'</b>'
        +'<span class="pill" style="'+(s.mutation
            ?'background:var(--amber-wash);color:var(--amber);border-color:#f3ddc0'
            :'background:var(--good-wash);color:var(--good);border-color:#b6e3c4')+'">'+(s.mutation?'writes':'read')+'</span>'
        +(s.custom?pill("custom"):"")
        +'</div>'
        +'<div class="def" style="margin-top:7px">'+(s.examples||[]).slice(0,4).map(function(e){return '<span class="pill" style="margin:2px 4px 0 0">'+esc(e)+'</span>';}).join("")+'</div>'
        +((s.needs&&s.needs.length)?'<div class="def" style="margin-top:6px">needs '+s.needs.map(esc).join(" · ")+'</div>':'')
        +'<div class="def mono" style="margin-top:6px;opacity:.6;font-size:11px">'+esc(s.tool)+'</div></div>';
    }).join("") || '<div class="def">No skills registered.</div>') +'</div>';
    var it=document.getElementById("dc-intents");
    if(it) it.innerHTML=(d.intents||[]).map(function(x){return '<div style="padding:3px 0"><b>'+esc(x[0])+'</b> <span class="def">— '+esc(x[1])+'</span></div>';}).join("");
    var fl=document.getElementById("dc-flows");
    if(fl) fl.innerHTML=(d.flows||[]).map(function(x){return '<div style="padding:3px 0"><b>'+esc(x[0])+'</b> <span class="def">— '+esc(x[1])+'</span></div>';}).join("");
  }
  function loadDocs(){
    fetch(API+"/docs",{cache:"no-store"}).then(function(r){return r.json();}).then(renderDocs)
      .catch(function(e){ var s=document.getElementById("dc-skills"); if(s) s.innerHTML='<span style="color:#b91c1c">Failed: '+esc(e.message)+'</span>'; });
  }
  function initDocs(){
    var b=document.getElementById("dc-refresh"); if(b) b.addEventListener("click",loadDocs);
    loadDocs();
  }

  // ── Audit tab (governance / intrusion trail: who · from where · what) ──
  function auditSectionHTML(){
    return '<section class="admin-section" data-tab="__audit__" role="tabpanel" id="panel-__audit__" aria-labelledby="tab-__audit__" tabindex="0">'
      +'<div class="card"><div class="top"><span class="lbl">Audit trail <span id="au-count" class="key"></span></span>'
      +'<span class="btns">'
      +'<label class="switch" style="gap:6px"><input type="checkbox" id="au-susp" aria-label="Suspicious only"><span class="track" aria-hidden="true"><span class="knob"></span></span><span class="state" style="font-size:12px">suspicious</span></label>'
      +'<label class="switch" style="gap:6px"><input type="checkbox" id="au-mut" aria-label="Mutations only"><span class="track" aria-hidden="true"><span class="knob"></span></span><span class="state" style="font-size:12px">writes</span></label>'
      +'<button id="au-refresh" class="btn" style="padding:5px 11px">Refresh</button></span></div>'
      +'<div class="def" style="margin-top:4px">Who fired each request, from where, in which application &amp; role — restart-durable.</div>'
      +'<div id="au-list" style="margin-top:10px;max-height:66vh;overflow:auto">loading…</div></div></section>';
  }
  function riskBadge(e){
    var lvl=e.risk_level||"low", sc=e.risk_score||0;
    if(lvl==="low") return '<span class="pill" style="opacity:.6">risk '+sc+'</span>';
    var col=lvl==="high"?"#b91c1c":"#b45309", bg=lvl==="high"?"#fdeaea":"var(--amber-wash)";
    return '<span class="pill" style="background:'+bg+';color:'+col+';border-color:'+col+'66;font-weight:700">'+(lvl==="high"?"⛔":"⚠")+' risk '+sc+' · '+esc(lvl)+'</span>';
  }
  function _auditHeaders(h){
    if(!h) return "";
    var absent = h.selected_app_hdr===false;
    var chip = absent
      ? '<span class="pill" style="background:#fdeaea;color:#b91c1c;border-color:#f3c0c0">X-Selected-App ABSENT</span>'
      : '<span class="pill" style="background:var(--good-wash);color:var(--good);border-color:#b6e3c4">X-Selected-App present</span>';
    var src = '<span class="pill">app via '+esc(h.app_source||'—')+(h.app_code?' · '+esc(h.app_code):'')+'</span>';
    var carried=h.carried||{}, secrets=h.secrets||{};
    var rows=Object.keys(carried).map(function(k){
      return '<tr><td class="mono">'+esc(k)+'</td><td class="mono" style="opacity:.8;word-break:break-all">'+esc(carried[k])+'</td></tr>';}).join("");
    var srows=Object.keys(secrets).map(function(k){
      var v=secrets[k], ok=/^present/.test(v);
      return '<tr><td class="mono">'+esc(k)+'</td><td class="mono" style="color:'+(ok?'var(--good)':'#b91c1c')+'">'+esc(v)+'</td></tr>';}).join("");
    return '<details class="au-hdr" style="margin-top:6px"><summary style="cursor:pointer;font-size:12px;color:var(--ink-2);list-style:none">🧭 Request context &nbsp;'+chip+' &nbsp;'+src+'</summary>'
      +'<table class="api-params" style="margin-top:7px"><thead><tr><th>Header carried</th><th>Value</th></tr></thead><tbody>'
      +(rows||'<tr><td colspan="2" class="def">no routing headers captured</td></tr>')
      +(srows?'<tr><td colspan="2" class="def" style="padding-top:9px;font-size:10.5px;text-transform:uppercase;letter-spacing:.04em">credential headers — presence only</td></tr>'+srows:'')
      +'</tbody></table>'
      +'<div class="def" style="font-size:11px;margin-top:6px">scope='+esc(h.scope||'—')+' · '+((h.header_names||[]).length)+' headers on the request</div>'
      +'</details>';
  }
  function auditRow(e){
    var reasons=(e.risk_reasons&&e.risk_reasons.length)?e.risk_reasons.map(function(f){
      var hi=e.risk_level==="high"; var col=hi?"#b91c1c":"#b45309";
      return '<span class="pill" style="background:'+(hi?"#fdeaea":"var(--amber-wash)")+';color:'+col+';border-color:'+col+'55">'+esc(f)+'</span>';
    }).join(" "):"";
    var muts=(e.mutations&&e.mutations.length)?e.mutations.map(function(m){return '<span class="pill" style="background:var(--amber-wash);color:var(--amber);border-color:#f3ddc0">'+esc(m)+'</span>';}).join(" "):"";
    var meta=[e.ts?'<span class="mono">'+esc(e.ts)+'</span>':'',
      '👤 <b>'+esc(e.user||"—")+'</b>'+(e.client_ip?' @<span class="mono">'+esc(e.client_ip)+'</span>':''),
      (e.browser||e.os)?esc((e.browser||"?")+" · "+(e.os||"?")):'',
      e.origin?'origin <span class="mono">'+esc(e.origin)+'</span>':'',
      e.app?('📱 '+esc(e.app)):'', e.role?('🎭 '+esc(e.role)):'',
      e.answered_by?esc(e.answered_by):''].filter(Boolean).join('<span style="opacity:.4">·</span>');
    return '<div class="turn'+(e.risk_level==="high"?' err':'')+'">'
      +'<div class="q" style="display:flex;gap:8px;align-items:baseline;flex-wrap:wrap">'+riskBadge(e)+'<span>'+(e.question?esc(e.question):'<span class="def">(no prompt)</span>')+'</span></div>'
      +(reasons?'<div style="margin-top:5px">'+reasons+'</div>':'')
      +(muts?'<div style="margin-top:4px">'+muts+'</div>':'')
      +'<div class="meta">'+meta+'</div>'
      +_auditHeaders(e.headers)+'</div>';
  }
  function loadAudit(){
    var el=document.getElementById("au-list"); if(!el) return;
    var qs="?limit=200"+((document.getElementById("au-susp")||{}).checked?"&suspicious_only=1":"")+((document.getElementById("au-mut")||{}).checked?"&mutations_only=1":"");
    fetch(API+"/audit"+qs,{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){
      var es=d.entries||[]; var c=document.getElementById("au-count");
      if(c) c.textContent="("+es.length+(d.high?" · "+d.high+" high":"")+(d.medium?" · "+d.medium+" med":"")+")";
      el.innerHTML = es.length ? es.map(auditRow).join("") : '<div class="def" style="padding:12px 2px">No audit entries.</div>';
    }).catch(function(e){ el.innerHTML='<span style="color:#b91c1c">Failed: '+esc(e.message)+'</span>'; });
  }
  function initAudit(){
    var b=document.getElementById("au-refresh"); if(b) b.addEventListener("click",loadAudit);
    var s=document.getElementById("au-susp"); if(s) s.addEventListener("change",loadAudit);
    var m=document.getElementById("au-mut"); if(m) m.addEventListener("change",loadAudit);
    loadAudit();
  }

  // ── Logs tab (recent in-memory logs) ──
  function logsSectionHTML(){
    return '<section class="admin-section" data-tab="__logs__" role="tabpanel" id="panel-__logs__" aria-labelledby="tab-__logs__" tabindex="0">'
      +'<div class="card"><div class="top"><span class="lbl">Recent logs</span>'
      +'<span class="btns"><select id="lg-filter" aria-label="Filter logs by event type" style="font:inherit;font-size:13px;padding:6px 9px;border:1px solid var(--line);border-radius:8px">'
      +'<option value="">all</option><option value="turn_summary">turn_summary</option><option value="chat_prompt">chat_prompt</option>'
      +'<option value="turn_step">turn_step</option><option value="__err">errors</option></select>'
      +'<label class="switch" style="gap:6px"><input type="checkbox" id="lg-auto" aria-label="Auto-refresh logs"><span class="track" aria-hidden="true"><span class="knob"></span></span><span class="state" style="font-size:12px">auto</span></label>'
      +'<button id="lg-refresh" class="btn" style="padding:5px 11px">Refresh</button></span></div>'
      +'<div id="lg-list" class="def" style="margin-top:10px;max-height:60vh;overflow:auto">loading…</div></div></section>';
  }
  function fmtFields(f){
    if(f.event==="turn_summary") return "total="+ms(f.total_ms)+" retrieval="+ms(f.retrieval_ms)+" llm="+ms(f.llm_ms)+" tools="+ms(f.tools_ms)+" iters="+(f.iterations!=null?f.iterations:"?")+" tok="+num(f.prompt_tokens)+"/"+num(f.completion_tokens)+(f.tools_used?" "+JSON.stringify(f.tools_used):"");
    var skip={event:1,step:1,request_id:1,session_id:1,user_id:1,agent:1,func:1};
    return Object.keys(f).filter(function(k){return !skip[k];}).map(function(k){return k+"="+(typeof f[k]==="object"?JSON.stringify(f[k]):f[k]);}).join(" ");
  }
  function loadLogs(){
    var el=document.getElementById("lg-list"); if(!el) return;
    var f=document.getElementById("lg-filter").value;
    var q="?limit=200"; if(f==="__err") q+="&level=ERROR"; else if(f) q+="&event="+encodeURIComponent(f);
    fetch(API+"/logs"+q,{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){
      var rows=(d.logs||[]).map(function(r){
        var lc=r.level==="ERROR"?"#b91c1c":(r.level==="WARNING"?"var(--amber)":"var(--ink-2)");
        var extra=fmtFields(r.fields||{});
        return '<div style="border-top:1px solid var(--line);padding:6px 2px;font-size:12.5px">'
          +'<span class="mono" style="color:var(--ink-2)">'+esc(r.ts)+'</span> '
          +'<span class="mono" style="color:'+lc+'">'+esc(r.level)+'</span> '
          +'<span class="mono" style="color:var(--accent)">'+esc(r.logger)+'</span> '
          +esc(r.msg)
          +(extra?'<div class="mono" style="color:var(--ink-2);margin-left:12px">'+esc(extra)+'</div>':'')+'</div>';
      }).join("");
      el.innerHTML = rows || "No logs captured yet.";
    }).catch(function(e){ el.innerHTML='<span style="color:#b91c1c">Failed: '+esc(e.message)+'</span>'; });
  }
  var _lgTimer=null;
  function initLogs(){
    var b=document.getElementById("lg-refresh"); if(!b) return;
    b.addEventListener("click",loadLogs);
    document.getElementById("lg-filter").addEventListener("change",loadLogs);
    document.getElementById("lg-auto").addEventListener("change",function(){
      if(_lgTimer){clearInterval(_lgTimer);_lgTimer=null;}
      if(this.checked){ _lgTimer=setInterval(loadLogs,4000); loadLogs(); }
    });
    loadLogs();
  }

  function load(){
    setStatus("loading…","");
    fetch(API+"/config",{headers:{Accept:"application/json"},cache:"no-store"})
      .then(function(r){ if(!r.ok) throw new Error("HTTP "+r.status); return r.json(); })
      .then(function(d){ params = d.params||[]; pending={}; render(); markDirty(); setStatus("",""); })
      .catch(function(e){ setStatus("Failed to load: "+e.message,"err"); });
  }

  btnSave.addEventListener("click", function(){
    if(!Object.keys(pending).length) return;
    btnSave.disabled=true; setStatus("saving…","");
    fetch(API+"/config",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({updates:pending})})
      .then(function(r){ if(!r.ok) throw new Error("HTTP "+r.status); return r.json(); })
      .then(function(d){ params=d.params||[]; pending={}; render(); setStatus("Saved ✓","ok"); setTimeout(function(){setStatus("","");},2500); })
      .catch(function(e){ setStatus("Save failed: "+e.message,"err"); btnSave.disabled=false; });
  });

  btnReset.addEventListener("click", function(){
    if(!confirm("Reset ALL parameters to their .env defaults?")) return;
    setStatus("resetting…","");
    fetch(API+"/config/reset",{method:"POST"})
      .then(function(r){ if(!r.ok) throw new Error("HTTP "+r.status); return r.json(); })
      .then(function(d){ params=d.params||[]; pending={}; render(); setStatus("Reset to defaults ✓","ok"); setTimeout(function(){setStatus("","");},2500); })
      .catch(function(e){ setStatus("Reset failed: "+e.message,"err"); });
  });

  load();
})();
