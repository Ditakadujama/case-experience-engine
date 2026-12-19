/* Patient selection only reads saved runs. A new model run remains explicit. */
function initPatientResults(){
 const input=$('patient'), cache=new Map();
 let patient=input.value.trim(), revision=0, timer, controller, showingSaved=false;
 function cancel(){
  revision++;clearTimeout(timer);controller?.abort();controller=null;
 }
 function empty(message){
  showingSaved=false;
  $('result').replaceChildren();$('result').hidden=true;$('empty').hidden=false;
  $('empty').replaceChildren(el('h3',message),el('p','选择有记录的患者会自动显示已保存结果；也可填写问题后运行。'));
  $('status').textContent='尚未运行';
 }
 function display(data){
  const q=data.request;
  $('anchor').value=localDate(q.query_anchor_time);
  $('question').value=q.doctor_question;
  $('context').value=JSON.stringify(q.current_patient_key_context,null,2);
  $('knowledge').value=(q.fixed_knowledge||[]).join('\n');
  $('action').value=data.action;
  render(data.result);showingSaved=true;
  const time=new Date(data.saved_at).toLocaleString('zh-CN',{hour12:false});
  $('notice').textContent='已自动显示该患者的已保存结果（'+time+'），对应下方问题和比较时点。';
 }
 async function load(id,version){
  if(cache.has(id)){display(cache.get(id));return;}
  controller=new AbortController();
  try{
   const workspace=isCrossCheck?'cross-check':'main';
   const response=await fetch('/case-experience/v1/results/latest?patient_id='+encodeURIComponent(id)+'&workspace='+workspace,{signal:controller.signal});
   if(version!==revision||input.value.trim()!==id)return;
   if(response.status===404){empty('该患者暂无已保存的成功结果');$('notice').textContent='可载入患者上下文、填写问题后运行。';return;}
   if(!response.ok)throw Error('读取失败');
   const data=await response.json();
   if(version!==revision||input.value.trim()!==id)return;
   if(data.request?.query_patient_id!==id)throw Error('结果患者不匹配');
   cache.set(id,data);display(data);
  }catch(error){
   if(error.name==='AbortError'||version!==revision)return;
   empty('已保存结果暂时无法读取');$('notice').textContent='可以重新选择患者再试，或正常运行流程。';
  }
 }
 function select(immediate=false){
  const id=input.value.trim(), changed=id!==patient;
  if(!changed&&!immediate)return;
  cancel();
  if(changed){
   patient=id;
   $('question').value='';$('knowledge').value='';
   $('context').value=JSON.stringify(emptyContext,null,2);
   $('anchor').value=localDate(new Date());
   empty(id?'该患者尚未显示结果':'请选择患者');$('notice').textContent=sourceNotice;
  }
  if(!id)return;
  const version=revision;
  // Revisiting a patient is immediate; typing waits briefly for a complete ID.
  if(cache.has(id)){display(cache.get(id));return;}
  if(immediate)load(id,version);
  else timer=setTimeout(()=>load(id,version),300);
 }
 input.addEventListener('input',()=>select());
 input.addEventListener('change',()=>select(true));
 $('form').addEventListener('input',event=>{
  if(event.target===input)return;
  cancel();
  if(showingSaved){empty('输入已更改');$('notice').textContent='运行后将生成对应新输入的结果。';}
 });
 return {
  cancel,
  version(){return revision;},
  remember(request,result,action){
   if(result.status!=='READY')return;
   cache.set(request.query_patient_id,{request,result,action,saved_at:new Date().toISOString()});
  }
 };
}
