# معماری و قراردادهای پروژه

نام پکیج برنامه `hamyar_bot` است. فایل‌های پایتون با `snake_case` نام‌گذاری می‌شوند. وابستگی‌ها با مسیر کامل پکیج import می‌شوند؛ نیازی به تغییر دستی `sys.path` نیست. ابزارهای اجرایی از `cli.py` وارد می‌شوند و ماژول‌های هر قابلیت در پوشهٔ همان قابلیت قرار دارند.

`application.py` جریان فرمان‌های بات و اتصال قابلیت‌ها را نگه می‌دارد. `voice/handlers.py` handlerها و سرویس‌های موجود صوت را در اختیار بات اصلی و حالت مستقل صوت قرار می‌دهد. منطق فعلی این دو ماژول در این بازآرایی حفظ شده است.

`storage/sqlite.py` مالک دسترسی دیتابیس است. `privacy/guard.py` مستعارسازی را قبل از ارسال به مدل انجام می‌دهد. `ai/gateway.py` مسئول انتخاب ارائه‌دهنده و ثبت مصرف است و `documents/` خروجی‌های قابل ارسال تولید می‌کند. قابلیت‌های مشترک نباید به `application.py` وابسته شوند.

تنظیم مسیرها در `core/paths.py` متمرکز است. پیش از خواندن پیش‌فرض‌های ماژول‌ها، فایل‌های محیط بارگذاری می‌شوند. منابع ثابت همراه پکیج توزیع می‌شوند و نسخهٔ محلی آن‌ها در `config/` اولویت دارد. دادهٔ قابل‌تغییر در `data/` قرار می‌گیرد.

| نام قبلی | مسیر جدید |
| --- | --- |
| `telegram_opensource_bot.py` | `src/hamyar_bot/application.py` |
| `telegram_storage.py` | `src/hamyar_bot/storage/sqlite.py` |
| `ai_gateway.py` | `src/hamyar_bot/ai/gateway.py` |
| `prompt_loader.py` | `src/hamyar_bot/ai/prompts.py` |
| `summary_pipeline.py` | `src/hamyar_bot/ai/summarization.py` |
| `local_privacy.py` | `src/hamyar_bot/privacy/guard.py` |
| `alias_display.py` | `src/hamyar_bot/privacy/aliases.py` |
| `command_runtime.py` | `src/hamyar_bot/core/commands.py` |
| `telegram_history_*.py` | `src/hamyar_bot/history/` |
| `history_server_sync.py` | `src/hamyar_bot/history/sync.py` |
| `telegram_mindmap_bot.py` | `src/hamyar_bot/documents/mindmap.py` |
| `summary_documents.py` | `src/hamyar_bot/documents/summary.py` |
| `voice_dialogue_documents.py` | `src/hamyar_bot/documents/dialogue.py` |
| `hamyar_voice_reporter/report_bot.py` | `src/hamyar_bot/voice/handlers.py` |
| `voice_editing.py` | `src/hamyar_bot/voice/editing.py` |
| `text_formatting.py` | `src/hamyar_bot/presentation/text.py` |
| `set_telegram_bot_profile.py` | `src/hamyar_bot/tools/profile.py` |

لاگ‌ها، پایگاه پیام‌ها و نشست تلگرام در پوشه‌های اختصاصی قرار دارند. کد اجرایی فقط از پکیج `src/hamyar_bot` بارگذاری می‌شود و کپی‌های قدیمی کد نباید وارد پکیج یا تصویر Docker شوند.

در افزودن قابلیت تازه، ابتدا پوشهٔ مسئول آن قابلیت را انتخاب کنید. راه‌اندازی سرویس، دریافت پیام و ارسال خروجی در لایهٔ handler بماند؛ منطق قابل استفادهٔ مجدد در ماژول همان قابلیت نوشته شود. تغییر نام یا مسیر یک ماژول باید همراه با اصلاح importها، mockهای تست، مستندات و تنظیمات استقرار باشد.
