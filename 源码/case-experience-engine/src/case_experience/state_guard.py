"""Conservative vetoes for model matches, scoped to the quoted comparison topic."""
import re

# Raw equal-size pupils are ambiguous for pupil dilation; incomplete weaning is
# ambiguous for ongoing ventilation support. Neither may be read as the opposite.
_PUPIL_AMBIGUOUS = r'(?<!不)(?:等大|等圆)'
_WEAN_AMBIGUOUS = (r'(?:尚未|未|未能|未曾|未成功)(?:成功)?(?:脱机|撤机)|'
                   r'(?:脱机|撤机)(?:失败|未成功|不成功|未完成|未成|困难|不耐受)')

# Separate topic names from evidence. A bare drug name or lab value is not a state.
# Each rule: (topic, positive, negative, ambiguous, keep_positive_with_ambiguous).
_RULES = (
    (r'发热|发烧|高热|体温升高|体温异常|体温正常|体温不高',
     r'发热|发烧|高热|低热|体温升高', r'体温(?:恢复)?正常|已退热|体温不高|(?:无|未|不)发热',
     None, False),
    (r'意识障碍|神志障碍|意识不清|昏迷|意识清楚|神志清楚|神清',
     r'意识障碍|意识不清|神志不清|神志障碍|昏迷|意识模糊', r'意识清楚|神志清楚|神清|意识清醒|神志清醒',
     None, False),
    (r'肾功能异常|肾功能不全|肾功能损害|肾损伤|肾衰|肾功能正常',
     r'肾功能(?:异常|不全|损害|受损|衰竭)|肾损伤|肾衰', r'肾功能(?:(?:基本|恢复)?正常|未见(?:明显)?异常)',
     None, False),
    (r'肝功能异常|肝功能不全|肝损伤|肝功能正常',
     r'肝功能(?:异常|不全|损害|受损|衰竭)|肝损伤', r'肝功能(?:(?:基本|恢复)?正常|未见(?:明显)?异常)',
     None, False),
    (r'升压药|升压支持|去甲肾上腺素|血管活性(?:药|药物|支持)',
     r'(?:使用|应用|给予|静滴|泵入|维持|予|用)(?:小剂量|大剂量)?(?:升压药|去甲肾上腺素|升压支持|血管活性(?:药|药物|支持))|'
     r'(?:升压药|去甲肾上腺素|血管活性(?:药|药物|支持))(?:持续)?(?:使用|泵入|维持)|升压支持',
     r'(?:停用|停止使用|撤除|停)(?:升压药|去甲肾上腺素|升压支持|血管活性(?:药|药物|支持))|(?:升压药|去甲肾上腺素|血管活性(?:药|药物|支持))(?:已)?停用',
     None, False),
    (r'呼吸机|机械通气|有创通气|无创通气',
     r'(?:使用|应用|给予|予|持续|维持|上|接)(?:有创|无创|机械)?(?:呼吸机|机械通气|呼吸支持)|'
     r'(?:有创|无创|机械)通气|呼吸机(?:辅助)?通气|呼吸机治疗|呼吸机支持',
     r'(?:已(?:经)?)?(?:停用|停止使用|停止|撤除|撤离|脱离|停)(?:有创|无创|机械)?(?:呼吸机|通气|呼吸支持)|'
     r'(?:有创|无创|机械)?(?:呼吸机|通气|呼吸支持)(?:已|已经)?(?:停用|停止|撤除|撤离)|'
     r'(?:已|已经|成功)(?:脱机|撤机)|(?:脱机|撤机)(?:成功|完成)',
     _WEAN_AMBIGUOUS, False),
    (r'双侧瞳孔|双瞳|瞳孔',
     r'(?:双侧|两侧|双)(?:瞳孔|瞳)(?:均|均呈)?(?:散大|扩大)',
     r'(?:双侧|两侧|双)(?:瞳孔|瞳)正常',
     _PUPIL_AMBIGUOUS, True),
)
_RULES = tuple((re.compile(topic), re.compile(f'(?P<negative>{negative})|{positive}'),
                re.compile(positive), re.compile(ambiguous) if ambiguous else None,
                keep_positive_with_ambiguous)
               for topic, positive, negative, ambiguous, keep_positive_with_ambiguous in _RULES)
_NEG = re.compile(r'(?:否认|未见|无|没有|未|不伴|未予|不再)(?:明显|出现|持续|再次|任何|浅|中|深)*$')
_UNCERTAIN = re.compile(r'不能排除|不排除|无法排除|不除外|可能|疑似|考虑|拟|计划|待查|若|既往|曾有|曾经|未记录|无记录|未见记录|未予记录|未明确|无明确|不确定|未查|未评估|未监测|未测|尚不清楚|无明显发热|未见明显发热|未提及|未描述|不详|不明确|否认无|并非|未排除|是否|有无|[?？]')
_AFTER = re.compile(r'^(?:情况)?(?:不详|待查|待排|未记录|不明确|史|已缓解|已消退|已停止|已停用|未使用|未泵入|已纠正)')


def _state(text, pattern, affirmative=None, ambiguous=None, keep_positive=False):
    signs = set()
    for clause in re.split(r'[，,。；;！\n]', re.sub(r'[ \t]', '', text)):
        if ambiguous and ambiguous.search(clause):
            explicit = keep_positive and affirmative and affirmative.search(clause)
            if not explicit:
                return '不确定'
        for match in pattern.finditer(clause):
            before, after = clause[:match.start()], clause[match.end():]
            if _UNCERTAIN.search(clause) or _AFTER.search(after):
                return '不确定'
            negative = bool(match['negative'])
            if _NEG.search(before):
                if negative:  # Double negation is not affirmative evidence.
                    return '不确定'
                negative = True
            signs.add('阴性或正常' if negative else '阳性或异常')
    if not signs:
        return None
    return signs.pop() if len(signs) == 1 else '不确定'


_GRADE = re.compile(r'(浅|中|深)度?昏迷')


def _grade(text):
    grades = {m[1] for m in _GRADE.finditer(text)}
    return {'浅': '浅昏迷', '中': '中昏迷', '深': '深昏迷'}[grades.pop()] if len(grades) == 1 else '不确定'


def guard_state_match(row):
    """Never grant a match or infer absence from missing documentation."""
    if row.relation != 'MATCH':
        return
    for topic, evidence, affirmative, ambiguous, keep_positive in _RULES:
        target = topic.search(row.topic)
        if not target:
            continue
        current = _state(row.current_observation, evidence, affirmative, ambiguous, keep_positive)
        past = _state(row.past_observation, evidence, affirmative, ambiguous, keep_positive)
        if not current and not past:
            continue
        # Distinguish explicit grades only when the topic asks for that grade.
        grade = _GRADE.search(row.topic)
        if grade and target.group() == '昏迷' and current == past == '阳性或异常':
            current, past = _grade(row.current_observation), _grade(row.past_observation)
            if current == past and current != grade[1] + '昏迷':
                current = past = '不确定'
        expects_negative = bool(_NEG.search(row.topic[:target.start()]) or
                                re.search(r'正常|清楚|神清|停用|撤除|已停|不高', row.topic))
        if '不确定' in (current, past):
            result = 'UNKNOWN'
        elif current and past and current != past:
            result = 'MISMATCH'
        elif expects_negative and (current, past) != ('阴性或正常', '阴性或正常'):
            result = 'UNKNOWN'
        elif '阴性或正常' in (current, past) and not expects_negative:
            result = 'UNKNOWN'
        else:
            continue
        note = f'{target.group()}状态核对：当前{current or "未识别"}，历史{past or "未识别"}，不能认定匹配。'
        row.model_relation = row.model_relation or row.relation
        row.program_correction = f'原判断{row.relation}改为{result}：{note}'
        row.relation = result
        row.reason = note
        return
