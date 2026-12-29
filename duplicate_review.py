"""Create a visual, local owner-review report without changing catalogue data."""
from collections import defaultdict
from html import escape
from pathlib import Path
from urllib.parse import quote
import argparse
import json
import os

import albums
import families
import identity_merge as im
from domain import digest,now,norm


def build(path,output,examples=()):
    groups,_=im.read_snapshot(path)
    pairs=im.candidates(groups)
    cases=[];siblings=set()
    for example in examples:
        keys=sorted(k for k in example['keys'] if k in groups)
        if len(keys)<2 or len({groups[k].family for k in keys})<2:continue
        cases.append(dict(id='E-'+digest(*keys)[:8],kind='examples',keys=keys,reason=example['reason'],warnings=[]))
        siblings.update(frozenset((a,b)) for a in keys for b in keys if a!=b)
    parents=defaultdict(set)
    for g in groups.values():
        for d in g.offers:
            part=families.catalog_parts(d)
            if part:parents[part[0]].add(g.key)
    for keys in parents.values():
        if len({groups[k].family for k in keys})<2:continue
        keys=sorted(keys)
        if all(frozenset((a,b)) in siblings for a in keys for b in keys if a!=b):continue
        codes=[families.option(groups[k].offers[0]) for k in keys]
        warnings=[]
        if len(set(codes))!=len(codes):warnings.append('Есть повторяющиеся обозначения комплектаций')
        if any(groups[k].manual for k in keys):warnings.append('Есть ручная группировка')
        cases.append(dict(id='V-'+digest(*keys)[:8],kind='variants',keys=keys,reason='Совпадают товарный номер каталога и базовое наименование',warnings=warnings))
        siblings.update(frozenset((a,b)) for a in keys for b in keys if a!=b)
    for p in pairs:
        keys=[p['left'],p['right']]
        if frozenset(keys) in siblings or groups[keys[0]].family==groups[keys[1]].family and not p['strong']:continue
        cases.append(dict(id='D-'+digest(*keys)[:8],kind='strong' if p['strong'] else 'review',keys=keys,
                          reason=' · '.join(filter(None,[f"Совпавших кадров: {p['photos']} (с привязкой: {p['trusted']})" if p['photos'] else '',
                              'Одна исходная публикация' if p['same_url'] else '', 'Совпадает JAN' if p['jan'] else '', 'Совпадает название и размер' if p['exact_name'] else ''])),warnings=p['warnings']))
    labels={'examples':'Твои примеры','variants':'Комплектации','strong':'Вероятный дубль','review':'Нужна сверка'}
    esc=lambda v:escape(str(v or ''),quote=True)
    media=path.resolve().parent/'media'
    previews=0;card_count=0
    def preview(key,preferred=()):
        nonlocal previews,card_count
        card_count+=1
        group=groups[key]
        # Keep potentially explicit galleries available via the existing
        # product page. The standalone report only embeds ordinary previews.
        if any(d.get('nsfw') for d in group.offers):
            return '<div class="preview empty">Оригинальные фотографии доступны в карточке</div>'
        if any('takamine' in norm(d.get('character','')) or 'такамин' in norm(d.get('character','')) for d in group.offers):
            return '<div class="preview empty">Оригинальные фотографии доступны в карточке</div>'
        available=[]
        for name in dict.fromkeys([*preferred,*group.photos]):
            if not name.startswith('file:'):continue
            filename=name.removeprefix('file:')
            if not albums.FILE.fullmatch(filename) or not (media/filename).is_file():continue
            available.append(quote(os.path.relpath(media/filename,output.resolve().parent).replace('\\','/'),safe='/'))
            if len(available)>=3:break
        if not available:return '<div class="preview empty">Фото доступно в исходной карточке</div>'
        previews+=1
        return '<div class="preview"><a href="'+esc(available[0])+'" target="_blank"><img loading="lazy" alt="Фото фигурки" src="'+esc(available[0])+'"></a></div>'+('<div class="thumbs">'+''.join(f'<button type="button" class="thumb" data-img="{esc(v)}" aria-label="Показать фото {i+1}"><img loading="lazy" alt="" src="{esc(v)}"></button>' for i,v in enumerate(available))+'</div>' if len(available)>1 else '')
    def card(key,preferred):
        group=groups[key];d=group.offers[0];cost=[]
        for v in sorted(group.offers,key=lambda x:(x.get('price') is None,x.get('price') or 0)):
            value=f"{v['price']:,.0f} {v.get('currency','')}".replace(',',' ') if v.get('price') is not None else 'Цена неизвестна'
            row=f"<li>{esc(v.get('vendor'))} · {esc(value)}</li>"
            if row not in cost:cost.append(row)
        option=' / '.join(sorted({families.catalog_parts(o)[2] if families.catalog_parts(o) else families.catalog_collaboration(o)[1] for o in group.offers}-{''}))
        link=f'http://127.0.0.1:8787/#figure/{group.family}?variant={group.variant}'
        return f'''<article>{preview(key,preferred)}<h3>{esc(d['name'])}</h3><p>{esc(d.get('maker'))} · {esc(d.get('character'))}</p><p>{esc(d.get('franchise'))}</p><p>{esc(d.get('scale'))} {esc(str(d['height_cm'])+' см' if d.get('height_cm') else '')} {esc(option)}</p><ul>{''.join(cost)}</ul><a href="{esc(link)}" target="_blank">Все фото и предложения ↗</a></article>'''
    sections=[]
    for case in cases:
        warnings=' · '.join(case['warnings']);kind=case['kind'];cid=case['id']
        preferred=defaultdict(list)
        for i,a in enumerate(case['keys']):
            for b in case['keys'][i+1:]:
                for x,y in im.overlap(groups[a].photos,groups[b].photos):preferred[a].append(x);preferred[b].append(y)
        sections.append(f'''<section class="case" data-kind="{kind}" data-id="{cid}"><header><div><b>{labels[kind]}</b><span class="caseid">{cid} · {len(case['keys'])} карточки</span></div><select class="decision" aria-label="Решение для {cid}"><option value="">Не рассмотрено</option><option value="same">Одна комплектация</option><option value="variants">Разные комплектации одной фигурки</option><option value="distinct">Разные фигурки</option><option value="uncertain">Нужна дополнительная проверка</option></select></header><p class="reason">{esc(case['reason'])}</p>{f'<p class="warn">{esc(warnings)}</p>' if warnings else ''}<div class="cards">{''.join(card(k,preferred[k]) for k in case['keys'])}</div><label class="note">Комментарий (необязательно)<input class="comment" placeholder="Что отличает фигурки?"></label></section>''')
    counts={kind:sum(v['kind']==kind for v in cases) for kind in labels}
    filters=''.join(f'<option value="{k}">{labels[k]} ({v})</option>' for k,v in counts.items() if v)
    html=f'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Figures Hub · Проверка дублей</title><style>
    :root{{font-family:system-ui,sans-serif;color:#262521;background:#f6f4ee}}*{{box-sizing:border-box}}body{{margin:0 auto;max-width:1320px;padding:26px}}h1{{font-size:32px;line-height:1.1;margin:0 0 8px}}h3{{font-size:18px;margin:0 0 8px;line-height:1.3}}p{{margin:6px 0}}.tools{{position:sticky;top:0;background:#f6f4ee;padding:14px 0;z-index:2;display:grid;gap:10px}}.row{{display:flex;gap:12px;flex-wrap:wrap;align-items:center}}input,select,button,textarea{{font:inherit;padding:9px 12px;border:1px solid #aaa49a;border-radius:8px;background:white;color:#262521;max-width:100%}}button{{cursor:pointer}}.primary{{background:#315e56;color:white;border-color:#315e56}}textarea{{width:100%;min-height:48px}}.case{{border:1px solid #d8d4ca;background:white;border-radius:14px;padding:16px;margin:14px 0;scroll-margin:140px}}.case header{{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}}.caseid{{display:block;font-size:13px;color:#666}}.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(260px,100%),1fr));gap:12px;margin-top:12px}}article{{background:#f7f6f3;border-radius:10px;padding:12px;overflow-wrap:anywhere}}article p,li{{font-size:14px;color:#504c46}}ul{{padding-left:18px;line-height:1.5}}a{{display:inline-block;color:#175d65;font-weight:600;margin-top:6px}}.preview{{height:300px;border-radius:8px;background:#e9e5dd;margin-bottom:12px;display:flex;align-items:center;justify-content:center;overflow:hidden}}.preview a{{display:block;width:100%;height:100%;margin:0}}.preview img{{width:100%;height:100%;object-fit:contain;display:block}}.empty{{font-size:14px;text-align:center;color:#665f55;padding:20px}}.thumbs{{display:flex;gap:6px;margin:-5px 0 12px}}.thumb{{width:52px;height:52px;padding:1px;border:1px solid #aaa;background:white}}.thumb img{{width:100%;height:100%;object-fit:contain;border-radius:5px}}.reason{{color:#315b48}}.warn{{color:#875516}}.hint{{font-size:13px;color:#635e56}}.note{{display:grid;gap:5px;margin-top:12px;color:#635e56;font-size:14px}}.case[data-decided=true]{{border-color:#689181}}[hidden]{{display:none!important}}@media(max-width:600px){{body{{padding:12px}}.case{{padding:12px}}h1{{font-size:25px}}.preview{{height:260px}}}}
    </style><h1>Figures Hub · Проверка совпадений</h1><p>Снимок {esc(now())} · {len(groups)} изданий. Сравнивай изображения, производителей, размеры и комплектации.</p><p>Отметь решение в каждой группе. Выбранные ответы сохраняются в этом браузере. Когда закончишь, скачай JSON или скопируй решения и передай их в чат.</p><div class="tools"><div class="row"><label>Показывать <select id="filter">{filters}<option value="all">Все ({len(cases)})</option></select></label><input id="search" placeholder="Персонаж, студия, тайтл" aria-label="Поиск"><label><input type="checkbox" id="undecided"> Только нерассмотренные</label><button id="download" class="primary">Скачать решения</button><button id="copy">Скопировать</button><span id="selection">Рассмотрено 0</span></div><span id="visible" class="hint"></span></div>{''.join(sections)}<script>
    const cases=[...document.querySelectorAll('.case')],filter=document.querySelector('#filter'),search=document.querySelector('#search'),undecided=document.querySelector('#undecided'),storeKey='figures-hub-review-v2';let saved={{}};try{{saved=JSON.parse(localStorage.getItem(storeKey)||'{{}}')}}catch{{}};function render(){{let n=0;for(const c of cases){{c.hidden=(filter.value!=='all'&&filter.value!==c.dataset.kind)||!c.textContent.toLowerCase().includes(search.value.trim().toLowerCase())||(undecided.checked&&Boolean(c.querySelector('.decision').value));if(!c.hidden)n++}}document.querySelector('#visible').textContent='Показано '+n+' из '+cases.length}}function selected(){{const result={{}};for(const c of cases){{const decision=c.querySelector('.decision').value,note=c.querySelector('.comment').value;if(decision||note)result[c.dataset.id]={{decision,note}};c.dataset.decided=String(Boolean(decision))}}saved={{...saved,...result}};for(const c of cases)if(!result[c.dataset.id])delete saved[c.dataset.id];try{{localStorage.setItem(storeKey,JSON.stringify(saved))}}catch{{}};document.querySelector('#selection').textContent='Рассмотрено '+Object.values(result).filter(v=>v.decision).length;return result}}function payload(){{return JSON.stringify({{decisions:selected()}},null,2)}}filter.onchange=render;search.oninput=render;undecided.onchange=render;for(const c of cases){{const old=saved[c.dataset.id];if(old){{c.querySelector('.decision').value=old.decision;c.querySelector('.comment').value=old.note||''}}c.querySelector('.decision').onchange=()=>{{selected();render()}};c.querySelector('.comment').oninput=selected}}document.querySelector('#download').onclick=()=>{{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([payload()],{{type:'application/json'}}));a.download='figures-hub-decisions.json';a.click();URL.revokeObjectURL(a.href)}};document.querySelector('#copy').onclick=async()=>{{try{{await navigator.clipboard.writeText(payload())}}catch{{const t=document.createElement('textarea');t.value=payload();document.body.append(t);t.select();document.execCommand('copy');t.remove()}}}};document.querySelectorAll('.thumb').forEach(b=>b.onclick=()=>{{const a=b.closest('article').querySelector('.preview a');a.href=b.dataset.img;a.querySelector('img').src=b.dataset.img}});selected();render();</script></html>'''
    output.write_text(html,'utf-8')
    output.with_suffix('.json').write_text(json.dumps(dict(created=now(),cases=cases),ensure_ascii=False,indent=2),'utf-8')
    return counts,len(groups),dict(previews=previews,cards=card_count)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('database',type=Path);parser.add_argument('output',type=Path);parser.add_argument('--examples',type=Path);args=parser.parse_args()
    print(build(args.database,args.output,json.loads(args.examples.read_text('utf-8-sig')) if args.examples else ()))
