function initPatientPicker(){
 const input=$('patient'), toggle=$('patient-toggle'), list=$('patient-options'), hint=$('patient-hint');
 const picker=input.closest('.patient-picker');
 let ids=[], active=-1, loading=false, error='';
 function close(){list.hidden=true;input.setAttribute('aria-expanded','false');toggle.setAttribute('aria-expanded','false');input.removeAttribute('aria-activedescendant');active=-1;}
 function options(){return [...list.querySelectorAll('[role="option"]')];}
 function highlight(index){
  const rows=options();active=index;
  rows.forEach((row,i)=>row.setAttribute('aria-selected',String(i===active)));
  if(rows[active]){input.setAttribute('aria-activedescendant',rows[active].id);rows[active].scrollIntoView({block:'nearest'});}
  else input.removeAttribute('aria-activedescendant');
 }
 function select(id){input.value=id;close();input.focus();input.dispatchEvent(new Event('input',{bubbles:true}));input.dispatchEvent(new Event('change',{bubbles:true}));close();}
 function show(){
  if(input.disabled)return;
  list.replaceChildren();active=-1;input.removeAttribute('aria-activedescendant');
  const matches=ids.filter(id=>id.toLowerCase().includes(input.value.trim().toLowerCase()));
  for(const [i,id] of matches.slice(0,100).entries()){
   const option=el('div',id,'patient-option');option.id='patient-option-'+i;option.setAttribute('role','option');option.setAttribute('aria-selected','false');
   option.addEventListener('mousedown',event=>event.preventDefault());option.addEventListener('click',()=>select(id));list.append(option);
  }
  if(!matches.length)list.append(el('div',loading?'正在载入患者列表…':error|| (ids.length?'没有匹配项，可继续手动输入。':'暂无可读取患者，可手动输入 ID。'),'patient-option-empty'));
  list.hidden=false;input.setAttribute('aria-expanded','true');toggle.setAttribute('aria-expanded','true');
 }
 async function load(){
  ids=[];loading=true;error='';hint.textContent='正在载入患者列表…';
  if(!list.hidden)show();
  try{
   const data=await api('/case-experience/v1/patients');
   ids=[...new Set(data.patient_ids)];hint.textContent='可读取 '+ids.length+' 位患者；列表最多显示100项，输入部分 ID 可筛选，也可手动填写。';
  }catch(e){
   error='患者列表暂不可用，可手动输入 ID。';hint.textContent=error;
  }finally{loading=false;if(!list.hidden)show();}
 }
 input.addEventListener('focus',show);input.addEventListener('input',show);
 toggle.addEventListener('mousedown',event=>event.preventDefault());
 toggle.addEventListener('click',()=>{if(list.hidden){input.focus();show();}else close();});
 input.addEventListener('keydown',event=>{
  if(event.key==='ArrowDown'||event.key==='ArrowUp'){
   event.preventDefault();if(list.hidden)show();const rows=options();if(rows.length)highlight((active+(event.key==='ArrowDown'?1:active<0?0:-1)+rows.length)%rows.length);
  }else if(event.key==='Enter'&&!list.hidden&&active>=0){event.preventDefault();select(options()[active].textContent);}
  else if(event.key==='Escape'&&!list.hidden){event.preventDefault();close();}
  else if(event.key==='Tab')close();
 });
 picker.addEventListener('focusout',event=>{if(!picker.contains(event.relatedTarget))close();});
 document.addEventListener('click',event=>{if(!picker.contains(event.target))close();});
 load();
}
