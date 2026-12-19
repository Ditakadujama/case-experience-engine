"""Synthetic engineering examples; no patient data or prepared model answers."""
from datetime import date, timedelta
from .ingest import normalize_row


def demo_rows():
    scenarios={
        'query':('参照病例',['稳定','较前加重','较前改善'],'左'),
        'slower':('相同阶段、演变较慢',['稳定','稳定','较前加重','较前改善','较前改善'],'左'),
        'opposite_side':('侧别不同',['稳定','较前加重','较前改善'],'右'),
        'reversed':('阶段顺序不同',['较前改善','较前加重','稳定'],'左'),
        'negative':('明确否定症状',['稳定','较前加重','较前改善'],'左'),
        'critical_event':('中间新增关键事件',['稳定','较前加重','较前加重','较前改善'],'左'),
        'missing_side':('侧别未注明',['稳定','较前加重','较前改善'],''),
        'unrelated':('不同临床问题',['稳定','较前加重','较前改善'],'')}
    rows=[]
    for name,(label,states,side) in scenarios.items():
        for i,state in enumerate(states):
            day=date(2026,1,1)+timedelta(days=i)
            text=f'{day.isoformat()}复查：{side}下肢无力，症状{state}。'
            if name=='negative':text=f'{day.isoformat()}复查：否认左下肢无力。左下肢肌力正常，无疼痛。'
            if name=='unrelated':text=f'{day.isoformat()}复查：患者上腹部疼痛，症状{state}。'
            if name=='critical_event' and i==2:text+='患者突发呼吸衰竭，病情危重，已实施气管插管并开始有创机械通气。'
            rows.append(normalize_row({'id':f'demo-{name}-{i}','patient_id':f'synthetic-{name}',
                'archive_date':str(day),'progress_record':text,'rounds_record':text,
                'origin':'synthetic_engineering_demo','demo_label':label,'demo_scenario':name},source='synthetic'))
    return rows
