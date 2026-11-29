# بات تلگرام همیار

بات فارسی برای پردازش پیام و صوت، تحلیل، تولید سند و واردکردن تاریخچهٔ تلگرام. کد برنامه در پکیج `src/hamyar_bot` قرار دارد.

## نصب و اجرا

Python 3.11 یا بالاتر لازم است. در PowerShell از ریشهٔ پروژه:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements/server.txt
python -m pip install -e .
# فقط اگر .env ندارید:
Copy-Item .env.example .env
# مقادیر .env را تکمیل کنید، سپس:
python -m hamyar_bot bot
```

برای نصب سبک از `requirements/core.txt` و برای افزودن پردازش صوت از `requirements/voice.txt` استفاده کنید. کلاینت هوش مصنوعی و وابستگی‌های مدل محلی حریم خصوصی در `requirements/ai.txt` هستند.

## دستورها

```powershell
python -m hamyar_bot --help
python -m hamyar_bot bot
python -m hamyar_bot import-history --list-chats
python -m hamyar_bot import-history --chat=-1001234567890 --db data/history.db
python -m hamyar_bot history
python -m hamyar_bot view-history --db data/history.db --voices
python -m hamyar_bot voice
```

بعد از نصب، دستور `hamyar` نیز معادل `python -m hamyar_bot` است. برای تنظیم نام و عکس بات از `hamyar set-profile --help` استفاده کنید.

## ساختار پروژه

```text
src/hamyar_bot/
  application.py       # ثبت handlerها و جریان اصلی بات
  cli.py               # ورودی مشترک دستورهای اجرایی
  ai/                  # فراخوانی مدل‌ها، پرامپت و خلاصه‌سازی
  core/                # مسیرها، تنظیم محیط و وضعیت اجرای فرمان
  documents/           # تولید Word، PDF، نمودار و نقشهٔ ذهنی
  history/             # ورود، مرور و همگام‌سازی تاریخچه
  presentation/        # قالب‌بندی متن خروجی
  privacy/             # مستعارسازی و نمایش محلی نام‌ها
  resources/           # پرامپت‌های پیش‌فرض
  storage/             # دسترسی SQLite و مهاجرت جدول‌ها
  tools/               # ابزارهای مدیریتی بات
  voice/               # دریافت، تبدیل و ویرایش صوت
config/                # تنظیمات محلی و تنظیمات تکمیلی صوت
data/                  # دیتابیس‌ها، نشست‌ها و دادهٔ مرجع
logs/                  # لاگ‌های محلی
assets/                # فونت‌ها و تصاویر
requirements/          # وابستگی‌ها بر اساس قابلیت
deploy/                # Dockerfileها و Compose
scripts/               # اسکریپت‌های راه‌اندازی
tests/                 # تست‌ها
docs/                  # راهنماهای جزئی
archive/               # آثار قدیمی ابزار تاریخچه
outputs/               # خروجی‌ها و آثار کارهای قبلی
```

## مسیر تنظیمات و داده‌ها

فایل `.env` در ریشه بارگذاری می‌شود. تنظیمات تکمیلی صوت در `config/voice.env` هستند؛ متغیرهای محیطی و سپس `.env` اولویت بالاتری دارند. فایل‌های نمونه شامل اطلاعات محرمانه نیستند.

مسیرهای پیش‌فرض:

| کاربرد | مسیر |
| --- | --- |
| پیام‌های بات | `data/messages.db` |
| آرشیو محلی تاریخچه | `data/history.db` |
| نشست Telethon | `data/sessions/telethon_history.session` |
| فهرست گروه‌های تبدیل صوت | `config/transcribe_only_groups.txt` |

مسیرهای داخلی به پوشهٔ جاری ترمینال وابسته نیستند. `HAMYAR_HOME` محل تنظیمات و فایل‌های محلی را تغییر می‌دهد و `HAMYAR_DATA_DIR` برای تغییر پوشهٔ داده‌هاست. این دو متغیر را پیش از اجرا در محیط تنظیم کنید. مسیرهای صریحی که به `--db` می‌دهید نسبت به پوشهٔ جاری تفسیر می‌شوند.

برای تغییر پرامپت‌ها فایل `src/hamyar_bot/resources/prompts.toml` را به `config/prompts.toml` کپی و ویرایش کنید. در نصب غیرقابل‌ویرایش، محل پیش‌فرض داده‌ها و تنظیمات `~/.hamyar` است؛ در Docker مقدار `HAMYAR_HOME=/app` تنظیم شده است.

## تست

```powershell
python -m unittest discover -s tests
```

تست‌ها درخواست واقعی به تلگرام یا سرویس هوش مصنوعی نمی‌فرستند. جزئیات ساختار و نگاشت نام‌های قبلی در [راهنمای معماری](docs/architecture.fa.md) و راهنمای قابلیت‌ها در [راهنمای استفاده](docs/usage.fa.md) آمده است.

## Docker

دستورها را از ریشهٔ پروژه اجرا کنید:

```powershell
docker build -f deploy/Dockerfile -t hamyar-bot .
docker compose -f deploy/compose.yml up -d
```

قبل از اجرای container، فایل `.env` را تکمیل کنید. پوشهٔ `data` بین اجراها حفظ می‌شود.
