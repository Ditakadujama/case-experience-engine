'use strict';
const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const state = {cases:[],selected:'',focus:[],caseData:null,result:null,busy:false,viewVersion:0};
const groupLabel = {strict:'严格相似',partial:'部分相似',insufficient:'证据不足'};
const verdictLabel = {acceptable:'可接受',unacceptable:'不可接受',uncertain:'无法判断'};
const stateLabel = {onset:'新出现',stable:'稳定',persistent:'持续',worsening:'加重',improving:'改善',critical:'危重',resolved:'缓解/消失',started:'开始',stopped:'停止',unknown:'未注明变化'};
const polarityLabel = {present:'存在',absent:'否定',suspected:'疑似',unknown:'无法确认'};
const fieldLabel = {transfer_before_or_reason:'转入背景',post_transfer_condition:'按日期拆分的病情',transfer_exam_results:'带日期的检查与记录',rounds_record:'查房记录',progress_record:'病程记录',abnormal_labs_summary:'检验摘要',monitoring_data:'监测摘要',orders_execution:'医嘱执行',daily_overview:'每日概览'};
const fmt = value => String(value ?? '').replace('T00:00:00','').replace('T',' ');
let toastTimer;
function toast(message,error=false){$('toast').textContent=message;$('toast').className='toast'+(error?' error':'');clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').classList.add('hidden'),6500);}
async function api(path,options={}){
  const response=await fetch(path,options);
  const body=await response.json();
  if(!response.ok)throw new Error(typeof body.detail==='string'?body.detail:JSON.stringify(body.detail));
  return body;
}
const post=(path,data={})=>api(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
function switchTab(name){document.querySelectorAll('.tab').forEach(el=>el.classList.toggle('hidden',el.id!==`tab-${name}`));document.querySelectorAll('.nav').forEach(el=>{el.classList.toggle('active',el.dataset.tab===name);el.setAttribute('aria-current',el.dataset.tab===name?'page':'false');});if(name==='evaluation')loadMetrics();if(name==='settings')loadStatus();}
document.querySelectorAll('.nav').forEach(el=>el.addEventListener('click',()=>switchTab(el.dataset.tab)));

async function refreshCases(){
  state.cases=await api('/api/cases?from_start_date=2026-06-01');$('case-count').textContent=`${state.cases.length} 例`;
  $('case-select').innerHTML=state.cases.length?state.cases.map(c=>`<option value="${esc(c.case_key)}">${esc(c.label)} · 已完成处理 ${Number(c.ready)+Number(c.partial||0)+Number(c.failed||0)}/${c.records}</option>`).join(''):'<option value="">先导入病例数据</option>';
  if(state.cases.some(c=>c.case_key===state.selected))$('case-select').value=state.selected;
  await selectCase();
}
async function selectCase(){
  const cid=$('case-select').value;const changed=cid!==state.selected;if(changed)state.focus=[];state.selected=cid;
  if(!cid){state.caseData=null;if(!state.result)renderTimeline({records:[]});$('selected-case').textContent='被查找病例：尚未选择';$('query-state').textContent='请在「数据与模型」导入患者摘要或每日归档。';$('search').disabled=true;return;}
  const meta=state.cases.find(c=>c.case_key===cid);
  $('search').disabled=true;
  $('focus-options').innerHTML='<p class="hint">正在读取当前病例的临床问题…</p>';
  $('query-state').textContent='正在读取当前病例…';
  $('selected-case').textContent=`被查找病例：${meta.label} · ${meta.records} 个观察日`;
  $('cutoff').min=meta.first_date;$('cutoff').max=meta.last_date;
  if(changed||!$('cutoff').value||$('cutoff').value<meta.first_date||$('cutoff').value>meta.last_date)$('cutoff').value=meta.last_date;
  const selectedCutoff=$('cutoff').value;
  const detail=await api(`/api/cases/${encodeURIComponent(cid)}?cutoff=${encodeURIComponent(selectedCutoff)}`);
  if(cid!==state.selected||selectedCutoff!==$('cutoff').value)return;
  state.caseData=detail;
  const records=state.caseData.records;const facts=records.flatMap(r=>r.facts);
  const pending=records.filter(r=>r.status==='pending').length;const completed=records.length-pending;
  const concepts=[...new Set(facts.filter(f=>f.role==='current'&&['diagnosis','symptom','organ_state'].includes(f.kind)&&f.polarity!=='absent').map(f=>f.concept))];
  state.focus=state.focus.filter(x=>concepts.includes(x));
  $('focus-options').innerHTML=concepts.length?concepts.map(c=>`<button class="chip ${state.focus.includes(c)?'selected':''}" data-concept="${esc(c)}" aria-pressed="${state.focus.includes(c)}">${esc(c)}</button>`).join(''):`<p class="hint">${pending?'当前病例尚有待构建的观察日，请先构建。':'当前范围已处理，但未提取出可检索的病症。可查看本日证据片段，或选择其他病例、调整截止日期。'}</p>`;
  $('focus-options').querySelectorAll('button').forEach(b=>b.addEventListener('click',()=>{const c=b.dataset.concept;state.focus=state.focus.includes(c)?state.focus.filter(x=>x!==c):[...state.focus,c];b.classList.toggle('selected',state.focus.includes(c));b.setAttribute('aria-pressed',String(state.focus.includes(c)));}));
  $('query-state').textContent=`${meta.dataset==='synthetic'?'合成演示 · ':''}${meta.dataset==='summary'?'患者摘要 · 回顾性截取 · ':''}${records.length} 个观察日 · ${facts.length} 条事实 · 已完成处理 ${completed}/${records.length}${pending?`，${pending} 条待构建`:concepts.length?'。未选择问题时，系统自动选择主要病症。':'。当前范围没有可检索的病症。'}`;
  $('search').disabled=state.busy||pending>0||!concepts.length;
  if(!state.result)renderTimeline(detail);
}
function renderTimeline(detail,snapshot=false){
  $('query-scope').textContent=snapshot?`本次匹配使用的输入 · 至 ${detail.cutoff}${detail.snapshot_complete?'':' · 还原不完整'}`:'当前输入 · 仅显示截止范围';
  $('query-timeline').innerHTML=(detail.warnings||[]).map(w=>`<p class="notice">${esc(w)}</p>`).join('')+detail.records.map(r=>`<div class="timeline-row"><strong>${esc(r.date)}</strong> <span class="badge">${({ready:'已处理',partial:'已处理',failed:'已处理',pending:'待构建',historical:'当时处理状态未保存'})[r.status]}</span><div class="timeline-facts">${r.facts.filter(f=>f.role==='current'&&['diagnosis','symptom','organ_state'].includes(f.kind)).map(f=>`<span class="fact-pill">${esc(f.concept)} · ${esc(polarityLabel[f.polarity])}${f.state!=='unknown'?' · '+esc(stateLabel[f.state]):''}</span>`).join('')}</div>${r.warnings.length?`<details><summary>资料说明 · ${r.warnings.length}</summary><ul>${r.warnings.map(w=>`<li>${esc(w)}</li>`).join('')}</ul></details>`:''}<details><summary>查看本日证据片段</summary>${r.source_available===false?'<p class="hint">该版本原文不可用</p>':''}${Object.entries(r.fields).filter(([,v])=>v).map(([k,v])=>`<div class="quote"><strong>${esc(fieldLabel[k]||k)}</strong>${esc(v).replace(/\n/g,'<br>')}</div>`).join('')}</details></div>`).join('');
}
function changeQuery(){
  state.result=null;state.viewVersion++;localStorage.removeItem('matcher-last-result');
  $('results').innerHTML='<div class="panel empty"><h2>查询条件已更新</h2><p>开始匹配以查看新结果。</p></div>';
  $('query-timeline').innerHTML='<p class="muted">正在读取当前输入…</p>';
  $('query-scope').textContent='当前输入 · 仅显示截止范围';
  selectCase().catch(e=>toast(e.message,true));
}
$('case-select').addEventListener('change',changeQuery);
$('cutoff').addEventListener('change',changeQuery);
$('auto-focus').addEventListener('click',()=>{state.focus=[];document.querySelectorAll('.chip').forEach(b=>{b.classList.remove('selected');b.setAttribute('aria-pressed','false');});});
$('refresh').addEventListener('click',()=>refreshCases().catch(e=>toast(e.message,true)));

async function runJob(path,payload,onComplete){
  if(state.busy){toast('已有任务正在处理，请等待完成。');return;}
  state.busy=true;$('search').disabled=true;$('job-progress').classList.remove('hidden');
  try{
    const {job_id}=await post(path,payload);
    for(;;){
      const job=await api(`/api/jobs/${job_id}`);$('job-message').textContent=job.message;$('job-percent').textContent=Math.round(job.progress*100)+'%';$('job-bar').value=job.progress;
      if(job.status==='completed'){await onComplete(job.payload);break;}
      if(['failed','interrupted'].includes(job.status))throw new Error(job.message);
      await new Promise(resolve=>setTimeout(resolve,1300));
    }
  }catch(e){toast(e.message,true);$('job-message').textContent=e.message;}
  finally{state.busy=false;await refreshCases();await loadStatus();}
}
$('search').addEventListener('click',()=>runJob('/api/search',{case_id:state.selected,cutoff:$('cutoff').value,focus:state.focus,top_k:Number($('top-k').value),strategy:$('strategy').value},async r=>{await renderResult(r);toast('匹配完成');}));
const buildDone=async r=>{toast(`已处理 ${r.records} 条：完整 ${r.ready}、部分完成 ${r.partial}、失败 ${r.failed}`);await refreshCases();};
$('build-selected').addEventListener('click',()=>state.selected&&runJob('/api/build',{case_ids:[state.selected]},buildDone));
$('build-all').addEventListener('click',()=>runJob('/api/build',{case_ids:[]},buildDone));

function quote(f,side){if(!f)return '';return `<div class="quote"><strong>${side} · ${esc(f.concept)}</strong>${esc(f.evidence.quote)}<button data-evidence="${esc(f.evidence.record_key)}" data-hash="${esc(f.evidence.content_hash)}" data-field="${esc(f.evidence.field)}">${esc(f.archive_date)} · ${esc(fieldLabel[f.evidence.field]||f.evidence.field)} · 查看原文</button></div>`;}
function renderComparison(candidate,strategy){
  const p=candidate.problem_comparison;const a=candidate.alignment;
  if(!p)return '<p class="hint">该历史结果未单独保存病症对应指标，仍按当时版本展示。</p>';
  const names=p.items.filter(x=>x.status==='matched').map(x=>x.concept);
  const uncertain=p.items.filter(x=>x.status==='unknown').map(x=>x.concept);
  const ordered=['full','trajectory'].includes(strategy);
  const course=!ordered?'未核验时间顺序':a.query_stages<2?'不足两个阶段':a.coverage>0?'有对应证据':'证据不足';
  return `<div class="comparison-metrics"><div class="problem-comparison"><strong>病症对应 ${p.matched}/${p.total}</strong><p>${names.length?esc(names.join('、')):'当前对应阶段未确认共同病症。'}</p>${uncertain.length?`<p>待确认：${esc(uncertain.join('、'))}</p>`:''}</div><div class="course-comparison"><strong>病程变化：${course}</strong><p>${ordered?`变化状态与关键事实充分对应 ${Math.round((a.coverage||0)*100)}%。`:'本对照策略只比较事实，未核验阶段顺序。'}${candidate.conflicts.length?'存在关键差异，见下方说明。':''}</p></div></div><p class="hint">病症对应只说明有共同病症，不代表变化过程相同。未知状态继续保留为未知。</p>`;
}
async function renderResult(result){
  const viewVersion=++state.viewVersion;
  $('query-scope').textContent='本次匹配使用的输入';
  $('query-timeline').innerHTML='<p class="muted">正在读取本次匹配的输入版本…</p>';
  state.result=result;localStorage.setItem('matcher-last-result',result.id);
  if(state.cases.some(c=>c.case_key===result.request.case_id)){state.selected=result.request.case_id;$('case-select').value=state.selected;$('cutoff').value=result.request.cutoff;state.focus=result.focus;$('strategy').value=result.request.strategy;if(![...$('top-k').options].some(o=>o.value===String(result.request.top_k)))$('top-k').add(new Option(String(result.request.top_k),String(result.request.top_k)));$('top-k').value=String(result.request.top_k);await selectCase();}
  if(state.viewVersion!==viewVersion)return;
  const qfacts=Object.fromEntries(result.query_facts.map(f=>[f.id,f]));
  const counts={strict:0,partial:0,insufficient:0};result.candidates.forEach(c=>counts[c.group]++);
  $('results').innerHTML=`<div class="result-header"><div><h2>匹配结果 <span class="muted">${esc(result.query_label)}</span></h2><p class="muted">观察至 ${esc(result.request.cutoff)} · 候选召回 ${result.recalled} 例 · 完成比较 ${result.verified} 例</p></div><span class="badge">${result.request.strategy==='full'?'完整方案':'对照策略'}</span></div><div class="result-summary">${Object.entries(counts).map(([g,n])=>`<span class="badge ${g}">${groupLabel[g]} ${n}</span>`).join('')}</div>${!result.candidates.length?'<div class="panel empty"><h2>当前没有可返回的候选</h2><p>系统会排除同一患者和重复记录。请确认已导入并构建多位患者的病例；不会为了凑数量返回自身病例。</p></div>':''}`+result.candidates.map((c,index)=>{
    const cfacts=Object.fromEntries(c.facts.map(f=>[f.id,f]));const a=c.alignment;const existing=(result.feedback||[]).find(f=>f.candidate_id===c.case_id);
    const pairs=[...new Map((a.path||[]).flatMap(s=>s.pairs).map(p=>[p.query_fact+'|'+p.candidate_fact,p])).values()];
    return `<article class="panel candidate ${c.group}" data-candidate="${esc(c.case_id)}"><div class="candidate-heading"><div><span class="rank">${String(index+1).padStart(2,'0')}</span><h3>${esc(c.label)}</h3><div class="dates">归档 ${esc(c.dates[0])} — ${esc(c.dates[1])}</div></div><span class="badge ${c.group}">${groupLabel[c.group]}</span></div><p class="candidate-summary">${esc(c.review.summary||'按已观察的病症关系与阶段进行比较，现有证据尚不能支持全部严格条件。')}</p>${renderComparison(c,result.request.strategy)}<div class="comparison-grid"><div><h4>支持的相似点</h4><ul>${(c.review.matches||[]).length?c.review.matches.map(m=>`<li>${esc(m.reason)}</li>`).join(''):`<li>变化状态与关键事实充分对应 ${Math.round((a.coverage||0)*100)}%</li>`}</ul></div><div><h4>关键差异与信息缺口</h4><ul>${c.conflicts.map(x=>`<li class="conflict">${esc(x)}</li>`).join('')}${c.gaps.slice(0,4).map(x=>`<li>${esc(x)}</li>`).join('')}${!c.conflicts.length&&!c.gaps.length?'<li>当前核验范围内未发现明确冲突</li>':''}</ul></div></div><details><summary>病程阶段如何对应</summary><table class="alignment-table"><thead><tr><th>查询阶段</th><th>候选阶段</th><th>对应情况</th></tr></thead><tbody>${(a.path||[]).map(p=>`<tr><td>${esc(fmt(p.query_date))}</td><td>${esc(fmt(p.candidate_date))}</td><td>${p.conflicts.length?'有冲突':p.pairs.length&&p.pairs.every(x=>x.status==='matched'&&x.cost<=.35)&&!p.unmatched.length&&!(p.omitted_critical||[]).length?'有对应证据':'对应不充分'}</td></tr>`).join('')}</tbody></table><p class="hint">${a.pace?.ratio?`候选观察间隔约为查询的 ${a.pace.ratio} 倍。`:'现有时间证据不足以给出可靠速度比。'} ${esc(a.pace?.label||'')}</p></details><details><summary>查看匹配原文 · ${pairs.length} 组</summary>${pairs.map(p=>`<div class="evidence-pair">${quote(qfacts[p.query_fact],'查询')}${quote(cfacts[p.candidate_fact],'候选')}</div>`).join('')}${c.gaps.length>4?`<p class="hint">${c.gaps.map(esc).join('；')}</p>`:''}</details><div class="feedback-row"><span>这个结果是否可接受？</span>${Object.entries(verdictLabel).map(([v,label])=>`<button class="feedback-button ${existing?.verdict===v?'selected':''}" data-verdict="${v}" aria-pressed="${existing?.verdict===v}">${label}</button>`).join('')}</div><textarea class="feedback-reason" rows="1" placeholder="原因选填，不需要标注原病历" aria-label="${esc(c.label)}的评价原因">${esc(existing?.reason||'')}</textarea></article>`;
  }).join('')+`<div class="button-row"><button id="none-acceptable" class="secondary">本次没有可接受结果</button><button id="export-result" class="secondary">导出结果与证据</button></div><p class="hint">${result.dataset==='synthetic'?'合成演示数据，结果与真实病例分别统计。 ':''}${esc(result.scope)}</p>`;
  $('none-acceptable').addEventListener('click',async()=>{try{await post('/api/feedback',{result_id:result.id,verdict:'none_acceptable'});toast('已保存：本次没有可接受结果');}catch(e){toast(e.message,true);}});
  $('export-result').addEventListener('click',async()=>{try{const saved=await api('/api/results/'+result.id);const url=URL.createObjectURL(new Blob([JSON.stringify(saved,null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=url;a.download='matching-'+result.id+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}catch(e){toast(e.message,true);}});
  $('results').querySelectorAll('[data-evidence]').forEach(b=>b.addEventListener('click',()=>showEvidence(b.dataset).catch(e=>toast(e.message,true))));
  $('results').querySelectorAll('.feedback-button').forEach(b=>b.addEventListener('click',async()=>{
    const card=b.closest('[data-candidate]');try{await post('/api/feedback',{result_id:result.id,candidate_id:card.dataset.candidate,verdict:b.dataset.verdict,reason:card.querySelector('textarea').value});card.querySelectorAll('.feedback-button').forEach(el=>{el.classList.toggle('selected',el===b);el.setAttribute('aria-pressed',String(el===b));});toast('评价已保存');}catch(e){toast(e.message,true);}
  }));
  try{
    const snapshot=await api(`/api/results/${encodeURIComponent(result.id)}/query`);
    if(state.viewVersion===viewVersion)renderTimeline(snapshot,true);
  }catch(e){
    if(state.viewVersion===viewVersion)$('query-timeline').innerHTML='<p class="notice">本次输入版本读取失败，请刷新页面重试。</p>';
    throw e;
  }
}
async function showEvidence(data){const r=await api(`/api/evidence/${encodeURIComponent(data.evidence)}?content_hash=${encodeURIComponent(data.hash)}`);$('evidence-content').innerHTML=`<p>${esc(r.date)} · ${esc(fieldLabel[data.field]||data.field)}</p>${r.scope?`<p class="hint">${esc(r.scope)} 摘要截至 ${esc(r.summary_through_date)}；以下为本日所用片段。</p>`:''}<pre>${esc(r.fields[data.field]||'原文为空')}</pre>`;$('evidence-dialog').showModal();}
$('close-evidence').addEventListener('click',()=>$('evidence-dialog').close());
async function loadMetrics(){
  const m=await api('/api/evaluation');
  const percent=v=>v===null?'—':(v*100).toFixed(1)+'%';
  const table=(buckets,label)=>`<table><thead><tr><th>${label}</th><th>展示</th><th>可接受</th><th>不可接受</th><th>无法判断</th><th>未评价</th></tr></thead><tbody>${Object.entries(buckets||{}).map(([k,v])=>`<tr><td>${esc(groupLabel[k]||k)}</td><td>${v.displayed||0}</td><td>${v.acceptable||0}</td><td>${v.unacceptable||0}</td><td>${v.uncertain||0}</td><td>${v.unreviewed||0}</td></tr>`).join('')}</tbody></table>`;
  $('metrics').innerHTML=`<p class="hint">${esc(m.scope)} 失败或中断的查询任务：${m.failed_or_interrupted_search_jobs} 次，单独记录。</p>`+(m.strategies.length?m.strategies.map(s=>`<section class="panel"><h2>${esc(({full:'完整方案',vector:'单向量对照',relations:'关系对照',trajectory:'病程对照',lexical:'临时关键词检索'})[s.strategy])} · ${s.dataset==='synthetic'?'合成演示':'真实归档'}</h2><p class="hint">配置版本 ${esc(s.configuration.slice(0,12))}</p><div class="metric-grid"><div class="metric"><strong>${percent(s.acceptance)}</strong><span>已评价结果接受比例</span></div><div class="metric"><strong>${s.displayed||0}</strong><span>展示候选</span></div><div class="metric"><strong>${s.uncertain||0}</strong><span>无法判断</span></div><div class="metric"><strong>${s.unreviewed||0}</strong><span>尚未评价</span></div></div><p>完成评价的查询中，有可接受结果的比例：${percent(s.query_acceptance)}；完整评价 ${s.fully_reviewed_queries||0} 次，尚未完整评价 ${s.incompletely_reviewed_queries||0} 次。</p><p class="hint">查询 ${s.queries||0} 次：有严格相似 ${s.strict_queries||0} 次、仅部分相似 ${s.partial_queries||0} 次、仅证据不足 ${s.insufficient_queries||0} 次、无候选 ${s.empty_queries||0} 次。</p><details><summary>按排名与结果分组查看评价</summary>${table(s.by_rank,'排名')}${table(s.by_group,'结果分组')}</details></section>`).join(''):'<div class="panel empty"><h2>还没有评测记录</h2><p>完成匹配后，在候选结果下方提交评价。</p></div>');
}
$('refresh-evaluation').addEventListener('click',()=>loadMetrics().catch(e=>toast(e.message,true)));
async function loadStatus(){const s=await api('/api/status');const roles=[['DeepSeek','事实抽取与证据复核',s.settings.llm],['Qwen3','临床问题向量召回',s.settings.embedding],['BGE','候选证据重排',s.settings.reranker]];$('model-cards').innerHTML=roles.map(([name,role,m])=>`<div class="model-card"><h3>${name} <span class="badge ${m.configured?'strict':'insufficient'}">${m.configured?'已配置':'待配置'}</span></h3><p>${role}</p><span class="muted">${esc(m.model)}</span></div>`).join('');$('job-list').innerHTML=s.jobs.length?s.jobs.map(j=>`<div class="job-item"><span class="badge">${esc(j.kind)}</span><span>${esc(j.message)}</span><span class="muted">${esc(j.status)}</span></div>`).join(''):'<p class="muted">还没有后台任务</p>';$('usage').innerHTML=s.usage.length?`<table><thead><tr><th>用途</th><th>返回模型标识</th><th>调用</th><th>失败</th><th>报告 Token</th></tr></thead><tbody>${s.usage.map(u=>`<tr><td>${esc(u.role)}</td><td>${esc(u.response_model||'未提供')}</td><td>${u.calls}</td><td>${u.failures}</td><td>${u.tokens||0}</td></tr>`).join('')}</tbody></table>`:'<p class="muted">调用后显示实际服务标识与用量。</p>';}
$('check-source').addEventListener('click',async()=>{try{const s=await api('/api/source/profile');$('source-status').textContent=s.available?`${s.table}：${s.records} 条记录，${s.patients} 位患者。`:s.reason;}catch(e){toast(e.message,true);}});
$('sync-source').addEventListener('click',()=>runJob('/api/source/sync',{patient_limit:100,patient_offset:0,row_limit:100000},async r=>{const report=r.source_report||{};const skipped=Object.values(report.skipped||{}).reduce((a,b)=>a+b,0);toast(`同步完成：新增 ${r.added}、更新 ${r.changed}、跳过 ${skipped} 条无可用日期病程。`);await refreshCases();}));
$('probe').addEventListener('click',()=>runJob('/api/probe',{},async rows=>{$('probe-result').innerHTML=rows.map(r=>`<p class="notice">${esc(r.role)}：${r.ok?'连接成功':'连接未完成'} · ${esc(typeof r.detail==='string'?r.detail:JSON.stringify(r.detail))}</p>`).join('');toast('接口测试完成');}));
(async()=>{try{await refreshCases();await loadStatus();const last=new URLSearchParams(location.search).get('result')||localStorage.getItem('matcher-last-result');if(last){try{await renderResult(await api('/api/results/'+encodeURIComponent(last)));}catch{localStorage.removeItem('matcher-last-result');}}}catch(e){toast(e.message,true);}})();

$('seed-demo').addEventListener('click',async()=>{try{const r=await post('/api/demo');toast(`演示病例已载入：新增 ${r.added} 条，可选择病例后构建。`);await refreshCases();}catch(e){toast(e.message,true);}});
