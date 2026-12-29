"""Telegram bot can only send to the saved destination. The operator initiates the test."""
import os
import re
from threading import Lock

from fastapi import APIRouter, HTTPException, Request
import private_config as pc
import telegram_bridge as tg
import storage as s
from domain import now

lock=Lock()


def bot_routes(path):
    router=APIRouter(prefix='/api/bot')

    @router.post('/save')
    async def save(request: Request,demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        try:
            body=await request.json()
            token=body['token'].strip()
            chat=body['chat'].strip()
        except (KeyError,ValueError,AttributeError,TypeError):
            raise HTTPException(422,'Проверьте настройки бота.') from None
        if not re.fullmatch(r'[0-9]+:[a-zA-Z0-9_-]{20,200}',token) or not re.fullmatch(
                r'@[a-zA-Z][a-zA-Z0-9_]{2,31}|-?[1-9][0-9]{0,18}',chat):
            raise HTTPException(422,'Проверьте формат токена и ID получателя.')
        with lock:
            previous=pc.read('bot.json')
            pc.write("bot.json",dict(token=token,chat=chat))
            os.environ.update(TIRAZH_BOT_TOKEN=token,TIRAZH_CHAT_ID=chat)
            if previous!={'token':token,'chat':chat}:
                with s.db(path) as c:
                    if s.meta(c,'bot_test'):
                        s.remember(c,'bot_test',dict(time=now(),state='Настройки изменены после теста. Новый получатель не проверен.'))
        return {'ok':True}

    @router.post('/test')
    def test(demo:bool=False):
        if demo or not tg.bot_enabled():
            raise HTTPException(409,'Настройте бота в личном профиле.')
        with lock:
            with s.db(path) as c:
                import forum
                if forum.active(c):
                    raise HTTPException(409,'Рассылка настроена по темам Figures Hub.')
                if s.meta(c,'bot_test'):
                    raise HTTPException(409,'Тестовая отправка уже выполнялась.')
                s.remember(c,'bot_test',dict(time=now(),state='Отправка начата'))
            try:
                tg.send('Figures Hub · Проверка уведомлений\nБот подключён. Здесь будут появляться выбранные предложения.')
                status='Доставлено в Telegram'
            except tg.TelegramError as exc:
                status='Исход неизвестен' if exc.uncertain else 'Отклонено Telegram'
            with s.db(path) as c:
                s.remember(c,'bot_test',dict(time=now(),state=status))
            return {'message':status}
    return router

