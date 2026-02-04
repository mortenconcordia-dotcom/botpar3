# Delivery Bot (Telegram) — Заявки на доставку + уведомления поставщику (v2)

## Что изменилось в v2
- Добавлен пакет tzdata в requirements (нужно для ZoneInfo на Windows/Python 3.9+)
- Добавлен fallback на UTC+3, если ZoneInfo("Europe/Moscow") недоступен
- В ConversationHandler добавлен per_message=True (убирает предупреждения PTBUserWarning)

## Что нужно заполнить
1) Скопируй .env.example → .env
2) Впиши новый токен:
   BOT_TOKEN=ВАШ_НОВЫЙ_ТОКЕН

## Запуск в VS Code
Windows (PowerShell):
  python -m venv venv
  .\venv\Scripts\activate
  pip install -r requirements.txt
  python bot.py

macOS/Linux:
  python -m venv venv
  source venv/bin/activate
  pip install -r requirements.txt
  python bot.py
