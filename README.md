# Samed Automated Class Recorder & Archiver

سیستم تمام‌خودکار ضبط زنده (Live) و آرشیو سروری کلاس‌های **سامانه سمد دانشگاه آزاد اسلامی واحد اصفهان** (`Moodle + BigBlueButton 3.0`)، همراه با **پنل کنترل ادمین امن (HTTPS)**، **رندر ویدیو و جزوه‌های حاشیه‌نویسی‌شده** و **آپلود خودکار به Google Drive** (با پل پشتیبان Cloudflare Worker).

---

## معماری سیستم

```mermaid
flowchart LR
    A["Samed Moodle + BBB 3.0"] --> B["live_watcher.py\n(Playwright Firefox)"]
    A --> C["archive_samed.py\n(Cron every 2h)"]
    C --> D["bbb_renderer.py\n(SVG + tldraw + Deskshare -> MP4/PDF)"]
    B --> E["Google Drive\n(rclone In-Production OAuth)"]
    D --> E
    E -. Failover .-> F["Cloudflare Worker\n(cloudflare-worker/)"]
    F --> E
    G["panel.py\n(HTTPS :8443)"] <--> B
    G <--> C
```

---

## ساختار پروژه

| مسیر | توضیح |
| :--- | :--- |
| [`vps/live_watcher.py`](vps/live_watcher.py) | پایش زنده کلاس‌ها بر اساس `schedule.json` از **۳۰ دقیقه قبل تا ۳۰ دقیقه بعد** (هر ۲۵ ثانیه)، ورود با Playwright Firefox و ضبط لایو حتی بدون روشن بودن ضبط سروری توسط استاد. دارای ریکانکت خودکار و ذخیره پارت‌های جداگانه (`_p2`, `_p3`, ...) |
| [`vps/archive_samed.py`](vps/archive_samed.py) | اسکن دوره‌ای **تمام درس‌های ثبت‌نام‌شده** (مستقل از برنامه هفتگی)، دانلود ضبط‌های سروری BBB، مدیریت سشن تک‌کاربره سمد (`logout()` و پاک‌سازی کوکی) و آپلود به Google Drive |
| [`vps/bbb_renderer.py`](vps/bbb_renderer.py) | بازسازی ویدیوی `1280×720` (`video.mp4`) و استخراج جزوه‌های تمیز/حاشیه‌نویسی‌شده (`slides_clean.pdf`, `slides_annotated.pdf`) از `SVG` + `tldraw.json` + `deskshare.webm` + صوت |
| [`vps/panel.py`](vps/panel.py) | کنترل پنل وب امن (فارسی RTL، موبایل‌فرندلی، HTTPS) برای Pause + Logout از سمد، تایمر بازگشت خودکار، Resume + Auto-Login، توقف ضبط تکی، چک فوری کلاس و مشاهده لاگ‌ها |
| [`vps/samed_site_dump.py`](vps/samed_site_dump.py) | ساخت دامپ کامل سایت، متادیتای درس‌ها، لیست ضبط‌ها و تقویم ۱۰ماهه مودل (`INDEX.html`, `directory_tree.md`, `sitemap.json`) |
| [`vps/schedule.json`](vps/schedule.json) | برنامه دقیق هفتگی استخراج‌شده از سامانه معیار (۱۳ اسلات هفتگی + درس‌های قدیمی تحت پایش) |
| [`cloudflare-worker/`](cloudflare-worker/) | پل پشتیبان Cloudflare Worker برای آپلود HTTPS فایل‌ها به Google Drive API روی دامنه اختصاصی |
| [`sync_vps_to_gdrive.py`](sync_vps_to_gdrive.py) | اسکریپت کمکی همگام‌سازی آرشیو بین VPS و Google Drive |
| [`docs/SETUP_GOOGLE_OAUTH.md`](docs/SETUP_GOOGLE_OAUTH.md) | راهنمای تنظیم OAuth 2.0 گوگل و جلوگیری از انقضای ۷روزه توکن (قرار دادن اپ روی حالت `In production`) |

---

## ویژگی‌های کلیدی

- **مدیریت سشن تک‌کاربره سمد (Single-Session Safe):**
  - پایشگر قبل از باز کردن مرورگر برای ضبط لایو، سشن API خود را لاگ‌اوت می‌کند و در زمان ضبط فعال پولینگ مجدد انجام نمی‌دهد.
  - امکان Pause و Logout دستی از طریق پنل ادمین برای ورود بی‌تداخل دانشجو به سمد.
- **اتصال مجدد خودکار:** در صورت قطع شدن ضبط وسط کلاس، جلسه بعدی بدون بازنویسی فایل قبلی در پوشه‌ای مجزا (`LIVE_<stamp>_p2`) ذخیره می‌شود.
- **امنیت پنل ادمین (`panel.py`):**
  - ارتباط رمزنگاری‌شده **HTTPS/TLS**
  - ذخیره رمز عبور به‌صورت هش **`scrypt` + salt** داخل `.env` (`chmod 600`)
  - کوکی‌های `HttpOnly; Secure; SameSite=Strict`، محافظت **CSRF**، محدودیت نرخ تلاش ورود (۵ خطا ← ۱۰ دقیقه قفل IP) و هدرهای امنیتی استاندارد

---

## راه‌اندازی سریع روی VPS (Ubuntu 24.04)

1. فایل `.env.example` را به `.env` کپی کرده و مقادیر واقعی را تنظیم کنید (`chmod 600 .env`).
2. `rclone` را با توکن OAuth در حالت `In production` پیکربندی کنید (مطابق [`docs/SETUP_GOOGLE_OAUTH.md`](docs/SETUP_GOOGLE_OAUTH.md)).
3. پیش‌نیازهای سیستم (`ffmpeg`, `librsvg2-bin`, Python 3 + Playwright Firefox) را نصب کنید.
4. سرویس‌های systemd را برای `vps/live_watcher.py` (`samed-watcher.service`) و `vps/panel.py` (`samed-panel.service`) و کرون `vps/archive_samed.py` راه‌اندازی کنید.

---

## نکات امنیتی

- هیچ رمز عبور، کلید OAuth، توکن Cloudflare یا داده‌های شخصی/دامپ سایت داخل این مخزن قرار **ندارد**.
- توصیه می‌شود در استقرار واقعی، مخزن را **Private** نگه دارید.
