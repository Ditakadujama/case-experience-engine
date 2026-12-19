from types import SimpleNamespace

from case_experience.engine import select_cases_within_budget


def case(name):
    return SimpleNamespace(case_id=name)


def unit(case_id, text):
    return {'case_id': case_id, 'text': text}


def test_source_order_is_kept_when_three_cases_fit():
    cases = [case('A'), case('B'), case('C')]
    units = [unit('A', 'a' * 10), unit('B', 'b' * 10), unit('C', 'c' * 10)]
    selected, size, policy, cost = select_cases_within_budget(cases, units, 10000)
    assert [c.case_id for c in selected] == ['A', 'B', 'C']
    assert policy == 'source_order'
    assert size == sum(cost.values())


def test_smallest_first_rescues_the_three_case_minimum():
    # Source order fills the budget with A and B, dropping C and never reaching 3.
    cases = [case('A'), case('B'), case('C'), case('D')]
    units = [unit('A', 'a' * 400), unit('B', 'b' * 400),
             unit('C', 'c' * 10), unit('D', 'd' * 10)]
    budget = 860
    selected, size, policy, cost = select_cases_within_budget(cases, units, budget)
    assert [c.case_id for c in selected] == ['C', 'D', 'A']
    assert policy == 'smallest_first'
    assert len(selected) >= 3
    assert size <= budget


def test_retains_source_order_if_smallest_first_cannot_keep_more_cases():
    cases = [case('A'), case('B'), case('C')]
    units = [unit('A', 'a' * 400), unit('B', 'b' * 400), unit('C', 'c' * 400)]
    selected, size, policy, cost = select_cases_within_budget(cases, units, 900)
    assert [c.case_id for c in selected] == ['A', 'B']
    assert policy == 'source_order'
    assert len(selected) == 2
