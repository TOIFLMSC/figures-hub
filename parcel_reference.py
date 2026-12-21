"""Published packaging evidence. Reference estimates never replace seller measurements."""


def attach(item,records):
    """Exact JAN or an explicitly matching offer. No size-only matching."""
    if item.get('weight_kg') or not records:
        return
    jan=item.get('jan')
    if jan:
        candidates=[r for r in records if r.get('jan')==jan]
        if len(candidates)==1:
            item['parcel_reference']=candidates[0]


def comparable(item,records):
    """Retail-box observations from the same maker and scale, shown as examples only."""
    if not item.get('maker') or not item.get('scale'):
        return []
    return [r for r in records if r.get('maker','').casefold()==item['maker'].casefold()
            and r.get('scale')==item['scale'] and r.get('kind')=='retail']
