# چک‌لیست اصلاح جست‌وجو

## بررسی و اصلاح

- [x] بررسی فرایند وب روی `127.0.0.1:8000`، تنظیمات `.env`، وضعیت Redis، صف و jobهای SQLite.
- [x] پیدا کردن ناهماهنگی تنظیم broker فرایند وب با worker و افزودن broker فایل‌محور مخصوص توسعهٔ محلی.
- [x] تطبیق جست‌وجوی صنف بلد با ابزار واقعی `bl_nearby`؛ نگه‌داشتن `bl_search` برای resolve کردن مکان.
- [x] جداکردن عبارت صنف از شهر در جست‌وجوی نشان و resolve کردن غلط املایی کوچک در نام شهر.
- [x] نرمال‌سازی پسوند جمع فارسی و ساخت عبارت عمومی فروشگاه برای صنف‌های جدید.
- [x] حذف نتیجه‌های نامرتبط بر پایهٔ نام/دسته‌بندی همان رکورد و نشان‌دادن پیام روشن برای نتیجهٔ خالی یا job ناموفق.
- [x] اصلاح decoder خطای MCP برای هر دو نام فیلد `isError` و `is_error`؛ توقف جزئیات بیشتر پس از اولین HTTP 429 و حفظ نتیجهٔ جست‌وجو.
- [x] افزودن regression test برای ابزار بلد، دسته‌های ناآشنا، غلط شهر و relevance.
- [x] حذف مقدارهای تلفن خالی و canonical کردن املای شهر در دادهٔ job.
- [x] اجرای ۲۹ آزمون، `manage.py check`، بررسی migrationها و `pip check`.

## آزمون زنده

- [x] ثبت جست‌وجوی واقعی HTTP با «شیشه فروشی‌های اصفها»: job با نام اصلاح‌شدهٔ «اصفهان» و ۶۷ کسب‌وکار یکتا از ۱۱۰ نتیجهٔ خام کامل شد؛ ۳۹ کسب‌وکار تلفن معتبر و ۴۰ وب‌سایت داشتند.
- [x] اجرای جست‌وجوی واقعی متنوع «کافه» در تهران: ۹ کسب‌وکار یکتا، هر ۹ دارای تلفن معتبر و وب‌سایت؛ هر دو منبع موفق شدند.
- [x] بازبینی HTTP صفحهٔ job و خروجی‌ها: صفحه، JSON و Excel همگی status 200؛ JSON شامل ۶۷ نتیجه و فایل Excel امضای معتبر XLSX داشت.
- [x] پاک‌کردن jobهای آزمایشی ناموفق/نویزدار؛ jobهای نهایی ۱۱ و ۱۲ در تاریخچهٔ حساب باقی ماندند.

## New Update 8 reliability checks (historical; superseded by New Update 9 below)

- [x] Switch Business Discovery web handling to v4 `url_completed`; post a raw JSON Boolean to the validated same-origin decision URL for successful, empty, and errored URLs.
- [x] Persist decision ID, Boolean, URL, and event ID before POST; replay the same decision after transport failure and commit the SSE cursor only after acceptance.
- [x] Enforce the requested unique-mobile count at the shared `JobContact` write path for MCP and web lanes.
- [x] Keep jobs active during recoverable MCP cooldowns; Celery beat requeues due jobs and only due source lanes while preserving checkpoints.
- [x] Resume map detail failures at the affected record and persist map search cursors before issuing a request.
- [x] Show job/source cooldown times in job detail.
- [ ] Live Business Discovery and MCP provider integration was not run as part of offline regression validation.

## New Update 9: current Business Discovery integration

- [x] Follow the current Business Discovery API schema v3; its independent job model version is not the API schema version.
- [x] Persist `number_found` immediately and commit/replay SSE event cursors safely.
- [x] Treat `url_completed` results as aggregate reconciliation data without posting approval decisions for API v3.
- [x] Stop remote work through its stop endpoint after target completion or cancellation; keep memory pauses nonterminal.
- [ ] Live Business Discovery integration was not run as part of offline regression validation. See [BUSINESS_DISCOVERY.md](BUSINESS_DISCOVERY.md).
