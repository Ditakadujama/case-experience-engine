const $=id=>document.getElementById(id);
const isCrossCheck=document.body.dataset.workspace==='cross-check';
function lockCrossInputs(){
 if(!isCrossCheck)return ()=>{};
 const controls=[...document.querySelectorAll('input,textarea,select,button')];const prior=controls.map(e=>e.disabled);
 controls.forEach(e=>e.disabled=true);return ()=>controls.forEach((e,i)=>e.disabled=prior[i]);
}
function changedCrossInputs(){$('form').dispatchEvent(new Event('input'));}
let analysisScope='historical_document_time';
let sourceNotice='';
let savedPatientResults;
const emptyContext={patient_summary:'',recent_course:'',current_key_issues:[],current_treatments:[],organ_support:[]};
$('context').value=JSON.stringify(emptyContext,null,2);
function localDate(date){const d=new Date(date);return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,16);}
$('anchor').value=localDate(new Date());
async function api(path,options={}){const headers={'Content-Type':'application/json',...(options.headers||{})};const r=await fetch(path,{...options,headers});if(!r.ok){let message='请求失败（'+r.status+'）';try{const data=await r.json();message+='：'+(typeof data.detail==='string'?data.detail:JSON.stringify(data.detail));}catch{}throw Error(message);}return r.json();}
async function init(){try{const health=await api('/healthz');analysisScope=health.analysis_scope||'historical_document_time';const summary=analysisScope==='retrospective_summary';$('mode').textContent=health.mode==='demo'?'合成演示模式':summary?'回顾性摘要分析':'真实服务模式';$('demo').hidden=health.mode!=='demo';sourceNotice=health.mode==='demo'?'当前为合成数据与脚本模型演示，只验证工程流程，不代表临床效果。':summary?'来源：'+health.source_name+'。按摘要事件日期比较病程；累计摘要可能受后续信息影响，不能代表当时已知病情。日期仅精确到天，不支持精确治疗后小时窗口。':'已接入循迹病例召回。输入患者标识后可载入最新病程上下文；历史回放请核对比较时点。';$('notice').textContent=sourceNotice;if(summary){$('load-context').textContent='载入该患者摘要上下文';document.querySelector('footer').textContent='回顾性摘要经验仅供参考 · 累计摘要可能受后续信息影响 · MySQL 只读数据接入';}}catch(e){$('notice').textContent=e.message;}}
$('load-context').onclick=async()=>{savedPatientResults?.cancel();if(!$('patient').value.trim()){$('notice').textContent='请先输入患者标识';return;}const b=$('load-context');const release=lockCrossInputs();b.disabled=true;try{const data=await api('/case-experience/v1/context/'+encodeURIComponent($('patient').value.trim()));$('anchor').value=localDate(data.query_anchor_time);$('context').value=JSON.stringify(data.current_patient_key_context,null,2);changedCrossInputs();$('notice').textContent=(data.analysis_scope==='retrospective_summary'?'已载入最近事件日期的摘要片段，请核对日期及上下文。':'已载入最近一日原始病程记录，请核对比较时点及上下文。')+' '+sourceNotice;}catch(e){$('notice').textContent=e.message;}finally{release();b.disabled=false;}};
$('demo').onclick=async()=>{savedPatientResults?.cancel();const release=lockCrossInputs();try{const data=await api('/case-experience/v1/demo-request');$('patient').value=data.query_patient_id;$('anchor').value=localDate(data.query_anchor_time);$('question').value=data.doctor_question;$('context').value=JSON.stringify(data.current_patient_key_context,null,2);$('knowledge').value=data.fixed_knowledge.join('\n');changedCrossInputs();}catch(e){$('notice').textContent=e.message;}finally{release();}};
function el(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;}
function listGroup(root,title,items){if(!items?.length)return;const sec=el('section',undefined,'group');sec.append(el('h3',title));const ul=el('ul');for(const item of items)ul.append(el('li',typeof item==='string'?item:item.text));sec.append(ul);root.append(sec);}
function renderDecisionEpisodes(root,experience){
 const episodes=experience.decision_episodes||[];
 if(!episodes.length)return;
 const questions=new Map((experience.decision_points||[]).map(point=>[point.id,point.question]));
 const labels={DOCUMENTED_ACTION:'有行动记录',DOCUMENTED_DEFERRED:'明确暂缓',NO_ACTION_RECORDED:'未见行动记录',
   NOT_PERFORMED:'原文记载未实施',PLANNED:'计划',CANCELLED:'取消'};
 const section=el('details',undefined,'group');
 section.append(el('summary','查看历史治疗决策记录（'+episodes.length+' 条）'));
 for(const episode of episodes){
  const row=el('section',undefined,'group');
  row.append(el('h4',episode.case_id+' · '+(questions.get(episode.decision_point_id)||episode.decision_point_id)));
  row.append(el('p',(labels[episode.record_status]||episode.record_status)+' · '+(episode.comparable?'该项目可比':'该项目不可比')));
  row.append(el('p',episode.action));
  if(episode.documented_reason)row.append(el('p','原文记录的理由 · '+episode.documented_reason));
  if(!episode.decision_time)row.append(el('p','执行时点未知，无法计算小时观察窗。','hint'));
  else {
   row.append(el('p','记录的行动时点 · '+episode.decision_time));
   const windows=el('details');
   windows.append(el('summary','查看小时观察窗'));
   for(const hours of ['6','24','48','72']){
    const window=episode.hour_windows?.[hours];
    if(!window)continue;
    windows.append(el('h5',hours+' 小时观察窗'));
    if(window.censored)windows.append(el('p','随访未覆盖到该时点。','hint'));
    if(window.missing)windows.append(el('p','未见符合时间条件的观察记录。'));
    else windows.append(el('p',window.observed_at+' · '+window.text));
    for(const source of window.observation_source_refs||[])windows.append(el('p',source.source_id+' · '+source.quote,'trace'));
    for(const action of window.co_interventions||[]){
     windows.append(el('p','同期干预 · '+action.occurred_at));
     for(const source of action.source_refs||[])windows.append(el('p',source.source_id+' · '+source.quote,'trace'));
    }
    if(window.co_intervention_scope)windows.append(el('p',window.co_intervention_scope,'hint'));
   }
   row.append(windows);
  }
  if(episode.source_refs?.length){
   const sources=el('details');
   sources.append(el('summary','查看原文来源'));
   for(const source of episode.source_refs)sources.append(el('p',source.source_id+' · '+source.quote));
   row.append(sources);
  }
  section.append(row);
 }
 root.append(section);
}
function candidateLabel(c){
 const tier={primary_verified:'主要项已核实',partial_similarity:'部分相似（仅背景一致）',excluded:'排除该用途',not_comparable:'未通过可比性核验',unclassified:'未分级'}[c.experience_scope]||'未分级';
 const position=c.display_position?'第'+c.display_position+'位':'未采用';
 const origin=c.matcher_rank==null||c.matcher_rank===c.display_position?'':' · 接口第'+c.matcher_rank+'位';
 const reason=c.experience_scope==='excluded'&&c.scope_reason?' · '+c.scope_reason:(c.comparable===false&&c.rejection_reason?' · '+c.rejection_reason:'');
 return position+' · '+c.case_id+' · 相关分 '+Number(c.rerank_score).toFixed(3)+' · '+tier+origin+reason;
}
function candidateItem(c) {
 const row = el('li', candidateLabel(c), c.display_position ? '' : 'hint');
 if (!c.display_position || c.display_position > 5 || !c.comparison_evidence?.length) return row;
 const details = el('details');
 const date = c.anchor_time?.slice(0, 10) || '未知';
 details.append(el('summary', '比较日期 ' + date + ' · 查看匹配理由和原文'));
 if (c.scope_reason) details.append(el('p', c.scope_reason));
 const labels = {MATCH:'匹配', MISMATCH:'不匹配', UNKNOWN:'未知'};
 for (const item of c.comparison_evidence) {
  const label = (item.primary ? '主要项 · ' : '') + item.topic + ' · ' + (labels[item.relation] || '未知');
  details.append(el('strong', label));
  if (item.reason) details.append(el('p', item.reason));
  details.append(el('p', '当前资料 · ' + (item.current_quote || '缺少对应原句')));
  details.append(el('p', '历史资料 · ' + (item.historical_quote || '缺少对应原句')));
  if (item.event_ref) details.append(el('small', '历史记录编号 ' + item.event_ref, 'hint'));
 }
 row.append(details);
 return row;
}
function render(data){if(isCrossCheck){renderCrossCheck(data);return;}const root=$('result');root.replaceChildren();root.hidden=false;$('empty').hidden=true;const experience=data.experience||data;$('status').textContent=data.status;root.append(el('p','请求 '+data.request_id+' · 记录 '+data.trace_id,'trace'));if(data.analysis_scope==='retrospective_summary'||experience.provenance?.analysis_scope==='retrospective_summary')root.append(el('p','回顾性摘要分析：按事件日期比较，摘要可能含后续影响；结果不能证明历史时点可预测性。','hint'));if(data.answer)root.append(el('p',data.answer,'answer'));if(data.answer&&experience.case_useful&&data.case_experience_used===false)root.append(el('p','这份回答未采用下方的病例经验。','hint'));if(experience.reason)root.append(el('p',experience.reason));if(data.status==='UNVERIFIED')root.append(el('p','纠错后仍未通过证据检查，答案未发布。','error'));const diag=experience.diagnostics;if(diag?.candidate_cases?.length){const sec=el('section',undefined,'group');sec.append(el('h3','召回与筛选结果'));sec.append(el('p','召回 '+diag.recalled_count+' 例 · 核验候选 '+diag.candidate_count+' 例 · 可比 '+(diag.comparable_count??'未完成')+' 例 · 后续证据 '+(diag.evidence_case_count??'未完成')+' 例'));const details=el('details');details.append(el('summary','查看候选病例、展示顺序与相关分'));const ul=el('ul');for(const c of diag.candidate_cases){ul.append(candidateItem(c));}details.append(ul,el('p','重排下限 '+(diag.min_score??'未设置')+'。展示顺序按可比性核验后的主要项分档；相关分表示检索相关程度，不是患者风险概率。','hint'));sec.append(details);root.append(sec);}const b=experience.case_experience_bundle;if(b){for(const [key,title] of Object.entries({diagnostic_patterns:'诊断线索',trajectory_branches:'后续病程分支',risk_patterns:'风险模式',treatment_paths:'历史治疗路径',response_patterns:'治疗后的观察',outcome_patterns:'历史结局',important_differences:'限制类比的重要差异',missing_discriminating_information:'仍需补充的信息'}))listGroup(root,title,b[key]);listGroup(root,'数据来源与分析限制',b.limitations);const unverifiedOriginal=b.case_evidence_units.filter(unit=>unit.source_support?.original_fact_support==='UNVERIFIED'||unit.events?.some(event=>event.source_refs?.some(ref=>ref.verification_status==='summary_only'))).length;if(unverifiedOriginal)root.append(el('p',unverifiedOriginal+'条经验的原始病历支持尚未核实；摘要引用正确不能替代原文核对。','hint'));for(const p of b.contrastive_patterns||[])listGroup(root,'不同走向的对照',[p.branch_a,p.branch_b,...p.possible_discriminators]);const details=el('details');details.append(el('summary','查看来源引用与证据单元（'+b.case_evidence_units.length+'）'),el('pre',JSON.stringify(b.case_evidence_units,null,2)));root.append(details);}renderDecisionEpisodes(root,experience);const times=el('div',undefined,'group');times.append(el('h3','步骤耗时'));for(const [key,value] of Object.entries(experience.timings_ms||{})){const row=el('div',undefined,'timing');row.append(el('span',key),el('span',Math.round(value)+' ms'));times.append(row);}root.append(times);const full=el('details');full.append(el('summary','完整 JSON 响应'),el('pre',JSON.stringify(data,null,2)));root.append(full);}
$('form').onsubmit=async event=>{
 event.preventDefault();
 savedPatientResults?.cancel();
 const inputVersion=savedPatientResults.version();
 const controls=isCrossCheck?[...document.querySelectorAll('input,textarea,select,button')]:[$('submit')];
 const prior=controls.map(e=>e.disabled);controls.forEach(e=>e.disabled=true);
 $('status').textContent=isCrossCheck?'生成与核验中':'运行中';
 if(isCrossCheck){$('result').replaceChildren();$('result').hidden=true;$('empty').hidden=false;$('empty').replaceChildren(el('h3','正在生成两条独立回答'),el('p','回答完成并通过各自的证据检查后，才会核对案例带来的新增判断。'));}
 try{
  const payload={analysis_scope:analysisScope,query_patient_id:$('patient').value.trim(),query_anchor_time:new Date($('anchor').value).toISOString(),doctor_question:$('question').value.trim(),current_patient_key_context:JSON.parse($('context').value),fixed_knowledge:$('knowledge').value.split('\n').filter(x=>x.trim()),timeout_ms:Number($('timeout').value)};
  const action=$('action').value;
  if(!isCrossCheck&&action!=='build')payload.use_case=action!=='baseline';
  const endpoint=isCrossCheck?'cross-check':action==='build'?'build':'answer';
  const data=await api('/case-experience/v1/'+endpoint,{method:'POST',body:JSON.stringify(payload)});
  savedPatientResults.remember(payload,data,action);
  if($('patient').value.trim()===payload.query_patient_id&&savedPatientResults.version()===inputVersion)render(data);
 }catch(e){$('empty').hidden=true;$('result').hidden=false;$('result').replaceChildren(el('p',e.message,'error'));$('status').textContent='请求失败';}
 finally{controls.forEach((e,i)=>e.disabled=prior[i]);}
};
if(isCrossCheck)$('form').addEventListener('input',()=>{
 if(!$('result').hidden){$('result').hidden=true;$('empty').hidden=false;$('empty').replaceChildren(el('h3','输入已更改'),el('p','请重新运行，上一轮结果不对应当前输入。'));$('status').textContent='待重新核验';}
});

savedPatientResults=initPatientResults();
init();
initPatientPicker();
