"""Identify advertising artwork from commercial text and its layout, independently of figure labels."""
from argparse import ArgumentParser
from pathlib import Path
from tempfile import NamedTemporaryFile
import json
import re
import subprocess
import time

import albums


ADVERTISING=re.compile(r'(?i)спец\W*цен|скидк|распродаж|акци[яию]|выгодн\w* цен|\bsale\b|\bdiscount\b|special price|от производителя|предзаказ открыт|успейте заказать|preorder now|order now|limited time')
AGGREGATE=re.compile(r'(?i)в одном пост|актуальн\w* подборк|каталог акций|все\s+(?:спеццены|скидки|акции|предзаказы)')
PRICE=re.compile(r'(?i)(?:\d{1,3}(?:[\s\u00a0]\d{3})+|\b\d{4,}\b|\d+\s*%|\d+[\d\s,.]*\s*(?:₽|руб\.?|р\.|¥|\$))')


def advertising_reason(lines):
    text=' '.join(row['text'] for row in lines)
    area=sum(row['area'] for row in lines)
    large=[row for row in lines if row['height']>=.045 and row['width']>=.25]
    prominent=[row for row in large if PRICE.search(row['text']) and row['height']>=.06]
    if AGGREGATE.search(text) and ADVERTISING.search(text) and area>=.07 and len(large)>=2:
        return 'Рекламная подборка нескольких товаров'
    if ADVERTISING.search(text) and prominent and area>=.14 and len(large)>=2:
        return 'Рекламный баннер: крупные цены и текст акции'
    if ADVERTISING.search(text) and area>=.24 and len(large)>=2 and any(row['height']>=.10 for row in large):
        return 'Рекламный баннер с крупным текстом'
    if len(prominent)>=2 and area>=.20 and re.search(r'(?i)\b(?:цена|стоимость|price)\b|\bдо\b.*\bпосле\b',text):
        return 'Рекламное сравнение цен'
    return ''


def scan(folder,names,*,apply=False):
    """OCR only locally cached media; persist a result cache so new imports can be scanned incrementally."""
    folder=folder.resolve();media=folder/'media';cache_dir=media/'.promotion-ocr';cache_dir.mkdir(exist_ok=True)
    names=sorted(set(names));excluded=albums.promotional_frames(folder);pending=[name for name in names if albums.FILE.fullmatch(name)
        and name not in excluded and (media/name).is_file() and not (cache_dir/(name+'.json')).exists()]
    candidates=[];errors=0
    if pending:
        with NamedTemporaryFile(dir=folder,mode='w',encoding='utf-8',delete=False) as f:
            input_path=Path(f.name);f.write('\n'.join(str(media/name) for name in pending))
        try:
            command=['powershell.exe','-NoProfile','-ExecutionPolicy','RemoteSigned','-File',str(Path(__file__).with_name('promotion_ocr.ps1').resolve()),'-InputFile',str(input_path)]
            from mlhub_link import gate
            with gate("figures.ocr", "ocr", count=len(pending)) as permit, subprocess.Popen(command, env={**__import__("os").environ, "MLHUB_OCR_ATTEMPT": permit.attempt},stdout=subprocess.PIPE,encoding='utf-8',errors='replace',creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)) as process:
                for index in range(1,len(pending)+1):
                    line=process.stdout.readline()
                    if not line:raise RuntimeError('Local OCR process ended before all files were processed')
                    result=json.loads(line);name=result['name']
                    if result.get('error'):errors+=1;continue
                    reason=advertising_reason(result['lines'])
                    record=dict(reason=reason,lines=result['lines']);(cache_dir/(name+'.json')).write_text(json.dumps(record,ensure_ascii=False),'utf-8')
                    if index%250==0:print('OCR',index,'/',len(pending),flush=True)
                try:
                    if process.wait(timeout=15)!=0:raise RuntimeError('Local OCR process failed')
                except subprocess.TimeoutExpired:
                    # WinRT may retain a background thread after returning the last result.
                    process.terminate();process.wait(timeout=10)
        finally:input_path.unlink(missing_ok=True)
    for name in names:
        if name in excluded:continue
        path=cache_dir/(name+'.json')
        if not path.is_file():continue
        record=json.loads(path.read_text('utf-8'))
        if not record['reason']:continue
        candidates.append(dict(name=name,reason=record['reason'],text=' | '.join(row['text'] for row in record['lines'])))
        if apply:albums.mark_promotional(folder,name,record['reason'])
    return dict(total=len(names),processed=len(pending),errors=errors,candidates=candidates)


def pending_files(folder):
    media=folder/'media';cache_dir=media/'.promotion-ocr';excluded=albums.promotional_frames(folder)
    return [p.name for p in sorted((p for p in media.iterdir() if albums.FILE.fullmatch(p.name)),key=lambda p:p.stat().st_mtime,reverse=True)
            if p.name not in excluded and not (cache_dir/(p.name+'.json')).is_file()]


def refresh_pilot(folder,already_changed=(),stem='duplicate-review-comment-pilot'):
    from duplicate_review_queue import strip_promotional_galleries
    from nsfw_visual_learning import atomic_json
    path=folder/(stem+'.html');manifest=path.with_suffix('.json')
    if not path.is_file() or not manifest.is_file():return 0
    original=path.read_text('utf-8');excluded=albums.promotional_frames(folder);changed=set(already_changed)
    def replace(match):
        part=match[0];fixed=strip_promotional_galleries(part,excluded)
        if fixed!=part:changed.add(re.search(r'data-id="([^"]+)"',part)[1])
        return fixed
    updated=re.sub(r'<section\b[^>]*class="case"[^>]*>.*?</section>',replace,original,flags=re.S)
    if changed:
        pilot=json.loads(manifest.read_text('utf-8'))
        for proposal in pilot['proposals']:
            if proposal['case_id'] in changed:proposal['gallery_cleaned']=True
        atomic_json(manifest,pilot)
    if updated!=original:
        temp=path.with_suffix('.promotion.tmp');temp.write_text(updated,'utf-8');temp.replace(path)
    return len(changed)


def watch(folder,interval=180,batch_size=300):
    import msvcrt
    with (folder/'promotion-ocr.lock').open('a+b') as lock:
        lock.seek(0);msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        while True:
            names=pending_files(folder)[:batch_size]
            if not names:time.sleep(interval);continue
            try:
                report=scan(folder,names,apply=True)
                if report['candidates']:
                    refresh_pilot(folder)
                    refresh_pilot(folder,stem='duplicate-review-next-pilot')
                print('OCR batch',report['processed'],'errors',report['errors'],'excluded',len(report['candidates']),flush=True)
            except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as exc:
                print('OCR retry:',exc,flush=True);time.sleep(interval)


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('--data',type=Path,default=Path('data'));parser.add_argument('--pilot',action='store_true')
    parser.add_argument('--apply',action='store_true');parser.add_argument('--limit',type=int);parser.add_argument('--watch',action='store_true');args=parser.parse_args();folder=args.data.resolve()
    if args.watch:watch(folder);raise SystemExit
    if args.pilot:
        names=set(re.findall(r'media/([a-f0-9]{64}\.(?:jpg|png|webp))',(folder/'duplicate-review-comment-pilot.html').read_text('utf-8')))
    else:names=sorted(p.name for p in (folder/'media').iterdir() if albums.FILE.fullmatch(p.name))
    if args.limit:names=pending_files(folder)[:args.limit] if not args.pilot else sorted(names)[:args.limit]
    report=scan(folder,names,apply=args.apply)
    (folder/'promotion-ocr-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
    print('OCR report:',{key:value for key,value in report.items() if key!='candidates'},'candidates',len(report['candidates']),flush=True)
