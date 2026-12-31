import json
import unittest

import local_extract
from domain import digest


STANDARD = """Стандартная версия
Депозит: 8 100 ₽
Полная стоимость: 21 600 ₽"""
DLC = """Версия с DLC (сменное тело 18+)
Комплектация: фигурка и сменное тело
Депозит: 13 200 руб.
Полная стоимость: 32 900 руб."""


def post(*blocks):
    text = """Фигурка Hero. Предзаказ открыт
Масштаб: 1/6
Персонаж: Hero
Производитель: Studio
Источник: Story

""" + '\n\n'.join(blocks) + """

Депозит входит в полную стоимость
Доставка оплачивается отдельно
Артикул: 12345"""
    return dict(url='https://t.me/yumegram/1', text=text)


def item(**changes):
    base = dict(url=post()['url'], status='preorder', currency='RUB', scale='1/6',
                character='Hero', maker='Studio', model_family='Hero', variant='DLC',
                price=32900, deposit=13200, nsfw=True, nsfw_status='adult',
                gallery_urls=['https://example.org/photo.jpg'])
    return dict(base, **changes)


class PublicationProducts(unittest.TestCase):
    def setUp(self):
        self.source = dict(url=post()['url'], date='2026-01-01', text="""Предзаказ открыт
Производитель: Studio
Источник: Story
Масштаб: 1/6
Персонаж: Hero
Артикул: 54321
Высота: 46,5 см

Персонаж: Other
Артикул: 54322
Высота: 42 см

Цена за одну фигурку: 21 600 ₽
Депозит: 8 100 ₽""")
        self.hero = item(variant='', price=21600, deposit=8100, height_cm=46.5, evidence='Артикул 54321')
        self.other = dict(self.hero, character='Other', model_family='Other', height_cm=42,
                          evidence='Артикул 54322')

    def test_shared_quote_keeps_two_source_boundaries_even_with_one_offer(self):
        report = local_extract.offer_coverage(self.source, [self.hero])
        self.assertFalse(report['complete'])
        self.assertFalse(report['verified_variants'])
        self.assertEqual(report['mixed_reason'], 'multiple_products')
        self.assertEqual(report['price_scope'], 'unit')
        self.assertEqual(len(report['blocks']), 1)
        quote = report['blocks'][0]
        self.assertEqual((quote['kind'], quote['price'], quote['deposit'], quote['currency']),
                         ('unit', 21600, 8100, 'RUB'))
        first, second = report['products']
        self.assertEqual([p['quote_indices'] for p in (first, second)], [[0], [0]])
        self.assertEqual([first['state'], second['state']], ['matched', 'unresolved'])
        self.assertEqual((first['article'], first['height_cm']), ('54321', 46.5))
        self.assertNotIn('character', second)
        self.assertNotIn('article', second)
        for product, name in ((first, 'Hero'), (second, 'Other')):
            start, end = product['span']
            self.assertTrue(self.source['text'][start:end].startswith('Персонаж: '+name))
            self.assertNotIn('Цена', self.source['text'][start:end])
        self.assertFalse(local_extract.versioned_preorder(self.source, self.hero))
        offers = [self.hero.copy()]
        local_extract.recover_quotes({self.source['url']: self.source}, offers)
        self.assertEqual(offers, [self.hero])

    def test_seller_order_not_response_order_decides_product_identity(self):
        report = local_extract.offer_coverage(self.source, [self.other, self.hero])
        self.assertTrue(report['complete'])
        self.assertFalse(report['verified_variants'])
        self.assertEqual([p['article'] for p in report['products']], ['54321', '54322'])
        for bad in (dict(self.other, evidence='Артикул 54321'), dict(self.other, height_cm=46.5),
                    dict(self.other, deposit=7000), dict(self.other, character='Hero / Other')):
            self.assertFalse(local_extract.offer_coverage(self.source, [self.hero, bad])['complete'])

    def test_unlabelled_shared_price_is_not_evidence_of_a_sale_per_character(self):
        source = dict(self.source, text=self.source['text'].replace('Цена за одну фигурку', 'Полная стоимость'))
        self.assertIsNone(local_extract.extract(source, dict(name='Shop', id=1))[0])
        report = local_extract.offer_coverage(source, [self.hero, self.other])
        self.assertFalse(report['complete'])
        self.assertEqual(report['price_scope'], 'unknown')
        self.assertEqual(len(report['products']), 2)

    def test_local_character_metadata_has_priority_over_a_shared_header(self):
        text = self.source['text'].replace('Масштаб: 1/6\n', '')
        text = text.replace('Персонаж: Hero', 'Персонаж: Hero\nМасштаб: 1/6')
        text = text.replace('Персонаж: Other', 'Персонаж: Other\nМасштаб: 1/4\nСтудия: New\nТайтл: Other Story')
        source = dict(self.source, text=text)
        other = dict(self.other, scale='1/4', maker='New', franchise='Other Story')
        report = local_extract.offer_coverage(source, [other, self.hero])
        self.assertTrue(report['complete'])
        self.assertEqual([p['scale'] for p in report['products']], ['1/6', '1/4'])
        self.assertEqual([p['maker'] for p in report['products']], ['Studio', 'New'])
        self.assertEqual([p['franchise'] for p in report['products']], ['Story', 'Other Story'])
        for wrong in (dict(other, scale='1/6'), dict(other, maker='Studio'), dict(other, franchise='Story')):
            self.assertFalse(local_extract.offer_coverage(source, [self.hero, wrong])['complete'])
        self.assertFalse(local_extract.offer_coverage(source, [self.hero, self.other])['complete'])

    def test_ambiguous_header_cannot_supply_a_shared_scale(self):
        source = dict(self.source, text=self.source['text'].replace('Масштаб: 1/6', 'Масштаб: 1/6\nМасштаб: 1/4'))
        report = local_extract.offer_coverage(source, [self.hero, self.other])
        self.assertFalse(report['complete'])
        self.assertFalse(any(p['state'] == 'matched' for p in report['products']))

    def test_explicit_set_and_bonus_do_not_create_an_extra_individual_sale(self):
        source = dict(self.source, text=self.source['text'] + '\nЦена за комплект: 40 000 ₽\n'
                      'Бонус за предзаказ: открытка')
        report = local_extract.offer_coverage(source, [self.hero, self.other])
        self.assertFalse(report['complete'])
        self.assertEqual(report['price_scope'], 'mixed')
        self.assertEqual([(b['kind'], b['price']) for b in report['blocks']],
                         [('unit', 21600), ('set', 40000), ('bonus', None)])
        bundle = dict(self.hero, character='Hero и Other', variant='Парный набор',
                      price=40000, deposit=None, height_cm=None, evidence='Артикул 54321 и артикул 54322')
        report = local_extract.offer_coverage(source, [self.hero, self.other, bundle])
        self.assertTrue(report['complete'])
        self.assertEqual([p['quote_indices'] for p in report['products']], [[0, 1], [0, 1]])
        self.assertIsNot(report['products'][0]['quote_indices'], report['products'][1]['quote_indices'])
        self.assertFalse(local_extract.versioned_preorder(source, self.hero))
        only_set = dict(self.source, text=self.source['text'].replace('за одну фигурку', 'за набор'))
        report = local_extract.offer_coverage(only_set, [self.hero, self.other])
        self.assertFalse(report['complete'])
        self.assertEqual(report['price_scope'], 'set')
        self.assertFalse(any(p['state'] == 'matched' for p in report['products']))

    def test_set_only_is_one_sale_with_actual_named_members(self):
        source = dict(self.source, text=self.source['text'].replace('за одну фигурку', 'за набор'))
        bundle = dict(self.hero, character='Hero и Other', variant='Парный набор',
                      height_cm=None, evidence='Артикул 54321 и артикул 54322')
        report = local_extract.offer_coverage(source, [bundle])
        self.assertTrue(report['complete'])
        self.assertFalse(report['verified_variants'])
        self.assertEqual([p['state'] for p in report['products']], ['set_member', 'set_member'])
        self.assertEqual([p['quote_indices'] for p in report['products']], [[0], [0]])
        self.assertFalse(local_extract.offer_coverage(source, [dict(bundle, character='Hero и Third')])['complete'])
        self.assertFalse(local_extract.offer_coverage(source, [dict(bundle, character='Hero')])['complete'])

    def test_empty_sales_do_not_confirm_unresolved_product_boundaries(self):
        text = self.source['text'].split('Цена за одну')[0]
        for tail in ('', 'Бонус за предзаказ: открытка'):
            report = local_extract.offer_coverage(dict(self.source, text=text + tail), [])
            self.assertFalse(report['complete'])
            self.assertEqual([p['state'] for p in report['products']], ['unresolved', 'unresolved'])

    def test_independent_quotes_do_not_swap_deposits_or_create_a_set(self):
        text = self.source['text'].replace('Цена за одну фигурку: 21 600 ₽\nДепозит: 8 100 ₽',
                                           'Полная стоимость: 32 900 ₽\nДепозит: 13 200 ₽')
        text = text.replace('Персонаж: Other', 'Полная стоимость: 21 600 ₽\nДепозит: 8 100 ₽\nПерсонаж: Other')
        source = dict(self.source, text=text)
        other = dict(self.other, price=32900, deposit=13200)
        report = local_extract.offer_coverage(source, [other, self.hero])
        self.assertTrue(report['complete'])
        self.assertEqual([p['quote_indices'] for p in report['products']], [[0], [1]])
        self.assertEqual(report['price_scope'], 'unit')
        self.assertFalse(local_extract.offer_coverage(source, [self.hero, self.other])['complete'])
        self.assertFalse(local_extract.versioned_preorder(source, self.hero))

    def test_unit_heading_and_price_span_with_emoji_and_windows_line_endings(self):
        text = self.source['text'].replace('Цена за одну фигурку: 21 600 ₽',
                                           'Цена за одну фигурку\nПолная стоимость: 21 600 ₽')
        source = dict(self.source, text=text.replace('Персонаж:', '✨ Персонаж:').replace('\n', '\r\n'))
        report = local_extract.offer_coverage(source, [self.other, self.hero])
        self.assertTrue(report['complete'])
        start, end = report['blocks'][0]['span']
        self.assertEqual(source['text'][start:end], source['text'][source['text'].index('Цена за одну'):])
        self.assertEqual([p['article'] for p in report['products']], ['54321', '54322'])

    def test_unit_price_inside_first_product_is_not_applied_to_the_second(self):
        text = self.source['text'].replace('Цена за одну фигурку: 21 600 ₽\nДепозит: 8 100 ₽', '')
        text = text.replace('Персонаж: Other', 'Цена за одну фигурку: 21 600 ₽\nДепозит: 8 100 ₽\nПерсонаж: Other')
        report = local_extract.offer_coverage(dict(self.source, text=text), [self.hero, self.other])
        self.assertFalse(report['complete'])
        self.assertNotEqual(report['products'][1]['state'], 'matched')


class SellerBlocks(unittest.TestCase):
    def test_repeated_country_before_size_in_paid_bust_edition(self):
        source = dict(url='https://t.me/sugoitoysuncensored/1', text="""Предзаказ открыт Studio 1:6 Falcon
Доставка из Китая
Обычная версия
Депозит: 1 500 руб
Полная стоимость: 12 000 руб
Депозит входит в полную стоимость
Доставка из Тайваня
Эксклюзивная версия (+ сменный бюст без одежды)
Полная стоимость: 17 000 руб
Доставка из Китая
Высота: 29 см
Персонаж: Лина / Lina (Falcon/Falcon Silver/Falcon Gold)
Источник: Легенда / Legend
Производитель: Studio""")
        seed = item(url=source['url'], vendor='Sugoi Toys', model_family='Falcon', character='Лина',
                    franchise='Legend', height_cm=29, price=17000, deposit=None,
                    variant='Эксклюзивная версия со сменным бюстом', evidence='Отправка из Тайваня.',
                    source_fingerprint=digest(source['text']))
        for character, variant in (('Лина', 'Эксклюзивная версия со сменным бюстом'),
                                   ('Лина / Lina (Falcon)', 'Эксклюзивная версия со сменным бюстом'),
                                   ('Лина', 'Exclusive со сменной деталью')):
            with self.subTest(character=character, variant=variant):
                versions = local_extract.versioned_preorder(source, dict(seed, character=character, variant=variant))
                self.assertEqual([(v['price'], v['deposit']) for v in versions], [(17000, None), (12000, 1500)])
                report = local_extract.offer_coverage(source, versions)
                self.assertTrue(report['verified_variants'])
                self.assertEqual([(b['kind'], b['status'], b['route']) for b in report['blocks']],
                                 [('variant', 'matched', 'Китай'), ('variant', 'matched', 'Тайвань'),
                                  ('repeat', 'ignored', 'Китай')])
        for changes in (dict(character='Лина / Other'), dict(model_family='Other'), dict(scale='1/7'),
                        dict(variant='Эксклюзивная версия со сменной головой'), dict(maker='Other'),
                        dict(variant='Эксклюзивная версия'), dict(tags=['Отправка из Тайваня'],
                                                                evidence='Отправка из Китая.'),
                        dict(evidence='Отправка из Китая.'), dict(source_fingerprint='old')):
            self.assertFalse(local_extract.versioned_preorder(source, dict(seed, **changes)))
        for extra in ('Доставка из Китая\nДепозит: 1 000 ₽', 'Доставка из Китая\nЦена: 12 000 ₽',
                      'Доставка из Китая\nКомплектация: другая', 'Доставка из Китая\nСменная деталь',
                      'Доставка из Японии', 'Доставка из Китая (только для другой версии)',
                      'Доставка из Китая\nДоставка из Китая', 'Доставка из Тайваня'):
            with self.subTest(extra=extra):
                text = source['text'].replace('Доставка из Китая\nВысота:', extra + '\nВысота:')
                changed = dict(source, text=text)
                self.assertFalse(local_extract.versioned_preorder(changed, dict(seed, source_fingerprint=digest(text))))
                report = local_extract.offer_coverage(changed, [])
                self.assertFalse(any(b['kind'] == 'repeat' for b in report['blocks']))
        for old, new in (('1:6 Falcon', '1:7 Falcon'), ('1:6 Falcon', '1:6 Other'),
                         ('Высота: 29 см', 'Масштаб: 1/7\nВысота: 29 см'),
                         ('Доставка из Тайваня', 'Доставка из Тайваня\nДоставка из Китая'),
                         ('Lina (Falcon/', 'Lina (Other/'), ('Высота: 29 см', 'Высота: 30 см'),
                         ('Лина / Lina', 'Другая / Lina'), ('Производитель: Studio', 'Производитель: Other')):
            text = source['text'].replace(old, new)
            self.assertFalse(local_extract.versioned_preorder(dict(source, text=text),
                                                              dict(seed, source_fingerprint=digest(text))))

    def test_shared_fractional_dimensions_without_units(self):
        seed = item(height_cm=24.6)
        for dimensions in ('24,6 / 28,3 / 21,5', '24.6/28.3/21.5', '24,6 см/28,3 см/21,5 см'):
            with self.subTest(dimensions=dimensions):
                source = post(STANDARD, DLC)
                source['text'] = source['text'].replace('Масштаб: 1/6',
                                                        'Масштаб: 1/6\nРазмер: В/Ш/Г: ' + dimensions)
                versions = local_extract.versioned_preorder(source, seed)
                self.assertEqual([v['height_cm'] for v in versions], [24.6, 24.6])
                self.assertTrue(local_extract.offer_coverage(source, versions)['verified_variants'])
                self.assertFalse(local_extract.versioned_preorder(source, dict(seed, height_cm=24.61)))

        for dimensions in ('24,7 / 28,3 / 21,5', '24,6 / 28,3', '24,6 / 28,3 / 21,5 мм',
                           '24,6 / 28,3 / 21,5\nВысота: 24,7 см', '24,6 / 28,3 / 21,5\nРазмер: В/Ш/Г: 25 / 28 / 22'):
            with self.subTest(dimensions=dimensions):
                source = post(STANDARD, DLC)
                source['text'] = source['text'].replace('Масштаб: 1/6',
                                                        'Масштаб: 1/6\nРазмер: В/Ш/Г: ' + dimensions)
                self.assertFalse(local_extract.versioned_preorder(source, seed))

    def test_short_franchise_requires_exact_model_header_and_article(self):
        source = post(STANDARD, DLC.replace('фигурка и сменное тело', 'статуя с персонажем + сменное тело 18+'))
        source['text'] = source['text'].replace('Персонаж: Hero', 'Персонаж: Hero / Герой')
        source['text'] = source['text'].replace('Масштаб: 1/6', 'Масштаб: 1/6\nРазмер: В/Ш/Г: 30 см/15 см/14 см')
        source['text'] = source['text'].replace('Фигурка Hero. Предзаказ открыт',
                                                'Статуя Hero - Story от Studio\nПредзаказ открыт')
        seed = item(character='Героя / Hero', franchise='Story: The Return', height_cm=30,
                    tags=['Артикул 12345'])
        versions = local_extract.versioned_preorder(source, seed)
        self.assertEqual([v['height_cm'] for v in versions], [30, 30])
        self.assertTrue(local_extract.offer_coverage(source, versions)['verified_variants'])
        for changes in (dict(franchise='Storybook: The Return'), dict(tags=[]),
                        dict(tags=['Артикул 12345', 'Артикул 98765']), dict(height_cm=31),
                        dict(character='Else / Героя'), dict(model_family='Other')):
            self.assertFalse(local_extract.versioned_preorder(source, dict(seed, **changes)))

    def test_sugoi_distinct_paid_editions_with_routes(self):
        source = dict(url='https://t.me/sugoitoysuncensored/1', text="""Предзаказ открыт Studio 1:6 Hero
Доставка из Китая (возможно попадание под цензуру)
Обычная версия (в одежде)
Депозит: 1 200 рублей
Полная стоимость: 11 500 рублей
Депозит входит в полную стоимость
Доставка из Тайваня
Эксклюзивная версия (+ сменная грудь)
Полная стоимость: 16 000 рублей
Масштаб: 1/6
Персонаж: Герой / Hero
Источник: История / Story
Производитель: Studio
Стоимость на момент публикации! Доплата по курсу на момент релиза.
Доставка в РФ и по РФ оплачивается отдельно!""")
        seed = item(url=source['url'], vendor='Sugoi Toys', variant='Эксклюзивная версия со сменной деталью тела',
                    franchise='Story', model_family='Hero 1/6', evidence='Отправка из Тайваня.',
                    price=16000, deposit=None, source_fingerprint=digest(source['text']))
        versions = local_extract.versioned_preorder(source, seed)
        self.assertEqual([(v['price'], v['deposit']) for v in versions], [(16000, None), (11500, 1200)])
        from domain import dispatch_label
        self.assertEqual([dispatch_label(v) for v in versions], ['Тайвань', 'Китай · возможна цензура'])
        report = local_extract.offer_coverage(source, versions)
        self.assertTrue(report['verified_variants'])
        self.assertEqual([b['route'] for b in report['blocks']], ['Китай', 'Тайвань'])
        for changes in (dict(evidence='Отправка из Китая.'), dict(deposit=1200),
                        dict(variant='Эксклюзивная версия со сменной головой'),
                        dict(model_family='Other'), dict(source_fingerprint=''), dict(franchise='Another'),
                        dict(vendor='Other')):
            self.assertFalse(local_extract.versioned_preorder(source, dict(seed, **changes)))
        for old, new in (('Масштаб: 1/6', 'Доставка из Китая\nМасштаб: 1/6'),
                         ('Доставка из Тайваня', 'Доставка из Китая'),
                         ('Эксклюзивная версия (+ сменная грудь)', 'Обычная версия (в одежде)'),
                         ('Эксклюзивная версия (+ сменная грудь)', 'Эксклюзивная версия (+ подарок)'),
                         ('Депозит входит в полную стоимость', ''),
                         ('Производитель: Studio', 'Производитель: Other')):
            changed = dict(source, text=source['text'].replace(old, new))
            self.assertFalse(local_extract.versioned_preorder(changed, dict(seed, source_fingerprint=digest(changed['text']))))
        self.assertFalse(local_extract.offer_coverage(changed, versions)['verified_variants'])

    def test_empty_jan_and_missing_jan_are_equivalent_but_codes_are_not_shared(self):
        from edition_checks import barcode

        source = post(STANDARD, DLC)
        for empty in ('', None):
            seed = item(jan=empty, vendor='', source_url='', franchise='', shop_id=None)
            versions = local_extract.versioned_preorder(source, seed)
            self.assertEqual([v['price'] for v in versions], [32900, 21600])
            self.assertTrue(local_extract.offer_coverage(source, versions)['verified_variants'])
            self.assertFalse(barcode(versions[1]))

        coded = item(jan='4901234567894')
        self.assertEqual(barcode(coded), coded['jan'])
        offers = [coded]
        local_extract.recover_quotes({source['url']: source}, offers)
        self.assertEqual(offers, [coded])
        self.assertFalse(local_extract.offer_coverage(source, [coded, versions[1]])['verified_variants'])

    def test_seller_notes_and_explicit_heading_equivalents(self):
        cases = [
            ('Версия с DLC (сменное тело 18+)', 'Версия с DLC — сменное тело 18+', 'Hero / Герой'),
            ('Версия с DLC (сменное тело 18+)', 'Версия с DLC (сменное тело 18+)', 'Герой / Hero'),
            ('Обычная версия + DLC (NSFW)', 'Обычная версия + DLC (NSFW)', 'Hero / Герою'),
            ('Версия 18+ (Съемная одежда)', 'Версия 18+ со съёмной одеждой', 'Hero / Герой'),
            ('Версия c DLC (18+)', 'Версия с DLC 18+', 'Hero / Герой'),
        ]
        for title, variant, character in cases:
            with self.subTest(title=title, variant=variant, character=character):
                source = post(STANDARD, DLC.replace(DLC.splitlines()[0], title))
                source['text'] = source['text'].replace('Персонаж: Hero', 'Персонаж: Hero / Герой')
                source['text'] += '\nЦена указана на день публикации.'
                seed = item(variant=variant, character=character)
                report = local_extract.offer_coverage(source, [seed])
                self.assertEqual([b['status'] for b in report['blocks']], ['missing', 'matched'])
                self.assertEqual(report['blocks'][1]['title'], title)
                versions = local_extract.versioned_preorder(source, seed)
                self.assertEqual([v['price'] for v in versions], [32900, 21600])
                self.assertTrue(local_extract.offer_coverage(source, versions)['verified_variants'])
                self.assertFalse(local_extract.versioned_preorder(source, dict(seed, identity_ambiguous=True)))

    def test_no_loose_aliases_for_other_names_or_accessories(self):
        source = post(STANDARD, DLC)
        source['text'] = source['text'].replace('Персонаж: Hero', 'Персонаж: Hero / Герой')
        for changes in (dict(character='Hero / Other'), dict(character='Hero / Герой и Друг'),
                        dict(variant='Версия с DLC — сменная голова 18+'),
                        dict(variant='Версия с DLC — сменное тело 18+ и подставка')):
            self.assertFalse(local_extract.versioned_preorder(source, item(**changes)))
        source['text'] += '\nЦена указана на день публикации: 45 000 ₽'
        self.assertFalse(local_extract.versioned_preorder(source, item()))

    def test_sugoi_exclusive_heading_is_recognised_without_recovery(self):
        heading = 'Эксклюзивная версия (+ сменный бюст без одежды)'
        source = post(STANDARD, DLC.replace(DLC.splitlines()[0], heading))
        source['url'] = 'https://t.me/sugoitoys/1'
        seed = item(url=source['url'], variant=heading)
        report = local_extract.offer_coverage(source, [seed])
        self.assertEqual([b['kind'] for b in report['blocks']], ['variant', 'variant'])
        self.assertEqual([b['status'] for b in report['blocks']], ['missing', 'matched'])
        self.assertFalse(local_extract.versioned_preorder(source, seed))
        both = [seed, dict(seed, variant='Стандарт', price=21600, deposit=8100)]
        self.assertFalse(local_extract.offer_coverage(source, both)['verified_variants'])

    def test_parenthetical_dlc_and_standard_recover_in_either_direction(self):
        for source in (post(STANDARD, DLC), post(DLC, STANDARD)):
            for seed in (item(), item(variant='Стандарт', price=21600, deposit=8100)):
                with self.subTest(seed=seed['variant'], text=source['text']):
                    versions = local_extract.versioned_preorder(source, seed)
                    self.assertEqual({(v['price'], v['deposit']) for v in versions},
                                     {(21600, 8100), (32900, 13200)})
                    self.assertTrue(all(v['photo_scope'] == 'shared' for v in versions))
                    self.assertEqual(versions[1]['nsfw_status'], 'review')
                    self.assertFalse(versions[1]['nsfw'])
                    self.assertEqual(versions[1]['gallery_urls'], seed['gallery_urls'])
                    if seed['price'] == 21600:
                        self.assertIn('сменное тело', versions[1]['evidence'])

    def test_same_amount_requires_separate_matching_titles_and_repeat_is_idempotent(self):
        a = STANDARD.replace('Стандартная версия', 'Версия A')
        b = a.replace('Версия A', 'Версия B')
        source = post(a, b, a)
        offers = [item(variant='A', price=21600, deposit=8100)]
        for _ in range(2):
            local_extract.recover_quotes({source['url']: source}, offers)
        self.assertEqual([o['variant'] for o in offers], ['A', 'Версия B'])
        report = local_extract.offer_coverage(source, offers)
        self.assertTrue(report['complete'])
        self.assertTrue(report['verified_variants'])
        self.assertEqual([b['kind'] for b in report['blocks']], ['variant', 'variant', 'repeat'])
        self.assertFalse(local_extract.versioned_preorder(source, dict(offers[0], variant='Другая')))

    def test_incomplete_or_unmatched_does_not_claim_verified(self):
        source = post(STANDARD, DLC)
        result = local_extract.offer_coverage(source, [item()])
        self.assertFalse(result['complete'])
        self.assertFalse(result['verified_variants'])
        self.assertEqual([b['status'] for b in result['blocks']], ['missing', 'matched'])
        self.assertEqual(result['blocks'][1]['contents'], 'фигурка и сменное тело')
        self.assertEqual(result, json.loads(json.dumps(result, allow_nan=False)))
        damaged = post(STANDARD, DLC.replace('32 900 руб.', 'по запросу'))
        result = local_extract.offer_coverage(damaged, [item()])
        self.assertFalse(result['complete'])
        self.assertEqual(result['blocks'][0]['price'], 21600)
        self.assertEqual(result['blocks'][1]['status'], 'incomplete')
        self.assertIsNone(local_extract.offer_coverage(dict(text='Фигурка', url=source['url']), [])['complete'])

    def test_accessory_discount_bonus_and_route_do_not_create_editions(self):
        accessory = 'Сменная голова отдельно\nДепозит: 1 200 ₽\nПолная стоимость: 4 700 ₽'
        route = 'Версия с доставкой из Китая\nДепозит: 2 100 ₽\nПолная стоимость: 11 500 ₽'
        source = post(STANDARD, accessory, 'Скидка: 500 ₽', 'Бонус за предзаказ: открытка', route)
        result = local_extract.offer_coverage(source, [item(variant='Стандарт', price=21600, deposit=8100)])
        self.assertEqual([b['kind'] for b in result['blocks']],
                         ['variant', 'accessory', 'discount', 'bonus', 'route'])
        self.assertFalse(result['complete'])
        self.assertFalse(result['verified_variants'])
        self.assertFalse(local_extract.versioned_preorder(source, item(variant='Стандарт', price=21600, deposit=8100)))

    def test_incompatible_items_cannot_prove_coverage_or_seed_recovery(self):
        source = post(STANDARD, DLC)
        for changes in (dict(variant='Стандарт'), dict(identity_ambiguous=True), dict(scale='1/4'),
                        dict(character='Other'), dict(evidence='Артикул 98765'),
                        dict(source_fingerprint=digest('previous')), dict(deposit=8100)):
            with self.subTest(changes=changes):
                self.assertFalse(local_extract.versioned_preorder(source, item(**changes)))
                report = local_extract.offer_coverage(source, [item(**changes)])
                self.assertFalse(report['complete'])
                self.assertFalse(report['verified_variants'])

    def test_conflicting_article_codes_in_tags_and_evidence_block_recovery(self):
        source = post(STANDARD, DLC)
        for code in ('Артикул 98765', 'SKU: A12345', 'Артикул №12345-A', 'SKU: 12345B',
                     'Артикул: A-25', 'SKU#12345-01', 'Арт. 98765', 'Арт№AB-12'):
            for changes in (dict(tags=['Артикул 12345', code]), dict(evidence=code)):
                with self.subTest(changes=changes):
                    seed = item(**changes)
                    self.assertFalse(local_extract.versioned_preorder(source, seed))
                    self.assertFalse(local_extract.offer_coverage(source, [seed])['complete'])
        seed = item(tags=['SKU: 12345'], evidence='Артикул 12345. Предзаказ открыт.')
        self.assertEqual(len(local_extract.versioned_preorder(source, seed)), 2)

    def test_unresolved_price_or_deposit_does_not_discard_other_blocks(self):
        for tail in ('Депозит: 1 000 ₽', 'Версия C\nДепозит: 1 000 ₽',
                     'Версия C\nПолная цена: 22 000 ₽', 'Набор\nПолная стоимость: по запросу',
                     'Депозит: 100 ₽\nДепозит: 200 ₽\nПолная стоимость: 300 ₽'):
            source = post(STANDARD, DLC, tail)
            result = local_extract.offer_coverage(source, [item()])
            self.assertFalse(result['complete'])
            self.assertFalse(result['verified_variants'])
            self.assertEqual([b['price'] for b in result['blocks'][:2]], [21600, 32900])
            self.assertFalse(local_extract.versioned_preorder(source, item()))

    def test_recover_partial_input_without_replacing_existing_rows(self):
        third = 'Версия C\nДепозит: 1 000 ₽\nПолная стоимость: 12 000 ₽'
        source = post(STANDARD, DLC, third)
        offers = [item(), item(variant='C', price=12000, deposit=1000)]
        local_extract.recover_quotes({source['url']: source}, offers)
        self.assertEqual([o['price'] for o in offers], [32900, 12000, 21600])
        self.assertTrue(local_extract.offer_coverage(source, offers)['verified_variants'])
        offers[1]['model_family'] = 'Other'
        self.assertFalse(local_extract.offer_coverage(source, offers)['verified_variants'])

    def test_incomplete_heading_and_ambiguous_conditions_cannot_be_skipped(self):
        for extra in ('Версия C', 'Полная стоимость по акции: 12 000 ₽', 'База на выбор: 1 000 ₽',
                      'Предложение: 15 000 ₽', 'Депозит для Китая: 1000 ₽', 'DLC отдельно\nЦена: 4 600 ₽',
                      'Обычная версия (другой персонаж)\nДепозит: 500 ₽\nПолная стоимость: 1200 ₽'):
            with self.subTest(extra=extra):
                source = post(STANDARD, DLC, extra)
                self.assertFalse(local_extract.versioned_preorder(source, item()))

    def test_unlabelled_price_is_not_evidence_of_multiple_editions(self):
        source = post('Депозит: 13 200 ₽\nПолная стоимость: 32 900 ₽')
        result = local_extract.offer_coverage(source, [item(variant='')])
        self.assertIsNone(result['complete'])
        self.assertFalse(result['verified_variants'])
        self.assertEqual(result['blocks'][0]['price'], 32900)

    def test_paid_addon_is_not_a_figure_or_an_invented_bundle(self):
        source = post('Базовая версия\nДепозит: 1 500 ₽\nПолная цена: 11 500 ₽',
                      'Сменная голова отдельно\nДепозит: 900 ₽\nПолная стоимость: 4 700 ₽')
        saved = [item(variant='Базовая версия', price=11500, deposit=1500),
                 item(variant='Сменная голова отдельно', price=4700, deposit=900)]
        report = local_extract.offer_coverage(source, saved)
        self.assertEqual([(b['kind'], b['price']) for b in report['blocks']],
                         [('variant', 11500), ('accessory', 4700)])
        self.assertTrue(report['complete'])
        self.assertFalse(report['verified_variants'])

    def test_different_contents_at_the_same_price_are_not_repeats(self):
        a = STANDARD.replace('Стандартная версия', 'Версия A\nКомплектация: синяя подставка')
        b = a.replace('синяя', 'белая')
        source = post(a, b)
        report = local_extract.offer_coverage(source, [item(variant='A', price=21600, deposit=8100)])
        self.assertFalse(report['complete'])
        self.assertFalse(report['verified_variants'])
        self.assertEqual([b['kind'] for b in report['blocks']], ['variant', 'variant'])
        self.assertFalse(local_extract.versioned_preorder(source, item(variant='A', price=21600, deposit=8100)))

    def test_inconsistent_price_or_identity_is_not_used_for_new_rows(self):
        for first in (STANDARD.replace('Стандартная версия', 'Обычная версия (из Китая)'),
                      STANDARD.replace('Стандартная версия', 'Обычная версия (сменная голова отдельно)'),
                      STANDARD.replace('8 100 ₽', '8 100 CNY'),
                      STANDARD.replace('21 600 ₽', '21 600 ₽ / 1 200 CNY')):
            source = post(first, DLC)
            with self.subTest(first=first):
                self.assertFalse(local_extract.versioned_preorder(source, item()))
