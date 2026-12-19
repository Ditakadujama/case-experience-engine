"""Combine cited source context without treating partial labels as full support."""


def assertion_time_context(unit):
    """Keep the actual supplied comparison marker; never invent an execution clock."""
    return {'case_anchor_time':unit['anchor_time'],
            'cited_events':[{key:event[key] for key in
                ('event_id','occurred_at','relative_days','date_precision','time_basis') if key in event}
                for event in unit['events']],
            'historical_availability':'UNKNOWN',
            'time_interpretation':'摘要事件日期只用于日序；00:00及相对小时不是执行时钟。小时级陈述须有原文明示的真实执行与观察时点。'}


def combined_source_payload(clause, judgments, spans, bindings, source_context=None):
    relevant=[row for row in judgments if row['verdict'] in ('PARTIAL','CONTRADICTED') and row['span_ids']]
    if len(relevant)<2:
        return None
    selected={ref for row in relevant for ref in row['span_ids']}
    book={span['id']:span for span in spans}
    ordered=list(book);expanded=set(selected)
    for ref in selected:
        index=ordered.index(ref)
        for neighbor in ordered[max(0,index-2):index+3]:
            if all(bindings[ref][key]==bindings[neighbor][key]
                   for key in ('record_id','field','field_sha256')):
                expanded.add(neighbor)
    payload={'clauses':[clause], 'original_spans':[book[ref] for ref in ordered if ref in expanded],
             'scope':'union of cited original evidence plus nearby context; absent records remain unknown'}
    if source_context is not None:payload['source_context']=source_context
    return payload


def reconcile_combined_verdict(partition_verdicts, combined_verdict):
    labels=set(partition_verdicts)
    if ('CONTRADICTED' in labels and combined_verdict!='CONTRADICTED'
            or 'SUPPORTED' in labels and combined_verdict=='CONTRADICTED'
            or combined_verdict=='NOT_FOUND' and labels & {'PARTIAL','SUPPORTED','CONTRADICTED'}):
        return 'CONFLICTING_MODEL_JUDGMENTS'
    return combined_verdict
