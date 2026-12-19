"""Conservative status extraction from verbatim treatment clauses.

A mention is not an executed action. Ambiguous/conditional wording remains
UNKNOWN and cannot provide an executed-treatment reference.
"""
import re

TARGET = re.compile(r'治疗|输注|呼吸机|CRRT|ECMO|RRT|升压|肝素|抗生素|通气|血管活性|引流|抗感染|插管|透析|手术', re.I)
UNCERTAIN = re.compile(r'不详|不明确|待核实|是否|可能|考虑|必要时|若|如果|一旦|未(?:停|取消)|无须|无需|不需|禁止|避免|不能|不宜|并非|不排除')
MARKERS = re.compile(
    r'(?P<NOT_PERFORMED>未曾|尚未|未予|未给予|未开始|未行|未用|未实施|未接受|未使用|没有给予|没有使用|未继续|未再|未启动|未进行|不予|不使用|不行|不用)'
    r'|(?P<CANCELLED>取消|撤销)'
    r'|(?P<PLANNED>拟|计划|建议|准备|待行|暂缓)'
    r'|(?P<STOPPED>停用|停止|暂停|撤除|撤离)'
    r'|(?P<CONTINUED>继续|持续使用|维持)'
    r'|(?P<EXECUTED>已予|给予|开始|启动|实施|接受|使用|调整|改用|加用|予|行)'
)


def classify_action(text):
    if not TARGET.search(text):
        return None
    if UNCERTAIN.search(text):
        return 'UNKNOWN'
    markers = list(MARKERS.finditer(text))
    # Scope the leading negative/plan to its following action verb. Multiple
    # different actions in one unsplit clause are unsafe to infer.
    if not markers:
        return 'UNKNOWN'
    first = markers[0].lastgroup
    target = TARGET.search(text)
    if target.start()<markers[0].start():
        return 'UNKNOWN'
    if re.search(r'未|无|没有|拒绝|不',text[:markers[0].start()]):
        return 'UNKNOWN'
    if any(m.start() > target.start() for m in markers[1:]):
        return 'UNKNOWN'
    if first in {'NOT_PERFORMED', 'PLANNED', 'CANCELLED', 'STOPPED', 'CONTINUED'}:
        if any(m.lastgroup not in {first, 'EXECUTED'} for m in markers[1:]):
            return 'UNKNOWN'
        return first
    if any(m.lastgroup != first for m in markers[1:]):
        return 'UNKNOWN'
    # A verb must precede its treatment target; a bare noun is not evidence.
    return 'EXECUTED' if TARGET.search(text[markers[0].end():]) else 'UNKNOWN'
