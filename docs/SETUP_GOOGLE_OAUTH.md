# راه‌اندازی آپلود خودکار مستقیم از VPS و Cloudflare Worker به Google Drive

## چرا «کلید API ساده» گوگل کافی نیست؟
- **API Key** در Google Drive فقط برای **خواندن فایل‌های عمومی** کار می‌کند و **اجازه آپلود** به درایو شخصی شما را ندارد.
- **Service Account JSON** برای **Shared Drive** (اکانت‌های Workspace) کار می‌کند؛ روی My Drive شخصی (`your-email@gmail.com`) به‌دلیل سهمیه صفر گیگابایتی Service Account هنگام ساخت فایل خطای `403 storageQuotaExceeded` می‌دهد.
- بنابراین برای آپلود مستقیم و دائمی به پوشه `کلاس ها/` (`YOUR_GOOGLE_DRIVE_FOLDER_ID`) نیاز به **OAuth2** است.

---

## روش ۱ (ساده‌ترین و سریع‌ترین): اتصال مستقیم `rclone` روی VPS ایران
چون در تست مرحله ۰ مشخص شد `www.googleapis.com` از VPS (`YOUR_VPS_IP`) باز است:

1. روی کامپیوتر ویندوز خودتان `rclone` را دانلود و اجرا کنید:
   ```powershell
   rclone authorize "drive"
   ```
2. در مرورگر با حساب `your-email@gmail.com` تایید کنید.
3. یک JSON توکن (`{"access_token":...,"refresh_token":...}`) چاپ می‌شود. آن را داخل `/home/ubuntu/.config/rclone/rclone.conf` روی VPS به این شکل قرار دهید:
   ```ini
   [gdrive]
   type = drive
   scope = drive
   token = <JSON_TOKEN_HERE>
   root_folder_id = YOUR_GOOGLE_DRIVE_FOLDER_ID
   ```
4. در `/opt/samed-recorder/.env` مقدار `UPLOAD_MODE=rclone` را قرار دهید و سرویس را ری‌استارت کنید:
   ```bash
   sudo systemctl restart samed-watcher.service
   ```

---

## روش ۲ (مقاوم در برابر فیلترینگ آینده): پل Cloudflare Worker (`https://samed-sync.your-domain.example`)
اگر در آینده `googleapis.com` از ایران محدود شد یا نخواستید توکن گوگل روی VPS بماند:

1. در Google Cloud Console یک پروژه بسازید و **Google Drive API** را فعال کنید.
2. در **OAuth consent screen** یک اپ بسازید (و ایمیل `your-email@gmail.com` را به Test Users اضافه کنید یا Publish کنید).
3. یک **OAuth Client ID** (نوع `Web application` با redirect URI: `https://developers.google.com/oauthplayground`) بسازید و `Client ID` و `Client Secret` را بردارید.
4. در `https://developers.google.com/oauthplayground` (با زدن چرخ‌دنده و انتخاب *Use your own OAuth credentials*) اسکوپ زیر را مجاز کنید:
   - `https://www.googleapis.com/auth/drive` (یا `drive.file`)
5. **Refresh Token** را بگیرید.
6. روی Cloudflare Worker (`samed-sync`) این **۴ Secret** را ذخیره کنید (مقدار واقعی فقط در Worker Secret ذخیره شود):
   - `GOOGLE_CLIENT_ID`
   - `GOOGLE_CLIENT_SECRET`
   - `GOOGLE_REFRESH_TOKEN`
   - `SYNC_SECRET` *(همان مقدار `CF_SYNC_SECRET` داخل `/opt/samed-recorder/.env`)*
7. در `/opt/samed-recorder/.env` روی VPS مقدار زیر را بگذارید:
   ```ini
   UPLOAD_MODE=cf_worker
   ```
8. سرویس را ری‌استارت کنید:
   ```bash
   sudo systemctl restart samed-watcher.service
   ```

> برای بررسی وضعیت Worker:
> `curl https://samed-sync.your-domain.example/health`
> وقتی Secretهای گوگل تنظیم شوند، مقدار `driveConfigured` از `false` به `true` تغییر می‌کند.
