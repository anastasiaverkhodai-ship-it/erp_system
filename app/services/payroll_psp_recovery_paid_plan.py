"""Final actual earning settlement; recovery of another earning is separate.

No new statutory tax is calculated and no remittance is inferred. The native
adapter authenticates all inputs and the immutable prior allocation inventory.
"""
from decimal import Decimal as D
from app.services.payroll_paid_income_calculation import money, PaidIncomeError


def recovery_paid_residual(*, gross, pit, levy, reclassified_principal, previous,
                           principal, penalty, same_income, cash, ordinary_withheld='0.00', own_principal=None):
    if type(same_income) is not bool or type(previous) not in (list, tuple):
        raise PaidIncomeError('Native debt lineage and prior allocations are required')
    g,p,l,r,cp,cf,c,w=map(money,(gross,pit,levy,reclassified_principal,principal,penalty,cash,ordinary_withheld))
    if any(v<0 for v in (g,p,l,r,cp,cf,c,w)) or r>p or cp+cf<=0:
        raise PaidIncomeError('Recovery source amounts are invalid or need coordinated signed allocation')
    remaining={'gross':g,'pit':p-r,'levy':l}
    seen=set()
    for item in previous:
        if type(item) is not dict or set(item)!={'source_key','allocation'} or not isinstance(item['source_key'],str) or not item['source_key'] or item['source_key'] in seen:
            raise PaidIncomeError('Unique native prior settlement identity required')
        seen.add(item['source_key'])
        a=item['allocation']
        if type(a) is not dict or set(a)!={'gross','pit','levy','net'}:
            raise PaidIncomeError('Complete native prior gross/tax allocation required')
        a={k:money(v) for k,v in a.items()}
        if any(v<0 for v in a.values()) or a['gross']!=a['net']+a['pit']+a['levy']:
            raise PaidIncomeError('Prior signed/refund allocation needs coordinated recovery')
        for k in remaining:remaining[k]-=a[k]
    if any(v<0 for v in remaining.values()):
        raise PaidIncomeError('Prior attribution exceeds actual available earning/tax source')
    own=cp if same_income else D(0)
    if own_principal is not None:
        own=money(own_principal)
        if not same_income or not 0 <= own <= cp:
            raise PaidIncomeError('Invalid reviewed split between corrected and other income')
    foreign=cp-own
    allocated_pit=remaining['pit']+own
    allocated_net=c+w+cf+foreign
    if remaining['gross']!=allocated_pit+remaining['levy']+allocated_net:
        raise PaidIncomeError('Recovery must reconcile exact final residual gross and actual cash/noncash settlement')
    if same_income and own>r:
        raise PaidIncomeError('Current collection exceeds this income reclassified principal')
    fmt=lambda value:format(value,'.2f')
    return {
        'allocation':{k:fmt(v) for k,v in dict(gross=remaining['gross'],pit=allocated_pit,levy=remaining['levy'],net=allocated_net).items()},
        'baseline_pit_attribution':fmt(remaining['pit']),
        'settlement':{k:fmt(v) for k,v in dict(cash=c,ordinary_withheld=w,recovery_same_income_principal=own,
            recovery_other_income_principal=foreign,recovery_penalty=cf).items()},
        'tax_remittance_inferred':False,
    }
