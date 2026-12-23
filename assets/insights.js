const $ = (s,r=document)=>r.querySelector(s);
const el=(t,c)=>{const e=document.createElement(t);if(c)e.className=c;return e;};
// Used for both element content and attribute values, so quotes are escaped as well.
const esc = s => String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
async function api(p){const r=await fetch(p);const j=await r.json();if(!j.ok)throw new Error(j.error||'error');return j.data;}
async function apiPost(p,body={}){const r=await fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});return r.json();}
function fmtTs(ts){return new Date(ts*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'});}

function insModStackEl(parent){
  const stack=el('div','ins-mod-stack');
  parent.innerHTML='';
  parent.append(stack);
  return stack;
}
function appendInsMod(stack,opts){
  const variant=opts.variant||'';
  const mod=el('article','ins-mod'+(variant?' ins-mod--'+variant:''));
  if(opts.id) mod.id=opts.id;
  const hd=el('header','ins-mod-hd');
  hd.innerHTML=`<div class="ins-mod-meta"><h2 class="ins-mod-title">${esc(opts.title||'')}</h2>${opts.desc?`<p class="ins-mod-desc">${opts.desc}</p>`:''}</div>${opts.badge?`<span class="ins-mod-badge">${esc(opts.badge)}</span>`:''}`;
  mod.append(hd);
  const bd=el('div','ins-mod-bd');
  mod.append(bd);
  stack.append(mod);
  return {mod,bd};
}

const INSIGHTS_RETURN_KEY='platform-insights-return';
let CASE_SUITE=new Map();
let activeTab='coverage';

async function loadCaseIndex(){
  try{
    const cat=await api('/api/catalog?lite=1');
    CASE_SUITE=new Map((cat.cases||[]).map(c=>[c.id,c.suite]));
  }catch(e){console.warn('catalog lite',e);}
}

// Core diagnostic entry points stay visible; execution still requires Pack setup.
const allowedTabs=new Set(['env-preflight','validate','history','flaky','inspect','coverage','db-inspection']);
let diagnosticCapabilities=new Set();
function showDiagnosticSetup(tab,capability){
  if(diagnosticCapabilities.has(capability))return false;
  const box=$('#tab-'+tab);box.replaceChildren();
  const heading=el('h2');heading.textContent=tab==='inspect'?'Apifox 巡检':tab==='coverage'?'接口覆盖':'数据库巡检';
  const notice=el('p','ins-empty-state');
  notice.textContent=capability==='contract'
    ? '当前 Pack 尚未接入契约诊断。请在 pack.json 的 diagnostic_capabilities 声明 contract，并提供本项目 APIFOX_PROJECT_ID、APIFOX_ACCESS_TOKEN、PLATFORM_APIFOX_API_BASE、PLATFORM_APIFOX_INDEX、PLATFORM_OAS_BASELINE 与独立数据/报告目录。配置后重启并重新体检；当前未执行巡检。'
    : '当前 Pack 尚未接入数据库诊断。请在 pack.json 的 diagnostic_capabilities 声明 database，并提供本项目 PLATFORM_DB_HOST、PLATFORM_DB_USER、PLATFORM_DB_PASSWORD、PLATFORM_DB_NAME、PLATFORM_SCHEMA_JSON 与独立数据/报告目录。配置后重启并重新体检；当前未执行巡检。';
  const link=el('a');link.href='/docs/onboarding/AGENT_INTEGRATION.md';link.textContent='查看项目接入手册';
  box.append(heading,notice,link);return true;
}
function switchTab(name){
  if(!allowedTabs.has(name))name='validate';
  if(activeTab==='db-inspection'&&name!=='db-inspection') abortDbInspectionStreams();
  if(activeTab==='error-log'&&name!=='error-log') abortErrorLogStream();
  activeTab=name;
  document.querySelectorAll('.ins-tab').forEach(x=>x.classList.toggle('on',x.dataset.tab===name));
  ['env-preflight','inspect','coverage','validate','db-inspection','error-log','history','flaky'].forEach(n=>$('#tab-'+n).style.display=n===name?'':'none');
  if(name==='env-preflight')loadEnvPreflight();
  if(name==='coverage')loadCoverage();
  if(name==='validate')loadValidate();
  if(name==='db-inspection')loadDbInspection();
  if(name==='error-log')loadErrorLogTab();
  if(name==='history')loadHistory();
  if(name==='flaky')loadFlaky();
  if(name==='inspect')renderInspectTab();
  const u=new URL(location.href);
  if(name==='coverage')u.searchParams.delete('tab');
  else u.searchParams.set('tab',name);
  history.replaceState(null,'',u.pathname+u.search);window.WorkspaceShell?.open(location.href,({'inspect':'Apifox 巡检','db-inspection':'数据库巡检','history':'运行历史','coverage':'接口覆盖','validate':'结构体检','env-preflight':'环境预检','flaky':'Flaky 用例','error-log':'异常日志'})[name]||'测试洞察');
}

async function loadValidate(){
  const box=$('#tab-validate');box.innerHTML='<div class="empty">体检中…（静态校验，不执行用例）</div>';
  let v;
  try{v=await api('/api/validate');}catch(e){box.innerHTML=`<div class="empty">${esc(e.message)}</div>`;return;}
  const st=v.stats||{};
  const stack=insModStackEl(box);
  const overview=appendInsMod(stack,{
    title:'CATALOG 结构体检',
    desc:'等价于 <code>python3 scripts/validate_catalog.py</code>，秒级、无需执行用例',
    badge:'静态 · 只读',
    variant:'readonly',
  });
  const stats=el('div','home-stats');
  [
    mkStat('用例总数',st.totalCases||'—',''),
    mkStat('模块 / suite',`${st.modules||'—'} / ${st.suites||'—'}`,''),
    mkStat('结构错误',(v.errors||[]).length,(v.errors||[]).length?'red':'green'),
    mkStat('提示',(v.warnings||[]).length,(v.warnings||[]).length?'amber':'green'),
  ].forEach(x=>stats.append(x));
  overview.bd.append(stats);
  const head=el('div','ins-result-head');
  const okCls=(v.errors||[]).length?'warn':'ok';
  const okTxt=(v.errors||[]).length?`${v.errors.length} 处结构错误待修复`:'结构检查通过（id 唯一 / 字段齐全 / mode 合法 / expect 有 runner）';
  head.innerHTML=`<h3 class="ins-subtitle" style="border:none;padding:0;margin:12px 0 8px">体检结论</h3><span class="ins-status ${okCls}">${esc(okTxt)}</span>`;
  overview.bd.append(head);
  if(!(v.errors||[]).length&&!(v.warnings||[]).length){
    overview.bd.append(Object.assign(el('div','empty'),{textContent:'✓ 无任何结构问题与提示。'}));
    return;
  }
  if((v.errors||[]).length){
    const errMod=appendInsMod(stack,{title:'结构错误',desc:'须修复后才能保证 CATALOG 可用',badge:'须修复',variant:'live'});
    const al=el('div','ins-alerts');
    v.errors.forEach(e=>{const a=el('div','ins-alert warn');a.textContent=e;al.append(a);});
    errMod.bd.append(al);
  }
  if((v.warnings||[]).length){
    const warnMod=appendInsMod(stack,{title:'提示项',desc:'防假绿 / R 地基 / group 规范',badge:'提示',variant:'readonly'});
    const t=el('table','data-table');
    t.innerHTML=`<thead><tr><th>#</th><th>提示</th></tr></thead><tbody>${
      v.warnings.map((w,i)=>`<tr><td class="num muted">${i+1}</td><td>${esc(w)}</td></tr>`).join('')
    }</tbody>`;
    warnMod.bd.append(t);
  }
}

let dbPatrolRunning=false;
let dbPatrolEs=null;
let lastPatrolResult=null;
let dbReportIndex=[];
let dbReportViewRaw=false;
let activeDbReportFile='';

function abortDbInspectionStreams(){
  if(dbPatrolEs){dbPatrolEs.close();dbPatrolEs=null;}
  dbPatrolRunning=false;
}

function clearDbPatrolResult(){
  const wrap=$('#dbPatrolResult');
  if(wrap) wrap.innerHTML='';
}

function updateDbInspectionActionButtons(){
  const patrolBtn=$('#btnRunDbInspection');
  if(!patrolBtn) return;
  patrolBtn.disabled=dbPatrolRunning;
  patrolBtn.textContent=dbPatrolRunning?'巡检中…':(lastPatrolResult?'重新巡检':'开始巡检');
}

function buildDbPatrolProgressHtml(){
  return `<div class="plan-steps" id="dbPatrolProgressWrap">
    <div class="plan-step running" id="dbPatrolProgressStep">
      <span class="status-icon">◌</span><span class="tag" id="dbPatrolProgressTag">读取</span>
      <div class="body">
        <div class="title" id="dbPatrolProgressTitle">正在读取表结构…</div>
        <div class="desc" id="dbPatrolProgressDesc">从数据库读取全量表结构，并与本地缓存 diff</div>
        <div style="margin-top:10px">
          <div id="dbProgressBar" class="bar" style="height:10px;margin-bottom:6px"><i style="width:0%;background:var(--acc)"></i></div>
          <div id="dbProgressText" style="font-size:12px;color:var(--txt)">准备中…</div>
          <div id="dbProgressTable" style="font-size:12px;color:var(--mut);margin-top:4px"></div>
        </div>
      </div>
    </div>
  </div>`;
}

function renderDbInspectionTab(cached){
  const box=$('#tab-db-inspection');
  const stack=insModStackEl(box);

  const intro=appendInsMod(stack,{
    id:'dbInsModIntro',
    title:'数据库结构巡检',
    desc:'读取线上全库表结构，与所选 pack 的 schema 文件对比增删改；有变更时生成 Schema 报告与 Agent 提示',
    badge:'检测 · 只读',
    variant:'readonly',
  });
  intro.bd.innerHTML=`<div class="ins-banner"><div class="split"><div class="col"><b>✓ 按钮负责</b>发现表结构变更、影响面扫描</div><div class="col"><b>→ 接入 Agent 负责</b>按报告修复代码、写入本地 schema 缓存、再跑 SAFE</div></div></div>
    <div class="ins-actions"><button class="btn-sync" id="btnRunDbInspection">开始巡检</button></div>`;
  $('#btnRunDbInspection').onclick=()=>runDbPatrol();
  updateDbInspectionActionButtons();

  const prog=appendInsMod(stack,{
    id:'dbInsModProgress',
    title:'巡检进度',
    desc:'读取表结构并与本地缓存 diff',
    badge:'进行中',
    variant:'ops',
  });
  prog.mod.style.display='none';
  prog.bd.innerHTML=buildDbPatrolProgressHtml();

  const res=appendInsMod(stack,{
    id:'dbInsModResult',
    title:'对比结果',
    desc:'结构变更明细与 Agent 修复提示',
    badge:'结果',
    variant:'readonly',
  });
  const resultWrap=el('div','ins-result');
  resultWrap.id='dbPatrolResult';
  res.bd.append(resultWrap);

  const rep=appendInsMod(stack,{
    id:'dbInsModReport',
    title:'Schema 巡检报告',
    desc:'历史报告 Markdown 渲染',
    badge:'报告',
    variant:'readonly',
  });
  mountDbReportViewer(rep.bd, cached&&cached.impactReportPath?reportFileFromPath(cached.impactReportPath):'');

  if(cached) showDbPatrolResult(cached);
  else resultWrap.innerHTML='<div class="ins-empty-state">暂无巡检记录。点击「开始巡检」读取线上表结构并与本地缓存对比。</div>';
}

function showDbPatrolProgress(){
  const mod=$('#dbInsModProgress');
  if(mod) mod.style.display='';
  const tag=$('#dbPatrolProgressTag');
  const title=$('#dbPatrolProgressTitle');
  const desc=$('#dbPatrolProgressDesc');
  const step=$('#dbPatrolProgressStep');
  if(step) step.className='plan-step running';
  if(tag) tag.textContent='读取';
  if(title) title.textContent='正在读取表结构并对比缓存…';
  if(desc) desc.textContent='从数据库读取全量表结构，并与本地缓存 diff';
  updateDbPatrolProgress({percent:0,current:0,total:0,table:''});
}

function hideDbPatrolProgress(){
  const mod=$('#dbInsModProgress');
  if(mod) mod.style.display='none';
}

function updateDbPatrolProgress(data){
  const progressBar=$('#dbProgressBar i');
  const progressText=$('#dbProgressText');
  const progressTable=$('#dbProgressTable');
  const percent=data&&data.percent!=null?data.percent:0;
  if(progressBar) progressBar.style.width=Math.max(0,Math.min(100,percent))+'%';
  if(data&&data.total){
    if(progressText) progressText.textContent=`${data.current||0}/${data.total}（${percent}%）`;
  }else if(data&&data.message){
    if(progressText) progressText.textContent=data.message;
  }
  if(progressTable){
    progressTable.textContent=data&&data.table?`当前表：${data.table}`:'';
  }
}

function ensureDbPatrolResultWrap(){
  let wrap=$('#dbPatrolResult');
  if(wrap) return wrap;
  renderDbInspectionTab(lastPatrolResult);
  return $('#dbPatrolResult');
}

function showDbPatrolResult(result){
  lastPatrolResult=result;
  const wrap=ensureDbPatrolResultWrap();
  wrap.innerHTML='';
  renderSchemaPatrolResult(result,wrap);
  updateDbInspectionActionButtons();
}

async function loadDbInspection(){
  abortDbInspectionStreams();
  if(showDiagnosticSetup('db-inspection','database'))return;
  const box=$('#tab-db-inspection');
  box.innerHTML='<div class="empty">加载巡检记录…</div>';

  let cached=null;
  try{cached=await api('/api/db-schema/patrol/cache');}catch(e){console.warn('load schema patrol cache fail',e);}

  lastPatrolResult=cached||null;
  renderDbInspectionTab(cached);
  try{
    const preflight=await api('/api/env-preflight');
    const database=(preflight.groups||[]).find(group=>group.id==='database');
    const missing=database&&database.missing||[];
    if(missing.length){
      const notice=el('div','ins-empty-state');
      notice.textContent=`数据库巡检尚未配置：${missing.join('、')}。还需配置数据库名 PLATFORM_DB_NAME 与本项目 schema 路径 PLATFORM_SCHEMA_JSON；请在项目环境文件或 Pack 中提供配置后巡检。`;
      $('#dbInsModIntro .ins-mod-bd')?.prepend(notice);
    }
  }catch(error){console.warn('数据库配置预检失败',error);}
}

async function runDbPatrol(){
  if(dbPatrolRunning) return;
  dbPatrolRunning=true;
  if(!$('#dbInsModIntro')) renderDbInspectionTab(lastPatrolResult);
  updateDbInspectionActionButtons();
  showDbPatrolProgress();
  const resultWrap=ensureDbPatrolResultWrap();
  resultWrap.innerHTML='<div class="ins-empty-state">巡检进行中，完成后在此展示对比结果与 Agent 提示。</div>';

  if(dbPatrolEs){dbPatrolEs.close();dbPatrolEs=null;}
  dbPatrolEs=TestDockSecurity.postEvents('/api/db-schema/patrol-stream');

  dbPatrolEs.onmessage=function(event){
    try{
      const data=JSON.parse(event.data);
      if(data.type==='progress'){
        updateDbPatrolProgress(data);
      }else if(data.type==='complete'){
        dbPatrolEs.close();dbPatrolEs=null;
        dbPatrolRunning=false;
        hideDbPatrolProgress();
        const result=data.result;
        showDbPatrolResult(result);
        initDbReportViewer(result.impactReportPath?reportFileFromPath(result.impactReportPath):'');
        updateDbInspectionActionButtons();
      }else if(data.type==='error'){
        dbPatrolEs.close();dbPatrolEs=null;
        dbPatrolRunning=false;
        hideDbPatrolProgress();
        resultWrap.innerHTML=`<div class="empty">巡检失败：${esc(data.error||'未知错误')}</div>`;
        updateDbInspectionActionButtons();
      }
    }catch(e){console.error('parse event error',e);}
  };

  dbPatrolEs.onerror=function(err){
    console.error('Inspection stream error',err);
    if(dbPatrolEs){dbPatrolEs.close();dbPatrolEs=null;}
    dbPatrolRunning=false;
    hideDbPatrolProgress();
    resultWrap.innerHTML='<div class="empty">巡检失败：连接中断</div>';
    updateDbInspectionActionButtons();
  };
}

function fmtColChange(ch){
  if(ch.indexOnly) return '仅索引';
  const parts=[];
  const b=ch.before||{}; const a=ch.after||{};
  if(b.type!==a.type) parts.push(`类型 ${b.type} → ${a.type}`);
  if(b.nullable!==a.nullable) parts.push(`可空 ${b.nullable} → ${a.nullable}`);
  if(String(b.default)!==String(a.default)) parts.push(`默认 ${b.default??'NULL'} → ${a.default??'NULL'}`);
  if(b.extra!==a.extra) parts.push(`extra ${b.extra||'—'} → ${a.extra||'—'}`);
  if(b.key!==a.key) parts.push(`键 ${b.key||'—'} → ${a.key||'—'}`);
  return parts.join(' · ')||'结构变更';
}

function renderSchemaPatrolResult(result,target){
  const box=target||$('#dbPatrolResult')||$('#tab-db-inspection');
  if(!box) return;
  const diff=result.diff||{};
  const newN=(diff.new_tables||[]).length;
  const remN=(diff.removed_tables||[]).length;
  const modN=(diff.modified_tables||[]).length;
  const sameN=(diff.unchanged_tables||[]).length;

  const stats=el('div','home-stats');
  [
    mkStat('线上表数',result.total_tables||0,''),
    mkStat('缓存表数',result.cache_exists?(result.cached_tables||0):'无缓存',result.cache_exists?'':'amber'),
    mkStat('新增表',newN,newN?'green':''),
    mkStat('删除表',remN,remN?'red':'green'),
    mkStat('变更表',modN,modN?'amber':'green'),
    mkStat('未变化',sameN,''),
  ].forEach(x=>stats.append(x));
  box.append(stats);

  const head=el('div','ins-result-head');
  let okCls='ok'; let okTxt='与本地缓存一致，无结构变更';
  if(!result.cache_exists){
    okCls='warn';
    okTxt='本地无 schema 缓存，线上表均视为新增';
  }else if(result.has_changes){
    okCls='warn';
    okTxt=result.undigested?'未消化：与上次巡检结构差异相同':`发现 ${newN+remN+modN} 处变更（新增 ${newN} · 删除 ${remN} · 修改 ${modN}）`;
  }
  head.innerHTML=`<h2>对比结果</h2><span class="ins-status ${okCls}">${esc(okTxt)}</span>`;
  box.append(head);

  const foot=el('p','muted');foot.style.fontSize='12px';foot.style.margin='2px 0 14px';
  foot.innerHTML=`对比基准：<code>${esc(result.cache_file||'PLATFORM_SCHEMA_JSON')}</code> · digest <code>${esc(result.diffDigest||'—')}</code> · 等价于 <code>python3 scripts/sync_db_schema.py --dry-run</code>`;
  box.append(foot);

  const rows=[];
  const impacts=(result.impact&&result.impact.impacts)||[];
  const colSeverity={}; impacts.forEach(t=>(t.columnImpacts||[]).forEach(c=>colSeverity[`${t.table}.${c.column}`]=c.severity));
  (diff.new_tables||[]).forEach(t=>rows.push({level:'new',table:t,severity:(impacts.find(x=>x.table===t)||{}).severity,detail:'新增表（缓存中不存在）'}));
  (diff.removed_tables||[]).forEach(t=>rows.push({level:'removed',table:t,severity:(impacts.find(x=>x.table===t)||{}).severity,detail:'已删除（线上不存在）'}));
  (diff.modified_tables||[]).forEach(t=>{
    const bits=[];
    if(t.added_columns&&t.added_columns.length) bits.push('新增列: '+t.added_columns.map(c=>`<code>${esc(c)}</code>`).join(' '));
    if(t.removed_columns&&t.removed_columns.length) bits.push('删除列: '+t.removed_columns.map(c=>`<code>${esc(c)}</code>`).join(' '));
    (t.changed_columns||[]).forEach(ch=>bits.push(`列 <code>${esc(ch.name)}</code> ${esc(fmtColChange(ch))}`));
    rows.push({level:'modified',table:t.name,severity:(impacts.find(x=>x.table===t.name)||{}).severity,detail:bits.join('；')||'结构变更'});
  });

  if(!rows.length){
    box.append(Object.assign(el('div','empty'),{textContent:'✓ 表结构与本地缓存完全一致。'}));
    return;
  }

  const sec=el('div','home-section-row');
  sec.innerHTML='<h2 class="home-section">变更明细</h2>';
  box.append(sec);

  const tblWrap=el('div','cov-table-wrap');
  const table=el('table','cov-table');
  table.innerHTML=`<thead><tr><th style="width:88px">变更</th><th style="width:200px">表名</th><th style="width:110px">级别</th><th>说明</th></tr></thead>`;
  const tbody=el('tbody');
  rows.forEach(r=>{
    const tr=el('tr');
    const mark=r.level==='new'?'新增':r.level==='removed'?'删除':'修改';
    const cls=r.level==='new'?'ok':r.level==='removed'?'no':'dim';
    tr.innerHTML=`<td><span class="pill ${cls}">${mark}</span></td><td><code>${esc(r.table)}</code></td><td>${r.severity?esc(r.severity):'—'}</td><td class="summary-cell">${r.detail}</td>`;
    tbody.append(tr);
  });
  table.append(tbody);
  tblWrap.append(table);
  box.append(tblWrap);

  if(result.has_changes&&result.agentPrompt){
    const agent=el('div','ins-agent');
    agent.style.marginTop='16px';
    const reportHint=result.impactReportPath?`<div class="muted" style="font-size:12px;margin-bottom:8px">完整报告：<code>${esc(result.impactReportPath)}</code></div>`:'';
    agent.innerHTML=`<div class="ins-agent-title">下一步：交给接入 Agent 处理</div><div class="ins-agent-desc">Schema 变更会影响 SQL / FIELD_MAP / 对账断言 / 面板工具。复制下方提示词交给 Agent；提示词已包含代码修复与 <code>sync_db_schema.py</code> 写入本地缓存，无需手动点按钮。</div>${reportHint}<div class="ins-agent-prompt"><pre id="db-agent-prompt-pre">${esc(result.agentPrompt)}</pre><button type="button" class="btn-ghost" id="btnCopyDbAgent">复制</button></div>`;
    box.append(agent);
    const copyBtn=$('#btnCopyDbAgent');
    if(copyBtn) copyBtn.onclick=function(){copyText(result.agentPrompt,this);};
  }else if(result.has_changes&&!result.agentPrompt){
    const hint=el('p','muted');
    hint.style.fontSize='12px';
    hint.textContent=result.impactError
      ?`影响分析失败：${result.impactError}（可手动运行 python3 scripts/db_schema_impact_audit.py --from-patrol-cache --write-report）`
      :'有结构变更但未生成 Agent 提示，请重新执行「开始巡检」。';
    box.append(hint);
  }

  if(result.impact&&result.impact.affectedFiles&&result.impact.affectedFiles.length){
    const sec2=el('div','home-section-row');
    sec2.innerHTML='<h2 class="home-section">受影响代码文件</h2>';
    box.append(sec2);
    const tw2=el('div','cov-table-wrap');
    const t2=el('table','cov-table');
    t2.innerHTML='<thead><tr><th>文件</th><th>模块</th><th>涉及表</th><th>涉及列</th></tr></thead>';
    const tb2=el('tbody');
    result.impact.affectedFiles.slice(0,20).forEach(a=>{
      const tr=el('tr');
      const cols=(a.columns||[]).map(c=>`<code>${esc(c)}</code>`).join(' ')||'—';
      const tabs=(a.tables||[]).map(t=>`<code>${esc(t)}</code>`).join(' ')||'—';
      tr.innerHTML=`<td><code>${esc(a.file)}</code></td><td>${esc(a.module||'—')}</td><td>${tabs}</td><td>${cols}</td>`;
      tb2.append(tr);
    });
    t2.append(tb2);
    tw2.append(t2);
    box.append(tw2);
    if(result.impact.affectedFiles.length>20){
      const more=el('p','muted');more.style.fontSize='12px';
      more.textContent=`… 另有 ${result.impact.affectedFiles.length-20} 个文件，见 Schema 巡检报告`;
      box.append(more);
    }
  }
}

const PLAN_DEF=[
  {id:'A',title:'拉取 Apifox 契约',desc:'刷新在线索引；本地基线保留供 diff，有 actionable 差异时不自动推进'},
  {id:'B',title:'静态契约对比',desc:'基线 vs 在线：路径增删 · 参数指纹 · schema 字段级 diff'},
  {id:'C',title:'SAFE 动态验证',desc:'执行已有用例（可选跳过）'},
  {id:'D',title:'生成报告与索引',desc:'覆盖数据 · 文档校验(strict) · 结构体检 · 看板缺口 · Markdown 报告'},
];
const INSPECT_STORE_KEY='platform-last-inspect';
let lastInspect=null;
let inspectRunning=false;
let flowSteps=null; // 可选的流程步骤组件，启用并加载后才有
let reportIndex=[];
let reportViewRaw=false;
let activeReportFile='';
let apifoxMissingConfig=[];

function reportFileFromPath(path){
  if(!path) return '';
  const m=String(path).match(/([^/\\]+\.md)$/);
  return m?m[1]:'';
}

function mdInline(s){
  s=esc(s);
  s=s.replace(/`([^`]+)`/g,'<code>$1</code>');
  s=s.replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>');
  s=s.replace(/_([^_]+)_/g,'<em>$1</em>');
  s=s.replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g,(_,a,b)=>`<span class="md-wiki" title="${esc(a)}">${b||a}</span>`);
  // Reports may quote text from outside the team: link only to http(s) or a local path, never another scheme.
  s=s.replace(/\[([^\]]+)\]\(([^)]+)\)/g,(_,text,href)=>{
    const target=href.replace(/[\u0000-\u0020]/g,'');
    const local=/^(\/|#|\.\.?\/)/.test(target)||!target.includes(':');
    return /^https?:\/\//i.test(target)||local?`<a href="${href}" target="_blank" rel="noopener">${text}</a>`:text;
  });
  return s;
}

function mdTableRows(rows){
  const parse=r=>r.split('|').slice(1,-1).map(c=>c.trim());
  const head=parse(rows[0]);
  const body=rows.slice(2);
  return `<table class="md-table"><thead><tr>${head.map(h=>`<th>${mdInline(h)}</th>`).join('')}</tr></thead><tbody>${body.map(r=>`<tr>${parse(r).map(c=>`<td>${mdInline(c)}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
}

function renderInspectMd(src){
  const lines=String(src||'').replace(/\r\n/g,'\n').split('\n');
  const out=[];
  let i=0;
  while(i<lines.length){
    const line=lines[i];
    if(/^```/.test(line)){
      const code=[]; i++;
      while(i<lines.length&&!/^```/.test(lines[i])){code.push(lines[i]);i++;}
      out.push('<pre><code>'+esc(code.join('\n'))+'</code></pre>');
      i++; continue;
    }
    if(/^\|.+\|$/.test(line.trim())){
      const rows=[];
      while(i<lines.length&&/^\|.+\|$/.test(lines[i].trim())){rows.push(lines[i].trim());i++;}
      if(rows.length>=2) out.push(mdTableRows(rows));
      continue;
    }
    const hm=line.match(/^(#{1,3}) (.+)$/);
    if(hm){
      const tag='h'+(hm[1].length+1);
      out.push(`<${tag}>${mdInline(hm[2])}</${tag}>`);
      i++; continue;
    }
    if(/^> /.test(line)){
      const bq=[];
      while(i<lines.length&&/^> /.test(lines[i])){bq.push(lines[i].slice(2));i++;}
      out.push('<blockquote>'+bq.map(mdInline).join('<br>')+'</blockquote>');
      continue;
    }
    if(/^[-*] /.test(line)){
      const items=[];
      while(i<lines.length&&/^[-*] /.test(lines[i])){items.push('<li>'+mdInline(lines[i].slice(2))+'</li>');i++;}
      out.push('<ul>'+items.join('')+'</ul>');
      continue;
    }
    if(/^_{3,}$|^\*{3,}$|^-{3,}$/.test(line.trim())){out.push('<hr>');i++;continue;}
    if(!line.trim()){i++;continue;}
    out.push('<p>'+mdInline(line)+'</p>');
    i++;
  }
  return out.join('\n');
}

async function loadReportIndex(){
  try{reportIndex=await api('/api/apifox/reports');}catch(e){reportIndex=[];}
  return reportIndex;
}

async function showInspectReport(file){
  const sel=$('#insReportSelect');
  const body=$('#insReportBody');
  const raw=$('#insReportRaw');
  const meta=$('#insReportMeta');
  if(!body) return;
  if(!file){
    const message=apifoxMissingConfig.length
      ? `暂无巡检报告；缺少配置名：${apifoxMissingConfig.join('、')}。请先在 .env.local 配置，再运行 python3 scripts/run_apifox_inspection.py。`
      : '暂无 Apifox 巡检报告产物；需要生成时运行 python3 scripts/run_apifox_inspection.py。在线拉取需 APIFOX_ACCESS_TOKEN；报告由 PLATFORM_APIFOX_REPORT_SUBDIR 指定目录。';
    body.textContent='';
    const empty=el('div','empty');empty.textContent=message;body.append(empty);
    if(raw) raw.textContent='';
    if(meta) meta.textContent='';
    return;
  }
  activeReportFile=file;
  if(sel&&sel.value!==file) sel.value=file;
  body.innerHTML='<div class="empty">加载中…</div>';
  try{
    const data=await api('/api/apifox/report?file='+encodeURIComponent(file));
    if(raw) raw.textContent=data.content||'';
    if(meta) meta.textContent=(data.path||file)+' · '+fmtTs(data.mtime||0);
    body.innerHTML=renderInspectMd(data.content||'');
    body.classList.toggle('hide',reportViewRaw);
    if(raw) raw.classList.toggle('show',reportViewRaw);
  }catch(e){
    body.innerHTML=`<div class="empty">${esc(e.message)}</div>`;
  }
}

async function initReportViewer(preferFile){
  const sec=$('#ins-report-section');
  if(!sec) return;
  await loadReportIndex();
  const sel=$('#insReportSelect');
  if(!sel) return;
  if(!reportIndex.length){
    sel.innerHTML='<option value="">（暂无报告）</option>';
    apifoxMissingConfig=[];
    try{
      const preflight=await api('/api/env-preflight');
      const apifox=(preflight.groups||[]).find(group=>group.id==='apifox');
      apifoxMissingConfig=apifox&&apifox.missing||[];
    }catch(e){}
    showInspectReport('');
    return;
  }
  sel.innerHTML=reportIndex.map(r=>`<option value="${esc(r.file)}">${esc(r.file.replace(/\.md$/,''))}</option>`).join('');
  const pick=preferFile&&reportIndex.some(r=>r.file===preferFile)?preferFile:reportIndex[0].file;
  await showInspectReport(pick);
}

function mountReportViewer(box,preferFile){
  if($('#ins-report-section')) return;
  const sec=el('div','ins-report-section');
  sec.id='ins-report-section';
  sec.innerHTML=`<div class="ins-report-toolbar">
      <select id="insReportSelect" aria-label="选择巡检报告"></select>
      <button type="button" class="btn-ghost" id="btnToggleReportRaw">查看原文</button>
      <span class="ins-report-meta" id="insReportMeta"></span>
    </div>
    <div id="insReportBody" class="ins-report-body"></div>
    <pre id="insReportRaw" class="ins-report-raw"></pre>`;
  box.append(sec);
  $('#insReportSelect').onchange=function(){showInspectReport(this.value);};
  $('#btnToggleReportRaw').onclick=function(){
    reportViewRaw=!reportViewRaw;
    this.textContent=reportViewRaw?'查看渲染':'查看原文';
    const body=$('#insReportBody'); const raw=$('#insReportRaw');
    if(body) body.classList.toggle('hide',reportViewRaw);
    if(raw) raw.classList.toggle('show',reportViewRaw);
  };
  initReportViewer(preferFile||reportFileFromPath(lastInspect&&lastInspect.reportPath));
}

async function loadDbReportIndex(){
  try{dbReportIndex=await api('/api/db-schema/reports');}catch(e){dbReportIndex=[];}
  return dbReportIndex;
}

async function showDbSchemaReport(file){
  const sel=$('#dbReportSelect');
  const body=$('#dbReportBody');
  const raw=$('#dbReportRaw');
  const meta=$('#dbReportMeta');
  if(!body) return;
  if(!file){
    body.innerHTML='<div class="empty">暂无 Schema 巡检报告。有结构变更时，「开始巡检」会自动生成。</div>';
    if(raw) raw.textContent='';
    if(meta) meta.textContent='';
    return;
  }
  activeDbReportFile=file;
  if(sel&&sel.value!==file) sel.value=file;
  body.innerHTML='<div class="empty">加载中…</div>';
  try{
    const data=await api('/api/db-schema/report?file='+encodeURIComponent(file));
    if(raw) raw.textContent=data.content||'';
    if(meta) meta.textContent=(data.path||file)+' · '+fmtTs(data.mtime||0);
    body.innerHTML=renderInspectMd(data.content||'');
    body.classList.toggle('hide',dbReportViewRaw);
    if(raw) raw.classList.toggle('show',dbReportViewRaw);
  }catch(e){
    body.innerHTML=`<div class="empty">${esc(e.message)}</div>`;
  }
}

async function initDbReportViewer(preferFile){
  const sec=$('#db-schema-report-section');
  if(!sec) return;
  await loadDbReportIndex();
  const sel=$('#dbReportSelect');
  if(!sel) return;
  if(!dbReportIndex.length){
    sel.innerHTML='<option value="">（暂无报告）</option>';
    showDbSchemaReport('');
    return;
  }
  sel.innerHTML=dbReportIndex.map(r=>`<option value="${esc(r.file)}">${esc(r.file.replace(/\.md$/,''))}</option>`).join('');
  const pick=preferFile&&dbReportIndex.some(r=>r.file===preferFile)?preferFile:dbReportIndex[0].file;
  await showDbSchemaReport(pick);
}

function mountDbReportViewer(box,preferFile){
  if($('#db-schema-report-section')) return;
  const sec=el('div','ins-report-section');
  sec.id='db-schema-report-section';
  sec.innerHTML=`<div class="ins-report-toolbar">
      <select id="dbReportSelect" aria-label="选择 Schema 巡检报告"></select>
      <button type="button" class="btn-ghost" id="btnToggleDbReportRaw">查看原文</button>
      <span class="ins-report-meta" id="dbReportMeta"></span>
    </div>
    <div id="dbReportBody" class="ins-report-body"></div>
    <pre id="dbReportRaw" class="ins-report-raw"></pre>`;
  box.append(sec);
  $('#dbReportSelect').onchange=function(){showDbSchemaReport(this.value);};
  $('#btnToggleDbReportRaw').onclick=function(){
    dbReportViewRaw=!dbReportViewRaw;
    this.textContent=dbReportViewRaw?'查看渲染':'查看原文';
    const body=$('#dbReportBody'); const raw=$('#dbReportRaw');
    if(body) body.classList.toggle('hide',dbReportViewRaw);
    if(raw) raw.classList.toggle('show',dbReportViewRaw);
  };
  initDbReportViewer(preferFile||'');
}
function setInspectRunning(running){
  inspectRunning=running;
  const label=running?'生成中…':'生成巡检报告';
  document.querySelectorAll('#tab-inspect .ins-actions .btn-sync').forEach(b=>{
    b.textContent=label;
    b.disabled=running||Boolean(flowSteps?.isLocked());
    b.title=!running&&b.disabled?'有一次重跑还没有结束或确认，请先到“回归历史”查看':'';
  });
  flowSteps?.sync();
}

function loadStoredInspect(){
  try{
    const raw=sessionStorage.getItem(INSPECT_STORE_KEY);
    if(raw) lastInspect=JSON.parse(raw);
  }catch(e){}
}
function storeInspect(j){
  lastInspect=j;
  try{sessionStorage.setItem(INSPECT_STORE_KEY,JSON.stringify(j));}catch(e){}
}

function agentPromptText(j){
  const report=j&&j.reportPath?j.reportPath:'（报告路径未由当前 Pack 配置）';
  const lines=['请根据 Apifox 巡检报告处理待办（读取项目契约详情后编写/修复用例）：','',`报告：${report}`];
  const audit=j&&j.audit;
  const removed=(audit&&audit.removedFromApifoxDetail)||[];
  if(removed.length){
    const withCases=removed.filter(r=>r.hasCases);
    lines.push(`· Apifox 已从文档删除 ${removed.length} 条操作（${withCases.length} 条仍有用例）→ 请逐条确认后标注结论，Agent 仅执行「删除用例」项：`);
    removed.forEach((r,i)=>{
      const cases=(r.caseIds&&r.caseIds.length)?r.caseIds.join(', '):'（无用例）';
      const mods=(r.modules&&r.modules.length)?r.modules.join(', '):'—';
      lines.push(`  ${i+1}. ${r.endpoint} · 用例：${cases} · 模块：${mods} · 结论：【待确认：删除用例 / 保留】`);
    });
    lines.push('  （请把每条「【待确认…】」改成你的最终决定后再粘贴给 Agent）');
  }
  if(audit&&audit.newInApifox) lines.push(`· Apifox 新增操作 ${audit.newInApifox} 条`);
  if(audit&&audit.contractDiffs) lines.push(`· 契约指纹变更 ${audit.contractDiffs} 条 → 见报告 §2，更新 params/断言`);
  if(audit&&audit.schemaDiffs){
    const names=(audit.schemaDiffSample||[]).map(s=>s.schema).slice(0,5).join(', ');
    lines.push(`· schema 字段级变更 ${audit.schemaDiffs} 处${names?`（${names}）`:''} → 更新 R 断言 / D FIELD_MAP / LIVE payload`);
  }
  if(j&&j.safe&&j.safe.failedIds&&j.safe.failedIds.length)
    lines.push(`· SAFE 失败 ${j.safe.failedIds.length} 条：${j.safe.failedIds.slice(0,8).join(', ')}${j.safe.failedIds.length>8?'…':''}`);
  if(j&&j.safe&&((j.safe.skippedIds&&j.safe.skippedIds.length)||(j.safe.incompleteIds&&j.safe.incompleteIds.length)))
    lines.push(`· SAFE 覆盖缺口：跳过 ${(j.safe.skippedIds||[]).length} 条、未完成 ${(j.safe.incompleteIds||[]).length} 条`);
  if(j&&j.docSyncOk===false)
    lines.push(`· 文档 id 与 CATALOG 不一致 → python3 scripts/check_case_doc_sync.py 查明细后同步`);
  if(j&&j.baselineAdvanced===false) lines.push(j.baselineHoldReason==='actionable'?'· 基线未推进；处理后运行 python3 scripts/run_apifox_inspection.py --advance-baseline':`· 基线未推进（${j.baselineHoldReason||'未知原因'}）`);
  if(j&&j.safe&&j.safe.skipped) lines.push(`· 动态验证未执行（${j.safe.skippedReason==='ui'?'勾选了跳过 SAFE':'命令行 --skip-safe'}）`);
  if(audit&&audit.schemaDiffSample) audit.schemaDiffSample.slice(0,5).forEach(s=>lines.push(`· schema ${s.schema}：字段 ${(s.added||[]).concat(s.removed||[],s.typeChanged||[],s.constraintChanged||[]).join(', ')}；用例 ${(s.caseIds||[]).join(', ')||'覆盖索引中无用例 id'}；FIELD_MAP ${(s.fieldMapHits||[]).map(x=>x.file).join(', ')||'无命中'}`));
  if(j&&j.catalogWarningSummary&&j.catalogWarningSummary.total) lines.push(`· CATALOG 提示 ${j.catalogWarningSummary.total} 条：${(j.catalogWarningSummary.top||[]).map(x=>`${x[0]} × ${x[1]}`).join('，')}`);
  lines.push('','处理后重新巡检；SAFE 被跳过或基线未推进时不能当作收敛。');
  return lines.join('\n');
}

function copyText(text,btn){
  const done=()=>{
    if(btn){const o=btn.textContent;btn.textContent='已复制';setTimeout(()=>btn.textContent=o,1500);}
  };
  navigator.clipboard.writeText(text).then(done).catch(()=>{
    const ta=document.createElement('textarea');
    ta.value=text;document.body.appendChild(ta);ta.select();
    try{document.execCommand('copy');}finally{ta.remove();}
    done();
  });
}

/** 异常详情弹层：标题行右侧带「复制」的内容块 */
function appendCopyableSection(parent,title,text){
  if(!text) return;
  const h=el('section');
  const head=el('div','elog-section-head');
  const h4=el('h4'); h4.textContent=title;
  const btn=el('button','elog-copy-btn');
  btn.type='button'; btn.textContent='复制'; btn.title='复制本段';
  btn.onclick=()=>copyText(text,btn);
  head.append(h4,btn);
  const pre=el('pre'); pre.textContent=text;
  h.append(head,pre);
  parent.append(h);
}

const ELOG_TS_RE=/\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?/;
const ELOG_CTX_MAX=10;
const ELOG_TAIL_MAX=20;
const ELOG_TIME_SHOW_MAX=5;

function elogTsFromLine(ln){
  const m=String(ln||'').match(ELOG_TS_RE);
  return m?m[0]:'';
}

function elogIsStackLine(ln){
  return /^(?:\s+at |\s+\.\.\.\s+\d+\s+more|Caused by:|Suppressed:)/i.test(String(ln||''));
}

function elogIsLogErrorLine(ln){
  return ELOG_TS_RE.test(ln)&&/\b(ERROR|FATAL)\b/.test(ln);
}

function elogStackLines(d){
  return String(d&&d.stack||'').split('\n').filter(ln=>ln.trim()!=='');
}

function elogTailLines(d){
  return String(d&&d.tail||'').split('\n').filter(ln=>ln.trim()!=='');
}

function elogHeadlineBody(headline){
  return String(headline||'').replace(/^ERROR:\s*/i,'').trim();
}

function elogIsErrorLine(line, headline){
  const ln=String(line||'');
  const body=elogHeadlineBody(headline);
  if(body){
    const key=body.slice(0,Math.min(80,body.length));
    if(key.length>=12&&ln.includes(key)) return true;
  }
  if(/\b(ERROR|FATAL)\b/.test(ln)&&(/Exception|Validation failed|请求体参数校验失败/.test(ln)||body&&ln.includes(body.slice(0,40)))) return true;
  return false;
}

function elogDedupeLines(lines){
  const out=[];
  for(const ln of lines){
    if(out.length&&out[out.length-1]===ln) continue;
    out.push(ln);
  }
  return out;
}

function elogFindErrorIndex(lines, headline){
  const body=elogHeadlineBody(headline);
  for(let i=lines.length-1;i>=0;i--){
    if(elogIsErrorLine(lines[i], headline)) return i;
  }
  if(body){
    const key=body.slice(0,Math.min(60,body.length));
    for(let i=lines.length-1;i>=0;i--){
      if(lines[i]&&lines[i].includes(key)) return i;
    }
  }
  return -1;
}

function elogFindAllErrorIndices(lines, headline){
  const indices=[];
  for(let i=0;i<lines.length;i++){
    if(elogIsErrorLine(lines[i], headline)) indices.push(i);
  }
  if(!indices.length){
    const idx=elogFindErrorIndex(lines, headline);
    if(idx>=0) indices.push(idx);
  }
  return indices;
}

function elogExtractStackFromRaw(rawLines, errIdx){
  const stack=[];
  for(let i=errIdx+1;i<rawLines.length;i++){
    const ln=rawLines[i];
    if(elogIsLogErrorLine(ln)) break;
    if(/^\d{4}-\d{2}-\d{2}/.test(ln)&&!elogIsStackLine(ln)&&stack.length) break;
    stack.push(ln);
  }
  return stack;
}

function elogExtractTailFromRaw(rawLines, errIdx, stackLen){
  const tail=[];
  const start=errIdx+1+stackLen;
  for(let i=start;i<rawLines.length&&tail.length<ELOG_TAIL_MAX;i++){
    const ln=rawLines[i];
    if(elogIsLogErrorLine(ln)) break;
    if(/^\d{4}-\d{2}-\d{2}/.test(ln)&&!elogIsStackLine(ln)) break;
    tail.push(ln);
  }
  return tail;
}

function elogMergeStackParts(fieldStack, rawLines, errIdx){
  const fromRaw=errIdx>=0?elogExtractStackFromRaw(rawLines,errIdx):[];
  if(!fieldStack.length) return fromRaw;
  if(!fromRaw.length) return fieldStack;
  const out=[...fieldStack];
  const seen=new Set(fieldStack);
  for(const ln of fromRaw){
    if(seen.has(ln)) continue;
    out.push(ln);
    seen.add(ln);
  }
  return out;
}

function elogResolveErrorLine(rawLines, errIdx, headline){
  if(errIdx>=0&&rawLines[errIdx]) return rawLines[errIdx];
  if(elogTsFromLine(headline)) return headline;
  if(rawLines.length){
    const idx=elogFindErrorIndex(rawLines, headline);
    if(idx>=0&&rawLines[idx]) return rawLines[idx];
  }
  return headline;
}

function elogCollectErrorTimes(lines, primaryIdx){
  const entries=[];
  const seen=new Set();
  if(primaryIdx>=0&&lines[primaryIdx]){
    let t=elogTsFromLine(lines[primaryIdx]);
    if(!t){
      for(let i=primaryIdx;i<Math.min(lines.length,primaryIdx+4);i++){
        if(elogIsLogErrorLine(lines[i])){
          t=elogTsFromLine(lines[i]);
          if(t) break;
        }
      }
    }
    if(t){ entries.push({ts:t,primary:true}); seen.add(t); }
  }
  for(let i=0;i<lines.length;i++){
    if(i===primaryIdx) continue;
    if(!elogIsLogErrorLine(lines[i])) continue;
    const ts=elogTsFromLine(lines[i]);
    if(!ts||seen.has(ts)) continue;
    seen.add(ts);
    entries.push({ts,primary:false});
  }
  return entries;
}

function elogRenderErrorTimes(times){
  if(!times||!times.length) return null;
  const sorted=[...times].sort((a,b)=>(b.primary?1:0)-(a.primary?1:0)||b.ts.localeCompare(a.ts));
  const wrap=el('div','elog-error-time');
  const label=el('span','k');
  label.textContent=sorted.length>1?`异常时间（${sorted.length}）`:'异常时间';
  const list=el('div','elog-time-list');
  const showN=Math.min(ELOG_TIME_SHOW_MAX,sorted.length);
  for(let i=0;i<showN;i++){
    const t=sorted[i];
    const chip=el('span','elog-time-chip'+(t.primary?' primary':''));
    chip.textContent=t.ts;
    chip.title=t.primary?'本指纹主异常时刻':'同上下文内其他异常';
    list.append(chip);
  }
  if(sorted.length>showN){
    const more=el('button','elog-time-more');
    more.type='button';
    let expanded=false;
    const rest=sorted.slice(showN);
    more.textContent=`+${rest.length} 个时刻`;
    more.onclick=()=>{
      expanded=!expanded;
      list.querySelectorAll('.elog-time-chip.extra').forEach(n=>n.remove());
      if(expanded){
        rest.forEach(t=>{
          const chip=el('span','elog-time-chip extra');
          chip.textContent=t.ts;
          list.insertBefore(chip,more);
        });
        more.textContent='收起';
      }else{
        more.textContent=`+${rest.length} 个时刻`;
      }
    };
    list.append(more);
  }
  wrap.append(label,list);
  return wrap;
}

function elogMergeDetail(d){
  const headline=(d&&d.headline||'').trim();
  const stackFromField=elogStackLines(d);
  const tailFromField=elogTailLines(d);
  const raw=String(d&&d.raw||'').replace(/\r\n/g,'\n').trim();
  const rawLines=raw?raw.split('\n'):[];

  let errIdx=-1;
  let before=[];
  if(rawLines.length){
    errIdx=elogFindErrorIndex(rawLines, headline);
    if(errIdx<0){
      for(let i=rawLines.length-1;i>=0;i--){
        if(elogIsErrorLine(rawLines[i], headline)){ errIdx=i; break; }
      }
    }
    if(errIdx>=0) before=rawLines.slice(Math.max(0, errIdx-ELOG_CTX_MAX), errIdx);
  }
  if(errIdx<0){
    before=(d&&d.context?d.context.split('\n'):[]).filter(ln=>ln.trim()!=='');
  }

  const errorLine=elogResolveErrorLine(rawLines, errIdx, headline);
  let stack=elogMergeStackParts(stackFromField, rawLines, errIdx);
  let tail=tailFromField.length?tailFromField.slice(0,ELOG_TAIL_MAX):(errIdx>=0?elogExtractTailFromRaw(rawLines, errIdx, stack.length):[]);

  const lines=elogDedupeLines([
    ...before,
    ...(errorLine?[errorLine]:[]),
    ...stack,
    ...tail,
  ]);

  let primaryIdx=lines.indexOf(errorLine);
  if(primaryIdx<0) primaryIdx=elogFindErrorIndex(lines, headline);
  const allErrorIdx=elogFindAllErrorIndices(lines, headline);
  if(primaryIdx<0&&allErrorIdx.length) primaryIdx=allErrorIdx[allErrorIdx.length-1];

  let times=elogCollectErrorTimes(lines, primaryIdx);
  if(!times.some(t=>t.primary)&&d&&d.occurred_at){
    times=[{ts:d.occurred_at,primary:true},...times.filter(t=>t.ts!==d.occurred_at)];
  }

  const highlight=new Set(allErrorIdx);
  lines.forEach((ln,i)=>{ if(elogIsLogErrorLine(ln)) highlight.add(i); });

  return {lines, primaryIdx, highlight, times};
}

function elogAppendUnifiedDetail(parent, detail, index){
  const {lines,primaryIdx,highlight,times}=elogMergeDetail(detail);
  if(!lines.length) return;
  const sec=el('section','elog-detail-sample');
  const head=el('div','elog-section-head');
  const h4=el('h4');
  h4.textContent=`样例 ${index+1}`;
  const btn=el('button','elog-copy-btn');
  btn.type='button';
  btn.textContent='复制全文';
  btn.title='复制合并后的上下文';
  const fullText=lines.join('\n');
  btn.onclick=()=>copyText(fullText,btn);
  head.append(h4,btn);
  sec.append(head);

  const timeBar=elogRenderErrorTimes(times);
  if(timeBar) sec.append(timeBar);

  const wrap=el('div','elog-log-unified');
  const code=el('code','elog-log-block');
  lines.forEach((ln,idx)=>{
    let cls='elog-log-line stack';
    if(highlight.has(idx)){
      cls='elog-log-line error '+(idx===primaryIdx?'primary':'other');
    }else if(primaryIdx>=0&&idx<primaryIdx){
      cls='elog-log-line ctx';
    }
    const row=el('span',cls);
    const inner=el('span','elog-log-line-inner');
    const gutter=el('span','elog-log-gutter');
    gutter.textContent=String(idx+1);
    const text=el('span','elog-log-text');
    text.textContent=ln||' ';
    inner.append(gutter,text);
    row.append(inner);
    code.append(row);
  });
  wrap.append(code);
  sec.append(wrap);
  parent.append(sec);

  if(primaryIdx>=0){
    requestAnimationFrame(()=>{
      const errEl=code.children[primaryIdx];
      if(errEl&&typeof errEl.scrollIntoView==='function'){
        errEl.scrollIntoView({block:'center',behavior:'smooth'});
      }
    });
  }
}

function setPlanStepState(id,state){
  const node=$('#plan-step-'+id);
  if(!node) return;
  node.classList.remove('pending','running','done','fail');
  if(state) node.classList.add(state);
  const icon=node.querySelector('.status-icon');
  if(icon){
    icon.textContent=state==='running'?'◌':state==='done'?'✓':state==='fail'?'✗':state==='pending'?'·':'';
  }
}

function renderInspectTab(){
  openFlowSteps(); // 有没确认的重跑时，巡检按钮要先停用
  if(showDiagnosticSetup('inspect','contract'))return;
  const box=$('#tab-inspect');
  const stack=insModStackEl(box);

  const intro=appendInsMod(stack,{
    id:'insModIntro',
    title:'Apifox 巡检',
    desc:'自动完成巡检计划里的检测（拉文档、对比、跑已有 SAFE、出报告）',
    badge:'检测 · 报告',
    variant:'ops',
  });
  intro.bd.innerHTML=`<div class="ins-banner"><div class="split"><div class="col"><b>✓ 按钮负责</b>发现 Apifox 变更、覆盖缺口、用例 FAIL 清单</div><div class="col"><b>→ 接入 Agent 负责</b>读取项目契约、编写/修复 <code>*_cases.py</code> 与文档</div></div></div>
    <div class="ins-actions"><label><input type="checkbox" id="insSkipSafe" checked> 跳过 SAFE（约 1 分钟，仅检测 + 报告）</label></div>`;
  const btn=el('button','btn-sync');
  btn.textContent=inspectRunning?'生成中…':'生成巡检报告';
  btn.disabled=inspectRunning||Boolean(flowSteps?.isLocked());
  btn.onclick=()=>syncApifox({fromTab:true});
  intro.bd.querySelector('.ins-actions').append(btn);

  const stepsMod=appendInsMod(stack,{
    id:'insModSteps',
    title:'巡检进度',
    desc:'按计划步骤拉文档、对比契约、跑 SAFE、生成报告',
    badge:'步骤',
    variant:'ops',
  });
  const steps=el('div','plan-steps');
  PLAN_DEF.forEach(p=>{
    const st=el('div','plan-step pending');
    st.id='plan-step-'+p.id;
    st.innerHTML=`<span class="status-icon">·</span><span class="tag">${p.id}</span><div class="body"><div class="title">${esc(p.title)}</div><div class="desc">${esc(p.desc)}</div><div class="result muted" style="font-size:12px;margin-top:4px"></div></div>`;
    steps.append(st);
  });
  stepsMod.bd.append(steps);

  const resultMod=appendInsMod(stack,{
    id:'insModResult',
    title:'巡检结果',
    desc:'摘要、待办与 Agent 提示',
    badge:'结果',
    variant:'readonly',
  });
  const resultWrap=el('div','ins-result');
  resultWrap.id='inspect-result-wrap';
  resultMod.bd.append(resultWrap);

  const reportMod=appendInsMod(stack,{
    id:'insModReport',
    title:'Apifox 巡检报告',
    desc:'历史报告 Markdown 渲染',
    badge:'报告',
    variant:'readonly',
  });
  mountReportViewer(reportMod.bd);

  if(lastInspect) renderInspectResult(lastInspect);
  else resultWrap.innerHTML='<div class="ins-empty-state">点击「生成巡检报告」后，摘要、待办与 Agent 提示会显示在这里。</div>';
}

function renderInspectResult(j){
  storeInspect(j);
  const wrap=$('#inspect-result-wrap');
  if(!wrap) return;

  PLAN_DEF.forEach(p=>{
    const node=$('#plan-step-'+p.id);
    if(!node) return;
    const res=node.querySelector('.result');
    node.classList.remove('done','fail','running','pending');
    if(p.id==='A'){
      if(j.fetch) { res.textContent=`${j.fetch.operationCount||'—'} 条 · ${j.fetch.downloadTime||''}`; setPlanStepState(p.id,'done'); }
      else if(j.planSteps&&j.planSteps.A&&j.planSteps.A.skipped){ res.textContent='已跳过'; setPlanStepState(p.id,'done'); }
    }else if(p.id==='B'&&j.audit){
      const diffs=(j.audit.contractDiffs||0)+(j.audit.schemaDiffs||0);
      const removed=j.audit.removedFromApifox||0;
      res.textContent=`已接入 ${j.audit.coveredCount} · 新增 ${j.audit.newInApifox||0} · 已删 ${removed} · 契约变更 ${diffs}`;
      setPlanStepState(p.id,'done');
    }else if(p.id==='C'&&j.safe){
      if(j.safe.skipped){ res.textContent='已跳过'; setPlanStepState(p.id,'fail'); }
      else{
        res.textContent=`通过 ${j.safe.passed}/${j.safe.total} · 失败 ${j.safe.failed||0} · 跳过 ${(j.safe.skippedIds||[]).length} · 未完成 ${(j.safe.incompleteIds||[]).length} · ${(j.safe.durationMs/1000).toFixed(0)}s`;
        setPlanStepState(p.id,(j.safe.failedIds&&j.safe.failedIds.length)||(j.safe.skippedIds&&j.safe.skippedIds.length)||(j.safe.incompleteIds&&j.safe.incompleteIds.length)?'fail':'done');
      }
    }else if(p.id==='D'){
      const c=j.coverage||{};
      const docOk=j.planSteps&&j.planSteps.D&&j.planSteps.D.result&&j.planSteps.D.result.docSyncOk;
      const lint=j.catalogLint||{};
      const lintTxt=lint.ok===false?` · 结构 ${lint.errors} error`:'';
      res.textContent=`覆盖 ${c.coveredPaths||'—'}/${c.apifoxPaths||'—'} · 文档 ${docOk?'OK':'需同步'}${lintTxt}`;
      setPlanStepState(p.id,'done');
    }
  });

  const cov=j.coverage||{};
  const audit=j.audit||{};
  const safe=j.safe||{};
  const hasFail=safe.failedIds&&safe.failedIds.length;
  const skippedCount=(safe.skippedIds||[]).length;
  const incompleteCount=(safe.incompleteIds||[]).length;
  const hasGap=skippedCount+incompleteCount>0;
  const diffN=(audit.contractDiffs||0)+(audit.schemaDiffs||0);
  const hasWarn=(j.warnings||[]).length||audit.newInApifox||audit.missingInLocal||audit.removedFromApifox||diffN||hasGap;
  const allSafe=!safe.skipped&&safe.total&&safe.passed===safe.total&&!hasFail&&!hasGap;
  const statusCls=(hasFail||hasGap||safe.skipped||!safe.total||diffN||j.undigested)?'warn':'ok';
  const statusTxt=hasFail?`检测完成 · ${safe.failedIds.length} 条 SAFE 失败${hasGap?` · ${skippedCount} 条跳过、${incompleteCount} 条未完成`:''}`
    :hasGap?`检测完成 · SAFE 有 ${skippedCount} 条跳过、${incompleteCount} 条未完成`
    :diffN?`检测完成 · ${diffN} 处契约变更待 Agent 对齐`
    :allSafe&&!hasWarn?'检测通过，可按报告在 Agent 补用例'
    :safe.skipped?'检测完成（SAFE 已跳过）· 见下方待办':'检测完成 · 见下方待办';

  wrap.innerHTML='';
  const head=el('div','ins-result-head');
  head.innerHTML=`<h2>巡检结果</h2><span class="ins-status ${statusCls}">${esc(statusTxt)}</span>`;
  wrap.append(head);

  const stats=el('div','home-stats');
  const rate=cov.apifoxPaths?Math.round((cov.coveredPaths||0)/cov.apifoxPaths*100):0;
  const safeRate=(!safe.skipped&&safe.total)?Math.round(safe.passed/safe.total*100):null;
  [
    mkStat('Apifox 接口',j.fetch&&j.fetch.operationCount||cov.apifoxPaths||'—',''),
    mkStat('路径覆盖',`${cov.coveredPaths||'—'}/${cov.apifoxPaths||'—'}`,rate>=30?'green':'amber'),
    mkStat('覆盖率',rate+'%',rate>=60?'green':rate>=30?'amber':'red'),
    mkStat('SAFE',safe.skipped?'已跳过':`${safe.passed||'—'}/${safe.total||'—'} · 失败 ${safe.failed||0} / 跳过 ${skippedCount} / 未完成 ${incompleteCount}`,allSafe?'green':hasFail?'red':safe.skipped||hasGap?'amber':safeRate!=null&&safeRate<100?'red':''),
    mkStat('契约变更',diffN,diffN?'amber':'green'),
    mkStat('Apifox 新增',audit.newInApifox||0,audit.newInApifox?'amber':'green'),
    mkStat('Apifox 已删',audit.removedFromApifox||0,audit.removedFromApifox?'amber':'green'),
    mkStat('未覆盖 backlog',cov.uncovered||'—',''),
  ].forEach(x=>stats.append(x));
  wrap.append(stats);
  if(j.baselineAdvanced!==undefined){const state=el('p','muted');state.style.fontSize='12px';state.textContent=`基线${j.baselineAdvanced?'已推进':'未推进'}${j.undigested?' · 存在未消化差异':''}（${j.baselineHoldReason||'—'}）`;wrap.append(state);}

  if(j.reportPath){
    const f=reportFileFromPath(j.reportPath);
    if(f) initReportViewer(f);
  }

  if((j.warnings||[]).length){
    const alerts=el('div','ins-alerts');
    j.warnings.forEach(w=>{const a=el('div','ins-alert warn');a.textContent=w;alerts.append(a);});
    wrap.append(alerts);
  }

  if((audit.schemaDiffSample||[]).length){
    const sec=el('div','home-section-row');
    sec.innerHTML='<h2 class="home-section">schema 字段级契约变更</h2>';
    wrap.append(sec);
    const t=el('table','data-table');
    t.innerHTML=`<thead><tr><th>Schema</th><th>新增字段</th><th>删除字段</th><th>类型变更</th><th>约束变更</th><th>用例</th></tr></thead><tbody>${
      audit.schemaDiffSample.map(s=>`<tr><td><code>${esc(s.schema)}</code></td><td>${(s.added||[]).map(x=>`<code>${esc(x)}</code>`).join(' ')||'—'}</td><td>${(s.removed||[]).map(x=>`<code>${esc(x)}</code>`).join(' ')||'—'}</td><td>${(s.typeChanged||[]).map(x=>`<code>${esc(x)}</code>`).join(' ')||'—'}</td><td>${(s.constraintChanged||[]).map(x=>`<code>${esc(x)}</code>`).join(' ')||'—'}</td><td>${(s.caseIds||[]).map(id=>caseLinkHtml(id,'inspect')).join(', ')||'覆盖索引中无用例 id'}</td></tr>`).join('')
    }</tbody>`;
    wrap.append(t);
    if((audit.schemaDiffs||0)>audit.schemaDiffSample.length){
      const more=el('p','muted');more.style.fontSize='12px';more.textContent=`… 另有 ${audit.schemaDiffs-audit.schemaDiffSample.length} 条，见巡检报告 §2`;
      wrap.append(more);
    }
  }

  if((audit.removedFromApifoxDetail||[]).length){
    const sec=el('div','home-section-row');
    sec.innerHTML='<h2 class="home-section">Apifox 已删除接口 · 请确认是否删用例</h2>';
    wrap.append(sec);
    const t=el('table','data-table');
    t.innerHTML=`<thead><tr><th>接口</th><th>用例</th><th>模块</th></tr></thead><tbody>${
      audit.removedFromApifoxDetail.map(r=>`<tr><td><code>${esc(r.endpoint)}</code></td><td>${
        (r.caseIds||[]).map(id=>caseLinkHtml(id,'inspect')).join(', ')||'<span class="muted">—</span>'
      }</td><td class="muted">${esc((r.modules||[]).join(', ')||'—')}</td></tr>`).join('')
    }</tbody>`;
    wrap.append(t);
    const hint=el('p','muted');
    hint.style.fontSize='12px';
    hint.textContent='复制下方 Agent 提示词，在每条后标注「删除用例」或「保留」再交给 Cursor。';
    wrap.append(hint);
  }

  const agent=el('div','ins-agent');
  const prompt=agentPromptText(j);
  agent.innerHTML=`<div class="ins-agent-title">下一步：交给接入 Agent 处理</div><div class="ins-agent-desc">补用例、修 FAIL、对契约 diff 需 MCP <code>read_project_oas_ref_resources_*</code>。可复制下方提示词直接粘贴。</div><div class="ins-agent-prompt"><pre id="agent-prompt-pre">${esc(prompt)}</pre><button type="button" class="btn-ghost" id="btnCopyAgent">复制</button></div>`;
  wrap.append(agent);
  $('#btnCopyAgent').onclick=function(){copyText(prompt,this);};

  if(!safe.skipped&&safe.bySuite&&Object.keys(safe.bySuite).length){
    const sec=el('div','home-section-row');
    sec.innerHTML='<h2 class="home-section">模块 SAFE 结果</h2>';
    wrap.append(sec);
    const t=el('table','data-table');
    t.innerHTML=`<thead><tr><th>套件</th><th>通过</th><th>失败</th><th>跳过</th><th>未完成</th></tr></thead><tbody>${
      Object.entries(safe.bySuite).map(([suite,s])=>{
        const fn=(s.failed||[]).length;
        const sn=(s.skipped||[]).length, inc=(s.incomplete||[]).length;
        return `<tr><td><code>${esc(suite)}</code></td><td><span class="pill ${fn?'no':sn||inc?'warn':'ok'}">${s.passed}/${s.total}</span></td><td class="num">${fn||'—'}</td><td class="num">${sn||'—'}</td><td class="num">${inc||'—'}</td></tr>`;
      }).join('')
    }</tbody>`;
    wrap.append(t);
  }

  if(hasFail){
    const sec=el('div','home-section-row');
    sec.innerHTML='<h2 class="home-section">SAFE 失败 · 交 Agent 修复</h2>';
    wrap.append(sec);
    const t=el('table','data-table');
    t.innerHTML=`<thead><tr><th>用例 ID</th><th>说明</th></tr></thead><tbody>${
      safe.failedIds.slice(0,40).map(id=>{
        let err='';
        Object.values(safe.bySuite||{}).forEach(s=>(s.failed||[]).forEach(f=>{if(f.id===id)err=f.error;}));
        return `<tr><td>${caseLinkHtml(id,'inspect')}</td><td class="muted">${esc(err)}</td></tr>`;
      }).join('')
    }</tbody>`;
    wrap.append(t);
    if(safe.failedIds.length>40){
      const more=el('p','muted');more.style.fontSize='12px';more.textContent=`… 另有 ${safe.failedIds.length-40} 条，见巡检报告`;
      wrap.append(more);
    }
  }

  const foot=el('p','muted');
  foot.style.fontSize='12px';foot.style.marginTop='16px';
  foot.textContent=(lastInspect&&(lastInspect.safe&&lastInspect.safe.skipped||lastInspect.undigested))?'基线未推进 / 动态验证未执行，本次不能当作收敛。':'处理完 Agent 任务后，可切换到「接口覆盖」查看未覆盖接口，或再生成一次报告确认收敛。';
  wrap.append(foot);
}

function goToCase(caseId,returnTab){
  const suite=CASE_SUITE.get(caseId);
  if(!suite){alert('未找到用例 '+caseId+' 所属套件，请确认目录已加载');return;}
  try{sessionStorage.setItem(INSIGHTS_RETURN_KEY,JSON.stringify({tab:returnTab||activeTab}));}catch(e){}
  location.href='/#/cases/'+encodeURIComponent(suite)+'/'+encodeURIComponent(caseId);
}

function caseLinkHtml(caseId,returnTab){
  if(!caseId) return '—';
  const suite=CASE_SUITE.get(caseId);
  if(!suite) return `<code>${esc(caseId)}</code>`;
  const href='/#/cases/'+encodeURIComponent(suite)+'/'+encodeURIComponent(caseId);
  return `<a class="case-link" href="${href}" data-case-id="${esc(caseId)}" data-return-tab="${esc(returnTab||activeTab)}"><code>${esc(caseId)}</code></a>`;
}

document.addEventListener('click',e=>{
  const a=e.target.closest('a.case-link[data-case-id]');
  if(!a) return;
  e.preventDefault();
  goToCase(a.dataset.caseId,a.dataset.returnTab);
});

document.querySelectorAll('.ins-tab').forEach(t=>t.onclick=()=>switchTab(t.dataset.tab));

async function syncApifox(opts={}){
  const msg=$('#syncMsg');
  const skipSafe=$('#insSkipSafe')&&$('#insSkipSafe').checked;
  if(opts.fromTab!==false) switchTab('inspect');
  setInspectRunning(true);
  msg.textContent='正在生成报告…';
  PLAN_DEF.forEach(p=>setPlanStepState(p.id,'pending'));
  const wrap=$('#inspect-result-wrap');
  if(wrap) wrap.innerHTML='<div class="ins-empty-state"><span class="ins-status run">执行中</span> 约 1–8 分钟，请勿关闭页面</div>';
  // 估算式进度（脚本无实时回报）：按典型耗时推进到 C 后停住，避免循环重置误导
  let stepIdx=0;
  const stepIds=['A','B','C','D'];
  const tick=setInterval(()=>{
    PLAN_DEF.forEach((p,i)=>setPlanStepState(p.id,i===stepIdx?'running':i<stepIdx?'done':'pending'));
    msg.textContent=`步骤 ${stepIds[stepIdx]}…`;
    if(stepIdx<(skipSafe?3:2)) stepIdx++;
  },skipSafe?4000:12000);
  try{
    const j=await apiPost('/api/apifox/sync',{skipSafe:!!skipSafe});
    if(!j.ok) throw new Error(j.error||'生成失败');
    storeInspect(j);
    const skipWas=skipSafe;
    setInspectRunning(false);
    renderInspectTab();
    if($('#insSkipSafe')&&skipWas) $('#insSkipSafe').checked=true;
    msg.textContent='报告已生成';
    if(activeTab==='coverage') await loadCoverage();
    if(activeTab==='history') await loadHistory();
  }catch(e){
    msg.textContent='失败';
    PLAN_DEF.forEach(p=>setPlanStepState(p.id,''));
    if(wrap) wrap.innerHTML=`<div class="ins-alert warn">生成失败：${esc(e.message)}</div>`;
  }finally{
    clearInterval(tick);
    setInspectRunning(false);
  }
}
function mkStat(k,v,cls){const c=el('div','home-stat');c.innerHTML=`<div class="home-stat-val ${cls||''}">${esc(v)}</div><div class="home-stat-lbl">${esc(k)}</div>`;return c;}

function summaryHtml(p){
  const label = p.summaryLabel || (p.apifoxModule && p.summary ? `${p.apifoxModule} · ${p.summary}` : (p.summary||p.apifoxModule||'—'));
  const dot = label.indexOf(' · ');
  if(dot>0){
    return `<span class="mod">${esc(label.slice(0,dot))}</span> · ${esc(label.slice(dot+3))}`;
  }
  return esc(label);
}

let COV=null;
let covSelectedDomain=null;
let covDomainCards={};
function actionEndpointHref(path){
  return '/insights?tab=coverage&q='+encodeURIComponent(path||'');
}
function actionPrompt(kind,item){
  if(kind==='coverage') return `请核对 ${item.method} ${item.path} 是否仍在契约中，并记录模块归属与覆盖决策。本轮只记录或展示缺口，不新增业务 CATALOG 用例。`;
  if(kind==='candidate') return `请复核 ${item.series} 系列候选 ${item.endpoint}（${item.candidateCount} 条候选）是否适用、是否已有其他系列覆盖，并记录结论。本轮只处理平台层缺口，不新增业务 CATALOG 用例，也不猜测 C 队列契约。`;
  return `请排查回归 #${item.runId} 的 ${item.caseId||'批量结果'}（${item.reasonType}）：先根据已有明细区分真失败、样本跳过和 fixture/门禁/环境未完成，再处理平台层原因或记录阻塞。本轮不新增业务接口用例。`;
}
function appendActionRow(list,kind,item){
  const row=el('div','ins-action-item');
  const main=el('div','ins-action-main');
  const title=el('div','ins-action-title');
  const tools=el('div','ins-action-tools');
  if(kind==='coverage') title.textContent=`未覆盖：${item.method} ${item.path}`;
  else if(kind==='candidate') title.textContent=`${item.series} 候选待落地：${item.endpoint}`;
  else title.textContent=`回归 #${item.runId}${item.caseId?' · '+item.caseId:''} · ${item.reasonType}`;
  main.append(title);
  const meta=el('div','ins-action-meta');
  if(kind==='coverage') meta.textContent=item.summaryLabel||item.apifoxModule||'尚无关联用例';
  else if(kind==='candidate') meta.textContent=`候选 ${item.candidateCount} 条；属于 ${item.series} 系列评分卡零用例端点`;
  else meta.textContent=item.reason||'';
  main.append(meta);
  const hasCoveragePath=!!(COV&&COV.paths.some(p=>p.path===item.path&&(!item.method||p.method===item.method)));
  if(item.path&&(kind==='coverage'||(kind==='candidate'&&hasCoveragePath))){
    const link=el('a','btn-ghost');link.href=actionEndpointHref(item.path);link.textContent='查看接口';
    tools.append(link);
  }
  if(kind==='history'&&item.caseId){
    const link=el('span');link.innerHTML=caseLinkHtml(item.caseId,'coverage');
    tools.append(link);
  }
  const copy=el('button','btn-ghost');copy.type='button';copy.textContent='复制 Agent 提示';
  const prompt=actionPrompt(kind,item);
  copy.onclick=()=>copyText(prompt,copy);
  tools.append(copy);
  row.append(main,tools);list.append(row);
}
function renderInsightActions(stack,actions){
  const c=actions&&actions.coverage||{},candidate=actions&&actions.candidates||{},history=actions&&actions.history||{};
  const mod=appendInsMod(stack,{
    id:'insActionItems',title:'下一步处理',badge:'行动清单',variant:'ops',
    desc:'按未覆盖接口、候选未落地和近期失败 / 未完成分组；评分卡按 R/F/D/E 系列分别统计。',
  });
  const stats=el('div','home-stats');
  [
    mkStat('近期问题回归',history.runsWithIssues||0,(history.runsWithIssues||0)?'red':'green'),
    mkStat('未覆盖 path',c.uncoveredCount||0,(c.uncoveredCount||0)?'amber':'green'),
    mkStat('候选未落地项',candidate.gapCount||0,(candidate.gapCount||0)?'amber':'green'),
    mkStat('候选已落地 / 应覆盖',`${candidate.realizedEndpoints===null?'n/a':(candidate.realizedEndpoints||0)} / ${candidate.expectedEndpoints||0}`,''),
  ].forEach(x=>stats.append(x));
  mod.bd.append(stats);
  const groups=el('div','ins-action-groups');
  const addGroup=(title,items,kind,empty,{collapseByModule=false}={})=>{
    const group=el('section','ins-action-group');
    const h=el('h3');h.textContent=title;group.append(h);
    if(!items.length){group.append(Object.assign(el('div','ins-empty-state'),{textContent:empty}));}
    else if(collapseByModule){
      const byModule=new Map();
      items.forEach(item=>{
        const name=String(item.module||item.apifoxModule||'未归类');
        if(!byModule.has(name))byModule.set(name,[]);
        byModule.get(name).push(item);
      });
      [...byModule.entries()].sort((a,b)=>a[0].localeCompare(b[0],'zh-CN')).forEach(([name,rows])=>{
        const details=el('details','ins-action-module');
        const summary=el('summary');
        summary.textContent=`${name} · ${rows.length} 条`;
        details.append(summary);
        const list=el('div','ins-action-list');
        rows.forEach(item=>appendActionRow(list,kind,item));
        details.append(list);
        group.append(details);
      });
    }else{const list=el('div','ins-action-list');items.forEach(item=>appendActionRow(list,kind,item));group.append(list);}
    groups.append(group);
  };
  addGroup(`近期失败 / 跳过 / 未完成 · ${history.runsWithIssues||0} 次回归`,history.items||[],'history','近期回归没有失败、跳过或未完成结果。');
  addGroup(`未覆盖接口 · ${c.uncoveredCount||0} 条（展示 ${((c.items)||[]).length} 条）`,c.items||[],'coverage','当前索引没有未覆盖接口。',{collapseByModule:true});
  const candidateItems=(candidate.groups||[]).flatMap(g=>(g.items||[]).map(item=>({...item,series:g.series})));
  const candidateEmpty=candidate.available?'候选评分卡中没有零用例端点。':'候选评分卡暂不可用；请查看下方提示中的修复命令。';
  addGroup(`候选未落地 · ${candidate.gapCount||0} 项（展示 ${candidateItems.length} 项）`,candidateItems,'candidate',candidateEmpty,{collapseByModule:true});
  mod.bd.append(groups);
  (actions&&actions.warnings||[]).forEach(w=>{const warn=el('div','ins-action-warning');warn.textContent=w;mod.bd.append(warn);});
  return stack;
}
function setCovDomainInUrl(domain){
  const u=new URL(location.href);
  if(domain) u.searchParams.set('domain',domain);
  else u.searchParams.delete('domain');
  history.replaceState(null,'',u);
}
function highlightDomainCards(){
  Object.entries(covDomainCards).forEach(([name,card])=>{
    card.classList.toggle('on',name===covSelectedDomain);
  });
}
function renderCaseLinksCell(ids){
  const tdC=el('td','summary-cell');
  const LIMIT=8;
  const linkHtml=ids.slice(0,LIMIT).map(id=>caseLinkHtml(id,'coverage')).join(' ');
  if(ids.length>LIMIT){
    tdC.innerHTML=`${linkHtml} <a href="#" class="cov-more">+${ids.length-LIMIT} 更多</a>`;
    tdC.querySelector('.cov-more').onclick=(e)=>{e.preventDefault();tdC.innerHTML=ids.map(id=>caseLinkHtml(id,'coverage')).join(' ');};
  }else{
    tdC.innerHTML=linkHtml||'—';
  }
  return tdC;
}
async function loadCoverage(){
  if(showDiagnosticSetup('coverage','contract'))return;
  const box=$('#tab-coverage');
  let coverageError='';
  try{COV=await api('/api/coverage');}catch(e){COV=null;coverageError=e.message||String(e);}
  let actionData=null;
  try{actionData=await api('/api/insights/actions');}catch(e){console.warn('insights actions',e);}
  if(coverageError){
    box.innerHTML='';
    const stack=insModStackEl(box);
    if(actionData) renderInsightActions(stack,actionData);
    else{
      const actionMod=appendInsMod(stack,{title:'下一步处理',badge:'行动清单',variant:'ops'});
      actionMod.bd.innerHTML='<div class="ins-empty-state">行动清单暂不可用；请检查本机服务，再看回归历史。</div>';
    }
    const indexMod=appendInsMod(stack,{title:'覆盖索引',badge:'可选产物',variant:'readonly'});
    const state=el('div','ins-empty-state');
    state.textContent=coverageError.includes('PLATFORM_PACK_DATA_DIR')
      ? `缺少配置名 PLATFORM_PACK_DATA_DIR。请在 .env.local 配置可写数据目录后运行 python3 scripts/gen_apifox_coverage_wiki.py。`
      : `覆盖索引 coverage.json 尚未生成或不可读（${coverageError}）。下一步运行 python3 scripts/gen_apifox_coverage_wiki.py；如提示缺少路径配置，按报错补齐 PLATFORM_PACK_DATA_DIR / PLATFORM_APIFOX_INDEX / PLATFORM_OAS_BASELINE。`;
    indexMod.bd.append(state);
    return;
  }
  const urlDomain=new URLSearchParams(location.search).get('domain');
  if(urlDomain) covSelectedDomain=urlDomain;
  $('#genAt').textContent='覆盖生成于 '+COV.generatedAt;
  const covPaths=COV.paths.filter(p=>p.covered).length;
  const apiTotal=COV.apifoxPaths;
  const rate=apiTotal?Math.round(covPaths/apiTotal*100):0;
  const dom={};
  COV.paths.forEach(p=>{const d=p.domain||'其它';(dom[d]=dom[d]||{total:0,cov:0,cases:0});dom[d].total++;if(p.covered)dom[d].cov++;dom[d].cases+=p.caseCount;});
  const stack=insModStackEl(box);
  if(actionData) renderInsightActions(stack,actionData);
  else{
    const actionMod=appendInsMod(stack,{title:'下一步处理',badge:'行动清单',variant:'ops'});
    actionMod.bd.innerHTML='<div class="ins-empty-state">行动清单暂不可用；可查看下方覆盖视图与回归历史。</div>';
  }
  const ovMod=appendInsMod(stack,{
    title:'覆盖概览',
    desc:`覆盖生成于 ${COV.generatedAt}`,
    badge:'统计',
    variant:'readonly',
  });
  const stats=el('div','home-stats');
  [mkStat('自动化用例',COV.totalCases,''),mkStat('已覆盖路径',covPaths,'green'),mkStat('Apifox 在线路径',apiTotal,''),mkStat('覆盖率',rate+'%',rate>=60?'green':rate>=30?'amber':'red')].forEach(x=>stats.append(x));
  ovMod.bd.append(stats);

  const domMod=appendInsMod(stack,{
    title:'按业务域覆盖',
    desc:'点击卡片查看该域接口明细',
    badge:'分布',
    variant:'readonly',
  });
  const grid=el('div','domain-grid');
  covDomainCards={};
  Object.entries(dom).sort((a,b)=>b[1].total-a[1].total).forEach(([name,s])=>{
    const r=Math.round(s.cov/s.total*100);
    const d=el('div','domain-card');
    d.innerHTML=`<div class="name">/${esc(name)}</div><div class="stat"><span>覆盖 ${s.cov}/${s.total}</span><span>${s.cases} 用例</span></div><div class="bar"><i style="width:${r}%;background:${r>=60?'var(--green)':r>=30?'var(--warn)':'var(--red)'}"></i></div>`;
    d.onclick=()=>selectCovDomain(name,true);
    covDomainCards[name]=d;
    grid.append(d);
  });
  domMod.bd.append(grid);

  const listMod=appendInsMod(stack,{
    id:'covListMod',
    title:'接口明细',
    desc:'未覆盖 / 已覆盖 / 全部接口筛选',
    badge:'列表',
    variant:'readonly',
  });
  const sec2=el('div','home-section-row');sec2.id='covDetailAnchor';
  sec2.innerHTML='<h3 class="ins-subtitle" id="covListTitle">未覆盖接口（Apifox 有 / 无用例）</h3>';
  listMod.bd.append(sec2);
  const domainBar=el('div','cov-domain-bar');domainBar.id='covDomainBar';domainBar.style.display='none';listMod.bd.append(domainBar);
  const flt=el('div','filter');
  const view=el('select');view.id='covView';
  view.innerHTML='<option value="uncovered">未覆盖接口</option><option value="covered">已覆盖接口（用例反查）</option><option value="all">全部接口</option>';
  const inp=el('input');inp.id='covSearch';inp.placeholder='过滤路径 / 模块 / 摘要 / 用例 ID…';
  const requestedPath=new URLSearchParams(location.search).get('q');
  if(requestedPath){inp.value=requestedPath;view.value='all';}
  const sel=el('select');sel.id='covModule';
  flt.append(view,inp,sel);listMod.bd.append(flt);
  const tblWrap=el('div','cov-table-wrap');tblWrap.id='covTableWrap';listMod.bd.append(tblWrap);
  const updateDomainBar=()=>{
    const bar=$('#covDomainBar');
    if(!covSelectedDomain){bar.style.display='none';bar.innerHTML='';return;}
    const s=dom[covSelectedDomain]||{cov:0,total:0};
    bar.style.display='flex';
    bar.innerHTML=`<span class="cov-domain-chip">/${esc(covSelectedDomain)}<button type="button" title="清除域筛选" aria-label="清除域筛选">×</button></span><span class="cov-domain-hint">${s.cov} 已覆盖 · ${s.total-s.cov} 未覆盖 · 共 ${s.total} 条路径</span>`;
    bar.querySelector('button').onclick=()=>selectCovDomain(null,false);
  };
  const fillModules=()=>{
    const mode=view.value;
    const pool=COV.paths.filter(p=>{
      if(covSelectedDomain&&(p.domain||'其它')!==covSelectedDomain) return false;
      if(mode==='covered') return p.covered;
      if(mode==='uncovered') return !p.covered;
      return true;
    });
    sel.innerHTML='<option value="">全部 Apifox 模块</option>'+[...new Set(pool.map(p=>p.apifoxModule).filter(Boolean))].sort().map(m=>`<option>${esc(m)}</option>`).join('');
  };
  const updateTitle=()=>{
    const mode=view.value;
    if(covSelectedDomain){
      const s=dom[covSelectedDomain]||{cov:0,total:0};
      if(mode==='all') $('#covListTitle').textContent=`/${covSelectedDomain} 接口明细（${s.cov} 已覆盖 / ${s.total-s.cov} 未覆盖）`;
      else if(mode==='covered') $('#covListTitle').textContent=`/${covSelectedDomain} · 已覆盖接口 → 测试用例`;
      else $('#covListTitle').textContent=`/${covSelectedDomain} · 未覆盖接口`;
    }else if(mode==='covered'){
      $('#covListTitle').textContent='已覆盖接口 → 测试用例（点用例 ID 跳转面板）';
    }else if(mode==='all'){
      $('#covListTitle').textContent='全部接口（按覆盖状态）';
    }else{
      $('#covListTitle').textContent='未覆盖接口（Apifox 有 / 无用例）';
    }
  };
  const render=()=>{
    const mode=view.value;
    updateTitle();
    const q=(inp.value||'').toLowerCase();
    const msel=sel.value;
    const rows=COV.paths
      .filter(p=>!covSelectedDomain||(p.domain||'其它')===covSelectedDomain)
      .filter(p=>mode==='all'?true:mode==='covered'?p.covered:!p.covered)
      .filter(p=>!msel||p.apifoxModule===msel)
      .filter(p=>!q||p.path.toLowerCase().includes(q)||(p.summaryLabel||p.summary||'').toLowerCase().includes(q)||(p.apifoxModule||'').toLowerCase().includes(q)||(p.cases||[]).some(id=>id.toLowerCase().includes(q)))
      .sort((a,b)=>{
        if(mode!=='all') return 0;
        if(a.covered!==b.covered) return a.covered?1:-1;
        return (a.path||'').localeCompare(b.path||'');
      });
    tblWrap.innerHTML='';
    if(!rows.length){
      tblWrap.className='';
      const label=mode==='all'?'接口':mode==='covered'?'已覆盖接口':'未覆盖接口';
      tblWrap.innerHTML=`<div class="empty">该筛选下无${label}</div>`;
      return;
    }
    tblWrap.className='cov-table-wrap';
    const table=el('table','cov-table');
    const thead=el('thead');
    const hr=el('tr');
    const showStatus=mode==='all';
    const showCases=mode==='covered'||mode==='all';
    const heads=showStatus?['状态','方法','路径','Apifox 摘要']:['方法','路径','Apifox 摘要'];
    if(showCases) heads.push('用例');
    heads.forEach((h,i)=>{
      const th=el('th');th.textContent=h;
      if(h==='状态') th.className='col-status';
      else if(h==='方法') th.className='col-method';
      else if(h==='路径') th.className='col-path';
      else th.className='col-summary';
      hr.append(th);
    });
    thead.append(hr);table.append(thead);
    const tbody=el('tbody');
    rows.forEach(p=>{
      const tr=el('tr');
      if(showStatus){
        const tdSt=el('td');
        tdSt.innerHTML=`<span class="pill ${p.covered?'ok':'no'}">${p.covered?'已覆盖':'未覆盖'}</span>`;
        tr.append(tdSt);
      }
      const tdM=el('td');tdM.innerHTML=`<span class="pill ${p.covered?'ok':'dim'}">${esc(p.method)}</span>`;
      const tdP=el('td');tdP.innerHTML=`<code>${esc(p.path)}</code>`+(p.notInApifox?' <span class="pill dim" title="Apifox 未收录该路径">未收录</span>':'');
      const tdS=el('td','summary-cell');tdS.innerHTML=summaryHtml(p);
      tr.append(tdM,tdP,tdS);
      if(showCases){
        if(p.covered) tr.append(renderCaseLinksCell(p.cases||[]));
        else{const c=el('td','summary-cell');c.textContent='—';tr.append(c);}
      }
      tbody.append(tr);
    });
    table.append(tbody);tblWrap.append(table);
  };
  window.selectCovDomain=(name,scroll)=>{
    covSelectedDomain=name;
    setCovDomainInUrl(name);
    highlightDomainCards();
    updateDomainBar();
    if(name) view.value='all';
    else view.value='uncovered';
    fillModules();
    render();
    if(scroll&&name){
      requestAnimationFrame(()=>$('#covDetailAnchor').scrollIntoView({behavior:'smooth',block:'start'}));
    }
  };
  view.onchange=()=>{fillModules();render();};
  inp.oninput=render;sel.onchange=render;
  highlightDomainCards();
  updateDomainBar();
  if(covSelectedDomain||requestedPath) view.value='all';
  fillModules();render();
  if(covSelectedDomain){
    requestAnimationFrame(()=>$('#covDetailAnchor').scrollIntoView({behavior:'smooth',block:'start'}));
  }
}

async function loadEnvPreflight(){
  const box=$('#tab-env-preflight');
  box.innerHTML='<div class="empty">正在检查本机配置名称…</div>';
  try{
    const report=await api('/api/env-preflight');
    const stack=insModStackEl(box);
    const intro=appendInsMod(stack,{
      title:'本机环境预检',badge:'只读',variant:'ops',
      desc:'只检查配置项是否存在，不登录、不连接数据库、不访问 Apifox，也不会显示配置值。',
    });
    const summary=el('div','ins-banner');
    summary.setAttribute('role','status');
    summary.textContent=report.summary||'环境预检完成。';
    intro.bd.append(summary);
    const refresh=el('button','btn-sync');
    refresh.type='button';refresh.textContent='重新检查';refresh.onclick=()=>loadEnvPreflight();
    intro.bd.append(refresh);

    (report.groups||[]).forEach(group=>{
      const mod=appendInsMod(stack,{
        title:group.name,
        badge:group.ready?'就绪':(group.blocking?'缺配置':'可选'),
        variant:group.ready?'readonly':'ops',
      });
      const missing=group.missing||[];
      const status=el('div','ins-banner');
      status.textContent=missing.length?`缺少配置名：${missing.join('、')}`:'无缺少配置项';
      mod.bd.append(status);
      if(group.note){const note=el('p','muted');note.textContent=group.note;mod.bd.append(note);}
      (group.sections||[]).forEach(section=>{
        const row=el('div','ins-banner');
        if(section.state==='not_configured') row.textContent=`${section.name}：未配置（可留空）；如需此功能，${section.any_is_enough?'配置其一':'需配置'} ${section.missing.join('、')}`;
        else if(section.missing&&section.missing.length) row.textContent=`${section.name}：配置不完整，缺少 ${section.missing.join('、')}`;
        else row.textContent=`${section.name}：已配置`;
        mod.bd.append(row);
      });
    });

    const modules=report.modules||[];
    const moduleMod=appendInsMod(stack,{
      title:'按模块查看用例目录',badge:`${modules.length} 个模块`,variant:'readonly',
      desc:'业务身份与场景样本由当前 pack 的统一账号池提供；缺少角色或场景时，对应用例会标记未完成。',
    });
    if(!modules.length){
      moduleMod.bd.innerHTML='<div class="ins-empty-state">当前用例模块不可用。</div>';
    }else{
      modules.forEach(module=>{
        const row=el('div','ins-banner');
        row.textContent=`${module.module}：${(module.suite_ids||[]).join('、')||'无 suite 声明'}`;
        moduleMod.bd.append(row);
      });
    }
    (report.warnings||[]).forEach(warning=>{
      const note=el('div','ins-banner');note.textContent=warning;moduleMod.bd.append(note);
    });
  }catch(e){
    box.innerHTML=`<div class="empty">环境预检暂不可用：${esc(e.message)}</div>`;
  }
}

// 流程步骤是可选模块：项目没有启用时不加载任何组件，历史页保持原样。
let flowStepsReady=null,openRunId=null;
function openFlowSteps(){
  flowStepsReady ||= api('/api/platform').then(async data=>{
    if(!data.flowSteps) return null;
    await import('/assets/flow-steps/page.js');
    flowSteps=await FlowSteps.open({
      isBusy:()=>inspectRunning,
      onLock:()=>setInspectRunning(inspectRunning),
      onFinished:async result=>{
        if(result.runId) openRunId=result.runId;
        if(activeTab==='history') await loadHistory();
      },
    });
    setInspectRunning(inspectRunning);
    return flowSteps;
  }).catch(error=>{console.warn('flow steps',error);flowStepsReady=null;return null;});
  return flowStepsReady;
}
function attachFlowSteps(flow,stack,listMod,table,runs){
  const box=el('div');box.style.scrollMarginTop='110px';
  listMod.mod.before(box);
  const show=(id,focus)=>{
    openRunId=id;box.replaceChildren();
    const mod=appendInsMod(box,{title:'运行详情 #'+id,desc:'展开案例看步骤，点开步骤看请求和响应',badge:'详情',variant:'readonly'});
    const content=el('div'),close=el('button','btn-ghost');close.type='button';close.textContent='收起详情';close.style.marginTop='12px';
    close.onclick=()=>{openRunId=null;box.replaceChildren();$('[data-run="'+id+'"]',table)?.focus();};
    mod.bd.append(content,close);
    if(focus){const heading=$('h2',mod.mod);heading.tabIndex=-1;box.scrollIntoView({block:'start'});heading.focus({preventScroll:true});}
    flow.showRun(content,id);
  };
  $('thead tr',table).append(Object.assign(el('th'),{textContent:'步骤'}));
  table.querySelectorAll('tbody tr').forEach((row,index)=>{
    const id=runs[index].id,cell=el('td'),button=el('button','btn small');
    button.type='button';button.textContent='详情';button.dataset.run=id;button.setAttribute('aria-label','查看运行 #'+id+' 的详情');
    button.onclick=()=>show(id,true);cell.append(button);row.append(cell);
  });
  stack.append(flow.node);
  if(openRunId) show(openRunId,false);
}

async function loadHistory(){
  const box=$('#tab-history');box.innerHTML='<div class="empty">加载中…</div>';
  const flow=await openFlowSteps();
  let runs,sum;
  try{runs=await api('/api/history?limit=50');sum=await api('/api/history/summary?days=30');}
  catch(e){box.innerHTML=`<div class="empty">${esc(e.message)}</div>`;return;}
  if(!runs.length){box.innerHTML='<div class="empty">暂无回归记录。跑一次 SAFE 或执行 <code>scripts/run_nightly.sh</code> 后再看。</div>';return;}
  const last=runs[0];
  const stack=insModStackEl(box);
  const ovMod=appendInsMod(stack,{title:'回归概览',desc:'近 30 天 SAFE 运行统计',badge:'统计',variant:'readonly'});
  const stats=el('div','home-stats');
  const lastGap=(last.skipped||0)+(last.incomplete||0);
  const lastTone=last.status==='passed'?'green':last.status==='failed'?'red':'amber';
  [mkStat('最近一次',`${last.passed}/${last.total} · 失败 ${last.failed||0} · 缺口 ${lastGap}`,lastTone),mkStat('记录次数',runs.length,''),mkStat('近30天运行',sum.reduce((a,b)=>a+b.runs,0),'')].forEach(x=>stats.append(x));
  ovMod.bd.append(stats);
  if(sum.length){
    const sp=el('div','spark');
    sum.forEach(d=>{const r=d.total?d.passed/d.total:0;const i=el('i');i.style.height=Math.max(4,r*40)+'px';if(r<1)i.className='bad';i.title=`${d.day} 通过 ${d.passed}/${d.total} · 失败 ${d.failed||0} · 跳过 ${d.skipped||0} · 未完成 ${d.incomplete||0}`;sp.append(i);});
    ovMod.bd.append(Object.assign(el('p','muted'),{textContent:'近 30 天通过率趋势',style:'font-size:12px;margin:10px 0 6px'}));
    ovMod.bd.append(sp);
  }
  const listMod=appendInsMod(stack,{title:'回归记录',desc:'按时间倒序',badge:'列表',variant:'readonly'});
  const t=el('table','data-table');
  t.innerHTML=`<thead><tr><th>#</th><th>时间</th><th>模式</th><th>范围</th><th>来源</th><th>结果</th><th class="num">耗时</th></tr></thead><tbody>${
    runs.map(r=>{const tone=r.status==='passed'?'ok':r.status==='failed'?'no':'warn';return `<tr><td>${r.id}</td><td>${fmtTs(r.ts)}</td><td>${esc(r.mode)}</td><td class="muted">${esc(r.suite||'全部')}</td><td class="muted">${esc(r.source)}</td><td><span class="pill ${tone}">通过 ${r.passed}/${r.total} · 失败 ${r.failed||0} · 跳过 ${r.skipped||0} · 未完成 ${r.incomplete||0}</span></td><td class="num muted">${r.duration_ms?(r.duration_ms/1000).toFixed(1)+'s':'—'}</td></tr>`;}).join('')
  }</tbody>`;
  listMod.bd.append(t);
  if(runs.length>=2){
    const mod=appendInsMod(stack,{title:'执行对比',desc:'对比用例状态、断言差异及契约指纹变化；不会重新运行用例',badge:'只读',variant:'readonly'});
    const before=el('select'),after=el('select');before.setAttribute('aria-label','基线运行');after.setAttribute('aria-label','对比运行');
    runs.forEach(r=>{for(const select of [before,after]){const option=el('option');option.value=String(r.id);option.textContent='#'+r.id+' · '+fmtTs(r.ts)+' · '+r.status;select.append(option);}});
    before.value=String(runs[1].id);after.value=String(runs[0].id);
    const button=el('button','btn');button.type='button';button.textContent='对比两次执行';const output=el('pre');output.style.whiteSpace='pre-wrap';
    button.onclick=async()=>{button.disabled=true;try{const diff=await api('/api/history/compare?before='+encodeURIComponent(before.value)+'&after='+encodeURIComponent(after.value));output.textContent=JSON.stringify(diff,null,2);}catch(error){output.textContent=error.message;}finally{button.disabled=false;}};
    mod.bd.append(before,after,button,output);
  }
  if(flow) attachFlowSteps(flow,stack,listMod,t,runs);
}

async function loadFlaky(){
  const box=$('#tab-flaky');box.innerHTML='<div class="empty">加载中…</div>';
  let report;
  try{const r=await fetch('/api/flaky?window=10');report=await r.json();if(!report.ok)throw new Error(report.error||'error');}catch(e){box.innerHTML=`<div class="empty">${esc(e.message)}</div>`;return;}
  const rows=report.data,bound='compared' in report; // 项目登记了被测版本时才有 compared，按同一版本比较
  const stack=insModStackEl(box);
  const mod=appendInsMod(stack,{
    title:'Flaky 用例',
    desc:bound?'每个用例看近 10 次执行，只有同一源项目提交、同一份平台代码下既通过又失败的才列出':'近 10 次执行内时通时不通的用例',
    badge:'分析',
    variant:'readonly',
  });
  if(bound){
    const scope=el('p','ins-mod-desc');
    scope.textContent=`参与统计 ${report.compared} 条；另有 ${report.excluded} 条记录缺源项目提交号或代码指纹（以前的旧记录，或当时证明不了服务版本），无法判断是否同一版本，没有参与统计。`;
    mod.bd.append(scope);
    if(!rows.length){const empty=el('div','empty');empty.textContent=report.excluded?'能确认版本的记录里没有不稳定用例；被排除的记录没有检查，不代表它们都稳定。':'没有发现不稳定用例。';mod.bd.append(empty);return;}
  }
  if(!rows.length){mod.bd.innerHTML='<div class="empty">未检测到 flaky 用例（需累积多次回归后才有数据）。</div>';return;}
  const t=el('table','data-table');
  t.innerHTML=`<thead><tr><th>用例 ID</th>${bound?'<th>源项目提交</th>':''}<th>样本数</th><th>通过</th><th>通过率</th><th>稳定度</th></tr></thead><tbody>${
    rows.map(r=>`<tr><td>${caseLinkHtml(r.case_id,'flaky')}</td>${bound?`<td>${esc(r.sourceCommit.slice(0,10))}</td>`:''}<td class="num">${r.samples}</td><td class="num">${r.passed}</td><td class="num">${Math.round(r.pass_rate*100)}%</td><td><div class="bar"><i style="width:${r.pass_rate*100}%;background:var(--warn)"></i></div></td></tr>`).join('')
  }</tbody>`;
  mod.bd.append(t);
}

/* ========== 异常日志审计（只读 SSH） ========== */
let errorLogMeta=null;
let errorLogEnv='test';
let errorLogRunning=false;
let errorLogEs=null;
let errorLogLastResult=null;
let errorLogReportRaw=false;
let errorLogReports=[];
let errorLogDetails=null; // {groups:[...], details_file}
let errorLogDetailsFile='';
let errorLogCodeMap={}; // code -> {message, enum, name}

function abortErrorLogStream(){
  if(errorLogEs){try{errorLogEs.close();}catch(e){} errorLogEs=null;}
  errorLogRunning=false;
}

function detailKey(service, fingerprint){
  return String(service||'')+'\0'+String(fingerprint||'');
}

function elogFingerprintLabel(fp, label){
  if(label && label!==fp) return label;
  const s=String(fp||'');
  const m=s.match(/\[code=(\d+)\]/);
  if(!m) return s;
  const info=errorLogCodeMap[m[1]];
  return info&&info.message ? `${s} — ${info.message}` : s;
}

function buildDetailsIndex(payload){
  const map=new Map();
  (payload&&payload.groups||[]).forEach(g=>{
    map.set(detailKey(g.service,g.fingerprint), g);
  });
  return map;
}

async function loadErrorLogDetails(reportFile){
  errorLogDetails=null;
  errorLogDetailsFile='';
  if(!reportFile) return null;
  try{
    const data=await api('/api/error-log/details?env='+encodeURIComponent(errorLogEnv)+'&file='+encodeURIComponent(reportFile));
    errorLogDetails=data;
    errorLogDetailsFile=data.details_file||reportFile;
    return data;
  }catch(e){
    console.warn('error-log details', e);
    return null;
  }
}

function closeErrorLogModal(){
  const m=$('#elogModal');
  if(m) m.remove();
}

function openErrorLogDetailModal(group){
  closeErrorLogModal();
  const idx=buildDetailsIndex(errorLogDetails);
  const full=idx.get(detailKey(group.service, group.fingerprint));
  const details=(full&&full.details)||group.details||[];
  const backdrop=el('div','elog-modal-backdrop');
  backdrop.id='elogModal';
  backdrop.onclick=e=>{if(e.target===backdrop) closeErrorLogModal();};
  const modal=el('div','elog-modal');
  const head=el('div','elog-modal-head');
  head.innerHTML=`<div>
      <h3>${esc(group.service||'')} · ×${esc(group.count||0)}</h3>
      <div class="elog-modal-meta">${esc(group.label||group.bucket||'')}</div>
      <div class="elog-modal-meta">${esc(elogFingerprintLabel(group.fingerprint, group.fingerprint_label))}</div>
    </div>
    <button type="button" class="btn-ghost" id="elogModalClose">关闭</button>`;
  modal.append(head);

  if(!details.length){
    const empty=el('div','empty-detail');
    empty.textContent=errorLogDetails
      ? '该指纹未采集到堆栈样例（可能仅为单行 WARN/业务拒绝）。'
      : '当前报告没有详情文件。请重新执行查询以采集堆栈与上下文。';
    modal.append(empty);
  }else{
    details.forEach((d,i)=>elogAppendUnifiedDetail(modal, d, i));
  }
  backdrop.append(modal);
  document.body.append(backdrop);
  $('#elogModalClose').onclick=closeErrorLogModal;
  document.addEventListener('keydown', function onEsc(ev){
    if(ev.key==='Escape'){closeErrorLogModal();document.removeEventListener('keydown', onEsc);}
  });
}

function fmtQueryAt(ts){
  if(!ts) return '从未查询';
  return new Date(ts*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
}

/** 报告文件名 → 下拉可读标签（去掉重复日期） */
function elogReportLabel(file){
  const base=String(file||'').replace(/\.md$/,'');
  // 新格式: 2026-07-17__164725 或 2026-07-02~2026-07-17__164725
  let m=base.match(/^(\d{4}-\d{2}-\d{2})(?:~(\d{4}-\d{2}-\d{2}))?__(\d{6})$/);
  if(m){
    const range=m[2]?`${m[1]} ~ ${m[2]}`:m[1];
    const t=`${m[3].slice(0,2)}:${m[3].slice(2,4)}:${m[3].slice(4,6)}`;
    return `${range} · ${t}`;
  }
  // 旧格式: 2026-07-17_2026-07-17_20260718_164725
  m=base.match(/^(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})_(\d{8})_(\d{6})$/);
  if(m){
    const range=m[1]===m[2]?m[1]:`${m[1]} ~ ${m[2]}`;
    const t=`${m[4].slice(0,2)}:${m[4].slice(2,4)}:${m[4].slice(4,6)}`;
    return `${range} · ${t}`;
  }
  return base;
}

async function loadErrorLogTab(){
  const box=$('#tab-error-log');
  box.innerHTML='<div class="empty">加载环境状态…</div>';
  try{
    errorLogMeta=await api('/api/error-log/meta');
    errorLogCodeMap=(errorLogMeta&&errorLogMeta.error_codes)||{};
  }catch(e){
    box.innerHTML=`<div class="empty">${esc(e.message)}</div>`;
    return;
  }
  if(!errorLogMeta.envs[errorLogEnv]) errorLogEnv='test';
  renderErrorLogTab();
}

function envState(env){
  return (errorLogMeta&&errorLogMeta.envs&&errorLogMeta.envs[env])||{};
}

function renderErrorLogTab(preferReportFile){
  const box=$('#tab-error-log');
  const st=envState(errorLogEnv);
  const stack=insModStackEl(box);

  const intro=appendInsMod(stack,{
    title:'异常日志审计',
    desc:'经 SSH 只拉各服务 <code>logs/error-*.log</code>，按指纹聚合分类',
    badge:'只读 · SSH',
    variant:'readonly',
  });
  intro.bd.innerHTML=`<div class="ins-banner"><div class="split"><div class="col"><b>新类型</b>未匹配规则，优先排查</div><div class="col"><b>已知模式</b>命中常见规则，仍需关注</div></div><div class="split" style="margin-top:8px"><div class="col"><b>噪音</b>启动/框架刷屏</div><div class="col"><b>排序</b>新增靠前、复发靠后</div></div></div>`;
  const missingOps=[...(st.missing_config||[])];
  if(st.report_configured===false) missingOps.push('PLATFORM_ERROR_LOG_REPORT_DIR 或 PLATFORM_ARTIFACT_ROOT');
  if(errorLogMeta.state_error) missingOps.push(errorLogMeta.state_error);
  if(missingOps.length){
    const availability=el('div','ins-banner');
    availability.setAttribute('role','status');
    availability.textContent=`可选异常日志审计当前不可执行；缺少配置：${[...new Set(missingOps)].join('、')}。补齐本机配置后，在本页执行查询，或运行 python3 scripts/error_log_audit.py --env ${errorLogEnv} --from YYYY-MM-DD --to YYYY-MM-DD。核心面板仍可正常使用。`;
    intro.bd.append(availability);
  }
  const envBar=el('div','ins-actions');
  envBar.innerHTML=`<div class="elog-env-seg" role="group" aria-label="环境">
      <button type="button" class="${errorLogEnv==='test'?'on':''}" data-elog-env="test" aria-pressed="${errorLogEnv==='test'}">测试</button>
      <button type="button" class="${errorLogEnv==='prod'?'on':''}" data-elog-env="prod" aria-pressed="${errorLogEnv==='prod'}">生产</button>
    </div>
    <span class="elog-env-badge" data-env="${esc(errorLogEnv)}">${esc(st.label||(errorLogEnv==='prod'?'生产':'测试'))}</span>`;
  intro.bd.append(envBar);
  envBar.querySelectorAll('[data-elog-env]').forEach(btn=>{
    btn.onclick=()=>{
      if(errorLogRunning) return;
      errorLogEnv=btn.dataset.elogEnv;
      errorLogLastResult=null;
      errorLogDetails=null;
      errorLogDetailsFile='';
      renderErrorLogTab();
    };
  });

  const queryMod=appendInsMod(stack,{
    title:'查询条件',
    desc:'选择时间区间后执行 SSH 拉取',
    badge:'查询',
    variant:'ops',
  });
  const stats=el('div','home-stats elog-stats');
  [
    mkStat('上次查询', fmtQueryAt(st.last_query_at), st.last_query_at?'':'amber'),
    mkStat('已覆盖至', st.covered_until||'—', st.covered_until?'':'amber'),
    mkStat('建议起', st.suggest_from||'—',''),
    mkStat('建议止', st.suggest_to||'—',''),
  ].forEach(x=>stats.append(x));
  queryMod.bd.append(stats);
  if(st.suggest_reason){
    const reason=el('p','muted');reason.style.fontSize='12px';reason.style.margin='8px 0';
    reason.textContent=st.suggest_reason;
    queryMod.bd.append(reason);
  }
  if(st.last_range){
    const lr=el('p','muted');lr.style.fontSize='12px';lr.style.margin='0 0 10px';
    lr.textContent=`上次区间：${st.last_range.from} ~ ${st.last_range.to}`+(st.last_report?` · 报告 ${st.last_report}`:'');
    queryMod.bd.append(lr);
  }
  const form=el('div','filter');
  form.innerHTML=`<label class="muted" style="font-size:12px">从</label>
    <input type="date" id="elogFrom" value="${esc(st.suggest_from||'')}">
    <label class="muted" style="font-size:12px">到</label>
    <input type="date" id="elogTo" value="${esc(st.suggest_to||'')}">
    <button type="button" class="btn-sync" id="btnElogRun">执行查询</button>
    <span class="sync-msg" id="elogMsg"></span>`;
  queryMod.bd.append(form);
  const runButton=$('#btnElogRun');
  const auditUnavailable=st.configured===false||st.report_configured===false||Boolean(errorLogMeta.state_error);
  runButton.disabled=auditUnavailable;
  if(auditUnavailable) runButton.title='可选运维审计配置不完整';
  runButton.onclick=()=>runErrorLogAudit();
  const hosts=el('p','muted');hosts.style.fontSize='12px';hosts.style.margin='10px 0 0';
  hosts.textContent=`主机：${(st.hosts||[]).join(', ')} · 服务：${(st.services||[]).join(', ')}`;
  queryMod.bd.append(hosts);

  const resultMod=appendInsMod(stack,{
    id:'elogModResult',
    title:'查询结果',
    desc:'指纹聚合与分类统计',
    badge:'结果',
    variant:'readonly',
  });
  const resultWrap=el('div');
  resultWrap.id='elogResult';
  resultMod.bd.append(resultWrap);
  if(errorLogLastResult) showErrorLogResult(errorLogLastResult);
  else resultWrap.innerHTML='<div class="ins-empty-state">选择环境与时间后点击「执行查询」。</div>';

  const reportMod=appendInsMod(stack,{
    id:'elogModReport',
    title:'审计报告',
    desc:'历史报告 Markdown 渲染',
    badge:'报告',
    variant:'readonly',
  });
  mountErrorLogReports(reportMod.bd, preferReportFile);
}

async function mountErrorLogReports(box, preferFile){
  if($('#elog-report-section')) return;
  const sec=el('div','ins-report-section');
  sec.id='elog-report-section';
  sec.innerHTML=`<div class="ins-report-toolbar">
      <select id="elogReportSelect" aria-label="选择异常日志报告"></select>
      <button type="button" class="btn-ghost" id="btnElogToggleRaw">查看原文</button>
      <span class="ins-report-meta" id="elogReportMeta"></span>
    </div>
    <div id="elogReportBody" class="ins-report-body"></div>
    <pre id="elogReportRaw" class="ins-report-raw"></pre>`;
  box.append(sec);
  $('#elogReportSelect').onchange=function(){showErrorLogReport(this.value);};
  $('#btnElogToggleRaw').onclick=function(){
    errorLogReportRaw=!errorLogReportRaw;
    this.textContent=errorLogReportRaw?'查看渲染':'查看原文';
    const body=$('#elogReportBody'); const raw=$('#elogReportRaw');
    if(body) body.classList.toggle('hide',errorLogReportRaw);
    if(raw) raw.classList.toggle('show',errorLogReportRaw);
  };
  await initErrorLogReports(preferFile);
}

async function initErrorLogReports(preferFile){
  try{errorLogReports=await api('/api/error-log/reports?env='+encodeURIComponent(errorLogEnv));}
  catch(e){errorLogReports=[];}
  const sel=$('#elogReportSelect');
  if(!sel) return;
  if(!errorLogReports.length){
    sel.innerHTML='<option value="">（暂无报告）</option>';
    await showErrorLogReport('');
    return;
  }
  sel.innerHTML=errorLogReports.map(r=>`<option value="${esc(r.file)}">${esc(elogReportLabel(r.file))}</option>`).join('');
  const pick=preferFile&&errorLogReports.some(r=>r.file===preferFile)?preferFile:errorLogReports[0].file;
  await showErrorLogReport(pick);
}

async function showErrorLogReport(file){
  const body=$('#elogReportBody');
  const raw=$('#elogReportRaw');
  const meta=$('#elogReportMeta');
  const sel=$('#elogReportSelect');
  if(!body) return;
  if(!file){
    const st=envState(errorLogEnv);
    const missing=[...(st.missing_config||[])];
    if(st.report_configured===false)missing.push('PLATFORM_ERROR_LOG_REPORT_DIR 或 PLATFORM_ARTIFACT_ROOT');
    const message=missing.length
      ? `暂无异常日志报告；缺少配置名：${[...new Set(missing)].join('、')}。补齐后选择环境和日期执行查询，或运行 python3 scripts/error_log_audit.py --env ${errorLogEnv} --from YYYY-MM-DD --to YYYY-MM-DD。`
      : `当前还没有异常日志报告产物。选择环境和日期后点击「执行查询」，或运行 python3 scripts/error_log_audit.py --env ${errorLogEnv} --from YYYY-MM-DD --to YYYY-MM-DD。`;
    body.textContent='';
    const empty=el('div','empty');empty.textContent=message;body.append(empty);
    if(raw) raw.textContent='';
    if(meta) meta.textContent='';
    return;
  }
  if(sel&&sel.value!==file) sel.value=file;
  body.innerHTML='<div class="empty">加载中…</div>';
  try{
    const data=await api('/api/error-log/report?env='+encodeURIComponent(errorLogEnv)+'&file='+encodeURIComponent(file));
    if(raw) raw.textContent=data.content||'';
    if(meta) meta.textContent=(data.path||file)+' · '+fmtTs(data.mtime||0);
    body.innerHTML=renderInspectMd(data.content||'');
    body.classList.toggle('hide',errorLogReportRaw);
    if(raw) raw.classList.toggle('show',errorLogReportRaw);
    if(data.details_file) await loadErrorLogDetails(file);
    else {errorLogDetails=null; errorLogDetailsFile='';}
    mountErrorLogDetailsList();
  }catch(e){
    body.innerHTML=`<div class="empty">${esc(e.message)}</div>`;
  }
}

function mountErrorLogDetailsList(){
  const sec=$('#elog-report-section');
  if(!sec) return;
  let box=$('#elogDetailsList');
  if(box) box.remove();
  if(!errorLogDetails||!(errorLogDetails.groups||[]).length) return;
  box=el('div');
  box.id='elogDetailsList';
  box.style.marginTop='16px';
  const title=el('div','home-section-row');
  title.innerHTML='<h2 class="home-section" style="font-size:16px">指纹详情（点击查看堆栈）</h2>';
  box.append(title);
  const groups=[...(errorLogDetails.groups||[])].sort((a,b)=>{
    const sa=a.seen_before?1:0, sb=b.seen_before?1:0;
    if(sa!==sb) return sa-sb;
    return (b.count||0)-(a.count||0);
  });
  const firstN=groups.filter(g=>!g.seen_before).length;
  const againN=groups.length-firstN;
  const showOccur=firstN>0 && againN>0;
  const hint=el('p','elog-row-hint');
  if(showOccur) hint.textContent=`共 ${groups.length} 条 · 本次新增 ${firstN} / 复发 ${againN}`;
  else hint.textContent=`共 ${groups.length} 条含上下文/堆栈样例`;
  box.append(hint);
  const wrap=el('div','cov-table-wrap');
  wrap.style.maxHeight='320px';
  const table=el('table','cov-table');
  table.innerHTML=showOccur
    ? `<thead><tr><th style="width:80px">相对历史</th><th style="width:110px">服务</th><th style="width:56px">次数</th><th style="width:72px">归类</th><th>指纹</th></tr></thead>`
    : `<thead><tr><th style="width:110px">服务</th><th style="width:56px">次数</th><th style="width:72px">归类</th><th>指纹</th></tr></thead>`;
  const tb=el('tbody');
  groups.slice(0,80).forEach(g=>{
    const tr=el('tr','elog-row-click');
    tr.title='点击查看堆栈与上下文';
    const pill=g.seen_before?'<span class="pill dim">复发</span>':'<span class="pill ok">本次新增</span>';
    tr.innerHTML=showOccur
      ? `<td>${pill}</td><td><code>${esc(g.service)}</code></td><td>${g.count||0}</td><td>${esc(g.bucket||'')}</td><td class="summary-cell"><code>${esc(elogFingerprintLabel(g.fingerprint, g.fingerprint_label))}</code></td>`
      : `<td><code>${esc(g.service)}</code></td><td>${g.count||0}</td><td>${esc(g.bucket||'')}</td><td class="summary-cell"><code>${esc(elogFingerprintLabel(g.fingerprint, g.fingerprint_label))}</code></td>`;
    tr.onclick=()=>openErrorLogDetailModal(g);
    tb.append(tr);
  });
  table.append(tb); wrap.append(table); box.append(wrap);
  sec.append(box);
}

function showErrorLogResult(result){
  const box=$('#elogResult');
  if(!box) return;
  box.innerHTML='';
  const t=result.totals||{};
  const head=el('div','ins-result-head');
  const newN=t.new||0;
  head.innerHTML=`<h2>查询结果</h2><span class="ins-status ${newN?'warn':'ok'}">${newN?`新类型 ${newN} 行`:'无新类型异常'}</span>`;
  box.append(head);

  const stats=el('div','home-stats');
  [
    mkStat('ERROR 行', t.lines||0, ''),
    mkStat('指纹', t.fingerprints||0, ''),
    mkStat('新类型', t.new||0, (t.new||0)?'red':'green'),
    mkStat('已知', t.known||0, ''),
    mkStat('噪音', t.noise||0, ''),
  ].forEach(x=>stats.append(x));
  box.append(stats);

  if(result.warnings&&result.warnings.length){
    const alerts=el('div','ins-alerts');
    result.warnings.forEach(w=>{
      const a=el('div','ins-alert warn');a.textContent=w;alerts.append(a);
    });
    box.append(alerts);
  }

  const svcRows=Object.entries(result.services||{}).map(([name,st])=>({
    name, total:st.total||0, neu:st.new||0, known:st.known||0, noise:st.noise||0
  })).sort((a,b)=>b.total-a.total || a.name.localeCompare(b.name));
  if(svcRows.length){
    const wrap=el('div','cov-table-wrap');
    wrap.style.marginTop='12px';
    const table=el('table','cov-table');
    table.innerHTML=`<thead><tr><th>服务</th><th class="col-status">合计</th><th class="col-status">新类型</th><th class="col-status">已知</th><th class="col-status">噪音</th></tr></thead>`;
    const tb=el('tbody');
    svcRows.forEach(r=>{
      const tr=el('tr');
      tr.innerHTML=`<td><code>${esc(r.name)}</code></td><td>${r.total}</td><td>${r.neu}</td><td>${r.known}</td><td>${r.noise}</td>`;
      tb.append(tr);
    });
    table.append(tb); wrap.append(table); box.append(wrap);
  }

  const newGroups=(result.groups||[]).filter(g=>g.bucket==='new');
  const knownGroups=(result.groups||[]).filter(g=>g.bucket==='known');
  const noiseGroups=(result.groups||[]).filter(g=>g.bucket==='noise');

  function appendGroupTable(title, groups, limit){
    if(!groups.length) return;
    const firstN=groups.filter(g=>!g.seen_before).length;
    const againN=groups.length-firstN;
    const showOccur=firstN>0 && againN>0; // 全是新增或全是复发时不展示「出现」列，避免无法分辨
    const sec=el('div','home-section-row');
    sec.style.marginTop='18px';
    sec.innerHTML=`<h2 class="home-section">${title}</h2>`;
    box.append(sec);
    const hint=el('p','elog-row-hint');
    if(showOccur) hint.textContent=`共 ${groups.length} 个 · 本次新增 ${firstN} 靠前 / 复发 ${againN} 靠后 · 点击查看堆栈`;
    else if(againN===groups.length) hint.textContent=`共 ${groups.length} 个指纹（相对历史均为复发）· 按次数排序 · 点击查看堆栈`;
    else hint.textContent=`共 ${groups.length} 个指纹（相对历史均为本次新增）· 按次数排序 · 点击查看堆栈`;
    box.append(hint);
    const wrap=el('div','cov-table-wrap');
    const table=el('table','cov-table');
    table.innerHTML=showOccur
      ? `<thead><tr><th style="width:80px">相对历史</th><th style="width:110px">服务</th><th style="width:56px">次数</th><th style="width:130px">归类</th><th>指纹</th></tr></thead>`
      : `<thead><tr><th style="width:110px">服务</th><th style="width:56px">次数</th><th style="width:130px">归类</th><th>指纹</th></tr></thead>`;
    const tb=el('tbody');
    groups.slice(0,limit).forEach(g=>{
      const tr=el('tr','elog-row-click');
      tr.title='点击查看堆栈与上下文';
      const pill=g.seen_before
        ? '<span class="pill dim">复发</span>'
        : '<span class="pill ok">本次新增</span>';
      const cells=showOccur
        ? `<td>${pill}</td><td><code>${esc(g.service)}</code></td><td>${g.count}</td><td>${esc(g.label||g.bucket||'')}</td><td class="summary-cell"><code>${esc(elogFingerprintLabel(g.fingerprint, g.fingerprint_label))}</code></td>`
        : `<td><code>${esc(g.service)}</code></td><td>${g.count}</td><td>${esc(g.label||g.bucket||'')}</td><td class="summary-cell"><code>${esc(elogFingerprintLabel(g.fingerprint, g.fingerprint_label))}</code></td>`;
      tr.innerHTML=cells;
      tr.onclick=()=>openErrorLogDetailModal(g);
      tb.append(tr);
    });
    table.append(tb); wrap.append(table); box.append(wrap);
  }

  appendGroupTable('新类型 / 待关注', newGroups, 40);
  appendGroupTable('已知模式 / 仍需关注', knownGroups, 40);
  appendGroupTable('噪音 / 可忽略', noiseGroups, 20);

  if(result.report_path){
    const p=el('div','ins-report-path');
    p.textContent='报告：'+result.report_path+(result.details_path?' · 详情：'+result.details_path:'');
    box.append(p);
  }
}

function runErrorLogAudit(){
  if(errorLogRunning) return;
  const from=$('#elogFrom')&&$('#elogFrom').value;
  const to=$('#elogTo')&&$('#elogTo').value;
  const msg=$('#elogMsg');
  if(!from||!to){
    if(msg) msg.textContent='请填写起止日期';
    return;
  }
  abortErrorLogStream();
  errorLogRunning=true;
  const btn=$('#btnElogRun');
  if(btn){btn.disabled=true;btn.textContent='查询中…';}
  if(msg) msg.textContent='连接中…';
  const resultBox=$('#elogResult');
  if(resultBox) resultBox.innerHTML='<div class="empty">拉取日志中…</div>';

  const url='/api/error-log/run-stream?env='+encodeURIComponent(errorLogEnv)
    +'&from='+encodeURIComponent(from)+'&to='+encodeURIComponent(to);
  errorLogEs=TestDockSecurity.getEvents(url);
  errorLogEs.onmessage=async (ev)=>{
    let data;
    try{data=JSON.parse(ev.data);}catch(e){return;}
    if(data.type==='progress'){
      if(msg) msg.textContent=`${data.percent||0}% · ${data.message||data.service||''}`;
      return;
    }
    if(data.type==='error'){
      abortErrorLogStream();
      if(btn){btn.disabled=false;btn.textContent='执行查询';}
      if(msg) msg.textContent='失败';
      if(resultBox) resultBox.innerHTML=`<div class="empty">${esc(data.error||'查询失败')}</div>`;
      return;
    }
    if(data.type==='complete'){
      abortErrorLogStream();
      if(btn){btn.disabled=false;btn.textContent='执行查询';}
      if(msg) msg.textContent='完成';
      errorLogLastResult=data.result||null;
      try{errorLogMeta=await api('/api/error-log/meta');}catch(e){}
      const prefer=errorLogLastResult&&errorLogLastResult.report_file;
      if(prefer) await loadErrorLogDetails(prefer);
      renderErrorLogTab(prefer);
    }
  };
  errorLogEs.onerror=()=>{
    if(!errorLogRunning) return;
    abortErrorLogStream();
    if(btn){btn.disabled=false;btn.textContent='执行查询';}
    if(msg) msg.textContent='连接中断';
    if(resultBox) resultBox.innerHTML='<div class="empty">SSE 连接中断，请重试。</div>';
  };
}

(async function init(){
  if(new URLSearchParams(location.search).get('tab')==='whitepaper'){location.replace('/whitepaper');return;}
  loadStoredInspect();
  await loadCaseIndex();
  try {
    const response=await fetch('/api/platform');
    const payload=await response.json();
    const capabilities=payload.data?.diagnostics||[];
    diagnosticCapabilities=new Set(Array.isArray(capabilities)?capabilities:[]);
    if(capabilities.includes('contract')){allowedTabs.add('inspect');allowedTabs.add('coverage');}
    if(capabilities.includes('database'))allowedTabs.add('db-inspection');
    if(capabilities.includes('error_log'))allowedTabs.add('error-log');
  } catch(error) { console.error('项目能力读取失败',error); }
  document.querySelectorAll('.ins-tab').forEach(node=>node.hidden=!allowedTabs.has(node.dataset.tab));
  const tab=new URLSearchParams(location.search).get('tab');
  if(tab&&allowedTabs.has(tab)) switchTab(tab);
  else switchTab('validate');
})();
