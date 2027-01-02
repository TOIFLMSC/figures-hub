// Isolated file:// review with the real report generator and intercepted journals.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {pathToFileURL} = require('node:url');

const fixture = `
from pathlib import Path
import json, sys, sqlite3
from contextlib import closing
from unittest.mock import patch
from tests.test_photo_clarification import PhotoTests, queue, storage, nightly_review, pilot_signature
import photo_advice, unified_review

test = PhotoTests()
test.setUp()
try:
    test.control()
    report = Path(sys.argv[1])
    families = [dict(id=f'F{i}', kind='nsfw', reason='Семейство', family_review=True) for i in range(4)]
    for family in families:
        family['html'] = queue.section(family, [])
    service = dict(endpoint='http://127.0.0.1:8794', token='family-test', offset=4, live_controls=True)
    queue.assemble(report, dict(cases=families), 'test-token', 8792, set(), pilot=True, family_service=service)
    open_queue = test.review.live_controls(set(), versioned=True)
    with storage.db(test.path) as c:
        test.context(c, restricted=True)
    held = test.review.live_controls({'AB'}, versioned=True)
    folder = test.folder
    (folder/'duplicate-review-current.json').write_text(json.dumps(test.manifest), 'utf-8')
    (folder/'duplicate-review-live.key').write_text('test-token', 'ascii')
    (folder/'nsfw-retrained-audit.key').write_text('family-test', 'ascii')
    nightly_review.render_control(folder)
    (report.parent/'pilot.html').write_bytes((folder/nightly_review.CONTROL).read_bytes())
    family = dict(rows=[dict(id='F3', number=1, previous='pending', decision='uncertain',
                             variants=1, card_html='')])
    with closing(sqlite3.connect(folder/'nsfw-retrained-audit.sqlite')) as audit, audit:
        audit.execute('UPDATE family_review_plan SET signature=?,plan_json=?',
                      (pilot_signature(family), json.dumps(family)))
    proposals = [dict(case_id='AB', keys=test.keys, algorithm=dict(decision='distinct', reason='Пилот'))]
    with storage.db(test.path) as c:
        registry = storage.meta(c, nightly_review.REGISTRY)
        storage.remember(c, 'duplicate-pilot-report:test', pilot_signature(proposals))
        storage.remember(c, nightly_review.REGISTRY, dict(plans=[]))
    unified_review.render(folder, [], [dict(id='test', proposals=proposals)])
    (report.parent/'signed.html').write_bytes((folder/'unified-review.html').read_bytes())
    with storage.db(test.path) as c:
        test.context(c)
        index, _ = test.review.current_questions(c)
        storage.remember(c, photo_advice._key(index.photos['AB']['album']), {test.files[0]: 'other'})
    ordinary = test.review.live_controls(set(), versioned=True)
    assert 'Подсказка Sol' in ordinary['cases'][0]['html']
    with storage.db(test.path) as c:
        c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
        c.execute("UPDATE listings SET value=json_set(value,'$.photo_scope','') WHERE lot=?", (test.a['lot'],))
    with patch('review_priority.ranks', return_value={test.keys[0]:0}):
        plain_signed = test.review.live_controls({'AB','AB#refresh'}, versioned=True)
    with storage.db(test.path) as c:
        storage.remember(c, nightly_review.REGISTRY, registry)
    plain = test.review.live_controls({'AB','AB#refresh'}, versioned=True)
    assert plain['controls'] == ['AB'] and 'data-step=' not in plain['cases'][0]['html']
    assert not plain_signed['controls'] and 'data-step=' not in plain_signed['cases'][0]['html']
    from tests.test_choice_review import ChoiceReview
    choice = ChoiceReview()
    try:
        choice.setUp()
        choices = choice.f.review.live_questions(set())
        queue.assemble(report.parent/'choice.html', dict(cases=[]), 'test-token', 8792, set())
    finally:
        choice.doCleanups()
    packages = PhotoTests()
    try:
        packages.setUp()
        spec, photos = packages.package_comparison()
        comparison = queue.photo_card(spec, photos, 'shared')['html']
        assert 'тоже «' in comparison and 'В примечании A' in comparison
        photos['price_labels'] = {photos['sides'][0][0].lot: 'С плащом'}
        priced = queue.photo_card(spec, photos, 'priced')['html']
        spec['html'] = '<p class="shared-question">Уточнить состав?</p>' + spec['html']
        special = queue.photo_card(spec, photos, 'special')['html']
    finally:
        packages.doCleanups()
    print(json.dumps(dict(open=open_queue, held=held, ordinary=ordinary, plain=plain, plain_signed=plain_signed,
                          comparison=comparison, priced=priced, special=special, choices=choices)))
finally:
    test.doCleanups()
`;

async function checkChoice(browser, report, queues) {
    const page = await browser.newPage({viewport:{width:390,height:844}});
    page.setDefaultTimeout(4000);
    const headers = {'access-control-allow-origin':'*','access-control-allow-headers':'*'};
    let submitted;
    await page.route('http://**/*', async route => {
        const request=route.request(), url=new URL(request.url());
        if(request.method()==='OPTIONS')return route.fulfill({headers});
        let json={};
        if(url.pathname==='/api/queue')json=queues.choices;
        if(url.pathname==='/api/photo-quality')json={matched:9,different:1,missing:2,owner_unsure:1,accessory:3,abstained:0};
        if(url.pathname==='/api/decisions'){
            submitted=request.postDataJSON();
            json={AB:{decision:'choice',status:'applied',note:'',detail:''}};
        }
        await route.fulfill({headers,json});
    });
    try {
        await page.goto(pathToFileURL(report).href);
        await page.locator('.model-details summary').click();
        await page.locator('#photo-quality').filter({hasText:'9 из 10 (90%)'}).waitFor();
        await page.locator('.model-details summary').click();
        await page.locator('[data-choice="choice"]').click();
        await page.waitForFunction(()=>confirmed.AB?.decision==='choice');
        assert.equal(submitted.AB.decision,'choice');
        assert.equal(submitted.AB.question_revision,queues.choices.question_revisions.AB);
    } finally {await page.close();}
}

async function checkFastPhotos(browser, report, queues, mode='normal') {
    const page = await browser.newPage();
    page.setDefaultTimeout(3000);
    const headers = {'access-control-allow-origin':'*', 'access-control-allow-headers':'*'};
    const other = {id:'CD', html:queues.open.cases[0].html.replace('data-id="AB"', 'data-id="CD"')};
    const open = {...queues.open, cases:[...queues.open.cases, other], controls:['AB','CD'],
        question_revisions:{...queues.open.question_revisions, CD:'sibling'}};
    const independent = {id:'EF', html:other.html.replace('data-id="CD"', 'data-id="EF"')};
    const preserve = ['legacy','conflict','neighbor'].includes(mode);
    if (mode === 'busy' || preserve) {
        open.cases.push(independent);
        open.controls.push('EF');
        open.question_revisions.EF = 'independent';
    }
    let saved = false, requests = 0, ackTime = 0;
    let release, releaseOld, releaseAck;
    const ackGate = new Promise(resolve => { releaseAck = resolve; });
    const gate = new Promise(resolve => { release = resolve; });
    const oldGate = new Promise(resolve => { releaseOld = resolve; });
    let delayOld = false;
    let polls = 0;
    await page.route('http://**/*', async route => {
        const request = route.request();
        const url = new URL(request.url());
        if (request.method() === 'OPTIONS') return route.fulfill({headers});
        let json = {};
        if (url.pathname.endsWith('/photos')) {
            requests++;
            if (mode === 'moved') await ackGate;
            saved = true;
            if (mode === 'conflict') return route.fulfill({headers, status:409, json:{detail:'changed'}});
            json = {saved:true, case_id:'AB', affected_ids:['AB','CD']};
            if (mode === 'legacy') delete json.affected_ids;
            ackTime = performance.now();
        } else if (url.pathname.endsWith('/state') && url.port === '8794' && ['saved','moved'].includes(mode)) {
            json = Object.fromEntries(['F0','F1','F2'].map(id =>
                [id, {decision:'adult', note:'', status:'applied'}]));
        } else if (url.pathname.endsWith('/queue')) {
            if (url.port === '8794') json = {cases:[]};
            else if (!saved) {
                json = open;
                if (delayOld) await oldGate;
            }
            else {
                polls++;
                await gate;
                json = {...queues.plain, archived:['CD'], deferred:['CD']};
                if (mode === 'busy' || preserve) json = {...json, cases:[...json.cases, independent],
                    controls:['AB','EF'], question_revisions:{...json.question_revisions, EF:'independent'}};
                if (mode === 'conflict') json = open;
                if (mode === 'neighbor') json = {...json, cases:[...json.cases, other], archived:[], deferred:[],
                    controls:['AB','CD','EF'], question_revisions:{...json.question_revisions, CD:'sibling'}};
            }
        }
        await route.fulfill({headers, json});
    });
    const current = page.locator('.case:visible');
    try {
        await page.goto(pathToFileURL(report).href+'?case=AB');
        await page.waitForFunction(() => questionsLoaded && !queueRefreshing);
        if (preserve) {
            const id = mode === 'neighbor' ? 'CD' : 'EF';
            await page.locator('#queue-next').click();
            if (id === 'EF') await page.locator('#queue-next').click();
            assert.equal(await current.getAttribute('data-id'), id);
            await current.locator('.photo-check').first().check();
            if (id === 'EF') await page.locator('#queue-previous').click();
            await page.locator('#queue-previous').click();
        }
        if (mode === 'busy') {
            delayOld = true;
            const oldPoll = page.waitForRequest(request => request.url().includes('/api/queue?controls='));
            await page.evaluate(() => { refreshQueue(); });
            await oldPoll;
        }
        const all = current.getByRole('button', {name:'На всех', exact:true});
        const firstLabel = current.locator('.photo-choice select').first();
        if (mode === 'normal') {
            await page.setViewportSize({width:375, height:812});
            await firstLabel.selectOption('shared');
            assert.equal(await current.locator('.photo-submit').isDisabled(), true);
        }
        await all.click();
        assert.equal(await current.locator('.photo-check:checked').count(), 5);
        assert.equal(await current.locator('.photo-choice select').evaluateAll(
            fields => fields.every(field => field.value === 'character')), true);
        assert.equal(await current.locator('.photo-status').textContent(), 'Отмечено 5 из 5');
        assert.equal(await current.locator('.photo-submit').isEnabled(), true);
        assert.equal(requests, 0);
        if (mode === 'normal') {
            assert.equal(await page.locator('[data-id=CD] .photo-check:checked').count(), 0);
            await firstLabel.selectOption({label:'Элемент комплектации'});
            assert.equal(await firstLabel.inputValue(),'accessory');
            assert.equal(await current.locator('.photo-check:checked').count(), 4);
            await current.locator('.photo-choice select').nth(1).selectOption('shared');
        }
        const ack = page.waitForResponse(response => response.url().endsWith('/api/photos'));
        await current.locator('.photo-submit').click();
        if (mode === 'moved') {
            await page.locator('#queue-next').click();
            await page.locator('#queue-next').click();
            assert.equal(await current.getAttribute('data-id'), 'F0');
            releaseAck();
        }
        const response = await ack;
        const labels = Object.values(response.request().postDataJSON().labels);
        assert.equal(labels.length, 5);
        assert.equal(labels.filter(label => label === 'character').length, mode === 'normal' ? 3 : 5);
        if (mode === 'normal') assert.ok(labels.includes('shared') && labels.includes('accessory'));
        assert.equal(requests, 1);
        const expected = ['busy','neighbor'].includes(mode) ? 'EF' : mode === 'only' ? '' :
            mode === 'saved' ? 'F3' : 'F0';
        await page.waitForFunction(id => (document.querySelector('.case:not([hidden])')?.dataset.id || '') === id,
            expected, {timeout:1000});
        if (mode === 'normal') console.log('ACK to next card in Chrome (ms)', Math.round(performance.now()-ackTime));
        assert.equal(await page.locator('#review-progress').getAttribute('value'), ['saved','moved'].includes(mode) ? '3' : '0');
        if (['saved','moved'].includes(mode)) assert.equal(await page.locator('#undecided').isChecked(), false);
        await page.locator('[data-id=AB] .photo-form').evaluate(form => form.dispatchEvent(new Event('submit')));
        assert.equal(requests, 1);
        if (mode === 'only') {
            assert.match(await page.locator('#empty-queue h2').textContent(), /Привязка сохранена/);
        } else if (mode === 'busy') {
            await current.locator('.photo-check').first().check();
            releaseOld();
            await page.waitForFunction(() => !refreshAgain && queueRefreshing);
            assert.equal(await current.getAttribute('data-id'), 'EF');
        } else if (mode !== 'neighbor' && mode !== 'moved') {
            await current.locator('.comment').fill('Текущий выбор');
        }
        assert.equal(await page.locator('.case[data-id=CD]:visible').count(), 0);
        release();
        await page.waitForFunction(() => !queueRefreshing);
        assert.equal(polls, 1);
        assert.equal(await current.getAttribute('data-id'), expected || 'AB');
        if (mode === 'busy') assert.equal(await current.locator('.photo-check').first().isChecked(), true);
        else if (mode === 'neighbor') assert.equal(await page.locator('[data-id=CD] .photo-check').first().isChecked(), true);
        else if (expected && mode !== 'moved') assert.equal(await current.locator('.comment').inputValue(), 'Текущий выбор');
        if (mode === 'legacy' || mode === 'conflict') {
            assert.equal(await page.locator('[data-id=EF] .photo-check').first().isChecked(), true);
        }
        if (mode === 'conflict') {
            assert.equal(await page.locator('[data-id=AB] .photo-check').first().isEnabled(), true);
        } else {
            assert.equal(await page.locator('[data-id=AB] .decision').count(), 1);
        }
        if (mode === 'only') assert.equal(await page.locator('#filter option[value=all]').textContent(), 'Все (1)');
        assert.equal(await page.locator('.case[data-id=AB]').count(), 1);
        assert.equal(await page.locator('.case[data-id=CD]:visible').count(), 0);
    } finally {
        releaseAck();
        releaseOld();
        release();
        await page.close();
    }
}

async function checkTarget(browser, report, queues, target, failure) {
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    if (target === 'live') await page.addInitScript(() => {
        const timeout = AbortSignal.timeout.bind(AbortSignal);
        const deadlines = new WeakMap();
        AbortSignal.timeout = ms => {
            const signal = timeout(ms);
            deadlines.set(signal, ms);
            return signal;
        };
        const original = window.fetch;
        window.budgets = {};
        window.fetch = (url, opts) => {
            window.budgets[new URL(url).pathname] = deadlines.get(opts.signal);
            return original(url, opts);
        };
    });
    if (target === 'stored') await page.addInitScript(() => {
        localStorage.setItem('figures-hub-review-v2-unified-active-case', 'AB');
    });
    const headers = {'access-control-allow-origin':'*', 'access-control-allow-headers':'*'};
    await page.route('http://**/*', async route => {
        const request = route.request();
        const url = new URL(request.url());
        if (request.method() === 'OPTIONS') return route.fulfill({headers});
        const family = url.port === '8794';
        const state = url.pathname.endsWith('/state');
        if (!family && (failure === 'service' || failure === 'queue' && !state)) {
            return route.fulfill({headers, status:500});
        }
        if (!family && !state) await page.waitForFunction(() => stateLoaded);
        const json = state ? {} : family ? {cases:[]} : queues.open;
        await route.fulfill({headers, json});
    });
    try {
        const url = pathToFileURL(report).href;
        await page.goto(url + (target === 'stored' ? '' : '?case=AB'));
        const current = page.locator('.case:visible');
        await current.waitFor();
        assert.equal(await current.getAttribute('data-id'), failure ? 'F0' : 'AB');
        if (target === 'live') {
            const limits = await page.evaluate(() => window.budgets);
            assert.ok(limits['/api/queue'] >= 30000);
            assert.equal(limits['/api/state'], 12000);
        }
        if (!failure) assert.equal(await current.locator('.photo-check').count(), 5);
    } finally {
        await page.close();
    }
}

async function checkSignedComparison(browser, report, queues) {
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    const headers = {'access-control-allow-origin':'*', 'access-control-allow-headers':'*'};
    let revision = '';
    await page.route('http://**/*', route => {
        const url = new URL(route.request().url());
        if (route.request().method() === 'OPTIONS') return route.fulfill({headers});
        const json = url.pathname.endsWith('/state') ? {} : url.port === '8794' ? {cases:[]} :
            !revision ? queues.held : {...queues.ordinary, question_revisions:{AB:revision},
                cases:[{id:'AB',html:queues[revision]}]};
        return route.fulfill({headers,json});
    });
    try {
        await page.goto(pathToFileURL(report).href);
        await page.waitForFunction(() => questionsLoaded && !queueRefreshing);
        const card = page.locator('.case[data-id=AB]');
        assert.equal(await card.count(), 0);
        for (revision of ['comparison','priced','special']) {
            await page.evaluate('refreshQueue()');
            assert.equal(await card.getAttribute('data-signed-pilot'), 'true');
            assert.equal(await card.getAttribute('data-question-revision'), revision);
            assert.match(await card.textContent(), /С плащом/);
            assert.doesNotMatch(await card.textContent(), /тоже «|В примечании A|по цене в посте/);
            assert.equal(await card.locator('[data-package-label]').count(), 0);
            assert.match(await card.textContent(), /A · 14 820 ₽ · Комплектация не указана/);
            if (revision==='special') assert.match(await card.textContent(), /Уточнить состав\?/);
        }
    } finally {await page.close();}
}

async function checkPriceLabels(browser, report, queues) {
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    const headers = {'access-control-allow-origin':'*', 'access-control-allow-headers':'*'};
    let revision = 'priced';
    let control = false;
    await page.route('http://**/*', route => {
        const url = new URL(route.request().url());
        if (route.request().method()==='OPTIONS') return route.fulfill({headers});
        const json = url.pathname.endsWith('/state') ? {} : url.port === '8794' ? {cases:[]} :
            {...queues.ordinary, controls:control ? ['AB'] : [], question_revisions:{AB:revision},
                cases:control ? [] : [{id:'AB', html:queues[revision]}]};
        return route.fulfill({headers,json});
    });
    try {
        await page.goto(pathToFileURL(report).href+'?case=AB');
        await page.waitForFunction(() => questionsLoaded && !queueRefreshing);
        const card = page.locator('.case[data-id=AB]');
        assert.equal(await card.locator('[data-package-label]').count(), 2);
        assert.match(await card.textContent(), /A · 14 820 ₽ · С плащом \(по цене в посте\)/);
        assert.doesNotMatch(await card.textContent(), /тоже «/);
        revision = 'comparison';
        await page.evaluate('refreshQueue()');
        assert.doesNotMatch(await card.textContent(), /по цене в посте/);
        assert.match(await card.textContent(), /тоже «/);
        revision = 'special';
        await page.evaluate('refreshQueue()');
        assert.equal(await card.locator('[data-package-label]').count(), 2);
        control = true;
        await page.evaluate('refreshQueue()');
        assert.equal(await card.locator('[data-package-label]').count(), 0);
        assert.doesNotMatch(await card.textContent(), /по цене в посте|В примечании A/);
        assert.match(await card.textContent(), /Уточнить состав\?/);
        assert.match(await card.textContent(), /A · 14 820 ₽ · Комплектация не указана/);
        assert.match(await card.textContent(), /B · 14 820 ₽ · С плащом/);
    } finally {await page.close();}
}

async function checkRecovery(browser, report, queues, signed) {
    const page = await browser.newPage();
    const headers = {'access-control-allow-origin':'*', 'access-control-allow-headers':'*'};
    let held = true;
    let plain = false;
    await page.route('http://**/*', async route => {
        const request = route.request();
        const url = new URL(request.url());
        if (request.method() === 'OPTIONS') return route.fulfill({headers});
        let json = {};
        if (url.pathname.endsWith('/queue')) {
            if (url.port === '8794') json = {cases:[]};
            else if (held) json = queues.held;
            else if (plain) {
                const known = url.searchParams.get('known').split(',');
                json = signed ? queues.plain_signed : queues.plain;
                if (!known.includes('AB#refresh')) json = {...json, cases:[]};
            } else if (signed) json = queues.ordinary;
            else {
                const other = {id:'CD', html:queues.open.cases[0].html.replace('data-id="AB"', 'data-id="CD"')};
                json = {...queues.open, cases:[...queues.open.cases, other], controls:['AB','CD']};
            }
        }
        await route.fulfill({headers, json});
    });
    try {
        await page.goto(pathToFileURL(report).href);
        await page.waitForFunction(() => questionsLoaded && !queueRefreshing);
        assert.equal(await page.locator('.case[data-id=AB]').count(), 0);
        assert.equal(await page.locator('.case:visible').count(), signed ? 1 : 0);
        held = false;
        await page.evaluate('refreshQueue()');
        const card = page.locator('.case[data-id=AB]');
        assert.equal(await card.count(), 1);
        assert.equal(await page.locator('.case[data-id=CD]').count(), 0);
        if (signed) {
            assert.equal(await card.getAttribute('data-signed-pilot'), 'true');
            await page.evaluate('refreshQueue()');
            assert.equal(await card.locator('.photo-advice:visible').count(), 0);
            assert.doesNotMatch(await card.textContent(), /Подсказка Sol/);
            plain = true;
            await page.evaluate('refreshQueue()');
            assert.equal(await card.getAttribute('data-signed-pilot'), 'true');
            assert.equal(await card.locator('.decision').count(), 1);
        } else {
            assert.equal(await card.isVisible(), true);
            assert.equal(await card.locator('.photo-check').count(), 5);
        }
    } finally {
        await page.close();
    }
}

async function check(browser, report, queues) {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    page.setDefaultTimeout(5000);
    const answers = Object.fromEntries(['F0','F1','F2'].map(id =>
        [id, {decision:'adult', note:'', status:'applied'}]));
    let held = true;
    let plain = false;
    await page.route('**/*', async route => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.protocol === 'file:') return route.continue();
        const headers = {'access-control-allow-origin':'*', 'access-control-allow-headers':'*'};
        if (request.method() === 'OPTIONS') return route.fulfill({headers});
        const family = url.port === '8794';
        let json;
        if (url.pathname.endsWith('/state')) json = family ? answers : {};
        if (url.pathname.endsWith('/queue')) {
            json = family ? {cases:[]} : held ? queues.held : queues.open;
            if (!family && !held && plain) {
                const known = url.searchParams.get('known').split(',');
                json = known.includes('AB#refresh') ? queues.plain : {...queues.plain, cases:[]};
            }
        }
        if (url.pathname.endsWith('/decisions') && family) {
            json = request.postDataJSON();
            Object.assign(answers, json);
        }
        if (!json) return route.abort();
        await route.fulfill({headers, json});
    });
    const current = page.locator('.case:visible');
    const progress = async (saved, total) => {
        await page.waitForFunction(text => document.querySelector('#selection').textContent === text,
            `Сохранено ${saved} из ${total}`);
        assert.equal(await page.locator('#review-progress').getAttribute('max'), String(total));
        assert.equal(await page.locator('#filter option[value=all]').textContent(), `Все (${total})`);
        assert.equal(await page.locator('.case[data-step=waiting]:visible').count(), 0);
    };
    try {
        await page.goto(pathToFileURL(report).href);
        await progress(3, 4);
        assert.equal(await current.getAttribute('data-id'), 'F3');
        assert.equal(await page.locator('#visible').textContent(), 'Группа 1 из 1');
        assert.equal(await page.locator('#undecided').isChecked(), true);
        held = false;
        await page.evaluate('refreshQueue()');
        await progress(3, 5);
        await page.locator('#queue-previous').click();
        assert.equal(await current.getAttribute('data-id'), 'AB');
        await current.locator('.photo-check').first().check();
        await page.evaluate('refreshQueue()');
        assert.equal(await current.locator('.photo-check').first().isChecked(), true);
        held = true;
        await page.evaluate('refreshQueue()');
        await progress(3, 4);
        assert.equal(await current.getAttribute('data-id'), 'F3');
        await current.locator('.decision-action[data-choice=adult]').click();
        await progress(4, 4);
        assert.equal(await current.count(), 0);
        held = false;
        await page.evaluate('refreshQueue()');
        await progress(4, 5);
        assert.equal(await current.getAttribute('data-id'), 'AB');
        assert.equal(await current.locator('.photo-check').count(), 5);
        assert.equal(await current.locator('.photo-check').first().isEnabled(), true);
        assert.equal(await page.locator('.case[data-id=AB]').count(), 1);
        held = true;
        await page.evaluate('refreshQueue()');
        await progress(4, 4);
        held = false;
        plain = true;
        await page.evaluate('refreshQueue()');
        await progress(4, 5);
        assert.equal(await current.getAttribute('data-id'), 'AB');
        assert.equal(await current.locator('.photo-check').count(), 0);
        assert.equal(await current.locator('.decision-action').count() > 0, true);
        assert.equal(await current.getAttribute('data-question-revision'), queues.plain.question_revisions.AB);
        assert.doesNotMatch(await current.textContent(), /97%|Подсказка Sol/);
        assert.deepEqual(errors, []);
    } finally {
        await page.close();
    }
}

(async () => {
    const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'figures-review-'));
    const report = path.join(folder, 'unified-review.html');
    const browser = await chromium.launch({channel:'chrome'});
    try {
        const queues = JSON.parse(execFileSync(process.env.REVIEW_PYTHON || 'python',
            ['-B', '-c', fixture, report], {encoding:'utf8'}));
        await checkTarget(browser, report, queues, 'live');
        await checkSignedComparison(browser, path.join(folder, 'signed.html'), queues);
        await checkPriceLabels(browser, report, queues);
        await checkChoice(browser, path.join(folder, 'choice.html'), queues);
        await check(browser, report, queues);
        await checkRecovery(browser, path.join(folder, 'pilot.html'), queues, false);
        await checkRecovery(browser, path.join(folder, 'signed.html'), queues, true);
        const selected = fs.readFileSync(report, 'utf8').replace('<dialog id="photo-dialog">',
            queues.open.cases[0].html+'<dialog id="photo-dialog">');
        const targeted = path.join(folder, 'targeted.html');
        fs.writeFileSync(targeted, selected);
        await checkFastPhotos(browser, targeted, queues);
        await checkFastPhotos(browser, targeted, queues, 'busy');
        await checkFastPhotos(browser, targeted, queues, 'legacy');
        await checkFastPhotos(browser, targeted, queues, 'conflict');
        await checkFastPhotos(browser, targeted, queues, 'neighbor');
        await checkFastPhotos(browser, targeted, queues, 'saved');
        await checkFastPhotos(browser, targeted, queues, 'moved');
        await checkFastPhotos(browser, path.join(folder, 'pilot.html'), queues, 'only');
        await checkTarget(browser, targeted, queues, 'explicit');
        await checkTarget(browser, targeted, queues, 'stored');
        await checkTarget(browser, targeted, queues, 'stored', 'queue');
        await checkTarget(browser, targeted, queues, 'stored', 'service');
        // A tab generated before the fix can still contain a waiting card.
        const html = fs.readFileSync(report, 'utf8').replace('<dialog id="photo-dialog">',
            '<section hidden class="case" data-step="waiting" data-nightly-control="true" data-kind="review" data-id="AB"><header><span class="caseid">AB</span></header></section><dialog id="photo-dialog">');
        fs.writeFileSync(report, html);
        await check(browser, report, queues);
        console.log('Unified review: fresh and previously generated pages passed');
    } finally {
        await browser.close();
        fs.rmSync(folder, {recursive:true, force:true});
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
