import copy
import unittest

import local_extract
from domain import digest


SOURCE = 'https://t.me/yumegram'
BASE = 'Обычная версия (SFW)'
PLUS = 'Обычная версия + DLC (NSFW)'


def pair(first=BASE, second=PLUS, first_contents='', second_contents=''):
    def block(title, contents, price, deposit):
        details = f'Комплектация: {contents}\n' if contents else ''
        return f'{title}\n{details}Депозит: {deposit} ₽\nПолная стоимость: {price} ₽'

    text = f"""Статуя Example - Story от Studio
Предзаказ
Масштаб: 1/6
Размер: В/Ш/Г: 31 см/22 см/20 см
Персонаж: Example / Пример
Источник: Story
Производитель: Studio
{block(first, first_contents, 16000, 4000)}
{block(second, second_contents, 25000, 5000)}
Депозит входит в полную стоимость
Доставка оплачивается отдельно
Артикул: 12345"""
    return dict(text=text, url=SOURCE + '/1', source=SOURCE, photo_ids=[11, 12])


def anchor(post, variant='Обычная версия с дополнительным DLC (NSFW)', **changes):
    item = dict(url=post['url'], source_url=post['source'], source_fingerprint=digest(post['text']),
                source_photo_count=2, gallery_urls=['https://example.org/1', 'https://example.org/2'],
                photo_scope='shared', status='preorder', currency='RUB', vendor='Shop', shop_id=1,
                scale='1/6', height_cm=31, character='Example', maker='Studio', franchise='Story',
                model_family='Example 1/6', variant=variant, price=25000, deposit=5000,
                nsfw=True, nsfw_status='adult', evidence='Артикул 12345')
    return dict(item, **changes)


class VariantBlockDetails(unittest.TestCase):
    def test_two_quotes_with_explicit_aliases_and_compositions(self):
        cases = [
            (BASE, PLUS, '', '', 'Обычная версия с дополнительным DLC (NSFW)'),
            ('Стандартная версия (SFW)', 'Версия с DLC (NSFW)', 'статуя + подставка',
             'стандартная версия + сменное тело (18+)', 'Версия с DLC (NSFW)'),
            ('Версия А: обычная одежда', 'Версия B: нижнее белье', '', '', 'Версия B — нижнее бельё'),
            ('Версия A (Обычное лицо)', 'Версия B (Высунутый язык)', '', '', 'Версия B — лицо с высунутым языком'),
            ('Одетая версия', 'Обнажённая версия', '', '', 'Обнаженная версия'),
            ('Версия в платье', 'Версия с ленточкой', '', '', 'Версия с ленточкой'),
            ('Основная версия', 'EX версия', '', 'статуя с персонажем + сменная голова + сменное тело 18+',
             'EX — сменная голова и дополнительные детали 18+'),
            ('Обычная версия', 'Версия +18', '', 'статуя + сменное обнаженное тело + база',
             'Версия 18+ со сменным телом и базой'),
            ('Стандартная версия', 'Расширенная версия (18+)', 'статуя + подставка',
             'стандартная версия + сменное тело (18+)', 'Расширенная комплектация со сменным телом (18+)'),
            ('В купальнике', 'Без купальника', 'статуя + подставка', 'статуя + подставка',
             'Без купальника, статуя и подставка'),
            ('Коллекционное издание', 'Премиум издание', 'статуя + голова с застенчивым выражением лица',
             'статуя + 2 сменные головы (застенчивое выражение лица + томное выражение лица)',
             'Премиум издание — две сменные головы с застенчивым и томным выражениями лица'),
        ]
        for first, second, contents, extra, variant in cases:
            with self.subTest(first=first, second=second):
                post = pair(first, second, contents, extra)
                original = anchor(post, variant)
                versions = local_extract.versioned_preorder(post, original)
                self.assertEqual(len(versions), 2)
                self.assertEqual(versions[0], original)
                self.assertEqual(versions[1]['variant'], first)
                self.assertEqual((versions[1]['price'], versions[1]['deposit']), (16000, 4000))
                self.assertEqual(versions[1]['gallery_urls'], original['gallery_urls'])
                self.assertEqual(versions[1]['nsfw_status'], 'review')
                self.assertFalse(versions[1]['nsfw'])
                self.assertIn(contents, versions[1]['evidence'])
                report = local_extract.offer_coverage(post, versions)
                self.assertTrue(report['verified_variants'])
                self.assertEqual([b['contents'] for b in report['blocks']], [contents, extra])
                before = copy.deepcopy(versions)
                local_extract.recover_quotes({post['url']: post}, versions)
                self.assertEqual(versions, before)

    def test_interleaved_details_belong_to_their_price(self):
        post = pair('Обычная версия', PLUS, 'статуя + подставка',
                    'обычная версия + сменные обнаженные части тела')
        post['text'] = post['text'].replace('Размер: В/Ш/Г: 31 см/22 см/20 см\n', '').replace(
            'Комплектация:', 'Размер: не установлен\nКомплектация:').replace(
            'Депозит:', 'Тираж: 120 экз\nДепозит:')
        seed = anchor(post, 'Обычная версия со сменными частями тела DLC', height_cm=None)
        versions = local_extract.versioned_preorder(post, seed)
        self.assertEqual(len(versions), 2)
        self.assertIn('статуя + подставка', versions[1]['evidence'])
        self.assertNotIn('сменные', versions[1]['evidence'])
        for old, new in [('120 экз', '121 экз'), ('не установлен', '35 см')]:
            changed = dict(post, text=post['text'].replace(old, new, 1))
            self.assertFalse(local_extract.versioned_preorder(
                changed, dict(seed, source_fingerprint=digest(changed['text']))))

    def test_reverse_order_does_not_transfer_the_other_prices_or_category(self):
        post = pair('EX версия', 'Обычная версия', 'тело персонажа в одежде + тело персонажа 18+',
                    'тело персонажа в одежде')
        seed = anchor(post, 'EX — тело в одежде и дополнительное тело 18+', price=16000, deposit=4000)
        versions = local_extract.versioned_preorder(post, seed)
        self.assertEqual([(v['variant'], v['price'], v['deposit']) for v in versions],
                         [(seed['variant'], 16000, 4000), ('Обычная версия', 25000, 5000)])
        self.assertNotIn('18+', versions[1]['evidence'])
        self.assertFalse(versions[1]['nsfw'])
        self.assertTrue(local_extract.offer_coverage(post, versions)['verified_variants'])

    def test_reject_incomplete_or_ambiguous_anchor(self):
        post = pair()
        for changes in (dict(variant='DLC отдельно'), dict(variant='Стандарт'), dict(variant=''),
                        dict(variant='Обычная версия с дополнительным DLC (SFW)'),
                        dict(variant='Обычная версия с дополнительным DLC (NSFW) и сменной головой'),
                        dict(source_fingerprint=''), dict(source_fingerprint='old'),
                        dict(source_url='https://t.me/other'), dict(price=16000), dict(deposit=4000),
                        dict(model_family='Other'), dict(character='Other'), dict(maker='Other'),
                        dict(franchise='Other'), dict(scale='1/4'), dict(height_cm=32),
                        dict(evidence='Артикул 54321'), dict(photo_scope='variant'),
                        dict(source_photo_count=1), dict(identity_ambiguous=True)):
            with self.subTest(changes=changes):
                self.assertFalse(local_extract.versioned_preorder(post, anchor(post, **changes)))

    def test_reject_independent_goods_and_unbound_amounts(self):
        post = pair()
        for old, new in [
            (BASE, 'Комплект из двух фигурок'), (BASE, 'Сменная голова отдельно'),
            (PLUS, 'DLC (сменное тело)'), (PLUS, 'DLC отдельно'),
            (BASE, 'Стандартная версия или версия 18+ на выбор'),
            (PLUS, 'Комплектация: набор аксессуаров\n' + PLUS),
            (PLUS, PLUS + '\nКомплектация: сменная голова'),
            (PLUS, PLUS + '\nКомплектация: статуя + вторая статуя'),
            (PLUS, PLUS + '\nКомплектация: статуя + другой персонаж'),
            (PLUS, PLUS + '\nМасштаб: 1/4'), (PLUS, PLUS + '\nУсловия: только комплект'),
            ('Статуя Example', 'Статуи Example, Friend'), ('Example / Пример', 'Example и Friend'),
            ('Депозит: 4000 ₽', 'Депозит: 4000 ₽\nЦена: 12000 ₽'),
            ('Полная стоимость: 16000 ₽', 'Полная стоимость: 16000 ₽ на выбор'),
            ('Депозит: 4000 ₽\nПолная стоимость: 16000 ₽', ''),
        ]:
            with self.subTest(old=old, new=new):
                changed = dict(post, text=post['text'].replace(old, new, 1))
                for variant in (PLUS, 'Обычная версия с дополнительным DLC (NSFW)'):
                    self.assertFalse(local_extract.versioned_preorder(changed, anchor(changed, variant)))

    def test_no_false_binding_for_letter_variants(self):
        for text in ('Версия B: сменное тело', 'Версия B: другой персонаж', 'Версия B: две фигурки',
                     'Версия B: набор аксессуаров', 'Версия B: обычная одежда'):
            post = pair('Версия А: обычная одежда', text)
            self.assertFalse(local_extract.versioned_preorder(post, anchor(post, text)))

    def test_mixed_or_unbound_galleries_are_not_proof(self):
        post = pair()
        seed = anchor(post)
        versions = local_extract.versioned_preorder(post, seed)
        self.assertEqual(len(versions), 2)
        for changes in (dict(photo_ids=[11, 11]), dict(photo_ids=[]), dict(images=['other.png']),
                        dict(photo_ids=[11, 12, 13])):
            self.assertFalse(local_extract.versioned_preorder(dict(post, **changes), seed))
        changed = [seed, dict(versions[1], gallery_urls=['https://example.org/3'])]
        self.assertFalse(local_extract.offer_coverage(post, changed)['verified_variants'])

    def test_feed_can_supply_origin_before_item_enrichment(self):
        post = pair()
        seed = anchor(post, source_url='', source_photo_count=0, gallery_urls=[], photo_scope='')
        items = [seed]
        local_extract.recover_quotes({post['url']: post}, items)
        self.assertEqual(len(items), 2)
        self.assertTrue(all(item['source_url'] == SOURCE and item['source_photo_count'] == 2
                            for item in items))
        self.assertTrue(local_extract.offer_coverage(post, items)['verified_variants'])
        for changes in (dict(source='https://t.me/other'), dict(source=''), dict(photo_ids=[])):
            changed = dict(post, **changes)
            self.assertFalse(local_extract.versioned_preorder(changed, dict(seed, source_url='',
                                                                        source_photo_count=0)))

    def test_gallery_must_belong_to_the_post_before_copying_it(self):
        post = pair()
        seed = anchor(post, gallery_source=post['url'])
        first, second = seed['gallery_urls']
        for changes in (dict(gallery_source='https://t.me/other/7'),
                        dict(gallery_source=SOURCE + '/2'),
                        dict(gallery_urls=[first, second, first]),
                        dict(gallery_urls=[first, first]),
                        dict(gallery_urls=[first, second, 'https://example.org/3']),
                        dict(gallery_urls=[first]),
                        dict(image='https://example.org/3'),
                        dict(gallery_cache={'https://example.org/3': 'other.jpg'})):
            with self.subTest(changes=changes):
                original = dict(seed, **changes)
                self.assertFalse(local_extract.versioned_preorder(post, original))
                items = [copy.deepcopy(original)]
                local_extract.recover_quotes({post['url']: post}, items)
                self.assertEqual(items, [original])
        versions = local_extract.versioned_preorder(post, seed)
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[1]['gallery_source'], post['url'])
        versions[1]['gallery_source'] = 'https://t.me/other/7'
        self.assertFalse(local_extract.offer_coverage(post, versions)['verified_variants'])

    def test_two_identical_quotes_still_need_two_distinct_headings(self):
        post = pair('Обычная версия', '18+ версия')
        post['text'] = post['text'].replace('16000', '25000').replace('4000', '5000').replace(
            'В/Ш/Г: 31 см/22 см/20 см', 'Ш 22 см / В 31 см / Г 20 см')
        versions = local_extract.versioned_preorder(post, anchor(post, '18+ версия'))
        self.assertEqual([v['variant'] for v in versions], ['18+ версия', 'Обычная версия'])
        self.assertFalse(local_extract.versioned_preorder(post, anchor(post, '')))
        altered = dict(post, text=post['text'].replace('Обычная версия', '18+ версия'))
        self.assertFalse(local_extract.versioned_preorder(altered, anchor(altered, '18+ версия')))

    def test_bare_number_is_not_a_proven_height(self):
        post = pair()
        post['text'] = post['text'].replace('В/Ш/Г: 31 см/22 см/20 см', '31')
        self.assertFalse(local_extract.versioned_preorder(post, anchor(post)))

    def test_other_sellers_cannot_use_new_aliases(self):
        post = dict(pair(), url='https://t.me/other/1', source='https://t.me/other')
        self.assertFalse(local_extract.versioned_preorder(post, anchor(post)))
