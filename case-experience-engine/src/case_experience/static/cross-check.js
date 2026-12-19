/* Text-only rendering: answers and references are untrusted model/data output. */
function renderCrossCheck(data){
 const root=$('result');root.replaceChildren();root.hidden=false;$('empty').hidden=true;
 const states={READY:'核验意见已生成',PARTIAL:'核验未完成',SKIPPED:'未执行交叉核验',TIMEOUT:'核验超时',FAILED:'运行失败'};
 $('status').textContent=states[data.status]||data.status;
 root.append(el('p','请求 '+data.request_id+' · 记录 '+data.trace_id,'trace'));
 if(data.reason)root.append(el('p',data.reason,'review-notice'));
 const routes=el('div',undefined,'answer-routes');
 for(const [key,title,description] of [['direct','直答路线','当前患者 + 固定知识'],['enhanced','病例增强路线','当前患者 + 固定知识 + 可用病例经验']]){
  const route=data[key];const card=el('section',undefined,'route-card');card.dataset.route=key;
  card.append(el('h3',title),el('p',description,'hint'));
  const ready=route?.status==='READY'&&route.answer;
  card.append(el('span',ready?'回答已完成':route?.status==='UNVERIFIED'?'证据检查未通过':route?.status==='TIMEOUT'?'回答超时':'未完成','badge'));
  card.append(el('p',ready?route.answer:'此路线没有可展示的已检查答案。','answer'));
  if(key==='enhanced'&&route?.experience){const exp=route.experience;card.append(el('p',(route.case_experience_used??(exp.status==='READY'&&exp.case_useful))?'本路线使用了病例经验。':'本路线的最终回答未采用病例经验。','hint'));}
  if(route?.trace_id)card.append(el('p','路线记录 '+route.trace_id,'trace'));
  routes.append(card);
 }
 root.append(routes);
 const comparison=data.comparison;
 if(comparison){
  const review=el('section',undefined,'comparison-report');review.id='comparison-report';
  review.append(el('h3','交叉核验意见'),el('p',comparison.summary));
  const labels={consistent:'有来源支持的一致点',case_added_hypothesis:'案例补充的待验证假设',conflict:'需要核查的分歧',unsupported:'缺少支持的判断',insufficient_evidence:'证据不足'};
  for(const finding of comparison.findings){
   const item=el('section',undefined,'finding');item.append(el('span',labels[finding.assessment]||finding.assessment,'badge'),el('h4',finding.topic));
   if(finding.direct_claim)item.append(el('p','直答主张：'+finding.direct_claim));
   if(finding.enhanced_claim)item.append(el('p','病例路线主张：'+finding.enhanced_claim));
   item.append(el('p',finding.explanation));
   if(finding.source_refs.length){const refs=el('details');refs.append(el('summary','核查依据（'+finding.source_refs.length+'）'));for(const id of finding.source_refs){refs.append(el('p',id,'trace'),el('pre',JSON.stringify(data.evidence_catalog[id],null,2)));}item.append(refs);}
   review.append(item);
  }
  listGroup(review,'仍需补充的信息',comparison.missing_information);root.append(review);
 }
 listGroup(root,'如何理解核验结果',data.limitations);
 const details=el('details');details.append(el('summary','完整记录与各路线耗时'),el('pre',JSON.stringify(data,null,2)));root.append(details);
}
