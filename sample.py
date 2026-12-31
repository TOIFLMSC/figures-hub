"""Isolated opt-in fixture, never installed in the personal database."""
from domain import since

def fixtures():
    collection = [
        ("Каэдэ · Осенний танец","Kaede","Aki Works",7,26,14600,"preorder",["кимоно","осень","веер"]),
        ("Мира · Лунная вода","Mira","Tide Studio",7,28,18400,"stock",["море"]),
        ("Рэн · Страж маяка","Ren","Kuro Studio",6,32,21900,"order",["самураи"]),
        ("Юна · Первый вылет","Yuna","Orbital",8,21,9200,"stock",["пилот"]),
        ("Каэдэ · Первый снег","Kaede","Aki Works",7,25,17800,"stock",["зима","кимоно"]),
        ("Эйра · Затмение","Eira","North Resin",4,48,36900,"preorder",["готика"]),
        ("Аки · Полночь","Aki","Tori Studio",7,24,6300,"stock",["ведьма"]),
        ("Мира · Песнь кита","Mira","Tide Studio",6,31,25800,"order",["море"]),
        ("Рэн · Золотой трон","Ren","Kuro Studio",4,52,None,"archive",["дракон"])]
    for i,(name,hero,maker,k,h,p,status,tags) in enumerate(collection):
        d=dict(name=name,character=hero+" "+name.split(" ")[0],maker=maker,scale=f"1/{k}",height_cm=h,
               price=p-600 if p else None,fee=0,shipping=600,status=status,tags=tags,art=i,
               vendor="Галерея 07",condition="used" if i==6 else "new",defects="Скол основания" if i==6 else "",
               url=f"https://example.org/{i}",franchise="Соляная обсерватория / Salt Observatory",
               date=since(i),days=5 if status=="stock" else 60,evidence="Учебный пример")
        if not i:
            yield dict(d,price=700,currency="CNY",rate=15,fee=1050,shipping=3050,deposit=3000,vendor="Лис и клён")
            yield dict(d,price=14500,days=3,status="stock",vendor="Частный продавец",condition="open",url=d["url"]+"a")
            yield dict(d,price=16300,days=5,status="stock",url=d["url"]+"b")
        else:
            yield d
    # No explicit imagery. These records exercise classification and per-offer alerts.
    for i in range(2):
        yield dict(name="Ночной сад · Издание для взрослых",character="Оригинальный персонаж",
                   tags=["NSFW"],nsfw=True,nsfw_status="adult",nsfw_reason="Подтверждено в учебном примере",
                   franchise="Ночной сад",maker="Пример",scale="1/6",height_cm=30,
                   price=11500+800*i,shipping=600,fee=0,status="stock",condition="new",date=since(0),
                   vendor="Учебный продавец "+str(i+1),url=f"https://example.org/category/{i}")

